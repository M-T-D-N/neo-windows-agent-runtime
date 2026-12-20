use anyhow::{Result, bail, ensure};
use serde_json::{Value, json};
use sqlx::{
    Connection, SqliteConnection,
    sqlite::{SqliteConnectOptions, SqliteJournalMode, SqliteSynchronous},
};
use std::path::Path;

mod leases;
pub use leases::{Lease, valid_label};
pub struct Store {
    db: SqliteConnection,
    pub generation: i64,
}
pub struct Job<'a> {
    pub key: &'a str,
    pub work: &'a str,
    pub task: &'a str,
}
impl Job<'_> {
    pub fn valid(&self) -> bool {
        hash(self.key) && valid_work(self.work) && valid_id(self.task)
    }
}
#[derive(Debug)]
pub struct Conflict;
impl std::fmt::Display for Conflict {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "work item conflict")
    }
}
impl std::error::Error for Conflict {}
#[derive(Debug)]
pub struct Barrier;
impl std::fmt::Display for Barrier {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "work barrier rejected")
    }
}
impl std::error::Error for Barrier {}
pub enum Event<'a> {
    Begin,
    Lost,
    Aborted {
        bytes_sent: u64,
    },
    Matched {
        status: u16,
        expected: &'a str,
        actual: &'a str,
        remote: &'a str,
    },
    Found(&'a str),
    Absent(u32),
}
fn hash(s: &str) -> bool {
    s.len() == 64
        && s.bytes()
            .all(|c| c.is_ascii_digit() || matches!(c, b'a'..=b'f'))
}
pub fn valid_work(s: &str) -> bool {
    !s.trim().is_empty() && s.chars().count() <= 180 && !s.chars().any(char::is_control)
}
fn valid_id(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 180
        && s.chars()
            .all(|c| c.is_alphanumeric() || ":_-. ".contains(c))
}
fn now() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as i64
}
impl Store {
    pub async fn open(file: &Path) -> Result<Self> {
        let opts = SqliteConnectOptions::new()
            .filename(file)
            .create_if_missing(true)
            .journal_mode(SqliteJournalMode::Wal)
            .synchronous(SqliteSynchronous::Normal)
            .foreign_keys(true)
            .busy_timeout(std::time::Duration::from_secs(5));
        let mut db = SqliteConnection::connect_with(&opts).await?;
        let mut tx = db.begin_with("BEGIN IMMEDIATE").await?;
        let version: i64 = sqlx::query_scalar("PRAGMA user_version")
            .fetch_one(&mut *tx)
            .await?;
        ensure!((0..=6).contains(&version), "unsupported schema");
        if version == 0 {
            let ddl = include_str!("schema.sql")
                .split_once("CREATE TABLE")
                .ok_or_else(|| anyhow::anyhow!("schema"))?
                .1;
            sqlx::raw_sql(&format!("CREATE TABLE{ddl}"))
                .execute(&mut *tx)
                .await?;
            sqlx::raw_sql(include_str!("guards.sql"))
                .execute(&mut *tx)
                .await?;
        }
        if version < 5 {
            sqlx::query("ALTER TABLE leases ADD COLUMN label TEXT")
                .execute(&mut *tx)
                .await?;
        }
        if version < 6 {
            sqlx::raw_sql(include_str!("v6.sql"))
                .execute(&mut *tx)
                .await?;
            sqlx::raw_sql(include_str!("leases.sql"))
                .execute(&mut *tx)
                .await?;
            sqlx::query("PRAGMA user_version=6")
                .execute(&mut *tx)
                .await?;
        }
        let count:i64=sqlx::query_scalar("SELECT count(*) FROM sqlite_master WHERE type='trigger' AND name IN ('initial_guard','transition_guard','immutable_history','lease_INSERT','lease_UPDATE','receipt_guard','receipt_keep','receipt_fixed')").fetch_one(&mut *tx).await?;
        ensure!(count == 8, "missing guard");
        let generation:i64=sqlx::query_scalar("INSERT INTO runtime_meta VALUES('broker_generation','1',?) ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER)+1,updated_at_ms=excluded.updated_at_ms RETURNING CAST(value AS INTEGER)").bind(now()).fetch_one(&mut *tx).await?;
        sqlx::query("UPDATE idempotency_ledger SET state='NEEDS_RECONCILIATION',updated_at_ms=? WHERE state='SUBMITTING'").bind(now()).execute(&mut *tx).await?;
        tx.commit().await?;
        let mut store = Self { db, generation };
        store.maintain().await?;
        Ok(store)
    }
    pub async fn status(&mut self, j: &Job<'_>) -> Result<(String, Option<String>)> {
        let row=sqlx::query_as("SELECT state,remote_object_id FROM idempotency_ledger WHERE idempotency_key=? AND work_key=? AND owner_task_id=?")
 .bind(j.key).bind(j.work).bind(j.task).fetch_one(&mut self.db).await?;
        Ok(row)
    }
    pub async fn prepare(&mut self, j: &Job<'_>) -> Result<()> {
        ensure!(j.valid(), "invalid key");
        let mut tx = self.db.begin_with("BEGIN IMMEDIATE").await?;
        let exists: bool = sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM idempotency_ledger WHERE idempotency_key=?)",
        )
        .bind(j.key)
        .fetch_one(&mut *tx)
        .await?;
        ensure!(!exists, Conflict);
        sqlx::query("INSERT INTO idempotency_ledger(idempotency_key,work_key,owner_task_id,state,evidence_json,updated_at_ms) VALUES(?,?,?,'PREPARED','{}',?)")
 .bind(j.key).bind(j.work).bind(j.task).bind(now()).execute(&mut *tx).await?;
        tx.commit().await?;
        Ok(())
    }
    pub async fn transition(&mut self, j: &Job<'_>, e: Event<'_>) -> Result<()> {
        let mut tx = self.db.begin_with("BEGIN IMMEDIATE").await?;
        let state:String=sqlx::query_scalar("SELECT state FROM idempotency_ledger WHERE idempotency_key=? AND work_key=? AND owner_task_id=?").bind(j.key).bind(j.work).bind(j.task).fetch_one(&mut *tx).await?;
        let mut status = None;
        let mut remote = None;
        let mut digest = None;
        let (next, proof) = match (state.as_str(), e) {
            ("PREPARED", Event::Begin) => {
                let count:i64=sqlx::query_scalar("SELECT count(*) FROM idempotency_ledger WHERE work_key=? AND state IN ('SUBMITTING','NEEDS_RECONCILIATION')").bind(j.work).fetch_one(&mut *tx).await?;
                ensure!(count == 0, Barrier);
                ("SUBMITTING", json!({}))
            }
            ("SUBMITTING", Event::Lost) => ("NEEDS_RECONCILIATION", json!({"lost":true})),
            ("SUBMITTING", Event::Aborted { bytes_sent: 0 }) => (
                "FAILED_SAFE",
                json!({"bytes_sent":0,"pre_dispatch_abort":true}),
            ),
            (
                "SUBMITTING",
                Event::Matched {
                    status: s,
                    expected,
                    actual,
                    remote: r,
                },
            ) if (200..300).contains(&s) && hash(expected) && expected == actual && valid_id(r) => {
                status = Some(s as i64);
                remote = Some(r);
                digest = Some(actual);
                ("VERIFIED", json!({"expected":expected}))
            }
            ("NEEDS_RECONCILIATION", Event::Found(r)) if valid_id(r) => {
                remote = Some(r);
                ("VERIFIED", json!({"found":true}))
            }
            ("NEEDS_RECONCILIATION", Event::Absent(n)) if n >= 2 => {
                ("FAILED_SAFE", json!({"consecutive_absences":n}))
            }
            _ => bail!(Barrier),
        };
        let n=sqlx::query("UPDATE idempotency_ledger SET state=?,remote_object_id=?,http_status=?,readback_sha256=?,evidence_json=?,updated_at_ms=? WHERE idempotency_key=? AND owner_task_id=? AND work_key=? AND state=?")
 .bind(next).bind(remote).bind(status).bind(digest).bind(proof.to_string()).bind(now()).bind(j.key).bind(j.task).bind(j.work).bind(state).execute(&mut *tx).await?;
        ensure!(n.rows_affected() == 1, "stale operation");
        tx.commit().await?;
        Ok(())
    }
    // Recheck inside the target actor. A candidate list cannot authorize a close.
    pub async fn pending_submission(&mut self, task: &str, work: &str) -> Result<bool> {
        Ok(sqlx::query_scalar(
            "SELECT EXISTS(SELECT 1 FROM idempotency_ledger WHERE owner_task_id=?1
             AND work_key=?2 AND state IN ('SUBMITTING','NEEDS_RECONCILIATION'))",
        )
        .bind(task)
        .bind(work)
        .fetch_one(&mut self.db)
        .await?)
    }

    pub async fn summary(&mut self, task: &str) -> Result<Value> {
        // One SQLite snapshot for counts, candidates and preservation reasons.
        let text:String=sqlx::query_scalar(
            "WITH live AS (SELECT * FROM leases WHERE task_id=?1 AND state='active'),
             pending AS (SELECT work_key,state FROM idempotency_ledger
                         WHERE owner_task_id=?1 AND state IN ('SUBMITTING','NEEDS_RECONCILIATION')),
             clean AS (SELECT lease_id,work_key FROM live WHERE tier='ephemeral' AND dirty_state='clean')
             SELECT json_object(
                'active',(SELECT count(*) FROM live),
                'clean_ephemeral',(SELECT count(*) FROM clean),
                'reconcile',(SELECT count(*) FROM pending WHERE state='NEEDS_RECONCILIATION'),
                'submitting',(SELECT count(*) FROM pending WHERE state='SUBMITTING'),
                'eligible_ids',json((SELECT json_group_array(lease_id) FROM clean
                    WHERE NOT EXISTS(SELECT 1 FROM pending WHERE pending.work_key=clean.work_key))),
                'preserved',json((SELECT json_group_array(json_object('lease_id',lease_id,'reason',state))
                    FROM (SELECT DISTINCT lease_id,state FROM clean JOIN pending USING(work_key)))))"
        ).bind(task).fetch_one(&mut self.db).await?;
        let mut v: Value = serde_json::from_str(&text)?;
        v["broker_generation"] = json!(self.generation);
        v["browser_attached"] = json!(false);
        Ok(v)
    }
    async fn maintain(&mut self) -> Result<()> {
        sqlx::query(
            "DELETE FROM leases WHERE state IN ('closed','expired','released') AND updated_at_ms<?",
        )
        .bind(now() - 30_i64 * 86400000)
        .execute(&mut self.db)
        .await?;
        let (busy, _, _): (i64, i64, i64) = sqlx::query_as("PRAGMA wal_checkpoint(TRUNCATE)")
            .fetch_one(&mut self.db)
            .await?;
        ensure!(busy == 0, "checkpoint busy");
        Ok(())
    }
    pub async fn drain(mut self) -> Result<()> {
        self.maintain().await?;
        self.db.close().await?;
        Ok(())
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[tokio::test]
    async fn ownership_and_recovery() -> Result<()> {
        let mut s = Store::open(Path::new(":memory:")).await?;
        let j = Job {
            key: &"d".repeat(64),
            work: "work",
            task: "owner",
        };
        s.prepare(&j).await?;
        assert!(
            sqlx::query("DELETE FROM idempotency_ledger")
                .execute(&mut s.db)
                .await
                .is_err()
        );
        assert!(
            sqlx::query("UPDATE idempotency_ledger SET owner_task_id='other',state='SUBMITTING'")
                .execute(&mut s.db)
                .await
                .is_err()
        );
        s.transition(&j, Event::Begin).await?;
        s.transition(&j, Event::Lost).await?;
        s.transition(&j, Event::Found("draft-1")).await?;
        assert_eq!(
            s.status(&j).await?,
            ("VERIFIED".into(), Some("draft-1".into()))
        );
        assert!(s.transition(&j, Event::Begin).await.is_err());
        Ok(())
    }
    #[tokio::test]
    async fn ledger() -> Result<()> {
        let mut s = Store::open(Path::new(":memory:")).await?;
        let a = Job {
            task: "first",
            work: "작업 A",
            key: &"a".repeat(64),
        };
        let b = Job {
            task: "second",
            work: a.work,
            key: &"b".repeat(64),
        };
        let c = Job {
            task: "first",
            work: "作業 B",
            key: &"c".repeat(64),
        };
        for j in [&a, &b, &c] {
            s.prepare(j).await?;
            assert!(s.prepare(j).await.is_err_and(|e| e.is::<Conflict>()));
        }
        assert!(s.status(&Job { task: "other", ..a }).await.is_err());
        assert!(s.transition(&a, Event::Lost).await.is_err());
        assert!(
            sqlx::query("UPDATE idempotency_ledger SET state='VERIFIED'")
                .execute(&mut s.db)
                .await
                .is_err()
        );
        s.transition(&a, Event::Begin).await?;
        assert!(s.transition(&b, Event::Begin).await.is_err());
        assert!(
            s.transition(&a, Event::Aborted { bytes_sent: 1 })
                .await
                .is_err()
        );
        assert!(
            s.transition(
                &a,
                Event::Matched {
                    status: 200,
                    expected: a.key,
                    actual: b.key,
                    remote: "o"
                }
            )
            .await
            .is_err()
        );
        s.transition(&a, Event::Lost).await?;
        assert!(s.transition(&a, Event::Absent(1)).await.is_err());
        for proof in [
            json!({"consecutive_absences":"2"}),
            json!({"consecutive_absences":1}),
            json!({"consecutive_absences":2.2}),
            json!({}),
        ] {
            assert!(sqlx::query("UPDATE idempotency_ledger SET state='FAILED_SAFE',evidence_json=? WHERE idempotency_key=?").bind(proof.to_string()).bind(a.key).execute(&mut s.db).await.is_err());
        }
        assert!(s.transition(&b, Event::Begin).await.is_err());
        s.transition(&c, Event::Begin).await?;
        s.transition(
            &c,
            Event::Matched {
                status: 201,
                expected: c.key,
                actual: c.key,
                remote: "o",
            },
        )
        .await?;
        assert!(s.transition(&c, Event::Begin).await.is_err());
        s.transition(&a, Event::Absent(2)).await?;
        s.transition(&b, Event::Begin).await?;
        s.transition(&b, Event::Aborted { bytes_sent: 0 }).await?;
        Ok(())
    }
}
