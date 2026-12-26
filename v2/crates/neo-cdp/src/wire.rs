use super::*;
use futures_util::{SinkExt, StreamExt};
use std::collections::{BTreeMap, HashMap};
use tokio::sync::{mpsc, oneshot, watch};
use tokio_tungstenite::{
    connect_async_with_config,
    tungstenite::{Message, protocol::WebSocketConfig},
};
mod dialog;
mod dispatch;
mod downloads;
mod reset;
pub(crate) use reset::Reset;
mod draft;
mod history;
use dispatch::Dispatch;
pub(super) use dispatch::SessionState;
// The actor and the WebSocket writer race at the timeout boundary. Whichever
// claims or seals first determines whether this input can still reach CDP.
#[derive(Clone, Default)]
pub(super) struct Sent(Arc<std::sync::atomic::AtomicU8>);
impl Sent {
    const WRITING: u8 = 1;
    const SENT: u8 = 2;
    const SEALED: u8 = 4;

    fn claim(&self) -> bool {
        self.0
            .fetch_update(
                std::sync::atomic::Ordering::SeqCst,
                std::sync::atomic::Ordering::SeqCst,
                |s| (s & Self::SEALED == 0).then_some(s | Self::WRITING),
            )
            .is_ok()
    }
    pub(super) fn sent(&self) {
        let _ = self.0.fetch_update(
            std::sync::atomic::Ordering::SeqCst,
            std::sync::atomic::Ordering::SeqCst,
            |s| Some((s & Self::SEALED) | Self::SENT),
        );
    }
    pub(super) fn seal(&self) -> (bool, bool) {
        let s = self
            .0
            .fetch_or(Self::SEALED, std::sync::atomic::Ordering::SeqCst);
        (s & Self::SENT != 0, s & Self::WRITING != 0)
    }
}
#[cfg(test)]
#[test]
fn input_timeout_cannot_be_followed_by_late_dispatch() {
    let marker = Sent::default();
    assert_eq!(marker.seal(), (false, false));
    assert!(!marker.claim());
    let marker = Sent::default();
    assert!(marker.claim());
    assert_eq!(marker.seal(), (false, true));
    marker.sent();
    assert!(!marker.claim());
    let marker = Sent::default();
    assert!(marker.claim());
    marker.sent();
    assert!(marker.claim());
    marker.sent();
    assert_eq!(marker.seal(), (true, false));
    assert!(!marker.claim());
}
type Reply = oneshot::Sender<Result<Value>>;
#[derive(Default, Clone)]
pub struct Page {
    pub id: String,
    pub state: SessionState,
    pub opener_id: Option<String>,
    attach: Arc<Mutex<()>>,
    pub parents: Vec<crate::actions::frames::Parent>,
    pub downloads: Vec<Download>,
    pub focus: Arc<Mutex<()>>,
    pub pointer_session: Arc<Mutex<String>>,
    pub download_seq: u64,
    pub download_cursor: Arc<std::sync::atomic::AtomicU64>,
    pub sent: u64,
    pub submission: Arc<std::sync::Mutex<Option<Submission>>>,
    pub recent_requests: std::collections::VecDeque<(u64, String)>,
    pub cache: Arc<Mutex<BTreeMap<String, crate::snapshot::Baseline>>>,
    pub loader: String,
    pub session: String,
    pub url: String,
    // A newly created popup can be attached before Chromium publishes any
    // URL. The redacted display value cannot distinguish that from about:blank.
    pub url_published: bool,
    pub parent: String,
    pub kind: String,
    pub closing: Arc<std::sync::atomic::AtomicBool>,
    pub gate: Arc<tokio::sync::RwLock<()>>,
    pub dialog_pending: bool,
    pub dialog: u64,
    pub last_dialog: Value,
    pub blocked: Value,
    pub policy: dialog::Policy,
    pub popup_cursor: Arc<std::sync::atomic::AtomicU64>,
    pub navigation: u64,
    pub dispatch_us: u64,
    pub cancel_ms: f64,
    pub load: u64,
    pub dom_loaded: u64,
    pub committed: u64,
    pub restored: bool,
    pub dom_at_commit: u64,
    pub load_at_commit: u64,
    pub document: String,
    pub same_doc: u64,
    pub requests: BTreeMap<String, (u64, String, String, bool)>,
    // Completion cursor, safe URL, status, request cursor and originating frame.
    pub responses: Vec<(u64, String, u64, u64, String)>,
    pub chooser: u64,
    pub chosen_node: Option<u64>,
}
#[derive(Clone)]
pub struct Download {
    pub suggested_filename: String,
    pub owners: Vec<String>,
    pub seq: u64,
    pub guid: String,
    pub url: String,
    pub state: String,
    pub bytes: Option<u64>,
}
// Only the target actor can arm a submission. Never copy request headers or
// bodies into the twin. Transport retries below CDP require origin enforcement.
pub struct Submission {
    pub endpoint: String,
    pub key: String,
    pub allowed: bool,
}
impl Submission {
    fn permit(&mut self, r: &Value) -> bool {
        if self.allowed || r["url"] != self.endpoint || r["method"] != "POST" {
            return false;
        }
        let Some(headers) = r["headers"].as_object() else {
            return false;
        };
        let mut keys = headers
            .iter()
            .filter(|(k, _)| k.eq_ignore_ascii_case("Idempotency-Key"));
        self.allowed = keys.next().is_some_and(|(_, v)| v == &self.key) && keys.next().is_none();
        self.allowed
    }
}
pub type Tree = BTreeMap<String, Page>;
#[derive(Clone)]
pub struct Link {
    #[cfg(all(test, feature = "lifecycle-fixture"))]
    pub silence: Arc<std::sync::atomic::AtomicBool>,
    tx: mpsc::Sender<(Value, Reply, Option<Sent>)>,
    pub tree: watch::Receiver<Tree>,
    pub state: watch::Sender<Tree>,
    pub destroyed: watch::Receiver<u64>,
    history: watch::Sender<history::History>,
    pub lost: watch::Receiver<bool>,
}
impl Link {
    pub async fn connect(socket: &str) -> Result<Self> {
        Self::with_keepalive(socket, Duration::from_secs(15), Duration::from_secs(10)).await
    }
    async fn with_keepalive(socket: &str, period: Duration, grace: Duration) -> Result<Self> {
        Self::open(socket, period, grace, false).await
    }
    pub(super) async fn bulk(socket: &str) -> Result<Self> {
        Self::open(
            socket,
            Duration::from_secs(15),
            Duration::from_secs(10),
            true,
        )
        .await
    }
    async fn open(socket: &str, period: Duration, grace: Duration, bulk: bool) -> Result<Self> {
        let (ws, _) = timeout(
            Duration::from_secs(2),
            connect_async_with_config(
                socket,
                Some(
                    WebSocketConfig::default()
                        .max_frame_size(Some(96 << 20))
                        .max_message_size(Some(96 << 20)),
                ),
                false,
            ),
        )
        .await??;
        let (mut sink, mut source) = ws.split();
        let (tx, mut rx) = mpsc::channel::<(Value, Reply, Option<Sent>)>(256);
        let (state, tree) = watch::channel(Tree::new());
        let (dead, lost) = watch::channel(false);
        let (notify, destroyed) = watch::channel(0u64);
        #[cfg(all(test, feature = "lifecycle-fixture"))]
        let silence = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let link = Self {
            #[cfg(all(test, feature = "lifecycle-fixture"))]
            silence: silence.clone(),
            tx,
            tree,
            state: state.clone(),
            lost,
            destroyed,
            history: watch::channel(history::History::default()).0,
        };
        let history = link.history.clone();
        let weak = link.tx.downgrade();
        let init_tree = link.tree.clone();
        let init_lost = link.lost.clone();
        let init_destroyed = link.destroyed.clone();
        tokio::spawn(async move {
            let mut out = Dispatch::default();
            let mut downloads = downloads::Downloads::default();
            let mut next_ping = tokio::time::Instant::now() + period;
            let mut deadline = None;
            loop {
                let mut marker = None;
                tokio::select! {
                  _=tokio::time::sleep_until(deadline.unwrap_or(next_ping))=>{
                     if deadline.is_some(){eprintln!("CDP keepalive expired");break}
                     let now=tokio::time::Instant::now();
                     next_ping=now+period;
                     deadline=Some(now+grace);
                     if !matches!(timeout(grace,sink.send(Message::Ping(Default::default()))).await,Ok(Ok(()))){break}
                     continue;
                  }
                  req=rx.recv()=>{
                     let Some((mut v,send,mark))=req else{break};
                     if v["method"]=="Neo.skipSavedDraft" {
                        if send.is_closed(){continue}
                        let sid=v["sessionId"].as_str().unwrap_or_default();
                        let args=&v["params"];
                        // Recheck and consume on the event loop, immediately before writing.
                        if !state.send_if_modified(|t|t.get_mut(args["target"].as_str().unwrap_or_default())
                            .is_some_and(|p|p.reserve_dismissal(sid,args))){
                            let _=send.send(Err(anyhow::anyhow!("DIALOG_MISMATCH")));
                            continue;
                        }
                        v=json!({"sessionId":sid,"method":"Page.handleJavaScriptDialog","params":{"accept":false}});
                     }
                     if let Some(flag)=&mark && (send.is_closed() || !flag.claim()){continue}
                     marker=mark;
                     out.enqueue(v,Some(send));
                  }
                  data=source.next()=>{

                     let msg=match data{
                        Some(Ok(msg))=>msg,
                        None=>{eprintln!("CDP input ended");break},
                        Some(Err(e))=>{
                          use tokio_tungstenite::tungstenite::Error;
                          match e{
                            Error::Io(v)=>eprintln!("CDP socket {:?}",v.kind()),
                            Error::Capacity(v)=>eprintln!("CDP capacity {v}"),
                            Error::Protocol(v)=>eprintln!("CDP protocol {v}"),
                            _=>eprintln!("CDP input failed"),
                          }
                          break
                        }
                     };
                     if msg.is_close(){eprintln!("CDP peer closed");break}
                     #[cfg(all(test,feature="lifecycle-fixture"))]
                     if silence.load(std::sync::atomic::Ordering::SeqCst){continue}
                     deadline=None;
                     if !msg.is_text(){continue}
                     let Ok(v)=serde_json::from_slice::<Value>(&msg.into_data())else{eprintln!("CDP invalid frame");break};
                     if let Some(id)=v["id"].as_u64(){
                        if let Some((sid,start,dispatch_us))=out.dialogs.remove(&id){
                          state.send_modify(|t|if let Some(p)=t.values_mut().find(|p|p.session==sid){
                              p.ack_dialog(v.get("error").is_none());p.dispatch_us=dispatch_us;p.cancel_ms=if v.get("error").is_none(){start.elapsed().as_secs_f64()*1000.0}else{-1.0};

                          })
                        }
                        out.resolve(id,v);
                        continue;
                     }
                     // The control connection alone owns auto-attach, dialogs and target state.
                     if bulk { continue; }
                     let sid=v["sessionId"].as_str().unwrap_or_default();
                     let data=&v["params"];let info=&data["targetInfo"];
                     let method=v["method"].as_str().unwrap_or_default();
                     match method{
                       "Target.attachedToTarget"|"Target.targetCreated"|"Target.targetInfoChanged"=>{
                         let Some(id)=info["targetId"].as_str()else{continue};
                         let kind=info["type"].as_str().unwrap_or_default();
                         if !matches!(kind,"page"|"iframe"){continue}
                         let attached=data["sessionId"].as_str().filter(|_| method=="Target.attachedToTarget");
                         state.send_modify(|t|{
                             if let Some(parent)=info["openerFrameId"].as_str().or_else(||info["openerId"].as_str()){
                                 downloads.parent(id,parent);
                             } else if kind=="iframe" && !sid.is_empty() && let Some(owner)=t.values().find(|p|p.session==sid){
                                 downloads.parent(id,&owner.id);
                             }
                             let p=t.entry(id.to_owned()).or_default();
                             p.id=id.into();p.kind=kind.to_owned();
                             if let Some(o)=info["openerId"].as_str(){
                                if p.opener_id.is_none()&&kind=="page"&&method!="Target.targetInfoChanged"{
                                  history.send_modify(|h|h.record(id,Some(o),&clean(info["url"].as_str().unwrap_or_default())));
                                }
                                p.opener_id=Some(o.into());
                             }
                             let url = info["url"].as_str().unwrap_or_default();
                             p.url_published = !url.is_empty();
                             p.url = clean(url);
                             if let Some(s)=attached {
                                if p.session!=s{
                                    if !p.session.is_empty(){eprintln!("CDP session replaced kind={kind}");}
                                    out.fail(&p.session,"SESSION_DETACHED");
                                }
                                p.session=s.to_owned();p.parent=sid.to_owned();p.dialog_pending=false;
                                p.state=SessionState::Initializing;
                             }
                         });
                         if let Some(s)=attached && let Some(tx)=weak.upgrade(){
                            Self{#[cfg(all(test,feature="lifecycle-fixture"))] silence:silence.clone(),tx,history:history.clone(),tree:init_tree.clone(),state:state.clone(),lost:init_lost.clone(),destroyed:init_destroyed.clone()}.initialize(id.into(),s.into());
                         }
                       }
                       "Page.navigatedWithinDocument"=>state.send_modify(|t|{
                           if let Some(p)=data["frameId"].as_str().and_then(|id|t.get_mut(id)) && p.session==sid {
                               p.same_doc=p.same_doc.saturating_add(1);
                               p.url=clean(data["url"].as_str().unwrap_or_default());
                           }
                       }),
                       "Target.targetDestroyed"=>{
                         if let Some(id)=data["targetId"].as_str(){
                          state.send_modify(|t|{
                            if let Some(p)=t.remove(id){out.fail(&p.session,"TARGET_CLOSED")}
                          });
                          downloads.retire(id);
                          history.send_modify(|h|h.record(id,None,""));notify.send_modify(|n|*n=n.wrapping_add(1));
                         }
                       }
                       "Inspector.targetCrashed"|"Target.targetCrashed"|"Target.detachedFromTarget"=>{
                         let detach=method=="Target.detachedFromTarget";
                         let key=if detach {data["sessionId"].as_str().unwrap_or_default()}else{sid};
                         state.send_modify(|t|{
                            for p in t.values_mut(){
                               if if method=="Target.targetCrashed" { data["targetId"]!=p.id }else{key.is_empty()||p.session!=key}{continue}
                               if detach {
                                  out.fail(&p.session,"SESSION_DETACHED");
                                  p.session.clear();
                                  if p.state!=SessionState::Crashed {p.state=SessionState::Detached;}
                               }else{
                                  p.state=SessionState::Crashed;
                                  out.fail(&p.session,"TARGET_CRASHED");
                               }
                            }
                         });
                       }
                       "Fetch.requestPaused"=>{
                          let allow=state.borrow().values().find(|p|p.session==sid)
                              .and_then(|p|p.submission.lock().ok().map(|mut slot|
                                  slot.as_mut().is_some_and(|guard|guard.permit(&data["request"]))))
                              .unwrap_or(false);
                          let mut params=json!({"requestId":data["requestId"]});
                          if !allow { params["errorReason"]=json!("BlockedByClient"); }
                          out.enqueue(json!({"sessionId":sid,"method":if allow {"Fetch.continueRequest"} else {"Fetch.failRequest"},"params":params}),None);
                       }
                       "Browser.downloadWillBegin"=>state.send_modify(|t|downloads.begin(t,data)),
                       "Browser.downloadProgress"=>state.send_modify(|t|downloads.progress(t,data)),
                       "Page.javascriptDialogOpening"=>{
                          let mut accept=None;
                          state.send_modify(|t|if let Some(p)=t.values_mut().find(|v|v.session==sid){
                              accept=p.open_dialog(data);
                              if accept.is_none(){p.identify_draft(data);}
                          });
                          if let Some(accept)=accept{
                             out.enqueue(json!({"sessionId":sid,"method":"Page.handleJavaScriptDialog","params":{"accept":accept}}),None);
                          }
                       }
                       "Page.javascriptDialogClosed"=>state.send_modify(|t|{
                           if !sid.is_empty() && let Some(p)=t.values_mut().find(|v|v.session==sid){
                              if p.last_dialog["handled"]=="dismissal_sent" {
                                  p.last_dialog["handled"]=json!(if data["result"]==false{"dismissed"}else{"unknown"});
                              }
                              p.dialog_closed();
                           }
                       }),
                       "Page.frameAttached"=>{if let (Some(id),Some(parent))=(data["frameId"].as_str(),data["parentFrameId"].as_str()){downloads.parent(id,parent);}}
                       "Page.frameDetached"=>{if let Some(id)=data["frameId"].as_str(){downloads.retire(id);}}
                       "Page.frameStartedNavigating"|"Page.frameNavigated"=>state.send_modify(|t|{
                           if let (Some(id),Some(parent))=(data["frame"]["id"].as_str(),data["frame"]["parentId"].as_str()){downloads.parent(id,parent);}
                           if let Some(p)=t.values_mut().find(|v|v.session==sid)&&(data["frameId"]==p.id||data["frame"]["id"]==p.id){p.navigation+=1;
                             if method=="Page.frameNavigated" {
                                 p.committed+=1;
                                 p.restored=data["type"]=="BackForwardCacheRestore";
                                 p.dom_at_commit=p.dom_loaded;
                                 p.load_at_commit=p.load;
                                 p.document=data["frame"]["loaderId"].as_str().unwrap_or_default().into();
                             }
                           }
                       }),
                       "Page.lifecycleEvent"|"Page.domContentEventFired"|"Page.loadEventFired"|"Page.fileChooserOpened"|"Network.responseReceived"|"Network.requestWillBeSent"|"Network.loadingFailed"=>state.send_modify(|t|{
                         if let Some(p)=t.values_mut().find(|p|p.session==sid){
                             match method{
                               "Page.domContentEventFired"=>p.dom_loaded+=1,
                               "Page.lifecycleEvent" if data["frameId"]==p.id && data["name"]=="load"=>p.loader=data["loaderId"].as_str().unwrap_or_default().into(),
                               "Page.loadEventFired"=>p.load+=1,
                               "Page.fileChooserOpened"=>{p.chooser+=1;p.chosen_node=data["backendNodeId"].as_u64();},
                               "Network.requestWillBeSent"=>{
                                  p.sent=p.sent.saturating_add(1);
                                  if p.recent_requests.len()==64{p.recent_requests.pop_front();}
                                  p.recent_requests.push_back((p.sent,clean(data["request"]["url"].as_str().unwrap_or_default())));
                                  if data["type"]=="Preflight"{return}
                                  if p.requests.len()>=128{p.requests.pop_first();}
                                  let frame=data["frameId"].as_str().unwrap_or_default().to_owned();
                                  let url=clean(data["request"]["url"].as_str().unwrap_or_default());
                                  let api=matches!(data["type"].as_str(),Some("Fetch"|"XHR"));
                                  p.requests.insert(data["requestId"].as_str().unwrap_or_default().to_owned(),(p.sent,frame,url,api));
                               }
                               "Network.loadingFailed"=>{
                                  if let Some((seq,frame,url,true))=p.requests.remove(data["requestId"].as_str().unwrap_or_default()){
                                     let index=p.responses.last().map_or(1,|r|r.0+1);
                                     p.responses.push((index,url,0,seq,frame));
                                     if p.responses.len()>64{p.responses.remove(0);}
                                  }
                               }
                               "Network.responseReceived"=>{
                                  let (seq,frame,_,_)=p.requests.remove(data["requestId"].as_str().unwrap_or_default()).unwrap_or_default();
                                  let index=p.responses.last().map_or(1,|r|r.0+1);
                                  p.responses.push((index,clean(data["response"]["url"].as_str().unwrap_or_default()),data["response"]["status"].as_f64().unwrap_or_default() as u64,seq,frame));
                                  if p.responses.len()>64{p.responses.remove(0);}
                               }
                               _=>{}
                             }
                         }
                       }),
                       _=>{}
                     }
                  }
                }
                for v in std::mem::take(&mut out.batch) {
                    let seq = v["id"].as_u64().unwrap_or_default();
                    if !matches!(
                        tokio::time::timeout_at(
                            deadline.unwrap_or(next_ping + grace),
                            sink.send(Message::Text(v.to_string().into()))
                        )
                        .await,
                        Ok(Ok(()))
                    ) {
                        dead.send_replace(true);
                        return;
                    }
                    if let Some(flag) = marker.take() {
                        flag.sent();
                    }
                    if let Some((_, start, sent)) = out.dialogs.get_mut(&seq) {
                        *sent = start.elapsed().as_micros() as u64;
                    }
                }
            }
            dead.send_replace(true);
            let _ = sink.close().await;
        });
        Ok(link)
    }
    pub async fn send(&self, sid: &str, method: &str, args: Value) -> Result<Value> {
        let seconds = match method {
            "Page.navigate"
            | "Page.reload"
            | "Page.close"
            | "Page.captureScreenshot"
            | "Page.printToPDF"
            | "DOM.setFileInputFiles" => 20,
            _ => 4,
        };
        self.timed(sid, method, args, seconds).await
    }
    pub async fn timed(&self, sid: &str, method: &str, args: Value, seconds: u64) -> Result<Value> {
        self.tracked(sid, method, args, seconds, None).await
    }
    pub(super) async fn tracked(
        &self,
        sid: &str,
        method: &str,
        args: Value,
        seconds: u64,
        mark: Option<Sent>,
    ) -> Result<Value> {
        let (tx, rx) = oneshot::channel();
        let mut v = json!({"method":method,"params":args});
        if !sid.is_empty() {
            v["sessionId"] = json!(sid)
        }
        timeout(Duration::from_secs(seconds), async {
            self.tx
                .send((v, tx, mark))
                .await
                .map_err(|_| anyhow::anyhow!("DISCONNECTED"))?;
            rx.await.context("SESSION_DETACHED")?
        })
        .await
        .context("CDP_TIMEOUT")?
    }
    pub async fn wait<T>(&self, ms: u64, mut f: impl FnMut(&Tree) -> Option<T>) -> Result<T> {
        let mut state = self.tree.clone();
        let mut lost = self.lost.clone();
        timeout(Duration::from_millis(ms), async {
            loop {
                if let Some(t) = f(&state.borrow_and_update()) {
                    return anyhow::Ok(t);
                }
                if *lost.borrow() {
                    bail!("SESSION_DETACHED")
                }
                tokio::select! {
                    v=state.changed()=>v?,
                    _=lost.changed()=>bail!("SESSION_DETACHED")
                }
            }
        })
        .await?
    }
    // In-memory observers have no CDP request ID. Bind them to the same
    // session as the caller, so a replacement cannot satisfy an old observer.
    pub(super) async fn wait_session<T>(
        &self,
        p: &Page,
        ms: u64,
        mut f: impl FnMut(&Tree) -> Option<T>,
    ) -> Result<T> {
        self.wait(ms, |tree| {
            let why = match tree.get(&p.id) {
                None => Some("TARGET_CLOSED"),
                Some(q) if q.state == SessionState::Crashed => Some("TARGET_CRASHED"),
                Some(q) if q.session != p.session || q.state == SessionState::Detached => {
                    Some("SESSION_DETACHED")
                }
                _ => None,
            };
            match why {
                Some(code) => Some(Err(anyhow::anyhow!(code))),
                None => f(tree).map(Ok),
            }
        })
        .await?
    }
    fn initialize(&self, id: String, sid: String) {
        let link = self.clone();
        tokio::spawn(async move {
            // Dispatch together: Chromium may hold domain ACKs until startup is released.
            let init = tokio::try_join!(
                link.send(&sid, "Page.enable", json!({})),
                link.send(&sid, "Target.setAutoAttach", auto()),
                link.send(
                    &sid,
                    "Network.enable",
                    json!({"maxTotalBufferSize":0,"maxResourceBufferSize":0,"maxPostDataSize":0})
                ),
                link.send(&sid, "Inspector.enable", json!({})),
                link.send(&sid, "Runtime.runIfWaitingForDebugger", json!({}))
            );
            link.state.send_modify(|tree| {
                if let Some(p) = tree.get_mut(&id)
                    && p.session == sid
                    && p.state == SessionState::Initializing
                {
                    p.state = if init.is_ok() {
                        SessionState::Ready
                    } else {
                        SessionState::Detached
                    };
                }
            });
        });
    }
    pub(super) async fn reload_crashed(&self, p: &Page, dom: bool) -> Result<Page> {
        let _lock = p.attach.lock().await;
        let id = &p.id;
        let current = self
            .tree
            .borrow()
            .get(id)
            .cloned()
            .context("TARGET_CLOSED")?;
        ensure!(current.state == SessionState::Crashed, "SESSION_DETACHED");
        // Reattaching to a dead renderer can replay its crash notification and
        // abort the reload itself. Use the surviving browser-side agent first.
        // Never replay a reload on a lost ACK. Require a new document load.
        let sid = if current.session.is_empty() {
            let v = self
                .send(
                    "",
                    "Target.attachToTarget",
                    json!({"targetId":id,"flatten":true}),
                )
                .await?;
            let attached = req(&v, "sessionId")?.to_owned();
            self.send(&attached, "Page.enable", json!({})).await?;
            attached
        } else {
            current.session.clone()
        };
        let sent = self.send(&sid, "Page.reload", json!({})).await;
        if let Err(e) = sent
            && e.to_string() != "TARGET_CRASHED"
        {
            return Err(e);
        }
        self.wait(8000, |t| match t.get(id) {
            None => Some(Err(anyhow::anyhow!("TARGET_CLOSED"))),
            Some(q) if q.session != sid => Some(Err(anyhow::anyhow!("SESSION_DETACHED"))),
            Some(q)
                if (if dom {
                    q.dom_loaded > current.dom_loaded
                } else {
                    q.load > current.load
                }) =>
            {
                Some(Ok(()))
            }
            _ => None,
        })
        .await
        .context("RELOAD_UNCONFIRMED")??;
        self.send("", "Target.detachFromTarget", json!({"sessionId":sid}))
            .await?;
        self.wait(1000, |tree| {
            tree.get(id).is_none_or(|q| q.session != sid).then_some(())
        })
        .await?;
        self.state.send_modify(|t| {
            if let Some(q) = t.get_mut(id)
                && q.session.is_empty()
                && q.state == SessionState::Crashed
            {
                q.state = SessionState::Detached;
            }
        });
        drop(_lock);
        self.ready(id).await
    }
    pub async fn ready(&self, id: &str) -> Result<Page> {
        let first = self
            .tree
            .borrow()
            .get(id)
            .cloned()
            .context("TARGET_CLOSED")?;
        if first.state == SessionState::Ready {
            return Ok(first);
        }
        let _lock = first.attach.lock().await;
        let mut attempts = 0;
        loop {
            let p = self
                .tree
                .borrow()
                .get(id)
                .cloned()
                .context("TARGET_CLOSED")?;
            match p.state {
                SessionState::Ready => return Ok(p),
                SessionState::Crashed => bail!("TARGET_CRASHED"),
                SessionState::Closing => bail!("TARGET_CLOSED"),
                SessionState::Initializing => {
                    self.wait(4700, |t| {
                        t.get(id)
                            .is_none_or(|v| v.state != SessionState::Initializing)
                            .then_some(())
                    })
                    .await
                    .context("ATTACH_TIMEOUT")?;
                }
                SessionState::Detached => {
                    ensure!(
                        attempts < 2 && !p.closing.load(std::sync::atomic::Ordering::SeqCst),
                        "SESSION_DETACHED"
                    );
                    attempts += 1;
                    sleep(Duration::from_millis(20 * attempts)).await;
                    if !self
                        .tree
                        .borrow()
                        .get(id)
                        .is_some_and(|v| v.state == SessionState::Detached)
                    {
                        continue;
                    }
                    let reply = self
                        .send(
                            "",
                            "Target.attachToTarget",
                            json!({"targetId":id,"flatten":true}),
                        )
                        .await;
                    if let Err(e) = reply {
                        if attempts == 2 || e.to_string() == "TARGET_CLOSED" {
                            return Err(e);
                        }
                    } else {
                        let _ = self
                            .wait(400, |t| {
                                t.get(id)
                                    .is_none_or(|v| v.state != SessionState::Detached)
                                    .then_some(())
                            })
                            .await;
                    }
                }
            }
        }
    }
    pub async fn watch_targets(&self) -> Result<()> {
        self.send("", "Target.setDiscoverTargets", json!({"discover":true}))
            .await?;
        self.send("", "Target.setAutoAttach", auto()).await?;
        Ok(())
    }
}
fn auto() -> Value {
    json!({"autoAttach":true,"waitForDebuggerOnStart":false,"flatten":true})
}

#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn popup_chain_and_idle_sync() -> Result<()> {
        let db = Arc::new(Mutex::new(
            Store::open(std::path::Path::new(":memory:")).await?,
        ));
        let g = db.lock().await.browser_generation("fixture").await?;
        let root = Lease {
            id: Uuid::new_v4().simple().to_string(),
            task: Uuid::new_v4().to_string(),
            target: "parent".into(),
            generation: g,
            url: "about:blank".into(),
            tier: "durable".into(),
            dirty: "dirty".into(),
            state: "active".into(),
            label: Some("parent".into()),
            work: Some("editor".into()),
        };
        db.lock().await.insert_lease(&root).await?;
        let mut pages = Tree::new();
        for (id, opener) in [
            ("parent", None),
            ("child", Some("parent")),
            ("a", Some("child")),
            ("stranger", None),
            ("b", Some("stranger")),
        ] {
            pages.insert(
                id.into(),
                Page {
                    id: id.into(),
                    kind: "page".into(),
                    opener_id: opener.map(String::from),
                    url: "https://example.invalid/report?token=test#fragment".into(),
                    ..Default::default()
                },
            );
        }
        let (state, tree) = watch::channel(pages);
        let live = Live {
            endpoint: None,
            link: Link {
                #[cfg(feature = "lifecycle-fixture")]
                silence: Default::default(),
                tx: mpsc::channel(1).0,
                state,
                tree,
                lost: watch::channel(false).1,
                destroyed: watch::channel(0).1,
                history: watch::channel(history::History::default()).0,
            },
            pid: 0,
            g,
            downloads: Default::default(),
            download_scope: Default::default(),
            _download_dir: None,
            parking: Mutex::new(()),
            first_window: Mutex::new(()),
            released: watch::channel(Default::default()).0,
            adopting: Mutex::new(()),
            closing_ids: watch::channel(Default::default()).0,
            leases: watch::channel(BTreeMap::from([(root.id.clone(), root.clone())])).0,
        };
        tokio::try_join!(live.sync_children(&db), live.sync_children(&db))?;
        let rows = db.lock().await.live_leases(g).await?;
        assert_eq!(rows.len(), 3);
        for id in ["a", "child"] {
            let l = rows
                .iter()
                .find(|l| l.target == id)
                .context("child missing")?;
            assert_eq!(l.task, root.task);
            assert_eq!(l.url, "https://example.invalid/report");
            assert!(
                l.work.is_none()
                    && l.label.is_none()
                    && l.tier == "ephemeral"
                    && l.dirty == "clean"
            );
        }
        {
            // A quiescent tree must make progress with both mutexes held.
            let _db = db.lock().await;
            let _guard = live.adopting.lock().await;
            timeout(Duration::from_secs(1), live.sync_children(&db)).await??;
            let start = Instant::now();
            for _ in 0..10000 {
                live.sync_children(&db).await?;
            }
            eprintln!("IDLE_SYNC_NS {}", start.elapsed().as_nanos() / 10000);
        }
        live.closing_ids.send_modify(|m| {
            m.insert(root.id.clone());
        });
        live.link.state.send_modify(|t| {
            t.clear();
        });
        live.sync_children(&db).await?;
        assert_eq!(db.lock().await.live_leases(g).await?, vec![root]);
        live.closing_ids.send_modify(|m| m.clear());
        live.sync_children(&db).await?;
        assert!(db.lock().await.live_leases(g).await?.is_empty());
        Ok(())
    }
    #[tokio::test]
    async fn initialization_requires_every_ack() -> Result<()> {
        for page in [true, false] {
            let (tx, mut rx) = mpsc::channel(10);
            let page_info = Page {
                id: "id".into(),
                session: "original".into(),
                state: SessionState::Initializing,
                ..Default::default()
            };
            let (state, tree) = watch::channel(BTreeMap::from([("id".to_owned(), page_info)]));
            let (_dead, lost) = watch::channel(false);
            let link = Link {
                #[cfg(feature = "lifecycle-fixture")]
                silence: Default::default(),
                tx,
                state,
                tree,
                lost,
                destroyed: watch::channel(0).1,
                history: watch::channel(history::History::default()).0,
            };
            link.initialize("id".into(), "original".into());
            let mut acks = BTreeMap::new();
            for _ in 0..5 {
                let (v, reply, _) = timeout(Duration::from_secs(1), rx.recv())
                    .await?
                    .context("missing command")?;
                assert_eq!(v["sessionId"], "original");
                if v["method"] == "Network.enable" {
                    assert_eq!(
                        v["params"],
                        json!({"maxTotalBufferSize":0,"maxResourceBufferSize":0,"maxPostDataSize":0})
                    );
                }
                acks.insert(req(&v, "method")?.to_string(), reply);
            }
            assert!(acks.contains_key("Network.enable"));
            for key in ["Page.enable", "Inspector.enable", "Target.setAutoAttach"] {
                assert!(acks.contains_key(key));
            }
            let last = acks
                .remove("Runtime.runIfWaitingForDebugger")
                .context("missing resume")?;
            for reply in acks.into_values() {
                assert!(reply.send(Ok(json!({}))).is_ok())
            }
            tokio::task::yield_now().await;
            assert_eq!(link.tree.borrow()["id"].state, SessionState::Initializing);
            if !page {
                link.state.send_modify(|t| {
                    if let Some(p) = t.get_mut("id") {
                        p.state = SessionState::Crashed
                    }
                });
            }
            assert!(last.send(Ok(json!({}))).is_ok());
            tokio::task::yield_now().await;
            if page {
                assert_eq!(link.ready("id").await?.state, SessionState::Ready)
            } else {
                assert_eq!(link.tree.borrow()["id"].state, SessionState::Crashed)
            }
        }
        Ok(())
    }
}

#[cfg(test)]
#[tokio::test]
async fn keepalive_detects_silence() -> Result<()> {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
    let url = format!("ws://{}", listener.local_addr()?);
    let (mut link, mut server) = tokio::try_join!(
        Link::with_keepalive(&url, Duration::from_millis(120), Duration::from_millis(90)),
        async { anyhow::Ok(tokio_tungstenite::accept_async(listener.accept().await?.0).await?) }
    )?;
    for _ in 0..2 {
        let msg = timeout(Duration::from_secs(2), server.next())
            .await?
            .context("closed")??;
        ensure!(msg.is_ping(), "ping expected");
        server.flush().await?;
    }
    // Leave the socket open but never read or acknowledge the next ping.
    let start = Instant::now();
    timeout(Duration::from_secs(2), link.lost.wait_for(|dead| *dead)).await??;
    ensure!(
        start.elapsed() >= Duration::from_millis(150),
        "early disconnect"
    );
    Ok(())
}
