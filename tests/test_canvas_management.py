from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
from threading import Thread
import unittest
from uuid import uuid4

from frame_cadence.canvases import active_canvas_tasks
from frame_cadence.server import create_server
import test_canvas_generation as fixtures
import test_workflows as workflows


class CanvasManagementTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CanvasGenerationTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app

    def saved(self, *nodes):
        canvas = self.fixture.canvas(list(nodes))
        self.app.canvases.save(canvas)
        return self.app.canvases.load(canvas["id"])

    def test_copy_remaps_graph_and_clears_tasks_without_changing_source(self):
        text = self.fixture.card("text", "Input", mode="input", input_name="subject")
        image = self.fixture.imported("image", "face.png")
        target = self.fixture.generate("video", "h3-reference", "Animate", title="Video", description="Keep note")
        target["data"].update(input_order=[image["id"], text["id"]], task_id="a" * 32, result_revision="b" * 64)
        canvas = self.fixture.canvas([text, image, target], [(text, target), (image, target)])
        self.app.canvases.save(canvas)
        source = self.app.canvases.load(canvas["id"])
        original = deepcopy(source)
        copied = self.app.canvases.copy(source)
        self.assertEqual(source, original)
        self.assertEqual(self.app.canvases.load(source["id"]), original)
        self.assertNotEqual(copied["id"], source["id"])
        self.assertEqual(copied["revision"], 1)
        old_ids = [node["id"] for node in source["graph"]["nodes"]]
        new_ids = [node["id"] for node in copied["graph"]["nodes"]]
        self.assertTrue(set(old_ids).isdisjoint(new_ids))
        self.assertEqual(copied["graph"]["nodes"][2]["data"]["input_order"], [new_ids[1], new_ids[0]])
        self.assertEqual([(edge["source"], edge["target"]) for edge in copied["graph"]["edges"]],
                         [(new_ids[0], new_ids[2]), (new_ids[1], new_ids[2])])
        for old, new in zip(source["graph"]["nodes"], copied["graph"]["nodes"]):
            for key in ("text", "title", "description", "model", "node", "params", "input_name", "file", "image_mode"):
                self.assertEqual(old["data"].get(key), new["data"].get(key))
            self.assertFalse(new["data"].get("task_id"))
            self.assertEqual(new["data"]["result_revision"], "")
        self.assertEqual(self.app.tasks.history(), [])

    def test_copy_uses_unsaved_edits_and_accepts_stale_source_revision(self):
        source = self.saved(self.fixture.card("text", "Saved", mode="input"))
        edited = deepcopy(source)
        edited["graph"]["nodes"][0]["data"]["text"] = "Unsaved change"
        edited["revision"] = 0
        edited["name"] = "x" * 120
        copied = self.app.canvases.copy(edited)
        self.assertEqual(copied["graph"]["nodes"][0]["data"]["text"], "Unsaved change")
        self.assertLessEqual(len(copied["name"]), 120)
        self.assertTrue(copied["name"].endswith(" 副本"))
        self.assertEqual(self.app.canvases.load(source["id"]), source)
        unsaved = self.fixture.canvas([self.fixture.card("text", "New", mode="input")])
        self.app.canvases.copy(unsaved)
        self.assertEqual(len(self.app.canvases.list()), 3)

    def test_delete_validates_revision_and_missing_canvas(self):
        canvas = self.saved(self.fixture.card("text", "Keep", mode="input"))
        for revision in (0, True, None, "1", 2):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                self.app.canvases.delete({"id": canvas["id"], "revision": revision})
            self.assertEqual(self.app.canvases.load(canvas["id"]), canvas)
        with self.assertRaisesRegex(ValueError, "不存在"):
            self.app.canvases.delete({"id": str(uuid4()), "revision": 1})
        self.assertEqual(self.app.canvases.delete(canvas), {"id": canvas["id"], "deleted": True})
        self.assertEqual(self.app.canvases.list(), [])

    def test_delete_blocks_pending_unknown_and_latest_retry(self):
        target = self.fixture.generate("text", "openai-chat")
        canvas = self.fixture.canvas([target])
        run = self.fixture.run_card(canvas, target)
        stored = self.app.canvases.load(canvas["id"])
        for state in ("queued", "submitting", "remote", "unknown", "download_failed", "poll_failed"):
            with self.subTest(state=state):
                self.app.tasks.update(run["task_id"], state)
                with self.assertRaisesRegex(ValueError, "任务"):
                    self.app.canvases.delete(stored)
        self.app.tasks.update(run["task_id"], "failed")
        retry = self.app.tasks.retry(run["task_id"])
        with self.assertRaisesRegex(ValueError, "任务"):
            self.app.canvases.delete(stored)
        self.app.tasks.update(retry, "done")
        self.app.canvases.delete(stored)
        self.assertEqual(len(self.app.tasks.history()), 2)

    def retry_chain(self):
        target = self.fixture.generate("text", "openai-chat")
        canvas = self.fixture.canvas([target])
        first = self.fixture.run_card(canvas, target)["task_id"]
        self.app.tasks.update(first, "unknown")
        second = self.app.tasks.action(first, "resubmit")
        self.app.tasks.update(second, "unknown")
        latest = self.app.tasks.action(second, "resubmit")
        self.app.tasks.update(latest, "failed", error="missing API Key")
        return self.app.canvases.load(canvas["id"]), target, first, latest

    def test_failed_retry_leaf_unlocks_without_restoring_unknown_ancestors(self):
        canvas, target, first, latest = self.retry_chain()
        with self.app.store.session() as db:
            self.assertEqual(active_canvas_tasks(db, canvas["id"]), {})
        canvas["graph"]["nodes"][0]["data"].update(task_id=latest, text="Edited after failure")
        self.app.canvases.save(canvas)
        saved = self.app.canvases.load(canvas["id"])
        self.assertEqual(saved["graph"]["nodes"][0]["data"]["task_id"], latest)
        result = self.fixture.run_card(saved, target)
        self.assertNotIn(result["task_id"], (first, latest))

    def test_unknown_retry_leaf_stays_locked_and_save_uses_latest_id(self):
        canvas, target, first, latest = self.retry_chain()
        self.app.tasks.update(latest, "unknown")
        with self.app.store.session() as db:
            self.assertEqual(active_canvas_tasks(db, canvas["id"]), {target["id"]: latest})
        canvas["graph"]["nodes"][0]["data"]["task_id"] = first
        self.app.canvases.save(canvas)
        saved = self.app.canvases.load(canvas["id"])
        self.assertEqual(saved["graph"]["nodes"][0]["data"]["task_id"], latest)
        with self.assertRaisesRegex(ValueError, "进行中|待核对"):
            self.fixture.run_card(saved, target)

    def test_independent_active_root_still_blocks_when_other_chain_failed(self):
        canvas, target, first, latest = self.retry_chain()
        snapshot = self.app.tasks.attempt(first)["snapshot"]
        with self.app.store.session() as db:
            batch = db.execute("SELECT batch_id FROM attempts WHERE id=?", (first,)).fetchone()["batch_id"]
            independent = self.app.tasks.insert(db, batch, snapshot)
        self.app.tasks.update(independent, "unknown")
        with self.app.store.session() as db:
            self.assertEqual(active_canvas_tasks(db, canvas["id"]), {target["id"]: independent})
        with self.assertRaisesRegex(ValueError, "进行中|待核对"):
            self.fixture.run_card(canvas, target)

    def test_delete_keeps_shared_material_outputs_other_canvas_and_history(self):
        image = self.fixture.imported("image", "shared.png")
        target = self.fixture.generate("image", "flux")
        canvas = self.fixture.canvas([image, target])
        run = self.fixture.run_card(canvas, target)
        self.fixture.drain()
        other = self.saved(deepcopy(image))
        task = self.app.tasks.attempt(run["task_id"])
        reference = self.app.tasks.reference_directory / image["data"]["file"]
        output = Path(task["outputs"][0])
        self.app.canvases.delete(self.app.canvases.load(canvas["id"]))
        self.assertTrue(reference.is_file())
        self.assertTrue(output.is_file())
        self.assertEqual(self.app.tasks.attempt(run["task_id"]), task)
        self.assertEqual(self.app.canvases.load(other["id"]), other)

    def test_delete_requires_stopping_linked_workflow_even_without_active_run(self):
        fixture = workflows.WorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        saved, workflow = fixture.save_workflow(fixture.text_graph())
        with self.assertRaisesRegex(ValueError, "停用"):
            fixture.app.canvases.delete(saved)
        self.assertTrue(fixture.app.workflows.get(saved["id"])["enabled"])
        fixture.app.workflows.revoke(workflow["id"])
        fixture.app.canvases.delete(saved)
        self.assertEqual(fixture.app.canvases.list(), [])

    def test_http_management_requires_local_origin(self):
        server = create_server(self.app)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        canvas = self.saved(self.fixture.card("text", "Input", mode="input"))

        def request(path, value, origin):
            connection.request("POST", path, json.dumps(value), {
                "Content-Type": "application/json", "Origin": origin, "X-Cadence": "1"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())

        for path in ("/api/canvas-copy", "/api/canvas-delete"):
            self.assertEqual(request(path, canvas, "https://other.example")[0], 403)
        self.assertEqual(len(self.app.canvases.list()), 1)
        origin = f"http://127.0.0.1:{server.server_port}"
        status, copy = request("/api/canvas-copy", canvas, origin)
        self.assertEqual(status, 200)
        self.assertNotEqual(copy["id"], canvas["id"])
        status, deleted = request("/api/canvas-delete", copy, origin)
        self.assertEqual(status, 200)
        self.assertTrue(deleted["deleted"])
        connection.request("GET", "/api/state")
        response = connection.getresponse()
        self.assertTrue(json.loads(response.read())["features"]["canvas_management"])


if __name__ == "__main__":
    unittest.main()
