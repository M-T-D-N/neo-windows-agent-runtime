use super::*;
use crate::wire::Sent;
impl Live {
    pub(crate) async fn denied(&self, p: &Page) -> Option<Value> {
        let now = self.link.tree.borrow().get(&p.id).cloned()?;
        if now.dialog_pending
            && !matches!(
                now.last_dialog["handled"].as_str(),
                Some("manual" | "deferred")
            )
        {
            let _ = self
                .link
                .wait(350, |t| {
                    t.get(&p.id)
                        .is_none_or(|v| !v.dialog_pending || v.dialog > now.dialog)
                        .then_some(())
                })
                .await;
        }
        self.link.tree.borrow().get(&p.id)?.denied_since(p)
    }
    pub(crate) async fn until_deferred(&self, p: &Page) {
        let mut tree = self.link.tree.clone();
        loop {
            if tree.borrow_and_update().get(&p.id).is_some_and(|v| {
                v.dialog > p.dialog
                    && v.blocked["handled"] == "deferred"
                    && v.blocked["seq"].as_u64().is_some_and(|n| n > p.dialog)
            }) {
                return;
            }
            if tree.changed().await.is_err() {
                std::future::pending::<()>().await
            }
        }
    }
    pub(crate) async fn interaction(
        &self,
        root: &Page,
        p: &Page,
        op: &str,
        a: &Value,
    ) -> Result<Value> {
        ensure!(!p.dialog_pending && !root.dialog_pending, "DIALOG_PENDING");
        // javascriptDialogClosed is a browser notification, not a renderer
        // fence. Resume the same isolated world before changing widget focus.
        // Never change viewport metrics for input.
        let focus = root.focus.clone().lock_owned().await;
        if root.dialog > 0 {
            self.evaluate_frame(root, None, "void 0".into(), false, 4)
                .await?;
            self.check_document(root)?;
        }
        let sent = Sent::default();
        let focus_reset = wire::Reset::arm(
            &self.link,
            &root.session,
            "Emulation.setFocusEmulationEnabled",
            json!({"enabled":false}),
        )?;
        let run = async {
            self.link
                .send(
                    &root.session,
                    "Emulation.setFocusEmulationEnabled",
                    json!({"enabled":true}),
                )
                .await?;
            self.link.start_action(root);
            if p.id != root.id {
                self.link.start_action(p);
            }
            match op {
                "act" => self.act(p, a, &sent).await,
                _ if a["action"] == "download" => self.download(p, a, &sent).await,
                _ => self.upload(p, a, &sent).await,
            }
        };
        let result = tokio::select! {
            r=run=>r,
            _=self.until_deferred(p),if a["dialog_policy"]["mode"]=="defer"=>Err(anyhow::anyhow!("DIALOG_DEFERRED")),
        };
        let (confirmed, in_flight) = sent.seal();
        let dispatched = confirmed || in_flight;
        // A user-deferred dialog blocks renderer IPC. Keep ownership of the
        // reset until the real close event. A later action cannot overtake it.
        let link = self.link.clone();
        let page = root.clone();
        let dialog = p.clone();
        let pending = link
            .tree
            .borrow()
            .get(&p.id)
            .is_some_and(|q| q.dialog_pending);
        let reset = async move {
            let _guard = focus;
            let mut tree = link.tree.clone();
            let mut lost = link.lost.clone();
            loop {
                if *lost.borrow() {
                    return true;
                }
                {
                    let t = tree.borrow_and_update();
                    if t.get(&page.id).is_none_or(|q| q.session != page.session) {
                        return true;
                    }
                    if t.get(&dialog.id)
                        .is_none_or(|q| q.session != dialog.session || !q.dialog_pending)
                    {
                        break;
                    }
                }
                tokio::select! {
                    _=tree.changed()=>{},
                    _=lost.changed()=>{},
                }
            }
            let ack = focus_reset.restore(&link).await;
            let ok = match ack {
                Ok(_) => true,
                Err(e) => {
                    matches!(
                        e.to_string().as_str(),
                        "SESSION_DETACHED" | "TARGET_CLOSED" | "TARGET_CRASHED"
                    ) || *link.lost.borrow()
                        || link
                            .tree
                            .borrow()
                            .get(&page.id)
                            .is_none_or(|q| q.session != page.session)
                }
            };
            if !ok {
                eprintln!("input viewport cleanup unconfirmed")
            }
            ok
        };
        if pending {
            tokio::spawn(reset);
        } else if !reset.await && result.is_ok() {
            return Ok(json!({"code":"FOCUS_RESET_FAILED","dispatched":dispatched}));
        }
        if let Some(mut denied) = self.denied(p).await {
            denied["dispatched"] = json!(dispatched);
            return Ok(denied);
        }
        if in_flight {
            return Ok(json!({"code":"DISPATCH_OUTCOME_UNKNOWN","dispatched":true}));
        }
        if op != "act" {
            return result;
        }
        let mut actual = match result {
            Ok(v) => v,
            Err(e) if !dispatched => return Err(e),
            Err(e) if matches!(a["kind"].as_str(), Some("fill" | "select")) => {
                let code = if e.to_string() == "COUNTER_MISMATCH" {
                    "COUNTER_MISMATCH"
                } else {
                    "READBACK_MISMATCH"
                };
                return Ok(json!({"code":code,"dispatched":true}));
            }
            Err(_) => json!({"observation_unavailable":true}),
        };
        if !dispatched {
            bail!("INPUT_NOT_DISPATCHED")
        }
        let mut state = self.post_state(p, &actual);
        if state == "unconfirmed" {
            let _ = self
                .link
                .wait(100, |t| {
                    t.get(&p.id)
                        .is_none_or(|q| q.navigation != p.navigation || q.load != p.load)
                        .then_some(())
                })
                .await;
            state = self.post_state(p, &actual);
        }
        if state == "unconfirmed" {
            // A lost transport is not proof of a click or of page disappearance.
            return Ok(json!({"code":"DISPATCH_OUTCOME_UNKNOWN","dispatched":true}));
        }
        if !actual.is_object() || actual["not_clicked"] == true {
            actual = json!({})
        }
        actual["ok"] = json!(true);
        actual["dispatched"] = json!(true);
        actual["post_state"] = json!(state);
        if let Some(q) = self.link.tree.borrow().get(&p.id)
            && q.dialog > p.dialog
        {
            actual["dialog"] = q.last_dialog.clone();
        }
        let mut out = wrap(p, actual.clone());
        for k in [
            "ok",
            "dispatched",
            "post_state",
            "dialog",
            "scroll_x",
            "scroll_y",
            "scroll_height",
            "client_height",
        ] {
            if let Some(v) = actual.get(k) {
                out[k] = v.clone()
            }
        }
        Ok(out)
    }
    fn post_state(&self, p: &Page, v: &Value) -> &'static str {
        if *self.link.lost.borrow() {
            return "unconfirmed";
        }
        let t = self.link.tree.borrow();
        let Some(q) = t.get(&p.id) else {
            return "target_closed";
        };
        if q.dialog > p.dialog {
            return "dialog_opened";
        }
        if q.navigation != p.navigation
            || q.load != p.load
            || q.same_doc != p.same_doc
            || (p.frame_id() == p.id && q.url != p.url)
        {
            return "navigated";
        }
        if v["not_clicked"] == true {
            return "element_gone";
        }
        if v.get("value").is_some() || v.get("scroll_y").is_some() {
            return "present";
        }
        "unconfirmed"
    }
    pub(crate) async fn trusted_click(&self, p: &Page, a: &Value, sent: &Sent) -> Result<()> {
        let ctx = self.world(p, None).await?;
        let point = self.js_in(p, ctx, "point", a).await?;
        Self::available(&point)?;
        let coords = self.pointer_coordinates(p, &point).await?;
        let ((x, y), _) = coords;
        let sid = &p.session;
        // Chromium raises even a minimized window for a foreground _blank tab.
        // Use Chromium's Alt-click download gesture only for a matching link.
        let direct_download = a["kind"] == "click"
            && point["blank"]
                .as_str()
                .is_some_and(|url| self.download_scope.direct_link(&p.id, url));
        let mouse = |ty: &str, button: &str, buttons: u8, count: u8| json!({"type":ty,"modifiers":if direct_download {1} else {0},"x":x,"y":y,"button":button,"buttons":buttons,"clickCount":count,"pointerType":"mouse"});
        let method = "Input.dispatchMouseEvent";
        // A cold widget can ACK a press before routing it to the document.
        // Prime the input route once per widget. Repeated moves to the same
        // hidden widget are coalesced at the compositor's background rate.
        let mut pointer = p.pointer_session.lock().await;
        if a["kind"] == "hover" {
            p.policy.set_rule(sid, a)?;
            return self
                .link
                .tracked(
                    sid,
                    method,
                    mouse("mouseMoved", "none", 0, 0),
                    4,
                    Some(sent.clone()),
                )
                .await
                .map(|_| ());
        }
        if *pointer != *sid {
            self.link
                .send(sid, method, mouse("mouseMoved", "none", 0, 0))
                .await?;
            pointer.clone_from(sid);
        }
        drop(pointer);
        let clicks = if a["kind"] == "dblclick" { 2 } else { 1 };
        for count in 1..=clicks {
            let check = self.js_in(p, ctx, "confirm", a).await?;
            Self::available(&check)?;
            ensure!(
                self.pointer_coordinates(p, &check).await? == coords
                    && check["blank"] == point["blank"],
                "ELEMENT_CHANGED"
            );
            if count > 1 {
                self.check_document(p)?;
            } else {
                p.policy.set_rule(sid, a)?;
            }
            self.link
                .tracked(
                    sid,
                    method,
                    mouse("mousePressed", "left", 1, count),
                    4,
                    Some(sent.clone()),
                )
                .await?;
            self.link
                .send(sid, method, mouse("mouseReleased", "left", 0, count))
                .await?;
        }
        Ok(())
    }
    async fn act(&self, p: &Page, a: &Value, sent: &Sent) -> Result<Value> {
        let kind = req(a, "kind")?;
        req(a, "ref")?;
        if kind == "scroll" {
            let mut args = a.clone();
            ensure!(
                a.get("delta_x").is_some() || a.get("delta_y").is_some(),
                "INVALID_DELTA"
            );
            for k in ["delta_x", "delta_y"] {
                if let Some(v) = a.get(k) {
                    ensure!(v.as_f64().is_some_and(f64::is_finite), "INVALID_DELTA");
                } else {
                    args[k] = json!(0);
                }
            }
            p.policy.set_rule(&p.session, a)?;
            let result = self.js(p, "act", &args).await?;
            Self::available(&result)?;
            sent.sent();
            return Ok(result);
        }
        let mut selected = None;
        if matches!(kind, "click" | "hover" | "dblclick") {
            self.trusted_click(p, a, sent).await?;
        } else {
            ensure!(
                matches!(kind, "fill" | "select" | "press" | "type"),
                "INVALID_PARAMS"
            );
            let value = req(a, "value")?;
            if kind == "press" {
                keys::parse(value)?;
            }
            if kind == "type" {
                ensure!(!norm(value).is_empty(), "INVALID_PARAMS");
            }
            let focus_only = matches!(kind, "press" | "type");
            if !focus_only {
                p.policy.set_rule(&p.session, a)?;
            }
            let v = self.js(p, "act", a).await?;
            Self::available(&v)?;
            if focus_only {
                p.policy.set_rule(&p.session, a)?;
            }
            if v["filled"] == true || kind == "select" {
                sent.sent();
                if kind == "select" {
                    selected = Some(req(&v, "selected")?.to_owned());
                }
            } else if kind == "press" {
                self.press(p, value, sent).await?
            } else if kind == "fill" && norm(value).is_empty() {
                self.press(p, "Backspace", sent).await?
            } else {
                for (i, line) in norm(value).split('\n').enumerate() {
                    if i != 0 {
                        self.check_document(p)?;
                        self.press(p, "Enter", sent).await?;
                    }
                    if !line.is_empty() {
                        self.check_document(p)?;
                        self.link
                            .tracked(
                                &p.session,
                                "Input.insertText",
                                json!({"text":line}),
                                4,
                                Some(sent.clone()),
                            )
                            .await?;
                    }
                }
            }
        }
        let actual = self.js(p, "check", a).await?;
        if matches!(kind, "fill" | "select") {
            let expected = norm(selected.as_deref().unwrap_or(req(a, "value")?));
            ensure!(
                norm(req(&actual, "value")?) == expected,
                "READBACK_MISMATCH"
            );
            if a["counter"].is_string() {
                ensure!(
                    actual["counter"].as_u64() == Some(expected.chars().count() as u64),
                    "COUNTER_MISMATCH"
                )
            }
        }
        Ok(actual)
    }
    fn check_document(&self, p: &Page) -> Result<()> {
        let tree = self.link.tree.borrow();
        let q = tree.get(&p.id).context("TARGET_CLOSED")?;
        ensure!(
            p.session == q.session
                && p.navigation == q.navigation
                && p.load == q.load
                && p.same_doc == q.same_doc
                && p.dialog == q.dialog
                && !q.dialog_pending,
            "CONTEXT_DESTROYED"
        );
        Ok(())
    }
    async fn press(&self, p: &Page, key: &str, sent: &Sent) -> Result<()> {
        let [down, up] = keys::parse(key)?;
        self.link
            .tracked(
                &p.session,
                "Input.dispatchKeyEvent",
                down,
                4,
                Some(sent.clone()),
            )
            .await?;
        self.link
            .send(&p.session, "Input.dispatchKeyEvent", up)
            .await?;
        Ok(())
    }
}
