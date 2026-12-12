from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import unittest
from uuid import uuid4

from frame_cadence.app import Application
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
        for data in ({"model": "openai-image"}, {"draft": "x" * 20001}, {"system": []},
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
