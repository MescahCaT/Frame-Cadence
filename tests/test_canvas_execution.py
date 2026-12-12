from copy import deepcopy
from threading import Event, current_thread
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from frame_cadence.canvas_execution import CanvasExecution
from frame_cadence.provider import ProviderError
from frame_cadence.store import decode
import test_canvas_generation as fixtures


class HoldingExecutor:
    def submit(self, function, *args):
        self.work = (function, args)

    def shutdown(self, **kwargs):
        pass


class CanvasExecutionTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CanvasGenerationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.app = self.fixture.app
        self.execution = CanvasExecution(self.app.store, self.app.canvases, self.app.tasks)
        self.addCleanup(self.execution.close)

    def chain(self):
        first = self.fixture.card("text", "Subject", mode="input")
        a = self.fixture.generate("text", "openai-chat", "Write")
        b = self.fixture.generate("text", "openai-chat", "Polish")
        other = self.fixture.generate("text", "openai-chat", "Separate")
        canvas = self.fixture.canvas([first, a, b, other], [(first, a), (a, b)])
        return canvas, first, a, b, other

    def request(self, canvas, **options):
        return deepcopy(canvas) | {"request_id": str(uuid4()), **options}

    def finish(self, run_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            task = self.app.tasks.claim()
            if task:
                self.app.tasks.execute(task)
            result = self.execution.status({"run_id": run_id})
            if result["state"] not in ("queued", "running", "stopping"):
                return result
            time.sleep(0.01)
        self.fail("execution did not finish")

    def test_scopes_preflight_and_no_side_effects(self):
        canvas, first, a, b, other = self.chain()
        for scope, target, expected in (("until", b, [a["id"], b["id"]]),
                                        ("from", a, [a["id"], b["id"]]),
                                        ("current", a, [a["id"]])):
            plan = self.execution.plan(canvas | {"scope": scope, "card_id": target["id"]})
            self.assertEqual(plan["node_ids"], expected)
            self.assertTrue(plan["can_run"])
        plan = self.execution.plan(canvas | {"scope": "current", "card_id": b["id"]})
        self.assertFalse(plan["can_run"])
        self.assertIn("上游", plan["errors"][0]["message"])
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.app.canvases.list(), [])

    def test_chain_run_reuse_revision_and_history(self):
        canvas, first, a, b, other = self.chain()
        data = self.request(canvas, scope="until", card_id=b["id"])
        started = self.execution.start(data)
        same = self.execution.start(data)
        self.assertEqual(started["run_id"], same["run_id"])
        done = self.finish(started["run_id"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["progress"]["completed"], 2)
        self.assertEqual(len(self.app.tasks.history()), 2)
        loaded = self.app.canvases.load(canvas["id"])
        plan = self.execution.plan(loaded | {"scope": "until", "card_id": b["id"]})
        self.assertEqual([item["action"] for item in plan["nodes"]], ["reuse", "reuse"])
        history = self.execution.history({"id": canvas["id"], "card_id": a["id"]})["items"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["text"], "Generated scene")
        self.assertNotIn("fixture-text-key", str(history))
        self.assertNotIn(str(self.fixture.directory), str(history))

    def test_stale_propagation_ignores_layout_but_tracks_binding(self):
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        self.assertEqual(self.finish(run["run_id"])["state"], "done")
        loaded = self.app.canvases.load(canvas["id"])
        loaded["graph"]["nodes"][1]["position"]["x"] = 100
        loaded["graph"]["nodes"][1]["data"]["title"] = "Name only"
        result = self.execution.validate(loaded)["by_node"]
        self.assertFalse(result[a["id"]]["stale"])
        loaded["graph"]["nodes"][0]["data"]["text"] = "Changed subject"
        result = self.execution.validate(loaded)["by_node"]
        self.assertTrue(result[a["id"]]["stale"])
        self.assertTrue(result[b["id"]]["stale"])
        loaded["graph"]["nodes"][0]["data"]["text"] = "Subject"
        with self.app.store.session() as db:
            node = db.execute("SELECT bindings FROM nodes WHERE id=?", (self.fixture.text_node,)).fetchone()
            bindings = decode(node["bindings"])
            bindings["openai-chat"]["endpoint"] = "vendor/changed-model"
            import json
            db.execute("UPDATE nodes SET bindings=? WHERE id=?", (json.dumps(bindings), self.fixture.text_node))
        self.assertTrue(self.execution.validate(loaded)["by_node"][a["id"]]["stale"])

    def wait_for_task(self, run_id):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            status = self.execution.status({"run_id": run_id})
            if status["progress"].get("task_id"):
                return status["progress"]["task_id"]
            time.sleep(0.01)
        self.fail("task was not queued")

    def wait_for_stop(self, run_id):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            status = self.execution.status({"run_id": run_id})
            if status["state"] == "stopped":
                return status
            time.sleep(0.01)
        self.fail("orchestration did not stop promptly")

    def test_stop_detaches_current_task_then_resume_reuses_its_result(self):
        canvas, first, a, b, other = self.chain()
        started = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        task_id = self.wait_for_task(started["run_id"])
        self.execution.stop({"run_id": started["run_id"]})
        stopped = self.wait_for_stop(started["run_id"])
        self.assertEqual(stopped["state"], "stopped")
        self.assertEqual(stopped["progress"]["completed"], 0)
        self.assertEqual(stopped["progress"]["task_id"], task_id)
        self.assertEqual(self.app.tasks.attempt(task_id)["state"], "queued")
        self.assertEqual(len(self.app.tasks.history()), 1)
        with self.assertRaisesRegex(ValueError, "不能自动重发"):
            self.execution.resume({"run_id": started["run_id"]})
        self.app.tasks.execute(self.app.tasks.claim())
        self.execution.resume({"run_id": started["run_id"]})
        self.assertEqual(self.finish(started["run_id"])["state"], "done")
        self.assertEqual(len(self.app.tasks.history()), 2)

    def test_running_plan_allows_independent_node_but_reserves_pending_nodes_and_inputs(self):
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        task_id = self.wait_for_task(run["run_id"])
        protected = self.execution.status({"run_id": run["run_id"]})["protected_node_ids"]
        self.assertEqual(set(protected), {first["id"], a["id"], b["id"]})
        loaded = self.app.canvases.load(canvas["id"])
        loaded["graph"]["nodes"][-1]["data"]["text"] = "Independent edit"
        saved = self.app.canvases.save(loaded)
        loaded["revision"] = saved["revision"]
        independent = self.fixture.run_card(loaded, other)
        self.assertNotEqual(independent["task_id"], task_id)
        for target in (a, b):
            current = self.app.canvases.load(canvas["id"])
            with self.assertRaisesRegex(ValueError, "参与画布执行|进行中"):
                self.fixture.run_card(current, target)
        changed = self.app.canvases.load(canvas["id"])
        changed["graph"]["nodes"][0]["data"]["text"] = "Changed reserved input"
        with self.assertRaisesRegex(ValueError, "不可修改或删除"):
            self.app.canvases.save(changed)
        self.execution.stop({"run_id": run["run_id"]})
        self.wait_for_stop(run["run_id"])

    def test_stopped_plan_allows_new_independent_batch_and_blocks_hidden_active_task(self):
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        task_id = self.wait_for_task(run["run_id"])
        self.execution.stop({"run_id": run["run_id"]})
        self.wait_for_stop(run["run_id"])
        loaded = self.app.canvases.load(canvas["id"])
        loaded["graph"]["nodes"][1]["data"]["task_id"] = ""
        saved = self.app.canvases.save(loaded)
        loaded = self.app.canvases.load(canvas["id"])
        self.assertEqual(loaded["graph"]["nodes"][1]["data"]["task_id"], task_id)
        with self.assertRaisesRegex(ValueError, "进行中|待核对"):
            self.execution.start(self.request(loaded, scope="current", card_id=a["id"]))
        independent = self.execution.start(self.request(loaded, scope="current", card_id=other["id"]))
        self.wait_for_task(independent["run_id"])
        self.assertEqual(self.app.tasks.attempt(task_id)["state"], "queued")
        self.execution.stop({"run_id": independent["run_id"]})
        self.wait_for_stop(independent["run_id"])
        self.assertEqual(len(self.app.tasks.history()), 2)

    def test_stop_racing_with_final_update_wins_and_repeated_stop_is_stable(self):
        canvas, first, a, b, other = self.chain()
        original = self.execution._update
        def update(run_id, attempt, **values):
            if values.get("state") == "done":
                self.execution.stop({"run_id": run_id})
            return original(run_id, attempt, **values)
        with patch.object(self.execution, "_update", side_effect=update):
            run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
            self.assertEqual(self.finish(run["run_id"])["state"], "stopped")
        before = self.execution.status({"run_id": run["run_id"]})
        after = self.execution.stop({"run_id": run["run_id"]})
        self.assertEqual(after["updated"], before["updated"])
        self.assertEqual(after["state"], "stopped")

    def test_old_worker_update_cannot_overwrite_resumed_attempt(self):
        self.execution.executor.shutdown(wait=True)
        self.execution.executor = HoldingExecutor()
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
        old_work = self.execution.executor.work
        self.execution.stop({"run_id": run["run_id"]})
        self.assertEqual(self.execution.status({"run_id": run["run_id"]})["state"], "stopped")
        self.execution.resume({"run_id": run["run_id"]})
        old_work[0](*old_work[1])
        self.assertEqual(self.app.tasks.history(), [])
        self.assertFalse(self.execution._update(run["run_id"], 0, state="done"))
        self.assertEqual(self.execution.status({"run_id": run["run_id"]})["state"], "queued")

    def test_resume_rejects_remaining_node_started_by_another_batch(self):
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        self.wait_for_task(run["run_id"])
        self.execution.stop({"run_id": run["run_id"]})
        self.app.tasks.execute(self.app.tasks.claim())
        loaded = self.app.canvases.load(canvas["id"])
        independent = self.fixture.run_card(loaded, b)
        with self.assertRaisesRegex(ValueError, "剩余节点已有"):
            self.execution.resume({"run_id": run["run_id"]})
        self.app.tasks.execute(self.app.tasks.claim())
        with self.assertRaisesRegex(ValueError, "另一批任务更新"):
            self.execution.resume({"run_id": run["run_id"]})
        self.assertEqual(self.app.tasks.attempt(independent["task_id"])["state"], "done")
        self.assertEqual(len(self.app.tasks.history()), 2)

    def test_stop_before_enqueue_never_submits_downstream(self):
        canvas, first, a, b, other = self.chain()
        original = self.execution._update
        def update(run_id, attempt, **values):
            result = original(run_id, attempt, **values)
            if values.get("state") == "running":
                self.execution.stop({"run_id": run_id})
            return result
        with patch.object(self.execution, "_update", side_effect=update):
            run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
            self.wait_for_stop(run["run_id"])
        self.assertEqual(self.app.tasks.history(), [])

    def test_save_preserves_worker_task_reference_and_rejects_deleting_background_node(self):
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        task_id = self.wait_for_task(run["run_id"])
        loaded = self.app.canvases.load(canvas["id"])
        loaded["graph"]["nodes"][1]["data"]["task_id"] = ""
        self.app.canvases.save(loaded)
        self.assertEqual(self.app.canvases.load(canvas["id"])["graph"]["nodes"][1]["data"]["task_id"], task_id)
        self.execution.stop({"run_id": run["run_id"]})
        loaded = self.app.canvases.load(canvas["id"])
        loaded["graph"]["nodes"] = [node for node in loaded["graph"]["nodes"] if node["id"] != a["id"]]
        loaded["graph"]["edges"] = []
        with self.assertRaisesRegex(ValueError, "不可删除"):
            self.app.canvases.save(loaded)

    def test_stop_does_not_wait_for_slow_preflight_or_enqueue_after_it(self):
        canvas, first, a, b, other = self.chain()
        entered, release = Event(), Event()
        self.addCleanup(release.set)
        original = self.app.tasks.prepare_submission
        def prepare(data):
            if current_thread().name.startswith("canvas"):
                entered.set()
                if not release.wait(3):
                    raise ValueError("fixture preflight timeout")
            return original(data)
        with patch.object(self.app.tasks, "prepare_submission", side_effect=prepare):
            run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
            self.assertTrue(entered.wait(2))
            began = time.monotonic()
            self.assertEqual(self.execution.stop({"run_id": run["run_id"]})["state"], "stopped")
            self.assertLess(time.monotonic() - began, 1)
            release.set()
        self.assertEqual(self.app.tasks.history(), [])

    def test_unknown_is_never_automatically_resubmitted(self):
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            history = self.app.tasks.history()
            if history:
                self.app.tasks.update(history[0]["id"], "unknown", error="Uncertain")
                break
            time.sleep(0.01)
        self.assertEqual(self.finish(run["run_id"])["state"], "unknown")
        with self.assertRaisesRegex(ValueError, "不能自动重发"):
            self.execution.resume({"run_id": run["run_id"]})
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_busy_canvas_blocked_and_stop_before_start_has_no_tasks(self):
        self.execution.executor.shutdown(wait=True)
        holding = HoldingExecutor()
        self.execution.executor = holding
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
        loaded = self.app.canvases.load(canvas["id"])
        with self.assertRaisesRegex(ValueError, "正在执行"):
            self.execution.start(self.request(loaded, scope="current", card_id=a["id"]))
        self.execution.stop({"run_id": run["run_id"]})
        function, args = holding.work
        function(*args)
        self.assertEqual(self.execution.status({"run_id": run["run_id"]})["state"], "stopped")
        self.assertEqual(self.app.tasks.history(), [])

    def test_failed_step_resume_does_not_repeat_successful_nodes(self):
        canvas, first, a, b, other = self.chain()
        original_submit = self.fixture.text.submit
        attempts = []

        def submit(snapshot, identity):
            attempts.append(snapshot["params"]["prompt"])
            if len(attempts) == 2:
                raise ProviderError("fixture failed", terminal=True)
            return original_submit(snapshot, identity)

        self.fixture.text.submit = submit
        started = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        failed = self.finish(started["run_id"])
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["progress"]["completed"], 1)
        self.execution.resume({"run_id": started["run_id"]})
        result = self.finish(started["run_id"])
        self.assertEqual(result["state"], "done")
        self.assertEqual(len(attempts), 3)
        self.assertEqual(sum("Subject" in prompt for prompt in attempts), 1)

    def test_restart_keeps_submitted_task_and_resumes_without_duplicate(self):
        canvas, first, a, b, other = self.chain()
        started = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            row = self.execution.status({"run_id": started["run_id"]})
            if row["progress"].get("task_id"):
                break
            time.sleep(0.01)
        self.execution.close()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and self.execution.status({"run_id": started["run_id"]})["state"] != "unknown":
            time.sleep(0.01)
        queued = self.app.tasks.claim()
        self.assertIsNotNone(queued)
        self.app.tasks.execute(queued)
        resumed = CanvasExecution(self.app.store, self.app.canvases, self.app.tasks)
        self.addCleanup(resumed.close)
        resumed.resume({"run_id": started["run_id"]})
        self.execution = resumed
        self.assertEqual(self.finish(started["run_id"])["state"], "done")
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_start_cannot_hide_stored_active_task(self):
        canvas, first, a, b, other = self.chain()
        self.fixture.run_card(canvas, a)
        saved = self.app.canvases.load(canvas["id"])
        saved["graph"]["nodes"][1]["data"]["task_id"] = ""
        with self.assertRaisesRegex(ValueError, "进行中|待核对"):
            self.execution.start(self.request(saved, scope="current", card_id=a["id"]))
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_manual_retry_success_is_reused_by_resume_and_duplicate_resume(self):
        canvas, first, a, b, other = self.chain()
        original_submit = self.fixture.text.submit
        calls = []

        def submit(snapshot, identity):
            calls.append(identity)
            if len(calls) == 2:
                raise ProviderError("fixture failed", terminal=True)
            return original_submit(snapshot, identity)

        self.fixture.text.submit = submit
        run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        failed = self.finish(run["run_id"])
        original_task = failed["progress"]["task_id"]
        retried = self.app.tasks.action(original_task, "retry")
        claim = self.app.tasks.claim()
        self.assertEqual(claim["id"], retried)
        self.app.tasks.execute(claim)
        request = {"run_id": run["run_id"], "request_id": str(uuid4())}
        self.execution.resume(request)
        done = self.finish(run["run_id"])
        self.assertEqual(done["state"], "done")
        self.assertEqual(done["result"][-1]["task_id"], retried)
        self.assertEqual(self.execution.resume(request)["state"], "done")
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(self.app.tasks.history()), 3)

    def test_stop_wrong_canvas_does_not_mutate_run(self):
        self.execution.executor.shutdown(wait=True)
        self.execution.executor = HoldingExecutor()
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
        with self.assertRaisesRegex(ValueError, "不匹配"):
            self.execution.stop({"run_id": run["run_id"], "id": str(uuid4())})
        self.assertEqual(self.execution.status({"run_id": run["run_id"]})["state"], "queued")

    def test_resume_rejects_saved_and_unsaved_input_changes_but_allows_layout(self):
        self.execution.executor.shutdown(wait=True)
        holding = HoldingExecutor()
        self.execution.executor = holding
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
        self.execution.stop({"run_id": run["run_id"]})
        holding.work[0](*holding.work[1])
        current = self.app.canvases.load(canvas["id"])
        edited = deepcopy(current["graph"])
        edited["nodes"][0]["data"]["text"] = "Unsaved edit"
        with self.assertRaisesRegex(ValueError, "输入或连线已改变"):
            self.execution.resume({"run_id": run["run_id"], "graph": edited})
        current["graph"]["nodes"][0]["data"]["text"] = "Saved edit"
        saved = self.app.canvases.save(current)
        with self.assertRaisesRegex(ValueError, "输入或连线已改变"):
            self.execution.resume({"run_id": run["run_id"]})
        current["revision"] = saved["revision"]
        current["graph"]["nodes"][0]["data"]["text"] = "Subject"
        current["graph"]["nodes"][0]["position"]["x"] = 500
        current["graph"]["nodes"][0]["data"]["title"] = "Renamed"
        self.app.canvases.save(current)
        self.assertEqual(self.execution.resume({"run_id": run["run_id"], "graph": current["graph"]})["state"], "queued")

    def test_single_node_refuses_stale_upstream_and_legacy_unknown_revision(self):
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="until", card_id=b["id"]))
        self.assertEqual(self.finish(run["run_id"])["state"], "done")
        loaded = self.app.canvases.load(canvas["id"])
        loaded["graph"]["nodes"][0]["data"]["text"] = "Changed upstream"
        count = len(self.app.tasks.history())
        with self.assertRaisesRegex(ValueError, "上游.*过期"):
            self.fixture.run_card(loaded, b)
        self.assertEqual(len(self.app.tasks.history()), count)
        loaded["graph"]["nodes"][0]["data"]["text"] = "Subject"
        a_task = loaded["graph"]["nodes"][1]["data"]["task_id"]
        with self.app.store.session() as db:
            snapshot = decode(db.execute("SELECT snapshot FROM attempts WHERE id=?", (a_task,)).fetchone()["snapshot"])
            snapshot.pop("input_revision")
            from frame_cadence.store import encode
            db.execute("UPDATE attempts SET snapshot=? WHERE id=?", (encode(snapshot), a_task))
        with self.assertRaisesRegex(ValueError, "上游.*过期"):
            self.fixture.run_card(loaded, b)
        self.assertEqual(len(self.app.tasks.history()), count)

    def test_resume_rejects_changed_supplier_binding_without_graph_edits(self):
        self.execution.executor.shutdown(wait=True)
        holding = HoldingExecutor()
        self.execution.executor = holding
        canvas, first, a, b, other = self.chain()
        run = self.execution.start(self.request(canvas, scope="current", card_id=a["id"]))
        self.execution.stop({"run_id": run["run_id"]})
        holding.work[0](*holding.work[1])
        with self.app.store.session() as db:
            value = decode(db.execute("SELECT bindings FROM nodes WHERE id=?", (self.fixture.text_node,)).fetchone()["bindings"])
            value["openai-chat"]["endpoint"] = "vendor/changed-model"
            from frame_cadence.store import encode
            db.execute("UPDATE nodes SET bindings=? WHERE id=?", (encode(value), self.fixture.text_node))
        with self.assertRaisesRegex(ValueError, "供应商连接或模型配置已改变"):
            self.execution.resume({"run_id": run["run_id"]})
        self.assertEqual(self.app.tasks.history(), [])


if __name__ == "__main__":
    unittest.main()
