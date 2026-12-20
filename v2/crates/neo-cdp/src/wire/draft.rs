use super::*;

// The timestamp is normally masked in listings. Match the original locally
// and retain only the classification, never the unfiltered dialog message.
fn saved_prompt(message: &str) -> bool {
    if message.len() > 256 {
        return false;
    }
    let text = message.split_whitespace().collect::<Vec<_>>().join(" ");
    let Some(prefix) = text.strip_suffix(" 저장된 글이 있습니다. 이어서 작성하시겠습니까?")
    else {
        return false;
    };
    let date = prefix.strip_suffix('에').unwrap_or(prefix).trim();
    let date = date
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(date);
    let date = date.replace("오전", " ").replace("오후", " ");
    if !date
        .chars()
        .all(|c| c.is_ascii_digit() || " .-/:년월일시분초".contains(c))
    {
        return false;
    }
    let fields: Vec<_> = date
        .split(|c: char| !c.is_ascii_digit())
        .filter(|s| !s.is_empty())
        .map(|s| s.parse::<u32>().unwrap_or(u32::MAX))
        .collect();
    matches!(
        fields.as_slice(),
        [2000..=2100, 1..=12, 1..=31, 0..=23, 0..=59]
            | [2000..=2100, 1..=12, 1..=31, 0..=23, 0..=59, 0..=59]
    )
}

fn editor(raw: &str, fixture: bool) -> bool {
    let Ok(u) = url::Url::parse(raw) else {
        return false;
    };
    if u.as_str() != raw
        || !u.username().is_empty()
        || u.password().is_some()
        || u.path() != "/manage/newpost/"
        || u.query().is_some()
        || u.fragment().is_some()
    {
        return false;
    }
    let host = u.host_str().unwrap_or_default();
    (fixture && host == "127.0.0.1" && u.scheme() == "http" && u.port().is_some())
        || (u.scheme() == "https"
            && u.port().is_none()
            && host
                .strip_suffix(".tistory.com")
                .is_some_and(|s| !s.is_empty() && !s.contains('.')))
}

impl Page {
    pub(super) fn identify_draft(&mut self, data: &Value) {
        if self.kind == "page"
            && data["type"] == "confirm"
            && data["frameId"] == self.id
            && data["hasBrowserHandler"] == true
            && data["message"].as_str().is_some_and(saved_prompt)
            && let Some(url) = data["url"].as_str().filter(|s| editor(s, true))
        {
            self.last_dialog["dialog_id"] = json!(Uuid::new_v4().to_string());
            self.last_dialog["url"] = json!(url);
            self.last_dialog["saved_draft_prompt"] = json!(true);
        }
    }

    pub(super) fn reserve_dismissal(&mut self, sid: &str, a: &Value) -> bool {
        let d = &mut self.last_dialog;
        if self.state != SessionState::Ready
            || self.session != sid
            || sid.is_empty()
            || !self.dialog_pending
            || !matches!(d["handled"].as_str(), Some("deferred" | "manual"))
            || d["type"] != "confirm"
            || d["saved_draft_prompt"] != true
            || d["dialog_id"] != a["dialog_id"]
            || d["url"] != self.url
            || d["url"] != a["url"]
            || self.id != a["target"]
        {
            return false;
        }
        d["handled"] = json!("dismissal_sent");
        true
    }
}

impl Link {
    pub(crate) async fn skip_saved_draft(&self, page: &Page, a: &Value) -> Result<Value> {
        let id = a["dialog_id"].as_str().context("INVALID_PARAMS")?;
        let url = a["url"].as_str().context("INVALID_PARAMS")?;
        ensure!(
            a["saved_draft_verified"] == true
                && a.as_object().is_some_and(|obj| obj.keys().all(|k| matches!(
                    k.as_str(),
                    "task_id"
                        | "lease_id"
                        | "action"
                        | "dialog_id"
                        | "url"
                        | "saved_draft_verified"
                ))),
            "INVALID_PARAMS"
        );
        ensure!(
            editor(url, neo_protocol::local::Config::parse()?.test_pipe()),
            "DIALOG_MISMATCH"
        );
        let request = json!({"target":page.id,"dialog_id":id,"url":url});
        self.send(&page.session, "Neo.skipSavedDraft", request)
            .await?;
        let ok = self
            .wait(2000, |t| {
                let p = t.get(&page.id)?;
                let d = &p.last_dialog;
                if p.session != page.session || d["dialog_id"] != id {
                    return Some(false);
                }
                (!p.dialog_pending).then(|| d["handled"] == "dismissed" && p.url == url)
            })
            .await
            .unwrap_or(false);
        ensure!(ok, "DIALOG_OUTCOME_UNKNOWN");
        Ok(json!({"dismissed":true,"dialog_pending":false,"dialog_id":id,"target_id":page.id}))
    }
}

#[test]
fn saved_prompt_is_narrow() {
    assert!(saved_prompt(
        "[2026-12-19 07:51:00] 저장된 글이 있습니다.\n이어서 작성하시겠습니까?"
    ));
    assert!(saved_prompt(
        "2026. 12. 19. 오전 7:51에 저장된 글이 있습니다. 이어서 작성하시겠습니까?"
    ));
    for extra in ["삭제", "이탈", "결제", "인증", "discard", "로그인"] {
        assert!(!saved_prompt(&format!(
            "{extra} [2026-12-19 07:51] 저장된 글이 있습니다. 이어서 작성하시겠습니까?"
        )));
    }
    assert!(editor("https://example.tistory.com/manage/newpost/", false));
    for url in [
        "https://example.tistory.com.invalid/manage/newpost/",
        "http://example.tistory.com/manage/newpost/",
        "https://example.tistory.com/manage/newpost/?delete",
        "http://127.0.0.1:8080/manage/newpost/",
    ] {
        assert!(!editor(url, false));
    }
}
