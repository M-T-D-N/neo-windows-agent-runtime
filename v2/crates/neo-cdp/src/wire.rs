use super::*;
use futures_util::{SinkExt, StreamExt};
use std::collections::{BTreeMap, HashMap};
use tokio::sync::{mpsc, oneshot, watch};
use tokio_tungstenite::{connect_async, tungstenite::Message};
type Reply = oneshot::Sender<Result<Value>>;
#[derive(Default, Clone)]
pub struct Page {
    pub id: String,
    pub downloads: Vec<Download>,
    pub download_seq: u64,
    pub sent: u64,
    pub submission: Arc<std::sync::Mutex<Option<Submission>>>,
    pub recent_requests: std::collections::VecDeque<(u64, String)>,
    pub cache: Arc<Mutex<BTreeMap<String, crate::snapshot::Baseline>>>,
    pub loader: String,
    pub session: String,
    pub url: String,
    pub parent: String,
    pub kind: String,
    pub closing: Arc<std::sync::atomic::AtomicBool>,
    pub gate: Arc<tokio::sync::RwLock<()>>,
    pub dialog_pending: bool,
    pub dialog: u64,
    pub dispatch_us: u64,
    pub cancel_ms: f64,
    pub load: u64,
    pub requests: BTreeMap<String, String>,
    pub responses: Vec<(u64, String, u64)>,
    pub chooser: u64,
    pub chosen_node: Option<u64>,
}
#[derive(Clone)]
pub struct Download {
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
    tx: mpsc::Sender<(Value, Reply)>,
    pub tree: watch::Receiver<Tree>,
    pub lost: watch::Receiver<bool>,
}
impl Link {
    pub async fn connect(socket: &str) -> Result<Self> {
        let (ws, _) = timeout(Duration::from_secs(2), connect_async(socket)).await??;
        let (mut sink, mut source) = ws.split();
        let (tx, mut rx) = mpsc::channel::<(Value, Reply)>(256);
        let (state, tree) = watch::channel(Tree::new());
        let (dead, lost) = watch::channel(false);
        tokio::spawn(async move {
            let mut pending = HashMap::<u64, Reply>::new();
            let mut dialogs = HashMap::<u64, (String, Instant, u64)>::new();
            let mut seq = 0u64;
            loop {
                let mut queue = vec![];
                tokio::select! {
                  req=rx.recv()=>{
                     let Some((v,send))=req else{break};
                     pending.retain(|_,s| !s.is_closed());
                     pending.insert(seq+1,send);queue.push(v);
                  }
                  data=source.next()=>{
                     let received=Instant::now();
                     let Some(Ok(msg))=data else{break};
                     if msg.is_close(){break}
                     if !msg.is_text(){continue}
                     let Ok(v)=serde_json::from_slice::<Value>(&msg.into_data())else{break};
                     if let Some(id)=v["id"].as_u64(){
                        if let Some((sid,start,dispatch_us))=dialogs.remove(&id){
                          state.send_modify(|t|if let Some(p)=t.values_mut().find(|p|p.session==sid){
                              p.dialog_pending=v.get("error").is_some();p.dispatch_us=dispatch_us;p.cancel_ms=if v.get("error").is_none(){start.elapsed().as_secs_f64()*1000.0}else{-1.0};
                              p.dialog+=1;
                          })
                        }
                        if let Some(send)=pending.remove(&id){
                           let _=send.send(if v.get("error").is_some(){Err(anyhow::anyhow!("CDP_REJECTED"))}else{Ok(v["result"].clone())});
                        }
                        continue;
                     }
                     let sid=v["sessionId"].as_str().unwrap_or_default();
                     let data=&v["params"];let info=&data["targetInfo"];
                     let method=v["method"].as_str().unwrap_or_default();
                     match method{
                       "Target.attachedToTarget"|"Target.targetCreated"|"Target.targetInfoChanged"=>{
                         let Some(id)=info["targetId"].as_str()else{continue};
                         let kind=info["type"].as_str().unwrap_or_default();
                         if !matches!(kind,"page"|"iframe"){continue}
                         state.send_modify(|t|{
                             let p=t.entry(id.to_owned()).or_default();
                             p.id=id.into();p.kind=kind.to_owned();
                             p.url=clean(info["url"].as_str().unwrap_or_default());
                             if let Some(s)=data["sessionId"].as_str(){
                                p.session=s.to_owned();p.parent=sid.to_owned();
                                queue.extend([json!({"sessionId":s,"method":"Page.enable"}),json!({"sessionId":s,"method":"Network.enable"}),json!({"sessionId":s,"method":"Target.setAutoAttach","params":auto()})]);
                             }
                         });
                       }
                       "Target.targetDestroyed"=>state.send_modify(|t|{t.remove(data["targetId"].as_str().unwrap_or_default());}),
                       "Target.detachedFromTarget"=>state.send_modify(|t|{for p in t.values_mut(){if p.session==data["sessionId"]{p.session.clear()}}}),
                       "Fetch.requestPaused"=>{
                          let allow=state.borrow().values().find(|p|p.session==sid)
                              .and_then(|p|p.submission.lock().ok().map(|mut slot|
                                  slot.as_mut().is_some_and(|guard|guard.permit(&data["request"]))))
                              .unwrap_or(false);
                          let mut params=json!({"requestId":data["requestId"]});
                          if !allow { params["errorReason"]=json!("BlockedByClient"); }
                          queue.push(json!({"sessionId":sid,"method":if allow {"Fetch.continueRequest"} else {"Fetch.failRequest"},"params":params}));
                       }
                       "Browser.downloadWillBegin"=>state.send_modify(|t|{
                          if let Some(p)=t.get_mut(data["frameId"].as_str().unwrap_or_default())&&let Some(id)=data["guid"].as_str(){
                              p.download_seq=p.download_seq.saturating_add(1);
                              p.downloads.push(Download{seq:p.download_seq,guid:id.into(),url:clean(data["url"].as_str().unwrap_or_default()),state:"started".into(),bytes:None});
                              if p.downloads.len()>32{p.downloads.remove(0);}
                          }
                       }),
                       "Browser.downloadProgress"=>state.send_modify(|t|{
                          for p in t.values_mut(){
                            if let Some(d)=p.downloads.iter_mut().find(|d|d.guid==data["guid"]){
                              d.state=data["state"].as_str().unwrap_or_default().into();d.bytes=data["receivedBytes"].as_f64().map(|v|v as u64);break
                            }
                          }
                       }),
                       "Page.javascriptDialogOpening"=>{
                          state.send_modify(|t|if let Some(p)=t.values_mut().find(|v|v.session==sid){p.dialog_pending=true;});
                          dialogs.insert(seq+1,(sid.into(),received,0));
                          queue.push(json!({"sessionId":sid,"method":"Page.handleJavaScriptDialog","params":{"accept":false}}));
                       }
                       "Page.lifecycleEvent"|"Page.loadEventFired"|"Page.fileChooserOpened"|"Network.responseReceived"|"Network.requestWillBeSent"|"Network.loadingFailed"=>state.send_modify(|t|{
                         if let Some(p)=t.values_mut().find(|p|p.session==sid){
                             match method{
                               "Page.lifecycleEvent" if data["name"]=="load"=>p.loader=data["loaderId"].as_str().unwrap_or_default().into(),
                               "Page.loadEventFired"=>p.load+=1,
                               "Page.fileChooserOpened"=>{p.chooser+=1;p.chosen_node=data["backendNodeId"].as_u64();},
                               "Network.requestWillBeSent"=>{
                                  p.sent=p.sent.saturating_add(1);
                                  if p.recent_requests.len()==64{p.recent_requests.pop_front();}
                                  p.recent_requests.push_back((p.sent,clean(data["request"]["url"].as_str().unwrap_or_default())));
                                  if !matches!(data["type"].as_str(),Some("Fetch"|"XHR")){return}
                                  if p.requests.len()>=128{p.requests.pop_first();}
                                  p.requests.insert(data["requestId"].as_str().unwrap_or_default().to_owned(),clean(data["request"]["url"].as_str().unwrap_or_default()));
                               }
                               "Network.loadingFailed"=>{
                                  if let Some(url)=p.requests.remove(data["requestId"].as_str().unwrap_or_default()){
                                     let index=p.responses.last().map_or(1,|r|r.0+1);
                                     p.responses.push((index,url,0));
                                     if p.responses.len()>64{p.responses.remove(0);}
                                  }
                               }
                               "Network.responseReceived"=>{
                                  p.requests.remove(data["requestId"].as_str().unwrap_or_default());
                                  let index=p.responses.last().map_or(1,|r|r.0+1);
                                  p.responses.push((index,clean(data["response"]["url"].as_str().unwrap_or_default()),data["response"]["status"].as_f64().unwrap_or_default() as u64));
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
                for mut v in queue {
                    seq += 1;
                    v["id"] = json!(seq);
                    if sink
                        .send(Message::Text(v.to_string().into()))
                        .await
                        .is_err()
                    {
                        dead.send_replace(true);
                        return;
                    }
                    if let Some((_, start, sent)) = dialogs.get_mut(&seq) {
                        *sent = start.elapsed().as_micros() as u64;
                    }
                }
            }
            dead.send_replace(true);
        });
        Ok(Self { tx, tree, lost })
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
        let (tx, rx) = oneshot::channel();
        let mut v = json!({"method":method,"params":args});
        if !sid.is_empty() {
            v["sessionId"] = json!(sid)
        }
        timeout(Duration::from_secs(seconds), async {
            self.tx
                .send((v, tx))
                .await
                .map_err(|_| anyhow::anyhow!("DISCONNECTED"))?;
            rx.await?
        })
        .await?
    }
    pub async fn wait<T>(&self, ms: u64, mut f: impl FnMut(&Tree) -> Option<T>) -> Result<T> {
        let mut state = self.tree.clone();
        timeout(Duration::from_millis(ms), async {
            loop {
                if let Some(t) = f(&state.borrow_and_update()) {
                    return anyhow::Ok(t);
                }
                state.changed().await?;
            }
        })
        .await?
    }
    pub async fn ready(&self, id: &str) -> Result<Page> {
        self.wait(2400, |t| {
            t.get(id).filter(|p| !p.session.is_empty()).cloned()
        })
        .await
        .context("ATTACH_TIMEOUT")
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
