#![windows_subsystem = "windows"]
use anyhow::{Context, Result, bail, ensure};
use neo_protocol::{err, frame, local::*, readonly, receive, send};
use serde_json::{Value, json};
use std::{
    env,
    fs::File,
    io::{self, BufRead, Read, Write},
    os::windows::process::CommandExt,
    process::{Command, Stdio},
    sync::{Mutex, mpsc},
    time::{Duration, Instant},
};
use uuid::Uuid;

struct Shim {
    cfg: Config,
    hello: Value,
    idle: Mutex<Vec<File>>,
}
impl Shim {
    fn attach(&self, mut pipe: File, single: bool) -> Result<File> {
        let pid = verify_peer(&pipe, false, "neo-broker.exe")?;
        let mut h = self.hello.clone();
        h["single"] = json!(single);
        h["state"] = json!(self.cfg.state_id());
        send(&mut pipe, &h)?;
        let ack = receive(&mut pipe)?;
        ensure!(
            ack["pid"] == pid
                && ack["protocol_ver"] == neo_protocol::VERSION
                && ack["state"] == h["state"]
                && (h["shared_host"] != true || ack["shared_host"] == true),
            "bad handshake"
        );
        Ok(pipe)
    }
    fn start_or_connect(&self, single: bool) -> Result<File> {
        match self.cfg.connect_wait(Duration::from_millis(150)) {
            Ok(file) => return self.attach(file, single),
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e.into()),
        }
        let start = Instant::now();
        let mut cmd = Command::new(sibling("neo-broker.exe")?);
        if neo_protocol::settings::current()?.is_none() {
            if let Some(name) = &self.cfg.suffix {
                cmd.args(["--pipe-name", name]);
            }
            let parent = self.cfg.state.parent().context("state path")?;
            cmd.arg("--state-dir").arg(parent);
            if self.cfg.core_only {
                cmd.arg("--core-only");
            }
        }
        for pair in env::args_os().collect::<Vec<_>>().windows(2) {
            if pair[0] == "--config"
                || pair[0] == "--profile-dir"
                || pair[0] == "--browser-exe"
                || pair[0] == "--browser-sha256"
            {
                cmd.args(pair);
            }
        }
        // A persistent broker must never inherit host pipes.
        use std::os::windows::io::AsRawHandle;
        use windows_sys::Win32::Foundation::{
            HANDLE_FLAG_INHERIT, INVALID_HANDLE_VALUE, SetHandleInformation,
        };
        for handle in [
            io::stdin().as_raw_handle(),
            io::stdout().as_raw_handle(),
            io::stderr().as_raw_handle(),
        ] {
            if !handle.is_null()
                && handle != INVALID_HANDLE_VALUE
                && unsafe { SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0) } == 0
            {
                return Err(io::Error::last_os_error().into());
            }
        }
        let mut child = cmd
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(0x08000000)
            .spawn()?;
        let budget = Duration::from_secs(2);
        while start.elapsed() < budget {
            match self
                .cfg
                .connect_wait(budget.saturating_sub(start.elapsed()))
            {
                Ok(f) => return self.attach(f, single),
                Err(e) if matches!(e.raw_os_error(), Some(2 | 231)) => {
                    if child.try_wait()?.is_some() {
                        bail!("broker failed")
                    };
                    std::thread::park_timeout(Duration::from_millis(1));
                }
                Err(e) => return Err(e.into()),
            }
        }
        bail!("broker startup deadline")
    }
    fn call(&self, r: &Value) -> Result<Value> {
        let read = readonly(r);
        let buf = frame(r)?;
        for attempt in 0..=usize::from(read) {
            // Serialize write admission with upgrade, never the reply.
            // After a handoff every idle pipe may be stale. Retry on a fresh one.
            let cached = (read && attempt == 0)
                .then(|| self.idle.lock().unwrap_or_else(|e| e.into_inner()).pop())
                .flatten();
            let reserve = || spawn_lock(&self.cfg);
            let gate = cached.is_none().then(reserve).transpose()?;
            let mut pipe = match cached {
                Some(f) => f,
                None => self.start_or_connect(!read)?,
            };
            if !read && self.cfg.suffix.is_some() && r["params"]["arguments"]["action"] == "submit"
            {
                eprintln!("submit frame attempt pid={}", std::process::id());
            }
            let clock = Instant::now();
            let written = pipe.write_all(&buf);
            drop(gate);
            let reply = written.map_err(Into::into).and_then(|_| receive(&mut pipe));
            match reply {
                Ok(mut response) if response["id"] == r["id"] && response["jsonrpc"] == "2.0" => {
                    if self.cfg.suffix.is_some()
                        && r["params"]["name"] == "tabs"
                        && r["params"]["arguments"]["action"] == "list"
                        && response["result"].is_object()
                    {
                        response["result"]["_meta"]["shim_broker_us"] =
                            json!(clock.elapsed().as_micros());
                    }
                    if read {
                        let mut idle = self.idle.lock().unwrap_or_else(|e| e.into_inner());
                        if idle.len() < 4 {
                            idle.push(pipe);
                        }
                    }
                    return Ok(response);
                }
                _ if !read => return Ok(err(&r["id"], -32002, "DISPATCH_OUTCOME_UNKNOWN")),
                _ if attempt == 0 => continue,
                _ => bail!("read transport"),
            }
        }
        bail!("read retry limit")
    }
    fn answer(&self, r: &Value) -> Value {
        self.call(r)
            .unwrap_or_else(|_| err(&r["id"], -32001, "BROKER_UNAVAILABLE"))
    }
    fn stop(&self) -> Result<Value> {
        let gate = spawn_lock(&self.cfg)?;
        let f = match self.cfg.connect_wait(Duration::from_millis(150)) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                return Ok(
                    json!({"running":false,"closed":0,"cleanupVerified":false,"warning":"BROKER_ABSENT"}),
                );
            }
            other => other?,
        };
        let mut f = self.attach(f, true)?;
        send(
            &mut f,
            &json!({"jsonrpc":"2.0","id":1,"method":"session.drain_and_cleanup"}),
        )?;
        drop(gate);
        let result = receive(&mut f)?;
        ensure!(result["result"].is_object(), "cleanup unavailable");
        Ok(result["result"].clone())
    }
}
fn next(input: &mut impl BufRead) -> Result<Option<Value>> {
    loop {
        let mut line = Vec::new();
        let mut frame = input.by_ref().take(neo_protocol::LIMIT as u64 + 1);
        let len = frame.read_until(b'\n', &mut line)?;
        if len == 0 {
            return Ok(None);
        }
        ensure!(len <= neo_protocol::LIMIT, "stdio frame limit");
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        let error = match serde_json::from_slice::<Value>(&line) {
            Err(_) => err(&Value::Null, -32700, "invalid JSON"),
            Ok(r) if r["jsonrpc"] != "2.0" || !r["method"].is_string() => {
                err(&Value::Null, -32600, "invalid request")
            }
            Ok(r) if r.get("id").is_none() => continue,
            Ok(r) => return Ok(Some(r)),
        };
        output(&error)?;
    }
}
fn output(answer: &Value) -> io::Result<()> {
    let mut out = io::stdout().lock();
    writeln!(out, "{answer}")?;
    out.flush()
}
fn main() -> Result<()> {
    let args: Vec<_> = env::args().collect();
    let arg = |flag: &str| args.windows(2).find(|p| p[0] == flag).map(|p| p[1].clone());
    let has = |flag: &str| args.iter().any(|s| s == flag);
    let supplied = arg("--task-id");
    ensure!(!has("--task-id") || supplied.is_some(), "task ID missing");
    let source = supplied
        .or_else(|| env::var("CODEX_THREAD_ID").ok())
        .or_else(|| env::var("AGY_CONVERSATION_ID").ok());
    let shared = has("--shared-host");
    let stop = has("--stop-hook");
    let provisional = !shared && source.is_none();
    let task = source
        .as_deref()
        .map(Uuid::parse_str)
        .transpose()?
        .unwrap_or_else(Uuid::new_v4);
    ensure!(!task.is_nil(), "nil task");
    let kind = arg("--client").unwrap_or_else(|| "codex".into());
    ensure!(matches!(kind.as_str(), "codex" | "agy"), "client");
    ensure!(
        !shared
            || (kind == "agy"
                && !stop
                && source.is_none()
                && env::var_os("CODEX_THREAD_ID").is_none()
                && env::var_os("AGY_CONVERSATION_ID").is_none()
                && args.iter().filter(|s| *s == "--client").count() == 1),
        "invalid shared host"
    );
    let mut shim = Shim {
        cfg: Config::parse()?,
        idle: Mutex::default(),
        hello: json!({"client_kind":kind,"shared_host":shared,"provisional":provisional,"task_id":task.to_string(),"shim_pid":std::process::id(),"protocol_ver":neo_protocol::VERSION}),
    };
    if stop {
        let summary = shim
            .stop()
            .unwrap_or_else(|_| json!({"cleanupVerified":false,"reason":"broker_unavailable"}));
        println!("{summary}");
        return Ok(());
    }
    let mut input = io::stdin().lock();
    while shim.hello["provisional"] == true {
        let Some(r) = next(&mut input)? else {
            return Ok(());
        };
        let answer = shim.answer(&r);
        let data = &answer["result"]["structuredContent"];
        if r["method"] == "tools/call"
            && r["params"]["name"] == "workspace_cleanup"
            && r["params"]["arguments"]["action"] == "begin"
            && data["bound"] == true
        {
            ensure!(data["task_id"].is_string(), "missing confirmed task");
            shim.hello["task_id"] = data["task_id"].clone();
            shim.hello["provisional"] = json!(false);
            shim.idle = Mutex::default();
        }
        output(&answer)?;
    }
    const MAX_IN_FLIGHT: usize = 32;
    // A rendezvous channel adds workers only under load. Scope joins on EOF.
    let (tx, rx) = mpsc::sync_channel::<Value>(0);
    let queue = Mutex::new(rx);
    let failed = std::sync::atomic::AtomicBool::new(false);
    use std::sync::atomic::Ordering::Relaxed;
    std::thread::scope(|scope| -> Result<()> {
        let sender = tx;
        let mut workers = 0;
        while let Some(r) = next(&mut input)? {
            ensure!(!failed.load(Relaxed), "stdout closed");
            if let Err(mpsc::TrySendError::Full(r)) = sender.try_send(r) {
                if workers < MAX_IN_FLIGHT {
                    workers += 1;
                    std::thread::Builder::new().spawn_scoped(scope, || {
                        loop {
                            let job = queue.lock().unwrap_or_else(|e| e.into_inner()).recv();
                            let Ok(req) = job else { break };
                            if output(&shim.answer(&req)).is_err() {
                                failed.store(true, Relaxed);
                            }
                        }
                    })?;
                }
                sender.send(r)?;
            }
        }
        Ok(())
    })?;
    ensure!(!failed.load(Relaxed), "stdout closed");
    Ok(())
}
