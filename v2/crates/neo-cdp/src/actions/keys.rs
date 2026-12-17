use super::*;
pub(super) fn parse(input: &str) -> Result<[Value; 2]> {
    let (prefix, name) = if input == "+" {
        ("", "+")
    } else if let Some(s) = input.strip_suffix("++") {
        ensure!(!s.is_empty(), "INVALID_KEY");
        (s, "+")
    } else {
        input.rsplit_once('+').unwrap_or(("", input))
    };
    ensure!(
        (!input.starts_with('+') || input == "+") && !prefix.ends_with('+'),
        "INVALID_KEY"
    );
    let parts = prefix.split_terminator('+');
    let mut modifiers = 0;
    for m in parts {
        let bit = match m.to_ascii_lowercase().as_str() {
            "ctrl" | "control" => 2,
            "alt" => 1,
            "shift" => 8,
            "meta" => 4,
            _ => bail!("INVALID_KEY"),
        };
        ensure!(modifiers & bit == 0, "INVALID_KEY");
        modifiers |= bit;
    }
    let (key, code, vk, text) = match name {
        "Space" | " " => (" ".into(), "Space".into(), 32, " ".into()),
        "Enter" => ("Enter".into(), "Enter".into(), 13, "\r".into()),
        s if s.len() == 1 && s.as_bytes()[0].is_ascii_alphanumeric() => {
            let c = s.as_bytes()[0].to_ascii_uppercase();
            let prefix = if c.is_ascii_digit() { "Digit" } else { "Key" };
            let key = if modifiers & 8 != 0 {
                s.to_ascii_uppercase()
            } else {
                s.to_ascii_lowercase()
            };
            (key.clone(), format!("{prefix}{}", char::from(c)), c, key)
        }
        s if s.starts_with('F') => {
            let n = s[1..]
                .parse::<u8>()
                .ok()
                .filter(|n| (1..=12).contains(n) && s == format!("F{n}"))
                .context("INVALID_KEY")?;
            (s.into(), s.into(), 111 + n, String::new())
        }
        s if s.len() == 1 && s.as_bytes()[0].is_ascii_punctuation() => {
            let (pair, code, vk) = [
                ("/?", "Slash", 191),
                ("-_", "Minus", 189),
                ("=+", "Equal", 187),
                (".>", "Period", 190),
                (",<", "Comma", 188),
                (";:", "Semicolon", 186),
                ("'\"", "Quote", 222),
                ("[{", "BracketLeft", 219),
                ("]}", "BracketRight", 221),
                ("\\|", "Backslash", 220),
                ("\x60~", "Backquote", 192),
            ]
            .into_iter()
            .find(|(pair, _, _)| pair.contains(s))
            .context("INVALID_KEY")?;
            if pair.ends_with(s) {
                modifiers |= 8;
            }
            let index = usize::from(modifiers & 8 != 0);
            let key = pair[index..index + 1].to_string();
            (key.clone(), code.into(), vk, key)
        }
        s => {
            let vk = match s {
                "Tab" => 9,
                "Escape" => 27,
                "Backspace" => 8,
                "Delete" => 46,
                "Home" => 36,
                "End" => 35,
                "PageUp" => 33,
                "PageDown" => 34,
                "ArrowLeft" => 37,
                "ArrowRight" => 39,
                "ArrowUp" => 38,
                "ArrowDown" => 40,
                _ => bail!("INVALID_KEY"),
            };
            (s.into(), s.into(), vk, String::new())
        }
    };
    let mut down = json!({"type":"rawKeyDown","modifiers":modifiers,"code":code,"key":key,"windowsVirtualKeyCode":vk,"nativeVirtualKeyCode":vk,"text":""});
    let mut up = down.clone();
    up["type"] = json!("keyUp");
    if modifiers & 7 == 0 && !text.is_empty() {
        down["type"] = json!("keyDown");
        down["text"] = json!(text);
    }
    Ok([down, up])
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn modifiers_and_standard_keys() -> Result<()> {
        for key in [
            "Enter",
            "Space",
            " ",
            "Tab",
            "Escape",
            "Backspace",
            "Delete",
            "Home",
            "End",
            "PageUp",
            "PageDown",
            "ArrowLeft",
            "ArrowRight",
            "ArrowUp",
            "ArrowDown",
            "a",
            "c",
            "v",
            "Z",
            "0",
            "9",
        ] {
            let [down, up] = parse(&format!("Alt+Ctrl+Shift+Meta+{key}"))?;
            assert_eq!(down["modifiers"], 15);
            assert_eq!(up["type"], "keyUp");
            assert_eq!(down["text"], "");
            assert_eq!(down["nativeVirtualKeyCode"], up["windowsVirtualKeyCode"]);
        }
        for (k, m) in [
            ("Ctrl+a", 2),
            ("Control+Enter", 2),
            ("Shift+Enter", 8),
            ("Meta+Enter", 4),
            ("Alt+0", 1),
        ] {
            assert_eq!(parse(k)?[0]["modifiers"], m)
        }
        assert_eq!(parse(" ")?[0]["text"], " ");
        for symbol in r##"/?-_=+.,;:'"[]\~"##.chars() {
            assert_eq!(parse(&symbol.to_string())?[0]["key"], symbol.to_string());
        }
        assert_eq!(parse("Ctrl+/")?[0]["modifiers"], 2);
        assert_eq!(parse("Shift+?")?[0]["key"], "?");
        assert_eq!(parse("Ctrl++")?[0]["modifiers"], 10);
        for n in 1..=12 {
            assert_eq!(
                parse(&format!("F{n}"))?[0]["windowsVirtualKeyCode"],
                111 + n
            );
        }
        for bad in ["", "Ctrl+", "Ctrl+Control+a", "Win+X", "aa", "F555"] {
            assert!(parse(bad).is_err());
        }
        Ok(())
    }
}
