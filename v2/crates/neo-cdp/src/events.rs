use super::*;
use crate::actions::wrap;
use sha2::{Digest, Sha256};
use std::io::Read;
const BEHAVIOR: &str = "Browser.setDownloadBehavior";
fn defaults() -> Value {
    json!({"behavior":"default","eventsEnabled":false})
}

#[derive(Default)]
pub(super) struct DownloadScope {
    // Hold only across transitions, never while waiting for the file.
    transition: Mutex<()>,
    active: std::sync::Mutex<Option<Active>>,
}
struct Intent {
    target: String,
    filter: String,
    direct: bool,
}
struct Active {
    users: Vec<Arc<Intent>>,
    reset: wire::Reset,
}
pub(super) struct DownloadLease<'a>(Option<&'a DownloadScope>, Arc<Intent>);

impl DownloadScope {
    pub(super) fn direct_link(&self, id: &str, url: &str) -> bool {
        self.active
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .as_ref()
            .is_some_and(|a| {
                a.users.iter().any(|u| {
                    u.target == id && (u.direct || !u.filter.is_empty()) && url.contains(&u.filter)
                })
            })
    }
    pub(super) async fn enter<'a>(
        &'a self,
        link: &Link,
        path: &std::path::Path,
        id: &str,
        a: &Value,
    ) -> Result<DownloadLease<'a>> {
        let user = Arc::new(Intent {
            target: id.to_owned(),
            filter: a["url_contains"].as_str().unwrap_or_default().to_owned(),
            direct: a["action"] == "download",
        });
        let _transition = self.transition.lock().await;
        {
            let mut active = self.active.lock().unwrap_or_else(|e| e.into_inner());
            if let Some(cur) = active.as_mut() {
                cur.users.push(user.clone());
                return Ok(DownloadLease(Some(self), user));
            }
            *active = Some(Active {
                users: vec![user.clone()],
                reset: wire::Reset::arm(link, "", BEHAVIOR, defaults())?,
            });
        }
        let lease = DownloadLease(Some(self), user);
        link.send(
            "",
            BEHAVIOR,
            json!({"behavior":"allowAndName","eventsEnabled":true,
            "downloadPath":path.to_string_lossy().trim_start_matches(r"\\?\")}),
        )
        .await?;
        Ok(lease)
    }
    fn leave(&self, user: &Arc<Intent>, cancelled: bool) -> Option<wire::Reset> {
        let mut active = self.active.lock().unwrap_or_else(|e| e.into_inner());
        let users = &mut active.as_mut()?.users;
        users.retain(|u| !Arc::ptr_eq(u, user));
        if !users.is_empty() {
            return None;
        }
        let reset = active.take()?.reset;
        if cancelled {
            // Publish the reset under the same lock as the zero transition.
            drop(reset);
            None
        } else {
            Some(reset)
        }
    }
}
impl DownloadLease<'_> {
    async fn finish(mut self, link: &Link, result: Result<Value>) -> Result<Value> {
        let scope = self.0.context("DOWNLOAD_SCOPE")?;
        let _transition = scope.transition.lock().await;
        self.0 = None;
        if let Some(reset) = scope.leave(&self.1, false) {
            reset.restore(link).await.context("DOWNLOAD_RESET_FAILED")?;
        }
        result
    }
}
impl Drop for DownloadLease<'_> {
    fn drop(&mut self) {
        if let Some(scope) = self.0.take() {
            scope.leave(&self.1, true);
        }
    }
}

fn timeout_result() -> Value {
    json!({"matched":false,"timed_out":true})
}
impl Live {
    pub(super) async fn lifecycle(
        &self,
        db: &Db,
        task: &str,
        target: &str,
        a: &Value,
    ) -> Result<Value> {
        // A different task observing a popup must not advance the opener's cursor.
        let consume = !self
            .leases
            .borrow()
            .values()
            .any(|l| l.target == target && l.task != task);
        let mut result = self.link.lifecycle(target, a, consume).await?;
        if result["matched"] == true {
            self.sync_children(db).await?;
            if a["event"] == "popup_opened" {
                let id = req(&result, "target_id")?;
                let leases = self.leases.borrow();
                let owner = leases
                    .values()
                    .find(|l| l.generation == self.g && l.target == id);
                result["ownership"] = match owner {
                    Some(l) if l.task == task => {
                        result["lease_id"] = json!(l.id);
                        json!("mine")
                    }
                    Some(_) => json!("other_task"),
                    None => json!("unmanaged"),
                };
            }
        }
        Ok(result)
    }
    pub(super) async fn wait_event(
        &self,
        p: &Page,
        a: &Value,
        since: Option<u64>,
    ) -> Result<Value> {
        if a["event"] != "download_done" {
            return self.observe_event(p, a, since).await;
        }
        let scope = self
            .download_scope
            .enter(&self.link, &self.downloads, &p.id, a)
            .await?;
        if self
            .endpoint
            .as_ref()
            .is_some_and(|(cfg, _)| cfg.disposable)
        {
            eprintln!("download wait armed");
        }
        let result = self.observe_event(p, a, since).await;
        scope.finish(&self.link, result).await
    }
    async fn observe_event(&self, p: &Page, a: &Value, since: Option<u64>) -> Result<Value> {
        // p is the initial snapshot, including the session and event cursors.
        // Observers must never hold the writer gate while awaiting a match.
        let ms = a["timeout_ms"].as_u64().unwrap_or(5000);
        ensure!((1..=30000).contains(&ms), "INVALID_TIMEOUT");
        let event = req(a, "event")?;
        let goal = a["url_contains"].as_str().unwrap_or_default();
        match event {
            "selector_visible" | "dom_stable" => {
                let selector = a["selector"].as_str().or_else(|| a["ref"].as_str());
                ensure!(
                    event == "dom_stable" || selector.is_some(),
                    "INVALID_PARAMS"
                );
                let quiet = a["quiet_ms"].as_u64().unwrap_or(150);
                ensure!((1..=30000).contains(&quiet), "INVALID_PARAMS");
                let arg = json!({"op":event,"selector":selector,"timeout_ms":ms,"quiet_ms":quiet});
                let matched = self.query(p, &arg, ms / 1000 + 3).await? == true;
                Ok(json!({"matched":matched,"timed_out":!matched}))
            }
            "network_match" => {
                let start = since.unwrap_or_else(|| p.responses.last().map_or(0, |r| r.0));
                let lo = a["status_min"].as_u64().unwrap_or(200);
                let hi = a["status_max"].as_u64().unwrap_or(299);
                ensure!(lo >= 100 && lo <= hi && hi <= 599, "INVALID_PARAMS");
                let result = self
                    .link
                    .wait_session(p, ms, |t| {
                        t.get(&p.id)
                            .filter(|v| v.session == p.session)?
                            .responses
                            .iter()
                            .find(|(i, u, s, ..)| {
                                *i > start && u.contains(goal) && (lo..=hi).contains(s)
                            })
                            .map(|v| v.2)
                    })
                    .await;
                match result {
                    Ok(status) => Ok(json!({"matched":true,"timed_out":false,"status":status})),
                    Err(e) if e.is::<tokio::time::error::Elapsed>() => Ok(timeout_result()),
                    Err(e) => Err(e),
                }
            }
            "download_done" => {
                let cursor = a["since_seq"]
                    .as_u64()
                    .unwrap_or_else(|| p.download_cursor.load(std::sync::atomic::Ordering::SeqCst));
                let cap = a["max_bytes"].as_u64().unwrap_or(MAX_DOWNLOAD);
                ensure!((1..=MAX_DOWNLOAD).contains(&cap), "INVALID_LIMIT");
                let result = self
                    .link
                    .wait_session(p, ms, |tree| {
                        let current = tree.get(&p.id).filter(|x| x.session == p.session)?;
                        terminal(current, cursor, goal, p.frame_id())
                    })
                    .await;
                let d = match result {
                    Ok(v) => v?,
                    Err(e) if e.is::<tokio::time::error::Elapsed>() => return Ok(timeout_result()),
                    Err(e) => return Err(e),
                };
                p.download_cursor
                    .fetch_max(d.seq, std::sync::atomic::Ordering::SeqCst);
                let guid = d.guid;
                ensure!(
                    Uuid::parse_str(&guid)?.to_string() == guid,
                    "BAD_DOWNLOAD_ID"
                );
                let path = self.downloads.join(guid);
                let expected = d.bytes.context("DOWNLOAD_SIZE_UNKNOWN")?;
                ensure!(expected <= cap, "DOWNLOAD_TOO_LARGE");
                let mut proof =
                    tokio::task::spawn_blocking(move || file_proof(&path, expected, cap)).await??;
                proof["suggested_filename"] = json!(d.suggested_filename);
                Ok(json!({"matched":true,"timed_out":false,"seq":d.seq,"file":wrap(p,proof)}))
            }
            _ => bail!("INVALID_EVENT"),
        }
    }
    pub(super) async fn download(&self, p: &Page, a: &Value, sent: &wire::Sent) -> Result<Value> {
        let mut request = a.clone();
        request["since_seq"] = json!(p.download_seq);
        request["event"] = json!("download_done");
        request["kind"] = json!("click");
        req(a, "ref")?;
        let scope = self
            .download_scope
            .enter(&self.link, &self.downloads, &p.id, a)
            .await?;
        let result = async {
            self.trusted_click(p, &request, sent).await?;
            self.observe_event(p, &request, None).await
        }
        .await;
        scope.finish(&self.link, result).await
    }
}
const MAX_DOWNLOAD: u64 = 512 * 1024 * 1024;
fn file_proof(path: &std::path::Path, expected: u64, cap: u64) -> Result<Value> {
    // Completion may precede the final Windows rename or release of the handle.
    let start = Instant::now();
    let mut file = loop {
        if let Ok(f) = std::fs::File::open(path) {
            let meta = f.metadata()?;
            ensure!(
                meta.is_file() && path.canonicalize()? == path,
                "BAD_DOWNLOAD_PATH"
            );
            ensure!(meta.len() <= cap, "DOWNLOAD_TOO_LARGE");
            if meta.len() == expected {
                break f;
            }
        }
        ensure!(
            start.elapsed() < Duration::from_secs(1),
            "DOWNLOAD_NOT_FLUSHED"
        );
        std::thread::sleep(Duration::from_millis(15));
    };
    let before = file.metadata()?.modified()?;
    let mut hash = Sha256::new();
    let mut bytes = 0u64;
    let mut buf = [0u8; 65536];
    loop {
        let n = file.read(&mut buf)?;
        if n == 0 {
            break;
        }
        bytes += n as u64;
        ensure!(bytes <= cap, "DOWNLOAD_TOO_LARGE");
        hash.update(&buf[..n]);
    }
    let after = std::fs::metadata(path)?;
    ensure!(
        bytes == expected
            && after.len() == bytes
            && after.modified()? == before
            && path.canonicalize()? == path,
        "DOWNLOAD_CHANGED"
    );
    retention::mark(path, &file);
    Ok(json!({"path":path,"bytes":bytes,"sha256":format!("{:x}",hash.finalize())}))
}

fn terminal(
    current: &Page,
    cursor: u64,
    goal: &str,
    frame: &str,
) -> Option<Result<wire::Download>> {
    if current
        .downloads
        .first()
        .is_some_and(|d| d.seq > cursor.saturating_add(1))
    {
        return Some(Err(anyhow::anyhow!("DOWNLOAD_HISTORY_LOST")));
    }
    let d = current.downloads.iter().find(|d| {
        d.seq > cursor
            && d.owners.iter().any(|o| o == frame)
            && d.url.contains(goal)
            && matches!(d.state.as_str(), "canceled" | "completed")
    })?;
    match d.state.as_str() {
        "canceled" => Some(Err(anyhow::anyhow!("DOWNLOAD_CANCELED"))),
        "completed" => Some(Ok(d.clone())),
        _ => None,
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stale_downloads_never_match_after_eviction() {
        let mut p = Page::default();
        for seq in 1..=110 {
            p.downloads.push(wire::Download {
                seq,
                guid: seq.to_string(),
                owners: vec!["a".into()],
                suggested_filename: String::new(),
                url: "demo".into(),
                state: "completed".into(),
                bytes: Some(1),
            });
            if p.downloads.len() > 32 {
                p.downloads.remove(0);
            }
        }
        assert!(terminal(&p, 110, "demo", "a").is_none());
        assert!(terminal(&p, 1, "demo", "a").is_some_and(|x| x.is_err()));
        assert!(terminal(&p, 109, "demo", "a").is_some_and(|x| x.is_ok_and(|d| d.seq == 110)));
    }
}
