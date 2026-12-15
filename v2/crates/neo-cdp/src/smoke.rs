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
    )?;
    let db = Arc::new(Mutex::new(Store::open(&base.join("test.sqlite")).await?));
    let h = Arc::new(Hub {
        cfg,
        db: Arc::downgrade(&db),
        current: watch::channel(None).0,
        start: Mutex::new(()),
        watcher: Mutex::new(None),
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
        live.invoke(&db, &task, "snapshot", &json!({"lease_id":v["lease_id"]}))
            .await?;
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
