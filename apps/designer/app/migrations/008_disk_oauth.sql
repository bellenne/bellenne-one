CREATE TABLE designer_disk_authorizations (
    state_hash TEXT PRIMARY KEY,
    session_hash TEXT NOT NULL UNIQUE,
    credentials BLOB NOT NULL,
    expires_at INTEGER NOT NULL
);
-- A lost response from the previous uploader must reconcile the old file name.
UPDATE designer_outbox SET payload=json_set(payload,'$.legacy_zip',1)
WHERE operation='upload_zip' AND attempts>0 AND state IN ('unknown','running','retry_wait');
