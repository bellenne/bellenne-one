CREATE TABLE designer_pauses(worker_id TEXT PRIMARY KEY REFERENCES designer_workers);
CREATE TABLE designer_alias_commands (
 command_id INTEGER PRIMARY KEY REFERENCES designer_worker_commands,
 root TEXT NOT NULL, query TEXT NOT NULL, target TEXT NOT NULL, confirmed_by TEXT NOT NULL
);
CREATE TABLE designer_connections (
 name TEXT PRIMARY KEY, encrypted BLOB NOT NULL
);
ALTER TABLE designer_incidents ADD COLUMN subject TEXT;
ALTER TABLE designer_incidents ADD COLUMN reminded_at INTEGER;
CREATE UNIQUE INDEX designer_active_incident ON designer_incidents(subject,code)
 WHERE resolved_at IS NULL AND subject IS NOT NULL;
CREATE TABLE designer_messages (
 id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
 job_id INTEGER REFERENCES designer_jobs, incident_id INTEGER REFERENCES designer_incidents,
 channel TEXT NOT NULL, body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 attempts INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX designer_message_delivery ON designer_messages(state,retry_at);
CREATE TABLE designer_diagnostics (
 job_id INTEGER NOT NULL REFERENCES designer_jobs, position INTEGER NOT NULL, report TEXT NOT NULL,
 PRIMARY KEY(job_id,position)
);
