use super::*;

// Never serialize the raw policy, a prompt answer, or an unfiltered message.
#[derive(Clone)]
enum Rule {
    Accept(String),
    AcceptBeforeUnload,
    Defer,
}
#[derive(Default, Clone)]
pub(crate) struct Policy(Arc<std::sync::Mutex<Option<(String, Rule)>>>);
pub(crate) struct Arm<'a>(&'a Policy);
impl Drop for Arm<'_> {
    fn drop(&mut self) {
        if let Ok(mut v) = self.0.0.lock() {
            *v = None;
        }
    }
}
impl Policy {
    pub(crate) fn arm<'a>(&'a self, sid: &str, args: &Value) -> Result<Arm<'a>> {
        let rule = if let Some(v) = args.get("dialog_policy") {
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
        };
        let mut slot = self
            .0
            .lock()
            .map_err(|_| anyhow::anyhow!("POLICY_UNAVAILABLE"))?;
        ensure!(slot.is_none(), "POLICY_BUSY");
        *slot = rule.map(|r| (sid.to_owned(), r));
        Ok(Arm(self))
    }
    fn handle(&self, sid: &str, kind: &str, message: &str) -> &'static str {
        let rule = self
            .0
            .lock()
            .ok()
            .and_then(|mut slot| slot.take())
            .filter(|(id, _)| id == sid)
            .map(|(_, r)| r);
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
        if handled == "deferred" {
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
    fn close_and_failed_ack_converge_without_claiming_acceptance() {
        for closed_first in [true, false] {
            let mut page = Page::default();
            let prior = page.clone();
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
    }
    #[test]
    fn beforeunload_is_one_shot_and_session_scoped() -> Result<()> {
        let p = Policy::default();
        let args = json!({"dialog_policy":{"mode":"accept_beforeunload"}});
        for (sid, kind, outcome) in [
            ("a", "beforeunload", "accepted"),
            ("b", "beforeunload", "dismissed"),
            ("a", "confirm", "dismissed"),
            ("a", "prompt", "dismissed"),
        ] {
            let _arm = p.arm("a", &args)?;
            assert_eq!(p.handle(sid, kind, "leave"), outcome);
            assert_eq!(p.handle("a", "beforeunload", "leave"), "dismissed");
        }
        {
            let _unused = p.arm("a", &args)?;
        }
        assert_eq!(p.handle("a", "beforeunload", "leave"), "dismissed");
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
            assert_eq!(p.handle(sid, kind, msg), "dismissed");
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
