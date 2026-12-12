from base64 import b64encode
from copy import deepcopy
from http.client import HTTPConnection
from threading import Thread
import json
import time
import unittest
from uuid import uuid4
from unittest.mock import patch

from frame_cadence.server import create_server
import test_workflows as fixtures


class WorkflowBatchTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.WorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.app = self.fixture.app
        self.addCleanup(self.app.workflows.stop)
        self.canvas, self.workflow = self.fixture.save_workflow(self.fixture.text_graph())
        self.original = self.app.canvases.load(self.canvas["id"])

    def preview(self, rows=2):
        content = "subject|output-install\n" + "\n".join(
            f"Row {index}|{self.fixture.directory / 'results' if index == 0 else ''}" for index in range(rows))
        return self.app.workflows.preview_batch({"id": self.workflow["id"], "filename": "tasks.txt",
                                                  "content": b64encode(content.encode()).decode()})

    def start(self, rows=2, concurrency=2):
        preview = self.preview(rows)
        self.assertTrue(preview["can_run"], preview)
        data = {"preview_id": preview["preview_id"], "request_id": str(uuid4()), "concurrency": concurrency}
        return self.app.workflows.start_batch(data), data

    def finish(self, batch_id):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            while task := self.app.tasks.claim():
                self.app.tasks.execute(task)
            status = self.app.workflows.batch_status({"batch_id": batch_id})
            if status["state"] not in ("queued", "running"):
                return status
            time.sleep(0.02)
        self.fail("batch did not finish")

    def test_isolated_rows_dependencies_terminal_files_and_idempotency(self):
        batch, request = self.start()
        self.assertEqual(self.app.workflows.start_batch(request)["batch_id"], batch["batch_id"])
        result = self.finish(batch["batch_id"])
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(len(result["rows"]), 2)
        paths = []
        for row in result["rows"]:
            self.assertEqual(row["progress"]["completed"], 2)
            self.assertEqual(len(row["result"]["files"]), 1)
            paths += row["result"]["files"]
        self.assertEqual(len(set(paths)), 2)
        from pathlib import Path
        self.assertIn("Row 0", Path(paths[0]).read_text(encoding="utf-8"))
        self.assertIn("Row 1", Path(paths[1]).read_text(encoding="utf-8"))
        self.assertEqual(self.app.canvases.load(self.canvas["id"]), self.original)
        history = self.app.tasks.history()
        self.assertEqual(len(history), 4)
        self.assertTrue(all("canvas_id" not in item["snapshot"] for item in history))
        self.assertTrue(all(item["snapshot"]["workflow_batch_id"] == batch["batch_id"] for item in history))

    def test_stop_detaches_tasks_without_new_downstream_or_rows(self):
        batch, _ = self.start(rows=3, concurrency=1)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.app.tasks.history():
            time.sleep(.02)
        self.assertEqual(len(self.app.tasks.history()), 1)
        stopped = self.app.workflows.stop_batch({"batch_id": batch["batch_id"]})
        self.assertEqual(stopped["state"], "stopped")
        self.app.tasks.execute(self.app.tasks.claim())
        time.sleep(.2)
        self.assertEqual(len(self.app.tasks.history()), 1)
        self.assertEqual(self.app.tasks.history()[0]["state"], "done")
        self.assertTrue(all(row["state"] == "stopped" for row in self.app.workflows.batch_status({"batch_id": batch["batch_id"]})["rows"]))

    def test_unknown_row_is_not_automatically_retried(self):
        batch, _ = self.start(rows=1)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.app.tasks.history():
            time.sleep(.02)
        task = self.app.tasks.history()[0]
        self.app.tasks.update(task["id"], "unknown", error="fixture uncertain")
        result = self.finish(batch["batch_id"])
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_preview_version_and_import_errors(self):
        invalid = self.app.workflows.preview_batch({"id": self.workflow["id"], "filename": "bad.txt",
                                                     "content": b64encode(b"bad|header\nx|y").decode()})
        self.assertFalse(invalid["can_run"])
        preview = self.preview()
        changed = deepcopy(self.original)
        changed["graph"]["nodes"][0]["data"]["text"] = "Changed published instructions"
        self.app.canvases.save(changed)
        self.app.workflows.refresh(self.workflow["id"])
        with self.assertRaisesRegex(ValueError, "版本已改变"):
            self.app.workflows.start_batch({"preview_id": preview["preview_id"], "request_id": str(uuid4())})

    def test_concurrency_limit_and_local_api_rejects_bearer_only(self):
        preview = self.preview()
        for value in (0, 11, True, "2"):
            with self.assertRaisesRegex(ValueError, "1 至 10"):
                self.app.workflows.start_batch({"preview_id": preview["preview_id"], "request_id": str(uuid4()), "concurrency": value})
        server = create_server(self.app)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", "/api/workflow-batch-start", json.dumps({"preview_id": preview["preview_id"],
                                                                             "request_id": str(uuid4())}),
                           {"Content-Type": "application/json", "Authorization": "Bearer " + self.workflow["token"]})
        response = connection.getresponse()
        self.assertEqual(response.status, 403)
        response.read()
        connection.request("GET", "/api/workflows")
        response = connection.getresponse()
        self.assertNotIn("graph", json.loads(response.read())[0])

    def test_row_concurrency_reservation_and_restart_do_not_resubmit(self):
        batch, _ = self.start(rows=5, concurrency=3)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and len(self.app.tasks.history()) < 3:
            time.sleep(.02)
        self.assertEqual(len(self.app.tasks.history()), 3)
        status = self.app.workflows.batch_status({"batch_id": batch["batch_id"]})
        self.assertEqual(sum(row["state"] == "running" for row in status["rows"]), 3)
        self.assertEqual(sum(row["state"] == "queued" for row in status["rows"]), 2)
        self.app.workflows.stop()
        self.app.workflows.recover()
        status = self.app.workflows.batch_status({"batch_id": batch["batch_id"]})
        self.assertEqual(status["state"], "unknown")
        self.assertEqual(sum(row["state"] == "unknown" for row in status["rows"]), 3)
        self.assertEqual(sum(row["state"] == "stopped" for row in status["rows"]), 2)
        self.assertEqual(len(self.app.tasks.history()), 3)

    def test_preview_freezes_media_and_never_creates_output_directory(self):
        from pathlib import Path
        image = self.fixture.directory / "source.png"
        image.write_bytes(b"source image")
        media = self.fixture.image_node("reference")
        text = self.fixture.text_node("")
        target = self.fixture.generate("Analyze")
        saved, workflow = self.fixture.save_workflow(self.fixture.canvas([text, media, target], [(text, target), (media, target)]))
        output = self.fixture.directory / "untouched-output"
        content = f"subject|reference|output-install\nHello|{image}|{output}"
        preview = self.app.workflows.preview_batch({"id": workflow["id"], "filename": "input.txt",
                                                    "content": b64encode(content.encode()).decode()})
        self.assertTrue(preview["can_run"], preview)
        frozen = preview["rows"][0]["inputs"]["reference"]
        image.write_bytes(b"modified")
        self.assertEqual((self.app.tasks.reference_directory / frozen["file"]).read_bytes(), b"source image")
        self.assertFalse(output.exists())
        self.assertEqual(self.app.tasks.history(), [])

    def test_preview_cannot_be_replaced_with_client_rows_or_paths(self):
        preview = self.preview(rows=1)
        data = {"preview_id": preview["preview_id"], "request_id": str(uuid4()),
                "rows": [{"inputs": {"subject": "Injected"}, "output_directory": "C:\\unexpected"}]}
        result = self.finish(self.app.workflows.start_batch(data)["batch_id"])
        self.assertEqual(result["state"], "done")
        from pathlib import Path
        content = Path(result["rows"][0]["result"]["files"][0]).read_text(encoding="utf-8")
        self.assertIn("Row 0", content)
        self.assertNotIn("Injected", content)

    def change_binding(self, suffix):
        node = self.app.catalog.node(self.fixture.node)
        node["bindings"]["openai-chat"]["endpoint"] = "vendor/" + suffix
        self.app.catalog.save_node(node)

    def test_configuration_change_rejects_start_and_later_step_without_mixing(self):
        preview = self.preview(rows=1)
        self.change_binding("changed")
        with self.assertRaisesRegex(ValueError, "配置已改变"):
            self.app.workflows.start_batch({"preview_id": preview["preview_id"], "request_id": str(uuid4())})
        batch, _ = self.start(rows=1)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.app.tasks.history():
            time.sleep(.01)
        self.change_binding("changed-again")
        self.app.tasks.execute(self.app.tasks.claim())
        result = self.finish(batch["batch_id"])
        self.assertEqual(result["state"], "failed")
        self.assertIn("配置已改变", result["rows"][0]["error"])
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_stop_during_preparation_prevents_late_enqueue(self):
        from threading import Event, current_thread
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        original = self.app.tasks.prepare_submission
        def prepare(data):
            if current_thread().name.startswith("workflow-row"):
                entered.set()
                release.wait(3)
            return original(data)
        with patch.object(self.app.tasks, "prepare_submission", side_effect=prepare):
            batch, _ = self.start(rows=1)
            self.assertTrue(entered.wait(2))
            self.app.workflows.stop_batch({"batch_id": batch["batch_id"]})
            release.set()
            time.sleep(.15)
        self.assertEqual(self.app.tasks.history(), [])

    def test_database_reopen_preserves_batch_snapshot_and_does_not_enqueue(self):
        batch, _ = self.start(rows=2, concurrency=1)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.app.tasks.history():
            time.sleep(.01)
        self.app.workflows.stop()
        from frame_cadence.app import Application
        reopened = Application(self.fixture.directory, credentials=self.fixture.credentials)
        self.addCleanup(reopened.workflows.stop)
        reopened.workflows.recover()
        status = reopened.workflows.batch_status({"batch_id": batch["batch_id"]})
        self.assertEqual(status["state"], "unknown")
        self.assertEqual(len(reopened.tasks.history()), 1)
        self.assertEqual(reopened.canvases.load(self.canvas["id"]), self.original)

    def test_output_file_access_only_allows_persisted_row_and_index(self):
        batch, _ = self.start(rows=1)
        status = self.finish(batch["batch_id"])
        row = status["rows"][0]
        path = self.app.workflows.batch_file(batch["batch_id"], row["id"], 0)
        self.assertIn("Row 0", path.read_text(encoding="utf-8"))
        for value in (-1, 1, "0", True):
            with self.assertRaises(ValueError):
                self.app.workflows.batch_file(batch["batch_id"], row["id"], value)
        with self.assertRaises(ValueError):
            self.app.workflows.batch_file("0" * 32, row["id"], 0)
        with self.assertRaises(ValueError):
            self.app.workflows.batch_file(batch["batch_id"], "../../secret", 0)
        with patch.object(type(path), "is_symlink", return_value=True), self.assertRaises(ValueError):
            self.app.workflows.batch_file(batch["batch_id"], row["id"], 0)

    def test_optional_first_last_pair_requires_both_or_neither(self):
        node = self.fixture.image_node("frames")
        node["data"]["image_mode"] = "first_last_frame"
        graph = {"nodes": [node], "edges": [{"source": node["id"], "target": "target"}]}
        media = {"file": "x.png", "name": "x.png"}
        for values in ({"frames": media, "frames_end": ""}, {"frames": "", "frames_end": media}):
            with self.assertRaisesRegex(ValueError, "同时填写"):
                self.app.workflows._batch_graph(graph, values)
        self.assertEqual(self.app.workflows._batch_graph(graph, {"frames": "", "frames_end": ""})["edges"], [])

    def retry_row(self, batch, row, request_id=None):
        return self.app.workflows.retry_batch_row({"batch_id": batch, "row_id": row,
                                                  "request_id": request_id or str(uuid4())})

    def wait_tasks(self, count=1):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            tasks = self.app.tasks.history()
            if len(tasks) >= count:
                return tasks
            time.sleep(.02)
        self.fail("tasks were not enqueued")

    def test_retry_failed_stage_reuses_completed_stage_and_request(self):
        self.fixture.adapter.fail_on = "Second stage"
        batch, _ = self.start(rows=1)
        failed = self.finish(batch["batch_id"])
        row = failed["rows"][0]
        self.assertTrue(row["can_retry"])
        first = next(task for task in self.app.tasks.history() if task["state"] == "done")
        self.fixture.adapter.fail_on = None
        request = str(uuid4())
        self.retry_row(batch["batch_id"], row["id"], request)
        self.retry_row(batch["batch_id"], row["id"], request)
        result = self.finish(batch["batch_id"])
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(len(self.app.tasks.history()), 3)
        self.assertEqual(result["rows"][0]["result"]["outputs"][0]["task_id"], first["id"])
        self.retry_row(batch["batch_id"], row["id"], request)
        self.assertEqual(len(self.app.tasks.history()), 3)

    def test_true_unknown_is_visible_and_cannot_retry(self):
        batch, _ = self.start(rows=1)
        task = self.wait_tasks()[0]
        self.app.tasks.update(task["id"], "unknown", error="uncertain")
        result = self.finish(batch["batch_id"])
        row = result["rows"][0]
        self.assertEqual(row["task_id"], task["id"])
        self.assertEqual(row["task_state"], "unknown")
        self.assertFalse(row["can_retry"])
        with self.assertRaises(ValueError):
            self.retry_row(batch["batch_id"], row["id"])
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_stopped_retry_only_resumes_selected_row_and_reuses_task(self):
        batch, _ = self.start(rows=3, concurrency=1)
        task = self.wait_tasks()[0]
        stopped = self.app.workflows.stop_batch({"batch_id": batch["batch_id"]})
        self.app.tasks.execute(self.app.tasks.claim())
        row = stopped["rows"][0]
        self.retry_row(batch["batch_id"], row["id"])
        result = self.finish(batch["batch_id"])
        self.assertEqual([row["state"] for row in result["rows"]], ["done", "stopped", "stopped"])
        self.assertEqual(len(self.app.tasks.history()), 2)
        self.assertEqual(result["rows"][0]["result"]["outputs"][0]["task_id"], task["id"])

    def test_recovered_row_reuses_remote_task_and_poll_download_recovery(self):
        for task_state, expected in (("remote", "remote"), ("poll_failed", "remote"), ("download_failed", "ready")):
            with self.subTest(task_state=task_state):
                count = len(self.app.tasks.history())
                batch, _ = self.start(rows=1)
                task = self.wait_tasks(count + 1)[0]
                self.app.workflows.stop_batch({"batch_id": batch["batch_id"]})
                self.app.tasks.update(task["id"], task_state, error="interrupted")
                status = self.app.workflows.batch_status({"batch_id": batch["batch_id"]})
                row = status["rows"][0]
                self.retry_row(batch["batch_id"], row["id"])
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and self.app.tasks.attempt(task["id"])["state"] != expected:
                    time.sleep(.02)
                self.assertEqual(self.app.tasks.attempt(task["id"])["state"], expected)
                self.assertEqual(self.app.workflows.batch_status({"batch_id": batch["batch_id"]})["rows"][0]["task_id"], task["id"])
                self.app.tasks.update(task["id"], "done", remote=json.dumps({"text": "recovered"}))
                self.assertEqual(self.finish(batch["batch_id"])["rows"][0]["state"], "done")

    def test_export_retry_reuses_all_results_after_configuration_change(self):
        with patch("frame_cadence.workflow_output.stage_outputs", side_effect=OSError("output blocked")):
            batch, _ = self.start(rows=1)
            failed = self.finish(batch["batch_id"])
        self.assertEqual(failed["rows"][0]["state"], "failed")
        self.change_binding("changed-after-generation")
        self.retry_row(batch["batch_id"], failed["rows"][0]["id"])
        self.assertEqual(self.finish(batch["batch_id"])["state"], "done")
        self.assertEqual(len(self.app.tasks.history()), 2)

    def test_stop_retry_fences_old_worker_during_preparation(self):
        from threading import Event
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        original = self.app.tasks.prepare_submission
        calls = []
        def prepare(data):
            calls.append(data)
            if len(calls) == 1:
                entered.set()
                release.wait(4)
            return original(data)
        with patch.object(self.app.tasks, "prepare_submission", side_effect=prepare):
            batch, _ = self.start(rows=1)
            self.assertTrue(entered.wait(2))
            stopped = self.app.workflows.stop_batch({"batch_id": batch["batch_id"]})
            row = stopped["rows"][0]
            self.retry_row(batch["batch_id"], row["id"])
            self.wait_tasks()
            release.set()
            result = self.finish(batch["batch_id"])
        self.assertEqual(result["state"], "done", result)
        self.assertEqual(len(self.app.tasks.history()), 2)
        self.assertEqual(result["rows"][0]["progress"]["generation"], 1)

    def test_concurrent_retry_requests_create_one_attempt(self):
        from concurrent.futures import ThreadPoolExecutor
        self.fixture.adapter.fail_on = "Second stage"
        batch, _ = self.start(rows=1)
        row = self.finish(batch["batch_id"])["rows"][0]
        self.fixture.adapter.fail_on = None
        def retry():
            try:
                self.retry_row(batch["batch_id"], row["id"])
                return True
            except ValueError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: retry(), range(2)))
        self.assertEqual(sum(results), 1)
        self.assertEqual(self.finish(batch["batch_id"])["state"], "done")
        self.assertEqual(len(self.app.tasks.history()), 3)

    def test_retry_rows_share_scheduler_and_concurrency_limit(self):
        self.fixture.adapter.fail_on = "First stage"
        batch, _ = self.start(rows=3, concurrency=1)
        failed = self.finish(batch["batch_id"])
        self.fixture.adapter.fail_on = None
        with patch.object(self.app.workflows.batch_executor, "submit", wraps=self.app.workflows.batch_executor.submit) as submit:
            for row in failed["rows"]:
                self.retry_row(batch["batch_id"], row["id"])
            time.sleep(.1)
            self.assertEqual(submit.call_count, 1)
            status = self.app.workflows.batch_status({"batch_id": batch["batch_id"]})
            self.assertEqual(sum(row["state"] == "running" for row in status["rows"]), 1)
            self.assertEqual(sum(row["state"] == "queued" for row in status["rows"]), 2)
            self.assertEqual(self.finish(batch["batch_id"])["state"], "done")

    def test_stop_retry_during_export_cannot_publish_old_generation(self):
        from threading import Event
        from frame_cadence.workflow_output import stage_outputs, publish_staged
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        stages, published = [], []
        def stage(*args):
            result = stage_outputs(*args)
            stages.append(result)
            if len(stages) == 1:
                entered.set()
                release.wait(4)
            return result
        def publish(value):
            published.append(value)
            return publish_staged(value)
        with patch("frame_cadence.workflow_output.stage_outputs", side_effect=stage), patch(
                "frame_cadence.workflow_output.publish_staged", side_effect=publish):
            batch, _ = self.start(rows=1)
            for _ in range(2):
                self.wait_tasks(_ + 1)
                self.app.tasks.execute(self.app.tasks.claim())
            self.assertTrue(entered.wait(2))
            stopped = self.app.workflows.stop_batch({"batch_id": batch["batch_id"]})
            self.retry_row(batch["batch_id"], stopped["rows"][0]["id"])
            result = self.finish(batch["batch_id"])
            release.set()
            time.sleep(.15)
        self.assertEqual(result["state"], "done")
        self.assertEqual(len(stages), 2)
        self.assertEqual(len(published), 1)
        self.assertIs(published[0], stages[1])
        self.assertEqual(len(self.app.tasks.history()), 2)


if __name__ == "__main__":
    unittest.main()
