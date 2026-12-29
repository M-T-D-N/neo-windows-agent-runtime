#![windows_subsystem = "windows"]
mod diagnostic;
use anyhow::{Result, ensure};
use neo_protocol::{LIMIT, VERSION, canonical, err, frame, local::*, ok, send, tool};
use neo_store::{Event, Job, Store};
use serde_json::{Value, json};
use std::{env, fs::File, os::windows::fs::OpenOptionsExt, sync::Arc, time::Duration};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::windows::named_pipe::NamedPipeServer as Pipe,
    sync::{Mutex, watch},
    task::JoinSet,
    time::timeout,
};
use uuid::Uuid;
use windows_sys::Win32::{Foundation::*, System::Threading::*};
const DEADLINE: Duration = Duration::from_secs(5);

fn listen(c: &Config, first: bool) -> Result<Pipe> {
    use windows_sys::Win32::{Storage::FileSystem::*, System::Pipes::*};
    let d = Descriptor::new(&c.sid)?;
    let attr = d.attrs();
    let access = PIPE_ACCESS_DUPLEX
        | FILE_FLAG_OVERLAPPED
        | if first {
            FILE_FLAG_FIRST_PIPE_INSTANCE
        } else {
            0
        };
    let mode = PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS;
    // The ACL is copied synchronously. Tokio takes ownership of the handle.
    let raw = unsafe {
        CreateNamedPipeW(
            wide(&c.pipe).as_ptr(),
            access,
            mode,
            PIPE_UNLIMITED_INSTANCES,
            65536,
            65536,
            0,
            &attr,
        )
    };
    if raw == INVALID_HANDLE_VALUE {
        return Err(std::io::Error::last_os_error().into());
    }
    let pipe = unsafe { Pipe::from_raw_handle(raw) }?;
    if first && c.test_pipe() {
        eprintln!("CreateNamedPipeW ok mode={mode} pid={}", std::process::id());
    }
    Ok(pipe)
}
async fn read(p: &mut Pipe) -> Result<Value> {
    let first = p.read_u8().await?;
    read_tail(p, first).await
}
async fn read_tail(p: &mut Pipe, first: u8) -> Result<Value> {
    let mut b = [first, 0, 0, 0];
    p.read_exact(&mut b[1..]).await?;
    let n = u32::from_le_bytes(b) as usize;
    ensure!((1..=LIMIT).contains(&n), "bad length");
    let mut b = vec![0; n];
    timeout(DEADLINE, p.read_exact(&mut b)).await??;
    Ok(serde_json::from_slice(&b)?)
}
async fn reply(p: &mut Pipe, v: Value) -> Result<()> {
    timeout(DEADLINE, p.write_all(&frame(&v)?)).await??;
    Ok(())
}
type Db = Arc<Mutex<Store>>;
#[derive(Clone, Copy)]
struct Mode {
    fixture: bool,
    test: bool,
    core: bool,
    generation: i64,
}
async fn work(db: &Db, task: &str, r: &Value, mode: Mode) -> Result<Value> {
    let id = &r["id"];
    let a = &r["params"]["arguments"];
    let invalid = || err(id, -32602, "invalid work item");
    let (Some(key), Some(work), Some(action)) = (
        a["idempotency_key"].as_str(),
        a["work_key"].as_str(),
        a["action"].as_str(),
    ) else {
        return Ok(invalid());
    };
    let job = Job { task, key, work };
    if !job.valid() {
        return Ok(invalid());
    }
    if mode.test
        && action == "prepare"
        && let Some(ms) = a["_delay_ms"].as_u64()
    {
        eprintln!("prepare admitted {key}");
        tokio::time::sleep(Duration::from_millis(ms.min(4500))).await;
    }
    let mut s = db.lock().await;
    match action {
        "status" => {}
        "prepare" => s.prepare(&job).await?,
        "submit" => {
            let state = s.status(&job).await?.0;
            if state != "VERIFIED" {
                if state != "PREPARED" {
                    return Ok(err(id, -32004, "work pending or terminal"));
                }
                if !mode.fixture {
                    return Ok(err(id, -32005, "BROWSER_ADAPTER_NOT_ATTACHED"));
                }
                s.transition(&job, Event::Begin).await?;
                drop(s);
                // The crash probe never sends anything to a browser.
                tokio::time::sleep(Duration::from_secs(4)).await;
                db.lock().await.transition(&job, Event::Lost).await?;
                return Ok(err(id, -32004, "fixture deadline"));
            }
        }
        "reconcile" => return Ok(err(id, -32005, "BROWSER_ADAPTER_NOT_ATTACHED")),
        _ => return Ok(invalid()),
    }
    let (state, remote) = s.status(&job).await?;
    Ok(tool(id, json!({"state":state,"remote_object_id":remote})))
}
fn failure(id: &Value, e: anyhow::Error) -> Value {
    match e.downcast_ref::<sqlx::Error>() {
        Some(sqlx::Error::RowNotFound) => err(id, -32006, "work item missing or owned elsewhere"),
        Some(sqlx::Error::Database(d)) if d.is_unique_violation() => {
            err(id, -32006, "duplicate work item")
        }
        _ if e.is::<neo_store::Conflict>() => err(id, -32006, "work item conflict"),
        _ if e.is::<neo_store::Barrier>() => err(id, -32004, "work barrier rejected"),
        _ => err(id, -32603, "internal storage or protocol failure"),
    }
}
fn anonymous_read(r: &Value) -> bool {
    let params = &r["params"];
    let a = &params["arguments"];
    neo_protocol::readonly(r)
        && !["lease_id", "leases"].iter().any(|k| a.get(k).is_some())
        && !a["targets"]
            .as_array()
            .is_some_and(|items| items.iter().any(|t| t.get("lease_id").is_some()))
        && matches!(
            canonical(params["name"].as_str().unwrap_or_default()),
            "browser_status"
                | "tabs"
                | "session.drain_and_cleanup"
                | "read"
                | "snapshot"
                | "extract_many"
                | "wait_event"
                | "capture"
        )
}

// Codex validates MCP text against the Stop hook schema. Keep the full
// structured report for clients, including preserved leases and warnings.
fn codex_stop_result(mut response: Value) -> Value {
    let result = &mut response["result"];
    let report = &result["structuredContent"];
    if report["cleanupVerified"] != true {
        result["isError"] = json!(true);
        result["content"][0]["text"] = json!("Neo cleanup could not be verified");
        return response;
    }
    let output = if report.get("warning").is_some() || report["reconcile"].as_u64().unwrap_or(0) > 0
    {
        json!({"systemMessage":"Neo preserved pending work. Check workspace_cleanup inventory before continuing."})
    } else {
        json!({})
    };
    result["content"][0]["text"] = json!(output.to_string());
    response
}

#[test]
fn stop_output_preserves_report_and_flags_unverified_cleanup() -> Result<()> {
    for report in [
        json!({"cleanupVerified":true,"closed":1}),
        json!({"cleanupVerified":true,"warning":"SUBMITTING"}),
        json!({"cleanupVerified":true,"reconcile":1}),
        json!({"cleanupVerified":false}),
        json!({}),
    ] {
        let reply = codex_stop_result(tool(&json!(1), report.clone()));
        let result = &reply["result"];
        assert_eq!(result["structuredContent"], report);
        assert_eq!(result["isError"], report["cleanupVerified"] != true);
        if result["isError"] == false {
            let output: Value =
                serde_json::from_str(result["content"][0]["text"].as_str().unwrap_or_default())?;
            if report.get("closed").is_some() {
                assert_eq!(output, json!({}));
            } else {
                assert!(output["systemMessage"].is_string());
            }
        }
    }
    Ok(())
}

async fn router(
    db: &Db,
    task: &str,
    r: &Value,
    hello: &Value,
    mode: Mode,
    hub: Option<&Arc<neo_cdp::Hub>>,
) -> Result<Value> {
    let id = &r["id"];
    if r["jsonrpc"] != "2.0" || !(id.is_number() || id.is_string()) {
        return Ok(err(id, -32600, "invalid request"));
    }
    if let Some(v) = neo_protocol::bootstrap(r, mode.generation, mode.core) {
        return Ok(v);
    }
    let p = &r["params"];
    let a = &p["arguments"];
    let method = r["method"].as_str().unwrap_or_default();
    if !matches!(method, "tools/call" | "session.drain_and_cleanup") {
        return Ok(err(id, -32601, "unknown method"));
    }
    let name = p["name"].as_str().unwrap_or_default();
    if method == "tools/call" && (name.is_empty() || p.get("arguments").is_some() && !a.is_object())
    {
        return Ok(err(id, -32602, "invalid tool params"));
    }
    let shared = hello["shared_host"] == true;
    let provisional = hello["provisional"] == true;
    let compat = method == "tools/call" && name == "workspace_cleanup";
    let action = a["action"].as_str();
    let requested = if method == "tools/call" && a.get("task_id").is_some() {
        match a["task_id"]
            .as_str()
            .and_then(|s| Uuid::parse_str(s).ok())
            .filter(|u| !u.is_nil())
        {
            Some(id) => Some(id.to_string()),
            None => return Ok(err(id, -32602, "invalid task_id")),
        }
    } else {
        None
    };
    let effective = requested.as_deref().unwrap_or(task);
    // Dedicated hooks can target an explicit task without rebinding the pipe.
    if shared {
        if requested.is_none() && !anonymous_read(r) {
            return Ok(err(id, -32602, "TASK_ID_REQUIRED"));
        }
    } else if task != effective && !(compat && matches!(action, Some("begin" | "check" | "finish")))
    {
        return Ok(err(id, -32006, "TASK_SCOPE_MISMATCH"));
    }
    // Older hosts can still have the retired alias in their tool cache.
    // Do not send expressions to the browser or misreport an adapter outage.
    if method == "tools/call" && name == "evaluate" {
        return Ok(err(
            id,
            -32602,
            "UNSUPPORTED_TOOL: evaluate. Use read, snapshot, extract_many or supported run_plan steps.",
        ));
    }
    let target = if method == "tools/call" {
        canonical(name)
    } else {
        "cleanup"
    };
    if !neo_protocol::allows_dialog_policy(target, a) {
        return Ok(err(id, -32602, "INVALID_DIALOG_POLICY"));
    }
    if compat && action == Some("begin") {
        let mut store = db.lock().await;
        if !shared && task != effective {
            let old = store.summary(task).await?;
            if !provisional || old["active"] != 0 || old["submitting"] != 0 || old["reconcile"] != 0
            {
                return Ok(err(id, -32006, "task binding in use"));
            }
        }
        let mut v = store.summary(effective).await?;
        v["task_id"] = json!(effective);
        if let Some(h) = hub
            && let (Some(dst), Some(src)) = (v.as_object_mut(), h.status().as_object())
        {
            dst.extend(src.clone())
        }
        if shared {
            v["shared_host"] = json!(true);
        }
        v["bound"] = json!(!provisional || requested.is_some());
        v["closed"] = json!(0);
        v["cleanupVerified"] = json!(v["clean_ephemeral"] == 0);
        return Ok(tool(id, v));
    }
    let task = effective;
    let success = |v| {
        let reply = tool(id, v);
        if compat
            && action == Some("check")
            && hello["client_kind"] == "codex"
            && a["stop_hook_active"].is_boolean()
        {
            codex_stop_result(reply)
        } else {
            reply
        }
    };
    if let Some(h) = hub {
        let cleanup = method == "session.drain_and_cleanup"
            || (compat && matches!(action, Some("check" | "finish")));
        if cleanup
            || matches!(
                target,
                "tabs"
                    | "act"
                    | "read"
                    | "snapshot"
                    | "capture"
                    | "navigate"
                    | "transfer"
                    | "extract_many"
                    | "wait_event"
            )
            || name == "run_plan"
            || (target == "work_item"
                && matches!(a["action"].as_str(), Some("submit" | "reconcile")))
        {
            let mut args = a.clone();
            if args.is_object() {
                match name {
                    "upload" | "download" => args["action"] = json!(name),
                    "diff" => args["mode"] = json!("diff"),
                    "screenshot" | "pdf" => args["format"] = json!(name),
                    _ => {}
                }
            }
            if mode.test && target == "extract_many" && args["require_nonempty"] == true {
                eprintln!("stream extract admitted");
            }
            let result = h
                .call(task, if cleanup { "cleanup" } else { target }, &args)
                .await;
            return Ok(match result {
                Ok(v) if v["ok"] == false => tool(id, v),
                Ok(v) if v.get("code").is_some() => {
                    let tag = v["code"].as_str().unwrap_or("BROWSER_OPERATION_FAILED");
                    let mut res = err(
                        id,
                        if tag.starts_with("DIALOG_") {
                            -32008
                        } else {
                            -32007
                        },
                        tag,
                    );
                    res["error"]["data"] = v;
                    res
                }
                Ok(v) if method == "session.drain_and_cleanup" => ok(id, v),
                Ok(v) => success(v),
                Err(e) => {
                    let message = e.to_string();
                    let tag = if message.len() < 60
                        && message.chars().all(|c| c.is_ascii_uppercase() || c == '_')
                    {
                        message.as_str()
                    } else {
                        "BROWSER_OPERATION_FAILED"
                    };
                    let mut res = err(
                        id,
                        match tag {
                            "CONFLICT" => -32006,
                            "WORK_BARRIER_REJECTED" => -32004,
                            "INVALID_PARAMS" => -32602,
                            _ => -32007,
                        },
                        tag,
                    );
                    res["error"]["data"]["code"] = json!(tag);
                    if target == "act" {
                        res["error"]["data"]["dispatched"] = json!(false)
                    }
                    res
                }
            });
        }
    }
    if method == "session.drain_and_cleanup" || name == "workspace_cleanup" {
        if method == "tools/call"
            && !matches!(a["action"].as_str(), Some("check" | "finish" | "inventory"))
        {
            return Ok(err(id, -32602, "unsupported cleanup action"));
        }
        if let Some(h) = hub {
            h.try_attach_existing().await;
            h.sync_active(db).await?;
        }
        let mut v = db.lock().await.summary(task).await?;
        v["closed"] = json!(0);
        v["cleanupVerified"] = json!(
            (compat && matches!(action, Some("check" | "finish"))) || v["clean_ephemeral"] == 0
        );
        if compat {
            v["task_id"] = json!(task);
        }
        if v["submitting"] != 0 {
            v["warning"] = json!("SUBMITTING")
        }
        return Ok(if method == "tools/call" {
            success(v)
        } else {
            ok(id, v)
        });
    }
    match target {
        "browser_status" => {
            if let Some(h) = hub {
                h.try_attach_existing().await;
                h.sync_active(db).await?;
            }
            let mut v = db.lock().await.summary(task).await?;
            v["pid"] = json!(std::process::id());
            v["version"] = json!(env!("CARGO_PKG_VERSION"));
            if let Some(h) = hub
                && let (Some(dst), Some(src)) = (v.as_object_mut(), h.status().as_object())
            {
                dst.extend(src.clone())
            }
            if hub.is_none() {
                v["browser_attached"] = json!(false);
                v["reattaching"] = json!(false);
                v["browser_pid"] = Value::Null;
                v["browser_generation"] = Value::Null;
                v["targets"] = json!(0);
                v["crashed_targets"] = json!(0);
                v["detached_reason"] = json!("NOT_CONFIGURED");
            }
            Ok(tool(id, v))
        }
        "work_item" if name == "name_session" => {
            Ok(err(id, -32005, "BROWSER_ADAPTER_NOT_ATTACHED"))
        }
        "work_item" => work(db, task, r, mode).await,
        n if neo_protocol::catalog().iter().any(|t| t["name"] == n) => {
            Ok(err(id, -32005, "BROWSER_ADAPTER_NOT_ATTACHED"))
        }
        _ => Ok(err(id, -32601, "unknown tool")),
    }
}
fn valid_hello(hello: &Value, pid: u32, state_id: &str) -> bool {
    hello["shim_pid"] == pid
        && hello["protocol_ver"] == VERSION
        && hello["state"] == state_id
        && (hello["shared_host"] != true
            || (hello["client_kind"] == "agy" && hello["provisional"] != true))
}
#[test]
fn handshake_binding() {
    let hello = json!({"shim_pid":12,"protocol_ver":VERSION,"state":"A"});
    assert!(valid_hello(&hello, 12, "A"));
    assert!(!valid_hello(&hello, 13, "A"));
    assert!(!valid_hello(&hello, 12, "B"));
    let mut shared = hello.clone();
    shared["shared_host"] = json!(true);
    for kind in ["codex", "admin", "agy"] {
        shared["client_kind"] = json!(kind);
        assert_eq!(valid_hello(&shared, 12, "A"), kind == "agy");
    }
    shared["provisional"] = json!(true);
    assert!(!valid_hello(&shared, 12, "A"));
    let mut wrong = hello;
    wrong["protocol_ver"] = json!(VERSION + 1);
    assert!(!valid_hello(&wrong, 12, "A"));
}
async fn serve(
    mut p: Pipe,
    db: Db,
    drain: tokio::sync::mpsc::Sender<Pipe>,
    mut stop: watch::Receiver<bool>,
    mode: Mode,
    state_id: String,
    hub: Option<Arc<neo_cdp::Hub>>,
) -> Result<()> {
    let draining = *stop.borrow();
    let hello = timeout(DEADLINE, read(&mut p)).await??;
    let admin = hello["client_kind"] == "admin";
    let (mut p, pid) = tokio::task::spawn_blocking(move || -> Result<_> {
        let pid = verify_peer(
            &p,
            true,
            if admin {
                "neo-broker.exe"
            } else {
                "neo-shim.exe"
            },
        )?;
        Ok((p, pid))
    })
    .await??;
    ensure!(
        hello["shim_pid"] == pid && hello["state"] == state_id,
        "peer mismatch"
    );
    if !valid_hello(&hello, pid, &state_id) {
        if !admin {
            reply(&mut p,json!({"protocol_ver":VERSION,"version":env!("CARGO_PKG_VERSION"),"pid":std::process::id(),"state":state_id,"shared_host":false,"rejected":true})).await?;
            let _ = timeout(DEADLINE, p.read_u8()).await;
        }
        anyhow::bail!("incompatible handshake")
    }
    if admin {
        if hello["action"] == "ready" {
            reply(&mut p, json!({"pid":std::process::id(),"ready":!draining})).await?;
            let _ = timeout(DEADLINE, p.read_u8()).await;
            return Ok(());
        }
        ensure!(hello["action"] == "drain", "invalid control");
        ensure!(!draining, "already draining");
        drain.try_send(p).map_err(|_| anyhow::anyhow!("busy"))?;
        return Ok(());
    }
    ensure!(
        matches!(hello["client_kind"].as_str(), Some("codex" | "agy")),
        "client"
    );
    let single = hello["single"] == true;
    let refuse = draining && !(single && hello["cleanup"] == true);
    let task = Uuid::parse_str(hello["task_id"].as_str().unwrap_or_default())?;
    ensure!(!task.is_nil(), "nil task");
    let task = task.to_string();
    reply(
        &mut p,
        json!({"protocol_ver":VERSION,"version":env!("CARGO_PKG_VERSION"),"pid":std::process::id(),"state":state_id,"shared_host":hello["shared_host"] == true,"draining":refuse}),
    )
    .await?;
    if refuse {
        // Keep the named pipe alive until the peer reads the drain notice.
        let mut byte = [0; 1];
        ensure!(
            timeout(DEADLINE, p.read(&mut byte)).await?? == 0,
            "extra frame"
        );
        return Ok(());
    }
    // A single-frame connection is admitted under the spawn mutex before
    // drain can start. Never cancel a reserved write, even before the first byte.
    loop {
        let r = if single {
            timeout(DEADLINE, read(&mut p)).await??
        } else {
            let first =
                tokio::select! {biased; v=p.read_u8()=>v?,_=stop.wait_for(|v|*v)=>return Ok(())};
            timeout(DEADLINE, read_tail(&mut p, first)).await??
        };
        if draining {
            ensure!(
                r["method"] == "session.drain_and_cleanup"
                    || (r["method"] == "tools/call"
                        && r["params"]["name"] == "workspace_cleanup"
                        && r["params"]["arguments"]["action"] == "check"),
                "not cleanup"
            );
        }
        ensure!(single || neo_protocol::readonly(&r), "unreserved mutation");
        let started = std::time::Instant::now();
        let request = router(&db, &task, &r, &hello, mode, hub.as_ref());
        // One outstanding request per shim pipe. Abandon only passive download
        // waits on disconnect; never cancel a dispatched write on transport loss.
        let answer = if !single
            && r["method"] == "tools/call"
            && r["params"]["name"] == "wait_event"
            && r["params"]["arguments"]["event"] == "download_done"
        {
            tokio::select! {
                result=request=>result,
                _=p.read_u8()=>return Ok(()),
            }
        } else {
            request.await
        }
        .unwrap_or_else(|e| failure(&r["id"], e));
        if let Some(error) = answer.get("error") {
            let tag = diagnostic::ErrorTag::classify(error);
            diagnostic::record(diagnostic::Event::RequestFailed(tag), started);
        }
        reply(&mut p, answer).await?;
        if single {
            // Wait for the client to consume the response and close its end.
            let mut byte = [0; 1];
            ensure!(
                timeout(DEADLINE, p.read(&mut byte)).await?? == 0,
                "extra frame"
            );
            return Ok(());
        }
        if *stop.borrow() {
            return Ok(());
        }
    }
}

fn request_drain(c: &Config, upgrade: bool) -> Result<(SpawnLock, Option<Pipe>)> {
    let mut gate = Some(spawn_lock(c)?);
    let expected = env::args()
        .skip_while(|a| a != "--expected-owner")
        .nth(1)
        .map(|v| v.parse::<u32>())
        .transpose()?;
    ensure!(
        expected.is_some() || !env::args().any(|a| a == "--expected-owner"),
        "missing owner"
    );
    let mut p = match c.connect_wait(Duration::from_millis(150)) {
        Err(e) if upgrade && e.kind() == std::io::ErrorKind::NotFound => {
            ensure!(expected.is_none_or(|id| id == 0), "owner disappeared");
            return Ok((
                gate.take()
                    .ok_or_else(|| anyhow::anyhow!("handoff guard"))?,
                Some(listen(c, true)?),
            ));
        }
        result => result?,
    };
    let pid = verify_peer(&p, false, "neo-broker.exe")?;
    ensure!(expected.is_none_or(|id| id == pid), "owner changed");
    // Do not overlap pipe instances across broker PIDs. Windows reports
    // the original creator PID even after it exits until the last instance
    // closes. Protect only handoff, not the long drain, with the spawn mutex.
    let process = unsafe {
        OpenProcess(
            PROCESS_SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION,
            0,
            pid,
        )
    };
    ensure!(!process.is_null(), "cannot monitor owner");
    let result = (|| -> Result<()> {
        ensure!(
            verify_peer(&p, false, "neo-broker.exe")? == pid,
            "owner changed"
        );
        send(
            &mut p,
            &json!({"client_kind":"admin","action":"drain","state":c.state_id(),"shim_pid":std::process::id(),"protocol_ver":VERSION}),
        )?;
        // Older peers close the admin pipe immediately and require the
        // original exclusive handoff. A phased peer keeps serving Stop.
        if neo_protocol::receive(&mut p).is_ok_and(|v| v["phase"] == "draining") {
            drop(gate.take());
            ensure!(
                neo_protocol::receive(&mut p)?["phase"] == "ready",
                "drain not ready"
            );
            gate = Some(spawn_lock(c)?);
            send(&mut p, &json!({"phase":"handoff"}))?;
        }
        drop(p);
        let mut code = 259;
        unsafe {
            ensure!(
                WaitForSingleObject(process, 75000) == WAIT_OBJECT_0
                    && GetExitCodeProcess(process, &mut code) != 0
                    && code == 0,
                "drain not verified"
            );
        }
        Ok(())
    })();
    unsafe {
        CloseHandle(process);
    }
    result?;
    let lock = gate.ok_or_else(|| anyhow::anyhow!("handoff guard"))?;
    if upgrade {
        let next = listen(c, true)?;
        if c.test_pipe() {
            eprintln!(
                "verified owner handoff old={pid} new={}",
                std::process::id()
            );
        }
        Ok((lock, Some(next)))
    } else {
        Ok((lock, None))
    }
}
#[tokio::main(flavor = "multi_thread", worker_threads = 4)]
async fn main() -> Result<()> {
    // Keep Win32 mutex acquisition/release and synchronous pipe setup on the same
    // blocking thread. Connected clients run on the async workers.
    let runtime = tokio::runtime::Handle::current();
    tokio::task::spawn_blocking(move || runtime.block_on(run())).await?
}
async fn run() -> Result<()> {
    let cfg = Config::parse()?;
    if let Some(i) = env::args_os().position(|x| x == "--smoke") {
        let base = env::args_os()
            .nth(i + 1)
            .ok_or_else(|| anyhow::anyhow!("scratch path required"))?;
        return neo_cdp::smoke(std::path::Path::new(&base)).await;
    }
    let flag = |k: &str| env::args().any(|a| a == k);
    if flag("--probe-owner") {
        let pid = match cfg.connect_wait(Duration::from_millis(150)) {
            Ok(mut p) => {
                let pid = verify_peer(&p, false, "neo-broker.exe")?;
                if flag("--ready") {
                    send(
                        &mut p,
                        &json!({"client_kind":"admin","action":"ready","state":cfg.state_id(),"shim_pid":std::process::id(),"protocol_ver":VERSION}),
                    )?;
                    let ack = neo_protocol::receive(&mut p)?;
                    ensure!(ack["pid"] == pid && ack["ready"] == true, "not ready");
                }
                pid
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => 0,
            Err(e) => return Err(e.into()),
        };
        println!("{pid}");
        return Ok(());
    }
    let fixture = flag("--hold-test-submit");
    ensure!(
        !fixture || cfg.test_pipe(),
        "fixture requires test namespace"
    );
    let upgrade = flag("--upgrade");
    let shutdown = flag("--shutdown");
    ensure!(!(upgrade && shutdown), "incompatible options");
    let (lock, receiver) = if upgrade || shutdown {
        let _upgrade = upgrade_lock(&cfg)?;
        let (lock, receiver) = request_drain(&cfg, upgrade)?;
        if shutdown {
            return Ok(());
        }
        (Some(lock), receiver)
    } else {
        (None, None)
    };
    std::fs::create_dir_all(&cfg.state)?;
    let _writer = File::options()
        .share_mode(0)
        .write(true)
        .create(true)
        .truncate(false)
        .open(cfg.state.join("writer.lock"))?;
    let started = std::time::Instant::now();
    let store = Store::open(&cfg.state.join("broker.sqlite")).await?;
    let mode = Mode {
        generation: store.generation,
        test: cfg.test_pipe(),
        core: cfg.core_only,
        fixture,
    };
    let db = Arc::new(Mutex::new(store));
    let hub = neo_cdp::Hub::configured(&db)?;
    let mut server = match receiver {
        Some(p) => p,
        None => listen(&cfg, true)?,
    };
    diagnostic::start(&cfg.state, started);
    drop(lock);
    let (quit, rx) = watch::channel(false);
    let (drain, mut control) = tokio::sync::mpsc::channel(1);
    let mut tasks = JoinSet::new();
    if let Some(h) = hub.clone() {
        tasks.spawn(async move {
            h.try_attach_existing().await;
        });
    }
    let mut admin = None;
    let mut finishing = None;
    let mut deadline = None;
    loop {
        tokio::select! {biased;
         Some(mut p)=control.recv(), if admin.is_none() && finishing.is_none()=>{
            quit.send_replace(true);
            diagnostic::record(diagnostic::Event::Draining,started);
            if cfg.test_pipe(){eprintln!("drain started pid={}",std::process::id());}
            deadline=Some(tokio::time::Instant::now()+Duration::from_secs(65));
            if reply(&mut p,json!({"phase":"draining"})).await.is_err(){break}
            admin=Some(p);
         }
         _=async{if let Some(at)=deadline{tokio::time::sleep_until(at).await}},if deadline.is_some()=>anyhow::bail!("drain deadline"),
         Some(done)=tasks.join_next()=>{done?;},
         _=async{},if admin.is_some() && tasks.is_empty()=>{
            let mut p=admin.take().ok_or_else(||anyhow::anyhow!("admin"))?;
            if reply(&mut p,json!({"phase":"ready"})).await.is_err(){break}
            finishing=Some(tokio::spawn(async move {timeout(DEADLINE,read(&mut p)).await}));
         }
         _=async{if let Some(f)=&mut finishing{let _=f.await;}},if finishing.is_some()=>break,
         connected=server.connect()=>{
          connected?;
          let pipe=server;
          server=listen(&cfg,false)?;
          let data=db.clone();let browser=hub.clone();
          let signal=drain.clone();let id=cfg.state_id();
          let stop=rx.clone();
          tasks.spawn(async move {
           if let Err(e)=serve(pipe,data,signal,stop,mode,id,browser).await
            && !e.downcast_ref::<std::io::Error>().is_some_and(|e|matches!(e.kind(),std::io::ErrorKind::UnexpectedEof|std::io::ErrorKind::BrokenPipe|std::io::ErrorKind::ConnectionReset)){
              eprintln!("session rejected or unavailable");
              diagnostic::record(diagnostic::Event::Rejected,started);
            }
          });
         }
        }
    }
    drop(server);
    timeout(Duration::from_secs(65), async {
        while let Some(result) = tasks.join_next().await {
            result?;
        }
        anyhow::Ok(())
    })
    .await??;
    if let Some(h) = hub {
        h.shutdown().await;
    }
    let store = Arc::try_unwrap(db)
        .map_err(|_| anyhow::anyhow!("writer busy"))?
        .into_inner();
    let result = store.drain().await;
    diagnostic::record(
        if result.is_ok() {
            diagnostic::Event::Stopped
        } else {
            diagnostic::Event::DrainFailed
        },
        started,
    );
    result
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn classified_errors() {
        for (cause, code, tag) in [
            (anyhow::anyhow!("storage detail"), -32603, "INTERNAL_ERROR"),
            (neo_store::Barrier.into(), -32004, "WORK_BARRIER_REJECTED"),
            (neo_store::Conflict.into(), -32006, "CONFLICT"),
        ] {
            let response = failure(&json!(7), cause);
            assert_eq!(response["error"]["code"], code);
            assert_eq!(response["error"]["data"]["code"], tag);
            assert!(!response.to_string().contains("storage detail"));
        }
    }
}
