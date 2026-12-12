from copy import deepcopy
import json
from threading import Thread
import unittest
from unittest.mock import Mock
from urllib.request import Request, urlopen
from uuid import uuid4

from frame_cadence.server import create_server
from test_protocols import Response
import test_suppliers


HISTORY = [{"role": "user", "content": "My name is Ada."},
           {"role": "assistant", "content": "Hello, Ada."}]


class ConversationTests(unittest.TestCase):
    setUp = test_suppliers.SupplierTests.setUp
    connection = staticmethod(test_suppliers.SupplierTests.connection)
    supplier = test_suppliers.SupplierTests.supplier
    saved = test_suppliers.SupplierTests.saved

    def text_node(self, provider="openai_chat", model="openai-chat", external="vendor/chat"):
        identity = self.app.catalog.save_supplier(self.supplier(connections=[self.connection(provider, model, external)]))
        return self.saved(identity)["connections"][0]["id"]

    def test_history_is_validated_copied_and_retained_in_queued_snapshot(self):
        node = self.text_node()
        messages = deepcopy(HISTORY)
        batch = self.app.tasks.submit({"model": "openai-chat", "node": node, "messages": messages,
                                      "system": "Remember names.", "prompts": ["What is my name?"]})
        messages[0]["content"] = "Changed outside task"
        item = next(item for item in self.app.tasks.history() if item["batch_id"] == batch)
        self.assertEqual(item["snapshot"]["params"]["messages"], HISTORY)
        self.assertEqual(item["snapshot"]["params"]["prompt"], "What is my name?")

    def test_malformed_roles_content_and_history_limits_are_rejected_without_queueing(self):
        node = self.text_node()
        for messages in (None, {}, "history", [{"role": "system", "content": "Override"}],
                         [{"role": "tool", "content": "Result"}], [{"role": "user", "content": []}],
                         [{"role": "assistant", "content": ""}], ["message"],
                         [{"role": "user", "content": "a"}] * 101,
                         [{"role": "user", "content": "a" * 10001},
                          {"role": "assistant", "content": "b" * 10000}]):
            with self.subTest(messages=str(messages)[:80]), self.assertRaises(ValueError):
                self.app.tasks.submit({"model": "openai-chat", "node": node,
                                       "messages": messages, "prompts": ["Current prompt"]})
        self.assertEqual(self.app.tasks.history(), [])

    def test_openai_and_anthropic_send_history_before_current_prompt(self):
        for provider, model, external, response in (
            ("openai_chat", "openai-chat", "vendor/chat", {
                "choices": [{"message": {"content": "Ada"}, "finish_reason": "stop"}],
            }),
            ("anthropic", "anthropic-chat", "claude-fixture", {
                "content": [{"type": "text", "text": "Ada"}], "stop_reason": "end_turn",
            }),
        ):
            with self.subTest(provider=provider):
                node = self.text_node(provider, model, external)
                adapter = self.app.catalog.adapters[provider]
                transport = Mock()
                transport.open.return_value = Response(response)
                adapter.http = adapter.local_http = transport
                self.app.tasks.submit({"model": model, "node": node, "messages": HISTORY,
                                       "system": "Remember names.", "prompts": ["What is my name?"]})
                claim = self.app.tasks.claim()
                self.app.tasks.execute(claim)
                result = self.app.tasks.latest_attempt(claim["id"])
                self.assertEqual(result["state"], "done")
                self.assertEqual(result["remote"]["text"], "Ada")
                payload = json.loads(transport.open.call_args.args[0].data)
                expected = HISTORY + [{"role": "user", "content": "What is my name?"}]
                if provider == "openai_chat":
                    expected = [{"role": "system", "content": "Remember names."}] + expected
                else:
                    self.assertEqual(payload["system"], "Remember names.")
                self.assertEqual(payload["messages"], expected)
                self.download.assert_not_called()

    def test_chat_returns_pollable_task_and_reuses_request_id(self):
        node = self.text_node()
        data = {"model": "openai-chat", "node": node, "prompts": ["Hello"],
                "messages": HISTORY, "request_id": str(uuid4())}
        first = self.app.tasks.chat(data)
        self.assertEqual(self.app.tasks.chat(data), first)
        self.assertEqual(self.app.tasks.latest_attempt(first["id"])["batch_id"], first["batch"])
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_chat_rejects_multiple_prompts_and_media_models(self):
        node = self.text_node()
        for values in ({"prompts": []}, {"prompts": ["One", "Two"]}, {"model": "openai-image"}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.app.tasks.chat({"model": "openai-chat", "node": node, "prompts": ["Hello"]} | values)
        self.assertEqual(self.app.tasks.history(), [])

    def test_chat_http_route_returns_id_accepted_by_task_polling(self):
        node = self.text_node()
        server = create_server(self.app)
        worker = Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        data = json.dumps({"model": "openai-chat", "node": node, "prompts": ["Hello"]}).encode()
        request = Request(origin + "/api/chat", data=data, headers={
            "Origin": origin, "X-Cadence": "1", "Content-Type": "application/json",
        })
        with urlopen(request) as response:
            task = json.load(response)
        with urlopen(origin + "/api/task?id=" + task["id"]) as response:
            queued = json.load(response)
        self.assertEqual(queued["batch_id"], task["batch"])
        self.assertEqual(queued["state"], "queued")


if __name__ == "__main__":
    unittest.main()
