#![windows_subsystem = "windows"]
use anyhow::{Result, bail, ensure};
use neo_protocol::{err, frame, local::*, readonly, receive, send};
use serde_json::{Value, json};
use std::{
    env,
    fs::File,
    io::{self, BufRead, Read, Write},
    sync::{
        Mutex,
        atomic::{AtomicUsize, Ordering},
        mpsc,
    },
    time::{Duration, Instant},
};
use uuid::Uuid;

struct Shim {
    cfg: Config,
    hello: Value,
    idle: Mutex<Vec<File>>,
}
impl Shim {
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
            let mut gate = cached.is_none().then(reserve).transpose()?;
            let mut pipe = match cached {
                Some(f) => f,
                None => {
                    let cleanup = r["method"] == "session.drain_and_cleanup"
                        || (r["params"]["name"] == "workspace_cleanup"
                            && r["params"]["arguments"]["action"] == "check");
                    let connect = || connect_broker(&self.cfg, &self.hello, !read, cleanup);
                    match connect() {
                        Err(e) if e.to_string() == "DRAINING" => {
                            // No request bytes have been sent. Never wait for
                            // handoff while owning the admission mutex.
                            drop(gate);
                            let _upgrade = upgrade_lock(&self.cfg)?;
                            gate = Some(reserve()?);
                            connect()?
                        }
                        f => f?,
                    }
                }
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
            .unwrap_or_else(|e| transport_error(&r["id"], e))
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
        let mut f = attach(&self.cfg, &self.hello, f, true, true)?;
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
#[test]
fn shim_size_budget() {
    assert!(include_str!("main.rs").lines().count() <= 300);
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
    let limit = if shared { 64 } else { 32 };
    let active = AtomicUsize::new(0);
    let failed = std::sync::atomic::AtomicBool::new(false);
    use Ordering::Relaxed;
    // A bounded queue and an independent in-flight counter avoid the
    // rendezvous race between a worker completing and polling for more work.
    let (tx, rx) = mpsc::sync_channel::<Value>(limit);
    let queue = Mutex::new(rx);
    std::thread::scope(|scope| -> Result<()> {
        let sender = tx;
        let mut workers = 0;
        while let Some(r) = next(&mut input)? {
            ensure!(!failed.load(Relaxed), "stdout closed");
            let count = active.fetch_add(1, Relaxed) + 1;
            if count > limit && shared {
                active.fetch_sub(1, Relaxed);
                output(&err(&r["id"], -32009, "SHIM_OVERLOADED"))?;
                continue;
            }
            if workers < count && workers < limit {
                workers += 1;
                std::thread::Builder::new().spawn_scoped(scope, || {
                    loop {
                        let job = queue.lock().unwrap_or_else(|e| e.into_inner()).recv();
                        let Ok(req) = job else { break };
                        let answer = shim.answer(&req);
                        active.fetch_sub(1, Relaxed);
                        if output(&answer).is_err() {
                            failed.store(true, Relaxed);
                        }
                    }
                })?;
            }
            sender.send(r)?;
        }
        Ok(())
    })?;
    ensure!(!failed.load(Relaxed), "stdout closed");
    Ok(())
}
