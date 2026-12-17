use super::*;
use std::collections::VecDeque;
#[derive(Default)]
pub(crate) struct History {
    seq: u64,
    events: VecDeque<(u64, String, Option<String>, String)>,
}
impl History {
    pub(crate) fn record(&mut self, id: &str, opener: Option<&str>, url: &str) {
        self.seq += 1;
        if self.events.len() == 256 {
            self.events.pop_front();
        }
        self.events
            .push_back((self.seq, id.into(), opener.map(String::from), url.into()));
    }
}
impl Link {
    pub(crate) fn start_action(&self, p: &Page) {
        p.download_cursor
            .store(p.download_seq, std::sync::atomic::Ordering::SeqCst);
        p.popup_cursor.store(
            self.history.borrow().seq,
            std::sync::atomic::Ordering::SeqCst,
        );
    }
    pub(crate) async fn lifecycle(&self, id: &str, a: &Value, consume: bool) -> Result<Value> {
        let ms = a["timeout_ms"].as_u64().unwrap_or(5000);
        ensure!((1..=30000).contains(&ms), "INVALID_TIMEOUT");
        let popup = a["event"] == "popup_opened";
        let page = self.tree.borrow().get(id).cloned();
        let cursor = if popup {
            Some(
                page.as_ref()
                    .context("TARGET_NOT_FOUND")?
                    .popup_cursor
                    .clone(),
            )
        } else {
            None
        };
        // Freeze the initial cursor: another action may reset it while we sleep.
        let start = cursor
            .as_ref()
            .map_or(0, |v| v.load(std::sync::atomic::Ordering::SeqCst));
        let since = a["since_seq"].as_u64().unwrap_or(start);
        let mut events = self.history.subscribe();
        let mut lost = self.lost.clone();
        let observed=timeout(Duration::from_millis(ms),async{
            loop{
                let found={
                    let h=events.borrow_and_update();
                    h.events.iter().find(|(seq,target,parent,_)|*seq>since&&if popup{parent.as_deref()==Some(id)}else{parent.is_none()&&target==id}).cloned()
                };
                if let Some((seq,target,opener,url))=found {
                    if let Some(c)=&cursor{
                       if consume { c.fetch_max(seq,std::sync::atomic::Ordering::SeqCst); }
                       let t=self.tree.borrow();
                       let current=t.get(&target);
                       return Ok(json!({"matched":true,"target_id":target,"opener_id":opener,"url":current.map(|p|&p.url).unwrap_or(&url),"closed":current.is_none(),"seq":seq}));
                    }
                    return Ok(json!({"matched":true,"closed":true,"target_id":target,"seq":seq}))
                }
                ensure!(self.tree.borrow().contains_key(id),"TARGET_NOT_FOUND");
                ensure!(!*lost.borrow(),"SESSION_DETACHED");
                tokio::select!{r=events.changed()=>r?,_=lost.changed()=>bail!("SESSION_DETACHED")}
            }
        }).await;
        observed.unwrap_or_else(|_| Ok(json!({"matched":false,"timed_out":true})))
    }
}
