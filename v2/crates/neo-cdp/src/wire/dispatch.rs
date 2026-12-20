use super::*;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum SessionState {
    #[default]
    Detached,
    Initializing,
    Ready,
    Crashed,
    Closing,
}
pub(super) fn classify(msg: &str) -> &'static str {
    let s = msg.to_ascii_lowercase();
    if s.contains("crash") {
        "TARGET_CRASHED"
    } else if s.contains("target closed")
        || s.contains("target with given id")
        || s.contains("target not found")
        || s.contains("no target")
        || s.contains("target has been closed")
    {
        "TARGET_CLOSED"
    } else if s.contains("session")
        && (s.contains("closed")
            || s.contains("not found")
            || s.contains("detached")
            || s.contains("no session"))
    {
        "SESSION_DETACHED"
    } else if s.contains("context")
        && (s.contains("destroy")
            || s.contains("find")
            || s.contains("not found")
            || s.contains("available"))
    {
        "CONTEXT_DESTROYED"
    } else if s.contains("frame")
        && (s.contains("detach") || s.contains("not found") || s.contains("no frame"))
    {
        "FRAME_DETACHED"
    } else if s.contains("timed out") || s.contains("timeout") {
        "CDP_TIMEOUT"
    } else {
        "CDP_REJECTED"
    }
}
struct Pending {
    sid: String,
    resume: bool,
    reply: Reply,
}
#[derive(Default)]
pub(super) struct Dispatch {
    seq: u64,
    pending: HashMap<u64, Pending>,
    pub(super) dialogs: HashMap<u64, (String, Instant, u64)>,
    pub(super) batch: Vec<Value>,
}
impl Dispatch {
    pub(super) fn enqueue(&mut self, mut msg: Value, reply: Option<Reply>) {
        self.seq += 1;
        let id = self.seq;
        msg["id"] = json!(id);
        let sid = msg["sessionId"].as_str().unwrap_or_default();
        let automatic = reply.is_none();
        if let Some(reply) = reply {
            self.pending.retain(|_, p| !p.reply.is_closed());
            self.pending.insert(
                id,
                Pending {
                    sid: sid.to_owned(),
                    resume: msg["method"] == "Runtime.runIfWaitingForDebugger",
                    reply,
                },
            );
        }
        if automatic && msg["method"] == "Page.handleJavaScriptDialog" {
            self.dialogs.insert(id, (sid.to_owned(), Instant::now(), 0));
        }
        self.batch.push(msg);
    }
    pub(super) fn resolve(&mut self, id: u64, mut v: Value) {
        if let Some(p) = self.pending.remove(&id) {
            let _ = p.reply.send(if let Some(e) = v.get("error") {
                let msg = e["message"].as_str().unwrap_or_default();
                if p.resume
                    && matches!(
                        msg,
                        "Already running"
                            | "Target is already running"
                            | "Not waiting for debugger"
                    )
                {
                    Ok(json!({}))
                } else {
                    Err(anyhow::anyhow!(classify(msg)))
                }
            } else {
                // Transfer the parsed payload, including multi-MiB PNGs, once.
                Ok(v.get_mut("result").map(Value::take).unwrap_or_default())
            });
        }
    }
    pub(super) fn fail(&mut self, sid: &str, why: &'static str) {
        if sid.is_empty() {
            return;
        }
        self.dialogs.retain(|_, v| v.0 != sid);
        let ids: Vec<_> = self
            .pending
            .iter()
            .filter(|(_, p)| p.sid == sid)
            .map(|(&k, _)| k)
            .collect();
        if !ids.is_empty() {
            eprintln!("CDP {why} cancelled {} in-flight requests", ids.len());
        }
        for id in ids {
            if let Some(p) = self.pending.remove(&id) {
                let _ = p.reply.send(Err(anyhow::anyhow!(why)));
            }
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn mixed_batch_and_session_abort() -> Result<()> {
        let mut d = Dispatch::default();
        let (a, x) = oneshot::channel();
        let (b, y) = oneshot::channel();
        d.enqueue(json!({"sessionId":"a","method":"Page.enable"}), Some(a));
        d.enqueue(
            json!({"sessionId":"a","method":"Page.handleJavaScriptDialog"}),
            None,
        );
        d.enqueue(json!({"sessionId":"b","method":"Page.enable"}), Some(b));
        assert_eq!(d.batch[1]["id"], 2);
        assert!(d.dialogs.contains_key(&2));
        d.fail("a", "TARGET_CRASHED");
        assert!(d.dialogs.is_empty());
        d.resolve(1, json!({"result":false}));
        d.resolve(3, json!({"result":true}));
        assert_eq!(
            x.await?.err().context("missing failure")?.to_string(),
            "TARGET_CRASHED"
        );
        assert_eq!(y.await??, true);
        assert!(d.pending.is_empty());
        Ok(())
    }
    #[test]
    fn error_codes() {
        for (e, k) in [
            ("Target crashed", "TARGET_CRASHED"),
            ("No target with given id found", "TARGET_CLOSED"),
            ("Session with given id not found", "SESSION_DETACHED"),
            ("Execution context was destroyed.", "CONTEXT_DESTROYED"),
            ("Frame detached", "FRAME_DETACHED"),
            ("timed out", "CDP_TIMEOUT"),
            ("unknown https://invalid", "CDP_REJECTED"),
        ] {
            assert_eq!(classify(e), k)
        }
    }
}
