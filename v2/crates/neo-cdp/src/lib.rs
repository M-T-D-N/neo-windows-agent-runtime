mod reconcile;
mod retention;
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
use wire::{Link, Page, SessionState};
type Db = Arc<Mutex<Store>>;
fn clean(raw: &str) -> String {
    if raw == "about:blank" {
        return raw.into();
    }
    let Ok(mut u) = url::Url::parse(raw) else {
        return "about:blank".into();
    };
    if !matches!(u.scheme(), "http" | "https")
        || u.host_str().is_none_or(|h| h.contains(['&', ';']))
        || u.set_password(None).is_err()
        || u.set_username("").is_err()
    {
        return "about:blank".into();
    }
    let query = u
        .query()
        .unwrap_or_default()
        .split(['&', ';', '?'])
        .filter(|f| {
            let key = f.split('=').next().unwrap_or_default();
            !key.is_empty()
                && !key.contains(['%', '@', '\\'])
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
    // SQLite treats ; and & as query boundaries even in paths. Encode
    // literal path separators there, not in the navigation request.
    // Don't turn matrix-style secrets into an encoded path which evades the
    // lease query guard. Neither the path nor its query is needed in this case.
    if u.path()
        .split([';', '&'])
        .skip(1)
        .any(|part| part.contains('='))
    {
        return "about:blank".into();
    }
    if u.path().contains([';', '&']) {
        u.set_path(&u.path().replace(';', "%3B").replace('&', "%26"));
    }
    let safe = u.as_str().replace('@', "%40").replace('\\', "%5C");
    if safe.len() > 65536 || safe.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return "about:blank".into();
    }
    safe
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
fn tab_label(a: &Value) -> Result<Option<String>> {
    a.get("label")
        .map(|v| {
            v.as_str()
                .filter(|s| neo_store::valid_label(s))
                .map(str::to_owned)
                .context("INVALID_LABEL")
        })
        .transpose()
}

struct Claim<'a> {
    target: &'a str,
    tier: &'a str,
    work: Option<String>,
    label: Option<String>,
}

impl<'a> Claim<'a> {
    fn parse(a: &'a Value) -> Result<Self> {
        let target = req(a, "target_id")?;
        ensure!(
            !target.trim().is_empty()
                && ["url", "lease_id", "force", "scope"]
                    .iter()
                    .all(|k| a.get(k).is_none()),
            "INVALID_PARAMS"
        );
        let tier = match a.get("tier") {
            None => "durable",
            Some(v) => v.as_str().context("INVALID_PARAMS")?,
        };
        ensure!(matches!(tier, "durable" | "ephemeral"), "INVALID_PARAMS");
        let work = a
            .get("work_key")
            .map(|v| {
                v.as_str()
                    .filter(|s| neo_store::valid_work(s))
                    .map(str::to_owned)
                    .context("INVALID_PARAMS")
            })
            .transpose()?;
        Ok(Self {
            target,
            tier,
            work,
            label: tab_label(a)?,
        })
    }

    fn response(l: &Lease, reused: bool) -> Value {
        json!({"lease_id":l.id,"target_id":l.target,"browser_generation":l.generation,
            "reused":reused,"tier":l.tier,"dirty":l.dirty,"url":l.url})
    }
}

struct Live {
    endpoint: Option<(Launch, identity::Identity)>,
    downloads: std::path::PathBuf,
    download_scope: events::DownloadScope,
    _download_dir: Option<std::fs::File>,
    link: Link,
    pid: u32,
    g: i64,
    leases: watch::Sender<BTreeMap<String, Lease>>,
    released: watch::Sender<std::collections::HashSet<String>>,
    adopting: Mutex<()>,
    parking: Mutex<()>,
    closing_ids: watch::Sender<std::collections::HashSet<String>>,
    first_window: Mutex<()>,
}
pub struct Hub {
    cfg: Launch,
    db: Weak<Mutex<Store>>,
    current: watch::Sender<Option<Arc<Live>>>,
    start: Mutex<()>,
    watcher: Mutex<Option<tokio::task::JoinHandle<()>>>,
    reason: watch::Sender<&'static str>,
}
impl Hub {
    pub fn configured(db: &Db) -> Result<Option<Arc<Self>>> {
        Ok(Launch::configured()?.map(|cfg| {
            retention::prune(&cfg.root, std::time::SystemTime::now());
            Arc::new(Self {
                cfg,
                db: Arc::downgrade(db),
                current: watch::channel(None).0,
                start: Mutex::new(()),
                watcher: Mutex::new(None),
                reason: watch::channel("NOT_ATTACHED").0,
            })
        }))
    }
    pub async fn sync_active(&self, db: &Db) -> Result<()> {
        if let Some(s) = self.active() {
            s.sync_children(db).await?;
        }
        Ok(())
    }
    pub fn status(&self) -> Value {
        if let Some(s) = self.active() {
            let tree = s.link.tree.borrow();
            json!({"browser_attached":true,"browser_generation":s.g,"browser_pid":s.pid,"targets":tree.len(),"crashed_targets":tree.values().filter(|p|p.state==SessionState::Crashed).count(),"reattaching":false,"detached_reason":null})
        } else {
            json!({"browser_attached":false,"reattaching":self.current.borrow().is_some(),"browser_pid":null,"browser_generation":null,"targets":0,"crashed_targets":0,"detached_reason":*self.reason.borrow()})
        }
    }
    pub async fn try_attach_existing(self: &Arc<Self>) {
        if self.active().is_some() {
            return;
        }
        let _guard = self.start.lock().await;
        if self.active().is_some() {
            return;
        }
        let port = self.cfg.root.join("DevToolsActivePort");
        let found = tokio::task::spawn_blocking(move || port.try_exists()).await;
        if !matches!(found, Ok(Ok(true))) {
            self.reason.send_replace(if matches!(found, Ok(Ok(false))) {
                "NO_ENDPOINT"
            } else {
                "ENDPOINT_UNAVAILABLE"
            });
            return;
        }
        match self.attach().await {
            Ok(s) => self.publish(s).await,
            Err(e) => {
                self.reason.send_replace(match e.to_string().as_str() {
                    "NO_LISTENER" => "NO_LISTENER",
                    "INVALID_ENDPOINT" => "INVALID_ENDPOINT",
                    "PROCESS_MISSING" => "PROCESS_MISSING",
                    "WRONG_IMAGE" => "WRONG_IMAGE",
                    "IDENTITY_CHANGED" => "IDENTITY_CHANGED",
                    _ => "ATTACH_FAILED",
                });
            }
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
        let cfg = self.cfg.clone();
        let (downloads, pin, identity) = tokio::task::spawn_blocking(move || -> Result<_> {
            ensure!(
                version["product"].is_string() && cfg.identify()? == identity,
                "IDENTITY_CHANGED"
            );
            let downloads = cfg.root.join("neo-downloads");
            std::fs::create_dir_all(&downloads)?;
            let pin = retention::pin(&downloads)?;
            Ok((downloads, pin, identity))
        })
        .await??;
        link.send(
            "",
            "Browser.setDownloadBehavior",
            json!({"behavior":"default","eventsEnabled":false}),
        )
        .await?;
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
        let released = s.released_targets(g).await?.into_iter().collect();
        drop(s);
        let live = Arc::new(Live {
            endpoint: Some((self.cfg.clone(), identity.clone())),
            downloads,
            download_scope: Default::default(),
            _download_dir: Some(pin),
            link,
            pid: identity.id,
            g,
            leases: watch::channel(leases).0,
            released: watch::channel(released).0,
            adopting: Mutex::new(()),
            parking: Mutex::new(()),
            first_window: Mutex::new(()),
            closing_ids: watch::channel(Default::default()).0,
        });
        live.reconcile(&db).await?;
        Ok(live)
    }
    async fn publish(self: &Arc<Self>, s: Arc<Live>) {
        let mut lost = s.link.lost.clone();
        let mut destroyed = s.link.destroyed.clone();
        self.current.send_replace(Some(s));
        let weak = Arc::downgrade(self);
        let mut watcher = self.watcher.lock().await;
        if let Some(old) = watcher.take() {
            old.abort();
            let _ = old.await;
        }
        *watcher = Some(tokio::spawn(async move {
            loop {
                tokio::select! {
                  biased;
                  _=async {let _=lost.wait_for(|v|*v).await;}=>{},
                  Ok(())=destroyed.changed()=>{
                    let Some(h)=weak.upgrade() else {break};
                    if let (Some(s),Some(db))=(h.active(),h.db.upgrade()) && s.reconcile(&db).await.is_err(){eprintln!("target reconciliation deferred");}
                    continue;
                  }
                }
                let Some(h) = weak.upgrade() else { break };
                h.reason.send_replace("DISCONNECTED");
                let mut next = None;
                for delay in [300, 600, 1200, 2000, 3000, 5000] {
                    sleep(Duration::from_millis(delay)).await;
                    let _gate = h.start.lock().await;
                    if h.active().is_some() {
                        return;
                    }
                    if let Ok(s) = h.attach().await {
                        next = Some((s, _gate));
                        break;
                    }
                }
                let Some((s, _gate)) = next else {
                    let _gate = h.start.lock().await;
                    if h.active().is_some() {
                        return;
                    }
                    h.current.send_replace(None);
                    break;
                };
                destroyed = s.link.destroyed.clone();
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
        let root = self.cfg.root.clone();
        let _ = tokio::task::spawn_blocking(move || {
            retention::prune(&root, std::time::SystemTime::now())
        })
        .await;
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
        let path = port.clone();
        if let Some(original) = tokio::task::spawn_blocking(move || -> Result<_> {
            Ok(if path.try_exists()? {
                Some(std::fs::read(path)?)
            } else {
                None
            })
        })
        .await??
        {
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
            let path = Arc::new(port);
            loop {
                let file = path.clone();
                if tokio::task::spawn_blocking(move || file.try_exists()).await?? {
                    return anyhow::Ok(());
                }
                sleep(Duration::from_millis(15)).await;
            }
        })
        .await??;
        let deadline = Instant::now() + Duration::from_secs(3);
        let s = loop {
            match self.attach().await {
                Ok(s) => {
                    ensure!(s.pid == pid, "IDENTITY_CHANGED");
                    break s;
                }
                Err(e)
                    if (matches!(e.to_string().as_str(), "NO_LISTENER" | "INVALID_ENDPOINT")
                        || e.to_string() == "ENDPOINT_PUBLISHING")
                        && Instant::now() < deadline =>
                {
                    sleep(Duration::from_millis(50)).await
                }
                Err(e) => return Err(e),
            }
        };
        self.publish(s.clone()).await;
        Ok(s)
    }
    // A cold broker can have live leases on disk. Attach only to a verified
    // existing browser. Never call live(), which may launch one.
    async fn cleanup_live(self: &Arc<Self>, db: &Db, task: &str) -> Result<Option<Arc<Live>>> {
        if let Some(live) = self.active() {
            return Ok(Some(live));
        }
        if db.lock().await.summary(task).await?["active"] == 0 {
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
        ensure!(
            neo_protocol::allows_dialog_policy(op, a),
            "INVALID_DIALOG_POLICY"
        );
        if op == "cleanup" {
            let mut closed = 0;
            let active = self.cleanup_live(&db, task).await?;
            if let Some(s) = &active {
                s.reconcile(&db).await?;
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
        if op == "capture" {
            let request = actions::Capture::prepare(a).await?;
            return self.live().await?.capture(a, request).await;
        }
        if op == "tabs" && a["action"] == "release" {
            let id = req(a, "lease_id")?;
            ensure!(
                !id.is_empty()
                    && a.as_object().is_some_and(|o| o
                        .keys()
                        .all(|k| matches!(k.as_str(), "task_id" | "lease_id" | "action"))),
                "INVALID_PARAMS"
            );
            self.try_attach_existing().await;
            return self
                .active()
                .context("LEASE_NOT_FOUND")?
                .release(&db, task, id)
                .await;
        }
        if op == "tabs" && a["action"] == "claim" {
            let request = Claim::parse(a)?;
            self.try_attach_existing().await;
            return self
                .active()
                .context("TARGET_NOT_FOUND")?
                .claim(&db, task, request)
                .await;
        }
        let s = self.live().await?;
        if op == "extract_many" {
            return s.extract_many(a).await;
        }
        if op == "tabs" {
            match req(a, "action")? {
                "list" => {
                    s.sync_children(&db).await?;
                    return s.list(task, a);
                }
                "open" => return s.open(&db, task, a).await,
                "close" | "skip_saved_draft" => {
                    s.sync_children(&db).await?;
                }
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
        let leases = self.leases.borrow();
        let by_target: BTreeMap<_, _> = leases.values().map(|l| (l.target.as_str(), l)).collect();
        let rows=t.iter().filter(|(_,p)|p.kind=="page").filter_map(|(id,p)| {
       let l=by_target.get(id.as_str());
       let owner=match l{Some(l) if l.task==task=>"mine",Some(_)=>"other_task",None=>"unmanaged"};
       if scope=="mine"&&owner!="mine"{return None}
       let mut row=json!({"opener_id":p.opener_id,"session_state":format!("{:?}",p.state).to_ascii_lowercase(),"last_dialog":p.last_dialog,"dialog_pending":p.dialog_pending,"target_id":id,"ownership":owner,"lease_id":l.filter(|v|v.task==task).map(|v|&v.id),"url":p.url,"label":null,"work_key":null});
       if let Some(l)=l && owner=="mine"{
         row["label"]=json!(l.label);row["work_key"]=json!(l.work);row["tier"]=json!(l.tier);row["dirty"]=json!(l.dirty);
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
        self.link
            .wait(2400, |t| t.contains_key(&id).then_some(()))
            .await?;
        self.link.ready(&id).await?;
        Ok(id)
    }
    async fn release(&self, db: &Db, task: &str, id: &str) -> Result<Value> {
        let prior = self.owner(id, task)?;
        let page = self.claim_page(&prior.target)?;
        let _gate = page.gate.write().await;
        let _adopting = self.adopting.lock().await;
        self.sync_locked(db).await?;
        let lease = self.owner(id, task)?;
        self.claim_page(&lease.target)?;
        let mut store = db.lock().await;
        store.release(&lease).await?;
        // Suppress automatic re-adoption when the opener is still leased.
        self.released.send_modify(|set| {
            set.insert(lease.target.clone());
        });
        self.leases.send_modify(|m| {
            m.remove(id);
        });
        Ok(json!({"released":true,"target_id":lease.target,"ownership":"unmanaged"}))
    }
    fn claim_page(&self, target: &str) -> Result<Page> {
        self.link
            .tree
            .borrow()
            .get(target)
            .filter(|p| {
                p.kind == "page"
                    && !p.closing.load(std::sync::atomic::Ordering::SeqCst)
                    && p.state != SessionState::Closing
            })
            .cloned()
            .context("TARGET_NOT_FOUND")
    }

    async fn claim(&self, db: &Db, task: &str, request: Claim<'_>) -> Result<Value> {
        let Claim {
            target,
            tier,
            work,
            label,
        } = request;
        self.sync_children(db).await?;
        if work.is_some() {
            self.reconcile(db).await?;
        }
        self.claim_page(target)?;
        let page = self
            .link
            .ready(target)
            .await
            .map_err(|err| self.claim_page(target).err().unwrap_or(err))?;
        let _gate = page.gate.write().await;
        // Wait for publication on the same session, without blocking adoption
        // on unrelated tabs. Validate the raw URL exactly once after publication.
        if page.opener_id.is_some() && !page.url_published {
            self.link
                .wait_session(&page, 3000, |tree| {
                    tree.get(target)?.url_published.then_some(())
                })
                .await
                .context("POPUP_URL_UNAVAILABLE")?;
        }
        let _adopting = self.adopting.lock().await;
        self.claim_page(target)?;
        // Tree URLs are redacted. Even an internal page can look like about:blank.
        let info = self
            .link
            .send("", "Target.getTargetInfo", json!({"targetId":target}))
            .await
            .map_err(|err| self.claim_page(target).err().unwrap_or(err))?;
        let info = &info["targetInfo"];
        ensure!(
            info["targetId"] == target && info["type"] == "page",
            "TARGET_NOT_FOUND"
        );
        let raw = info["url"].as_str().context("INVALID_URL")?;
        valid_url(raw).context("INVALID_URL")?;

        // A parent may have acquired a lease while this session was attaching.
        self.sync_locked(db).await?;
        let mut store = db.lock().await;
        let p = self.claim_page(target)?;
        ensure!(
            p.session == page.session
                && p.state == SessionState::Ready
                && !*self.link.lost.borrow(),
            "SESSION_DETACHED"
        );
        if let Some(l) = self
            .leases
            .borrow()
            .values()
            .find(|l| l.generation == self.g && l.target == target)
        {
            ensure!(
                l.task == task && (work.is_none() || l.work == work),
                "CONFLICT"
            );
            return Ok(Claim::response(l, true));
        }
        // Open reserves a target in SQLite before publishing it. Reject claims
        // on that target or any descendant during its initial navigation.
        if p.opener_id.is_some() && !self.released.borrow().contains(target) {
            let active = store.live_leases(self.g).await?;
            let tree = self.link.tree.borrow();
            let mut ancestor = p.opener_id.as_deref();
            for _ in 0..=tree.len() {
                let Some(id) = ancestor else { break };
                ensure!(!active.iter().any(|l| l.target == id), "CONFLICT");
                ancestor = tree.get(id).and_then(|p| p.opener_id.as_deref());
            }
            ensure!(ancestor.is_none(), "CONFLICT");
        }
        let l = Lease {
            id: Uuid::new_v4().simple().to_string(),
            task: task.to_owned(),
            tier: tier.into(),
            work,
            label,
            target: target.to_owned(),
            generation: self.g,
            url: clean(raw),
            dirty: "unknown".into(),
            state: "active".into(),
        };
        self.claim_page(target)?;
        store.insert_lease(&l).await?;
        if let Err(e) = self.claim_page(target) {
            store
                .expire_missing(self.g, std::slice::from_ref(&l))
                .await?;
            return Err(e);
        }
        let response = Claim::response(&l, false);
        self.leases.send_modify(|m| {
            m.insert(l.id.clone(), l);
        });
        Ok(response)
    }

    async fn open(&self, db: &Db, task: &str, a: &Value) -> Result<Value> {
        let raw = a["url"].as_str().unwrap_or("about:blank");
        valid_url(raw)?;
        let label = tab_label(a)?;
        let work = a["work_key"].as_str().map(String::from);
        let tier = a["tier"].as_str().unwrap_or("ephemeral");
        ensure!(matches!(tier, "ephemeral" | "durable"), "INVALID_PARAMS");
        if work.is_some() {
            self.reconcile(db).await?;
        }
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
        // A newly discovered target must not be claimed before its reservation.
        let reservation = self.adopting.lock().await;
        let target = self.create().await?;
        let id = Uuid::new_v4().simple().to_string();
        let l = Lease {
            id: id.clone(),
            task: task.to_owned(),
            tier: tier.into(),
            work,
            label,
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
        drop(reservation);
        // Publish only after navigation succeeds. Concurrent callers cannot reuse
        // or edit a target while it is still eligible for rollback.
        let mut l = l;
        if raw != "about:blank" {
            let initial = async {
                let p = self.link.ready(&target).await?;
                let _gate = p.gate.write().await;
                let _arm = p.policy.arm(&p.session, &Value::Null)?;
                let result = self
                    .navigate(db, &l, &p, &json!({"url":raw,"action":"goto"}))
                    .await?;
                ensure!(result["navigated"] == true, "NAVIGATION_FAILED");
                Ok::<_, anyhow::Error>(req(&result, "final_url")?.to_owned())
            }
            .await;
            match initial {
                Ok(url) => l.url = url,
                Err(err) => {
                    let close = self
                        .link
                        .send("", "Target.closeTarget", json!({"targetId":target}))
                        .await;
                    if !close.is_ok_and(|v| v["success"] == true)
                        && self.link.tree.borrow().contains_key(&target)
                    {
                        eprintln!("initial navigation rollback: target closure unconfirmed");
                    }
                    db.lock()
                        .await
                        .expire_missing(self.g, std::slice::from_ref(&l))
                        .await
                        .context("OPEN_ROLLBACK")?;
                    return Err(err);
                }
            }
        }
        self.leases.send_modify(|m| {
            m.insert(id.clone(), l);
        });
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
        if matches!(op, "read" | "snapshot" | "wait_event") {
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
            if op == "wait_event"
                && matches!(a["event"].as_str(), Some("popup_opened" | "target_closed"))
            {
                return self.lifecycle(db, task, &target, a).await;
            }
            let p = self
                .link
                .tree
                .borrow()
                .get(&target)
                .filter(|v| v.kind == "page")
                .cloned()
                .context("TARGET_NOT_FOUND")?;
            if op == "wait_event" {
                let root = self.link.ready(&target).await?;
                let page = self.frame(&root, a).await?;
                return self.wait_event(&page, a, None).await;
            }
            let _guard = p.gate.read().await;
            let root = self.link.ready(&target).await?;
            ensure!(root.kind == "page", "TARGET_NOT_FOUND");
            return self.observe(&root, task, op, a).await;
        }
        ensure!(a.get("target_id").is_none(), "LEASE_REQUIRED");
        let id = req(a, "lease_id")?;
        let prior = self.owner(id, task)?;
        if op == "navigate" && a["action"] == "reload" {
            let dom = actions::wait_for_dom(a)?;
            let crashed = self
                .link
                .tree
                .borrow()
                .get(&prior.target)
                .filter(|p| p.state == SessionState::Crashed)
                .cloned();
            if let Some(p) = crashed {
                let _guard = p.gate.write().await;
                let lease = self.owner(id, task)?;
                let _arm = p.policy.arm(&p.session, a)?;
                let after = self.link.reload_crashed(&p, dom).await?;
                self.mark(db, &lease, &after.url, &lease.dirty).await?;
                return Ok(json!({"navigated":true,"recovered":true,"final_url":after.url}));
            }
        }
        let p = self.link.ready(&prior.target).await?;
        let _guard = p.gate.write().await;
        let l = self.owner(id, task)?;
        let page = self.link.ready(&l.target).await?;
        if op == "tabs" && a["action"] == "skip_saved_draft" {
            return self.link.skip_saved_draft(&page, a).await;
        }
        // The target's writer gate owns the entire MCP interval, including
        // plan assertions, focus preparation, dispatch, readback and cleanup.
        // Passive observations must leave native dialogs alone.
        ensure!(!page.dialog_pending, "DIALOG_PENDING");
        let _arm = page.policy.arm(&page.session, &Value::Null)?;
        {
            let tree = self.link.tree.borrow();
            let current = tree.get(&l.target).context("TARGET_CLOSED")?;
            ensure!(current.session == page.session, "SESSION_DETACHED");
            ensure!(!current.dialog_pending, "DIALOG_PENDING");
        }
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
                if op == "cleanup" {
                    self.close(db, &l, &page, &json!({})).await
                } else {
                    self.close(db, &l, &page, a).await
                }
            }
            "run_plan" => self.plan(db, &l, &page, a).await,
            "navigate" => self.navigate(db, &l, &page, a).await,
            _ => self.action(db, &l, &page, op, a).await,
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn cleaned_urls_round_trip() -> Result<()> {
        let mut db = Store::open(std::path::Path::new(":memory:")).await?;
        for (i, raw) in [
            "",
            "a",
            "about:blank",
            "about:srcdoc",
            "chrome-error://chromewebdata/",
            "chrome://settings",
            "blob:https://x/a",
            "data:text/plain,x",
            "file:///a",
            "javascript:void(0)",
            "https://x/@user",
            "https://x/?email=a@b.com",
            "https://a:b@x/?q=文",
            "https://x/?%74oken=a",
            "https://x/?@=x",
            "https://x/?a\\b=y",
            "https://x/a;b&c%20",
            "https://x/%40",
            "https://x/?secret=A#token",
            "https://x/?q=한글",
            "http://[::1]:80/a",
            "https://x/?a=@&b=@",
            "https://x/?a=%09&b=1",
            "http://x/\0",
            "https://x/?q=%ED%95%9C",
            "https://x/?access_token=1;code=a",
            "https://x/?API_KEY=bad",
            "https://x/;token=a",
            "https://x/?a?b&c",
            "https://x&token=v/",
            "https://x;key=y/",
            "https://x/?x=\\x",
        ]
        .iter()
        .enumerate()
        {
            let url = clean(raw);
            if i < 10 {
                assert_eq!(url, "about:blank")
            }
            assert_eq!(clean(&url), url);
            let l = Lease {
                id: format!("L-{i}"),
                task: "task".into(),
                tier: "ephemeral".into(),
                label: None,
                work: None,
                target: format!("T{i}"),
                generation: 1,
                url,
                dirty: "clean".into(),
                state: "active".into(),
            };
            db.insert_lease(&l).await?;
            db.update_lease(&l, &l.url, "dirty").await?;
        }
        assert_eq!(
            clean("https://x/@user?email=a@b.com"),
            "https://x/%40user?email=a%40b.com"
        );
        Ok(())
    }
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
