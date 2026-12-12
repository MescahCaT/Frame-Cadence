from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from frame_cadence.app import Application
from frame_cadence.references import save_reference
from frame_cadence.store import encode
import test_suppliers


class ConversationSessionTests(unittest.TestCase):
    setUp = test_suppliers.SupplierTests.setUp
    connection = staticmethod(test_suppliers.SupplierTests.connection)
    supplier = test_suppliers.SupplierTests.supplier
    saved = test_suppliers.SupplierTests.saved

    def session(self):
        account = self.app.catalog.save_supplier(self.supplier())
        node = self.saved(account)["connections"][0]["id"]
        return self.app.conversations.save({"model": "openai-chat", "node_id": node,
                                            "draft": "Unsaved message", "system": "Remember context"})

    def send(self, session, prompt="Hello", request_id=None):
        return self.app.conversations.send({"id": session["id"], "revision": session["revision"],
                                            "prompt": prompt, "request_id": request_id or str(uuid4())})

    def finish(self, result, state="done", answer="Hello back"):
        self.app.tasks.update(result["task_id"], state,
                              remote=encode({"request_id": result["task_id"], "text": answer}),
                              error="Fixture failure" if state != "done" else None)
        return self.app.conversations.load(result["id"])

    def test_session_metadata_draft_and_turns_survive_application_reopen(self):
        session = self.session()
        saved = self.app.conversations.save(session | {"title": "Named session", "draft": "Draft retained"})
        self.app = Application(self.directory, credentials=self.credentials, download=self.download)
        self.assertEqual(self.app.conversations.load(saved["id"]), saved)
        self.assertEqual(self.app.conversations.list()[0]["title"], "Named session")
        result = self.send(saved)
        completed = self.finish(result)
        self.app = Application(self.directory, credentials=self.credentials, download=self.download)
        self.assertEqual(self.app.conversations.load(saved["id"]), completed)
        self.assertEqual(completed["turns"][0]["prompt"], "Hello")
        self.assertEqual(completed["turns"][0]["answer"], "Hello back")

    def test_only_successful_turns_enter_context_and_failed_history_is_kept(self):
        session = self.session()
        session = self.finish(self.send(session, "Remember Ada"), answer="Hello Ada")
        session = self.finish(self.send(session, "Failed request"), "failed", "Must not enter context")
        session = self.finish(self.send(session, "Unknown request"), "unknown", "Unconfirmed answer")
        result = self.send(session, "What is my name?")
        snapshot = self.app.tasks.attempt(result["task_id"])["snapshot"]
        self.assertEqual(snapshot["params"]["messages"], [
            {"role": "user", "content": "Remember Ada"}, {"role": "assistant", "content": "Hello Ada"},
        ])
        self.assertEqual(len(self.app.conversations.load(session["id"])["turns"]), 4)

    def test_same_request_id_is_atomic_and_idempotent_across_concurrent_sends(self):
        session = self.session()
        request = str(uuid4())
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: self.send(session, request_id=request), range(4)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(len(self.app.tasks.history()), 1)
        self.assertEqual(len(self.app.conversations.load(session["id"])["turns"]), 1)
        reopened = Application(self.directory, credentials=self.credentials)
        self.assertEqual(reopened.conversations.send({"id": session["id"], "revision": session["revision"],
            "prompt": "Hello", "request_id": request}), results[0])

    def test_active_turn_blocks_second_send_and_unknown_does_not_auto_resubmit(self):
        session = self.session()
        result = self.send(session)
        pending = self.app.conversations.load(session["id"])
        with self.assertRaises(ValueError):
            self.send(pending, "Second")
        self.finish(result, "unknown")
        reopened = Application(self.directory, credentials=self.credentials)
        reopened.conversations.load(session["id"])
        self.assertIsNone(reopened.tasks.claim())
        self.assertEqual(len(reopened.tasks.history()), 1)

    def test_revision_conflict_and_cross_session_request_id_leave_no_partial_writes(self):
        session = self.session()
        updated = self.app.conversations.save(session | {"draft": "New draft"})
        with self.assertRaises(ValueError):
            self.app.conversations.save(session | {"title": "Stale title"})
        with self.assertRaises(ValueError):
            self.send(session)
        self.assertEqual(self.app.conversations.load(session["id"]), updated)
        self.assertEqual(self.app.tasks.history(), [])
        request = str(uuid4())
        self.send(updated, request_id=request)
        other = self.session()
        with self.assertRaises(ValueError):
            self.send(other, request_id=request)
        self.assertEqual(self.app.conversations.load(other["id"])["turns"], [])

    def test_validation_rejects_invalid_models_drafts_and_requests(self):
        for data in ({"model": "missing-model"}, {"draft": "x" * 20001}, {"system": []},
                     {"title": "x" * 81}, {"node_id": []}):
            with self.subTest(data=str(data)[:50]), self.assertRaises(ValueError):
                self.app.conversations.save(data)
        session = self.session()
        before = deepcopy(self.app.conversations.load(session["id"]))
        for values in ({"prompt": ""}, {"prompt": "x" * 20001}, {"request_id": "invalid"}):
            with self.subTest(values=str(values)[:50]), self.assertRaises(ValueError):
                self.app.conversations.send({"id": session["id"], "revision": session["revision"],
                                             "prompt": "Hello", "request_id": str(uuid4())} | values)
        self.assertEqual(self.app.conversations.load(session["id"]), before)
        self.assertEqual(self.app.tasks.history(), [])

    def test_manual_retry_chain_updates_existing_turn_and_next_context(self):
        session = self.session()
        result = self.send(session, "Remember Ada")
        self.finish(result, "failed", "")
        retry = self.app.tasks.action(result["task_id"], "retry")
        self.app.tasks.update(retry, "done", remote=encode({"text": "Hello Ada"}), error=None)
        loaded = self.app.conversations.load(session["id"])
        self.assertEqual(len(loaded["turns"]), 1)
        self.assertEqual(loaded["turns"][0]["task_id"], retry)
        next_result = self.send(loaded, "What is my name?")
        self.assertEqual(self.app.tasks.attempt(next_result["task_id"])["snapshot"]["params"]["messages"], [
            {"role": "user", "content": "Remember Ada"}, {"role": "assistant", "content": "Hello Ada"},
        ])

    def media_session(self, session, model="axeai-video", provider="axeai"):
        account = self.app.catalog.save_supplier(self.supplier(connections=[self.connection(provider, model, "fixture-media")]))
        node = self.saved(account)["connections"][0]["id"]
        return self.app.conversations.save(session | {"model": model, "node_id": node})

    def test_media_inputs_parameters_outputs_and_retry_survive_reopen(self):
        from io import BytesIO
        session = self.media_session(self.session())
        content = b"fixture image bytes"
        file = save_reference(self.app.tasks.reference_directory, BytesIO(content), len(content), "png")
        references = [{"kind": "image", "file": file, "name": "reference.png", "role": "first_frame"}]
        request = {"id": session["id"], "revision": session["revision"], "prompt": "Create a video",
                   "request_id": str(uuid4()), "references": references, "params": {"duration": 5}}
        result = self.app.conversations.send(request)
        self.app.tasks.update(result["task_id"], "failed", error="temporary failure")
        child = self.app.tasks.action(result["task_id"], "retry")
        self.app.tasks.update(child, "done", outputs=encode([str(self.directory / "video.mp4")]), error=None)
        self.app = Application(self.directory, credentials=self.credentials, download=self.download)
        turn = self.app.conversations.load(session["id"])["turns"][0]
        self.assertEqual((turn["kind"], turn["task_id"], turn["model_id"]), ("video", child, "axeai-video"))
        self.assertEqual(turn["references"], references)
        self.assertEqual(turn["params"]["duration"], 5)
        self.assertEqual(turn["outputs"], [str(self.directory / "video.mp4")])
        self.assertEqual(self.app.conversations.send(request)["task_ids"], result["task_ids"])
        self.assertEqual(len(self.app.conversations.load(session["id"])["turns"]), 1)

    def test_media_batch_preserves_order_and_idempotency(self):
        session = self.media_session(self.session(), "openai-image", "openai_images")
        request = {"id": session["id"], "revision": session["revision"],
                   "prompts": ["First image", "Second image"], "request_id": str(uuid4())}
        with ThreadPoolExecutor(max_workers=3) as executor:
            results = list(executor.map(lambda _: self.app.conversations.send(request), range(3)))
        self.assertTrue(all(result == results[0] for result in results))
        loaded = self.app.conversations.load(session["id"])
        self.assertEqual([turn["prompt"] for turn in loaded["turns"]], request["prompts"])
        self.assertEqual([turn["task_id"] for turn in loaded["turns"]], results[0]["task_ids"])
        self.assertEqual({turn["batch_id"] for turn in loaded["turns"]}, {results[0]["batch_id"]})

    def test_media_remains_independent_while_text_context_stays_ordered(self):
        session = self.session()
        text_node = session["node_id"]
        first = self.send(session, "Remember Ada")
        session = self.media_session(self.app.conversations.load(session["id"]))
        self.send(session, "Create video")
        session = self.app.conversations.load(session["id"])
        self.send(session, "Create another video")
        session = self.app.conversations.save(self.app.conversations.load(session["id"]) |
                                              {"model": "openai-chat", "node_id": text_node})
        with self.assertRaisesRegex(ValueError, "等待回答"):
            self.send(session, "Wait for earlier text")
        self.finish(first, answer="Hello Ada")
        result = self.send(self.app.conversations.load(session["id"]), "What is my name?")
        self.assertEqual(self.app.tasks.attempt(result["task_id"])["snapshot"]["params"]["messages"], [
            {"role": "user", "content": "Remember Ada"}, {"role": "assistant", "content": "Hello Ada"}])
        self.assertEqual(len(self.app.conversations.load(session["id"])["turns"]), 4)

    def test_invalid_media_input_leaves_no_partial_conversation_turn(self):
        session = self.media_session(self.session())
        for values in ({"params": {"duration": 999}}, {"references": [{"kind": "image", "file": "missing.png"}]},
                       {"prompts": []}, {"prompts": ["x"] * 101}, {"prompt": "x" * 8001}):
            with self.subTest(values=str(values)[:80]), self.assertRaises(ValueError):
                self.app.conversations.send({"id": session["id"], "revision": session["revision"],
                                            "prompt": "Create video", "request_id": str(uuid4())} | values)
        self.assertEqual(self.app.conversations.load(session["id"]), session)
        self.assertEqual(self.app.tasks.history(), [])

    def test_text_attachment_is_sent_with_prompt_and_restored(self):
        from io import BytesIO
        from test_protocols import Response
        session = self.session()
        content = b"fixture image bytes"
        file = save_reference(self.app.tasks.reference_directory, BytesIO(content), len(content), "png")
        references = [{"kind": "image", "file": file, "name": "scene.png"}]
        result = self.app.conversations.send({"id": session["id"], "revision": session["revision"],
            "prompt": "Describe the image", "references": references, "request_id": str(uuid4())})
        adapter = self.app.catalog.adapter(self.app.catalog.node(session["node_id"]))
        with patch.object(adapter.http, "open", return_value=Response({"choices": [
                {"message": {"content": "A scene"}, "finish_reason": "stop"}]})) as opened:
            self.app.tasks.execute(self.app.tasks.claim())
        import json
        payload = json.loads(opened.call_args.args[0].data)
        message = payload["messages"][-1]["content"]
        self.assertEqual(message[0], {"type": "text", "text": "Describe the image"})
        self.assertEqual(message[1]["type"], "image_url")
        self.assertTrue(message[1]["image_url"]["url"].startswith("data:image/png;base64,"))
        turn = self.app.conversations.load(session["id"])["turns"][0]
        self.assertEqual(turn["references"], references)
        self.assertEqual((turn["task_id"], turn["state"], turn["answer"]), (result["task_id"], "done", "A scene"))

    def test_preparation_rechecks_revision_without_holding_write_lock(self):
        session = self.media_session(self.session())
        entered, release = Event(), Event()
        original = self.app.tasks.prepare_submission
        def prepare(data):
            entered.set()
            release.wait(3)
            return original(data)
        with patch.object(self.app.tasks, "prepare_submission", side_effect=prepare), ThreadPoolExecutor() as pool:
            future = pool.submit(self.send, session, "Create a video")
            self.assertTrue(entered.wait(2))
            updated = self.app.conversations.save(session | {"draft": "Newer draft"})
            release.set()
            with self.assertRaisesRegex(ValueError, "其他窗口更新"):
                future.result()
        self.assertEqual(self.app.conversations.load(session["id"]), updated)
        self.assertEqual(self.app.tasks.history(), [])

    def test_manual_text_retry_during_preparation_prevents_stale_context(self):
        session = self.session()
        first = self.send(session, "Remember Ada")
        session = self.finish(first, "failed", "")
        entered, release = Event(), Event()
        original = self.app.tasks.prepare_submission
        def prepare(data):
            entered.set()
            release.wait(3)
            return original(data)
        with patch.object(self.app.tasks, "prepare_submission", side_effect=prepare), ThreadPoolExecutor() as pool:
            future = pool.submit(self.send, session, "What is my name?")
            self.assertTrue(entered.wait(2))
            child = self.app.tasks.action(first["task_id"], "retry")
            self.app.tasks.update(child, "done", remote=encode({"text": "Hello Ada"}), error=None)
            release.set()
            with self.assertRaisesRegex(ValueError, "记录已更新"):
                future.result()
        loaded = self.app.conversations.load(session["id"])
        self.assertEqual(len(loaded["turns"]), 1)
        self.assertEqual(loaded["turns"][0]["task_id"], child)
        result = self.send(loaded, "What is my name?")
        self.assertEqual(self.app.tasks.attempt(result["task_id"])["snapshot"]["params"]["messages"], [
            {"role": "user", "content": "Remember Ada"}, {"role": "assistant", "content": "Hello Ada"}])

    def test_v4_migration_backfills_each_text_attempt_and_keeps_seed_context(self):
        account = self.app.catalog.save_supplier(self.supplier())
        node = self.saved(account)["connections"][0]["id"]
        history = [{"role": "user", "content": "Earlier"}, {"role": "assistant", "content": "Earlier answer"}]
        self.app.tasks.submit({"model": "openai-chat", "node": node, "prompts": ["First", "Second"],
                               "messages": history})
        tasks = self.app.tasks.history()
        for task in tasks:
            self.app.tasks.update(task["id"], "done", remote=encode({"text": "Completed"}))
        with self.app.store.session() as db:
            db.execute("DROP TABLE conversation_turns")
            db.execute("DROP TABLE conversations")
            db.execute("DROP TABLE workflow_runs")
            db.execute("DROP TABLE workflows")
            db.execute("PRAGMA user_version=4")
        reopened = Application(self.directory, credentials=self.credentials)
        sessions = reopened.conversations.list()
        self.assertEqual({row["id"] for row in sessions}, {task["id"] for task in tasks})
        loaded = reopened.conversations.load(sessions[0]["id"])
        self.assertEqual(loaded["history"], history)
        self.assertEqual(len(loaded["turns"]), 1)
        sent = reopened.conversations.send({"id": loaded["id"], "revision": loaded["revision"],
                                            "prompt": "Follow up", "request_id": str(uuid4())})
        messages = reopened.tasks.attempt(sent["task_id"])["snapshot"]["params"]["messages"]
        self.assertEqual(messages, history + [{"role": "user", "content": loaded["turns"][0]["prompt"]},
                                              {"role": "assistant", "content": "Completed"}])
        reopened = Application(self.directory, credentials=self.credentials)
        self.assertEqual(len(reopened.conversations.list()), 2)


if __name__ == "__main__":
    unittest.main()
