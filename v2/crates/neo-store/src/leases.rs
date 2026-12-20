use super::*;
use sqlx::Row;
#[derive(Clone, Debug, PartialEq)]
pub struct Lease {
    pub id: String,
    pub task: String,
    pub tier: String,
    pub work: Option<String>,
    pub label: Option<String>,
    pub target: String,
    pub generation: i64,
    pub url: String,
    pub dirty: String,
    pub state: String,
}
fn check_fields(url: &str, dirty: &str) -> Result<()> {
    if url == "about:blank" && matches!(dirty, "clean" | "dirty" | "unknown") {
        return Ok(());
    }
    let u = url::Url::parse(url)?;
    ensure!(
        matches!(u.scheme(), "http" | "https")
            && u.host_str().is_some()
            && u.username().is_empty()
            && u.password().is_none()
            && !url.contains(['@', '\\'])
            && !url.chars().any(|c| c.is_control() || c.is_whitespace()),
        "unsafe URL"
    );
    ensure!(
        matches!(dirty, "clean" | "dirty" | "unknown"),
        "invalid lease state"
    );
    let q = url.split_once(['?', '#']).map_or("", |(_, s)| s);
    ensure!(
        !q.split(['?', '#', '&', ';'])
            .any(|f| f.split('=').next().is_some_and(|key| key.contains('%')))
            && !q.split(['?', '#', '&', ';']).any(|field| {
                matches!(
                    field
                        .split('=')
                        .next()
                        .unwrap_or_default()
                        .to_ascii_lowercase()
                        .as_str(),
                    "token"
                        | "code"
                        | "key"
                        | "password"
                        | "secret"
                        | "access_token"
                        | "api_key"
                        | "refresh_token"
                )
            }),
        "unsafe query"
    );
    Ok(())
}
pub fn valid_label(label: &str) -> bool {
    label.chars().count() <= 180 && !label.chars().any(char::is_control)
}
impl Store {
    pub async fn insert_lease(&mut self, l: &Lease) -> Result<()> {
        check_fields(&l.url, &l.dirty)?;
        ensure!(
            valid_id(&l.id)
                && valid_id(&l.task)
                && valid_id(&l.target)
                && l.generation > 0
                && l.state == "active"
                && matches!(l.tier.as_str(), "ephemeral" | "durable")
                && l.label.as_deref().is_none_or(valid_label)
                && l.work.as_deref().is_none_or(valid_work),
            "invalid lease"
        );
        let mut tx = self.db.begin_with("BEGIN IMMEDIATE").await?;
        // BEGIN IMMEDIATE keeps this conflict check and the insert indivisible.
        // The safety trigger otherwise reports all violations as "unsafe lease".
        let taken: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM leases WHERE lease_id=? OR (state='active' AND
             (work_key=? OR (target_id=? AND browser_generation=?))))",
        )
        .bind(&l.id)
        .bind(&l.work)
        .bind(&l.target)
        .bind(l.generation)
        .fetch_one(&mut *tx)
        .await?;
        ensure!(!taken, "CONFLICT");
        sqlx::query("INSERT INTO leases(lease_id,task_id,tier,work_key,target_id,browser_generation,last_safe_url,dirty_state,state,created_at_ms,updated_at_ms,label) VALUES(?,?,?,?,?,?,?,?, 'active',?9,?9,?10)")
    .bind(&l.id).bind(&l.task).bind(&l.tier).bind(&l.work).bind(&l.target).bind(l.generation).bind(&l.url).bind(&l.dirty).bind(now()).bind(&l.label).execute(&mut *tx).await?;
        tx.commit().await?;
        Ok(())
    }
    pub async fn list_leases(&mut self, task: &str) -> Result<Vec<Lease>> {
        self.fetch_leases(Some(task), None).await
    }
    async fn fetch_leases(&mut self, task: Option<&str>, g: Option<i64>) -> Result<Vec<Lease>> {
        let rows = sqlx::query("SELECT * FROM leases WHERE (?1 IS NULL OR task_id=?1) AND (?2 IS NULL OR (state='active' AND browser_generation=?2)) ORDER BY lease_id")
            .bind(task).bind(g).fetch_all(&mut self.db)
            .await?;
        rows.into_iter()
            .map(|r| {
                Ok(Lease {
                    id: r.try_get("lease_id")?,
                    task: r.try_get("task_id")?,
                    tier: r.try_get("tier")?,
                    label: r.try_get("label")?,
                    work: r.try_get("work_key")?,
                    target: r.try_get("target_id")?,
                    generation: r.try_get("browser_generation")?,
                    url: r.try_get("last_safe_url")?,
                    dirty: r.try_get("dirty_state")?,
                    state: r.try_get("state")?,
                })
            })
            .collect()
    }
    pub async fn update_lease(&mut self, l: &Lease, url: &str, dirty: &str) -> Result<()> {
        check_fields(url, dirty)?;
        self.change_lease(l, "active", url, dirty).await
    }
    pub async fn expire_missing(&mut self, g: i64, missing: &[Lease]) -> Result<()> {
        let mut tx = self.db.begin_with("BEGIN IMMEDIATE").await?;
        let current: i64 = sqlx::query_scalar(
            "SELECT CAST(value AS INTEGER) FROM runtime_meta WHERE key='browser_generation'",
        )
        .fetch_one(&mut *tx)
        .await?;
        ensure!(current == g, "STALE_GENERATION");
        for l in missing {
            ensure!(l.generation == g, "STALE_GENERATION");
            sqlx::query("UPDATE leases SET state='expired',updated_at_ms=? WHERE state='active' AND lease_id=? AND task_id=? AND target_id=? AND browser_generation=?")
             .bind(now()).bind(&l.id).bind(&l.task).bind(&l.target).bind(g).execute(&mut *tx).await?;
        }
        tx.commit().await?;
        Ok(())
    }
    pub async fn released_targets(&mut self, g: i64) -> Result<Vec<String>> {
        Ok(sqlx::query_scalar(
            "SELECT DISTINCT target_id FROM leases WHERE browser_generation=? AND state='released'",
        )
        .bind(g)
        .fetch_all(&mut self.db)
        .await?)
    }
    pub async fn release(&mut self, l: &Lease) -> Result<()> {
        let n=sqlx::query("UPDATE leases SET state='released',updated_at_ms=? WHERE lease_id=? AND task_id=? AND target_id=? AND browser_generation=? AND state='active'
          AND NOT EXISTS(SELECT 1 FROM idempotency_ledger i WHERE i.state IN ('SUBMITTING','NEEDS_RECONCILIATION') AND (i.work_key=leases.work_key OR (leases.work_key IS NULL AND i.owner_task_id=leases.task_id)))")
          .bind(now()).bind(&l.id).bind(&l.task).bind(&l.target).bind(l.generation).execute(&mut self.db).await?;
        ensure!(n.rows_affected() == 1, "SUBMISSION_PRESERVED");
        Ok(())
    }
    pub async fn expire_lease(&mut self, l: &Lease) -> Result<()> {
        self.change_lease(l, "expired", &l.url, &l.dirty).await
    }
    // Only the browser adapter may confirm physical closure. Never infer it from eligibility.
    pub async fn close_lease(&mut self, l: &Lease) -> Result<()> {
        ensure!(l.dirty == "clean", "preserve unresolved content");
        self.change_lease(l, "closed", &l.url, &l.dirty).await
    }
    // Only after an explicit force request and confirmed physical disappearance.
    // Keep the original dirty state, along with the closure receipt, atomically.
    pub async fn confirm_forced_close(&mut self, l: &Lease) -> Result<()> {
        let mut tx = self.db.begin_with("BEGIN IMMEDIATE").await?;
        sqlx::query("INSERT INTO forced_closures VALUES(?,?,?,?)")
            .bind(&l.id)
            .bind(&l.target)
            .bind(l.generation)
            .bind(now())
            .execute(&mut *tx)
            .await?;
        let n=sqlx::query("UPDATE leases SET state='closed',updated_at_ms=? WHERE state='active' AND lease_id=? AND target_id=? AND browser_generation=? AND task_id=? AND dirty_state=? AND dirty_state<>'clean' AND work_key IS ? AND last_safe_url=?")
          .bind(now()).bind(&l.id).bind(&l.target).bind(l.generation).bind(&l.task).bind(&l.dirty).bind(&l.work).bind(&l.url).execute(&mut *tx).await?;
        ensure!(n.rows_affected() == 1, "stale lease");
        tx.commit().await?;
        Ok(())
    }
    async fn change_lease(&mut self, l: &Lease, state: &str, url: &str, dirty: &str) -> Result<()> {
        let n=sqlx::query("UPDATE leases SET last_safe_url=?,dirty_state=?,state=?,updated_at_ms=? WHERE lease_id=? AND task_id=? AND browser_generation=? AND target_id=? AND state='active' AND last_safe_url=? AND dirty_state=? AND tier=? AND work_key IS ?")
    .bind(url).bind(dirty).bind(state).bind(now()).bind(&l.id).bind(&l.task).bind(l.generation).bind(&l.target).bind(&l.url).bind(&l.dirty).bind(&l.tier).bind(&l.work).execute(&mut self.db).await?;
        ensure!(n.rows_affected() == 1, "stale lease");
        Ok(())
    }
}
impl Store {
    pub async fn browser_generation(&mut self, id: &str) -> Result<i64> {
        let mut tx = self.db.begin_with("BEGIN IMMEDIATE").await?;
        let old: Option<String> =
            sqlx::query_scalar("SELECT value FROM runtime_meta WHERE key='browser_identity'")
                .fetch_optional(&mut *tx)
                .await?;
        if old.as_deref() != Some(id) {
            sqlx::query("INSERT INTO runtime_meta VALUES('browser_generation','1',?) ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1,updated_at_ms=excluded.updated_at_ms").bind(now()).execute(&mut *tx).await?;
            sqlx::query("INSERT INTO runtime_meta VALUES('browser_identity',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at_ms=excluded.updated_at_ms").bind(id).bind(now()).execute(&mut *tx).await?;
            sqlx::query("UPDATE leases SET state=CASE tier WHEN 'ephemeral' THEN 'expired' ELSE 'parked' END,updated_at_ms=? WHERE state='active'").bind(now()).execute(&mut *tx).await?;
        }
        let g = sqlx::query_scalar(
            "SELECT CAST(value AS INTEGER) FROM runtime_meta WHERE key='browser_generation'",
        )
        .fetch_one(&mut *tx)
        .await?;
        tx.commit().await?;
        Ok(g)
    }
    pub async fn live_leases(&mut self, g: i64) -> Result<Vec<Lease>> {
        self.fetch_leases(None, Some(g)).await
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn v5_release_history_and_checkpoint() -> Result<()> {
        let path =
            std::env::temp_dir().join(format!("neo-v5-{}-{}.sqlite", std::process::id(), now()));
        let opts = SqliteConnectOptions::new()
            .filename(&path)
            .create_if_missing(true);
        let mut db = SqliteConnection::connect_with(&opts).await?;
        sqlx::raw_sql(include_str!("schema.sql"))
            .execute(&mut db)
            .await?;
        sqlx::raw_sql(include_str!("guards.sql"))
            .execute(&mut db)
            .await?;
        sqlx::raw_sql("ALTER TABLE leases ADD COLUMN label TEXT;
        INSERT INTO leases VALUES('L','T','durable','W','A',1,'about:blank','unknown','active',1,2,'작업');
        INSERT INTO leases VALUES('P','T','durable',NULL,'B',1,'about:blank','dirty','parked',3,4,'보존');
        INSERT INTO leases VALUES('C','T','ephemeral',NULL,'C',1,'about:blank','dirty','closed',5,unixepoch()*1000,'closed');
        CREATE TABLE forced_closures(lease_id TEXT PRIMARY KEY REFERENCES leases(lease_id),target_id TEXT NOT NULL,browser_generation INTEGER NOT NULL,confirmed_ms INTEGER NOT NULL);
        INSERT INTO forced_closures VALUES('C','C',1,6);
        INSERT INTO idempotency_ledger VALUES(lower(hex(zeroblob(32))),'W','T','PREPARED',NULL,NULL,NULL,'{}',1);
        PRAGMA user_version=5;").execute(&mut db).await?;
        db.close().await?;
        let mut s = Store::open(&path).await?;
        let wal = path.with_extension("sqlite-wal");
        assert_eq!(std::fs::metadata(&wal)?.len(), 0);
        let mut rows = s.list_leases("T").await?;
        rows.sort_by_key(|l| l.target.clone());
        assert_eq!(rows.len(), 3);
        assert_eq!(rows[0].label.as_deref(), Some("작업"));
        assert_eq!(rows[1].label.as_deref(), Some("보존"));
        assert_eq!(rows[2].state, "closed");
        for state in ["SUBMITTING", "NEEDS_RECONCILIATION"] {
            sqlx::query("UPDATE idempotency_ledger SET state=?")
                .bind(state)
                .execute(&mut s.db)
                .await?;
            assert!(s.release(&rows[0]).await.is_err());
            assert!(
                sqlx::query("UPDATE leases SET state='released' WHERE lease_id='L'")
                    .execute(&mut s.db)
                    .await
                    .is_err()
            );
        }
        sqlx::raw_sql("INSERT INTO leases VALUES('X','T','durable',NULL,'X',1,'about:blank','dirty','active',1,2,NULL);
        INSERT INTO forced_closures VALUES('X','X',1,2);
        UPDATE leases SET state='closed' WHERE lease_id='X';
        INSERT INTO leases VALUES('Y','T','durable',NULL,'Y',1,'about:blank','clean','active',1,2,NULL);
        UPDATE leases SET state='expired' WHERE lease_id='Y';
        INSERT INTO leases VALUES('Z','T','durable','Z','Z',1,'about:blank','unknown','active',1,2,NULL);
        UPDATE leases SET state='released' WHERE lease_id='Z';").execute(&mut s.db).await?;
        assert_eq!(s.list_leases("T").await?.len(), 6);
        s.drain().await?;
        assert!(!wal.exists() || std::fs::metadata(wal)?.len() == 0);
        let mut db = SqliteConnection::connect_with(&opts).await?;
        let counts:(i64,i64,i64)=sqlx::query_as("SELECT (SELECT count(*) FROM leases),(SELECT count(*) FROM forced_closures),(SELECT count(*) FROM idempotency_ledger)").fetch_one(&mut db).await?;
        assert_eq!(counts, (3, 2, 1));
        assert!(
            sqlx::query("DELETE FROM forced_closures")
                .execute(&mut db)
                .await
                .is_err()
        );
        assert!(
            sqlx::query("PRAGMA foreign_key_check")
                .fetch_all(&mut db)
                .await?
                .is_empty()
        );
        db.close().await?;
        std::fs::remove_file(path)?;
        Ok(())
    }

    #[tokio::test]
    async fn v4_upgrade_preserves_leases_and_guards() -> Result<()> {
        let path =
            std::env::temp_dir().join(format!("neo-v4-{}-{}.sqlite", std::process::id(), now()));
        let mut db = SqliteConnection::connect_with(
            &SqliteConnectOptions::new()
                .filename(&path)
                .create_if_missing(true),
        )
        .await?;
        sqlx::raw_sql(include_str!("schema.sql"))
            .execute(&mut db)
            .await?;
        sqlx::raw_sql(include_str!("guards.sql"))
            .execute(&mut db)
            .await?;
        sqlx::raw_sql("INSERT INTO leases VALUES('L','T','durable','W','A',1,'about:blank','dirty','active',1,2);
          INSERT INTO leases VALUES('P','T','ephemeral',NULL,'B',1,'about:blank','clean','closed',3,unixepoch()*1000);
          CREATE TRIGGER lease_INSERT BEFORE INSERT ON leases BEGIN SELECT RAISE(ABORT,'old insert'); END;
          CREATE TRIGGER lease_UPDATE BEFORE UPDATE ON leases BEGIN SELECT RAISE(ABORT,'old update'); END;
          PRAGMA user_version=4;").execute(&mut db).await?;
        db.close().await?;
        let mut store = Store::open(&path).await?;
        let v: i64 = sqlx::query_scalar("PRAGMA user_version")
            .fetch_one(&mut store.db)
            .await?;
        assert_eq!(v, 6);
        let rows = store.list_leases("T").await?;
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].dirty, "dirty");
        assert_eq!(rows[1].state, "closed");
        assert!(rows.iter().all(|l| l.label.is_none()));
        let mut l = rows[0].clone();
        l.id = "N".into();
        l.target = "C".into();
        l.work = None;
        for bad in ["x".repeat(181), "a\0".into(), "\u{85}".into(), "\n".into()] {
            l.label = Some(bad.clone());
            assert!(store.insert_lease(&l).await.is_err());
            assert!(sqlx::query("INSERT INTO leases VALUES('N','T','durable',NULL,'C',1,'about:blank','clean','active',0,0,?)").bind(bad).execute(&mut store.db).await.is_err());
        }
        l.label = Some("가".repeat(180));
        store.insert_lease(&l).await?;
        store.db.close().await?;
        let mut again = Store::open(&path).await?;
        assert_eq!(again.list_leases("T").await?[1], l);
        again.db.close().await?;
        std::fs::remove_file(path)?;
        Ok(())
    }
    #[tokio::test]
    async fn expire_inventory_atomic() -> Result<()> {
        let mut db = Store::open(Path::new(":memory:")).await?;
        let g = db.browser_generation("test").await?;
        let l = Lease {
            id: "L1".into(),
            task: "T".into(),
            tier: "durable".into(),
            label: None,
            work: Some("work".into()),
            target: "T1".into(),
            generation: g,
            url: "about:blank".into(),
            dirty: "dirty".into(),
            state: "active".into(),
        };
        db.insert_lease(&l).await?;
        let mut stale = l.clone();
        stale.generation += 1;
        assert!(db.expire_missing(g, &[l.clone(), stale]).await.is_err());
        assert_eq!(db.live_leases(g).await?.len(), 1);
        db.expire_missing(g, &[l]).await?;
        let all = db.list_leases("T").await?;
        assert_eq!(all[0].dirty, "dirty");
        assert_eq!(all[0].state, "expired");
        Ok(())
    }
    #[tokio::test]
    async fn encoded_values_and_blank() -> Result<()> {
        let mut s = Store::open(Path::new(":memory:")).await?;
        for (n, url) in [
            "about:blank",
            "https://example.invalid/search?q=%ED%95%9C%EA%B8%80&v=%E5%AD%97",
        ]
        .into_iter()
        .enumerate()
        {
            check_fields(url, "clean")?;
            sqlx::query(
                "INSERT INTO leases VALUES(?1,'a','ephemeral',NULL,?1,1,?2,'clean','active',0,0,NULL)",
            )
            .bind(n.to_string())
            .bind(url)
            .execute(&mut s.db)
            .await?;
        }
        for url in [
            "about:blank#x",
            "https://example.invalid/?q=%ED&%74oken=abc",
            "https://example.invalid/?%63ode=abc",
        ] {
            assert!(check_fields(url, "clean").is_err());
            assert!(
                sqlx::query("UPDATE leases SET last_safe_url=?")
                    .bind(url)
                    .execute(&mut s.db)
                    .await
                    .is_err()
            );
        }
        Ok(())
    }
    #[tokio::test]
    async fn guards_and_crud() -> Result<()> {
        let mut s = Store::open(Path::new(":memory:")).await?;
        let mut l = Lease {
            id: "L-1".into(),
            task: "owner".into(),
            tier: "durable".into(),
            label: None,
            work: Some("A".into()),
            target: "T1".into(),
            generation: 1,
            url: "https://example.invalid/?lang=ko".into(),
            dirty: "clean".into(),
            state: "active".into(),
        };
        s.insert_lease(&l).await?;
        let mut b = l.clone();
        b.id = "L-2".into();
        b.target = "T2".into();
        assert!(s.insert_lease(&b).await.is_err());
        let direct = "INSERT INTO leases SELECT 'L-2',task_id,tier,?, 'T2',browser_generation,?,dirty_state,state,created_at_ms,updated_at_ms,label FROM leases WHERE lease_id='L-1'";
        assert!(
            sqlx::query(direct)
                .bind("A")
                .bind(&l.url)
                .execute(&mut s.db)
                .await
                .is_err()
        );
        for bad in [
            "user:pass@example.invalid",
            "example.invalid/?token=x",
            "example.invalid/?CoDE=x",
            "example.invalid/?key=x",
            "example.invalid/?PASSWORD=x",
            "example.invalid/?a=1&secret=x",
            "example.invalid/?%74oken=x",
        ] {
            let u = format!("https://{bad}");
            assert!(check_fields(&u, "clean").is_err());
            assert!(s.update_lease(&l, &u, "clean").await.is_err());
            assert!(
                sqlx::query(direct)
                    .bind("B")
                    .bind(&u)
                    .execute(&mut s.db)
                    .await
                    .is_err()
            );
            assert!(
                sqlx::query("UPDATE leases SET last_safe_url=?")
                    .bind(&u)
                    .execute(&mut s.db)
                    .await
                    .is_err()
            );
        }
        assert!(s.list_leases("other").await?.is_empty());
        s.update_lease(&l, &l.url, "dirty").await?;
        assert!(s.close_lease(&l).await.is_err());
        l.dirty = "dirty".into();
        assert!(s.close_lease(&l).await.is_err());
        s.expire_lease(&l).await?;
        s.insert_lease(&b).await?;
        s.close_lease(&b).await?;
        assert_eq!(
            s.list_leases("owner")
                .await?
                .iter()
                .map(|l| l.state.as_str())
                .collect::<Vec<_>>(),
            ["expired", "closed"]
        );
        Ok(())
    }
}
