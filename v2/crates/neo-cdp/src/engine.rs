use super::*;
use crate::actions::wrap_json;
use futures_util::future::try_join_all;
use std::collections::BTreeSet;

impl Live {
    pub(super) async fn query(&self, p: &Page, input: &Value, secs: u64) -> Result<Value> {
        self.evaluate_frame(
            p,
            Some(&p.id),
            format!("({})({input})", include_str!("query.js")),
            false,
            secs,
        )
        .await
    }
    pub(super) async fn document(&self, p: &Page) -> Result<(String, String, String)> {
        let v = self
            .link
            .send(&p.session, "Page.getFrameTree", json!({}))
            .await?;
        let f = &v["frameTree"]["frame"];
        ensure!(
            req(f, "id")? == p.id
                && self
                    .link
                    .tree
                    .borrow()
                    .get(&p.id)
                    .is_some_and(|q| q.session == p.session),
            "DOCUMENT_CHANGED"
        );
        Ok((
            p.id.clone(),
            req(f, "loaderId")?.into(),
            req(f, "securityOrigin")?.into(),
        ))
    }
    fn target(&self, v: &Value) -> Result<String> {
        match (v["target_id"].as_str(), v["lease_id"].as_str()) {
            (Some(id), None) => Ok(id.into()),
            (None, Some(id)) => Ok(self
                .leases
                .borrow()
                .get(id)
                .context("LEASE_NOT_FOUND")?
                .target
                .clone()),
            _ => bail!("INVALID_PARAMS"),
        }
    }
    pub(super) async fn extract_many(&self, a: &Value) -> Result<Value> {
        let targets = if let Some(v) = a["targets"].as_array() {
            v.clone()
        } else if let Some(v) = a["leases"].as_array() {
            v.iter().map(|id| json!({"lease_id":id})).collect()
        } else {
            vec![a.clone()]
        };
        ensure!((1..=8).contains(&targets.len()), "TARGET_COUNT");
        let mut seen = BTreeSet::new();
        let mut pages = vec![];
        for target in &targets {
            let id = self.target(target)?;
            ensure!(seen.insert(id.clone()), "DUPLICATE_TARGET");
            let page = self
                .link
                .tree
                .borrow()
                .get(&id)
                .filter(|p| p.kind == "page")
                .cloned()
                .context("TARGET_NOT_FOUND")?;
            pages.push((page, target));
        }
        // Acquire in physical ID order to avoid reverse-order batch deadlocks.
        let mut locks = vec![];
        for id in seen {
            let gate = self.link.ready(&id).await?.gate;
            locks.push(gate.read_owned().await);
        }
        let mut dedupe = BTreeSet::new();
        let batches = try_join_all(pages.iter().map(|(root, t)| async move {
            let p = self
                .frame(root, if t["frame_path"].is_array() { t } else { a })
                .await?;
            let doc = self.document(&p).await?;
            let rows = self.encoded_rows(&p, a).await?;
            anyhow::Ok((p, doc, rows))
        }))
        .await?;
        try_join_all(batches.iter().map(|(p, before, _)| async move {
            ensure!(self.document(p).await? == *before, "DOCUMENT_CHANGED");
            Ok::<(), anyhow::Error>(())
        }))
        .await?;
        let mut remaining = budget(a)?
            .checked_sub(br#"{"results":[]}"#.len() + batches.len().saturating_sub(1))
            .context("BYTE_BUDGET")?;
        let mut result = vec![];
        for (p, _, mut encoded) in batches {
            if let Some(key) = a["dedupe_by"].as_str() {
                let mut rows: Vec<Value> = serde_json::from_str(&encoded)?;
                ensure!(
                    rows.iter()
                        .all(|r| r[key].is_string() && r[key] != "[masked]"),
                    "BAD_DEDUPE_KEY"
                );
                rows.retain(|r| dedupe.insert(r[key].clone().to_string()));
                encoded = serde_json::to_string(&rows)?;
            }
            // Isolated query.js serializes the array once. Only deduplication needs a DOM of the JSON.
            let mut v = wrap_json(&p, &format!(r#"{{"rows":{encoded}}}"#));
            v["target_id"] = json!(p.id);
            remaining = remaining
                .checked_sub(serde_json::to_vec(&v)?.len())
                .context("BYTE_BUDGET")?;
            result.push(v)
        }
        Ok(json!({"results":result}))
    }
    pub(super) async fn extract_rows(&self, p: &Page, a: &Value) -> Result<Vec<Value>> {
        Ok(serde_json::from_str(&self.encoded_rows(p, a).await?)?)
    }
    async fn encoded_rows(&self, p: &Page, a: &Value) -> Result<String> {
        let mut fields = a["fields"].clone();
        if fields.is_null() {
            fields = if let Some(keys) = a["selectors"].as_array() {
                let mut m = serde_json::Map::new();
                for s in keys {
                    m.insert(s.as_str().context("INVALID_PARAMS")?.to_owned(), s.clone());
                }
                Value::Object(m)
            } else {
                json!({"text":":scope"})
            };
        }
        ensure!(
            fields.as_object().is_some_and(|m| !m.is_empty()
                && m.len() <= 64
                && m.values().all(Value::is_string)),
            "INVALID_PARAMS"
        );
        let selector = a["row_selector"]
            .as_str()
            .or_else(|| a["selector"].as_str())
            .unwrap_or("body");
        let timeout = a["timeout_ms"].as_u64().unwrap_or(15000);
        ensure!((1..=60000).contains(&timeout), "INVALID_TIMEOUT");
        let mode = a["match"].as_str().unwrap_or("one");
        ensure!(matches!(mode, "one" | "first" | "all"), "INVALID_PARAMS");
        let v=tokio::time::timeout(Duration::from_millis(timeout), self.query(p,&json!({"op":"extract","selector":selector,"fields":fields,"contains":a["contains"].as_str().or_else(||a["query"].as_str()),"limit":budget(a)?,"match":mode}),timeout.div_ceil(1000))).await.context("EXTRACT_TIMEOUT")??;
        ensure!(v["ambiguous"] != true, "MULTIPLE_MATCHES");
        match v {
            Value::String(body) => Ok(body),
            _ => bail!("BYTE_BUDGET"),
        }
    }
}
fn budget(a: &Value) -> Result<usize> {
    let n = a["max_bytes"].as_u64().unwrap_or(512 * 1024);
    ensure!((1..=1024 * 1024).contains(&n), "BYTE_BUDGET");
    Ok(n as usize)
}
