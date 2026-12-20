use super::*;
use std::collections::HashSet;

// Lease keys are independent of CDP target ids. Never infer an owner from
// the caller or from a URL, window, or browsing context.
fn candidate<'a>(
    tree: &'a wire::Tree,
    leases: &'a BTreeMap<String, Lease>,
    released: &HashSet<String>,
    g: i64,
) -> Option<(&'a Page, &'a Lease)> {
    tree.values().find_map(|p| {
        let opener = p.opener_id.as_deref()?;
        if released.contains(&p.id)
            || p.kind != "page"
            || p.closing.load(std::sync::atomic::Ordering::SeqCst)
            || p.state == SessionState::Closing
            || leases.values().any(|l| l.target == p.id)
        {
            return None;
        }
        leases
            .values()
            .find(|l| l.generation == g && l.state == "active" && l.target == opener)
            .map(|l| (p, l))
    })
}

impl Live {
    fn needs_sync(&self) -> bool {
        let tree = self.link.tree.borrow();
        let leases = self.leases.borrow();
        let closing = self.closing_ids.borrow();
        candidate(&tree, &leases, &self.released.borrow(), self.g).is_some()
            || leases.values().any(|l| {
                l.generation == self.g && !tree.contains_key(&l.target) && !closing.contains(&l.id)
            })
    }

    pub(super) async fn sync_children(&self, db: &Db) -> Result<()> {
        if !self.needs_sync() {
            return Ok(());
        }
        let _adopting = self.adopting.lock().await;
        self.sync_locked(db).await
    }

    pub(super) async fn sync_locked(&self, db: &Db) -> Result<()> {
        if !self.needs_sync() {
            return Ok(());
        }
        // Refresh after each insertion so a grandchild can inherit even if
        // its target sorted before the child. No watch guard crosses an await.
        loop {
            let mut store = db.lock().await;
            ensure!(!*self.link.lost.borrow(), "SESSION_DETACHED");
            let child = candidate(
                &self.link.tree.borrow(),
                &self.leases.borrow(),
                &self.released.borrow(),
                self.g,
            )
            .map(|(p, parent)| Lease {
                id: Uuid::new_v4().simple().to_string(),
                task: parent.task.clone(),
                tier: "ephemeral".into(),
                work: None,
                label: None,
                target: p.id.clone(),
                generation: self.g,
                url: clean(&p.url),
                dirty: "clean".into(),
                state: "active".into(),
            });
            if let Some(l) = child {
                // The URL may have taken time to sanitize. A short-lived
                // target can disappear without waiting for this task.
                if !self.link.tree.borrow().contains_key(&l.target)
                    || self
                        .leases
                        .borrow()
                        .values()
                        .any(|old| old.target == l.target)
                {
                    continue;
                }
                store.insert_lease(&l).await?;
                self.leases.send_modify(|m| {
                    m.insert(l.id.clone(), l);
                });
                continue;
            }
            // Let children inherit before retiring a vanished opener. A target
            // destroyed during INSERT is also retired on this pass.
            let dead = {
                let tree = self.link.tree.borrow();
                let leases = self.leases.borrow();
                let closing = self.closing_ids.borrow();
                leases
                    .values()
                    .filter(|l| {
                        l.generation == self.g
                            && !tree.contains_key(&l.target)
                            && !closing.contains(&l.id)
                    })
                    .cloned()
                    .collect::<Vec<_>>()
            };
            if !dead.is_empty() {
                self.retire(&mut store, &dead).await?;
            }
            return Ok(());
        }
    }

    async fn retire(&self, store: &mut Store, missing: &[Lease]) -> Result<()> {
        store.expire_missing(self.g, missing).await?;
        self.leases.send_modify(|m| {
            for l in missing {
                m.remove(&l.id);
            }
        });
        Ok(())
    }

    /// Snapshot before requesting the census. New leases cannot be retired by an older reply.
    pub(super) async fn reconcile(&self, db: &Db) -> Result<()> {
        self.sync_children(db).await?;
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
        self.retire(&mut store, &missing).await
    }
}
