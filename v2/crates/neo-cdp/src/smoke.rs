use super::*;
use std::{fs, path::Path};

// This entry point never accepts an existing profile or touches a named pipe.
pub async fn smoke(base: &Path) -> Result<()> {
    let settings = neo_protocol::settings::current()?.context("config required")?;
    ensure!(base.is_absolute(), "absolute smoke directory required");
    fs::create_dir(base)?;
    let base = base.canonicalize()?;
    let cfg = Launch::dedicated(
        base.join("profile"),
        settings.browser_exe.clone(),
        settings.browser_sha256.clone(),
        true,
    )?;
    let db = Arc::new(Mutex::new(Store::open(&base.join("test.sqlite")).await?));
    let h = Arc::new(Hub {
        cfg,
        db: Arc::downgrade(&db),
        current: watch::channel(None).0,
        start: Mutex::new(()),
        watcher: Mutex::new(None),
        reason: watch::channel("NOT_ATTACHED").0,
    });
    let mut child = h.cfg.launch_child()?;
    let pid = child.id();
    eprintln!("smoke pid={pid}");
    let result = async {
        let end = Instant::now() + Duration::from_secs(15);
        let live = loop {
            ensure!(child.try_wait()?.is_none(), "candidate exited");
            if h.cfg.root.join("DevToolsActivePort").exists()
                && let Ok(live) = h.attach().await
            {
                break live;
            }
            ensure!(Instant::now() < end, "candidate attach timeout");
            sleep(Duration::from_millis(40)).await;
        };
        ensure!(live.pid == pid, "smoke PID mismatch");
        let task = Uuid::new_v4().to_string();
        let a = json!({"work_key":"smoke","url":"about:blank"});
        let v = live.open(&db, &task, &a).await?;
        let again = live.open(&db, &task, &a).await?;
        ensure!(
            again["reused"] == true && again["lease_id"] == v["lease_id"],
            "lease reuse"
        );
        ensure!(
            live.list(&task, &json!({"scope":"mine"}))?["tabs"][0]["target_id"] == v["target_id"],
            "missing tab"
        );
        // Detach only the disposable smoke target. A second CDP client cannot
        // detach a session owned by this connection.
        let id = req(&v, "target_id")?;
        let before = live.link.ready(id).await?;
        live.link
            .send(
                "",
                "Target.detachFromTarget",
                json!({"sessionId":before.session}),
            )
            .await?;
        live.link
            .wait(1000, |t| {
                t.get(id)
                    .filter(|p| p.state == SessionState::Detached)
                    .map(|_| ())
            })
            .await?;
        let start = Instant::now();
        let recovered = live.link.ready(id).await?;
        ensure!(
            before.session != recovered.session
                && recovered.state == SessionState::Ready
                && h.cfg.identify()?.id == pid,
            "session recovery failed"
        );
        eprintln!("DETACH_OK {pid} {}", start.elapsed().as_micros());
        live.invoke(&db, &task, "snapshot", &json!({"lease_id":v["lease_id"]}))
            .await?;
        #[cfg(all(test, feature = "lifecycle-fixture"))]
        popup_actions(&live, &recovered).await?;
        #[cfg(all(test, feature = "lifecycle-fixture"))]
        let live = if std::env::var_os("NEO_KEEPALIVE_TRIAL").is_some() {
            h.publish(live.clone()).await;
            live.link
                .silence
                .store(true, std::sync::atomic::Ordering::SeqCst);
            let start = Instant::now();
            let mut lost = live.link.lost.clone();
            timeout(Duration::from_secs(27), lost.wait_for(|v| *v)).await??;
            let dead = start.elapsed().as_millis();
            let fresh = timeout(Duration::from_secs(15), async {
                loop {
                    if let Some(s) = h.active()
                        && !Arc::ptr_eq(&live, &s)
                    {
                        break s;
                    }
                    sleep(Duration::from_millis(10)).await;
                }
            })
            .await?;
            ensure!(
                fresh.pid == pid
                    && fresh.g == live.g
                    && fresh.owner(req(&v, "lease_id")?, &task)?.target == id,
                "reattach"
            );
            fresh.link.ready(id).await?;
            println!("KEEPALIVE_OK {dead} {}", start.elapsed().as_millis());
            fresh
        } else {
            live
        };
        let close = live
            .invoke(
                &db,
                &task,
                "tabs",
                &json!({"action":"close","lease_id":v["lease_id"]}),
            )
            .await?;
        ensure!(
            close["closed"] == true
                && live.list(&task, &json!({"scope":"mine"}))?["tabs"] == json!([]),
            "cleanup failed"
        );
        anyhow::Ok(())
    }
    .await;
    if child.try_wait()?.is_none() {
        let id = h.cfg.identify()?;
        ensure!(id.id == pid, "smoke identity changed");
        let link = Link::connect(&id.socket).await?;
        ensure!(
            child.try_wait()?.is_none() && h.cfg.identify()? == id,
            "smoke identity changed"
        );
        let _ = link.send("", "Browser.close", json!({})).await;
    }
    let end = Instant::now() + Duration::from_secs(12);
    while child.try_wait()?.is_none() {
        ensure!(Instant::now() < end, "smoke exit unconfirmed");
        sleep(Duration::from_millis(40)).await;
    }
    ensure!(child.wait()?.success(), "abnormal smoke exit");
    drop(h);
    Arc::try_unwrap(db)
        .map_err(|_| anyhow::anyhow!("smoke busy"))?
        .into_inner()
        .drain()
        .await?;
    result?;
    println!("SMOKE_OK {pid}");
    Ok(())
}

// Script-created popups have no write lease. Exercise the input pipeline
// directly in a private, freshly launched test browser, never via the router.
#[cfg(all(test, feature = "lifecycle-fixture"))]
async fn popup_actions(live: &Live, root: &Page) -> Result<()> {
    for a in [
        json!({"kind":"click","ref":"#hit"}),
        json!({"kind":"press","ref":"#field","value":"Control+Enter"}),
    ] {
        live.link.send(&root.session,"Runtime.evaluate",json!({"expression":"!!window.open('about:blank','_blank','popup,width=460,height=600')","userGesture":true})).await?;
        let id = live
            .link
            .wait(3000, |t| {
                t.values()
                    .find(|p| p.opener_id.as_ref() == Some(&root.id) && p.kind == "page")
                    .map(|p| p.id.clone())
            })
            .await?;
        let child = live.link.ready(&id).await?;
        live.link.send(&child.session,"Page.setDocumentContent",json!({"frameId":id,"html":r#"<button id=hit onclick="if(event.isTrusted)window.close()">Close</button><input id=field onkeydown="if(event.isTrusted&&event.ctrlKey&&event.key==='Enter')window.close()">"#})).await?;
        let child = live.link.ready(&id).await?;
        let start = live
            .link
            .send(
                &child.session,
                "Page.startScreencast",
                json!({"format":"png","maxWidth":64,"maxHeight":64}),
            )
            .await?;
        let v = {
            let _arm = child.policy.arm(&child.session, &Value::Null)?;
            live.interaction(&child, &child, "act", &a).await?
        };
        ensure!(
            v["dispatched"] == true && v["ok"] == true && v["post_state"] == "target_closed",
            "popup result {v}"
        );
        let targets = live.link.send("", "Target.getTargets", json!({})).await?;
        let rows = targets["targetInfos"].as_array().context("inventory")?;
        ensure!(
            !rows.iter().any(|q| q["targetId"] == id)
                && rows.iter().any(|q| q["targetId"] == root.id),
            "popup inventory"
        );
        // Use the actual closed session so layout and
        // screencast cleanup all fail. The first error must survive.
        let failure = live
            .link
            .capture_frame(&child.session, Ok(start))
            .await
            .err()
            .context("unexpected capture")?;
        ensure!(
            failure.to_string() == "LAYOUT_FAILED",
            "masked capture error {failure}"
        );
        println!("UNWIND_OK {failure}");
        println!("POPUP_OK {}", req(&a, "kind")?);
    }
    Ok(())
}

#[cfg(all(test, feature = "lifecycle-fixture"))]
#[tokio::test]
async fn popup_test() -> Result<()> {
    let path =
        std::env::var_os("NEO_LIFECYCLE_TRIAL").context("isolated test directory required")?;
    smoke(Path::new(&path)).await
}
