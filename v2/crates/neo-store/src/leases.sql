CREATE UNIQUE INDEX IF NOT EXISTS unique_live_target ON leases(browser_generation,target_id) WHERE state='active';
CREATE TRIGGER IF NOT EXISTS lease_INSERT BEFORE INSERT ON leases
WHEN (NEW.label IS NOT NULL AND (
 typeof(NEW.label)<>'text' OR length(NEW.label)>180 OR instr(NEW.label,char(0))>0
 OR NEW.label GLOB ('*['||char(1)||'-'||char(31)||char(127)||'-'||char(159)||']*')))
 OR NEW.browser_generation<1 OR (NEW.last_safe_url NOT LIKE 'http%://_%' AND NEW.last_safe_url<>'about:blank')
 OR instr(NEW.last_safe_url,'@')>0 OR instr(NEW.last_safe_url,char(92))>0
 OR instr(NEW.last_safe_url,' ')>0 OR instr(NEW.last_safe_url,char(0))>0
 OR EXISTS(WITH RECURSIVE parts(s) AS (
 SELECT replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')||'&'
 UNION ALL SELECT substr(s,instr(s,'&')+1) FROM parts WHERE instr(s,'&')>0
 ) SELECT 1 FROM parts WHERE s<>'' AND substr(s,1,instr(s,'&')-1) LIKE '%\%%' ESCAPE '\'
 AND instr(s,'%') < instr(substr(s,1,instr(s,'&')-1)||'=','=')
 AND s<>replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')||'&')
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&token=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&code=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&key=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&password=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&secret=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&access_token=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&api_key=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&refresh_token=')>0
 OR EXISTS(SELECT 1 FROM forced_closures WHERE lease_id=NEW.lease_id)
 OR NEW.state<>'active' OR EXISTS(SELECT 1 FROM leases WHERE lease_id=NEW.lease_id OR (state='active' AND (work_key=NEW.work_key OR (target_id=NEW.target_id AND browser_generation=NEW.browser_generation))))
BEGIN SELECT RAISE(ABORT,'unsafe lease'); END;
CREATE TRIGGER IF NOT EXISTS lease_UPDATE BEFORE UPDATE ON leases
WHEN NEW.label IS NOT OLD.label OR (NEW.label IS NOT NULL AND (
 typeof(NEW.label)<>'text' OR length(NEW.label)>180 OR instr(NEW.label,char(0))>0
 OR NEW.label GLOB ('*['||char(1)||'-'||char(31)||char(127)||'-'||char(159)||']*')))
 OR NEW.browser_generation<1 OR (NEW.last_safe_url NOT LIKE 'http%://_%' AND NEW.last_safe_url<>'about:blank')
 OR instr(NEW.last_safe_url,'@')>0 OR instr(NEW.last_safe_url,char(92))>0
 OR instr(NEW.last_safe_url,' ')>0 OR instr(NEW.last_safe_url,char(0))>0
 OR EXISTS(WITH RECURSIVE parts(s) AS (
 SELECT replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')||'&'
 UNION ALL SELECT substr(s,instr(s,'&')+1) FROM parts WHERE instr(s,'&')>0
 ) SELECT 1 FROM parts WHERE s<>'' AND substr(s,1,instr(s,'&')-1) LIKE '%\%%' ESCAPE '\'
 AND instr(s,'%') < instr(substr(s,1,instr(s,'&')-1)||'=','=')
 AND s<>replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')||'&')
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&token=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&code=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&key=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&password=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&secret=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&access_token=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&api_key=')>0
 OR instr(lower(replace(replace(replace(NEW.last_safe_url,'?','&'),'#','&'),';','&')),'&refresh_token=')>0
 OR OLD.lease_id<>NEW.lease_id OR OLD.task_id<>NEW.task_id OR OLD.target_id<>NEW.target_id
 OR OLD.browser_generation<>NEW.browser_generation OR OLD.work_key IS NOT NEW.work_key OR OLD.tier<>NEW.tier
 OR (NEW.state='released' AND (OLD.state<>'active' OR EXISTS(
   SELECT 1 FROM idempotency_ledger WHERE state IN ('SUBMITTING','NEEDS_RECONCILIATION')
    AND (work_key=OLD.work_key OR (OLD.work_key IS NULL AND owner_task_id=OLD.task_id)))))
 OR OLD.state IN ('closed','expired','released') OR (NEW.state='closed' AND OLD.dirty_state<>'clean' AND NOT EXISTS(
   SELECT 1 FROM forced_closures WHERE lease_id=OLD.lease_id AND target_id=OLD.target_id AND browser_generation=OLD.browser_generation
 ))
BEGIN SELECT RAISE(ABORT,'unsafe lease'); END;
