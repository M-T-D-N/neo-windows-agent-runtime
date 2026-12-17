PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;

CREATE TABLE runtime_meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL,
  updated_at_ms INTEGER NOT NULL
); -- browser_generation, browser_pid, browser_create_time_100ns, ws_port

CREATE TABLE leases (
  lease_id TEXT PRIMARY KEY,              -- short handle e.g. 'L-01'
  task_id TEXT NOT NULL,                  -- Codex/AGY conversation UUID
  tier TEXT NOT NULL CHECK (tier IN ('ephemeral', 'durable')),
  work_key TEXT,                          -- NULL for ephemeral; e.g. 'note:ep32'
  target_id TEXT NOT NULL,                -- CDP TargetID
  browser_generation INTEGER NOT NULL,
  last_safe_url TEXT NOT NULL,            -- credential-stripped URL only
  dirty_state TEXT NOT NULL CHECK (dirty_state IN ('clean', 'dirty', 'unknown')),
  state TEXT NOT NULL CHECK (state IN ('active', 'parked', 'expired', 'closed')),
  created_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL
);
CREATE UNIQUE INDEX idx_active_work_key ON leases(work_key) WHERE work_key IS NOT NULL AND state = 'active';
CREATE INDEX idx_leases_task_state ON leases(task_id, state);

CREATE TABLE idempotency_ledger (
  idempotency_key TEXT PRIMARY KEY,       -- SHA256(site|account|channel|content_hash|attachments_hash|epoch)
  work_key TEXT NOT NULL,
  owner_task_id TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('PREPARED', 'SUBMITTING', 'NEEDS_RECONCILIATION', 'VERIFIED', 'FAILED_SAFE')),
  remote_object_id TEXT,                  -- saved draft/post URL or server ID
  http_status INTEGER,
  readback_sha256 TEXT,                   -- Read-after-Write content digest
  evidence_json TEXT NOT NULL,
  updated_at_ms INTEGER NOT NULL
);
CREATE INDEX idx_ledger_work ON idempotency_ledger(work_key, state);
