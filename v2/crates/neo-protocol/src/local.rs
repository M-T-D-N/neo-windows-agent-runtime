//! Peer identity checks shared by the two local binaries.
use anyhow::{Result, bail, ensure};
use sha2::{Digest, Sha256};
use std::{env, fs::File, io, os::windows::io::AsRawHandle, path::PathBuf, ptr::null_mut};
use windows_sys::Win32::{
    Foundation::*,
    Security::{Authorization::*, *},
    System::{Pipes::*, RemoteDesktop::ProcessIdToSessionId, Threading::*},
};
pub fn wide(s: &str) -> Vec<u16> {
    s.encode_utf16().chain([0]).collect()
}
struct Owned(HANDLE);
impl Drop for Owned {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}
fn check(v: i32) -> Result<()> {
    if v == 0 {
        return Err(io::Error::last_os_error().into());
    }
    Ok(())
}
pub(crate) fn token_sid(process: HANDLE) -> Result<String> {
    // TokenUser points inside the live, pointer-aligned buffer.
    unsafe {
        let mut t = null_mut();
        check(OpenProcessToken(process, TOKEN_QUERY, &mut t))?;
        let t = Owned(t);
        let mut buf = [0usize; 64];
        let mut n = 0;
        check(GetTokenInformation(
            t.0,
            TokenUser,
            buf.as_mut_ptr().cast(),
            size_of_val(&buf) as u32,
            &mut n,
        ))?;
        let sid = (*(buf.as_ptr().cast::<TOKEN_USER>())).User.Sid;
        let mut p = null_mut();
        check(ConvertSidToStringSidW(sid, &mut p))?;
        let mut len = 0;
        while *p.add(len) != 0 {
            len += 1
        }
        let text = String::from_utf16(std::slice::from_raw_parts(p, len));
        LocalFree(p.cast());
        Ok(text?)
    }
}
pub fn process_sid(process: HANDLE) -> Result<String> {
    token_sid(process)
}
pub fn own_sid() -> Result<String> {
    token_sid(unsafe { GetCurrentProcess() })
}
pub fn sibling(name: &str) -> Result<PathBuf> {
    Ok(env::current_exe()?.with_file_name(name))
}
fn reject_links(path: &std::path::Path) -> Result<()> {
    use std::os::windows::fs::MetadataExt;
    use windows_sys::Win32::Storage::FileSystem::FILE_ATTRIBUTE_REPARSE_POINT;
    for item in path.ancestors() {
        ensure!(
            item.symlink_metadata()?.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT == 0,
            "peer link"
        );
    }
    Ok(())
}
fn trusted_image(path: &std::path::Path) -> Result<PathBuf> {
    ensure!(path.is_absolute(), "peer path");
    reject_links(path)?;
    ensure!(path.is_file(), "peer image");
    Ok(path.canonicalize()?)
}
fn numeric_version(dir: &std::path::Path) -> bool {
    let Some(name) = dir.file_name().and_then(|v| v.to_str()) else {
        return false;
    };
    let mut parts = name.split('.');
    (0..3).all(|_| {
        parts
            .next()
            .is_some_and(|s| !s.is_empty() && s.bytes().all(|v| v.is_ascii_digit()))
    }) && parts.next().is_none()
}
fn check_images(peer: &std::path::Path, local: &std::path::Path, expected: &str) -> Result<()> {
    let exe = trusted_image(peer)?;
    let local = trusted_image(local)?;
    let root = exe.parent().ok_or_else(|| anyhow::anyhow!("peer root"))?;
    let here = local
        .parent()
        .ok_or_else(|| anyhow::anyhow!("local root"))?;
    ensure!(
        exe.file_name() == Some(std::ffi::OsStr::new(expected))
            && (root == here
                || (numeric_version(root)
                    && numeric_version(here)
                    && root.parent() == here.parent()
                    && root
                        .parent()
                        .and_then(|p| p.file_name())
                        .is_some_and(|p| p.eq_ignore_ascii_case("agent")))),
        "peer executable"
    );
    Ok(())
}
fn same_identity(session: u32, local: u32, sid: &str, own: &str) -> bool {
    session == local && sid == own
}
pub fn verify_peer(pipe: &impl AsRawHandle, client: bool, expected: &str) -> Result<u32> {
    let mut pid = 0;
    unsafe {
        let raw = pipe.as_raw_handle();
        check(if client {
            GetNamedPipeClientProcessId(raw, &mut pid)
        } else {
            GetNamedPipeServerProcessId(raw, &mut pid)
        })?;
        let p = Owned(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid));
        ensure!(!p.0.is_null(), "unknown peer");
        let mut sess = 0;
        let mut local = 0;
        check(ProcessIdToSessionId(pid, &mut sess))?;
        check(ProcessIdToSessionId(std::process::id(), &mut local))?;
        ensure!(
            same_identity(sess, local, &token_sid(p.0)?, &own_sid()?),
            "peer user or session"
        );
        let mut buf = vec![0u16; 32768];
        let mut len = buf.len() as u32;
        check(QueryFullProcessImageNameW(
            p.0,
            0,
            buf.as_mut_ptr(),
            &mut len,
        ))?;
        let exe = PathBuf::from(String::from_utf16(&buf[..len as usize])?);
        check_images(&exe, &env::current_exe()?, expected)?;
    }
    Ok(pid)
}
pub struct Descriptor(*mut std::ffi::c_void);
impl Descriptor {
    pub fn new(sid: &str) -> Result<Self> {
        let mut p = null_mut();
        let text = wide(&format!("D:(A;;GA;;;{sid})"));
        unsafe {
            check(ConvertStringSecurityDescriptorToSecurityDescriptorW(
                text.as_ptr(),
                SDDL_REVISION_1,
                &mut p,
                null_mut(),
            ))?;
        }
        Ok(Self(p))
    }
    pub fn attrs(&self) -> SECURITY_ATTRIBUTES {
        SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: self.0,
            bInheritHandle: 0,
        }
    }
}
impl Drop for Descriptor {
    fn drop(&mut self) {
        unsafe {
            LocalFree(self.0);
        }
    }
}
pub struct SpawnLock(Owned);
impl Drop for SpawnLock {
    fn drop(&mut self) {
        unsafe {
            ReleaseMutex(self.0.0);
        }
    }
}
pub fn spawn_lock(cfg: &Config) -> Result<SpawnLock> {
    named_lock(cfg, "Spawn", 5000)
}
pub fn upgrade_lock(cfg: &Config) -> Result<SpawnLock> {
    named_lock(cfg, "Upgrade", 75000)
}
fn named_lock(cfg: &Config, role: &str, ms: u32) -> Result<SpawnLock> {
    let sid = &cfg.sid;
    let digest = format!(
        "{:x}",
        Sha256::digest(cfg.pipe.to_ascii_lowercase().as_bytes())
    );
    let d = Descriptor::new(sid)?;
    let name = wide(&format!(r"Local\NeoBroker{role}-{sid}-{digest}"));
    let h = Owned(unsafe { CreateMutexW(&d.attrs(), 0, name.as_ptr()) });
    ensure!(!h.0.is_null(), "spawn mutex");
    match unsafe { WaitForSingleObject(h.0, ms) } {
        WAIT_OBJECT_0 | WAIT_ABANDONED => Ok(SpawnLock(h)),
        _ => bail!("spawn busy"),
    }
}
#[derive(Debug)]
struct VersionMismatch(serde_json::Value);
impl std::fmt::Display for VersionMismatch {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("BROKER_VERSION_MISMATCH")
    }
}
impl std::error::Error for VersionMismatch {}

pub fn connect_broker(
    cfg: &Config,
    hello: &serde_json::Value,
    single: bool,
    cleanup: bool,
) -> Result<File> {
    let pipe = match cfg.connect_wait(std::time::Duration::from_millis(150)) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => start_broker(cfg)?,
        other => other?,
    };
    attach(cfg, hello, pipe, single, cleanup)
}

pub fn attach(
    cfg: &Config,
    hello: &serde_json::Value,
    mut pipe: File,
    single: bool,
    cleanup: bool,
) -> Result<File> {
    let pid = verify_peer(&pipe, false, "neo-broker.exe")?;
    let mut h = hello.clone();
    h["cleanup"] = cleanup.into();
    h["single"] = single.into();
    h["state"] = cfg.state_id().into();
    crate::send(&mut pipe, &h)?;
    let ack = crate::receive(&mut pipe)?;
    validate_ack(&ack, pid, &h)?;
    Ok(pipe)
}

fn validate_ack(ack: &serde_json::Value, pid: u32, hello: &serde_json::Value) -> Result<()> {
    ensure!(
        ack["pid"] == pid && ack["state"] == hello["state"],
        "bad handshake"
    );
    if ack["protocol_ver"] != crate::VERSION
        || (hello["shared_host"] == true && ack["shared_host"] != true)
        || ack["rejected"] == true
    {
        let version = ack["version"]
            .as_str()
            .filter(|s| s.len() <= 48 && s.bytes().all(|b| b.is_ascii_digit() || b == b'.'));
        return Err(VersionMismatch(serde_json::json!({
            "code":"BROKER_VERSION_MISMATCH","broker_pid":pid,"shim_pid":std::process::id(),
            "broker_version":version,"shim_version":env!("CARGO_PKG_VERSION"),
            "broker_protocol":ack["protocol_ver"].as_u64(),"shim_protocol":crate::VERSION,
            "shared_host_requested":hello["shared_host"]==true,"shared_host_accepted":ack["shared_host"]==true
        })).into());
    }
    ensure!(ack["draining"] != true, "DRAINING");
    Ok(())
}

pub fn transport_error(id: &serde_json::Value, e: anyhow::Error) -> serde_json::Value {
    if let Ok(mismatch) = e.downcast::<VersionMismatch>() {
        let mut out = crate::err(id, -32010, "BROKER_VERSION_MISMATCH");
        out["error"]["data"] = mismatch.0;
        return out;
    }
    crate::err(id, -32001, "BROKER_UNAVAILABLE")
}

#[test]
fn mismatch_requires_verified_peer_and_state() {
    use serde_json::json;
    let hello = json!({"state":"A","shared_host":true});
    let mut ack = json!({"pid":42,"version":"2.1.5","protocol_ver":crate::VERSION,"state":"A","shared_host":true});
    assert!(validate_ack(&ack, 42, &hello).is_ok());
    for key in ["shared_host", "protocol_ver", "state", "pid"] {
        let old = ack[key].take();
        let result = validate_ack(&ack, 42, &hello);
        assert!(result.is_err());
        let Some(e) = result.err() else { continue };
        let v = transport_error(&json!(1), e);
        assert_eq!(
            v["error"]["code"],
            if matches!(key, "state" | "pid") {
                -32001
            } else {
                -32010
            }
        );
        ack[key] = old;
    }
}
pub fn start_broker(cfg: &Config) -> Result<File> {
    use anyhow::Context;
    use std::{
        os::windows::process::CommandExt,
        process::{Command, Stdio},
        time::{Duration, Instant},
    };
    let start = Instant::now();
    let mut cmd = Command::new(sibling("neo-broker.exe")?);
    if crate::settings::current()?.is_none() {
        if let Some(name) = &cfg.suffix {
            cmd.args(["--pipe-name", name]);
        }
        let parent = cfg.state.parent().context("state path")?;
        cmd.arg("--state-dir").arg(parent);
        if cfg.core_only {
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
    const DETACHED: u32 = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW;
    let mut child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(DETACHED | CREATE_BREAKAWAY_FROM_JOB)
        .spawn()
        .or_else(|e| {
            if e.raw_os_error() == Some(ERROR_ACCESS_DENIED as i32) {
                cmd.creation_flags(DETACHED).spawn()
            } else {
                Err(e)
            }
        })?;
    let budget = Duration::from_secs(2);
    while start.elapsed() < budget {
        match cfg.connect_wait(budget.saturating_sub(start.elapsed())) {
            Ok(f) => return Ok(f),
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
#[derive(Clone)]
pub struct Config {
    pub sid: String,
    pub pipe: String,
    pub suffix: Option<String>,
    pub state: PathBuf,
    pub core_only: bool,
}
impl Config {
    pub fn parse() -> Result<Self> {
        let sid = own_sid()?;
        let args: Vec<_> = env::args().collect();
        let settings = crate::settings::current()?;
        let suffix = args
            .iter()
            .position(|x| x == "--pipe-name")
            .map(|i| {
                args.get(i + 1)
                    .cloned()
                    .ok_or_else(|| anyhow::anyhow!("pipe missing"))
            })
            .transpose()?
            .or_else(|| settings.and_then(|s| s.pipe_name.clone()));
        let name = suffix
            .clone()
            .unwrap_or_else(|| format!("neo-broker-{sid}"));
        ensure!(
            name.len() <= 140
                && name.starts_with("neo-broker-")
                && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'),
            "invalid local name"
        );
        if suffix.is_some() {
            ensure!(
                name.starts_with("neo-broker-test-")
                    || (settings.is_some() && name.starts_with(&format!("neo-broker-{sid}-"))),
                "override only for isolated tests"
            )
        }
        let base = if let Some(s) = settings {
            s.state_dir.clone()
        } else if let Some(i) = args.iter().position(|s| s == "--state-dir") {
            PathBuf::from(
                args.get(i + 1)
                    .ok_or_else(|| anyhow::anyhow!("state dir missing"))?,
            )
        } else if let Some(root) = env::var_os("NEO_STATE_DIR") {
            PathBuf::from(root)
        } else {
            PathBuf::from(
                env::var_os("LOCALAPPDATA").ok_or_else(|| anyhow::anyhow!("no local data root"))?,
            )
            .join("NeoRuntime")
            .join("state")
        };
        ensure!(base.is_absolute(), "absolute state root required");
        let state = base.join(&name);
        Ok(Self {
            sid,
            pipe: format!(r"\\.\pipe\{name}"),
            suffix,
            state,
            core_only: settings.is_some_and(|s| s.core_only)
                || args.iter().any(|s| s == "--core-only"),
        })
    }
    pub fn test_pipe(&self) -> bool {
        self.suffix
            .as_ref()
            .is_some_and(|s| s.starts_with("neo-broker-test-"))
    }
    pub fn state_id(&self) -> String {
        format!(
            "{:x}",
            Sha256::digest(
                self.state
                    .to_string_lossy()
                    .to_lowercase()
                    .replace('/', "\\")
                    .as_bytes()
            )
        )
    }
    pub fn connect_wait(&self, budget: std::time::Duration) -> io::Result<File> {
        let start = std::time::Instant::now();
        loop {
            match self.connect() {
                Err(e) if e.raw_os_error() == Some(231) => {
                    let remaining = budget.saturating_sub(start.elapsed());
                    if remaining.is_zero() {
                        return Err(e);
                    }
                    let ok = unsafe {
                        WaitNamedPipeW(
                            wide(&self.pipe).as_ptr(),
                            remaining.as_millis().clamp(1, u32::MAX as u128) as u32,
                        )
                    };
                    if ok == 0 {
                        let err = io::Error::last_os_error();
                        if !matches!(err.raw_os_error(), Some(121 | 231)) {
                            return Err(err);
                        }
                    }
                }
                v => return v,
            }
        }
    }
    pub fn connect(&self) -> io::Result<File> {
        use std::os::windows::fs::OpenOptionsExt;
        // Identification-level SQOS prohibits server impersonation.
        File::options()
            .read(true)
            .write(true)
            .security_qos_flags(0x10000)
            .open(&self.pipe)
    }
}

#[cfg(test)]
#[test]
fn peer_boundaries() -> Result<()> {
    let base = env::temp_dir().join(uuid::Uuid::new_v4().to_string());
    let image = |folder: &str, name: &str| -> Result<PathBuf> {
        let dir = base.join(folder);
        std::fs::create_dir_all(&dir)?;
        let path = dir.join(name);
        std::fs::write(&path, [])?;
        Ok(path)
    };
    let shim = "neo-shim.exe";
    let local = image("agent/2.1.0", "neo-broker.exe")?;
    let older = image("agent/2.0.5", shim)?;
    check_images(&older, &local, shim)?;
    check_images(&local, &older, "neo-broker.exe")?;
    check_images(&image("agent/2.1.0", shim)?, &local, shim)?;
    assert!(check_images(&local, &older, shim).is_err());
    for bad in [
        "agent/v2.0.5",
        "agent/2..1",
        "agent/2.0",
        "agent/2.0.3-beta",
        "agent/2.0.1.9",
        "other/agent/2.0.5",
        "agent/sub/2.0.5",
    ] {
        let peer = image(bad, shim)?;
        assert!(check_images(&peer, &local, shim).is_err());
        assert!(check_images(&local, &peer, "neo-broker.exe").is_err());
    }
    assert!(
        check_images(
            &image("other/2.0.5", shim)?,
            &image("other/2.1.0", "neo-broker.exe")?,
            shim
        )
        .is_err()
    );
    // Links resolving to an otherwise allowed peer must still be rejected.
    let alias = base.join("agent/2.0.6");
    let target = base.join("agent/2.0.5");
    let created=std::process::Command::new("powershell.exe")
        .args(["-NoProfile","-NonInteractive","-Command",
        "$ErrorActionPreference='Stop'; New-Item -ItemType Junction -Path $env:TEST_JUNCTION -Target $env:TEST_REAL | Out-Null"])
        .env("TEST_JUNCTION",&alias).env("TEST_REAL",&target).status()?;
    ensure!(created.success(), "junction creation failed");
    assert_eq!(alias.canonicalize()?, target.canonicalize()?);
    assert!(check_images(&alias.join(shim), &local, shim).is_err());
    assert!(check_images(&local, &alias.join(shim), "neo-broker.exe").is_err());
    std::fs::remove_dir(&alias)?;
    match std::os::windows::fs::symlink_dir(&target, &alias) {
        Ok(()) => {
            assert!(check_images(&alias.join(shim), &local, shim).is_err());
            std::fs::remove_dir(&alias)?;
            eprintln!("SYMLINK_REJECTED");
        }
        Err(e) if e.raw_os_error() == Some(1314) => {
            // Standard Windows compatibility link. Inspect only link metadata.
            let drive =
                env::var_os("SystemDrive").ok_or_else(|| anyhow::anyhow!("system drive"))?;
            let mut link = drive;
            link.push(r"\Users\All Users");
            let existing = PathBuf::from(link);
            ensure!(
                existing.symlink_metadata()?.file_type().is_symlink(),
                "symlink fixture unavailable"
            );
            assert_eq!(
                reject_links(&existing)
                    .err()
                    .map(|e| e.to_string())
                    .as_deref(),
                Some("peer link")
            );
            eprintln!("SYMLINK_REJECTED existing Windows directory link");
        }
        Err(e) => return Err(e.into()),
    }
    assert!(same_identity(1, 1, "a", "a"));
    assert!(!same_identity(1, 2, "a", "a"));
    assert!(!same_identity(1, 1, "a", "b"));
    std::fs::remove_dir_all(base)?;
    Ok(())
}
