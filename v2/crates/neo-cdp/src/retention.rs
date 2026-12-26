//! Legacy UUID files may be user downloads. Only reap files with an MCP receipt.
use super::*;
use std::{
    fs::{self, File, OpenOptions},
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
    time::SystemTime,
};
use windows_sys::Win32::Storage::FileSystem::*;

const KEEP: Duration = Duration::from_secs(30 * 86400);

fn stream(path: &Path) -> std::ffi::OsString {
    let mut name = path.as_os_str().to_owned();
    name.push(":neo-mcp-download");
    name
}

fn receipt(file: &File) -> Result<String> {
    let mut info = BY_HANDLE_FILE_INFORMATION::default();
    // SAFETY: file stays open and info is a writable structure.
    ensure!(
        unsafe { GetFileInformationByHandle(file.as_raw_handle(), &mut info) } != 0,
        "FILE_INFO"
    );
    ensure!(
        info.nNumberOfLinks == 1
            && info.dwFileAttributes & (FILE_ATTRIBUTE_DIRECTORY | FILE_ATTRIBUTE_REPARSE_POINT)
                == 0,
        "UNSAFE_DOWNLOAD"
    );
    Ok(format!(
        "neo-v1:{}:{}:{}:{}",
        info.dwVolumeSerialNumber,
        info.nFileIndexHigh,
        info.nFileIndexLow,
        file.metadata()?.len()
    ))
}
pub(super) fn mark(path: &Path, file: &File) {
    // NTFS only. Unsupported streams and unknown or shared files are retained.
    if let Ok(id) = receipt(file)
        && let Ok(mut ads) = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(stream(path))
    {
        let _ = std::io::Write::write_all(&mut ads, id.as_bytes());
    }
}

// Hold the directory against replacement while CDP writes or we inspect it.
pub(super) fn pin(dir: &Path) -> Result<File> {
    let pin = OpenOptions::new()
        .read(true)
        .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS)
        .open(dir)?;
    let meta = pin.metadata()?;
    ensure!(
        meta.is_dir()
            && meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT == 0
            && dir.canonicalize()? == dir,
        "BAD_DOWNLOAD_DIR"
    );
    Ok(pin)
}
pub(super) fn prune(root: &Path, now: SystemTime) {
    let dir = root.join("neo-downloads");
    let Ok(_pin) = pin(&dir) else { return };
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let name = entry.file_name();
        let Some(name) = name.to_str() else { continue };
        if !Uuid::parse_str(name).is_ok_and(|v| v.to_string() == name) {
            continue;
        }
        let _ = retire(&entry.path(), now);
    }
}
fn retire(path: &Path, now: SystemTime) -> Result<()> {
    let file = OpenOptions::new()
        .access_mode(DELETE | FILE_READ_ATTRIBUTES)
        .share_mode(0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_file()
        || meta.permissions().readonly()
        || now.duration_since(meta.modified()?)? <= KEEP
        || now.duration_since(meta.created()?)? <= KEEP
    {
        return Ok(());
    }
    let id = receipt(&file)?;
    let mut bytes = Vec::new();
    std::io::Read::read_to_end(
        &mut std::io::Read::take(File::open(stream(path))?, 128),
        &mut bytes,
    )?;
    ensure!(id.as_bytes() == bytes, "NOT_OWNED");
    let disposition = FILE_DISPOSITION_INFO { DeleteFile: true };
    // SAFETY: Delete by the exclusive handle just checked, never by a reopened path.
    ensure!(
        unsafe {
            SetFileInformationByHandle(
                file.as_raw_handle(),
                FileDispositionInfo,
                (&raw const disposition).cast(),
                size_of_val(&disposition) as u32,
            )
        } != 0,
        "DELETE_FAILED"
    );
    Ok(())
}

#[test]
fn only_old_exclusive_mcp_files_are_reaped() -> Result<()> {
    let root = std::env::temp_dir().join(Uuid::new_v4().to_string());
    let dir = root.join("neo-downloads");
    fs::create_dir_all(&dir)?;
    let root = root.canonicalize()?;
    let make = || -> Result<_> {
        let path = dir.join(Uuid::new_v4().to_string());
        fs::write(&path, b"fixture")?;
        mark(&path, &File::open(&path)?);
        ensure!(
            Path::new(&stream(&path)).exists() || fs::read(stream(&path)).is_ok(),
            "NO_RECEIPT"
        );
        Ok(path)
    };
    let old = make()?;
    let shared = make()?;
    let busy = make()?;
    let held = File::open(&busy)?;
    let legacy = dir.join(Uuid::new_v4().to_string());
    fs::write(&legacy, b"user")?;
    let alias = dir.join("alias");
    fs::hard_link(&shared, &alias)?;
    prune(&root, SystemTime::now() + KEEP - Duration::from_secs(60));
    assert!(old.exists());
    prune(&root, SystemTime::now() + KEEP + Duration::from_secs(60));
    assert!(!old.exists());
    drop(held);
    for f in [shared, alias, busy, legacy] {
        assert!(f.is_file());
        fs::remove_file(f)?;
    }
    fs::remove_dir(dir)?;
    fs::remove_dir(root)?;
    Ok(())
}
