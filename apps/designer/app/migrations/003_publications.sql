CREATE TABLE designer_publications (
 id TEXT PRIMARY KEY, job_id INTEGER NOT NULL UNIQUE REFERENCES designer_jobs, plan TEXT NOT NULL,
 mode TEXT NOT NULL, order_number TEXT NOT NULL COLLATE NOCASE, folder INTEGER, manifest TEXT,
 recovery_approved INTEGER NOT NULL DEFAULT 0, recovered_generation INTEGER, UNIQUE(mode,order_number,folder)
);
CREATE TABLE designer_artifacts (
 id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL REFERENCES designer_jobs, publication_id TEXT REFERENCES designer_publications,
 position INTEGER, role TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, entries TEXT
);
CREATE UNIQUE INDEX designer_zip ON designer_artifacts(publication_id) WHERE role='preview_zip';
