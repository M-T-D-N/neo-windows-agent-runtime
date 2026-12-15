mod smoke;
pub use smoke::smoke;
mod actions;
mod engine;
mod events;
mod identity;
mod plans;
mod snapshot;
mod wire;
use anyhow::{Context, Result, bail, ensure};
use identity::Launch;
use neo_store::{Lease, Store};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    sync::{Arc, Weak},
    time::{Duration, Instant},
};
use tokio::{
    sync::{Mutex, watch},
    time::{sleep, timeout},
};
use uuid::Uuid;
use wire::{Link, Page};
type Db = Arc<Mutex<Store>>;
fn clean(raw: &str) -> String {
    if raw == "about:blank" {
        return raw.into();
    }
    let Ok(mut u) = url::Url::parse(raw) else {
        return String::new();
    };
    if !matches!(u.scheme(), "http" | "https")
        || u.set_password(None).is_err()
        || u.set_username("").is_err()
    {
        return String::new();
    }
    let query = u
        .query()
        .unwrap_or_default()
        .split(['&', ';', '?'])
        .filter(|f| {
            let key = f.split('=').next().unwrap_or_default();
            !key.is_empty()
                && !key.contains('%')
                && !matches!(
                    key.to_ascii_lowercase().as_str(),
                    "token"
                        | "code"
                        | "key"
                        | "password"
                        | "secret"
                        | "access_token"
                        | "api_key"
                        | "refresh_token"
                )
        })
        .collect::<Vec<_>>()
        .join("&");
    u.set_query((!query.is_empty()).then_some(&query));
    u.set_fragment(None);
    u.to_string()
}
fn req<'a>(v: &'a Value, key: &str) -> Result<&'a str> {
    v[key].as_str().context("INVALID_PARAMS")
}
fn valid_url(raw: &str) -> Result<()> {
    if raw == "about:blank" {
        return Ok(());
    }
    let u = url::Url::parse(raw)?;
    ensure!(
        matches!(u.scheme(), "http" | "https") && u.username().is_empty() && u.password().is_none(),
        "INVALID_URL"
    );
    Ok(())
}
struct Live {
    downloads: std::path::PathBuf,
    link: Link,
    pid: u32,
    g: i64,
    leases: watch::Sender<BTreeMap<String, Lease>>,
    labels: watch::Sender<BTreeMap<String, String>>,
    parking: Mutex<()>,
    first_window: Mutex<()>,
}
pub struct Hub {
    cfg: Launch,
    db: Weak<Mutex<Store>>,
    current: watch::Sender<Option<Arc<Live>>>,
    start: Mutex<()>,
    watcher: Mutex<Option<tokio::task::JoinHandle<()>>>,
}
impl Hub {
    pub fn configured(db: &Db) -> Result<Option<Arc<Self>>> {
        Ok(Launch::configured()?.map(|cfg| {
            Arc::new(Self {
                cfg,
                db: Arc::downgrade(db),
                current: watch::channel(None).0,
                start: Mutex::new(()),
                watcher: Mutex::new(None),
            })
        }))
    }
    pub fn status(&self) -> Value {
        if let Some(s) = self.active() {
            json!({"browser_attached":true,"browser_generation":s.g,"browser_pid":s.pid,"targets":s.link.tree.borrow().len()})
        } else {
            json!({"browser_attached":false,"reattaching":self.current.borrow().is_some()})
        }
    }
    fn active(&self) -> Option<Arc<Live>> {
        self.current
            .borrow()
            .clone()
            .filter(|s| !*s.link.lost.borrow())
    }
    async fn attach(&self) -> Result<Arc<Live>> {
        let cfg = self.cfg.clone();
        let identity = tokio::task::spawn_blocking(move || cfg.identify()).await??;
        let link = Link::connect(&identity.socket).await?;
        let version = link.send("", "Browser.getVersion", json!({})).await?;
        ensure!(
            version["product"].is_string() && self.cfg.identify()? == identity,
            "IDENTITY_CHANGED"
        );
        let downloads = self.cfg.root.join("neo-downloads");
        std::fs::create_dir_all(&downloads)?;
        ensure!(
            downloads.canonicalize()?.parent() == Some(self.cfg.root.as_path()),
            "BAD_DOWNLOAD_DIR"
        );
        link.send("","Browser.setDownloadBehavior",json!({"behavior":"allowAndName","eventsEnabled":true,"downloadPath":downloads.to_string_lossy().trim_start_matches(r"\\?\")})).await?;
        link.watch_targets().await?;
        let db = self.db.upgrade().context("DRAINING")?;
        let mut s = db.lock().await;
        let g = s
            .browser_generation(&format!("{}:{}", identity.id, identity.creation))
            .await?;
        let leases = s
            .live_leases(g)
            .await?
            .into_iter()
            .map(|l| (l.id.clone(), l))
            .collect();
        Ok(Arc::new(Live {
            downloads,
            link,
            pid: identity.id,
            g,
            leases: watch::channel(leases).0,
            labels: watch::channel(BTreeMap::new()).0,
            parking: Mutex::new(()),
            first_window: Mutex::new(()),
        }))
    }
    async fn publish(self: &Arc<Self>, s: Arc<Live>) {
        let mut lost = s.link.lost.clone();
        self.current.send_replace(Some(s));
        let weak = Arc::downgrade(self);
        let mut watcher = self.watcher.lock().await;
        if let Some(old) = watcher.take() {
            old.abort();
            let _ = old.await;
        }
        *watcher = Some(tokio::spawn(async move {
            loop {
                let _ = lost.wait_for(|v| *v).await;
                let Some(h) = weak.upgrade() else { break };
                let _gate = h.start.lock().await;
                let mut next = None;
                for delay in [300, 600, 1200, 2000] {
                    sleep(Duration::from_millis(delay)).await;
                    if h.active().is_some() {
                        return;
                    }
                    if let Ok(s) = h.attach().await {
                        next = Some(s);
                        break;
                    }
                }
                let Some(s) = next else {
                    h.current.send_replace(None);
                    break;
                };
                lost = s.link.lost.clone();
                h.current.send_replace(Some(s));
            }
        }));
    }
    pub async fn shutdown(&self) {
        let _guard = self.start.lock().await;
        if let Some(w) = self.watcher.lock().await.take() {
            w.abort();
            let _ = w.await;
        }
        self.current.send_replace(None);
    }
    async fn live(self: &Arc<Self>) -> Result<Arc<Live>> {
        if let Some(s) = self.active() {
            return Ok(s);
        }
        let _gate = self.start.lock().await;
        if let Some(s) = self.active() {
            return Ok(s);
        }
        let port = self.cfg.root.join("DevToolsActivePort");
        let mut stale = None;
        if port.try_exists()? {
            let original = std::fs::read(&port)?;
            match self.attach().await {
                Ok(s) => {
                    self.publish(s.clone()).await;
                    return Ok(s);
                }
                Err(e)
                    if matches!(
                        e.to_string().as_str(),
                        "NO_LISTENER" | "WRONG_IMAGE" | "PROCESS_MISSING"
                    ) =>
                {
                    stale = Some(original);
                }
                Err(e) => return Err(e),
            }
        }
        let cfg = self.cfg.clone();
        let pid = tokio::task::spawn_blocking(move || cfg.restart_if_idle(stale)).await??;
        eprintln!("dedicated browser pid={pid}");
        timeout(Duration::from_secs(10), async {
            while !port.exists() {
                sleep(Duration::from_millis(15)).await
            }
        })
        .await?;
        let s = self.attach().await?;
        self.publish(s.clone()).await;
        Ok(s)
    }
    // A cold broker can have live leases on disk. Attach only to a verified
    // existing browser. Never call live(), which may launch one.
    async fn cleanup_live(self: &Arc<Self>, db: &Db, task: &str) -> Result<Option<Arc<Live>>> {
        if let Some(live) = self.active() {
            return Ok(Some(live));
        }
        if db.lock().await.summary(task).await?["clean_ephemeral"] == 0 {
            return Ok(None);
        }
        let _guard = self.start.lock().await;
        if let Some(live) = self.active() {
            return Ok(Some(live));
        }
        match self.attach().await {
            Ok(live) => {
                self.publish(live.clone()).await;
                Ok(Some(live))
            }
            Err(_) => {
                let cfg = self.cfg.clone();
                tokio::task::spawn_blocking(move || cfg.require_idle()).await??;
                Ok(None)
            }
        }
    }
    pub async fn call(self: &Arc<Self>, task: &str, op: &str, a: &Value) -> Result<Value> {
        let db = self.db.upgrade().context("DRAINING")?;
        if op == "cleanup" {
            let mut closed = 0;
            let active = self.cleanup_live(&db, task).await?;
            if let Some(s) = &active {
                let candidates = db.lock().await.summary(task).await?;
                for id in candidates["eligible_ids"]
                    .as_array()
                    .context("CLEANUP_INVENTORY")?
                {
                    if s.invoke(&db, task, "cleanup", &json!({"lease_id":id}))
                        .await
                        .is_ok_and(|v| v["closed"] == true)
                    {
                        closed += 1
                    }
                }
            }
            let mut v = db.lock().await.summary(task).await?;
            v["browser_attached"] = json!(self.active().is_some());
            v["closed"] = json!(closed);
            v["task_id"] = json!(task);
            v["cleanupVerified"] =
                json!((active.is_none() && self.active().is_none()) || v["clean_ephemeral"] == 0);
            if v["submitting"] != 0 {
                v["warning"] = json!("SUBMITTING")
            }
            return Ok(v);
        }
        let s = self.live().await?;
        if op == "extract_many" {
            return s.extract_many(a).await;
        }
        if op == "tabs" {
            match req(a, "action")? {
                "list" => return s.list(task, a),
                "open" => return s.open(&db, task, a).await,
                "close" => {}
                _ => bail!("INVALID_PARAMS"),
            }
        }
        s.invoke(&db, task, op, a).await
    }
}
impl Live {
    fn list(&self, task: &str, a: &Value) -> Result<Value> {
        let scope = a["scope"].as_str().unwrap_or("all");
        ensure!(matches!(scope, "all" | "mine"), "INVALID_PARAMS");
        let started = Instant::now();
        let t = self.link.tree.borrow();
        let labels = self.labels.borrow();
        let leases = self.leases.borrow();
        let by_target: BTreeMap<_, _> = leases.values().map(|l| (l.target.as_str(), l)).collect();
        let rows=t.iter().filter(|(_,p)|p.kind=="page").filter_map(|(id,p)| {
       let l=by_target.get(id.as_str());
       let owner=match l{Some(l) if l.task==task=>"mine",Some(_)=>"other_task",None=>"unmanaged"};
       if scope=="mine"&&owner!="mine"{return None}
       let mut row=json!({"target_id":id,"ownership":owner,"lease_id":l.map(|v|&v.id),"url":p.url,"label":null,"work_key":null});
       if let Some(l)=l && owner=="mine"{
         row["label"]=json!(labels.get(&l.id));row["work_key"]=json!(l.work);row["tier"]=json!(l.tier);row["dirty"]=json!(l.dirty);
       }
       Some(row)
    }).collect::<Vec<_>>();
        let mut out = json!({"tabs":rows,"browser_generation":self.g,"pages":t.values().filter(|p|p.kind=="page").count()});
        out["twin_us"] = json!(started.elapsed().as_micros());
        Ok(out)
    }
    async fn create(&self) -> Result<String> {
        // Chromium's automatic startup window can reactivate a restored
        // profile. Serialize only the first window, after target discovery.
        let empty = || !self.link.tree.borrow().values().any(|t| t.kind == "page");
        let _first = if empty() {
            Some(self.first_window.lock().await)
        } else {
            None
        };
        let mut options = json!({"url":"about:blank","background":true});
        if empty() {
            options["newWindow"] = json!(true);
            options["windowState"] = json!("minimized");
        }
        let v = self.link.send("", "Target.createTarget", options).await?;
        let id = req(&v, "targetId")?.to_owned();
        self.link.ready(&id).await?;
        Ok(id)
    }
    async fn open(&self, db: &Db, task: &str, a: &Value) -> Result<Value> {
        let raw = a["url"].as_str().unwrap_or("about:blank");
        valid_url(raw)?;
        let work = a["work_key"].as_str().map(String::from);
        let tier = a["tier"].as_str().unwrap_or("ephemeral");
        ensure!(matches!(tier, "ephemeral" | "durable"), "INVALID_PARAMS");
        if let Some(w) = &work
            && let Some(l) = self
                .leases
                .borrow()
                .values()
                .find(|l| l.work.as_ref() == Some(w))
        {
            ensure!(
                l.task == task
                    && self
                        .link
                        .tree
                        .borrow()
                        .get(&l.target)
                        .is_some_and(|p| !p.closing.load(std::sync::atomic::Ordering::SeqCst)),
                "CONFLICT"
            );
            return Ok(json!({"lease_id":l.id,"target_id":l.target,"reused":true}));
        }
        let target = self.create().await?;
        let id = Uuid::new_v4().simple().to_string();
        let l = Lease {
            id: id.clone(),
            task: task.to_owned(),
            tier: tier.into(),
            work,
            target: target.clone(),
            generation: self.g,
            url: "about:blank".into(),
            dirty: "clean".into(),
            state: "active".into(),
        };
        let saved = db.lock().await.insert_lease(&l).await;
        if saved.is_err() {
            self.link
                .send("", "Target.closeTarget", json!({"targetId":target}))
                .await?;
            bail!("CONFLICT")
        }
        self.labels.send_modify(|m| {
            if let Some(v) = a["label"].as_str() {
                m.insert(id.clone(), v.into());
            }
        });
        self.leases.send_modify(|m| {
            m.insert(id.clone(), l);
        });
        if raw != "about:blank" {
            self.invoke(
                db,
                task,
                "navigate",
                &json!({"lease_id":id,"url":raw,"action":"goto"}),
            )
            .await?;
        }
        Ok(json!({"lease_id":id,"target_id":target,"browser_generation":self.g,"reused":false}))
    }
    async fn mark(&self, db: &Db, l: &Lease, url: &str, dirty: &str) -> Result<()> {
        db.lock().await.update_lease(l, url, dirty).await?;
        self.leases.send_modify(|m| {
            if let Some(v) = m.get_mut(&l.id) {
                v.dirty = dirty.into();
                v.url = url.into()
            }
        });
        Ok(())
    }
    fn owner(&self, id: &str, task: &str) -> Result<Lease> {
        self.leases
            .borrow()
            .get(id)
            .filter(|l| l.task == task && l.generation == self.g)
            .cloned()
            .context("LEASE_NOT_FOUND")
    }
    async fn invoke(&self, db: &Db, task: &str, op: &str, a: &Value) -> Result<Value> {
        if matches!(op, "read" | "snapshot" | "capture" | "wait_event") {
            let target = match (a["target_id"].as_str(), a["lease_id"].as_str()) {
                (Some(id), None) => id.to_owned(),
                (None, Some(id)) => self
                    .leases
                    .borrow()
                    .get(id)
                    .context("LEASE_NOT_FOUND")?
                    .target
                    .clone(),
                _ => bail!("INVALID_PARAMS"),
            };
            let p = self
                .link
                .tree
                .borrow()
                .get(&target)
                .filter(|v| v.kind == "page")
                .cloned()
                .context("TARGET_NOT_FOUND")?;
            // Screencast is per session, so two captures cannot share it.
            if op == "capture" {
                let _guard = p.gate.write().await;
                let root = self.link.ready(&target).await?;
                return self.observe(&root, task, op, a).await;
            }
            let _guard = p.gate.read().await;
            if op == "wait_event" {
                let root = self.link.ready(&target).await?;
                let page = self.frame(&root, a).await?;
                return self.wait_event(&page, a, None).await;
            }
            let root = self.link.ready(&target).await?;
            ensure!(root.kind == "page", "TARGET_NOT_FOUND");
            return self.observe(&root, task, op, a).await;
        }
        ensure!(a.get("target_id").is_none(), "LEASE_REQUIRED");
        let id = req(a, "lease_id")?;
        let prior = self.owner(id, task)?;
        let p = self.link.ready(&prior.target).await?;
        let _guard = p.gate.write().await;
        let l = self.owner(id, task)?;
        let page = self.link.ready(&l.target).await?;
        match op {
            "tabs" | "cleanup" => {
                let forced = op == "tabs" && a["force"] == true;
                ensure!(
                    forced || (l.dirty == "clean" && l.tier == "ephemeral"),
                    "DIRTY_PRESERVED"
                );
                if !forced && let Some(work) = l.work.as_deref() {
                    ensure!(
                        !db.lock().await.pending_submission(task, work).await?,
                        "SUBMISSION_PRESERVED"
                    );
                }
                self.close(db, &l, &page).await
            }
            "run_plan" => self.plan(db, &l, &page, a).await,
            "transfer" if a["action"] == "download" => self.download(&page, a).await,
            "navigate" => self.navigate(db, &l, &page, a).await,
            _ => self.action(db, &l, &page, op, a).await,
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn safe_query() {
        assert_eq!(
            clean(
                "https://example.invalid/?q=%ED%95%9C&%74oken=s&folder=inbox&key=x;ACCESS_TOKEN=x&refresh_token=x#secret"
            ),
            "https://example.invalid/?q=%ED%95%9C&folder=inbox"
        );
    }
}
