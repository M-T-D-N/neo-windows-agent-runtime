mod interaction;
mod keys;
use super::*;
use base64::{Engine, engine::general_purpose::STANDARD};
use neo_store::{Event, Job};
use sha2::{Digest, Sha256};
use std::sync::atomic::Ordering;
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
fn norm(s: &str) -> String {
    s.replace('\u{a0}', " ")
        .replace('\u{200b}', "")
        .replace("\r\n", "\n")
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
    async fn world(&self, p: &Page, frame: Option<&str>) -> Result<u64> {
        let frame = if let Some(id) = frame {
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
        let params = json!({"op":op,"ref":a["ref"],"value":a["value"],"kind":a["kind"],"counter":a["counter"],"images":a["images"]});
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
    pub(super) async fn close(&self, db: &Db, l: &Lease, p: &Page) -> Result<Value> {
        // Reserve parking only for the last page. The target actor serializes
        // the operation against edits and the broker never approves a dialog.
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
        let result = self.link.send(&p.session, "Page.close", json!({})).await;
        let outcome = self
            .link
            .wait(1500, |m| match m.get(&l.target) {
                None => Some(None),
                Some(s) => s.denied_since(p).map(Some),
            })
            .await;
        if let Ok(Some(mut data)) = outcome {
            self.mark(db, l, &l.url, "dirty").await?;
            data["closed"] = json!(false);
            return Ok(data);
        }
        if outcome.is_err() {
            result?;
            bail!("CLOSE_UNCONFIRMED")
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
        self.labels.send_modify(|m| {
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
        let (op, params) = match req(a, "action")? {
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
        let _arm = p.policy.arm(&p.session, a)?;
        let reply = self.link.send(&p.session, op, params).await;
        if let Err(e) = &reply
            && matches!(
                e.to_string().as_str(),
                "TARGET_CLOSED"
                    | "TARGET_CRASHED"
                    | "SESSION_DETACHED"
                    | "FRAME_DETACHED"
                    | "CONTEXT_DESTROYED"
            )
        {
            bail!("{}", e);
        }
        let loader = reply.as_ref().ok().and_then(|v| v["loaderId"].as_str());
        let same_doc = op == "Page.navigate"
            && reply
                .as_ref()
                .is_ok_and(|r| loader.is_none() && r.get("errorText").is_none());
        if same_doc {
            // Query the isolated frame, not the redacted URL (it omits fragments).
            let expected = url::Url::parse(req(a, "url")?)?;
            let current = self.eval(p, "location.href".into()).await?;
            if current
                .as_str()
                .and_then(|s| url::Url::parse(s).ok())
                .as_ref()
                == Some(&expected)
            {
                self.mark(db, l, &clean(expected.as_str()), &l.dirty)
                    .await?;
                return Ok(json!({"navigated":true,"same_document":true}));
            }
        }
        let after = self
            .link
            .wait_session(p, if same_doc { 350 } else { 15000 }, |t| {
                t.get(&l.target)
                    .filter(|v| {
                        v.denied_since(p).is_some()
                            || if same_doc {
                                v.same_doc > p.same_doc
                            } else {
                                loader.map_or(v.load > p.load, |x| x == v.loader)
                            }
                    })
                    .cloned()
            })
            .await;
        let after = match after {
            Ok(a) => a,
            Err(e) if !e.is::<tokio::time::error::Elapsed>() => return Err(e),
            Err(_) => {
                let current = self.link.ready(&l.target).await?;
                let frame = self
                    .link
                    .send(&current.session, "Page.getFrameTree", json!({}))
                    .await?;
                let complete = self
                    .eval(&current, "document.readyState==='complete'".into())
                    .await?
                    == true;
                let same = loader.is_some_and(|v| v == frame["frameTree"]["frame"]["loaderId"]);
                eprintln!(
                    "navigation probe session_changed={} load={} same_loader={} complete={} reply_ok={}",
                    current.session != p.session,
                    current.load,
                    same,
                    complete,
                    reply.is_ok()
                );
                ensure!(same && complete, "NAVIGATION_TIMEOUT");
                current
            }
        };
        if let Some(d) = after.denied_since(p) {
            return Ok(d);
        }
        if reply?.get("errorText").is_some() {
            // A committed Chromium error document is not the previous page.
            // Redact it for storage, but never report a successful navigation.
            let frame = self
                .link
                .send(&p.session, "Page.getFrameTree", json!({}))
                .await?;
            let root = &frame["frameTree"]["frame"];
            if root["id"] == p.id
                && root["url"]
                    .as_str()
                    .is_some_and(|url| url.starts_with("chrome-error://"))
            {
                self.mark(db, l, "about:blank", &l.dirty)
                    .await
                    .context("NAVIGATION_LEASE")?;
            }
            bail!("NAVIGATION_FAILED");
        }
        if same_doc {
            let current = self.eval(&after, "location.href".into()).await?;
            // Only fragment rewrites are valid after a main-frame same-document event.
            let mut actual = url::Url::parse(current.as_str().context("NAVIGATION_MISMATCH")?)?;
            let mut expected = url::Url::parse(req(a, "url")?)?;
            actual.set_fragment(None);
            expected.set_fragment(None);
            ensure!(
                after.session == p.session && after.same_doc > p.same_doc && actual == expected,
                "NAVIGATION_MISMATCH"
            );
            self.mark(db, l, &clean(actual.as_str()), &l.dirty).await?;
            return Ok(json!({"navigated":true,"same_document":true}));
        }
        let url = if after.url.is_empty() || after.url == "about:blank" {
            clean(req(
                &self
                    .link
                    .send(&p.session, "Page.getFrameTree", json!({}))
                    .await?["frameTree"]["frame"],
                "url",
            )?)
        } else {
            after.url
        };
        self.mark(db, l, &url, l.dirty.as_str())
            .await
            .context("NAVIGATION_LEASE")?;
        Ok(json!({"navigated":true}))
    }
    pub(super) async fn frame(&self, root: &Page, a: &Value) -> Result<Page> {
        let mut p = root.clone();
        if let Some(path) = a["frame_path"].as_array() {
            for step in path {
                let frame = self
                    .link
                    .wait_session(&p, 1500, |m| {
                        let mut children = m.values().filter(|v| {
                            v.parent == p.session && v.kind == "iframe" && !v.session.is_empty()
                        });
                        if let Some(i) = step.as_u64() {
                            children.nth(i as usize).cloned()
                        } else {
                            children
                                .find(|c| Some(c.url.as_str()) == step.as_str())
                                .cloned()
                        }
                    })
                    .await?;
                p = self.link.ready(&frame.id).await?;
            }
        }
        Ok(p)
    }
    pub(super) async fn observe(
        &self,
        root: &Page,
        task: &str,
        op: &str,
        a: &Value,
    ) -> Result<Value> {
        if op == "capture" {
            return self.capture(root, a).await;
        }
        ensure!(matches!(op, "read" | "snapshot"), "INVALID_PARAMS");
        let p = &self.frame(root, a).await?;
        if op == "snapshot" {
            return self.snapshot(p, task, a).await;
        }
        let v = self.js(p, op, a).await?;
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
    async fn capture(&self, p: &Page, a: &Value) -> Result<Value> {
        let before = self.safe_frames(p).await?;
        let op = match req(a, "format")? {
            "pdf" => "Page.printToPDF",
            "screenshot" => "Page.captureScreenshot",
            _ => bail!("INVALID_PARAMS"),
        };
        // A window created minimized can lack a compositor frame entirely.
        // Request frames on this CDP session only. No frame is stored or acked.
        let v = if op == "Page.captureScreenshot" {
            self.link
                .send(
                    &p.session,
                    "Page.startScreencast",
                    json!({"format":"png","maxWidth":64,"maxHeight":64}),
                )
                .await?;
            // Both setting and clearing metrics may wait for a compositor
            // acknowledgement. Always unwind both overrides, even on timeout.
            let result = async {
                let metrics = self.link.send(&p.session, "Page.getLayoutMetrics", json!({})).await.context("LAYOUT_FAILED")?;
                let v = &metrics["cssLayoutViewport"];
                self.link.timed(&p.session, "Emulation.setDeviceMetricsOverride", json!({
                    "width":v["clientWidth"],"height":v["clientHeight"],"deviceScaleFactor":1,"mobile":false
                }), 12).await.context("VIEWPORT_FAILED")?;
                self.link.timed(&p.session, op, json!({}), 20).await.context("SCREENSHOT_FAILED")
            }.await;
            let clear = self
                .link
                .timed(
                    &p.session,
                    "Emulation.clearDeviceMetricsOverride",
                    json!({}),
                    12,
                )
                .await;
            let stop = self
                .link
                .send(&p.session, "Page.stopScreencast", json!({}))
                .await;
            clear.context("VIEWPORT_RESET_FAILED")?;
            stop.context("SCREENCAST_STOP_FAILED")?;
            result?
        } else {
            self.link.timed(&p.session, op, json!({}), 20).await?
        };
        ensure!(before == self.safe_frames(p).await?, "FRAME_CHANGED");
        let data = req(&v, "data")?;
        let bytes = STANDARD.decode(data)?;
        ensure!(bytes.len() < 2_800_000, "CAPTURE_TOO_LARGE");
        Ok(wrap(
            p,
            json!({"format":a["format"],"bytes":bytes.len(),"data":data}),
        ))
    }
    fn available(v: &Value) -> Result<()> {
        ensure!(
            v["ok"] == true,
            "{}",
            v["error"].as_str().unwrap_or("ELEMENT_UNAVAILABLE")
        );
        Ok(())
    }
    async fn upload(&self, p: &Page, a: &Value, sent: &wire::Sent) -> Result<Value> {
        ensure!(a["action"] == "upload", "INVALID_PARAMS");
        let raw = req(a, "path")?.to_owned();
        let path = tokio::task::spawn_blocking(move || -> Result<_> {
            let path = std::path::Path::new(&raw).canonicalize()?;
            ensure!(path.is_file(), "MISSING_FILE");
            Ok(path)
        })
        .await??;
        let sid = &p.session;
        let endpoint = req(a, "endpoint")?;
        let start = p.responses.last().map_or(0, |r| r.0);
        self.link
            .send(
                sid,
                "Page.setInterceptFileChooserDialog",
                json!({"enabled":true}),
            )
            .await?;
        let result=async{
       let mut node=match self.js(p,"uploadKind",a).await?.as_str(){
        Some("input")=>{
          self.link.send(sid,"DOM.getDocument",json!({"depth":1,"pierce":true})).await?;
          let world=self.link.send(sid,"Page.createIsolatedWorld",json!({"frameId":p.id,"worldName":"neo-v2-isolated"})).await?;
          let ctx=world["executionContextId"].as_u64().context("WORLD_MISSING")?;
          let expr=format!("({})({})",include_str!("query.js"),json!({"op":"file","selector":req(a,"ref")?}));
          let res=self.link.send(sid,"Runtime.evaluate",json!({"expression":expr,"contextId":ctx,"awaitPromise":true})).await?;
          let obj=req(&res["result"],"objectId")?;
          let node=self.link.send(sid,"DOM.requestNode",json!({"objectId":obj})).await;
          self.link.send(sid,"Runtime.releaseObject",json!({"objectId":obj})).await?;
          json!({"nodeId":node?["nodeId"].as_u64().filter(|v|*v!=0).context("FILE_INPUT_MISSING")?})
        },
        Some("button")=>{
          let mut click=a.clone();click["kind"]=json!("click");
          self.trusted_click(p,&click,sent).await?;
          let backend=self.link.wait_session(p,15000,|t|t.values().find(|v|v.session==*sid&&v.chooser==p.chooser+1)?.chosen_node).await?;
          json!({"backendNodeId":backend})
        },
        _=>bail!("FILE_INPUT_MISSING")
       };
       let desc=self.link.send(sid,"DOM.describeNode",node.clone()).await?;
       ensure!(desc["node"]["nodeName"]=="INPUT"&&desc["node"]["attributes"].as_array().is_some_and(|attrs|attrs.as_chunks::<2>().0.iter().any(|kv|kv[0]=="type"&&kv[1].as_str().is_some_and(|s|s.eq_ignore_ascii_case("file")))),"FILE_INPUT_MISSING");
       node["files"]=json!([path.to_string_lossy().trim_start_matches(r"\\?\")]);
       self.link.send(sid,"DOM.setFileInputFiles",node).await?;
       let status=self.response(p,start,endpoint).await?;
       let image=self.js(p,"image",a).await?;
       ensure!(image["width"].as_u64().is_some_and(|w|w>0),"IMAGE_MISSING");
       if let Some(n)=a["image_count"].as_u64(){ensure!(image["count"]==n,"IMAGE_COUNT_MISMATCH")}
       Ok(wrap(p,json!({"image":image,"http":status})))
    }.await;
        self.link
            .send(
                sid,
                "Page.setInterceptFileChooserDialog",
                json!({"enabled":false}),
            )
            .await?;
        result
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
                    .find(|(i, u, _)| *i > n && u == endpoint)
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
                    json!({"frameId":p.id,"worldName":"neo-v2-isolated"}),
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
                if let Ok(mut slot) = p.submission.lock() {
                    *slot = None;
                }
                self.link
                    .send(&p.session, "Fetch.disable", json!({}))
                    .await?;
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
