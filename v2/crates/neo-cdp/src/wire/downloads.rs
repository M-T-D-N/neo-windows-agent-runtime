use super::*;
use std::collections::VecDeque;

// Only propagate a download to its frame, enclosing targets and opener chain.
// A URL or a recent click alone cannot establish ownership.
#[derive(Default)]
pub(super) struct Downloads {
    parents: HashMap<String, String>,
    retired: VecDeque<String>,
    recent: VecDeque<Download>,
}
fn basename(s: &str) -> String {
    let name: String = s
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or_default()
        .chars()
        .filter(|c| !c.is_control() && !matches!(c, ':' | '*' | '?' | '"' | '<' | '>' | '|'))
        .take(180)
        .collect();
    name.trim().trim_end_matches(['.', ' ']).to_string()
}
impl Downloads {
    pub fn parent(&mut self, id: &str, parent: &str) {
        if !id.is_empty() && !parent.is_empty() && id != parent {
            self.parents.insert(id.into(), parent.into());
        }
    }
    pub fn retire(&mut self, id: &str) {
        // A transient target can disappear before Browser.downloadWillBegin.
        if self.parents.contains_key(id) {
            self.retired.push_back(id.into());
            if self.retired.len() > 256
                && let Some(old) = self.retired.pop_front()
            {
                self.parents.remove(&old);
            }
        }
    }
    pub fn begin(&mut self, t: &mut Tree, d: &Value) {
        let (Some(frame), Some(guid)) = (d["frameId"].as_str(), d["guid"].as_str()) else {
            return;
        };
        let mut owners = vec![frame.to_owned()];
        while let Some(parent) = owners.last().and_then(|id| self.parents.get(id)) {
            if owners.contains(parent) {
                break;
            }
            owners.push(parent.clone());
        }
        let item = Download {
            seq: 0,
            guid: guid.into(),
            url: clean(d["url"].as_str().unwrap_or_default()),
            suggested_filename: basename(d["suggestedFilename"].as_str().unwrap_or_default()),
            owners,
            state: "started".into(),
            bytes: None,
        };
        for p in t.values_mut().filter(|p| item.owners.contains(&p.id)) {
            p.download_seq = p.download_seq.saturating_add(1);
            p.downloads.push(Download {
                seq: p.download_seq,
                ..item.clone()
            });
            if p.downloads.len() > 64 {
                p.downloads.remove(0);
            }
        }
        if self.recent.len() == 64 {
            self.recent.pop_front();
        }
        self.recent.push_back(item);
    }
    pub fn progress(&mut self, t: &mut Tree, d: &Value) {
        let Some(item) = self.recent.iter_mut().find(|x| x.guid == d["guid"]) else {
            return;
        };
        item.state = d["state"].as_str().unwrap_or_default().into();
        item.bytes = d["receivedBytes"].as_f64().map(|v| v as u64);
        for id in &item.owners {
            if let Some(p) = t.get_mut(id)
                && let Some(old) = p.downloads.iter_mut().find(|x| x.guid == item.guid)
            {
                old.state.clone_from(&item.state);
                old.bytes = item.bytes;
            }
        }
    }
}

#[cfg(test)]
#[test]
fn names_and_lineage() {
    assert_eq!(basename("C:\\folder/../\nfile.pdf"), "file.pdf");
    assert_eq!(basename(&"x".repeat(240)).len(), 180);
    let mut d = Downloads::default();
    let mut t = Tree::new();
    for id in ["a", "b"] {
        t.insert(
            id.into(),
            Page {
                id: id.into(),
                ..Default::default()
            },
        );
    }
    d.parent("popup", "frame");
    d.parent("frame", "a");
    d.retire("popup");
    d.begin(&mut t, &json!({"guid":"one","frameId":"popup"}));
    d.progress(
        &mut t,
        &json!({"guid":"one","state":"completed","receivedBytes":50}),
    );
    assert_eq!(t["a"].downloads[0].bytes, Some(50));
    assert!(t["b"].downloads.is_empty());
}
