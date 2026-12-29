use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::io::{Read, Write};
pub mod local;
pub mod settings;
pub const LIMIT: usize = 4 * 1024 * 1024;
pub const VERSION: u32 = 1;
pub fn frame(data: &Value) -> Result<Vec<u8>> {
    let payload = serde_json::to_vec(data)?;
    ensure!(payload.len() <= LIMIT, "oversized frame");
    let mut out = (payload.len() as u32).to_le_bytes().to_vec();
    out.extend(payload);
    Ok(out)
}
pub fn send(s: &mut impl Write, v: &Value) -> Result<()> {
    s.write_all(&frame(v)?)?;
    Ok(())
}
pub fn receive(s: &mut impl Read) -> Result<Value> {
    let mut n = [0; 4];
    s.read_exact(&mut n)?;
    let n = u32::from_le_bytes(n) as usize;
    ensure!((1..=LIMIT).contains(&n), "frame length");
    let mut bytes = vec![0; n];
    s.read_exact(&mut bytes)?;
    Ok(serde_json::from_slice(&bytes)?)
}
pub fn ok(id: &Value, result: Value) -> Value {
    json!({"jsonrpc":"2.0","id":id,"result":result})
}
pub fn err(id: &Value, code: i32, message: &str) -> Value {
    let tag = match code {
        -32600 => "INVALID_REQUEST",
        -32601 => "METHOD_NOT_FOUND",
        -32602 => "INVALID_PARAMS",
        -32603 => "INTERNAL_ERROR",
        -32700 => "PARSE_ERROR",
        -32004 => "WORK_BARRIER_REJECTED",
        -32005 => "BROWSER_ADAPTER_NOT_ATTACHED",
        -32006 => "CONFLICT",
        _ => message,
    };
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message,"data":{"code":tag}}})
}
pub fn tool(id: &Value, data: Value) -> Value {
    ok(
        id,
        json!({"structuredContent":data,"content":[{"type":"text","text":data.to_string()}],"isError":data["ok"]==false}),
    )
}
pub fn bootstrap(r: &Value, generation: i64, core_only: bool) -> Option<Value> {
    let meta = json!({"broker_generation":generation,"version":env!("CARGO_PKG_VERSION"),"core_only":core_only});
    let id = &r["id"];
    match r["method"].as_str()? {
        "initialize" => Some(ok(
            id,
            json!({"_meta":meta,"protocolVersion":"2025-06-18","capabilities":{"tools":{"listChanged":false}},"serverInfo":{"name":"neo-v2","version":env!("CARGO_PKG_VERSION")}}),
        )),
        "ping" => Some(ok(id, json!({"_meta":meta}))),
        "tools/list" => Some(ok(id, json!({"tools":advertised(core_only),"_meta":meta}))),
        _ => None,
    }
}
pub const ALIASES: [(&str, &str); 24] = [
    ("runtime_status", "browser_status"),
    ("tabs", "tabs"),
    ("tab_groups", "tabs"),
    ("history", "navigate"),
    ("navigate", "navigate"),
    ("snapshot", "snapshot"),
    ("diff", "snapshot"),
    ("act", "act"),
    ("download", "transfer"),
    ("upload", "transfer"),
    ("read", "read"),
    ("grep", "extract_many"),
    ("screenshot", "capture"),
    ("pdf", "capture"),
    ("wait", "wait_event"),
    ("windows", "tabs"),
    ("run", "run_plan"),
    ("name_session", "work_item"),
    ("save_skill", "run_plan"),
    ("mark_skill_run", "run_plan"),
    ("workspace_cleanup", "session.drain_and_cleanup"),
    ("workspace_work_item", "work_item"),
    ("observe_many", "extract_many"),
    ("wait_until", "wait_event"),
];
pub fn canonical(n: &str) -> &str {
    ALIASES.iter().find(|(a, _)| *a == n).map_or(n, |(_, b)| *b)
}
pub fn readonly(r: &Value) -> bool {
    if r["method"] != "tools/call" {
        return matches!(
            r["method"].as_str(),
            Some("initialize" | "ping" | "tools/list")
        );
    }
    let p = &r["params"];
    let action = p["arguments"]["action"].as_str();
    fn output(v: &Value) -> bool {
        match v {
            Value::Object(m) => m.iter().any(|(k, v)| {
                matches!(
                    k.to_ascii_lowercase().as_str(),
                    "path"
                        | "filepath"
                        | "output"
                        | "file"
                        | "save"
                        | "destination"
                        | "outputpath"
                        | "output_path"
                        | "file_path"
                        | "saveas"
                        | "save_path"
                ) || output(v)
            }),
            Value::Array(items) => items.iter().any(output),
            _ => false,
        }
    }
    if output(&p["arguments"]) {
        return false;
    }
    match p["name"].as_str() {
        Some("history") => !matches!(action, Some("clear" | "delete" | "remove")),
        Some("workspace_cleanup") => action == Some("inventory"),
        Some("tabs" | "windows" | "tab_groups") => action == Some("list"),
        Some("work_item" | "workspace_work_item") => action == Some("status"),
        Some(
            "browser_status" | "runtime_status" | "snapshot" | "diff" | "extract_many"
            | "observe_many" | "read" | "grep" | "wait_event" | "wait_until" | "wait" | "capture"
            | "screenshot" | "pdf",
        ) => true,
        _ => false,
    }
}
pub fn allows_dialog_policy(op: &str, args: &Value) -> bool {
    let Some(policy) = args.get("dialog_policy") else {
        return true;
    };
    if policy.as_object().is_none_or(|o| o.len() != 1) {
        return false;
    }
    let leave = policy["mode"] == "accept_beforeunload";
    match op {
        "tabs" => args["action"] == "close" && leave,
        "act" | "navigate" => {
            leave
                || policy["mode"] == "defer"
                || policy["accept_confirm_contains"]
                    .as_str()
                    .map(str::trim)
                    .is_some_and(|s| !s.is_empty() && s.len() <= 1024)
        }
        _ => false,
    }
}
pub fn catalog() -> Vec<Value> {
    let t = json!({"type":"string","minLength":1});
    let path =
        json!({"type":"array","items":{"oneOf":[{"type":"integer","minimum":0},t]},"maxItems":16});
    let leave = json!({"type":"object","properties":{"mode":{"const":"accept_beforeunload"}},"required":["mode"],"additionalProperties":false});
    let policy = json!({"oneOf":[leave,{"type":"object","properties":{"mode":{"const":"defer"}},"required":["mode"],"additionalProperties":false},{"type":"object","properties":{"accept_confirm_contains":{"type":"string","pattern":"\\S","maxLength":1024}},"required":["accept_confirm_contains"],"additionalProperties":false}]});
    let mut step = json!({"op":{"enum":["wait","assert","fill","upload","click","hover","dblclick","scroll","verify_net","extract","work_submit","navigate","type","press","select","read","snapshot"]},
            "ref":t,"value":{"type":"string"},"url":t,"action":{"enum":["goto","reload","back","forward","upload","submit"]},
            "wait_until":{"enum":["load","domcontentloaded"]},"compact":{"type":"boolean"},
            "mode":{"enum":["full","diff"]},"root_selector":t,"require_nonempty":{"type":"boolean"},
            "selector":t,"row_selector":t,"fields":{"type":"object","additionalProperties":t},
            "selectors":{"type":"array","items":t},"match":{"enum":["one","first","all"]},"contains":t,"query":t
    });
    let limits = json!({
            "max_bytes":{"type":"integer","minimum":1,"maximum":536870912},"timeout_ms":{"type":"integer"},"quiet_ms":{"type":"integer"},
            "event":{"enum":["selector_visible","network_match","dom_stable","download_done","popup_opened","target_closed"]},
            "url_contains":t,"status_min":{"type":"integer"},"status_max":{"type":"integer"},"since_seq":{"type":"integer","minimum":0},
            "counter":t,"path":t,"work_key":t,"idempotency_key":{"type":"string","pattern":"^[0-9a-f]{64}$"},
            "endpoint":t,"receipt_url":t,"readback_selector":t,"expected_sha256":{"type":"string","pattern":"^[a-f0-9]{64}$"},
            "images":t,"image_count":{"type":"integer","minimum":1}
    });
    let actions = json!({
                "delta_x":{"type":"number"},"delta_y":{"type":"number"},"frame_path":path,"paths":{"type":"array","minItems":1,"items":t},"verify_mode":{"enum":["files","response","image"]},"endpoint_contains":t,"assert_url":t,"assert_selector":t,"assert_no_dialog":{"type":"boolean"},"dialog_policy":policy});
    if let Some(fields) = step.as_object_mut() {
        for group in [limits, actions] {
            if let Value::Object(m) = group {
                fields.extend(m);
            }
        }
    }
    let items = [
        ("browser_status", true, json!({}), vec![]),
        (
            "tabs",
            false,
            json!({"dialog_policy":leave,"force":{"type":"boolean"},"scope":{"enum":["mine","all"]},"action":{"enum":["list","open","close","claim","release","skip_saved_draft"]},"dialog_id":t,"saved_draft_verified":{"type":"boolean","description":"Only for skip_saved_draft after independently verifying that the server draft is preserved. Supply the exact dialog_id, editor url and owned lease_id."},"target_id":t,"tier":{"enum":["ephemeral","durable"]},"work_key":t,"label":{"type":"string","maxLength":180},"url":t,"lease_id":t}),
            vec!["action"],
        ),
        (
            "snapshot",
            true,
            json!({"lease_id":t,"target_id":t,"frame_path":path,"root_selector":t,"compact":{"type":"boolean"},"mode":{"enum":["full","diff"]}}),
            vec![],
        ),
        (
            "extract_many",
            true,
            json!({"require_nonempty":{"type":"boolean"},"targets":{"type":"array","minItems":1,"maxItems":8,"items":{"type":"object","properties":{"lease_id":t,"target_id":t,"frame_path":path}}},"lease_id":t,"target_id":t,"timeout_ms":{"type":"integer","minimum":1,"maximum":60000,"default":15000},"match":{"enum":["one","first","all"],"default":"one"},"row_selector":t,"selector":t,"fields":{"type":"object","additionalProperties":t},"max_bytes":{"type":"integer","minimum":1,"maximum":1048576},"dedupe_by":t,"contains":t,"frame_path":path,"leases":{"type":"array","items":t,"minItems":1,"maxItems":8,"uniqueItems":true},"selectors":{"type":"array","items":t}}),
            vec![],
        ),
        (
            "read",
            true,
            json!({"lease_id":t,"target_id":t,"frame_path":path,"root_selector":t,"require_nonempty":{"type":"boolean"}}),
            vec![],
        ),
        (
            "navigate",
            false,
            json!({"lease_id":t,"url":t,"wait_until":{"enum":["load","domcontentloaded"],"default":"load"},"dialog_policy":policy,"action":{"enum":["goto","reload","back","forward"]}}),
            vec!["lease_id", "action"],
        ),
        (
            "act",
            false,
            json!({"lease_id":t,"ref":t,"dialog_policy":policy,"counter":t,"frame_path":path,"kind":{"enum":["click","fill","type","select","press","hover","dblclick","scroll"]},"delta_x":{"type":"number"},"delta_y":{"type":"number"},"value":{"type":"string"}}),
            vec!["lease_id", "kind", "ref"],
        ),
        (
            "run_plan",
            false,
            json!({"lease_id":t,"steps":{"maxItems":64,"type":"array","minItems":1,"items":{"type":"object","properties":step,"required":["op"]}}}),
            vec!["lease_id", "steps"],
        ),
        (
            "wait_event",
            true,
            json!({"lease_id":t,"target_id":t,"frame_path":path,"timeout_ms":{"type":"integer"},"quiet_ms":{"type":"integer"},"selector":t,"ref":t,"max_bytes":{"type":"integer","minimum":1,"maximum":536870912},"url_contains":t,"status_min":{"type":"integer"},"status_max":{"type":"integer"},"since_seq":{"type":"integer","minimum":0},"event":{"enum":["popup_opened","target_closed","selector_visible","network_match","dom_stable","download_done"]}}),
            vec!["event"],
        ),
        (
            "work_item",
            false,
            json!({"action":{"enum":["prepare","submit","status","reconcile"]},"work_key":t,"ref":t,"frame_path":path,"readback_selector":t,"receipt_url":t,"expected_sha256":{"type":"string","pattern":"^[a-f0-9]{64}$"},"lease_id":t,"endpoint":t,"idempotency_key":{"type":"string","pattern":"^[0-9a-f]{64}$"}}),
            vec!["action", "work_key", "idempotency_key"],
        ),
        (
            "transfer",
            false,
            json!({"lease_id":t,"action":{"enum":["upload","download"]},"ref":t,"path":t,"paths":{"type":"array","minItems":1,"items":t},"verify_mode":{"enum":["files","response","image"]},"endpoint_contains":t,"frame_path":path,"endpoint":t,"max_bytes":{"type":"integer","minimum":1,"maximum":536870912},"url_contains":t,"timeout_ms":{"type":"integer"},"images":t,"image_count":{"type":"integer","minimum":1}}),
            vec!["lease_id", "action", "ref"],
        ),
        (
            "capture",
            false,
            json!({"lease_id":t,"target_id":t,"format":{"enum":["screenshot","pdf"]},"path":t}),
            vec!["format"],
        ),
    ];
    items.into_iter().map(|(name,ro,mut properties,required)|{properties["task_id"]=t.clone();json!({"name":name,"annotations":{"readOnlyHint":ro},"inputSchema":{"type":"object","properties":properties,"required":required,"additionalProperties":false}})}).collect()
}
pub fn advertised(core_only: bool) -> Vec<Value> {
    let mut tools = catalog();
    if !core_only {
        for (legacy, destination) in ALIASES {
            if legacy == destination {
                continue;
            }
            let ro = readonly(&json!({"method":"tools/call","params":{"name":legacy}}))
                && !matches!(legacy, "pdf" | "screenshot" | "history");
            tools.push(json!({"name":legacy,"description":format!("Legacy routing to {destination}"),"inputSchema":{"type":"object","additionalProperties":true},"annotations":{"readOnlyHint":ro}}));
        }
    }
    tools
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn leave_policy_scope() {
        let a = json!({"action":"close","dialog_policy":{"mode":"accept_beforeunload"}});
        for op in ["tabs", "act", "navigate"] {
            assert!(allows_dialog_policy(op, &a));
        }
        for op in [
            "cleanup",
            "work_item",
            "workspace_cleanup",
            "run_plan",
            "transfer",
        ] {
            assert!(!allows_dialog_policy(op, &a));
        }
        for action in ["open", "list", "claim", "release"] {
            assert!(!allows_dialog_policy(
                "tabs",
                &json!({"action":action,"dialog_policy":a["dialog_policy"]})
            ));
        }
        for bad in [
            Value::Null,
            json!({"mode":"accept_beforeunload","extra":true}),
            json!({"mode":"defer"}),
            json!({"accept_confirm_contains":"ok"}),
        ] {
            assert!(!allows_dialog_policy(
                "tabs",
                &json!({"action":"close","dialog_policy":bad})
            ));
        }
        assert!(!readonly(
            &json!({"method":"tools/call","params":{"name":"tabs","arguments":a}})
        ));
    }
    #[test]
    fn claim_is_a_write() {
        assert!(!readonly(
            &json!({"method":"tools/call","params":{"name":"tabs","arguments":{"action":"claim","target_id":"target"}}})
        ));
    }
    #[test]
    fn task_scope_schema() {
        for tool in catalog() {
            let schema = &tool["inputSchema"];
            assert_eq!(
                schema["properties"]["task_id"],
                json!({"type":"string","minLength":1})
            );
            assert_eq!(schema["additionalProperties"], false);
            let mut request = json!({"method":"tools/call","params":{"name":tool["name"],"arguments":{"action":"list"}}});
            let before = readonly(&request);
            request["params"]["arguments"]["task_id"] = json!(uuid::Uuid::new_v4().to_string());
            assert_eq!(before, readonly(&request));
        }
    }
    #[test]
    fn compatibility() {
        let all = advertised(false);
        assert_eq!(advertised(true).len(), 12);
        for core_only in [true, false] {
            let tools = advertised(core_only);
            assert!(!tools.iter().any(|t| t["name"] == "evaluate"));
            assert!(tools.iter().any(|t| t["name"] == "run_plan"));
        }
        assert_eq!(canonical("evaluate"), "evaluate");
        for (alias, _) in ALIASES {
            assert_eq!(all.iter().filter(|t| t["name"] == alias).count(), 1)
        }
        let check = |name: &str, args: Value| {
            readonly(&json!({"method":"tools/call","params":{"name":name,"arguments":args}}))
        };
        assert!(check("workspace_cleanup", json!({"action":"inventory"})));
        for action in ["check", "finish", "begin"] {
            assert!(!check("workspace_cleanup", json!({"action":action})));
        }
        assert!(check("history", json!({})));
        for n in ["capture", "pdf", "screenshot"] {
            assert!(check(n, json!({})));
            assert!(!check(n, json!({"path":"out"})));
            assert!(!check(n, json!({"options":{"outputPath":"out"}})));
        }
    }
    #[test]
    fn wire() -> Result<()> {
        let s = json!({"title":"테스트日本語"});
        let b = frame(&s)?;
        assert_eq!(receive(&mut &b[..])?, s);
        for bytes in [&b[..3], &b[..b.len() - 1], &[255; 4], &[1, 0, 0, 0, 255]] {
            assert!(receive(&mut &bytes[..]).is_err())
        }
        Ok(())
    }
    #[test]
    fn aliases() {
        let c = catalog();
        assert_eq!(c.len(), 12);
        for (old, n) in ALIASES {
            assert_eq!(canonical(old), n);
            assert!(n == "session.drain_and_cleanup" || c.iter().any(|t| t["name"] == n));
        }
    }
    #[test]
    fn no_mutating_replay() {
        for n in [
            "run",
            "run_plan",
            "act",
            "tabs",
            "navigate",
            "evaluate",
            "transfer",
            "work_item",
            "unknown",
        ] {
            assert!(!readonly(
                &json!({"method":"tools/call","params":{"name":n,"arguments":{"action":"submit","readOnlyHint":true}}})
            ));
        }
    }
}
