from copy import deepcopy
from http.client import HTTPConnection
import json
from threading import Thread
import unittest

from frame_cadence.canvases import active_canvas_tasks
from frame_cadence.server import create_server
from frame_cadence.tasks import ACKNOWLEDGED_UNKNOWN
import test_canvas_generation as fixtures


class TaskAcknowledgeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CanvasGenerationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.app = self.fixture.app
        self.card = self.fixture.generate("text", "openai-chat", "Original")
        self.canvas = self.fixture.canvas([self.card])
        result = self.fixture.run_card(self.canvas, self.card)
        self.task_id = result["task_id"]
        self.app.tasks.update(self.task_id, "unknown", error="Upstream timeout")

    def test_confirmation_preserves_history_and_unlocks_current_node_without_submitting(self):
        before = self.app.tasks.attempt(self.task_id)
        self.assertEqual(self.app.tasks.action(self.task_id, "acknowledge"), self.task_id)
        after = self.app.tasks.attempt(self.task_id)
        self.assertEqual(after["state"], "failed")
        self.assertTrue(after["error"].startswith(ACKNOWLEDGED_UNKNOWN))
        self.assertIn("Upstream timeout", after["error"])
        for field in ("snapshot", "remote", "media", "outputs", "previous", "created", "batch_id"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(len(self.app.tasks.history()), 1)
        self.assertIsNone(self.app.tasks.claim())
        with self.app.store.session() as db:
            self.assertEqual(active_canvas_tasks(db, self.canvas["id"]), {})
        saved = self.app.canvases.load(self.canvas["id"])
        saved["graph"]["nodes"][0]["data"]["text"] = "Current edited prompt"
        result = self.fixture.run_card(saved, self.card)
        self.assertEqual(self.app.tasks.attempt(result["task_id"])["snapshot"]["params"]["prompt"], "Current edited prompt")
        self.assertEqual(len(self.app.tasks.history()), 2)

    def test_root_confirmation_targets_latest_leaf_and_is_idempotent(self):
        child = self.app.tasks.action(self.task_id, "resubmit")
        self.app.tasks.update(child, "unknown", error="New timeout")
        self.assertEqual(self.app.tasks.action(self.task_id, "acknowledge"), child)
        self.assertEqual(self.app.tasks.attempt(self.task_id)["state"], "unknown")
        self.assertEqual(self.app.tasks.attempt(child)["state"], "failed")
        before = deepcopy(self.app.tasks.attempt(child))
        self.assertEqual(self.app.tasks.action(self.task_id, "acknowledge"), child)
        self.assertEqual(self.app.tasks.attempt(child), before)
        self.assertEqual(len(self.app.tasks.history()), 2)

    def test_nonunknown_latest_leaf_is_not_acknowledged(self):
        child = self.app.tasks.action(self.task_id, "resubmit")
        for state in ("queued", "submitting", "remote", "polling", "ready", "downloading", "done", "failed", "cancelled"):
            self.app.tasks.update(child, state)
            before = self.app.tasks.attempt(child)
            with self.subTest(state=state), self.assertRaisesRegex(ValueError, "最新任务"):
                self.app.tasks.action(self.task_id, "acknowledge")
            self.assertEqual(self.app.tasks.attempt(child), before)

    def test_http_confirmation_is_local_only_and_returns_resolved_task_id(self):
        child = self.app.tasks.action(self.task_id, "resubmit")
        self.app.tasks.update(child, "unknown", error="New timeout")
        server = create_server(self.app)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        for origin, status in (("https://other.example", 403), (f"http://127.0.0.1:{server.server_port}", 200)):
            connection.request("POST", "/api/task", json.dumps({"id": self.task_id, "action": "acknowledge"}),
                               {"Origin": origin, "X-Cadence": "1", "Content-Type": "application/json"})
            response = connection.getresponse()
            value = json.loads(response.read())
            self.assertEqual(response.status, status)
        self.assertEqual(value, {"id": child})
        self.assertEqual(len(self.app.tasks.history()), 2)


if __name__ == "__main__":
    unittest.main()
