//! Creates an offline Windows crash fixture, exclusively in an empty test namespace.
use anyhow::{Result, ensure};
use neo_store::{Lease, Store};
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<()> {
    let mut args = std::env::args().skip(1);
    let name = args.next().ok_or_else(|| anyhow::anyhow!("name"))?;
    let task = args.next().ok_or_else(|| anyhow::anyhow!("task"))?;
    ensure!(
        name.starts_with("neo-broker-test-")
            && name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-'),
        "namespace"
    );
    let root = std::path::PathBuf::from(std::env::var("NEO_STATE_DIR")?).join(name);
    std::fs::create_dir(&root)?;
    let mut db = Store::open(&root.join("broker.sqlite")).await?;
    for (id, tier, dirty) in [
        ("A", "ephemeral", "clean"),
        ("B", "ephemeral", "dirty"),
        ("C", "durable", "clean"),
        ("D", "durable", "dirty"),
        ("E", "ephemeral", "unknown"),
        ("F", "ephemeral", "clean"),
    ] {
        db.insert_lease(&Lease {
            id: id.into(),
            task: if id == "F" {
                "other-task".into()
            } else {
                task.clone()
            },
            tier: tier.into(),
            work: (tier == "durable").then(|| format!("phase1:{id}")),
            target: format!("T-{id}"),
            generation: 1,
            url: "https://example.invalid/".into(),
            dirty: dirty.into(),
            state: "active".into(),
        })
        .await?;
    }
    db.drain().await
}
