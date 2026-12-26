mod capture;
pub(crate) mod frames;
mod interaction;
mod keys;
use super::*;
use base64::{Engine, engine::general_purpose::STANDARD};
use neo_store::{Event, Job};
use sha2::{Digest, Sha256};
use std::sync::atomic::Ordering;
// The dialog command can lose its session just before targetDestroyed.
// Only this ambiguous outcome waits for physical disappearance.
fn close_outcome(current: Option<&Page>, prior: &Page, opted_in: bool) -> Option<Option<Value>> {
    let Some(page) = current else {
        return Some(None);
    };
    let d = page.denied_since(prior)?;
    if opted_in && d["dialog_type"] == "beforeunload" && d["handled"] == "unknown" {
        return None;
    }
    Some(Some(d))
}
struct ClearSubmission<'a>(&'a Page);
impl Drop for ClearSubmission<'_> {
    fn drop(&mut self) {
        if let Ok(mut slot) = self.0.submission.lock() {
            *slot = None;
        }
    }
}
struct Closing<'a>(&'a Live, &'a Page, &'a str);
impl Drop for Closing<'_> {
    fn drop(&mut self) {
        self.1.closing.store(false, Ordering::SeqCst);
        self.0.link.state.send_modify(|t| {
            if let Some(p) = t.get_mut(&self.1.id)
                && p.session == self.1.session
                && p.state == SessionState::Closing
            {
                p.state = SessionState::Ready;
            }
        });
        self.0.closing_ids.send_modify(|ids| {
            ids.remove(self.2);
        });
    }
}
pub(super) fn wrap(p: &Page, data: Value) -> Value {
    wrap_json(p, &data.to_string())
}
pub(super) fn wrap_json(p: &Page, data: &str) -> Value {
    let mut bytes = *Uuid::new_v4().as_bytes();
    bytes[6] ^= Uuid::new_v4().as_bytes()[0];
    bytes[8] ^= Uuid::new_v4().as_bytes()[1];
    let n = Uuid::from_bytes(bytes).simple().to_string();
    let origin = url::Url::parse(&p.url)
        .map(|u| u.origin().ascii_serialization())
        .unwrap_or_else(|_| "null".into());
    json!({"nonce":n,"frame":format!("[UNTRUSTED_PAGE_CONTENT nonce={n} origin={origin}]\n{data}\n[/UNTRUSTED_PAGE_CONTENT nonce={n}]")})
}
pub(super) fn wait_for_dom(a: &Value) -> Result<bool> {
    let dom = match a.get("wait_until") {
        None => false,
        Some(v) if v == "load" => false,
        Some(v) if v == "domcontentloaded" => true,
        _ => bail!("INVALID_PARAMS"),
    };
    Ok(dom)
}
pub(super) struct Capture {
    op: &'static str,
    dest: Option<capture::Destination>,
}
impl Capture {
    pub(super) async fn prepare(a: &Value) -> Result<Self> {
        let (op, ext) = match req(a, "format")? {
            "pdf" => ("Page.printToPDF", "pdf"),
            "screenshot" => ("Page.captureScreenshot", "png"),
            _ => bail!("INVALID_PARAMS"),
        };
        let dest = if let Some(path) = a.get("path") {
            let raw = path.as_str().context("INVALID_PATH")?.to_owned();
            Some(
                tokio::task::spawn_blocking(move || capture::Destination::check(raw, ext))
                    .await??,
            )
        } else {
            None
        };
        Ok(Self { op, dest })
    }
}
fn upload_files(paths: Vec<Value>) -> Result<(Vec<String>, Value)> {
    let mut files = vec![];
    let mut expected = vec![];
    for raw in paths {
        let path = std::path::Path::new(raw.as_str().context("INVALID_PATH")?).canonicalize()?;
        ensure!(path.is_file(), "MISSING_FILE");
        let file = path.to_str().context("INVALID_PATH")?;
        let name = path
            .file_name()
            .and_then(|s| s.to_str())
            .context("INVALID_PATH")?;
        files.push(file.trim_start_matches(r"\\?\").to_owned());
        expected.push(json!({"name":name,"bytes":path.metadata()?.len()}));
    }
    Ok((files, Value::Array(expected)))
}
fn finish_capture(result: Result<Value>, stop: Result<Value>) -> Result<Value> {
    let value = result?;
    stop.context("SCREENCAST_STOP_FAILED")?;
    Ok(value)
}
fn finish_upload(result: Result<Value>, reset: Result<Value>) -> Result<Value> {
    let value = result?;
    if let Err(e) = reset
        && !matches!(
            e.to_string().as_str(),
            "TARGET_CLOSED" | "SESSION_DETACHED" | "FRAME_DETACHED"
        )
    {
        return Err(e);
    }
    Ok(value)
}
fn norm(s: &str) -> String {
    s.replace('\u{a0}', " ")
        .replace('\u{200b}', "")
        .replace("\r\n", "\n")
}
impl Link {
    pub(super) async fn capture_frame(&self, sid: &str, start: Result<Value>) -> Result<Value> {
        // The compositor reports device pixels, even when a second DevTools
        // client emulates a different device scale. Normalize the clip without
        // setting or clearing another session's metrics.
        let result = async {
            start?;
            let metrics = self.send(sid,"Page.getLayoutMetrics",json!({})).await.context("LAYOUT_FAILED")?;
            let viewport=&metrics["cssVisualViewport"];
            let width=viewport["clientWidth"].as_f64().context("LAYOUT_FAILED")?;
            let device=metrics["visualViewport"]["clientWidth"].as_f64().context("LAYOUT_FAILED")?;
            ensure!(width>0. && device>0., "LAYOUT_FAILED");
            let clip=json!({"x":viewport["pageX"],"y":viewport["pageY"],"width":width,"height":viewport["clientHeight"],"scale":width/device});
            self.timed(sid,"Page.captureScreenshot",json!({"clip":clip,"captureBeyondViewport":false}),20).await.context("SCREENSHOT_FAILED")
        }.await;
        let stop = self.send(sid, "Page.stopScreencast", json!({})).await;
        finish_capture(result, stop)
    }
}
impl Live {
    async fn eval(&self, p: &Page, expression: String) -> Result<Value> {
        self.evaluate_frame(p, None, expression, false, 4).await
    }
    pub(super) async fn evaluate_frame(
        &self,
        p: &Page,
        frame: Option<&str>,
        expression: String,
        gesture: bool,
        seconds: u64,
    ) -> Result<Value> {
        let context = self.world(p, frame).await?;
        self.in_world(p, context, expression, gesture, seconds)
            .await
    }
    pub(super) async fn world(&self, p: &Page, frame: Option<&str>) -> Result<u64> {
        let frame =
            if let Some(id) = frame.or_else(|| (!p.parents.is_empty()).then(|| p.frame_id())) {
                id.to_owned()
            } else {
                let r = self
                    .link
                    .send(&p.session, "Page.getFrameTree", json!({}))
                    .await?;
                req(&r["frameTree"]["frame"], "id")?.to_owned()
            };
        let world = self
            .link
            .send(
                &p.session,
                "Page.createIsolatedWorld",
                json!({"frameId":frame,"worldName":"neo-v2-isolated"}),
            )
            .await?;
        let context = world["executionContextId"]
            .as_u64()
            .context("WORLD_MISSING")?;
        Ok(context)
    }
    async fn in_world(
        &self,
        p: &Page,
        context: u64,
        expression: String,
        gesture: bool,
        seconds: u64,
    ) -> Result<Value> {
        let v=self.link.timed(&p.session,"Runtime.evaluate",json!({"contextId":context,"expression":expression,"returnByValue":true,"awaitPromise":true,"userGesture":gesture}),seconds).await?;
        ensure!(v.get("exceptionDetails").is_none(), "PAGE_OPERATION_FAILED");
        Ok(v["result"]["value"].clone())
    }
    pub(super) async fn js(&self, p: &Page, op: &str, a: &Value) -> Result<Value> {
        let context = self.world(p, None).await?;
        self.js_in(p, context, op, a).await
    }
    async fn js_in(&self, p: &Page, context: u64, op: &str, a: &Value) -> Result<Value> {
        let params = json!({"op":op,"root_selector":a["root_selector"],"ref":a["ref"],"value":a["value"],"kind":a["kind"],"counter":a["counter"],"images":a["images"],"delta_x":a["delta_x"],"delta_y":a["delta_y"]});
        self.in_world(
            p,
            context,
            format!("({})({params})", include_str!("page.js")),
            // A completed edit needs sticky activation for Chromium's beforeunload
            // protection. Grant it at readback, outside the fill event handlers.
            (op == "act" && a["kind"] == "click")
                || (op == "check"
                    && matches!(
                        a["kind"].as_str(),
                        Some("fill" | "type" | "select" | "press")
                    )),
            if op == "image" { 20 } else { 4 },
        )
        .await
    }
    pub(super) async fn close(&self, db: &Db, l: &Lease, p: &Page, a: &Value) -> Result<Value> {
        ensure!(!p.dialog_pending, "DIALOG_PENDING");
        // Reserve parking only for the last page, before arming the session.
        p.closing.store(true, Ordering::SeqCst);
        let _closing = Closing(self, p, &l.id);
        self.closing_ids.send_modify(|ids| {
            ids.insert(l.id.clone());
        });
        self.link.state.send_modify(|t| {
            if let Some(q) = t.get_mut(&p.id)
                && q.session == p.session
                && q.state == SessionState::Ready
            {
                q.state = SessionState::Closing;
            }
        });
        let has_other = || {
            self.link
                .tree
                .borrow()
                .values()
                .any(|t| t.kind == "page" && !t.closing.load(Ordering::SeqCst))
        };
        let mut last = false;
        // Only parkers coordinate. An unrelated slow Page.close never holds this lock.
        if !has_other() {
            let _reservation = self.parking.lock().await;
            if !has_other() {
                self.create().await?;
                last = true;
            }
        }
        p.policy.set_rule(&p.session, a)?;
        let result = self.link.send(&p.session, "Page.close", json!({})).await;
        let opted_in = a["dialog_policy"]["mode"] == "accept_beforeunload";
        let outcome = self
            .link
            .wait(1500, |m| close_outcome(m.get(&l.target), p, opted_in))
            .await;
        // Recheck the final state at timeout. A failed dialog ACK alone proves
        // neither acceptance nor closure. Never close a lease on transport loss.
        let blocked = match outcome {
            Ok(v) => v,
            Err(_) => match close_outcome(self.link.tree.borrow().get(&l.target), p, false) {
                Some(v) => v,
                None => {
                    result?;
                    bail!("CLOSE_UNCONFIRMED")
                }
            },
        };
        if let Some(mut data) = blocked {
            self.mark(db, l, &l.url, "dirty").await?;
            data["closed"] = json!(false);
            return Ok(data);
        }
        let mut store = db.lock().await;
        if l.dirty != "clean" {
            store.confirm_forced_close(l).await?
        } else {
            store.close_lease(l).await?
        }
        self.leases.send_modify(|m| {
            m.remove(&l.id);
        });
        Ok(json!({"closed":true,"parked":last}))
    }
    pub(super) async fn navigate(&self, db: &Db, l: &Lease, p: &Page, a: &Value) -> Result<Value> {
        ensure!(!p.dialog_pending, "DIALOG_PENDING");
        let result = tokio::select! {
            v=self.navigate_inner(db,l,p,a)=>v,
            _=self.until_deferred(p),if a["dialog_policy"]["mode"]=="defer"=>Err(anyhow::anyhow!("DIALOG_DEFERRED"))
        };
        if let Some(mut d) = self.denied(p).await {
            d["navigated"] = json!(false);
            self.mark(db, l, &l.url, "dirty").await?;
            return Ok(d);
        }
        let mut r = result?;
        if let Some(q) = self.link.tree.borrow().get(&p.id)
            && q.dialog > p.dialog
        {
            r["dialog"] = q.last_dialog.clone();
        }
        Ok(r)
    }
    async fn navigate_inner(&self, db: &Db, l: &Lease, p: &Page, a: &Value) -> Result<Value> {
        let dom = wait_for_dom(a)?;
        let (op, params) = match req(a, "action")? {
            action @ ("back" | "forward") => {
                ensure!(a.get("url").is_none(), "INVALID_PARAMS");
                let history = self
                    .link
                    .send(&p.session, "Page.getNavigationHistory", json!({}))
                    .await?;
                let i = history["currentIndex"]
                    .as_u64()
                    .context("NO_HISTORY_ENTRY")?;
                let index = if action == "back" {
                    i.checked_sub(1)
                } else {
                    i.checked_add(1)
                }
                .context("NO_HISTORY_ENTRY")?;
                let entry = history["entries"]
                    .get(index as usize)
                    .context("NO_HISTORY_ENTRY")?;
                valid_url(req(entry, "url")?)?;
                (
                    "Page.navigateToHistoryEntry",
                    json!({"entryId":entry["id"].as_i64().context("NO_HISTORY_ENTRY")?}),
                )
            }
            "reload" => ("Page.reload", json!({})),
            "goto" => {
                let url = req(a, "url")?;
                valid_url(url)?;
                ("Page.navigate", json!({"url":url}))
            }
            _ => bail!("INVALID_PARAMS"),
        };
        self.link.send(&p.session, "Page.enable", json!({})).await?;
        self.link
            .send(
                &p.session,
                "Page.setLifecycleEventsEnabled",
                json!({"enabled":true}),
            )
            .await?;
        let p = &self.link.ready(&l.target).await?;
        p.policy.set_rule(&p.session, a)?;
        let reply = self.link.send(&p.session, op, params).await?;
        if reply.get("errorText").is_some() {
            let frame = self
                .link
                .send(&p.session, "Page.getFrameTree", json!({}))
                .await?;
            let root = &frame["frameTree"]["frame"];
            if root["id"] == p.id
                && root["url"]
                    .as_str()
                    .is_some_and(|u| u.starts_with("chrome-error://"))
            {
                self.mark(db, l, "about:blank", &l.dirty)
                    .await
                    .context("NAVIGATION_LEASE")?;
            }
            bail!("NAVIGATION_FAILED");
        }
        let same_doc = op == "Page.navigate" && reply.get("loaderId").is_none();
        if same_doc {
            let mut expected = url::Url::parse(req(a, "url")?)?;
            let current = self.eval(p, "location.href".into()).await?;
            let mut actual = url::Url::parse(current.as_str().context("NAVIGATION_MISMATCH")?)?;
            if actual != expected {
                let after = self
                    .link
                    .wait_session(p, 350, |t| {
                        t.get(&p.id)
                            .filter(|v| v.same_doc > p.same_doc || v.denied_since(p).is_some())
                            .cloned()
                    })
                    .await?;
                if let Some(d) = after.denied_since(p) {
                    return Ok(d);
                }
                actual = url::Url::parse(
                    self.eval(&after, "location.href".into())
                        .await?
                        .as_str()
                        .context("NAVIGATION_MISMATCH")?,
                )?;
                actual.set_fragment(None);
                expected.set_fragment(None);
                ensure!(actual == expected, "NAVIGATION_MISMATCH");
            }
            let url = clean(actual.as_str());
            self.mark(db, l, &url, &l.dirty).await?;
            return Ok(json!({"navigated":true,"same_document":true,"final_url":url}));
        }
        // Compare the committed main frame with a fresh isolated-world probe.
        // A script redirect can replace the loader returned by Page.navigate.
        let history = op == "Page.navigateToHistoryEntry";
        let (url, same_document) = timeout(Duration::from_secs(15), async {
            loop {
                let q = self
                    .link
                    .wait_session(p, 15000, |t| {
                        t.get(&p.id)
                            .filter(|q| {
                                q.denied_since(p).is_some()
                                    || (history
                                        && q.same_doc > p.same_doc
                                        && q.committed == p.committed)
                                    || (q.committed > p.committed
                                        && ((history && q.restored)
                                            || if dom {
                                                q.dom_loaded > q.dom_at_commit
                                            } else {
                                                q.load > q.load_at_commit
                                            }))
                            })
                            .cloned()
                    })
                    .await?;
                if q.denied_since(p).is_some() {
                    bail!("NAVIGATION_DENIED")
                }
                if history && q.committed == p.committed && q.same_doc > p.same_doc {
                    return Ok((q.url.clone(), true));
                }
                let state = self.eval(&q, "document.readyState".into()).await;
                match state {
                    Ok(v) if v == "complete" || (dom && v == "interactive") => {
                        let tree = self
                            .link
                            .send(&q.session, "Page.getFrameTree", json!({}))
                            .await?;
                        let frame = &tree["frameTree"]["frame"];
                        if frame["id"] == p.id
                            && frame["loaderId"] == q.document
                            && !q.document.is_empty()
                            && self.link.tree.borrow().get(&p.id).is_some_and(|v| {
                                v.session == q.session && v.navigation == q.navigation
                            })
                        {
                            let raw = req(frame, "url")?;
                            ensure!(
                                !raw.starts_with("chrome-error://")
                                    && frame.get("unreachableUrl").is_none(),
                                "NAVIGATION_FAILED"
                            );
                            return Ok((clean(raw), false));
                        }
                    }
                    Err(e)
                        if !matches!(
                            e.to_string().as_str(),
                            "CONTEXT_DESTROYED" | "WORLD_MISSING" | "FRAME_DETACHED"
                        ) =>
                    {
                        return Err(e);
                    }
                    _ => {}
                }
                sleep(Duration::from_millis(25)).await;
            }
        })
        .await
        .context("NAVIGATION_TIMEOUT")??;
        self.mark(db, l, &url, &l.dirty)
            .await
            .context("NAVIGATION_LEASE")?;
        let mut result = json!({"navigated":true,"final_url":url});
        if same_document {
            result["same_document"] = json!(true);
        }
        Ok(result)
    }
    pub(super) async fn observe(
        &self,
        root: &Page,
        task: &str,
        op: &str,
        a: &Value,
    ) -> Result<Value> {
        ensure!(matches!(op, "read" | "snapshot"), "INVALID_PARAMS");
        ensure!(
            a.get("root_selector").is_none_or(Value::is_string),
            "INVALID_REF"
        );
        // A local iframe can switch to an OOPIF between discovery and
        // createIsolatedWorld. Resolve the path again only for observations.
        let mut retries = 2;
        loop {
            let result = self.observe_once(root, task, op, a).await;
            let transient = result.as_ref().is_err_and(|e| {
                matches!(
                    e.to_string().as_str(),
                    "FRAME_DETACHED" | "CONTEXT_DESTROYED" | "WORLD_MISSING" | "SESSION_DETACHED"
                )
            });
            if !transient || retries == 0 || a["frame_path"].as_array().is_none_or(Vec::is_empty) {
                return result;
            }
            retries -= 1;
            sleep(Duration::from_millis(30)).await;
        }
    }
    async fn observe_once(&self, root: &Page, task: &str, op: &str, a: &Value) -> Result<Value> {
        let p = &self.frame(root, a).await?;
        if op == "snapshot" {
            return self.snapshot(p, task, a).await;
        }
        let v = self.js(p, op, a).await?;
        if v["ok"] == false {
            Self::available(&v)?;
        }
        if a["require_nonempty"] == true {
            ensure!(
                v["text"].as_str().is_some_and(|s| !s.trim().is_empty()),
                "EMPTY_CONTENT"
            )
        }
        Ok(wrap(p, v))
    }
    pub(super) async fn action(
        &self,
        db: &Db,
        l: &Lease,
        root: &Page,
        op: &str,
        a: &Value,
    ) -> Result<Value> {
        let p = &self.frame(root, a).await?;
        ensure!(!p.dialog_pending, "DIALOG_PENDING");
        let _child = (p.session != root.session)
            .then(|| p.policy.arm(&p.session, &Value::Null))
            .transpose()?;
        match op {
            "work_item" => self.submit(db, l, p, a, &self.document(p).await?).await,
            "act" | "transfer" => {
                if l.dirty != "dirty" {
                    self.mark(db, l, &l.url, "dirty").await?
                }
                self.interaction(root, p, op, a).await
            }
            _ => bail!("INVALID_PARAMS"),
        }
    }
    // In-process frames share a session. Out-of-process frames have their own
    // frame trees. Reject an incomplete inventory instead of leaking a child image.
    async fn safe_frames(&self, root: &Page) -> Result<BTreeMap<String, String>> {
        let mut sessions = vec![root.clone()];
        let mut checked = BTreeMap::new();
        let mut total = 0;
        while let Some(p) = sessions.pop() {
            let tree = self
                .link
                .send(&p.session, "Page.getFrameTree", json!({}))
                .await?;
            let mut stack = vec![&tree["frameTree"]];
            while let Some(t) = stack.pop() {
                let frame = req(&t["frame"], "id")?;
                if let Some(children) = t["childFrames"].as_array() {
                    stack.extend(children)
                }
                if checked.contains_key(frame) {
                    continue;
                }
                let expr = format!("({})({{op:'sensitive'}})", include_str!("page.js"));
                let result = self.evaluate_frame(&p, Some(frame), expr, false, 4).await?;
                ensure!(result["secret"] == false, "SENSITIVE_CAPTURE");
                total += result["frames"].as_u64().context("UNCHECKED_FRAME")?;
                checked.insert(frame.to_owned(), req(&t["frame"], "loaderId")?.to_owned());
            }
            sessions.extend(
                self.link
                    .tree
                    .borrow()
                    .values()
                    .filter(|x| {
                        x.kind == "iframe"
                            && x.parent == p.session
                            && x.state == SessionState::Ready
                    })
                    .cloned(),
            );
        }
        ensure!(checked.len() as u64 == total + 1, "UNCHECKED_FRAME");
        Ok(checked)
    }
    async fn image_bytes(socket: &Link, sid: &str, op: &str, disk: bool) -> Result<Vec<u8>> {
        // A window created minimized can lack a compositor frame entirely.
        // Request frames on this CDP session only. No frame is stored or acked.
        let bytes = if op == "Page.captureScreenshot" {
            // Keep the minimized compositor producing frames without continuously
            // encoding high-DPI previews during a single still capture.
            let start=socket.send(sid,"Page.startScreencast",
                json!({"format":"jpeg","quality":1,"maxWidth":64,"maxHeight":64,"everyNthFrame":60})).await;
            let v = socket.capture_frame(sid, start).await?;

            tokio::task::spawn_blocking(move || -> Result<Vec<u8>> {
                let data = req(&v, "data")?;
                let padding = data
                    .as_bytes()
                    .iter()
                    .rev()
                    .take_while(|v| **v == b'=')
                    .count();
                capture::check_size((data.len() / 4 * 3).saturating_sub(padding), disk)?;
                Ok(STANDARD.decode(data)?)
            })
            .await??
        } else {
            socket.pdf_stream(sid, disk).await?
        };
        Ok(bytes)
    }
    pub(super) async fn capture(&self, a: &Value, request: Capture) -> Result<Value> {
        let Capture { op, dest } = request;
        let target = self.target(a)?;
        let page = self
            .link
            .tree
            .borrow()
            .get(&target)
            .filter(|v| v.kind == "page")
            .cloned()
            .context("TARGET_NOT_FOUND")?;
        // Screencast state belongs to the whole session.
        let _guard = page.gate.write().await;
        let p = &self.link.ready(&target).await?;
        let before = self.safe_frames(p).await?;
        let socket = self.capture_socket().await?;
        let attached = socket
            .send(
                "",
                "Target.attachToTarget",
                json!({"targetId":p.id,"flatten":true}),
            )
            .await?;
        let sid = req(&attached, "sessionId")?;
        let bytes = Self::image_bytes(&socket, sid, op, dest.is_some()).await;
        let detached = socket
            .send("", "Target.detachFromTarget", json!({"sessionId":sid}))
            .await;
        let bytes = bytes?;
        detached?;
        ensure!(before == self.safe_frames(p).await?, "FRAME_CHANGED");
        capture::check_size(bytes.len(), dest.is_some())?;
        if let Some(dest) = dest {
            let format = req(a, "format")?.to_owned();
            let saved = tokio::task::spawn_blocking(move || dest.save(&format, bytes)).await??;
            return Ok(wrap(p, saved));
        }
        Ok(wrap(
            p,
            json!({"format":a["format"],"bytes":bytes.len(),"data":STANDARD.encode(bytes)}),
        ))
    }
    pub(super) fn available(v: &Value) -> Result<()> {
        ensure!(
            v["ok"] == true,
            "{}",
            v["error"].as_str().unwrap_or("ELEMENT_UNAVAILABLE")
        );
        Ok(())
    }
    async fn upload_input(&self, p: &Page, a: &Value, sent: &wire::Sent) -> Result<String> {
        let sid = &p.session;
        let ctx = self.world(p, None).await?;
        let object = match self.js_in(p, ctx, "uploadKind", a).await?.as_str() {
            Some("input") => {
                let expr = format!(
                    "({})({})",
                    include_str!("query.js"),
                    json!({"op":"file","selector":req(a,"ref")?})
                );
                self.link
                    .send(
                        sid,
                        "Runtime.evaluate",
                        json!({
                            "expression":expr,"contextId":ctx,"awaitPromise":true
                        }),
                    )
                    .await?["result"]
                    .take()
            }
            Some("button") => {
                let mut click = a.clone();
                click["kind"] = json!("click");
                self.trusted_click(p, &click, sent).await?;
                let backend = self
                    .link
                    .wait_session(p, 15000, |t| {
                        let q = t.get(&p.id)?;
                        (q.chooser == p.chooser + 1)
                            .then_some(q.chosen_node)
                            .flatten()
                    })
                    .await?;
                self.link
                    .send(
                        sid,
                        "DOM.resolveNode",
                        json!({
                            "backendNodeId":backend,"executionContextId":ctx
                        }),
                    )
                    .await?["object"]
                    .take()
            }
            _ => bail!("FILE_INPUT_MISSING"),
        };
        Ok(object["objectId"]
            .as_str()
            .context("FILE_INPUT_MISSING")?
            .into())
    }
    async fn input_value(&self, p: &Page, obj: &str, js: &str) -> Result<Value> {
        let result = self
            .link
            .send(
                &p.session,
                "Runtime.callFunctionOn",
                json!({
                    "objectId":obj,"functionDeclaration":js,"returnByValue":true
                }),
            )
            .await?;
        ensure!(
            result.get("exceptionDetails").is_none(),
            "FILE_INPUT_MISSING"
        );
        Ok(result["result"]["value"].clone())
    }
    async fn upload(&self, p: &Page, a: &Value, sent: &wire::Sent) -> Result<Value> {
        ensure!(a["action"] == "upload", "INVALID_PARAMS");
        let mode = match a.get("verify_mode") {
            None => "image",
            Some(v) => v.as_str().context("INVALID_VERIFY_MODE")?,
        };
        let (endpoint, partial) = match (mode, a.get("endpoint"), a.get("endpoint_contains")) {
            ("files", None, None) => ("", false),
            ("image" | "response", Some(v), None) => {
                (v.as_str().context("INVALID_ENDPOINT")?, false)
            }
            ("response", None, Some(v)) => (v.as_str().context("INVALID_ENDPOINT")?, true),
            _ => bail!("INVALID_VERIFY_MODE"),
        };
        ensure!(
            mode == "files" || !endpoint.trim().is_empty(),
            "INVALID_ENDPOINT"
        );
        let paths = match (a.get("path"), a.get("paths")) {
            (Some(v), None) => vec![v.clone()],
            (None, Some(v)) => v
                .as_array()
                .filter(|arr| !arr.is_empty())
                .context("INVALID_PATHS")?
                .clone(),
            _ => bail!("INVALID_PATHS"),
        };
        let (files, expected) = tokio::task::spawn_blocking(move || upload_files(paths)).await??;
        let sid = &p.session;
        let chooser = wire::Reset::arm(
            &self.link,
            sid,
            "Page.setInterceptFileChooserDialog",
            json!({"enabled":false}),
        )?;
        self.link
            .send(
                sid,
                "Page.setInterceptFileChooserDialog",
                json!({"enabled":true}),
            )
            .await?;
        let input = self.upload_input(p, a, sent).await;
        let result=async {
            let obj=input.as_ref().map_err(|e|anyhow::anyhow!("{e}"))?;
            let verify=r#"function(){
                if(!(this instanceof HTMLInputElement) || !this.isConnected || this.ownerDocument!==document ||
                   this.type!=='file' || this.matches(':disabled') ||
                   this.closest('[inert],[aria-disabled=true],[autocomplete*="password" i],[autocomplete*="cc-" i],[autocomplete*="one-time-code" i]'))return null;
                return this.multiple;
            }"#;
            let multiple=self.input_value(p,obj,verify).await?.as_bool().context("FILE_INPUT_MISSING")?;
            ensure!(files.len()==1||multiple,"MULTIPLE_NOT_ALLOWED");
            let start=self.link.tree.borrow().get(&p.id).context("TARGET_CLOSED")?.sent;
            self.link.tracked(sid,"DOM.setFileInputFiles",json!({"objectId":obj,"files":files}),15,Some(sent.clone())).await?;
            if mode=="files" {
                let actual=self.input_value(p,obj,"function(){return Array.from(this.files,f=>({name:f.name,bytes:f.size}))}").await?;
                ensure!(actual==expected,"FILE_READBACK_MISMATCH");
                return Ok(wrap(p,json!({"files":actual,"count":files.len()})));
            }
            let status=self.upload_response(p,start,endpoint,partial).await?;
            if mode=="response"{return Ok(wrap(p,json!({"http":status})))}
            let image=self.js(p,"image",a).await?;
            ensure!(image["width"].as_u64().is_some_and(|w|w>0),"IMAGE_MISSING");
            if let Some(n)=a["image_count"].as_u64(){ensure!(image["count"]==n,"IMAGE_COUNT_MISMATCH")}
            Ok(wrap(p,json!({"image":image,"http":status})))
        }.await;
        let reset = chooser.restore(&self.link).await;
        if let Ok(obj) = input {
            let _ = self
                .link
                .send(sid, "Runtime.releaseObject", json!({"objectId":obj}))
                .await;
        }
        finish_upload(result, reset)
    }
    async fn upload_response(
        &self,
        p: &Page,
        start: u64,
        endpoint: &str,
        partial: bool,
    ) -> Result<u64> {
        let status = self
            .link
            .wait_session(p, 15000, |tree| {
                let current = tree.get(&p.id)?;
                if current.denied_since(p).is_some() {
                    return Some(0);
                }
                current
                    .responses
                    .iter()
                    .find(|(_, url, _, seq, frame)| {
                        *seq > start
                            && frame == p.frame_id()
                            && if partial {
                                url.contains(endpoint)
                            } else {
                                url == endpoint
                            }
                    })
                    .map(|v| v.2)
            })
            .await?;
        ensure!((200..300).contains(&status), "HTTP_FAILURE");
        Ok(status)
    }
    async fn response(&self, p: &Page, n: u64, endpoint: &str) -> Result<u64> {
        let status = self
            .link
            .wait_session(p, 15000, |t| {
                let current = t.get(&p.id)?;
                if current.denied_since(p).is_some() {
                    return Some(0);
                }
                current
                    .responses
                    .iter()
                    .find(|(i, u, ..)| *i > n && u == endpoint)
                    .map(|r| r.2)
            })
            .await?;
        ensure!((200..300).contains(&status), "HTTP_FAILURE");
        Ok(status)
    }
    pub(super) async fn submit(
        &self,
        db: &Db,
        l: &Lease,
        p: &Page,
        a: &Value,
        stamp: &(String, String, String),
    ) -> Result<Value> {
        ensure!(p.frame_id() == p.id, "UNSUPPORTED_SUBMISSION_FRAME");
        let j = Job {
            key: req(a, "idempotency_key")?,
            task: &l.task,
            work: req(a, "work_key")?,
        };
        ensure!(
            l.work.as_deref() == Some(j.work) && j.valid(),
            "WORK_MISMATCH"
        );
        let check = a["receipt_url"].as_str();
        let dom = a["readback_selector"].as_str();
        ensure!(check.is_some() != dom.is_some(), "INVALID_PARAMS");
        let endpoint = req(a, "endpoint")?;
        let origin = url::Url::parse(&p.url)?.origin();
        for url in check.into_iter().chain([endpoint]) {
            valid_url(url)?;
            ensure!(
                url::Url::parse(url)?.origin() == origin && clean(url) == url,
                "ORIGIN_MISMATCH"
            )
        }
        let expected = req(a, "expected_sha256")?;
        ensure!(
            expected.len() == 64 && expected.bytes().all(|b| b.is_ascii_hexdigit()),
            "INVALID_DIGEST"
        );
        let (state, prior) = db.lock().await.status(&j).await?;
        if state == "VERIFIED" {
            return Ok(wrap(
                p,
                json!({"state":state,"object":prior,"dispatched":false}),
            ));
        }
        let mut status = None;
        if a["action"] == "submit" {
            ensure!(state == "PREPARED", "WORK_BARRIER_REJECTED");
            if let Some(selector) = dom {
                let before = self
                    .query(p, &json!({"op":"receipt","selector":selector}), 4)
                    .await?;
                ensure!(
                    !before
                        .as_str()
                        .is_some_and(|s| format!("{:x}", Sha256::digest(s.as_bytes())) == expected),
                    "PREEXISTING_RECEIPT"
                );
            }
            // The browser can retry one POST below CDP. Require the origin to
            // declare atomic duplicate suppression *and* check the page sends
            // this ledger key. Unsupported sites must stop before the click.
            ensure!(&self.document(p).await? == stamp, "DOCUMENT_CHANGED");
            let u = url::Url::parse(endpoint)?;
            ensure!(
                u.fragment().is_none()
                    && u.as_str() == endpoint
                    && (u.scheme() == "https"
                        || matches!(u.host_str(), Some("127.0.0.1" | "localhost" | "[::1]"))),
                "UNSAFE_ENDPOINT"
            );
            // Capture the document itself, not a reusable numeric context ID.
            // OPTIONS and the deferred click belong to one isolated JS realm.
            let world = self
                .link
                .send(
                    &p.session,
                    "Page.createIsolatedWorld",
                    json!({"frameId":p.frame_id(),"worldName":"neo-v2-isolated"}),
                )
                .await?;
            let context = world["executionContextId"]
                .as_u64()
                .context("WORLD_MISSING")?;
            let program = r#"(async()=>{
              const doc=document, url=location.href;
              const policy=await fetch(ENDPOINT,{method:'OPTIONS',mode:'same-origin',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(3000)});
              if(!policy.ok || policy.headers.get('Neo-Idempotency')!=='atomic-v1')return null;
              return ref=>{
                if(document!==doc || doc.defaultView!==window || location.href!==url)
                  return {not_clicked:true};
                return (PAGE_ACTION)({op:'act',kind:'click',ref});
              }
            })()"#.replace("PAGE_ACTION",include_str!("page.js")).replacen("ENDPOINT",&a["endpoint"].to_string(),1);
            let policy = self.link.send(&p.session,"Runtime.evaluate",
                json!({"contextId":context,"expression":program,"returnByValue":false,"awaitPromise":true})).await?;
            ensure!(
                policy["result"]["type"] == "function" && policy.get("exceptionDetails").is_none(),
                "ORIGIN_IDEMPOTENCY_REQUIRED"
            );
            let object = req(&policy["result"], "objectId")?;
            let dispatch = async {
                ensure!(&self.document(p).await? == stamp, "DOCUMENT_CHANGED");
                let current = self.link.ready(&p.id).await?;
                ensure!(current.session == p.session, "DOCUMENT_CHANGED");
                let pattern = endpoint
                    .replace('\\', r"\\")
                    .replace('?', r"\?")
                    .replace('*', r"\*");
                let fetch = wire::Reset::arm(&self.link, &p.session, "Fetch.disable", json!({}))?;
                let submission = ClearSubmission(p);
                self.link
                    .send(
                        &p.session,
                        "Fetch.enable",
                        json!({"patterns":[{"urlPattern":pattern,"requestStage":"Request"}]}),
                    )
                    .await?;
                let execution = async {
                    db.lock().await.transition(&j, Event::Begin).await?;
                    *p.submission
                        .lock()
                        .map_err(|_| anyhow::anyhow!("GUARD_FAILED"))? = Some(wire::Submission {
                        endpoint: endpoint.into(),
                        key: j.key.into(),
                        allowed: false,
                    });
                    let start = current.responses.last().map_or(0, |r| r.0);
                    let sent = current.sent;
                    // A writer may have waited for another transaction. Nothing has
                    // been dispatched yet. Fail safely on any generation change.
                    if self.document(p).await.as_ref().ok() != Some(stamp) {
                        db.lock()
                            .await
                            .transition(&j, Event::Aborted { bytes_sent: 0 })
                            .await?;
                        bail!("DOCUMENT_CHANGED")
                    }
                    // If navigation races this final check, the original object is
                    // invalid. Never resolve the selector in a replacement realm.
                    let click = self.link.send(&p.session,"Runtime.callFunctionOn",json!({
                    "objectId":object,"functionDeclaration":"function(ref){return this(ref)}",
                    "arguments":[{"value":a["ref"]}],"returnByValue":true,
                    "awaitPromise":true,"userGesture":true
                })).await.map(|reply| reply["result"]["value"].clone());
                    // A timeout is never negative evidence. Only the isolated, pre-click
                    // branch can certify there was no dispatch in this document.
                    if click.as_ref().is_ok_and(|v| v["not_clicked"] == true)
                        && self.link.tree.borrow().get(&p.id).is_some_and(|v| {
                            v.session == p.session
                                && v.sent >= sent
                                && v.sent - sent <= 64
                                && !v
                                    .recent_requests
                                    .iter()
                                    .any(|(seq, url)| *seq > sent && url == endpoint)
                        })
                    {
                        db.lock()
                            .await
                            .transition(&j, Event::Aborted { bytes_sent: 0 })
                            .await?;
                        bail!("FAILED_SAFE")
                    }
                    if click.is_ok_and(|v| v["ok"] == true) {
                        status = self.response(p, start, endpoint).await.ok();
                    }
                    let authorized = p
                        .submission
                        .lock()
                        .map_err(|_| anyhow::anyhow!("GUARD_FAILED"))?
                        .as_ref()
                        .is_some_and(|g| g.allowed);
                    if !authorized {
                        db.lock().await.transition(&j, Event::Lost).await?;
                        bail!("NEEDS_RECONCILIATION")
                    }
                    if status.is_none() {
                        db.lock().await.transition(&j, Event::Lost).await?;
                    }
                    anyhow::Ok(())
                }
                .await;
                drop(submission);
                fetch.restore(&self.link).await?;
                execution
            }
            .await;
            let _ = self
                .link
                .send(
                    &p.session,
                    "Runtime.releaseObject",
                    json!({"objectId":object}),
                )
                .await;
            if let Some(mut denied) = self.denied(p).await {
                denied["submission_state"] = json!(db.lock().await.status(&j).await?.0);
                return Ok(denied);
            }
            dispatch?;
        } else {
            ensure!(
                a["action"] == "reconcile" && state == "NEEDS_RECONCILIATION",
                "WORK_BARRIER_REJECTED"
            )
        }
        let receipt = if let Some(selector) = dom {
            self.query(
                p,
                &json!({"op":"receipt","selector":selector,"wait":true,"expected":expected}),
                17,
            )
            .await
            .map(|body| json!({"key":j.key,"body":body,"object_id":format!("dom-{}",j.key)}))
        } else {
            self.evaluate_frame(p,None,format!("fetch({},{{cache:'no-store',redirect:'error'}}).then(async r=>r.ok?await r.json():null)",a["receipt_url"]),false,20).await
        };
        let found = receipt.as_ref().ok().and_then(|r| {
            let object = r["object_id"].as_str()?;
            let sha = format!("{:x}", Sha256::digest(r["body"].as_str()?.as_bytes()));
            (r["key"] == j.key
                && sha == expected
                && object.len() <= 128
                && !object.is_empty()
                && object
                    .chars()
                    .all(|c| c.is_alphanumeric() || "-_".contains(c)))
            .then_some((object, sha))
        });
        let Some((remote, digest)) = found else {
            if status.is_some() {
                db.lock().await.transition(&j, Event::Lost).await?
            }
            bail!("NEEDS_RECONCILIATION")
        };
        let event = if let Some(code) = status {
            Event::Matched {
                status: code as u16,
                expected,
                actual: &digest,
                remote,
            }
        } else {
            Event::Found(remote)
        };
        db.lock().await.transition(&j, event).await?;
        Ok(wrap(
            p,
            json!({"state":"VERIFIED","object":remote,"dispatched":a["action"]=="submit","reconciled":status.is_none()}),
        ))
    }
}

#[cfg(test)]
mod unwind_tests {
    use super::*;
    fn error(s: &'static str) -> Result<Value> {
        Err(anyhow::anyhow!(s))
    }
    #[test]
    fn close_waits_for_destroy_after_failed_leave_ack() -> Result<()> {
        let mut prior = Page::default();
        prior.session.push_str("editor");
        let mut current = prior.clone();
        let args = json!({"dialog_policy":{"mode":"accept_beforeunload"}});
        let _arm = prior.policy.arm(&prior.session, &args)?;
        assert_eq!(
            current.open_dialog(&json!({"type":"beforeunload"})),
            Some(true)
        );
        current.ack_dialog(false);
        assert_eq!(close_outcome(Some(&current), &prior, true), None);
        current.dialog_closed();
        assert_eq!(close_outcome(Some(&current), &prior, true), None);
        let blocked = close_outcome(Some(&current), &prior, false)
            .flatten()
            .context("expected denial if still open")?;
        assert_eq!(blocked["code"], "DIALOG_BLOCKED");
        assert_eq!(blocked["handled"], "unknown");
        assert_eq!(close_outcome(None, &prior, true), Some(None));
        Ok(())
    }
    #[test]
    fn capture_unwind_priority() {
        for (result, stop, expected) in [
            (
                error("SCREENSHOT_FAILED"),
                error("SESSION_DETACHED"),
                "SCREENSHOT_FAILED",
            ),
            (
                error("LAYOUT_FAILED"),
                error("TARGET_CLOSED"),
                "LAYOUT_FAILED",
            ),
            (
                Ok(json!(1)),
                error("TARGET_CLOSED"),
                "SCREENCAST_STOP_FAILED",
            ),
        ] {
            assert_eq!(
                finish_capture(result, stop)
                    .err()
                    .map(|e| e.to_string())
                    .as_deref(),
                Some(expected)
            );
        }
    }
    #[test]
    fn upload_unwind_priority() -> Result<()> {
        for code in [
            "TARGET_CLOSED",
            "SESSION_DETACHED",
            "FRAME_DETACHED",
            "CDP_TIMEOUT",
        ] {
            assert_eq!(
                finish_upload(error("HTTP_FAILURE"), error(code))
                    .err()
                    .map(|e| e.to_string())
                    .as_deref(),
                Some("HTTP_FAILURE")
            );
            let r = finish_upload(Ok(json!({"http":201})), error(code));
            if code == "CDP_TIMEOUT" {
                assert!(r.is_err());
            } else {
                assert_eq!(r?["http"], 201);
            }
        }
        Ok(())
    }
}
