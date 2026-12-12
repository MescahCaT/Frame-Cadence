from copy import deepcopy
from http.client import HTTPConnection
import json
from threading import Thread
import unittest

from frame_cadence.server import create_server
import test_canvas_generation as canvas_fixtures
import test_suppliers


class SupplierModelDeleteTests(unittest.TestCase):
    setUp = test_suppliers.SupplierTests.setUp
    saved = test_suppliers.SupplierTests.saved

    def muse(self):
        return self.app.catalog.save_muse({"label": "Muse", "key": "fixture-muse"})

    def test_delete_one_then_last_keeps_account_secret_and_no_default_resurrection(self):
        node_id = self.muse()
        before = self.app.catalog.node(node_id)
        secret = self.credentials[before["account_id"]]
        self.app.catalog.delete_model({"node": node_id, "model": "muse-video"})
        node = self.app.catalog.node(node_id)
        self.assertEqual(set(node["bindings"]), {"muse-image", "muse-video-image"})
        self.assertEqual(node["bindings"]["muse-image"], before["bindings"]["muse-image"])
        self.app.catalog.save_muse({"id": node_id, "label": "Renamed", "endpoint": node["endpoint"]})
        self.assertNotIn("muse-video", self.app.catalog.node(node_id)["bindings"])
        for model in ("muse-image", "muse-video-image"):
            self.app.catalog.delete_model({"node": node_id, "model": model})
        supplier = self.saved(before["account_id"])
        self.assertEqual(supplier["connections"][0]["bindings"], {})
        self.app.catalog.save_supplier(supplier)
        self.app.catalog.save_muse({"id": node_id, "label": "Empty", "endpoint": node["endpoint"]})
        self.assertEqual(self.app.catalog.node(node_id)["bindings"], {})
        self.assertEqual(self.credentials[before["account_id"]], secret)

    def test_active_tasks_are_scoped_to_binding_and_retry_leaf(self):
        node = self.muse()
        batch = self.app.tasks.submit({"node": node, "model": "muse-image", "prompts": ["Fixture"]})
        task = next(t for t in self.app.tasks.history() if t["batch_id"] == batch)
        self.app.catalog.delete_model({"node": node, "model": "muse-video"})
        for state in ("queued", "submitting", "remote", "polling", "unknown", "poll_failed", "download_failed"):
            self.app.tasks.update(task["id"], state)
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, state):
                self.app.catalog.delete_model({"node": node, "model": "muse-image"})
        self.app.tasks.update(task["id"], "unknown")
        retry = self.app.tasks.action(task["id"], "resubmit")
        self.app.tasks.update(retry, "failed")
        snapshots = deepcopy(self.app.tasks.history())
        self.app.catalog.delete_model({"node": node, "model": "muse-image"})
        self.assertEqual(self.app.tasks.history(), snapshots)

    def test_supplier_save_cannot_bypass_active_binding_removal(self):
        node = self.muse()
        self.app.tasks.submit({"node": node, "model": "muse-image", "prompts": ["Fixture"]})
        supplier = self.saved(self.app.catalog.node(node)["account_id"])
        before = deepcopy(supplier)
        supplier["connections"][0]["bindings"].pop("muse-image")
        with self.assertRaisesRegex(ValueError, "queued"):
            self.app.catalog.save_supplier(supplier)
        self.assertEqual(self.saved(before["id"]), before)

    def test_new_empty_or_invalid_connection_is_rejected(self):
        with self.assertRaises(ValueError):
            self.app.catalog.save_supplier({"label": "Empty", "key": "fixture", "connections": [
                {"provider": "muse", "label": "Empty", "bindings": {}}]})
        node = self.muse()
        supplier = self.saved(self.app.catalog.node(node)["account_id"])
        supplier["connections"][0].update(bindings={}, endpoint="not-a-url")
        with self.assertRaises(ValueError):
            self.app.catalog.save_supplier(supplier)

    def test_fal_and_protocol_save_cannot_bypass_active_model_removal(self):
        account = self.app.catalog.save_account({"label": "Fal", "key": "fixture"})
        node = self.app.catalog.save_node({"account_id": account, "label": "Fal", "bindings": {
            "flux": "fal-ai/flux/schnell", "h3": "minimax/h3-max/text-to-video"}})
        self.app.tasks.submit({"node": node, "model": "flux", "prompts": ["Fixture"]})
        data = self.app.catalog.node(node)
        data["bindings"].pop("flux")
        with self.assertRaisesRegex(ValueError, "queued"):
            self.app.catalog.save_node(data)
        protocol = self.app.catalog.save_node({"provider": "openai_chat", "label": "Chat", "key": "fixture",
                                              "bindings": {"openai-chat": "vendor/chat"}})
        self.app.tasks.submit({"node": protocol, "model": "openai-chat", "prompts": ["Fixture"]})
        data = self.app.catalog.node(protocol)
        data["bindings"] = {}
        with self.assertRaisesRegex(ValueError, "queued"):
            self.app.catalog.save_node(data)

    def test_new_muse_explicit_subset_does_not_add_default_models(self):
        node = self.app.catalog.save_muse({"label": "Only image", "key": "fixture",
                                           "bindings": {"muse-image": "muse-image"}})
        self.assertEqual(set(self.app.catalog.node(node)["bindings"]), {"muse-image"})

    def test_canvas_keeps_deleted_model_reference_and_requests_reselection(self):
        fixture = canvas_fixtures.CanvasGenerationTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        target = fixture.generate("text", "openai-chat")
        canvas = fixture.canvas([target])
        fixture.app.canvases.save(canvas)
        fixture.app.catalog.delete_model({"node": fixture.text_node, "model": "openai-chat"})
        stored = fixture.app.canvases.load(canvas["id"])
        self.assertEqual(stored["graph"]["nodes"][0]["data"]["model"], "openai-chat")
        result = fixture.app.canvas_execution.validate(stored)
        self.assertFalse(result["can_run"])
        self.assertIn("重新选择", result["by_node"][target["id"]]["error"])
        self.assertEqual(fixture.app.tasks.history(), [])

    def test_delete_http_route_auth_and_exact_model(self):
        node = self.muse()
        server = create_server(self.app)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        payload = json.dumps({"node": node, "model": "muse-image"})
        for origin, status in (("https://other.example", 403), (f"http://127.0.0.1:{server.server_port}", 200)):
            connection.request("POST", "/api/supplier-model-delete", payload,
                               {"Content-Type": "application/json", "Origin": origin, "X-Cadence": "1"})
            response = connection.getresponse()
            self.assertEqual(response.status, status)
            response.read()
        self.assertNotIn("muse-image", self.app.catalog.node(node)["bindings"])


if __name__ == "__main__":
    unittest.main()
