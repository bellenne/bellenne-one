CREATE TABLE designer_jobs_new (
 id INTEGER PRIMARY KEY, account_id INTEGER, lead_id INTEGER, order_number TEXT NOT NULL, order_key TEXT NOT NULL,
 mode TEXT NOT NULL CHECK(mode IN ('test','production')), request_id TEXT, spec_hash TEXT NOT NULL,
 raw_spec TEXT, config TEXT NOT NULL, route TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('waiting_spec','queued','processing','publishing','retry_wait','recovery','finalizing','finished','cancelled')),
 outcome TEXT CHECK(outcome IN ('success','partial','manual','empty','error')),
 priority INTEGER NOT NULL DEFAULT 0, retry_at INTEGER, generation INTEGER NOT NULL DEFAULT 0,
 worker_id TEXT REFERENCES designer_workers, expires_at INTEGER, stage TEXT, seq INTEGER NOT NULL DEFAULT -1,
 created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
INSERT INTO designer_jobs_new SELECT * FROM designer_jobs;
DROP TABLE designer_jobs;
ALTER TABLE designer_jobs_new RENAME TO designer_jobs;

CREATE UNIQUE INDEX designer_waiting_lead ON designer_jobs(account_id,lead_id)
 WHERE state='waiting_spec' AND mode='production';
CREATE UNIQUE INDEX designer_request ON designer_jobs(account_id,request_id) WHERE mode='production';
CREATE UNIQUE INDEX designer_active_worker ON designer_jobs(worker_id) WHERE state IN ('processing','publishing','recovery');
CREATE INDEX designer_queue ON designer_jobs(mode,state,priority DESC,id);
CREATE INDEX designer_expiry ON designer_jobs(state,expires_at);
CREATE INDEX designer_leads ON designer_jobs(account_id,lead_id);

UPDATE designer_pipeline_routes SET route=json_remove(route,'$.manager')
WHERE json_type(route,'$.manager') IS NOT NULL;

-- Re-read unfinished returns under the new rules. A completed CRM transition stays in history.
CREATE TEMP TABLE pending_returns AS
SELECT j.id, j.account_id, j.lead_id, j.route
FROM designer_jobs j
WHERE j.state='finalizing' AND j.mode='production'
  AND (j.outcome='empty' OR (j.outcome='error' AND EXISTS (
    SELECT 1 FROM designer_job_logs l WHERE l.job_id=j.id AND l.event='invalid_spec'
  )));
INSERT INTO designer_inbox(account_id,lead_id,event_pipeline,event_status)
SELECT DISTINCT account_id,lead_id,json_extract(route,'$.pipeline_id'),json_extract(route,'$.input_status')
FROM pending_returns;
UPDATE designer_jobs SET state='cancelled' WHERE id IN (SELECT id FROM pending_returns);
INSERT INTO designer_job_logs(job_id,event,details)
SELECT id,'cancelled','{"reason":"recheck_spec"}' FROM pending_returns;
UPDATE designer_outbox SET state='cancelled',retry_at=NULL
 WHERE job_id IN (SELECT id FROM pending_returns) AND state!='done';
UPDATE designer_messages SET state='cancelled'
 WHERE job_id IN (SELECT id FROM pending_returns) AND state='pending';
UPDATE designer_incidents SET resolved_at=unixepoch(),reminded_at=NULL
 WHERE job_id IN (SELECT id FROM pending_returns) AND resolved_at IS NULL;
DROP TABLE pending_returns;
