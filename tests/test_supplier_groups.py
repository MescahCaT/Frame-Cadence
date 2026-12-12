from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from frame_cadence.app import Application
from frame_cadence.store import SCHEMA, Store
from test_workflow import Credentials


class SupplierTimeTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.credentials = Credentials()

    def test_legacy_schema_migrates_without_inventing_old_creation_dates(self):
        path = self.directory / "legacy.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO accounts(id,label,enabled) VALUES ('legacy','Old supplier',1)")
            db.commit()
        store = Store(path)
        with store.session() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
            self.assertEqual(dict(db.execute("SELECT id,label,created FROM accounts").fetchone()),
                             {"id": "legacy", "label": "Old supplier", "created": ""})
        Store(path)
        with store.session() as db:
            self.assertEqual(db.execute("SELECT created FROM accounts").fetchone()[0], "")

    def test_all_account_creation_paths_get_dates_and_edits_keep_them(self):
        app = Application(self.directory, credentials=self.credentials)
        account = app.catalog.save_account({"label": "Fal", "key": "fixture-fal"})
        app.catalog.save_node({"account_id": account, "label": "Fal connection",
                               "bindings": {"flux": "fal-ai/flux/schnell"}})
        app.catalog.save_node({"provider": "openai_chat", "label": "Chat", "key": "fixture-chat",
                               "bindings": {"openai-chat": "vendor/chat"}})
        app.catalog.save_muse({"label": "Muse", "key": "fixture-muse"})
        app.catalog.save_supplier({"label": "Shared supplier", "key": "fixture-shared", "connections": [{
            "provider": "openai_chat", "label": "Text", "bindings": {"openai-chat": "vendor/chat"},
        }]})
        before = {supplier["id"]: supplier["created"] for supplier in app.catalog.suppliers()}
        self.assertEqual(len(before), 4)
        for stamp in before.values():
            self.assertTrue(stamp)
            datetime.fromisoformat(stamp)
        for supplier in app.catalog.suppliers():
            app.catalog.save_supplier(supplier | {"label": supplier["label"] + " renamed"})
        app = Application(self.directory, credentials=self.credentials)
        self.assertEqual({supplier["id"]: supplier["created"] for supplier in app.catalog.suppliers()}, before)
        self.assertTrue(app.catalog.state()["features"]["supplier_models"])
        self.assertTrue(app.catalog.state()["features"]["conversation"])


if __name__ == "__main__":
    unittest.main()
