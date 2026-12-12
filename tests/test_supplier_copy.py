from copy import deepcopy
from http.client import HTTPConnection
import json
from threading import Thread
import unittest
from unittest.mock import patch

from frame_cadence.server import create_server
from test_supplier_delete import DeletableCredentials
import test_suppliers


class SupplierCopyTests(unittest.TestCase):
    setUp = test_suppliers.SupplierTests.setUp
    saved = test_suppliers.SupplierTests.saved

    def supplier(self):
        self.credentials = DeletableCredentials()
        self.app.catalog.credentials = self.credentials
        return self.app.catalog.save_supplier({
            "label": "Source", "enabled": False, "key": "fixture-primary", "billing_key": "fixture-billing",
            "connections": [
                {"label": "Chat", "provider": "openai_chat", "endpoint": "https://text.example/v1",
                 "enabled": False, "bindings": {"openai-chat": {"endpoint": "vendor/chat", "label": "Writer"}}},
                {"label": "Media", "provider": "replicate", "endpoint": "https://api.replicate.com/v1",
                 "bindings": {"replicate-image": {"endpoint": "vendor/image", "label": "Painter",
                     "price": {"amount": "1.2", "unit": "request", "currency": "USD"},
                     "input": {"input": {"steps": 6}, "prompt_field": "caption"}}}},
            ]})

    def test_copy_is_independent_and_preserves_connections_credentials_and_settings(self):
        source = self.supplier()
        before = deepcopy(self.saved(source))
        counts = {}
        with self.app.store.session() as db:
            for table in ("attempts", "batches", "canvases"):
                counts[table] = db.execute("SELECT count(*) FROM " + table).fetchone()[0]
            db.execute("UPDATE accounts SET balance=?,balance_at='cached',balance_error='cached' WHERE id=?",
                       ('{"amount":"9"}', source))
            db.execute("UPDATE nodes SET quota='[]',quota_at='cached',quota_error='cached' WHERE account_id=?", (source,))
        copied = self.app.catalog.copy_supplier({"id": source})
        self.assertEqual(set(copied), {"id"})
        self.assertNotEqual(copied["id"], source)
        result = self.saved(copied["id"])
        self.assertEqual((result["label"], result["enabled"]), ("Source 副本", False))
        for original, node in zip(before["connections"], result["connections"]):
            self.assertNotEqual(node["id"], original["id"])
            self.assertEqual(node["account_id"], copied["id"])
            for field in ("label", "enabled", "endpoint", "platform", "provider", "bindings"):
                self.assertEqual(node[field], original[field])
            for field in ("balance", "balance_at", "balance_error", "quota", "quota_at", "quota_error"):
                self.assertIsNone(node[field])
        self.assertEqual(self.credentials[copied["id"]], "fixture-primary")
        self.assertEqual(self.credentials[copied["id"] + "/billing"], "fixture-billing")
        self.assertNotIn("fixture-primary", json.dumps(self.app.catalog.state()))
        self.assertNotIn("fixture-billing", json.dumps(copied))
        with self.app.store.session() as db:
            for table, count in counts.items():
                self.assertEqual(db.execute("SELECT count(*) FROM " + table).fetchone()[0], count)
        edited = deepcopy(result)
        edited["connections"][0]["bindings"]["openai-chat"]["label"] = "Independent name"
        self.app.catalog.save_supplier(edited)
        self.assertEqual(self.saved(source)["connections"][0]["bindings"], before["connections"][0]["bindings"])

    def test_unique_names_and_empty_connections_are_copied(self):
        source = self.supplier()
        node = self.saved(source)["connections"][0]
        self.app.catalog.delete_model({"node": node["id"], "model": "openai-chat"})
        first = self.app.catalog.copy_supplier({"id": source})["id"]
        second = self.app.catalog.copy_supplier({"id": source})["id"]
        self.assertEqual(self.saved(first)["label"], "Source 副本")
        self.assertEqual(self.saved(second)["label"], "Source 副本 2")
        self.assertEqual(self.saved(first)["connections"][0]["bindings"], {})
        self.assertEqual(self.saved(source)["label"], "Source")

    def test_credential_failure_rolls_back_database_and_created_secrets(self):
        source = self.supplier()
        before = deepcopy(self.app.catalog.state())
        keys = dict(self.credentials)
        original_set = self.credentials.set
        def fail_billing(identity, secret):
            original_set(identity, secret)
            if identity.endswith("/billing"):
                raise OSError("fixture credential write failure")
        with patch.object(self.credentials, "set", side_effect=fail_billing), self.assertRaises(OSError):
            self.app.catalog.copy_supplier({"id": source})
        self.assertEqual(dict(self.credentials), keys)
        self.assertEqual(self.app.catalog.state(), before)

    def test_missing_source_does_not_write_config_or_credentials(self):
        self.supplier()
        before = deepcopy(self.app.catalog.state())
        keys = dict(self.credentials)
        with self.assertRaisesRegex(ValueError, "不存在"):
            self.app.catalog.copy_supplier({"id": "missing"})
        self.assertEqual(self.app.catalog.state(), before)
        self.assertEqual(dict(self.credentials), keys)

    def test_http_copy_requires_local_origin_and_returns_only_new_id(self):
        source = self.supplier()
        server = create_server(self.app)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        for origin, status in (("https://other.example", 403), (f"http://127.0.0.1:{server.server_port}", 200)):
            connection.request("POST", "/api/supplier-copy", json.dumps({"id": source}),
                               {"Content-Type": "application/json", "Origin": origin, "X-Cadence": "1"})
            response = connection.getresponse()
            payload = json.loads(response.read())
            self.assertEqual(response.status, status)
        self.assertEqual(set(payload), {"id"})
        self.assertNotEqual(payload["id"], source)


if __name__ == "__main__":
    unittest.main()
