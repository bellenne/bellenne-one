CREATE TABLE designer_jobs (
 id INTEGER PRIMARY KEY, account_id INTEGER, lead_id INTEGER, order_number TEXT NOT NULL, order_key TEXT NOT NULL,
 mode TEXT NOT NULL CHECK(mode IN ('test','production')), request_id TEXT, spec_hash TEXT NOT NULL,
 raw_spec TEXT, config TEXT NOT NULL, route TEXT NOT NULL,
 state TEXT NOT NULL CHECK(state IN ('queued','processing','publishing','retry_wait','recovery','finalizing','finished','cancelled')),
 outcome TEXT CHECK(outcome IN ('success','partial','manual','empty','error')),
 priority INTEGER NOT NULL DEFAULT 0, retry_at INTEGER, generation INTEGER NOT NULL DEFAULT 0,
 worker_id TEXT REFERENCES designer_workers, expires_at INTEGER, stage TEXT, seq INTEGER NOT NULL DEFAULT -1,
 created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE UNIQUE INDEX designer_request ON designer_jobs(account_id,request_id) WHERE mode='production';
CREATE UNIQUE INDEX designer_active_worker ON designer_jobs(worker_id) WHERE state IN ('processing','publishing','recovery');
CREATE INDEX designer_queue ON designer_jobs(mode,state,priority DESC,id);
CREATE INDEX designer_expiry ON designer_jobs(state,expires_at);
CREATE INDEX designer_leads ON designer_jobs(account_id,lead_id);
CREATE TABLE designer_job_items (
 job_id INTEGER NOT NULL REFERENCES designer_jobs, position INTEGER NOT NULL, layout TEXT NOT NULL,
 result TEXT, result_number INTEGER, PRIMARY KEY(job_id,position), UNIQUE(job_id,result_number)
);
CREATE TABLE designer_inbox (
 id INTEGER PRIMARY KEY, account_id INTEGER NOT NULL, lead_id INTEGER NOT NULL, event_key TEXT,
 event_pipeline INTEGER, event_status INTEGER,
 state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, due INTEGER NOT NULL DEFAULT 0,
 job_id INTEGER REFERENCES designer_jobs, error TEXT, UNIQUE(account_id,lead_id,event_key)
);
CREATE INDEX designer_pending_inbox ON designer_inbox(state,due,id);
CREATE TABLE designer_order_locks (
 mode TEXT NOT NULL, order_number TEXT NOT NULL COLLATE NOCASE, job_id INTEGER NOT NULL UNIQUE REFERENCES designer_jobs,
 PRIMARY KEY(mode,order_number)
);
CREATE TABLE designer_operations (
 job_id INTEGER NOT NULL REFERENCES designer_jobs, operation TEXT NOT NULL, key TEXT NOT NULL,
 generation INTEGER NOT NULL, worker_id TEXT NOT NULL, body_hash TEXT NOT NULL, response TEXT NOT NULL,
 PRIMARY KEY(job_id,operation,key)
);
CREATE TABLE designer_job_logs (
 id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES designer_jobs, event TEXT NOT NULL, details TEXT NOT NULL,
 created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX designer_history ON designer_job_logs(job_id,id);
