CREATE TABLE designer_outbox (
 id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES designer_jobs, operation TEXT NOT NULL,
 payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
 retry_at INTEGER, checkpoint TEXT, UNIQUE(job_id,operation)
);
CREATE INDEX designer_delivery ON designer_outbox(state,retry_at,id);
CREATE TABLE designer_incidents (
 id INTEGER PRIMARY KEY, job_id INTEGER REFERENCES designer_jobs, code TEXT NOT NULL, opened_at INTEGER DEFAULT (unixepoch()),
 resolved_at INTEGER
);
