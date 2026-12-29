//! Only typed events cross the log boundary. Never format a request or error.
use std::{
    fs::{self, OpenOptions},
    io::{self, Write},
    path::{Path, PathBuf},
    sync::{Mutex, OnceLock},
    time::{Instant, SystemTime, UNIX_EPOCH},
};
const LIMIT: u64 = 1 << 20;
static LOG: OnceLock<Mutex<PathBuf>> = OnceLock::new();
#[derive(Debug, Clone, Copy)]
pub(super) enum Event {
    Ready,
    Draining,
    Stopped,
    Rejected,
    DrainFailed,
    RequestFailed(ErrorTag),
}

// Classification discards all dynamic text before constructing the event.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum ErrorTag {
    UnsupportedTool,
    TaskIdRequired,
    TaskScopeMismatch,
    InvalidDialogPolicy,
    InvalidRequest,
    MethodNotFound,
    InvalidParams,
    Conflict,
    WorkBarrierRejected,
    BrowserAdapterNotAttached,
    DialogPending,
    DialogMismatch,
    DialogOther,
    ElementObscured,
    ElementNotFound,
    CdpTimeout,
    CaptureTooLarge,
    InvalidUrl,
    TargetNotFound,
    LeaseNotFound,
    SessionDetached,
    TargetClosed,
    TargetCrashed,
    WaitTimeout,
    NavigationTimeout,
    OriginIdempotencyRequired,
    NeedsReconciliation,
    SensitiveCapture,
    DispatchOutcomeUnknown,
    FocusResetFailed,
    DialogDeferred,
    DialogBlocked,
    BrowserOperationFailed,
    InternalError,
    Other,
}
impl ErrorTag {
    pub(super) fn classify(error: &serde_json::Value) -> Self {
        use ErrorTag::*;
        let message = error["message"].as_str().unwrap_or_default();
        let code = error["data"]["code"].as_str().unwrap_or_default();
        match error["code"].as_i64() {
            Some(-32602) => match message.split_once(':').map_or(message, |(head, _)| head) {
                "UNSUPPORTED_TOOL" => UnsupportedTool,
                "TASK_ID_REQUIRED" => TaskIdRequired,
                "INVALID_DIALOG_POLICY" => InvalidDialogPolicy,
                _ => InvalidParams,
            },
            Some(-32006) if message == "TASK_SCOPE_MISMATCH" => TaskScopeMismatch,
            Some(-32600) => InvalidRequest,
            Some(-32601) => MethodNotFound,
            Some(-32603) => InternalError,
            Some(-32004) => WorkBarrierRejected,
            Some(-32005) => BrowserAdapterNotAttached,
            Some(-32006) => Conflict,
            Some(n @ (-32007 | -32008)) => match code {
                "DIALOG_PENDING" => DialogPending,
                "DIALOG_MISMATCH" => DialogMismatch,
                "INVALID_DIALOG_POLICY" => InvalidDialogPolicy,
                "ELEMENT_OBSCURED" => ElementObscured,
                "ELEMENT_NOT_FOUND" => ElementNotFound,
                "CDP_TIMEOUT" => CdpTimeout,
                "CAPTURE_TOO_LARGE" => CaptureTooLarge,
                "INVALID_URL" => InvalidUrl,
                "TARGET_NOT_FOUND" => TargetNotFound,
                "LEASE_NOT_FOUND" => LeaseNotFound,
                "SESSION_DETACHED" => SessionDetached,
                "TARGET_CLOSED" => TargetClosed,
                "TARGET_CRASHED" => TargetCrashed,
                "WAIT_TIMEOUT" => WaitTimeout,
                "NAVIGATION_TIMEOUT" => NavigationTimeout,
                "ORIGIN_IDEMPOTENCY_REQUIRED" => OriginIdempotencyRequired,
                "NEEDS_RECONCILIATION" => NeedsReconciliation,
                "SENSITIVE_CAPTURE" => SensitiveCapture,
                "DISPATCH_OUTCOME_UNKNOWN" => DispatchOutcomeUnknown,
                "FOCUS_RESET_FAILED" => FocusResetFailed,
                "DIALOG_DEFERRED" => DialogDeferred,
                "DIALOG_BLOCKED" => DialogBlocked,
                "CONFLICT" => Conflict,
                "INVALID_PARAMS" => InvalidParams,
                "WORK_BARRIER_REJECTED" => WorkBarrierRejected,
                _ if n == -32008 || code.starts_with("DIALOG_") => DialogOther,
                _ => BrowserOperationFailed,
            },
            _ => Other,
        }
    }

    fn label(self) -> &'static str {
        use ErrorTag::*;
        match self {
            UnsupportedTool => "UNSUPPORTED_TOOL",
            TaskIdRequired => "TASK_ID_REQUIRED",
            TaskScopeMismatch => "TASK_SCOPE_MISMATCH",
            InvalidDialogPolicy => "INVALID_DIALOG_POLICY",
            InvalidRequest => "INVALID_REQUEST",
            MethodNotFound => "METHOD_NOT_FOUND",
            InvalidParams => "INVALID_PARAMS",
            Conflict => "CONFLICT",
            WorkBarrierRejected => "WORK_BARRIER_REJECTED",
            BrowserAdapterNotAttached => "BROWSER_ADAPTER_NOT_ATTACHED",
            DialogPending => "DIALOG_PENDING",
            DialogMismatch => "DIALOG_MISMATCH",
            DialogOther => "DIALOG_OTHER",
            ElementObscured => "ELEMENT_OBSCURED",
            ElementNotFound => "ELEMENT_NOT_FOUND",
            CdpTimeout => "CDP_TIMEOUT",
            CaptureTooLarge => "CAPTURE_TOO_LARGE",
            InvalidUrl => "INVALID_URL",
            TargetNotFound => "TARGET_NOT_FOUND",
            LeaseNotFound => "LEASE_NOT_FOUND",
            SessionDetached => "SESSION_DETACHED",
            TargetClosed => "TARGET_CLOSED",
            TargetCrashed => "TARGET_CRASHED",
            WaitTimeout => "WAIT_TIMEOUT",
            NavigationTimeout => "NAVIGATION_TIMEOUT",
            OriginIdempotencyRequired => "ORIGIN_IDEMPOTENCY_REQUIRED",
            NeedsReconciliation => "NEEDS_RECONCILIATION",
            SensitiveCapture => "SENSITIVE_CAPTURE",
            DispatchOutcomeUnknown => "DISPATCH_OUTCOME_UNKNOWN",
            FocusResetFailed => "FOCUS_RESET_FAILED",
            DialogDeferred => "DIALOG_DEFERRED",
            DialogBlocked => "DIALOG_BLOCKED",
            BrowserOperationFailed => "BROWSER_OPERATION_FAILED",
            InternalError => "INTERNAL_ERROR",
            Other => "OTHER",
        }
    }
}

pub(super) fn start(dir: &Path, start: Instant) {
    let _ = LOG.set(Mutex::new(dir.to_owned()));
    record(Event::Ready, start);
}
pub(super) fn record(event: Event, start: Instant) {
    if let Some(log) = LOG.get()
        && let Ok(path) = log.lock()
        && append(&path, event, start, LIMIT).is_err()
    {
        eprintln!("broker log unavailable");
    }
}
fn append(dir: &Path, event: Event, start: Instant, limit: u64) -> io::Result<()> {
    let (level, name, tag) = match event {
        Event::Ready => ("INFO", "Ready", None),
        Event::Draining => ("INFO", "Draining", None),
        Event::Stopped => ("INFO", "Stopped", None),
        Event::Rejected => ("ERROR", "Rejected", None),
        Event::DrainFailed => ("ERROR", "DrainFailed", None),
        Event::RequestFailed(tag) => ("ERROR", "RequestFailed", Some(tag.label())),
    };
    let ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let mut line = format!(
        "{ms} {level} {name} {} {} {}",
        env!("CARGO_PKG_VERSION"),
        std::process::id(),
        start.elapsed().as_millis()
    );
    if let Some(tag) = tag {
        line.push(' ');
        line.push_str(tag);
    }
    line.push('\n');
    let path = dir.join("broker.log");
    let size = match path.symlink_metadata() {
        Ok(meta) if meta.is_file() => meta.len(),
        Ok(_) => return Err(io::ErrorKind::InvalidInput.into()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => 0,
        Err(e) => return Err(e),
    };
    if size + line.len() as u64 > limit {
        fs::rename(&path, dir.join("broker.log.1"))?;
    }
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)?
        .write_all(line.as_bytes())
}

#[test]
fn only_known_tags_survive() {
    for (rpc, message, want) in [
        (
            -32602,
            "UNSUPPORTED_TOOL: evaluate. secret",
            "UNSUPPORTED_TOOL",
        ),
        (-32602, "UNSUPPORTED_TOOL_SUFFIX", "INVALID_PARAMS"),
        (-32602, "TASK_ID_REQUIRED", "TASK_ID_REQUIRED"),
        (-32602, "INVALID_DIALOG_POLICY", "INVALID_DIALOG_POLICY"),
        (-32006, "TASK_SCOPE_MISMATCH", "TASK_SCOPE_MISMATCH"),
        (-32006, "private", "CONFLICT"),
        (-32601, "private", "METHOD_NOT_FOUND"),
        (-32600, "private", "INVALID_REQUEST"),
        (-32603, "private", "INTERNAL_ERROR"),
        (-32004, "private", "WORK_BARRIER_REJECTED"),
        (-32005, "private", "BROWSER_ADAPTER_NOT_ATTACHED"),
        (-32008, "DIALOG_PRIVATE", "DIALOG_OTHER"),
        (-32007, "DIALOG_MISMATCH", "DIALOG_MISMATCH"),
        (-32007, "DIALOG_PENDING", "DIALOG_PENDING"),
        (-32007, "CDP_TIMEOUT", "CDP_TIMEOUT"),
        (-32007, "ELEMENT_OBSCURED", "ELEMENT_OBSCURED"),
        (-32007, "ELEMENT_NOT_FOUND", "ELEMENT_NOT_FOUND"),
        (-32007, "CAPTURE_TOO_LARGE", "CAPTURE_TOO_LARGE"),
        (-32007, "INVALID_URL", "INVALID_URL"),
        (-32007, "CDP_TIMEOUT\nPRIVATE", "BROWSER_OPERATION_FAILED"),
        (-32007, "PRIVATE_DETAIL", "BROWSER_OPERATION_FAILED"),
        (-1, "UNSUPPORTED_TOOL", "OTHER"),
    ] {
        let response = neo_protocol::err(&serde_json::Value::Null, rpc, message);
        assert_eq!(ErrorTag::classify(&response["error"]).label(), want);
    }
    let data = serde_json::json!({"code":-32007,"data":{"code":"INVALID_URL"},"message":"private"});
    assert_eq!(ErrorTag::classify(&data), ErrorTag::InvalidUrl);
}

#[test]
fn browser_tags_use_only_exact_data_codes() {
    for code in [
        "TARGET_NOT_FOUND",
        "LEASE_NOT_FOUND",
        "SESSION_DETACHED",
        "TARGET_CLOSED",
        "TARGET_CRASHED",
        "WAIT_TIMEOUT",
        "NAVIGATION_TIMEOUT",
        "ORIGIN_IDEMPOTENCY_REQUIRED",
        "NEEDS_RECONCILIATION",
        "SENSITIVE_CAPTURE",
        "DISPATCH_OUTCOME_UNKNOWN",
        "FOCUS_RESET_FAILED",
        "DIALOG_DEFERRED",
        "DIALOG_BLOCKED",
        "CONFLICT",
        "INVALID_PARAMS",
        "WORK_BARRIER_REJECTED",
    ] {
        let rpc = if code.starts_with("DIALOG_") {
            -32008
        } else {
            -32007
        };
        let mut error =
            serde_json::json!({"code":rpc,"data":{"code":code},"message":"INVALID_URL"});
        assert_eq!(ErrorTag::classify(&error).label(), code);
        error["data"]["code"] = serde_json::json!(format!("{code}: private"));
        let fallback = if rpc == -32008 {
            ErrorTag::DialogOther
        } else {
            ErrorTag::BrowserOperationFailed
        };
        assert_eq!(ErrorTag::classify(&error), fallback);
    }
}

#[test]
fn bounded_typed_log() -> io::Result<()> {
    let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
    fs::create_dir(&dir)?;
    let error = serde_json::json!({"code":-32602,"data":{"code":"PRIVATE_CODE"},
        "message":"UNSUPPORTED_TOOL: evaluate document.cookie\n?token=PRIVATE /private/path"});
    let failed = Event::RequestFailed(ErrorTag::classify(&error));
    for _ in 0..40 {
        append(&dir, Event::Rejected, Instant::now(), 256)?;
        append(&dir, failed, Instant::now(), 256)?;
    }
    assert_eq!(fs::read_dir(&dir)?.count(), 2);
    for n in ["broker.log", "broker.log.1"] {
        let path = dir.join(n);
        let raw = fs::read_to_string(&path)?;
        assert!(raw.contains(" UNSUPPORTED_TOOL\n") && raw.len() <= 256 && raw.is_ascii());
        for line in raw.lines() {
            let fields: Vec<_> = line.split_whitespace().collect();
            assert_eq!(fields[1], "ERROR");
            assert_eq!(fields[3], env!("CARGO_PKG_VERSION"));
            assert_eq!(fields[4], std::process::id().to_string());
            assert!(matches!(
                fields.as_slice(),
                [_, _, "Rejected", _, _, _] | [_, _, "RequestFailed", _, _, _, "UNSUPPORTED_TOOL"]
            ));
            for i in [0, 5] {
                assert!(fields[i].parse::<u64>().is_ok());
            }
        }
        fs::remove_file(path)?;
    }
    fs::remove_dir(dir)
}
