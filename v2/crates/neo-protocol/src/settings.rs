use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use std::{env, path::PathBuf, sync::OnceLock};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    pub browser_exe: PathBuf,
    pub profile_dir: PathBuf,
    pub state_dir: PathBuf,
    pub pipe_name: Option<String>,
    #[serde(default)]
    pub core_only: bool,
    #[serde(default = "defaults")]
    pub allowed_publishers: Vec<String>,
    pub browser_sha256: Option<String>,
}
fn defaults() -> Vec<String> {
    vec!["Felafax, Inc.".into()]
}
fn parse(raw: &str) -> Result<Settings> {
    let s: Settings = toml::from_str(raw.trim_start_matches('\u{feff}'))
        .map_err(|_| anyhow::anyhow!("INVALID_TOML"))?;
    ensure!(
        [&s.browser_exe, &s.profile_dir, &s.state_dir]
            .iter()
            .all(|p| p.is_absolute())
            && s.state_dir != s.profile_dir,
        "absolute distinct roots required"
    );
    ensure!(
        !s.allowed_publishers.is_empty()
            && s.allowed_publishers.iter().all(|p| !p.trim().is_empty()),
        "empty publisher"
    );
    if let Some(pin) = &s.browser_sha256 {
        ensure!(
            pin.len() == 64 && pin.bytes().all(|b| b.is_ascii_hexdigit()),
            "INVALID_PIN"
        );
    }
    Ok(s)
}
fn load() -> Result<Option<Settings>> {
    let args: Vec<_> = env::args_os().collect();
    let mut matches = args.iter().enumerate().filter(|(_, v)| *v == "--config");
    let path = if let Some((i, _)) = matches.next() {
        ensure!(matches.next().is_none(), "duplicate config");
        Some(args.get(i + 1).context("missing config")?.clone())
    } else {
        env::var_os("NEO_CONFIG")
    };
    let Some(path) = path else { return Ok(None) };
    let path = PathBuf::from(path);
    ensure!(path.is_absolute(), "absolute config required");
    ensure!(
        !args.iter().any(|a| [
            "--profile-dir",
            "--browser-exe",
            "--browser-sha256",
            "--state-dir",
            "--pipe-name",
            "--core-only"
        ]
        .iter()
        .any(|k| a == *k)),
        "conflicting config overrides"
    );
    Ok(Some(parse(&std::fs::read_to_string(path)?)?))
}
pub fn current() -> Result<Option<&'static Settings>> {
    static SETTINGS: OnceLock<Option<Settings>> = OnceLock::new();
    if SETTINGS.get().is_none() {
        let _ = SETTINGS.set(load()?);
    }
    Ok(SETTINGS.get().and_then(Option::as_ref))
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn strict_settings() -> Result<()> {
        let raw = "browser_exe='D:/네오 설치/chrome.exe'\nprofile_dir='D:/profile'\nstate_dir='D:/state'\n";
        let s = parse(raw)?;
        assert_eq!(s.allowed_publishers, defaults());
        assert!(!s.core_only);
        for bad in [
            "allowed_publishers=[]",
            "browser_sha256='00'",
            "unknown=5",
            "core_only='true'",
            "state_dir='relative'",
        ] {
            assert!(parse(&format!("{raw}{bad}")).is_err());
        }
        assert!(parse(&raw.replace("D:/state", "relative")).is_err());
        Ok(())
    }
}
