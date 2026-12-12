from base64 import b64encode
from copy import deepcopy
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4

from frame_cadence.app import Application
from frame_cadence.config import MODEL_BY_ID
from frame_cadence.new_providers import OpenAIChatProvider
from frame_cadence.provider import ProviderError
from frame_cadence.references import normalize_references, save_reference
from test_chat import CHAT_RESPONSE, ChatService
from test_workflow import Credentials


class AttachmentService(ChatService):
    def do_GET(self):
        self.server.events.append(("GET", self.path, self.headers.get("Authorization")))
        if self.path == "/v1/capabilities":
            return self.send(self.server.capabilities, self.server.capability_status)
        super().do_GET()

    def do_POST(self):
        self.server.events.append(("POST", self.path, self.headers.get("Authorization")))
        super().do_POST()


class TextReferencesTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), AttachmentService)
        self.service.events = []
        self.service.requests = []
        self.service.reply = deepcopy(CHAT_RESPONSE)
        self.service.reply_status = 200
        self.service.capabilities = {"chat": {"images": True, "videos": True, "reference_limit": 10}}
        self.service.capability_status = 200
        thread = Thread(target=lambda: self.service.serve_forever(poll_interval=0.01))
        thread.start()
        self.addCleanup(self.service.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.service.shutdown)
        self.app = Application(self.directory, credentials=Credentials())
        self.node = self.add_node("vendor/vision")

    def add_node(self, model):
        return self.app.catalog.save_node({
            "provider": "openai_chat", "label": model,
            "endpoint": f"http://127.0.0.1:{self.service.server_port}/v1", "key": "fixture-secret",
            "bindings": {"openai-chat": model},
        })

    def uploaded(self, extension, content):
        file_id = save_reference(self.app.tasks.reference_directory, BytesIO(content), len(content), extension)
        return {"kind": "video" if extension == "mp4" else "image", "file": file_id,
                "name": "input." + extension}

    def data(self, references=(), **values):
        return {"model": "openai-chat", "node": self.node, "prompts": ["Analyze the attachments"],
                "references": list(references), **values}

    def execute(self, data):
        self.app.tasks.submit(data)
        task = self.app.tasks.claim()
        self.assertIsNotNone(task)
        self.app.tasks.execute(task)
        return self.app.tasks.attempt(task["id"])

    def test_plain_text_keeps_string_system_and_history(self):
        history = [{"role": "user", "content": "Earlier question"},
                   {"role": "assistant", "content": "Earlier answer"}]
        result = self.execute(self.data(system="System", messages=history))
        self.assertEqual(result["state"], "done")
        payload = self.service.requests[0][2]
        self.assertEqual(payload, {"model": "vendor/vision", "stream": False, "messages": [
            {"role": "system", "content": "System"}, *history,
            {"role": "user", "content": "Analyze the attachments"},
        ]})
        self.assertEqual([event[:2] for event in self.service.events], [("POST", "/v1/chat/completions")])

    def test_image_url_and_file_are_sent_as_real_content_blocks(self):
        image = self.uploaded("png", b"fixture image bytes")
        remote = {"kind": "image", "url": "https://media.example/image.png"}
        result = self.execute(self.data([remote, image]))
        self.assertEqual(result["state"], "done")
        payload = self.service.requests[0][2]
        self.assertEqual(payload["messages"][-1]["content"], [
            {"type": "text", "text": "Analyze the attachments"},
            {"type": "image_url", "image_url": {"url": remote["url"]}},
            {"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + b64encode(b"fixture image bytes").decode("ascii")}},
        ])
        self.assertEqual(result["snapshot"]["references"], [remote, image])
        self.assertEqual(set(payload), {"model", "messages", "stream"})
        self.assertNotIn("reference_content", result["snapshot"]["params"])

    def test_muse_checks_capability_and_preserves_mixed_reference_order(self):
        self.node = self.add_node("muse-spark")
        references = [self.uploaded("mp4", b"fixture video"),
                      {"kind": "image", "url": "https://media.example/image.png"},
                      {"kind": "video", "url": "https://media.example/clip.mp4"}]
        result = self.execute(self.data(references))
        self.assertEqual(result["state"], "done")
        self.assertEqual([event[:2] for event in self.service.events], [
            ("GET", "/v1/capabilities"), ("GET", "/v1/capabilities"),
            ("POST", "/v1/chat/completions"),
        ])
        self.assertTrue(all(event[2] == "Bearer fixture-secret" for event in self.service.events))
        content = self.service.requests[0][2]["messages"][-1]["content"]
        self.assertEqual([block["type"] for block in content], ["text", "video_url", "image_url", "video_url"])
        self.assertEqual(content[1]["video_url"]["url"],
                         "data:video/mp4;base64," + b64encode(b"fixture video").decode("ascii"))
        self.assertEqual(content[2]["image_url"]["url"], references[1]["url"])
        self.assertEqual(content[3]["video_url"]["url"], references[2]["url"])

    def test_old_muse_rejects_images_before_queueing(self):
        self.node = self.add_node("muse-spark")
        self.service.capability_status = 404
        with self.assertRaisesRegex(ValueError, "未提交生成"):
            self.app.tasks.submit(self.data([self.uploaded("png", b"image")]))
        self.assertEqual(self.service.requests, [])
        self.assertEqual(self.app.tasks.history(), [])

    def test_capability_server_error_is_known_preflight_failure(self):
        self.node = self.add_node("muse-spark")
        self.service.capability_status = 500
        adapter = self.app.catalog.adapter(self.app.catalog.node(self.node))
        with self.assertRaises(ProviderError) as captured:
            adapter.validate_references(self.app.catalog.node(self.node), "muse-spark", [{"kind": "video"}])
        self.assertFalse(captured.exception.uncertain)
        with self.assertRaisesRegex(ValueError, "未提交生成"):
            self.app.tasks.submit(self.data([{"kind": "video", "url": "https://media.example/video.mp4"}]))
        self.assertEqual(self.service.requests, [])
        self.assertEqual(self.app.tasks.history(), [])

    def test_missing_or_false_capability_blocks_submission(self):
        self.node = self.add_node("muse-spark")
        image = self.uploaded("png", b"image")
        for capabilities in ({}, {"chat": []}, {"chat": {"images": False}}, {"chat": {"images": "true"}}):
            with self.subTest(capabilities=capabilities):
                self.service.capabilities = capabilities
                with self.assertRaisesRegex(ValueError, "未提交生成"):
                    self.app.tasks.submit(self.data([image]))
        self.assertEqual(self.service.requests, [])
        self.assertEqual(self.app.tasks.history(), [])

    def test_capability_removed_after_queueing_does_not_submit_or_become_unknown(self):
        self.node = self.add_node("muse-spark")
        self.app.tasks.submit(self.data([self.uploaded("png", b"image")]))
        self.service.capability_status = 500
        task = self.app.tasks.claim()
        self.app.tasks.execute(task)
        result = self.app.tasks.attempt(task["id"])
        self.assertEqual(result["state"], "failed")
        self.assertIn("未提交生成", result["error"])
        self.assertEqual(self.service.requests, [])

    def test_nonlocal_video_rejected_without_network_request(self):
        adapter = OpenAIChatProvider(Credentials(), self.directory)
        with self.assertRaisesRegex(ProviderError, "视频分析仅支持") as captured:
            adapter.validate_references({"endpoint": "https://vendor.example/v1"}, "vision", [{"kind": "video"}])
        self.assertFalse(captured.exception.uncertain)
        self.assertEqual(self.service.events, [])

    def test_model_and_advertised_reference_limits_are_enforced(self):
        reference = {"kind": "image", "url": "https://media.example/image.png"}
        with self.assertRaisesRegex(ValueError, "数量"):
            normalize_references(self.app.tasks.reference_directory, [reference] * 11, MODEL_BY_ID["openai-chat"])
        self.node = self.add_node("muse-spark")
        self.service.capabilities["chat"]["reference_limit"] = 1
        with self.assertRaisesRegex(ValueError, "最多支持 1"):
            self.app.tasks.submit(self.data([reference, reference]))
        self.assertEqual(self.service.requests, [])

    def test_planned_upstream_media_capability_failure_marks_target_before_any_generation(self):
        self.node = self.add_node("muse-spark")
        account = self.app.catalog.save_account({"label": "Fixture", "key": "fixture-media-key"})
        media_node = self.app.catalog.save_node({
            "account_id": account, "label": "Fixture media",
            "bindings": {"flux": "fal-ai/flux/schnell", "h3": "minimax/h3-max/text-to-video"},
        })
        for kind, model in (("image", "flux"), ("video", "h3")):
            with self.subTest(kind=kind):
                source, target = str(uuid4()), str(uuid4())
                canvas = {"id": str(uuid4()), "graph": {"version": 1, "nodes": [
                    {"id": source, "type": kind, "position": {"x": 0, "y": 0},
                     "data": {"mode": "generate", "text": "Generate fixture", "model": model,
                              "node": media_node, "params": {}}},
                    {"id": target, "type": "text", "position": {"x": 200, "y": 0},
                     "data": {"mode": "generate", "text": "Analyze", "model": "openai-chat",
                              "node": self.node, "params": {}}},
                ], "edges": [{"source": source, "target": target}],
                    "viewport": {"x": 0, "y": 0, "zoom": 1}}}
                self.service.capability_status = 404
                result = self.app.canvas_execution.validate(canvas)
                self.assertFalse(result["can_run"])
                self.assertEqual(result["by_node"][source]["action"], "run")
                self.assertEqual(result["by_node"][target]["action"], "error")
                self.assertIn("未提交生成", result["by_node"][target]["error"])
                self.assertEqual(result["errors"][0]["node_id"], target)
                self.service.capability_status = 200
                self.assertTrue(self.app.canvas_execution.validate(canvas)["can_run"])
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.service.requests, [])


if __name__ == "__main__":
    unittest.main()
