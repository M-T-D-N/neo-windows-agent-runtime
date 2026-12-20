//! Only typed events cross the log boundary. Never format a request or error.
use std::{
    fs::{self, OpenOptions},
    io::{self, Write},
    path::{Path, PathBuf},
    sync::{Mutex, OnceLock},
    time::{Instant, SystemTime, UNIX_EPOCH},
};
const LIMIT: u64 = 1 << 20;
static LOG: OnceLock<Mutex<PathBuf>> = OnceLock::new();
#[derive(Debug, Clone, Copy)]
pub(super) enum Event {
    Ready,
    Draining,
    Stopped,
    Rejected,
    DrainFailed,
    RequestFailed,
}

pub(super) fn start(dir: &Path, start: Instant) {
    let _ = LOG.set(Mutex::new(dir.to_owned()));
    record(Event::Ready, start);
}
pub(super) fn record(event: Event, start: Instant) {
    if let Some(log) = LOG.get()
        && let Ok(path) = log.lock()
        && append(&path, event, start, LIMIT).is_err()
    {
        eprintln!("broker log unavailable");
    }
}
fn append(dir: &Path, event: Event, start: Instant, limit: u64) -> io::Result<()> {
    let level = match event {
        Event::Rejected | Event::DrainFailed | Event::RequestFailed => "ERROR",
        _ => "INFO",
    };
    let ms = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis();
    let line = format!(
        "{ms} {level} {event:?} {} {} {}\n",
        env!("CARGO_PKG_VERSION"),
        std::process::id(),
        start.elapsed().as_millis()
    );
    let path = dir.join("broker.log");
    let size = match path.symlink_metadata() {
        Ok(meta) if meta.is_file() => meta.len(),
        Ok(_) => return Err(io::ErrorKind::InvalidInput.into()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => 0,
        Err(e) => return Err(e),
    };
    if size + line.len() as u64 > limit {
        fs::rename(&path, dir.join("broker.log.1"))?;
    }
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)?
        .write_all(line.as_bytes())
}

#[test]
fn bounded_numeric_log() -> io::Result<()> {
    let dir = std::env::temp_dir().join(uuid::Uuid::new_v4().to_string());
    fs::create_dir(&dir)?;
    for _ in 0..40 {
        append(&dir, Event::Rejected, Instant::now(), 160)?;
    }
    assert_eq!(fs::read_dir(&dir)?.count(), 2);
    for n in ["broker.log", "broker.log.1"] {
        let path = dir.join(n);
        let raw = fs::read_to_string(&path)?;
        assert!(!raw.is_empty() && raw.len() <= 160);
        for line in raw.lines() {
            let fields: Vec<_> = line.split_whitespace().collect();
            assert_eq!(fields.len(), 6);
            assert_eq!(
                fields[1..4],
                ["ERROR", "Rejected", env!("CARGO_PKG_VERSION")]
            );
            for i in [0, 4, 5] {
                assert!(fields[i].parse::<u64>().is_ok());
            }
        }
        fs::remove_file(path)?;
    }
    fs::remove_dir(dir)
}
