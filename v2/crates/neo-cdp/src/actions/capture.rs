use super::*;
use std::{
    fs::{self, File, OpenOptions},
    io::{ErrorKind, Write},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Component, Path, PathBuf, Prefix},
};
use windows_sys::Win32::Storage::FileSystem::{
    FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
    FILE_SHARE_READ, FILE_SHARE_WRITE,
};

// Hold every directory without FILE_SHARE_DELETE from preflight to rename.
// Opening each component itself prevents following a replaced directory link.
pub(super) struct Destination {
    _parents: Vec<File>,
    path: PathBuf,
}
fn regular_or_missing(path: &Path) -> Result<()> {
    match fs::symlink_metadata(path) {
        Ok(m) => ensure!(
            m.is_file() && m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT == 0,
            "INVALID_PATH"
        ),
        Err(e) if e.kind() == ErrorKind::NotFound => (),
        Err(_) => bail!("INVALID_PATH"),
    }
    Ok(())
}
impl Destination {
    pub(super) fn check(raw: String, ext: &str) -> Result<Self> {
        let p = Path::new(&raw);
        ensure!(
            p.is_absolute()
                && matches!(p.components().next(),Some(Component::Prefix(d)) if matches!(d.kind(),Prefix::Disk(_)))
                && !raw[2..].contains(':')
                && !raw.ends_with(['/', '\\'])
                && !p.components().any(|v| matches!(v, Component::ParentDir))
                && p.extension().is_some_and(|e| e.eq_ignore_ascii_case(ext)),
            "INVALID_PATH"
        );
        let name = p
            .file_name()
            .and_then(|s| s.to_str())
            .context("INVALID_PATH")?;
        ensure!(
            !name.is_empty()
                && raw.ends_with(name)
                && !raw.contains(['*', '?', '"', '<', '>', '|'])
                && !raw.chars().any(char::is_control),
            "INVALID_PATH"
        );
        let stem = name
            .split('.')
            .next()
            .unwrap_or_default()
            .trim_end()
            .to_ascii_uppercase();
        ensure!(
            !matches!(
                stem.as_str(),
                "CON" | "PRN" | "AUX" | "NUL" | "CONIN$" | "CONOUT$"
            ) && !["COM", "LPT"]
                .iter()
                .any(|prefix| stem
                    .strip_prefix(prefix)
                    .is_some_and(|n| n.chars().count() == 1 && n.chars().all(char::is_numeric))),
            "INVALID_PATH"
        );
        let parent = p.parent().context("INVALID_PATH")?;
        ensure!(!parent.components().any(|c|matches!(c,Component::Normal(n) if n.to_str().is_some_and(|s|s.ends_with(['.',' '])))),"INVALID_PATH");
        let mut parents = Vec::new();
        for dir in parent.ancestors().collect::<Vec<_>>().into_iter().rev() {
            let f = OpenOptions::new()
                .access_mode(0)
                .share_mode(FILE_SHARE_READ | FILE_SHARE_WRITE)
                .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
                .open(dir)
                .context("INVALID_PATH")?;
            let m = f.metadata().context("INVALID_PATH")?;
            ensure!(
                m.is_dir() && m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT == 0,
                "INVALID_PATH"
            );
            parents.push(f);
        }
        let path = parent.canonicalize().context("INVALID_PATH")?.join(name);
        regular_or_missing(&path)?;
        Ok(Self {
            path,
            _parents: parents,
        })
    }
    pub(super) fn save(self, format: &str, bytes: Vec<u8>) -> Result<Value> {
        check_size(bytes.len(), true)?;
        let tmp = self
            .path
            .with_file_name(format!(".neo-{}.tmp", Uuid::new_v4().simple()));
        let mut f = OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp)
            .context("CAPTURE_WRITE_FAILED")?;
        let write = f.write_all(&bytes).and_then(|()| f.sync_all());
        drop(f);
        let result = write.context("CAPTURE_WRITE_FAILED").and_then(|()| {
            regular_or_missing(&self.path)?;
            fs::rename(&tmp, &self.path).context("CAPTURE_WRITE_FAILED")
        });
        if result.is_err() {
            let _ = fs::remove_file(&tmp);
        }
        result?;
        Ok(
            json!({"format":format,"bytes":bytes.len(),"path":self.path.to_str().context("INVALID_PATH")?.trim_start_matches(r"\\?\"),"sha256":format!("{:x}",Sha256::digest(&bytes))}),
        )
    }
}
impl Live {
    // Keep large frames off the multiplexed control channel. Authenticate
    // the process both sides of the connection before sending any target id.
    pub(super) async fn capture_socket(&self) -> Result<Link> {
        let (launch, id) = self.endpoint.as_ref().context("NO_LISTENER")?;
        let check = || {
            let cfg = launch.clone();
            tokio::task::spawn_blocking(move || cfg.identify())
        };
        ensure!(&check().await?? == id, "IDENTITY_CHANGED");
        let link = Link::bulk(&id.socket).await?;
        ensure!(
            &check().await?? == id && !*self.link.lost.borrow(),
            "IDENTITY_CHANGED"
        );
        Ok(link)
    }
}
impl Link {
    pub(super) async fn pdf_stream(&self, sid: &str, disk: bool) -> Result<Vec<u8>> {
        let stream = self
            .send(
                sid,
                "Page.printToPDF",
                json!({"transferMode":"ReturnAsStream"}),
            )
            .await?;
        let handle = req(&stream, "stream")?;
        // Buffer only bounded decoded bytes until the second frame/security
        // check. No partial or sensitive document reaches a temporary file.
        let result = async {
            let mut bytes = Vec::new();
            loop {
                let v = self
                    .send(sid, "IO.read", json!({"handle":handle,"size":1048576}))
                    .await?;
                let data = req(&v, "data")?;
                let chunk = if v["base64Encoded"] == true {
                    STANDARD.decode(data)?
                } else {
                    data.as_bytes().to_vec()
                };
                check_size(bytes.len() + chunk.len(), disk)?;
                ensure!(!chunk.is_empty() || v["eof"] == true, "EMPTY_STREAM_CHUNK");
                bytes.extend_from_slice(&chunk);
                if v["eof"] == true {
                    return Ok::<_, anyhow::Error>(bytes);
                }
            }
        }
        .await;
        let closed = self.send(sid, "IO.close", json!({"handle":handle})).await;
        let bytes = result?;
        closed?;
        Ok(bytes)
    }
}
pub(super) fn check_size(len: usize, disk: bool) -> Result<()> {
    ensure!(
        len < if disk { 50_000_000 } else { 2_800_000 },
        "CAPTURE_TOO_LARGE"
    );
    Ok(())
}
#[cfg(test)]
#[test]
fn strict_capture_limits() {
    for (disk, limit) in [(false, 2_800_000), (true, 50_000_000)] {
        assert!(check_size(limit - 1, disk).is_ok());
        assert!(check_size(limit, disk).is_err());
    }
}
