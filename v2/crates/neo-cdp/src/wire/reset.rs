use super::*;

type Permit = mpsc::OwnedPermit<(Value, Reply, Option<Sent>)>;

// Reserve capacity before changing CDP state. Cancellation cannot wait for a
// runtime task or lose its reset to a full queue. The same FIFO orders both.
pub(crate) struct Reset {
    slot: Option<Permit>,
    frame: Value,
}

impl Reset {
    pub(crate) fn arm(link: &Link, sid: &str, method: &str, params: Value) -> Result<Self> {
        let slot = link
            .tx
            .clone()
            .try_reserve_owned()
            .map_err(|_| anyhow::anyhow!("CDP_RESET_UNAVAILABLE"))?;
        let mut frame = json!({"method":method,"params":params});
        if !sid.is_empty() {
            frame["sessionId"] = json!(sid);
        }
        Ok(Self {
            slot: Some(slot),
            frame,
        })
    }

    pub(crate) async fn restore(mut self, link: &Link) -> Result<Value> {
        let ack = link
            .send(
                self.frame["sessionId"].as_str().unwrap_or_default(),
                req(&self.frame, "method")?,
                self.frame["params"].clone(),
            )
            .await?;
        self.slot = None;
        Ok(ack)
    }
}

impl Drop for Reset {
    fn drop(&mut self) {
        if let Some(slot) = self.slot.take() {
            slot.send((self.frame.take(), oneshot::channel().0, None));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn pair() -> (Link, mpsc::Receiver<(Value, Reply, Option<Sent>)>) {
        let (tx, rx) = mpsc::channel(2);
        let (state, tree) = watch::channel(Tree::new());
        (
            Link {
                #[cfg(feature = "lifecycle-fixture")]
                silence: Default::default(),
                tx,
                state,
                tree,
                lost: watch::channel(false).1,
                destroyed: watch::channel(0).1,
                history: watch::channel(history::History::default()).0,
            },
            rx,
        )
    }
    #[tokio::test]
    async fn cancellation_during_enable_queues_resets_even_at_capacity() -> Result<()> {
        for (sid, on, off, params) in [
            (
                "page",
                "Page.setInterceptFileChooserDialog",
                "Page.setInterceptFileChooserDialog",
                json!({"enabled":false}),
            ),
            ("page", "Fetch.enable", "Fetch.disable", json!({})),
            (
                "page",
                "Emulation.setFocusEmulationEnabled",
                "Emulation.setFocusEmulationEnabled",
                json!({"enabled":false}),
            ),
            (
                "",
                "Browser.setDownloadBehavior",
                "Browser.setDownloadBehavior",
                json!({"behavior":"default","eventsEnabled":false}),
            ),
        ] {
            let (link, mut rx) = pair();
            let guard = Reset::arm(&link, sid, off, params.clone())?;
            let mut op = Box::pin(async move {
                link.send(sid, on, json!({})).await?;
                guard.restore(&link).await
            });
            assert!(futures_util::poll!(&mut op).is_pending());
            assert_eq!(rx.capacity(), 0);
            drop(op);
            assert_eq!(rx.try_recv()?.0["method"], on);
            let frame = rx.try_recv()?.0;
            assert_eq!(frame["method"], off);
            assert_eq!(frame["params"], params);
            assert_eq!(
                frame["sessionId"].as_str(),
                (!sid.is_empty()).then_some(sid)
            );
        }
        Ok(())
    }
    #[tokio::test]
    async fn acknowledged_reset_disarms_the_reserved_frame() -> Result<()> {
        let (link, mut rx) = pair();
        let guard = Reset::arm(&link, "tab", "Fetch.disable", json!({}))?;
        let mut op = Box::pin(guard.restore(&link));
        assert!(futures_util::poll!(&mut op).is_pending());
        let (frame, reply, _) = rx.try_recv()?;
        assert_eq!(frame["method"], "Fetch.disable");
        assert!(reply.send(Ok(json!({}))).is_ok());
        op.await?;
        assert!(rx.try_recv().is_err());
        assert_eq!(rx.capacity(), 2);
        Ok(())
    }
    #[tokio::test]
    async fn overlapping_downloads_only_reset_after_last_drop() -> Result<()> {
        let (link, mut rx) = pair();
        let scope = crate::events::DownloadScope::default();
        let path = std::path::Path::new("downloads");
        let opts = json!({"url_contains":"/report"});
        let mut start = Box::pin(scope.enter(&link, path, "a", &opts));
        assert!(futures_util::poll!(&mut start).is_pending());
        let (on, reply, _) = rx.try_recv()?;
        assert_eq!(on["params"]["behavior"], "allowAndName");
        assert!(reply.send(Ok(json!({}))).is_ok());
        let first = start.await?;
        assert!(scope.direct_link("a", "https://example.test/report"));
        assert!(!scope.direct_link("b", "https://example.test/report"));
        assert!(!scope.direct_link("a", "https://example.test/other"));
        let second = scope.enter(&link, path, "a", &opts).await?;
        drop(first);
        assert!(rx.try_recv().is_err());
        drop(second);
        assert_eq!(rx.try_recv()?.0["params"]["behavior"], "default");
        let mut next = Box::pin(scope.enter(&link, path, "a", &opts));
        assert!(futures_util::poll!(&mut next).is_pending());
        drop(next);
        assert_eq!(rx.try_recv()?.0["params"]["behavior"], "allowAndName");
        assert_eq!(rx.try_recv()?.0["params"]["behavior"], "default");
        Ok(())
    }
}
