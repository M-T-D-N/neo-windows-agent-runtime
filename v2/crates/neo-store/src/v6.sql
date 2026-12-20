-- Audit records must survive pruning their source leases. Validate new
-- receipts at insertion, while the original active lease still exists.
CREATE TABLE IF NOT EXISTS forced_closures(
 lease_id TEXT PRIMARY KEY, target_id TEXT NOT NULL,
 browser_generation INTEGER NOT NULL, confirmed_ms INTEGER NOT NULL
);
CREATE TEMP TABLE receipts AS SELECT * FROM forced_closures;
DROP TRIGGER IF EXISTS lease_INSERT;
DROP TRIGGER IF EXISTS lease_UPDATE;
DROP TABLE forced_closures;
CREATE TABLE leases_v6 (
 lease_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
 tier TEXT NOT NULL CHECK(tier IN ('ephemeral','durable')),
 work_key TEXT, target_id TEXT NOT NULL, browser_generation INTEGER NOT NULL,
 last_safe_url TEXT NOT NULL,
 dirty_state TEXT NOT NULL CHECK(dirty_state IN ('clean','dirty','unknown')),
 state TEXT NOT NULL CHECK(state IN ('active','parked','expired','closed','released')),
 created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL, label TEXT
);
INSERT INTO leases_v6 SELECT lease_id,task_id,tier,work_key,target_id,browser_generation,
 last_safe_url,dirty_state,state,created_at_ms,updated_at_ms,label FROM leases;
DROP TABLE leases;
ALTER TABLE leases_v6 RENAME TO leases;
CREATE UNIQUE INDEX idx_active_work_key ON leases(work_key) WHERE work_key IS NOT NULL AND state='active';
CREATE INDEX idx_leases_task_state ON leases(task_id,state);
CREATE INDEX terminal_age ON leases(updated_at_ms) WHERE state IN ('closed','expired','released');
CREATE TABLE forced_closures(
 lease_id TEXT PRIMARY KEY, target_id TEXT NOT NULL,
 browser_generation INTEGER NOT NULL, confirmed_ms INTEGER NOT NULL
);
INSERT INTO forced_closures SELECT * FROM receipts;
DROP TABLE receipts;
CREATE TRIGGER receipt_guard BEFORE INSERT ON forced_closures
WHEN NOT EXISTS(SELECT 1 FROM leases WHERE lease_id=NEW.lease_id AND target_id=NEW.target_id
 AND browser_generation=NEW.browser_generation AND state='active' AND dirty_state<>'clean')
BEGIN SELECT RAISE(ABORT,'invalid close receipt'); END;
CREATE TRIGGER receipt_keep BEFORE DELETE ON forced_closures
BEGIN SELECT RAISE(ABORT,'close history'); END;
CREATE TRIGGER receipt_fixed BEFORE UPDATE ON forced_closures
BEGIN SELECT RAISE(ABORT,'close history'); END;
