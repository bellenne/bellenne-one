import hashlib
import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import URL, create_engine, event
from sqlalchemy.pool import NullPool


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class Database:
    def __init__(self, root):
        self.root = Path(root)
        url = URL.create("sqlite", database=str(self.root / "designer.sqlite"))
        self.engine = create_engine(url, poolclass=NullPool, connect_args={"timeout": 10})

        @event.listens_for(self.engine, "connect")
        def configure(conn, _):
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")

    @contextmanager
    def transaction(self, *, write=True, migration=False):
        conn = self.engine.raw_connection()
        try:
            if migration:
                # A SQLite table rebuild must keep references to the original table name.
                # This dedicated NullPool connection is closed after the migration.
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def migrate(self):
        self.root.mkdir(parents=True, exist_ok=True)
        with self.transaction(migration=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS designer_schema_versions
                (version TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at INTEGER DEFAULT (unixepoch()))""")
            files = sorted(Path(__file__).with_name("migrations").glob("*.sql"))
            applied = dict(db.execute("SELECT version,checksum FROM designer_schema_versions"))
            if set(applied) - {file.stem for file in files}:
                raise RuntimeError("Database requires a newer Designer version")
            for file in files:
                sql = file.read_text(encoding="utf-8")
                checksum = digest(sql)
                if file.stem in applied:
                    if applied[file.stem] != checksum:
                        raise RuntimeError(f"Migration checksum mismatch: {file.stem}")
                    continue
                statement = ""
                for line in sql.splitlines():
                    statement += line + "\n"
                    if sqlite3.complete_statement(statement):
                        db.execute(statement)
                        statement = ""
                if statement.strip():
                    raise RuntimeError(f"Incomplete migration: {file.stem}")
                db.execute(
                    "INSERT INTO designer_schema_versions(version,checksum) VALUES(?,?)",
                    (file.stem, checksum),
                )
            if len(applied) != len(files) and db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Designer migration left invalid references")
