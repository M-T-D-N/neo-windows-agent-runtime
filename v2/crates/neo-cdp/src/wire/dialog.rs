use super::*;

// Never serialize the raw policy, a prompt answer, or an unfiltered message.
#[derive(Clone)]
enum Rule {
    Accept(String),
    AcceptBeforeUnload,
    Defer,
}
#[derive(Default, Clone)]
pub(crate) struct Policy(Arc<std::sync::Mutex<Option<Active>>>);
// The outer Option is the lifetime of a local writer. Only the inner
// exception is consumed by the first dialog on that writer's session.
struct Active {
    sid: String,
    rule: Option<Rule>,
}
pub(crate) struct Arm<'a>(&'a Policy);
impl Drop for Arm<'_> {
    fn drop(&mut self) {
        if let Ok(mut v) = self.0.0.lock() {
            *v = None;
        }
    }
}
impl Policy {
    fn parse(args: &Value) -> Result<Option<Rule>> {
        Ok(if let Some(v) = args.get("dialog_policy") {
            ensure!(
                v.as_object().is_some_and(|o| o.len() == 1),
                "INVALID_DIALOG_POLICY"
            );
            if v["mode"] == "accept_beforeunload" {
                Some(Rule::AcceptBeforeUnload)
            } else if v["mode"] == "defer" {
                Some(Rule::Defer)
            } else {
                let s = v["accept_confirm_contains"]
                    .as_str()
                    .map(str::trim)
                    .filter(|s| !s.is_empty() && s.len() <= 1024)
                    .context("INVALID_DIALOG_POLICY")?;
                Some(Rule::Accept(s.into()))
            }
        } else {
            None
        })
    }
    pub(crate) fn set_rule(&self, sid: &str, args: &Value) -> Result<()> {
        let rule = Self::parse(args)?;
        let mut slot = self
            .0
            .lock()
            .map_err(|_| anyhow::anyhow!("POLICY_UNAVAILABLE"))?;
        let active = slot
            .as_mut()
            .filter(|a| a.sid == sid)
            .context("SESSION_DETACHED")?;
        active.rule = rule;
        Ok(())
    }
    pub(crate) fn arm<'a>(&'a self, sid: &str, args: &Value) -> Result<Arm<'a>> {
        let rule = Self::parse(args)?;
        let mut slot = self
            .0
            .lock()
            .map_err(|_| anyhow::anyhow!("POLICY_UNAVAILABLE"))?;
        ensure!(slot.is_none(), "POLICY_BUSY");
        *slot = Some(Active {
            sid: sid.to_owned(),
            rule,
        });
        Ok(Arm(self))
    }
    fn handle(&self, sid: &str, kind: &str, message: &str) -> &'static str {
        let Ok(mut slot) = self.0.lock() else {
            return "manual";
        };
        let Some(active) = slot.as_mut().filter(|a| a.sid == sid) else {
            return "manual";
        };
        let rule = active.rule.take();
        match (kind, rule) {
            ("alert", _) => "accepted",
            ("beforeunload", Some(Rule::AcceptBeforeUnload)) => "accepted",
            ("confirm", Some(Rule::Accept(fragment))) if message.contains(&fragment) => "accepted",
            ("confirm" | "prompt", Some(Rule::Defer)) => "deferred",
            _ => "dismissed",
        }
    }
}

fn masked(raw: &str) -> String {
    let text = raw
        .split_whitespace()
        .take(257)
        .collect::<Vec<_>>()
        .join(" ");
    let lower = text.to_ascii_lowercase();
    // A secret can contain spaces. Never include the suffix after a marker.
    let cut = [
        "password",
        "passcode",
        "passwd",
        "pwd",
        "secret",
        "token",
        "bearer",
        "basic ",
        "authorization",
        "credential",
        "cookie",
        "session",
        "api_key",
        "api-key",
        "apikey",
        "key=",
        "otp",
        "pin:",
        "code=",
        "code:",
        "code ",
        "api key",
        "auth:",
        "pin ",
        "key:",
        "비밀번호",
        "인증",
        "암호",
        "パスワード",
        "認証",
        "@",
        "://",
        "=",
        "%",
        "sk-",
        "ghp_",
        "eyj",
    ]
    .iter()
    .filter_map(|k| lower.find(k))
    .min();
    let prefix = if let Some(i) = cut {
        let safe = text[..i].rsplit_once(' ').map_or("", |(v, _)| v);
        format!("{safe} [masked]")
    } else {
        text
    };
    prefix
        .split_whitespace()
        .map(|s| {
            if s.chars().filter(char::is_ascii_digit).count() >= 4
                || (s.len() >= 20 && s.is_ascii())
            {
                "[masked]"
            } else {
                s
            }
        })
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(256)
        .collect()
}
impl Page {
    pub(crate) fn open_dialog(&mut self, data: &Value) -> Option<bool> {
        let kind = data["type"]
            .as_str()
            .filter(|t| matches!(*t, "alert" | "confirm" | "prompt" | "beforeunload"))
            .unwrap_or("unknown");
        let msg = data["message"].as_str().unwrap_or_default();
        let handled = self.policy.handle(&self.session, kind, msg);
        self.dialog_pending = true;
        self.last_dialog =
            json!({"type":kind,"message":masked(msg),"handled":handled,"seq":self.dialog+1});
        if handled == "manual" {
            self.dialog += 1;
            None
        } else if handled == "deferred" {
            self.dialog += 1;
            self.blocked = self.last_dialog.clone();
            None
        } else {
            Some(handled == "accepted")
        }
    }
    pub(crate) fn dialog_closed(&mut self) {
        self.dialog_pending = false;
    }
    pub(crate) fn ack_dialog(&mut self, ok: bool) {
        // A failed command can arrive after the user already closed the dialog.
        // Only a new opening event may set the pending flag.
        if self.last_dialog["handled"] == "manual" {
            return;
        }
        self.dialog_pending &= !ok;
        self.dialog += 1;
        if !ok {
            self.last_dialog["handled"] = json!("unknown");
        }
        if self.last_dialog["handled"] != "accepted" {
            self.blocked = self.last_dialog.clone();
        }
    }
    pub(crate) fn denied_since(&self, p: &Page) -> Option<Value> {
        let d = &self.blocked;
        if d["seq"].as_u64()? <= p.dialog {
            return None;
        }
        let code = if d["handled"] == "deferred" {
            "DIALOG_DEFERRED"
        } else {
            "DIALOG_BLOCKED"
        };
        Some(
            json!({"code":code,"dialog":d,"dialog_type":d["type"],"handled":d["handled"],"message":d["message"],
            "cancel_ms":self.cancel_ms,"dispatch_us":self.dispatch_us,"post_state":"dialog_opened"}),
        )
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn idle_dialog_belongs_to_chrome() -> Result<()> {
        let mut page = Page::default();
        page.session.push('a');
        for (i, kind) in ["alert", "confirm", "prompt", "beforeunload"]
            .iter()
            .enumerate()
        {
            assert_eq!(
                page.open_dialog(&json!({"type":kind,"message":"token=hidden"})),
                None
            );
            assert!(page.dialog_pending);
            assert_eq!(page.dialog, i as u64 + 1);
            assert_eq!(page.last_dialog["seq"], page.dialog);
            assert_eq!(page.last_dialog["handled"], "manual");
            assert!(!page.last_dialog.to_string().contains("hidden"));
            page.ack_dialog(false);
            assert!(page.dialog_pending);
            page.dialog_closed();
            assert!(!page.dialog_pending);
        }
        let policy = page.policy.clone();
        let arm = policy.arm("a", &Value::Null)?;
        assert_eq!(policy.handle("a", "alert", ""), "accepted");
        assert_eq!(policy.handle("a", "confirm", "Save"), "dismissed");
        policy.set_rule(
            "a",
            &json!({"dialog_policy":{"accept_confirm_contains":"Save"}}),
        )?;
        assert_eq!(policy.handle("b", "confirm", "Save"), "manual");
        assert_eq!(policy.handle("a", "confirm", "Save"), "accepted");
        assert_eq!(policy.handle("a", "confirm", "Save"), "dismissed");
        drop(arm);
        assert_eq!(policy.handle("a", "confirm", "Save"), "manual");
        Ok(())
    }
    #[test]
    fn close_and_failed_ack_converge_without_claiming_acceptance() -> Result<()> {
        for closed_first in [true, false] {
            let mut page = Page::default();
            let prior = page.clone();
            let _arm = prior.policy.arm(&prior.session, &Value::Null)?;
            assert_eq!(page.open_dialog(&json!({"type":"confirm"})), Some(false));
            assert!(page.dialog_pending);
            if closed_first {
                page.dialog_closed();
            }
            page.ack_dialog(false);
            assert_eq!(page.dialog_pending, !closed_first);
            page.dialog_closed();
            assert!(!page.dialog_pending);
            assert_eq!(page.last_dialog["handled"], "unknown");
            assert!(page.denied_since(&prior).is_some());
            assert_eq!(
                page.open_dialog(&json!({"type":"beforeunload"})),
                Some(false)
            );
            assert!(page.dialog_pending);
        }
        Ok(())
    }
    #[test]
    fn beforeunload_is_one_shot_and_session_scoped() -> Result<()> {
        let p = Policy::default();
        let args = json!({"dialog_policy":{"mode":"accept_beforeunload"}});
        for (sid, kind, outcome) in [
            ("a", "beforeunload", "accepted"),
            ("b", "beforeunload", "manual"),
            ("a", "confirm", "dismissed"),
            ("a", "prompt", "dismissed"),
        ] {
            let _arm = p.arm("a", &args)?;
            assert_eq!(p.handle(sid, kind, "leave"), outcome);
            if sid != "a" {
                assert_eq!(p.handle("a", "beforeunload", "leave"), "accepted");
            }
            assert_eq!(p.handle("a", "beforeunload", "leave"), "dismissed");
        }
        {
            let _unused = p.arm("a", &args)?;
        }
        assert_eq!(p.handle("a", "beforeunload", "leave"), "manual");
        Ok(())
    }
    #[test]
    fn confirm_is_scoped_and_consumed() -> Result<()> {
        let p = Policy::default();
        let a = json!({"dialog_policy":{"accept_confirm_contains":"save"}});
        assert!(
            p.arm(
                "a",
                &json!({"dialog_policy":{"accept_confirm_contains":"  "}})
            )
            .is_err()
        );
        for (sid, kind, msg) in [
            ("b", "confirm", "save"),
            ("a", "prompt", "save"),
            ("a", "beforeunload", "save"),
            ("a", "confirm", "other"),
        ] {
            let _arm = p.arm("a", &a)?;
            if sid == "a" {
                assert_eq!(p.handle(sid, kind, msg), "dismissed");
            } else {
                assert_eq!(p.handle(sid, kind, msg), "manual");
                assert_eq!(p.handle("a", "confirm", "save"), "accepted");
            }
            assert_eq!(p.handle("a", "confirm", "save"), "dismissed");
        }
        for s in [
            "token=hide",
            "passWord: hide",
            "https://a:hide@x",
            "OTP hide",
            "암호 hide",
            "Bearer hide",
        ] {
            assert!(!masked(s).contains("hide"));
        }
        Ok(())
    }
}
