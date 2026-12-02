from contextlib import contextmanager
from datetime import datetime, timezone
import json
import sqlite3

SCHEMA = """
CREATE TABLE accounts (
    id TEXT PRIMARY KEY, label TEXT NOT NULL, enabled INTEGER NOT NULL,
    balance TEXT, balance_at TEXT, balance_error TEXT
);
CREATE TABLE nodes (
    id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
    label TEXT NOT NULL, enabled INTEGER NOT NULL, endpoint TEXT NOT NULL,
    platform TEXT NOT NULL, bindings TEXT NOT NULL
);
CREATE TABLE batches (
    id TEXT PRIMARY KEY, created TEXT NOT NULL, model TEXT NOT NULL
);
CREATE TABLE attempts (
    id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES batches(id),
    previous TEXT REFERENCES attempts(id), created TEXT NOT NULL, updated TEXT NOT NULL,
    state TEXT NOT NULL, snapshot TEXT NOT NULL, remote TEXT, media TEXT,
    outputs TEXT, actual TEXT, error TEXT, next REAL NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX attempts_queue ON attempts(state, next, created);
CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK(id = 1), value TEXT NOT NULL);
PRAGMA user_version = 1;
"""


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def decode(value):
    return json.loads(value) if value is not None else None


class Store:
    def __init__(self, path):
        self.path = path
        with self.session() as db:
            db.execute("PRAGMA journal_mode = WAL")
            if db.execute("PRAGMA user_version").fetchone()[0] == 0:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")
            if db.execute("PRAGMA user_version").fetchone()[0] == 1:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    ALTER TABLE nodes ADD COLUMN provider TEXT NOT NULL DEFAULT 'fal';
                    ALTER TABLE nodes ADD COLUMN quota TEXT;
                    ALTER TABLE nodes ADD COLUMN quota_at TEXT;
                    ALTER TABLE nodes ADD COLUMN quota_error TEXT;
                    PRAGMA user_version = 2;
                    COMMIT;
                """)

    @contextmanager
    def session(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

