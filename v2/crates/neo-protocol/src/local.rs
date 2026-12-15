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
            sess == local && token_sid(p.0)? == own_sid()?,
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
        let exe = exe.canonicalize()?;
        let local = env::current_exe()?.canonicalize()?;
        let root = exe.parent().ok_or_else(|| anyhow::anyhow!("peer root"))?;
        let approved = env::var_os("NEO_ALLOWED_DIRS").is_some_and(|paths| {
            env::split_paths(&paths)
                .any(|p| p.is_absolute() && p.canonicalize().is_ok_and(|v| v == root))
        });
        ensure!(
            exe.file_name() == Some(std::ffi::OsStr::new(expected))
                && (Some(root) == local.parent() || approved),
            "peer executable"
        );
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
    let sid = &cfg.sid;
    let digest = format!(
        "{:x}",
        Sha256::digest(cfg.pipe.to_ascii_lowercase().as_bytes())
    );
    let d = Descriptor::new(sid)?;
    let name = wide(&format!(r"Local\NeoBrokerSpawn-{sid}-{digest}"));
    let h = Owned(unsafe { CreateMutexW(&d.attrs(), 0, name.as_ptr()) });
    ensure!(!h.0.is_null(), "spawn mutex");
    match unsafe { WaitForSingleObject(h.0, 5000) } {
        WAIT_OBJECT_0 | WAIT_ABANDONED => Ok(SpawnLock(h)),
        _ => bail!("spawn busy"),
    }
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
