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

            if db.execute("PRAGMA user_version").fetchone()[0] == 2:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE canvases (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, graph TEXT NOT NULL,
                        updated TEXT NOT NULL, revision INTEGER NOT NULL
                    );
                    PRAGMA user_version = 3;
                    COMMIT;
                """)
            if db.execute("PRAGMA user_version").fetchone()[0] == 3:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    ALTER TABLE accounts ADD COLUMN created TEXT NOT NULL DEFAULT '';
                    CREATE TRIGGER accounts_created AFTER INSERT ON accounts
                    WHEN NEW.created = '' BEGIN
                        UPDATE accounts SET created = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = NEW.id;
                    END;
                    PRAGMA user_version = 4;
                    COMMIT;
                """)
            if db.execute("PRAGMA user_version").fetchone()[0] == 4:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE conversations (
                        id TEXT PRIMARY KEY, title TEXT NOT NULL, model TEXT NOT NULL, node_id TEXT NOT NULL,
                        system TEXT NOT NULL, draft TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                        revision INTEGER NOT NULL
                    );
                    CREATE TABLE conversation_turns (
                        conversation_id TEXT NOT NULL REFERENCES conversations(id),
                        attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(id)
                    );
                    INSERT INTO conversations
                    SELECT a.id,substr(json_extract(a.snapshot,'$.params.prompt'),1,40),
                           json_extract(a.snapshot,'$.model'),json_extract(a.snapshot,'$.node.id'),
                           COALESCE(json_extract(a.snapshot,'$.params.system'),''),'',a.created,a.updated,1
                    FROM attempts a WHERE a.previous IS NULL AND json_extract(a.snapshot,'$.kind')='text';
                    INSERT INTO conversation_turns
                    SELECT id,id FROM attempts WHERE previous IS NULL AND json_extract(snapshot,'$.kind')='text';
                    PRAGMA user_version = 5;
                    COMMIT;
                """)
            if db.execute("PRAGMA user_version").fetchone()[0] == 5:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE workflows (
                        id TEXT PRIMARY KEY, canvas_id TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
                        revision INTEGER NOT NULL, graph TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL
                    );
                    CREATE TABLE workflow_runs (
                        id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL REFERENCES workflows(id),
                        request_id TEXT NOT NULL, graph TEXT NOT NULL, state TEXT NOT NULL,
                        progress TEXT NOT NULL, result TEXT, error TEXT, created TEXT NOT NULL, updated TEXT NOT NULL,
                        UNIQUE(workflow_id, request_id)
                    );
                    CREATE INDEX workflow_runs_recent ON workflow_runs(workflow_id, created DESC);
                    PRAGMA user_version = 6;
                    COMMIT;
                """)
            if db.execute("PRAGMA user_version").fetchone()[0] == 6:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS canvas_versions (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        canvas_id TEXT NOT NULL REFERENCES canvases(id) ON DELETE CASCADE,
                        revision INTEGER NOT NULL, name TEXT NOT NULL, graph TEXT NOT NULL,
                        created TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS canvas_versions_recent ON canvas_versions(canvas_id, id DESC);
                    CREATE TABLE IF NOT EXISTS canvas_templates (
                        id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT NOT NULL,
                        package BLOB NOT NULL, updated TEXT NOT NULL
                    );
                    INSERT INTO canvas_versions(canvas_id,revision,name,graph,created)
                    SELECT id,revision,name,graph,updated FROM canvases
                    WHERE NOT EXISTS (SELECT 1 FROM canvas_versions WHERE canvas_id=canvases.id);
                    PRAGMA user_version = 7;
                    COMMIT;
                """)

            if db.execute("PRAGMA user_version").fetchone()[0] == 7:
                db.executescript("""
                    BEGIN IMMEDIATE;
                    CREATE TABLE IF NOT EXISTS workflow_previews (
                        id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, revision INTEGER NOT NULL,
                        graph TEXT NOT NULL, content_hash TEXT NOT NULL, rows TEXT NOT NULL,
                        configuration TEXT NOT NULL, created TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS workflow_batches (
                        id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, request_id TEXT NOT NULL,
                        preview_id TEXT NOT NULL, revision INTEGER NOT NULL, concurrency INTEGER NOT NULL,
                        state TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL,
                        UNIQUE(workflow_id,request_id)
                    );
                    CREATE TABLE IF NOT EXISTS workflow_batch_rows (
                        id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES workflow_batches(id),
                        line INTEGER NOT NULL, inputs TEXT NOT NULL, output_directory TEXT NOT NULL,
                        graph TEXT NOT NULL, state TEXT NOT NULL, progress TEXT NOT NULL,
                        result TEXT NOT NULL, error TEXT, created TEXT NOT NULL, updated TEXT NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS workflow_batch_rows_batch ON workflow_batch_rows(batch_id,line);
                    PRAGMA user_version = 8;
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

