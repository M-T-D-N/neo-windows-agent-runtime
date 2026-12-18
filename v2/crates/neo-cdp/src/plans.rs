use super::*;
use crate::actions::wrap;

impl Live {
    pub(super) async fn plan(
        &self,
        db: &Db,
        lease: &Lease,
        root: &Page,
        a: &Value,
    ) -> Result<Value> {
        let steps = a["steps"]
            .as_array()
            .filter(|s| (1..=64).contains(&s.len()))
            .context("INVALID_PARAMS")?;
        let mut results = vec![];
        let mut budget = 1200000usize;
        let mut cursor = root.responses.last().map_or(0, |v| v.0);

        for (index, step) in steps.iter().enumerate() {
            let mut dispatched = false;
            let run = async {
                let op = req(step, "op")?;
                ensure!(
                    step.get("dialog_policy").is_none()
                        || matches!(
                            op,
                            "click"
                                | "hover"
                                | "dblclick"
                                | "scroll"
                                | "fill"
                                | "press"
                                | "type"
                                | "select"
                                | "navigate"
                        ),
                    "INVALID_DIALOG_POLICY"
                );
                let l = self.owner(&lease.id, &lease.task)?;
                ensure!(
                    step.get("lease_id").is_none() && step.get("target_id").is_none(),
                    "TARGET_OVERRIDE"
                );
                let live = self.link.ready(&l.target).await?;
                ensure!(live.session == root.session, "DOCUMENT_CHANGED");
                let p = self.frame(&live, step).await?;
                let stamp = self.document(&p).await?;
                if let Some(url) = step.get("assert_url") {
                    let tree = self
                        .link
                        .send(&p.session, "Page.getFrameTree", json!({}))
                        .await?;
                    ensure!(
                        url.is_string() && url == &p.subtree(&tree)?["frame"]["url"],
                        "ASSERT_URL"
                    );
                }
                if let Some(sel) = step.get("assert_selector") {
                    ensure!(
                        sel.is_string()
                            && self
                                .query(&p, &json!({"op":"assert","selector":sel}), 4)
                                .await?
                                == true,
                        "ASSERT_SELECTOR"
                    );
                }
                ensure!(
                    (step["assert_no_dialog"] != true || live.dialog == root.dialog)
                        && !live.dialog_pending,
                    "DIALOG_BLOCKED"
                );
                if matches!(
                    op,
                    "click"
                        | "hover"
                        | "dblclick"
                        | "scroll"
                        | "upload"
                        | "fill"
                        | "work_submit"
                        | "navigate"
                        | "type"
                        | "select"
                        | "press"
                ) {
                    cursor = p.responses.last().map_or(0, |r| r.0);
                    ensure!(self.document(&p).await? == stamp, "DOCUMENT_CHANGED");
                }
                let mut args = step.clone();
                let result = match op {
                    "assert" => {
                        ensure!(
                            step.get("assert_url").is_some()
                                || step.get("assert_selector").is_some()
                                || step["assert_no_dialog"] == true,
                            "EMPTY_ASSERT"
                        );
                        json!({"passed":true})
                    }
                    "wait" | "verify_net" => {
                        if op == "verify_net" {
                            args["event"] = json!("network_match");
                        }
                        let matched = if matches!(
                            args["event"].as_str(),
                            Some("popup_opened" | "target_closed")
                        ) {
                            self.lifecycle(db, &l.task, &p.id, &args).await?
                        } else {
                            self.wait_event(&p, &args, Some(cursor)).await?
                        };
                        ensure!(matched["matched"] == true, "WAIT_TIMEOUT");
                        matched
                    }
                    "navigate" => {
                        ensure!(p.frame_id() == root.id, "INVALID_PARAMS");
                        self.navigate(db, &l, &live, step).await?
                    }
                    "read" | "snapshot" => self.observe(&live, &lease.task, op, step).await?,
                    "fill" | "click" | "hover" | "dblclick" | "scroll" | "upload" | "type"
                    | "press" | "select" => {
                        args["kind"] = json!(op);
                        let action = if op == "upload" {
                            args["action"] = json!("upload");
                            "transfer"
                        } else {
                            "act"
                        };
                        self.action(db, &l, &live, action, &args).await?
                    }
                    "work_submit" => {
                        args["action"] = json!("submit");
                        let _child = (p.session != root.session)
                            .then(|| p.policy.arm(&p.session, &Value::Null))
                            .transpose()?;
                        self.submit(db, &l, &p, &args, &stamp).await?
                    }
                    "extract" => {
                        let rows = self.extract_rows(&p, step).await?;
                        ensure!(self.document(&p).await? == stamp, "DOCUMENT_CHANGED");
                        wrap(&p, json!({"rows":rows}))
                    }
                    _ => bail!("INVALID_STEP"),
                };
                dispatched = result["dispatched"] == true;
                if let Some(code) = result["code"].as_str() {
                    bail!("{}", code)
                }
                if step["assert_no_dialog"] == true {
                    ensure!(
                        result.get("dialog").is_none()
                            && self
                                .link
                                .tree
                                .borrow()
                                .get(&live.id)
                                .is_none_or(|q| q.dialog == live.dialog && !q.dialog_pending),
                        "DIALOG_BLOCKED"
                    );
                }
                budget = budget
                    .checked_sub(serde_json::to_vec(&result)?.len())
                    .context("BYTE_BUDGET")?;
                anyhow::Ok(result)
            }
            .await;
            // An unused exception expires with its step. Keep the plan armed.
            root.policy.set_rule(&root.session, &Value::Null)?;
            match run {
                Ok(v) => results.push(v),
                Err(e) => {
                    let tag = e.to_string();
                    let reason = if tag.len() <= 60
                        && tag.chars().all(|v| v.is_ascii_uppercase() || v == '_')
                    {
                        tag.as_str()
                    } else {
                        "STEP_FAILED"
                    };
                    let diff = self.failure_diff(root, &lease.task).await;
                    return Ok(
                        json!({"ok":false,"dispatched":dispatched,"step_index":index,"completed_steps":results.len(),"code":reason,"snapshot_diff":diff}),
                    );
                }
            }
        }
        Ok(json!({"ok":true,"completed_steps":results.len(),"results":results}))
    }
}
