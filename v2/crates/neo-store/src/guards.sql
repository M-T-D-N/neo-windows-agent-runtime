CREATE UNIQUE INDEX IF NOT EXISTS single_pending_work ON idempotency_ledger(work_key)
 WHERE state IN ('SUBMITTING','NEEDS_RECONCILIATION');
CREATE TRIGGER IF NOT EXISTS initial_guard BEFORE INSERT ON idempotency_ledger
WHEN length(NEW.idempotency_key) IS NOT 64 OR NEW.idempotency_key GLOB '*[^a-f0-9]*'
 OR length(NEW.work_key) NOT BETWEEN 1 AND 180 OR length(NEW.owner_task_id)=0
 OR NEW.evidence_json <> '{}' OR NEW.state <> 'PREPARED' OR EXISTS(SELECT 1 FROM idempotency_ledger WHERE idempotency_key=NEW.idempotency_key)
 OR NEW.remote_object_id IS NOT NULL OR NEW.http_status IS NOT NULL OR NEW.readback_sha256 IS NOT NULL
BEGIN SELECT RAISE(ABORT,'invalid initial state'); END;
CREATE TRIGGER IF NOT EXISTS immutable_history BEFORE DELETE ON idempotency_ledger
BEGIN SELECT RAISE(ABORT,'ledger history'); END;
CREATE TRIGGER IF NOT EXISTS transition_guard BEFORE UPDATE ON idempotency_ledger
WHEN NOT COALESCE(
 NEW.work_key=OLD.work_key AND NEW.owner_task_id=OLD.owner_task_id AND NEW.idempotency_key=OLD.idempotency_key
 AND json_valid(NEW.evidence_json) AND (
 (OLD.state='PREPARED' AND NEW.state='SUBMITTING'
  AND NOT EXISTS(SELECT 1 FROM idempotency_ledger WHERE work_key=NEW.work_key AND state IN ('NEEDS_RECONCILIATION','SUBMITTING')))
 OR (OLD.state='SUBMITTING' AND NEW.state='NEEDS_RECONCILIATION')
 OR (OLD.state='SUBMITTING' AND NEW.state='FAILED_SAFE' AND json_type(NEW.evidence_json,'$.bytes_sent')='integer' AND json_extract(NEW.evidence_json,'$.bytes_sent')=0
     AND json_type(NEW.evidence_json,'$.pre_dispatch_abort')='true')
 OR (OLD.state='SUBMITTING' AND NEW.state='VERIFIED' AND NEW.http_status BETWEEN 200 AND 299
  AND length(NEW.remote_object_id)>0 AND length(NEW.readback_sha256)=64 AND NEW.readback_sha256 NOT GLOB '*[^a-f0-9]*'
  AND NEW.readback_sha256=json_extract(NEW.evidence_json,'$.expected'))
 OR (OLD.state='NEEDS_RECONCILIATION' AND NEW.state='VERIFIED' AND length(NEW.remote_object_id)>0
  AND json_type(NEW.evidence_json,'$.found')='true')
 OR (OLD.state='NEEDS_RECONCILIATION' AND NEW.state='FAILED_SAFE'
  AND json_type(NEW.evidence_json,'$.consecutive_absences')='integer'
  AND json_extract(NEW.evidence_json,'$.consecutive_absences') BETWEEN 2 AND 4294967295)
 ),0)
BEGIN SELECT RAISE(ABORT,'illegal transition'); END;
