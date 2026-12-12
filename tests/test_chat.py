from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen
from uuid import uuid4

from frame_cadence.app import Application
from frame_cadence.scheduler import Scheduler
from frame_cadence.server import create_server
from test_workflow import Credentials


CHAT_RESPONSE = {
    "id": "chat-fixture", "model": "vendor/model-v1",
    "choices": [{"message": {"role": "assistant", "content": "第一镜：清晨。\n第二镜：推门。"},
                 "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 12, "completion_tokens": 20, "total_tokens": 32},
}


class ChatService(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            return self.send({"data": [{"id": "vendor/model-v1"}]})
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers.get("Authorization"), payload))
        self.send(self.server.reply, self.server.reply_status)


class ChatTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.credentials = Credentials()
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), ChatService)
        self.service.requests = []
        self.service.reply = deepcopy(CHAT_RESPONSE)
        self.service.reply_status = 200
        self.start_server(self.service)
        self.base = f"http://127.0.0.1:{self.service.server_port}/v1"
        self.download = Mock(side_effect=AssertionError("Text results must not download media"))
        self.app = self.open_app()
        self.node = self.app.catalog.save_node(self.node_data())

    def start_server(self, server):
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def open_app(self):
        return Application(self.directory, credentials=self.credentials, download=self.download)

    def node_data(self):
        return {"provider": "openai_chat", "label": "Chat fixture", "endpoint": self.base,
                "key": "fixture-chat-secret",
                "bindings": {"openai-chat": {"endpoint": "vendor/model-v1"}}}

    def submit(self, **values):
        return self.app.tasks.submit({"model": "openai-chat", "node": self.node,
                                      "prompts": ["写两个分镜"], "system": "只输出分镜", **values})

    def execute(self, batch):
        claimed = self.app.tasks.claim()
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["batch_id"], batch)
        self.app.tasks.execute(claimed)
        return self.app.tasks.attempt(claimed["id"])

    def canvas_data(self):
        return {
            "id": str(uuid4()), "name": "Text workflow", "revision": 0,
            "graph": {"version": 1, "nodes": [{
                "id": str(uuid4()), "type": "llm", "position": {"x": 1, "y": 2},
                "data": {"text": "写两个分镜", "system": "只输出分镜", "node": self.node},
            }], "edges": [], "viewport": {"x": 0, "y": 0, "zoom": 1}},
        }

    def run_data(self, canvas=None):
        data = deepcopy(canvas or self.canvas_data())
        return data | {"card_id": data["graph"]["nodes"][0]["id"], "request_id": str(uuid4())}

    def test_configuration_normalizes_full_url_and_preserves_secret_outside_state(self):
        data = self.node_data() | {"endpoint": self.base + "/chat/completions/"}
        node_id = self.app.catalog.save_node(data)
        self.app = self.open_app()
        node = self.app.catalog.node(node_id)
        self.assertEqual(node["endpoint"], self.base)
        self.assertEqual(node["bindings"]["openai-chat"]["endpoint"], "vendor/model-v1")
        self.assertEqual(self.credentials[node["account_id"]], "fixture-chat-secret")
        self.assertNotIn("fixture-chat-secret", json.dumps(self.app.catalog.state()))
        self.assertTrue(self.app.catalog.test_connection(node_id)["message"])

    def test_text_call_uses_bearer_messages_and_persists_result_without_media(self):
        prompt = "写分镜\n" + "长文本" * 1800
        batch = self.submit(prompts=[prompt])
        result = self.execute(batch)
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["snapshot"]["kind"], "text")
        self.assertEqual(result["remote"]["text"], CHAT_RESPONSE["choices"][0]["message"]["content"])
        self.assertEqual(result["remote"]["usage"], CHAT_RESPONSE["usage"])
        self.assertEqual(result["remote"]["request_id"], "chat-fixture")
        self.assertEqual(result["remote"]["model"], "vendor/model-v1")
        self.assertEqual(result["remote"]["finish_reason"], "stop")
        path, authorization, payload = self.service.requests[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(authorization, "Bearer fixture-chat-secret")
        self.assertEqual(payload["model"], "vendor/model-v1")
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["messages"], [
            {"role": "system", "content": "只输出分镜"}, {"role": "user", "content": prompt},
        ])
        self.assertIsNone(self.app.tasks.claim())
        self.download.assert_not_called()
        self.app = self.open_app()
        self.assertEqual(self.app.tasks.attempt(result["id"])["remote"], result["remote"])
        self.assertNotIn("fixture-chat-secret", json.dumps(self.app.tasks.history()))

    def test_http_errors_do_not_automatically_resubmit(self):
        for status, expected in ((401, "failed"), (429, "failed"), (500, "unknown")):
            with self.subTest(status=status):
                self.service.reply_status = status
                self.service.reply = {"error": "fixture rejection"}
                result = self.execute(self.submit())
                self.assertEqual(result["state"], expected)
                self.assertIn(str(status), result["error"])
                self.assertIsNone(self.app.tasks.claim())
        self.assertEqual(len(self.service.requests), 3)

    def test_malformed_empty_and_tool_only_responses_never_become_success(self):
        replies = ({}, {"choices": []},
                   {"choices": [{"message": {"content": ""}, "finish_reason": "stop"}]},
                   {"choices": [{"message": {"content": None, "refusal": "refused"},
                                 "finish_reason": "content_filter"}]},
                   {"choices": [{"message": {"content": None, "tool_calls": [{"id": "tool"}]},
                                 "finish_reason": "tool_calls"}]})
        for reply in replies:
            with self.subTest(reply=reply):
                self.service.reply = reply
                result = self.execute(self.submit())
                self.assertNotEqual(result["state"], "done")
                self.assertTrue(result["error"])
                self.assertIsNone(self.app.tasks.claim())

    def test_truncated_text_is_retained_and_marked(self):
        self.service.reply["choices"][0]["finish_reason"] = "length"
        result = self.execute(self.submit())
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["remote"]["finish_reason"], "length")
        self.assertTrue(result["remote"]["text"])

    def test_timeout_and_interrupted_submit_remain_unknown_after_reopen(self):
        adapter = self.app.catalog.adapter(self.app.catalog.node(self.node))
        with patch.object(adapter.local_http, "open", side_effect=TimeoutError("fixture timeout")):
            result = self.execute(self.submit())
        self.assertEqual(result["state"], "unknown")
        second = self.submit()
        interrupted = self.app.tasks.claim()
        self.assertEqual(interrupted["batch_id"], second)
        self.app = self.open_app()
        self.app.tasks.recover()
        self.assertEqual(self.app.tasks.attempt(interrupted["id"])["state"], "unknown")
        self.assertIsNone(self.app.tasks.claim())
        self.assertEqual(self.service.requests, [])

    def test_request_id_is_idempotent_after_reopen(self):
        request_id = str(uuid4())
        batch = self.submit(request_id=request_id)
        self.app = self.open_app()
        self.assertEqual(self.submit(request_id=request_id), batch)
        self.execute(batch)
        self.assertEqual(len(self.service.requests), 1)
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_input_limits_reject_without_creating_tasks(self):
        for values in ({"system": "x" * 20001}, {"system": []}, {"prompts": ["x" * 20001]}):
            with self.subTest(values=list(values)):
                with self.assertRaises(ValueError):
                    self.submit(**values)
        self.assertEqual(self.app.tasks.history(), [])

    def test_canvas_run_saves_configuration_task_link_and_replays_idempotently(self):
        data = self.run_data()
        result = self.app.canvases.run(data, self.app.tasks)
        replay = self.app.canvases.run(data, self.app.tasks)
        self.assertEqual(replay["task_id"], result["task_id"])
        self.assertEqual(len(self.app.tasks.history()), 1)
        loaded = self.app.canvases.load(data["id"])
        card = loaded["graph"]["nodes"][0]
        self.assertEqual(card["data"]["task_id"], result["task_id"])
        self.assertEqual(card["data"]["node"], self.node)
        self.assertEqual(card["data"]["system"], "只输出分镜")
        self.assertEqual(card["data"]["text"], "写两个分镜")
        task = self.app.tasks.attempt(result["task_id"])
        self.execute(task["batch_id"])
        self.app = self.open_app()
        reopened = self.app.canvases.load(data["id"])
        self.assertEqual(reopened, loaded)
        self.assertEqual(self.app.tasks.attempt(result["task_id"])["state"], "done")

    def test_canvas_run_blocks_active_and_unknown_tasks_without_resubmitting(self):
        first = self.app.canvases.run(self.run_data(), self.app.tasks)
        loaded = self.app.canvases.load(first["id"])
        with self.assertRaises(ValueError):
            self.app.canvases.run(self.run_data(loaded), self.app.tasks)
        claimed = self.app.tasks.claim()
        self.app.tasks.recover()
        self.assertEqual(self.app.tasks.attempt(claimed["id"])["state"], "unknown")
        with self.assertRaises(ValueError):
            self.app.canvases.run(self.run_data(loaded), self.app.tasks)
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_canvas_run_rolls_back_changes_when_validation_fails(self):
        canvas = self.canvas_data()
        self.app.canvases.save(canvas)
        saved = self.app.canvases.load(canvas["id"])
        request = self.run_data(saved)
        request["name"] = "Should not persist"
        request["graph"]["nodes"][0]["data"]["text"] = " "
        with self.assertRaises(ValueError):
            self.app.canvases.run(request, self.app.tasks)
        self.assertEqual(self.app.canvases.load(canvas["id"]), saved)
        self.assertEqual(self.app.tasks.history(), [])

    def test_stale_canvas_revision_rolls_back_enqueued_task(self):
        canvas = self.canvas_data()
        self.app.canvases.save(canvas)
        stale = self.app.canvases.load(canvas["id"])
        self.app.canvases.save(stale | {"name": "Updated in another window"})
        latest = self.app.canvases.load(canvas["id"])
        with self.assertRaises(ValueError):
            self.app.canvases.run(self.run_data(stale), self.app.tasks)
        self.assertEqual(self.app.canvases.load(canvas["id"]), latest)
        self.assertEqual(self.app.tasks.history(), [])
        with self.app.store.session() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM batches").fetchone()[0], 0)
        self.assertEqual(self.service.requests, [])

    def test_parallel_text_claims_obey_saved_limit_and_free_completed_slots(self):
        self.app.catalog.save_settings(self.app.catalog.get_settings() | {"text_concurrency": 2})
        self.submit(prompts=[f"Prompt {index}" for index in range(6)])
        self.app = self.open_app()
        self.assertEqual(self.app.catalog.get_settings()["text_concurrency"], 2)
        with ThreadPoolExecutor(max_workers=8) as executor:
            claimed = [item for item in executor.map(lambda _: self.app.tasks.claim(), range(8)) if item]
        self.assertEqual(len(claimed), 2)
        self.assertEqual(len({item["id"] for item in claimed}), 2)
        self.assertTrue(all(item["snapshot"]["kind"] == "text" for item in claimed))
        self.assertIsNone(self.app.tasks.claim())
        self.app.tasks.execute(claimed[0])
        self.assertEqual(self.app.tasks.attempt(claimed[0]["id"])["state"], "done")
        next_task = self.app.tasks.claim()
        self.assertIsNotNone(next_task)
        self.assertNotIn(next_task["id"], {item["id"] for item in claimed})
        self.assertIsNone(self.app.tasks.claim())

    def test_history_retry_blocks_canvas_until_latest_attempt_finishes(self):
        run = self.app.canvases.run(self.run_data(), self.app.tasks)
        initial = self.app.tasks.attempt(run["task_id"])
        self.service.reply_status = 401
        self.execute(initial["batch_id"])
        retry_id = self.app.tasks.action(initial["id"], "retry")
        loaded = self.app.canvases.load(run["id"])
        with self.assertRaises(ValueError):
            self.app.canvases.run(self.run_data(loaded), self.app.tasks)
        self.assertEqual(self.app.tasks.latest_attempt(initial["id"])["id"], retry_id)
        self.service.reply_status = 200
        self.execute(initial["batch_id"])
        latest = self.app.tasks.latest_attempt(initial["id"])
        self.assertEqual((latest["id"], latest["state"]), (retry_id, "done"))
        again = self.app.canvases.run(self.run_data(loaded), self.app.tasks)
        self.assertNotEqual(again["task_id"], initial["id"])
        self.assertEqual(len(self.service.requests), 2)

    def test_unknown_resubmit_chain_recovers_without_automatic_duplicate(self):
        run = self.app.canvases.run(self.run_data(), self.app.tasks)
        initial = self.app.tasks.attempt(run["task_id"])
        self.service.reply_status = 500
        self.execute(initial["batch_id"])
        self.assertEqual(self.app.tasks.latest_attempt(initial["id"])["state"], "unknown")
        resubmitted = self.app.tasks.action(initial["id"], "resubmit")
        loaded = self.app.canvases.load(run["id"])
        with self.assertRaises(ValueError):
            self.app.canvases.run(self.run_data(loaded), self.app.tasks)
        server = create_server(self.app)
        self.start_server(server)
        url = f"http://127.0.0.1:{server.server_port}/api/task?id={initial['id']}"
        with urlopen(url, timeout=5) as reply:
            pending = json.load(reply)
        self.assertEqual((pending["id"], pending["state"]), (resubmitted, "queued"))
        self.service.reply_status = 200
        self.execute(initial["batch_id"])
        self.app = self.open_app()
        latest = self.app.tasks.latest_attempt(initial["id"])
        self.assertEqual((latest["id"], latest["state"]), (resubmitted, "done"))
        self.assertIsNone(self.app.tasks.claim())
        self.assertEqual(len(self.service.requests), 2)

    def test_http_canvas_execution_and_reopen_use_persisted_task(self):
        server = create_server(self.app)
        self.start_server(server)
        origin = f"http://127.0.0.1:{server.server_port}"

        def api(path, payload=None):
            body = json.dumps(payload).encode() if payload is not None else None
            headers = {"Origin": origin, "X-Cadence": "1", "Content-Type": "application/json"}
            with urlopen(Request(origin + "/api/" + path, data=body, headers=headers), timeout=5) as reply:
                return json.load(reply)

        scheduler = Scheduler(self.app.tasks)
        worker = Thread(target=scheduler.run)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(scheduler.stop.set)
        data = self.run_data()
        result = api("canvas-run", data)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            task = api("task?id=" + result["task_id"])
            if task["state"] == "done":
                break
            time.sleep(0.02)
        self.assertEqual(task["state"], "done")
        self.assertEqual(task["remote"]["text"], CHAT_RESPONSE["choices"][0]["message"]["content"])
        loaded = api("canvas?id=" + data["id"])
        self.assertEqual(loaded["graph"]["nodes"][0]["data"]["task_id"], result["task_id"])
        self.assertEqual(len(self.service.requests), 1)
        self.assertNotIn("fixture-chat-secret", json.dumps(loaded))
        self.download.assert_not_called()
