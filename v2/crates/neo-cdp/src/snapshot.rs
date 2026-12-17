use super::*;
use crate::actions::wrap;
use sha2::{Digest, Sha256};
#[derive(Default)]
pub(super) struct Baseline {
    used: u64,
    loader: String,
    hashes: BTreeMap<String, [u8; 32]>,
}
fn touch(cache: &mut BTreeMap<String, Baseline>, task: &str) -> u64 {
    let used = cache.values().map(|v| v.used).max().unwrap_or_default() + 1;
    if cache.len() >= 32
        && !cache.contains_key(task)
        && let Some(key) = cache
            .iter()
            .min_by_key(|(_, v)| v.used)
            .map(|(k, _)| k.clone())
    {
        cache.remove(&key);
    }
    used
}
fn build_delta(
    old: &Baseline,
    nodes: &BTreeMap<String, Value>,
) -> (Value, BTreeMap<String, [u8; 32]>) {
    let mut next = BTreeMap::new();
    let mut added = vec![];
    let mut changed = vec![];
    for (id, node) in nodes {
        let hash: [u8; 32] = Sha256::digest(node.to_string().as_bytes()).into();
        match old.hashes.get(id) {
            None => added.push(node),
            Some(h) if h != &hash => changed.push(node),
            _ => {}
        }
        next.insert(id.clone(), hash);
    }
    let removed = old
        .hashes
        .keys()
        .filter(|key| !next.contains_key(*key))
        .collect::<Vec<_>>();
    (
        json!({"mode":"diff","unchanged":added.is_empty()&&changed.is_empty()&&removed.is_empty(),"added":added,"changed":changed,"removed":removed}),
        next,
    )
}
const SNAP_LIMIT: usize = 1_400_000;
fn compact(p: &Page, ax: &Value, dom: &Value, ax_bytes: usize) -> Result<Value> {
    let mut left = 260_000usize;
    let mut elements = Vec::new();
    for e in dom["elements"].as_array().context("AX_MISSING")? {
        let size = serde_json::to_vec(e)?.len();
        if size > left {
            continue;
        }
        left -= size;
        elements.push(e);
    }
    let mut landmarks = Vec::new();
    for n in ax["nodes"].as_array().context("AX_MISSING")? {
        if n["ignored"] == true {
            continue;
        }
        if let Some(role) = n["role"]["value"].as_str()
            && matches!(
                role,
                "heading"
                    | "banner"
                    | "navigation"
                    | "main"
                    | "region"
                    | "form"
                    | "complementary"
                    | "contentinfo"
                    | "search"
            )
        {
            landmarks.push(json!({"role":role,"backend":n["backendDOMNodeId"].as_u64()}));
            if landmarks.len() == 512 {
                break;
            }
        }
    }
    let text = req(dom, "text")?.chars().take(24000).collect::<String>();
    let v = wrap(
        p,
        json!({"mode":"compact","frames":dom["frames"],"ax":landmarks,"text":text,"elements":elements,"ax_bytes":ax_bytes,"truncated":true}),
    );
    ensure!(serde_json::to_vec(&v)?.len() < SNAP_LIMIT, "BYTE_BUDGET");
    Ok(v)
}
impl Live {
    pub(super) async fn failure_diff(&self, root: &Page, task: &str) -> Value {
        let current = match self.link.ready(&root.id).await {
            Ok(p) if p.session == root.session => p,
            _ => return wrap(root, json!({"unavailable":true})),
        };
        let summary = json!({"mode":"summary","load":current.load,"dialog":current.dialog_pending,"responses":current.responses.len()});
        let Some(loader) = current
            .cache
            .lock()
            .await
            .get(task)
            .map(|old| old.loader.clone())
        else {
            return wrap(&current, summary);
        };
        if self
            .document(&current)
            .await
            .is_ok_and(|d| loader == format!("{}:{}", current.session, d.1))
            && let Ok(diff) = self.snapshot(&current, task, &json!({"mode":"diff"})).await
            && diff["frame"].as_str().is_some_and(|s| s.len() <= 32768)
        {
            return diff;
        }
        wrap(&current, summary)
    }
    async fn scoped_ax(&self, p: &Page, selector: &Value) -> Result<Value> {
        let ctx = self.world(p, None).await?;
        let expr = format!(
            "({})({})",
            include_str!("page.js"),
            json!({"op":"scope","root_selector":selector})
        );
        let node = self
            .link
            .send(
                &p.session,
                "Runtime.evaluate",
                json!({"expression":expr,"contextId":ctx,"awaitPromise":true}),
            )
            .await?;
        let obj = req(&node["result"], "objectId")?;
        let result = if node["result"]["subtype"] == "node" {
            self.link
                .send(&p.session, "DOM.describeNode", json!({"objectId":obj}))
                .await
        } else {
            Err(anyhow::anyhow!("DOCUMENT_CHANGED"))
        };
        let _ = self
            .link
            .send(&p.session, "Runtime.releaseObject", json!({"objectId":obj}))
            .await;
        let backend = result?["node"]["backendNodeId"]
            .as_u64()
            .context("DOCUMENT_CHANGED")?;
        // queryAXTree may wait for a compositor update in minimized windows.
        // Keep only nodes reachable from the selected backend before budgeting.
        let mut tree = self
            .link
            .send(
                &p.session,
                "Accessibility.getFullAXTree",
                json!({"frameId":p.frame_id()}),
            )
            .await?;
        let nodes = tree["nodes"].as_array_mut().context("AX_MISSING")?;
        let by_id: BTreeMap<_, _> = nodes
            .iter()
            .filter_map(|n| Some((n["nodeId"].as_str()?, n)))
            .collect();
        let mut stack: Vec<_> = nodes
            .iter()
            .filter(|n| n["backendDOMNodeId"] == backend)
            .collect();
        let mut keep = std::collections::BTreeSet::new();
        while let Some(n) = stack.pop() {
            if keep.insert(req(n, "nodeId")?.to_owned())
                && let Some(children) = n["childIds"].as_array()
            {
                stack.extend(
                    children
                        .iter()
                        .filter_map(|id| by_id.get(id.as_str()?).copied()),
                );
            }
        }
        nodes.retain(|n| n["nodeId"].as_str().is_some_and(|id| keep.contains(id)));
        Ok(tree)
    }
    pub(super) async fn snapshot(&self, p: &Page, task: &str, a: &Value) -> Result<Value> {
        let mode = a["mode"].as_str().unwrap_or("full");
        ensure!(matches!(mode, "full" | "diff"), "INVALID_PARAMS");
        let before = self.document(p).await?;
        self.link
            .send(&p.session, "Accessibility.enable", json!({}))
            .await?;
        let (ax, mut dom, frames) = if let Some(selector) = a.get("root_selector") {
            let mut dom = self.js(p, "snapshot", a).await?;
            if dom["ok"] == false {
                Self::available(&dom)?;
            }
            let indexes = dom["frameIndexes"].take();
            if let Some(map) = dom.as_object_mut() {
                map.remove("frameIndexes");
            }
            let ax = self.scoped_ax(p, selector).await?;
            let mut frames = json!([]);
            if let Some(indices) = indexes.as_array().filter(|v| !v.is_empty()) {
                frames = self.frame_summary(p).await?;
                if let Some(items) = frames.as_array_mut() {
                    items.retain(|f| indices.contains(&f["index"]));
                }
            }
            (ax, dom, frames)
        } else {
            tokio::try_join!(
                self.link.send(
                    &p.session,
                    "Accessibility.getFullAXTree",
                    json!({"frameId":p.frame_id()})
                ),
                self.js(p, "snapshot", a),
                self.frame_summary(p)
            )?
        };
        dom["frames"] = frames;
        ensure!(self.document(p).await? == before, "DOCUMENT_CHANGED");
        let ax_bytes = serde_json::to_vec(&ax)?.len();
        if a["compact"] == true || (mode == "full" && ax_bytes >= SNAP_LIMIT) {
            return compact(p, &ax, &dom, ax_bytes);
        }
        let mut nodes = BTreeMap::new();
        // Only structure and native roles cross from AX. Values and labels come
        // from the masked isolated-world projection, never from raw AX values.
        // Chromium can recreate layout-only InlineTextBox IDs after any reflow.
        // Map virtual children to a stable parent slot, real nodes to backend IDs.
        let raw = ax["nodes"].as_array().context("AX_MISSING")?;
        let mut ids = BTreeMap::new();
        let mut ranks = BTreeMap::new();
        // AX is a graph. Chromium may enumerate one node through several
        // parent edges. Preserve all edges but project that node only once.
        let mut seen = std::collections::BTreeSet::new();
        let mut unique = Vec::with_capacity(raw.len());
        for n in raw {
            if !seen.insert(req(n, "nodeId")?) {
                continue;
            }
            unique.push(n);
            if let Some(backend) = n["backendDOMNodeId"].as_u64() {
                let rank = ranks.entry(backend).or_insert(0usize);
                ids.insert(req(n, "nodeId")?, format!("ax:{backend}#{rank}"));
                *rank += 1;
            }
        }
        for n in &unique {
            let Some(parent) = ids.get(req(n, "nodeId")?).cloned() else {
                continue;
            };
            if let Some(children) = n["childIds"].as_array() {
                for (slot, id) in children.iter().enumerate() {
                    ids.entry(id.as_str().context("AX_MISSING")?)
                        .or_insert_with(|| format!("{parent}/{slot}"));
                }
            }
        }
        dom["ax_repeated_nodes"] = json!(raw.len() - unique.len());
        dom["ax_shared_backend"] = json!(ranks.values().filter(|v| **v > 1).count());
        for n in unique {
            if n["ignored"] == true {
                continue;
            }
            let id = ids.get(req(n, "nodeId")?).context("AX_MISSING")?.clone();
            let parent = n["parentId"].as_str().and_then(|parent| ids.get(parent));
            let children = n["childIds"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(|s| ids.get(s.as_str()?))
                .collect::<Vec<_>>();
            let item = json!({"id":id,"role":n["role"]["value"],"parent":parent,"children":children,"backend":n["backendDOMNodeId"],"ignored":false});
            ensure!(nodes.insert(id, item).is_none(), "DUPLICATE_AX_ID");
        }
        dom["ax"] = json!(nodes.values().collect::<Vec<_>>());
        for e in dom["elements"].as_array().context("AX_MISSING")? {
            let id = format!("ref:{}", req(e, "ref")?);
            nodes.insert(id.clone(), json!({"id":id,"element":e}));
        }
        for f in dom["frames"].as_array().context("INVALID_FRAME_TREE")? {
            let id = format!("frame:{}", f["index"]);
            nodes.insert(id.clone(), json!({"id":id,"frame":f}));
        }
        let mut occurrences = BTreeMap::new();
        let mut previous = None;
        for line in req(&dom, "text")?.lines() {
            let hash = Sha256::digest(line.as_bytes());
            let rank = occurrences.entry(hash).or_insert(0usize);
            let id = format!("line:{hash:x}:{}", *rank);
            *rank += 1;
            nodes.insert(id.clone(), json!({"id":id,"after":previous,"text":line}));
            previous = Some(id);
        }
        let mut cache = p.cache.lock().await;
        let scope = if let Some(selector) = a.get("root_selector") {
            json!([task, p.frame_id(), selector]).to_string()
        } else if p.parents.is_empty() {
            task.to_owned()
        } else {
            format!("{task}:{}", p.frame_id())
        };
        let task = scope.as_str();
        let used = touch(&mut cache, task);
        let old = cache.entry(task.to_owned()).or_default();
        let loader = format!("{}:{}", p.session, before.1);
        let (mut delta, hashes) = build_delta(old, &nodes);
        delta["frames"] = dom["frames"].clone();
        let result = if mode == "diff" && old.loader == loader {
            delta
        } else {
            dom["mode"] = json!("full");
            dom.clone()
        };
        let result = wrap(p, result);
        if serde_json::to_vec(&result)?.len() >= SNAP_LIMIT {
            return compact(p, &ax, &dom, ax_bytes);
        }
        *old = Baseline {
            used,
            loader,
            hashes,
        };
        Ok(result)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn changes() {
        let nodes = BTreeMap::from([("one".into(), json!(1)), ("two".into(), json!(2))]);
        let (_, hashes) = build_delta(&Baseline::default(), &nodes);
        let current = BTreeMap::from([("two".into(), json!(3)), ("three".into(), json!(4))]);
        let (v, _) = build_delta(
            &Baseline {
                hashes,
                ..Default::default()
            },
            &current,
        );
        assert_eq!(
            v,
            json!({"mode":"diff","unchanged":false,"added":[4],"changed":[3],"removed":["one"]})
        );
    }

    #[test]
    fn eviction_preserves_recent_readers() {
        let mut cache = BTreeMap::new();
        for i in 0..32 {
            let key = i.to_string();
            let used = touch(&mut cache, &key);
            cache.insert(
                key,
                Baseline {
                    used,
                    ..Default::default()
                },
            );
        }
        let used = touch(&mut cache, "0");
        cache.insert(
            "0".into(),
            Baseline {
                used,
                ..Default::default()
            },
        );
        let used = touch(&mut cache, "new");
        cache.insert(
            "new".into(),
            Baseline {
                used,
                ..Default::default()
            },
        );
        assert_eq!(cache.len(), 32);
        assert!(cache.contains_key("0") && !cache.contains_key("1"));
    }
}
