from copy import deepcopy
import unittest
from uuid import uuid4

import test_suppliers
from test_workflow import Credentials


class DeletableCredentials(Credentials):
    def delete(self, identity):
        self.pop(identity, None)


class SupplierDeleteTests(unittest.TestCase):
    setUp = test_suppliers.SupplierTests.setUp
    connection = staticmethod(test_suppliers.SupplierTests.connection)
    supplier = test_suppliers.SupplierTests.supplier
    saved = test_suppliers.SupplierTests.saved

    def add_supplier(self, **values):
        if not isinstance(self.credentials, DeletableCredentials):
            credentials = DeletableCredentials(self.credentials)
            self.app.catalog.credentials = credentials
            self.credentials = credentials
        return self.app.catalog.save_supplier(self.supplier(**values))

    def task(self, account, state="done"):
        node = self.saved(account)["connections"][0]
        batch = self.app.tasks.submit({"model": "openai-chat", "node": node["id"], "prompts": ["Fixture"]})
        item = next(item for item in self.app.tasks.history() if item["batch_id"] == batch)
        self.app.tasks.update(item["id"], state)
        return self.app.tasks.attempt(item["id"])

    def test_delete_removes_connections_and_both_secrets_but_keeps_history_and_other_supplier(self):
        account = self.add_supplier(billing_key="billing-fixture", connections=[
            self.connection(), self.connection("openai_images", "openai-image", "vendor/image"),
        ])
        other = self.add_supplier(label="Other", key="other-fixture")
        other_before = deepcopy(self.saved(other))
        history_before = self.task(account)
        self.app.catalog.delete_supplier(account)
        self.assertEqual([item["id"] for item in self.app.catalog.suppliers()], [other])
        self.assertEqual(self.saved(other), other_before)
        self.assertFalse(any(node["account_id"] == account for node in self.app.catalog.nodes()))
        self.assertNotIn(account, self.credentials)
        self.assertNotIn(account + "/billing", self.credentials)
        self.assertEqual(self.credentials[other], "other-fixture")
        self.assertEqual(self.app.tasks.attempt(history_before["id"]), history_before)
        with self.app.store.session() as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_active_and_recoverable_tasks_block_deletion_without_changes(self):
        account = self.add_supplier(billing_key="billing-fixture")
        task = self.task(account)
        for state in ("queued", "submitting", "remote", "polling", "ready", "downloading",
                      "poll_failed", "download_failed"):
            self.app.tasks.update(task["id"], state)
            before = deepcopy(self.app.catalog.state())
            secrets = dict(self.credentials)
            with self.subTest(state=state), self.assertRaises(ValueError):
                self.app.catalog.delete_supplier(account)
            self.assertEqual(self.app.catalog.state(), before)
            self.assertEqual(dict(self.credentials), secrets)

    def test_invalid_or_missing_id_never_deletes_anything(self):
        self.add_supplier()
        before = deepcopy(self.app.catalog.state())
        for identity in (None, "", "missing", uuid4().hex, [], {}):
            with self.subTest(identity=identity), self.assertRaises(ValueError):
                self.app.catalog.delete_supplier(identity)
        self.assertEqual(self.app.catalog.state(), before)

    def test_missing_secret_is_harmless_and_other_active_supplier_does_not_block(self):
        account = self.add_supplier()
        other = self.add_supplier(label="Other")
        self.task(other, "queued")
        self.credentials.delete(account)
        self.app.catalog.delete_supplier(account)
        self.assertEqual(self.saved(other)["id"], other)


if __name__ == "__main__":
    unittest.main()
