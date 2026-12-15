#![windows_subsystem = "windows"]
use anyhow::{Result, bail, ensure};
use neo_protocol::{err, frame, local::*, readonly, receive, send};
use serde_json::{Value, json};
use std::{
    env,
    fs::File,
    io::{self, BufRead, Read, Write},
    os::windows::process::CommandExt,
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use uuid::Uuid;

struct Shim {
    cfg: Config,
    hello: Value,
    pipe: Option<File>,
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
            ack["pid"] == pid && ack["protocol_ver"] == neo_protocol::VERSION,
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
            cmd.arg("--state-dir").arg(
                self.cfg
                    .state
                    .parent()
                    .ok_or_else(|| anyhow::anyhow!("state path"))?,
            );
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
        // The broker outlives this shim. Inheriting host pipes would keep
        // clients waiting for EOF even after the shim itself has exited.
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
        while start.elapsed() < Duration::from_millis(150) {
            match self
                .cfg
                .connect_wait(Duration::from_millis(150).saturating_sub(start.elapsed()))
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
    fn call(&mut self, r: &Value) -> Result<Value> {
        let read = readonly(r);
        let buf = frame(r)?;
        for attempt in 0..=usize::from(read) {
            // Take the same mutex as --upgrade before admitting writes. Make a
            // fresh connection for a write rather than testing a stale pipe.
            let gate = if !read || self.pipe.is_none() {
                Some(spawn_lock(&self.cfg)?)
            } else {
                None
            };
            if !read || self.pipe.is_none() {
                self.pipe = Some(self.start_or_connect(!read)?);
            }
            let mut pipe = self.pipe.take().ok_or_else(|| anyhow::anyhow!("no pipe"))?;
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
                    // Only a broker-confirmed begin may change the next handshake.
                    // The request loop is serial and begin never uses a cached read pipe.
                    if r["method"] == "tools/call"
                        && r["params"]["name"] == "workspace_cleanup"
                        && r["params"]["arguments"]["action"] == "begin"
                        && self.hello["provisional"] == true
                        && response["result"]["structuredContent"]["bound"] == true
                    {
                        let next = &response["result"]["structuredContent"]["task_id"];
                        ensure!(next.is_string(), "missing confirmed task");
                        self.hello["task_id"] = next.clone();
                        self.hello["provisional"] = json!(false);
                    }
                    if read {
                        self.pipe = Some(pipe);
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
fn main() -> Result<()> {
    let args: Vec<_> = env::args().collect();
    let arg = |flag: &str| args.windows(2).find(|p| p[0] == flag).map(|p| p[1].clone());
    let supplied = arg("--task-id");
    ensure!(
        !args.iter().any(|s| s == "--task-id") || supplied.is_some(),
        "task ID missing"
    );
    let source = supplied
        .or_else(|| env::var("CODEX_THREAD_ID").ok())
        .or_else(|| env::var("AGY_CONVERSATION_ID").ok());
    let provisional = source.is_none();
    let task = source
        .as_deref()
        .map(Uuid::parse_str)
        .transpose()?
        .unwrap_or_else(Uuid::new_v4);
    ensure!(!task.is_nil(), "nil task");
    let kind = arg("--client").unwrap_or_else(|| "codex".into());
    ensure!(matches!(kind.as_str(), "codex" | "agy"), "client");
    let mut shim = Shim {
        cfg: Config::parse()?,
        pipe: None,
        hello: json!({"client_kind":kind,"provisional":provisional,"task_id":task.to_string(),"shim_pid":std::process::id(),"protocol_ver":neo_protocol::VERSION}),
    };
    if args.iter().any(|s| s == "--stop-hook") {
        let summary = shim
            .stop()
            .unwrap_or_else(|_| json!({"cleanupVerified":false,"reason":"broker_unavailable"}));
        println!("{summary}");
        return Ok(());
    }
    let mut input = io::stdin().lock();
    let mut out = io::stdout().lock();
    loop {
        let mut line = Vec::new();
        let len = input
            .by_ref()
            .take(neo_protocol::LIMIT as u64 + 1)
            .read_until(b'\n', &mut line)?;
        if len == 0 {
            return Ok(());
        }
        ensure!(len <= neo_protocol::LIMIT, "stdio frame limit");
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        let answer = match serde_json::from_slice::<Value>(&line) {
            Err(_) => err(&Value::Null, -32700, "invalid JSON"),
            Ok(r) if r["jsonrpc"] != "2.0" || !r["method"].is_string() => {
                err(&Value::Null, -32600, "invalid request")
            }
            Ok(r) if r.get("id").is_none() => continue,
            Ok(r) => shim
                .call(&r)
                .unwrap_or_else(|_| err(&r["id"], -32001, "BROKER_UNAVAILABLE")),
        };
        writeln!(out, "{answer}")?;
        out.flush()?;
    }
}
