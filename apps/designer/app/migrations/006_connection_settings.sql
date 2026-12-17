CREATE TABLE designer_connection_settings (
    id INTEGER PRIMARY KEY CHECK(id=1),
    account TEXT NOT NULL DEFAULT '',
    amo_url TEXT NOT NULL DEFAULT '',
    webhook_sha256 TEXT NOT NULL DEFAULT '',
    artifact_limit INTEGER NOT NULL DEFAULT 125829120 CHECK(artifact_limit > 0 AND artifact_limit < 134217728),
    unpacked_limit INTEGER NOT NULL DEFAULT 268435456 CHECK(unpacked_limit > 0)
);
INSERT INTO designer_connection_settings(id) VALUES(1);
