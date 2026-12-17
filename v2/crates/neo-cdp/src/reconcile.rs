use super::*;
use std::collections::HashSet;
impl Live {
    /// Snapshot before requesting the census. New leases cannot be retired by an older reply.
    pub(super) async fn reconcile(&self, db: &Db) -> Result<()> {
        let prior: Vec<_> = self.leases.borrow().values().cloned().collect();
        let census = self.link.send("", "Target.getTargets", json!({})).await?;
        let ids = census["targetInfos"]
            .as_array()
            .context("INCOMPLETE_INVENTORY")?
            .iter()
            .map(|v| {
                v["targetId"]
                    .as_str()
                    .filter(|s| !s.is_empty())
                    .context("INCOMPLETE_INVENTORY")
            })
            .collect::<Result<HashSet<_>>>()?;
        let mut missing: Vec<_> = prior
            .into_iter()
            .filter(|l| l.generation == self.g && !ids.contains(l.target.as_str()))
            .collect();
        if missing.is_empty() {
            return Ok(());
        }
        let mut store = db.lock().await;
        ensure!(!*self.link.lost.borrow(), "SESSION_DETACHED");
        missing.retain(|l| !self.closing_ids.borrow().contains(&l.id));
        store.expire_missing(self.g, &missing).await?;
        self.leases.send_modify(|m| {
            for l in &missing {
                m.remove(&l.id);
            }
        });
        self.labels.send_modify(|m| {
            for l in &missing {
                m.remove(&l.id);
            }
        });
        Ok(())
    }
}
