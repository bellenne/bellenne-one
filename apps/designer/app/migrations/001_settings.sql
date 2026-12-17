CREATE TABLE designer_settings (
 id INTEGER PRIMARY KEY CHECK(id=1), version INTEGER NOT NULL DEFAULT 1,
 paused INTEGER NOT NULL DEFAULT 0, config TEXT NOT NULL DEFAULT '{}',
 lease_key BLOB NOT NULL DEFAULT (randomblob(32))
);
INSERT INTO designer_settings(id) VALUES(1);
CREATE TABLE designer_catalogs (
 account_id INTEGER PRIMARY KEY, catalog TEXT NOT NULL, synced_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE TABLE designer_pipeline_routes (
 account_id INTEGER NOT NULL, pipeline_id INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
 route TEXT NOT NULL, PRIMARY KEY(account_id,pipeline_id)
);
CREATE TABLE designer_source_aliases (
 account_id INTEGER NOT NULL, alias TEXT NOT NULL, target TEXT NOT NULL, confirmed_by TEXT NOT NULL,
 confirmed_at INTEGER NOT NULL DEFAULT (unixepoch()), PRIMARY KEY(account_id,alias)
);
CREATE TABLE designer_workers (
 id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, mode TEXT NOT NULL CHECK(mode IN ('test','production')),
 version TEXT, capabilities TEXT, last_seen INTEGER
);
CREATE TABLE designer_worker_commands (
 id INTEGER PRIMARY KEY, worker_id TEXT NOT NULL REFERENCES designer_workers, command TEXT NOT NULL,
 acknowledged INTEGER NOT NULL DEFAULT 0
);
