import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path


def dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


class State:
    """Short transactions; GUI, heartbeat and the serial executor use separate connections."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.open() as db:
            db.execute("PRAGMA journal_mode=WAL")
            if db.execute("PRAGMA user_version").fetchone()[0] > 1:
                raise RuntimeError("Newer worker database")
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS files(
                  generation INTEGER, relative TEXT, size INTEGER, mtime INTEGER, width INTEGER, height INTEGER,
                  stem TEXT, sku TEXT, title TEXT, PRIMARY KEY(generation,relative)
                ) WITHOUT ROWID;
                CREATE INDEX IF NOT EXISTS sku_index ON files(generation,sku);
                CREATE INDEX IF NOT EXISTS title_index ON files(generation,title);
                CREATE INDEX IF NOT EXISTS stem_index ON files(generation,stem);
                CREATE TABLE IF NOT EXISTS aliases(
                   root TEXT, query TEXT, relative TEXT, confirmed INTEGER NOT NULL,
                   PRIMARY KEY(root,query)
                );
                CREATE TABLE IF NOT EXISTS commands(
                   id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE IF NOT EXISTS journal(
                   id INTEGER PRIMARY KEY CHECK(id=1), protected BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events(
                   id INTEGER PRIMARY KEY, created INTEGER, code TEXT, detail TEXT
                );
                PRAGMA user_version=1;
                COMMIT;
            """)

    @contextmanager
    def open(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    def get(self, key, default=None):
        with self.open() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def put(self, **values):
        with self.open(True) as db:
            db.executemany(
                "INSERT OR REPLACE INTO settings VALUES(?,?)", [(k, dump(v)) for k, v in values.items()]
            )

    def event(self, code, detail=""):
        with self.open(True) as db:
            self._log(db, code, detail)

    @staticmethod
    def _log(db, code, detail):
        db.execute(
            "INSERT INTO events(created,code,detail) VALUES(?,?,?)", (int(time.time()), code, detail)
        )
        db.execute("DELETE FROM events WHERE id <= last_insert_rowid()-1000")

    def finish(self, job_id, status, results):
        with self.open(True) as db:
            db.executemany(
                "INSERT OR REPLACE INTO settings VALUES(?,?)",
                [
                    ("job", "null"),
                    ("last_job", dump(job_id)),
                    ("stage", dump(status)),
                    ("results", dump(results)),
                ],
            )
            self._log(db, status, str(job_id))
            db.execute("DELETE FROM journal")

    def events(self):
        with self.open() as db:
            return db.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100").fetchall()

    def request_index(self):
        with self.open(True) as db:
            db.execute("INSERT OR IGNORE INTO commands(id) VALUES('local')")

    def commands(self, status):
        with self.open() as db:
            return [
                r[0] for r in db.execute("SELECT id FROM commands WHERE status=? ORDER BY rowid", (status,))
            ]

    def sync_commands(self, acknowledged, commands):
        with self.open(True) as db:
            db.executemany(
                "DELETE FROM commands WHERE id=? AND status='done'", [(str(i),) for i in acknowledged]
            )
            db.executemany(
                "INSERT OR IGNORE INTO commands(id) VALUES(?)",
                [(str(c["id"]),) for c in commands if c["command"] == "index"],
            )

    def request_trial(self, item):
        with self.open(True) as db:
            if db.execute("SELECT value FROM settings WHERE key='mode'").fetchone()[0] != dump("test"):
                raise ValueError("Test profile required")
            return db.execute("INSERT OR IGNORE INTO settings VALUES('trial',?)", (dump(item),)).rowcount

    def save(self, record, *, consume_trial=False):
        from .security import protect

        with self.open(True) as db:
            if consume_trial:
                db.execute("DELETE FROM settings WHERE key='trial'")
            if record is None:
                db.execute("DELETE FROM journal")
            else:
                db.execute("INSERT OR REPLACE INTO journal VALUES(1,?)", (protect(dump(record).encode()),))

    def pending(self):
        from .security import unprotect

        with self.open() as db:
            row = db.execute("SELECT protected FROM journal").fetchone()
            return json.loads(unprotect(row[0])) if row else None
