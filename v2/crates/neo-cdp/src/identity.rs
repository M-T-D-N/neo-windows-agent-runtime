use anyhow::{Context, Result, ensure};
use neo_protocol::local::{own_sid, process_sid, wide};
use sha2::{Digest, Sha256};
use std::{
    env,
    ffi::c_void,
    fs,
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    ptr::null_mut,
};
use windows_sys::Win32::{
    Foundation::*,
    NetworkManagement::IpHelper::*,
    System::{RemoteDesktop::ProcessIdToSessionId, Threading::*},
    UI::Shell::CommandLineToArgvW,
};

use std::os::windows::{ffi::OsStrExt, fs::OpenOptionsExt, io::AsRawHandle};
use windows_sys::Win32::{
    Security::{
        Cryptography::{CERT_NAME_SIMPLE_DISPLAY_TYPE, CertGetNameStringW},
        WinTrust::*,
    },
    System::Diagnostics::ToolHelp::*,
};
#[derive(Clone)]
pub struct Launch {
    pub exe: PathBuf,
    pub root: PathBuf,
    pin: Option<String>,
    disposable: bool,
}
#[derive(PartialEq, Clone)]
pub struct Identity {
    pub id: u32,
    pub creation: u64,
    pub socket: String,
}
fn verified(path: &Path, pin: Option<&str>) -> Result<fs::File> {
    // Hold the same file open without sharing write/delete through verification and launch.
    let file = fs::OpenOptions::new().read(true).share_mode(1).open(path)?;
    let name: Vec<_> = path.as_os_str().encode_wide().chain([0]).collect();
    let mut subject = WINTRUST_FILE_INFO {
        cbStruct: size_of::<WINTRUST_FILE_INFO>() as u32,
        pcwszFilePath: name.as_ptr(),
        hFile: file.as_raw_handle(),
        ..Default::default()
    };
    let mut action = WINTRUST_ACTION_GENERIC_VERIFY_V2;
    let mut data = WINTRUST_DATA {
        cbStruct: size_of::<WINTRUST_DATA>() as u32,
        dwUIChoice: WTD_UI_NONE,
        dwUnionChoice: WTD_CHOICE_FILE,
        Anonymous: WINTRUST_DATA_0 {
            pFile: &mut subject,
        },
        dwStateAction: WTD_STATEACTION_VERIFY,
        dwProvFlags: WTD_CACHE_ONLY_URL_RETRIEVAL,
        ..Default::default()
    };
    // The leaf must come from the signer actually accepted by WinVerifyTrust.
    unsafe {
        let status = WinVerifyTrust(INVALID_HANDLE_VALUE, &mut action, (&raw mut data).cast());
        let mut buf = [0u16; 256];
        let mut len = 0;
        if status == 0 && !data.hWVTStateData.is_null() {
            let provider = WTHelperProvDataFromStateData(data.hWVTStateData);
            if !provider.is_null() {
                let signer = WTHelperGetProvSignerFromChain(provider, 0, 0, 0);
                if !signer.is_null() {
                    let leaf = WTHelperGetProvCertFromChain(signer, 0);
                    if !leaf.is_null() && !(*leaf).pCert.is_null() {
                        len = CertGetNameStringW(
                            (*leaf).pCert,
                            CERT_NAME_SIMPLE_DISPLAY_TYPE,
                            0,
                            std::ptr::null(),
                            buf.as_mut_ptr(),
                            buf.len() as u32,
                        );
                    }
                }
            }
        }
        data.dwStateAction = WTD_STATEACTION_CLOSE;
        WinVerifyTrust(INVALID_HANDLE_VALUE, &mut action, (&raw mut data).cast());
        ensure!(status == 0, "INVALID_SIGNATURE");
        ensure!(
            len > 1 && len as usize <= buf.len() && {
                let signer = String::from_utf16(&buf[..len as usize - 1])?;
                match neo_protocol::settings::current()? {
                    Some(s) => s.allowed_publishers.contains(&signer),
                    None => signer == "Felafax, Inc.",
                }
            },
            "WRONG_PUBLISHER"
        );
    }
    if let Some(hash) = pin {
        ensure!(
            format!("{:x}", Sha256::digest(fs::read(path)?)).eq_ignore_ascii_case(hash),
            "BINARY_MISMATCH"
        );
    }
    Ok(file)
}
impl Launch {
    pub fn configured() -> Result<Option<Self>> {
        if let Some(s) = neo_protocol::settings::current()? {
            return Self::dedicated(
                s.profile_dir.clone(),
                s.browser_exe.clone(),
                s.browser_sha256.clone(),
                neo_protocol::local::Config::parse()?.test_pipe(),
            )
            .map(Some);
        }
        let args: Vec<_> = env::args_os().collect();
        let param = |flag: &str, key: &str| {
            args.windows(2)
                .find(|p| p[0] == flag)
                .map(|p| p[1].clone())
                .or_else(|| env::var_os(key))
                .map(PathBuf::from)
        };
        let Some(profile) = param("--profile-dir", "NEO_PROFILE_DIR") else {
            return Ok(None);
        };
        let exe = param("--browser-exe", "NEO_BROWSER_EXE")
            .ok_or_else(|| anyhow::anyhow!("missing browser exe"))?
            .canonicalize()?;
        let pin = env::args().skip_while(|v| v != "--browser-sha256").nth(1);
        if env::args().any(|v| v == "--browser-sha256") {
            ensure!(
                pin.as_ref()
                    .is_some_and(|v| v.len() == 64 && v.bytes().all(|b| b.is_ascii_hexdigit())),
                "INVALID_PIN"
            );
        }
        Self::dedicated(
            profile,
            exe,
            pin,
            neo_protocol::local::Config::parse()?.test_pipe(),
        )
        .map(Some)
    }
    pub(super) fn dedicated(
        profile: PathBuf,
        exe: PathBuf,
        pin: Option<String>,
        disposable: bool,
    ) -> Result<Self> {
        let exe = exe.canonicalize()?;
        verified(&exe, pin.as_deref())?;
        ensure!(
            profile.is_absolute(),
            "absolute dedicated directory required"
        );
        fs::create_dir_all(&profile)?;
        let root = profile.canonicalize()?;
        let marker = root.join(".neo-v2-isolated");
        if fs::read_dir(&root)?.next().is_none() {
            fs::write(&marker, own_sid()?)?
        }
        ensure!(
            fs::read_to_string(&marker)? == own_sid()?,
            "DEDICATED_PROFILE_REQUIRED"
        );
        Ok(Self {
            exe,
            root,
            pin,
            disposable,
        })
    }
    pub fn spawn(&self) -> Result<u32> {
        Ok(self.launch_child()?.id())
    }
    pub(super) fn launch_child(&self) -> Result<std::process::Child> {
        let _file = verified(&self.exe, self.pin.as_deref())?;
        ensure!(
            !self.root.join("DevToolsActivePort").exists(),
            "STALE_ENDPOINT"
        );
        Ok(self.command()?.spawn()?)
    }
    fn command(&self) -> Result<Command> {
        let mut browser = Command::new(&self.exe);
        if self.disposable {
            let home = self.root.join("fixture-home");
            fs::create_dir_all(&home)?;
            let home = home.display().to_string();
            let home = home.trim_start_matches(r"\\?\");
            browser.env("USERPROFILE", home).env("HOME", home);
        }
        browser
            .arg(format!(
                "--user-data-dir={}",
                self.root.display().to_string().trim_start_matches(r"\\?\")
            ))
            .args([
                // BrowserClaw reconciles host skills outside --user-data-dir.
                "--disable-browseros-server",
                "--remote-debugging-port=0",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-sync",
                "--disable-background-networking",
                "--disable-updates",
                "--site-per-process",
                "--no-startup-window",
            ])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
        Ok(browser)
    }
    pub fn identify(&self) -> Result<Identity> {
        // Chrome creates the port file before finishing the exclusive write.
        // A sharing violation is a publication race, never proof of a stale PID.
        let txt = fs::read_to_string(self.root.join("DevToolsActivePort")).map_err(|e| {
            if e.raw_os_error() == Some(32) {
                anyhow::anyhow!("ENDPOINT_PUBLISHING")
            } else {
                e.into()
            }
        })?;
        let mut lines = txt.lines();
        let port = lines
            .next()
            .unwrap_or_default()
            .parse::<u16>()
            .context("INVALID_ENDPOINT")?;
        let path = lines.next().unwrap_or_default();
        ensure!(
            lines.next().is_none()
                && port != 0
                && path
                    .strip_prefix("/devtools/browser/")
                    .is_some_and(|s| uuid::Uuid::parse_str(s).is_ok()),
            "INVALID_ENDPOINT"
        );
        let id = listener(port)?;
        let creation = process(id, self)?;
        ensure!(listener(port)? == id, "LISTENER_CHANGED");
        Ok(Identity {
            id,
            creation,
            socket: format!("ws://127.0.0.1:{port}{path}"),
        })
    }
}
fn listener(port: u16) -> Result<u32> {
    let mut size = 0;
    // Windows returns a count followed by DWORD-aligned MIB_TCPROW_OWNER_PID records.
    unsafe {
        ensure!(
            GetExtendedTcpTable(null_mut(), &mut size, 0, 2, TCP_TABLE_OWNER_PID_LISTENER, 0)
                == ERROR_INSUFFICIENT_BUFFER,
            "TCP_TABLE"
        );
        let mut buf = vec![0u32; size as usize / 4 + 128];
        size = (buf.len() * 4) as u32;
        ensure!(
            GetExtendedTcpTable(
                buf.as_mut_ptr().cast(),
                &mut size,
                0,
                2,
                TCP_TABLE_OWNER_PID_LISTENER,
                0
            ) == 0,
            "TCP_TABLE"
        );
        let count = buf[0] as usize;
        ensure!(
            count * size_of::<MIB_TCPROW_OWNER_PID>() + 4 <= size as usize,
            "TCP_SIZE"
        );
        let rows =
            std::slice::from_raw_parts(buf.as_ptr().add(1).cast::<MIB_TCPROW_OWNER_PID>(), count);
        let mut matches = rows.iter().filter(|r| {
            r.dwLocalAddr.to_ne_bytes() == [127, 0, 0, 1]
                && u16::from_be(r.dwLocalPort as u16) == port
        });
        let row = matches
            .next()
            .ok_or_else(|| anyhow::anyhow!("NO_LISTENER"))?;
        ensure!(matches.next().is_none(), "AMBIGUOUS_LISTENER");
        Ok(row.dwOwningPid)
    }
}
#[repr(C)]
struct Unicode {
    len: u16,
    cap: u16,
    text: *const u16,
}
#[link(name = "ntdll")]
unsafe extern "system" {
    fn NtQueryInformationProcess(
        p: HANDLE,
        kind: u32,
        buf: *mut c_void,
        n: u32,
        size: *mut u32,
    ) -> i32;
}
struct Held(HANDLE);
impl Drop for Held {
    fn drop(&mut self) {
        unsafe {
            CloseHandle(self.0);
        }
    }
}
fn process(id: u32, c: &Launch) -> Result<u64> {
    // Keep the kernel object alive for the whole check, including argv validation.
    unsafe {
        let h = Held(OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, id));
        if h.0.is_null() {
            ensure!(
                GetLastError() == ERROR_INVALID_PARAMETER,
                "PROCESS_UNCONFIRMED"
            );
            anyhow::bail!("PROCESS_MISSING")
        }
        let mut path = vec![0u16; 32768];
        let mut n = path.len() as u32;
        ensure!(
            QueryFullProcessImageNameW(h.0, 0, path.as_mut_ptr(), &mut n) != 0,
            "IMAGE_PATH"
        );
        let image = PathBuf::from(String::from_utf16(&path[..n as usize])?).canonicalize()?;
        ensure!(image == c.exe, "WRONG_IMAGE");
        let _file = verified(&image, c.pin.as_deref())?;
        let mut a = 0;
        let mut b = 0;
        ensure!(
            ProcessIdToSessionId(id, &mut a) != 0
                && ProcessIdToSessionId(std::process::id(), &mut b) != 0
                && a == b
                && process_sid(h.0)? == own_sid()?,
            "WRONG_OWNER"
        );
        let mut times = [FILETIME::default(); 4];
        ensure!(
            GetProcessTimes(
                h.0,
                &mut times[0],
                &mut times[1],
                &mut times[2],
                &mut times[3]
            ) != 0,
            "PROCESS_TIME"
        );
        let creation =
            (u64::from(times[0].dwHighDateTime) << 32) | u64::from(times[0].dwLowDateTime);
        let profiles = profiles_for(&h)?;
        ensure!(
            profiles.len() == 1
                && Path::new(&profiles[0]).is_absolute()
                && Path::new(&profiles[0]).canonicalize()? == c.root,
            "WRONG_PROFILE"
        );
        Ok(creation)
    }
}
fn profiles_for(h: &Held) -> Result<Vec<String>> {
    unsafe {
        let mut buf = vec![0usize; 16384];
        let mut size = 0;
        ensure!(
            NtQueryInformationProcess(
                h.0,
                60,
                buf.as_mut_ptr().cast(),
                (buf.len() * size_of::<usize>()) as u32,
                &mut size
            ) == 0
                && size as usize >= size_of::<Unicode>(),
            "ARGV"
        );
        let cmd = &*buf.as_ptr().cast::<Unicode>();
        ensure!(
            (cmd.text as usize) >= buf.as_ptr() as usize
                && cmd.text as usize + cmd.len as usize <= buf.as_ptr() as usize + size as usize
                && cmd.len % 2 == 0,
            "ARGV_SIZE"
        );
        let text = wide(&String::from_utf16(std::slice::from_raw_parts(
            cmd.text,
            cmd.len as usize / 2,
        ))?);
        let mut argc = 0;
        let raw = CommandLineToArgvW(text.as_ptr(), &mut argc);
        ensure!(!raw.is_null(), "ARGV_PARSE");
        let mut profiles = vec![];
        for &s in std::slice::from_raw_parts(raw, argc as usize) {
            let mut len = 0;
            while *s.add(len) != 0 {
                len += 1
            }
            let v = String::from_utf16_lossy(std::slice::from_raw_parts(s, len));
            if v.trim_start_matches(['-', '/'])
                .split('=')
                .next()
                .is_some_and(|k| k.eq_ignore_ascii_case("user-data-dir"))
            {
                profiles.push(
                    v.strip_prefix("--user-data-dir=")
                        .unwrap_or_default()
                        .to_string(),
                );
            }
        }
        LocalFree(raw.cast());
        Ok(profiles)
    }
}
impl Launch {
    pub fn restart_if_idle(&self, stale: Option<Vec<u8>>) -> Result<u32> {
        self.require_idle()?;
        let Some(bytes) = stale else {
            return self.spawn();
        };
        let file = self.root.join("DevToolsActivePort");
        ensure!(
            fs::symlink_metadata(&file)?.is_file() && fs::read(&file)? == bytes,
            "ENDPOINT_CHANGED"
        );
        let temp = self.root.join(format!("stale-{}", uuid::Uuid::new_v4()));
        fs::rename(&file, &temp)?;
        let result = (|| {
            ensure!(fs::read(&temp)? == bytes, "ENDPOINT_CHANGED");
            self.require_idle()?;
            self.spawn()
        })();
        if result.is_err() && !file.try_exists()? {
            fs::rename(&temp, &file)?;
        } else {
            fs::remove_file(&temp)?;
        }
        result
    }
    pub fn require_idle(&self) -> Result<()> {
        unsafe {
            let snap = Held(CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0));
            ensure!(snap.0 != INVALID_HANDLE_VALUE, "PROCESS_SNAPSHOT");
            let mut e = PROCESSENTRY32W {
                dwSize: size_of::<PROCESSENTRY32W>() as u32,
                ..Default::default()
            };
            ensure!(Process32FirstW(snap.0, &mut e) != 0, "PROCESS_SNAPSHOT");
            loop {
                let file = String::from_utf16_lossy(
                    e.szExeFile.split(|c| *c == 0).next().unwrap_or_default(),
                );
                if file.eq_ignore_ascii_case("chrome.exe")
                    || self
                        .exe
                        .file_name()
                        .is_some_and(|v| v.eq_ignore_ascii_case(std::ffi::OsStr::new(&file)))
                {
                    let h = Held(OpenProcess(
                        PROCESS_QUERY_LIMITED_INFORMATION,
                        0,
                        e.th32ProcessID,
                    ));
                    if h.0.is_null() {
                        ensure!(
                            GetLastError() == ERROR_INVALID_PARAMETER,
                            "PROCESS_UNCONFIRMED"
                        );
                    } else {
                        for value in profiles_for(&h)? {
                            ensure!(
                                !value.is_empty() && Path::new(&value).is_absolute(),
                                "AMBIGUOUS_PROFILE"
                            );
                            let path = Path::new(&value).canonicalize()?;
                            ensure!(
                                !path
                                    .to_string_lossy()
                                    .eq_ignore_ascii_case(&self.root.to_string_lossy()),
                                "PROFILE_BUSY"
                            );
                        }
                    }
                }
                if Process32NextW(snap.0, &mut e) == 0 {
                    ensure!(GetLastError() == ERROR_NO_MORE_FILES, "PROCESS_SNAPSHOT");
                    break;
                }
            }
        }
        Ok(())
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn all_launchers_disable_browserclaw() -> Result<()> {
        let flag = "--disable-browseros-server";
        let dir = env::temp_dir().join(uuid::Uuid::new_v4().to_string());
        for disposable in [false, true] {
            let cmd = Launch {
                exe: "chrome.exe".into(),
                root: dir.clone(),
                pin: None,
                disposable,
            }
            .command()?;
            assert_eq!(cmd.get_args().filter(|arg| *arg == flag).count(), 1);
            for name in ["HOME", "USERPROFILE"] {
                assert_eq!(
                    cmd.get_envs().any(|(k, v)| k == name && v.is_some()),
                    disposable
                );
            }
        }
        fs::remove_dir(dir.join("fixture-home"))?;
        fs::remove_dir(dir)?;
        let launcher = include_str!("../../../distribution/open-neo.ps1");
        let (_, args) = launcher
            .split_once("$start.Arguments = @(")
            .context("launcher arguments")?;
        let (args, _) = args
            .split_once(") -join")
            .context("launcher arguments end")?;
        assert_eq!(
            args.lines()
                .filter(|l| l.trim() == "'--disable-browseros-server'")
                .count(),
            1
        );
        Ok(())
    }

    #[test]
    fn unsigned_image_rejected() -> Result<()> {
        let exe = env::current_exe()?;
        assert!(verified(&exe, None).is_err());
        Ok(())
    }
}
