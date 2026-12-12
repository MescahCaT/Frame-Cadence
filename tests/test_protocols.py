from base64 import b64encode
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from frame_cadence.app import Application
from frame_cadence.protocols import detect_protocol
from test_workflow import Credentials


class Response(BytesIO):
    def __init__(self, value, url=None):
        body = value if isinstance(value, bytes) else json.dumps(value).encode()
        super().__init__(body)
        self.url = url
        self.headers = Message()
        if isinstance(value, bytes):
            self.headers["Content-Type"] = "video/mp4"

    def getcode(self):
        return 200

    def geturl(self):
        return self.url


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.credentials = Credentials()
        self.app = Application(self.directory, credentials=self.credentials)
        self.app.catalog.save_settings({
            "directory": str(self.directory / "outputs"), "filename": "{task}-{index}",
        })

    def add_node(self, provider, model, model_endpoint, *, endpoint=None, options=None):
        data = {"provider": provider, "label": provider, "key": "fixture-key",
                "bindings": {model: {"endpoint": model_endpoint, "input": options or {}}}}
        if endpoint:
            data["endpoint"] = endpoint
        return self.app.catalog.save_node(data)

    def run_batch(self, node_id, model, replies, *, public_result=False, claims=3):
        node = self.app.catalog.node(node_id)
        adapter = self.app.catalog.adapter(node)
        transport = Mock()
        transport.open.side_effect = [Response(reply) for reply in replies]
        adapter.http = adapter.local_http = transport
        batch = self.app.tasks.submit({"model": model, "node": node_id, "prompts": ["Night scene"]})
        with patch("frame_cadence.results.urlopen",
                   side_effect=lambda request, **_: Response(b"fixture video", request.full_url)) as download:
            for _ in range(claims):
                item = self.app.tasks.claim()
                self.assertIsNotNone(item)
                self.assertEqual(item["batch_id"], batch)
                self.app.tasks.execute(item)
        self.assertEqual(download.call_count, int(public_result))
        requests = [call.args[0] for call in transport.open.call_args_list]
        return self.app.tasks.attempt(item["id"]), requests

    def test_detect_protocol_and_save_custom_provider(self):
        examples = {
            "https://queue.fal.run": "fal",
            "http://127.0.0.1:18610": "muse",
            "https://api.openai.com/v1": "openai_images",
            "https://studio.axeai.top/api-docs#section-keys": "axeai",
            "https://api.replicate.com/v1": "replicate",
            "https://api.dev.runwayml.com/v1": "runway",
            "https://ark.cn-beijing.volces.com/api/v3": "ark",
            "http://localhost:8188": "comfyui",
            "https://api.openai.com.example.test/v1": None,
            "https://models.example.test/custom": None,
        }
        for endpoint, provider in examples.items():
            with self.subTest(endpoint=endpoint):
                self.assertEqual(detect_protocol(endpoint), provider)
        state = self.app.catalog.state()
        self.assertEqual({profile["id"] for profile in state["protocols"]},
                         {provider for provider in examples.values() if provider} | {"openai_chat", "anthropic"})
        options = {"input": {"steps": 6}, "prompt_field": "caption"}
        identity = self.add_node("replicate", "replicate-image", "demo/image",
                                 endpoint="https://models.example.test/custom", options=options)
        self.app = Application(self.directory, credentials=self.credentials)
        node = self.app.catalog.node(identity)
        self.assertEqual(node["endpoint"], "https://models.example.test/custom")
        self.assertEqual(node["bindings"]["replicate-image"]["input"], options)
        self.assertEqual(self.credentials[node["account_id"]], "fixture-key")
        serialized = json.dumps(self.app.catalog.state())
        self.assertNotIn("fixture-key", serialized)
        with self.assertRaises(ValueError):
            self.add_node("runway", "replicate-image", "demo/image")

    def test_axeai_submit_poll_and_authenticated_download(self):
        node = self.add_node("axeai", "axeai-video", "muse-video",
                             endpoint="https://studio.axeai.top/api-docs#section-keys")
        item, requests = self.run_batch(
            node, "axeai-video", [{"task_id": "video-id"}, {"status": "succeeded"}, b"fixture video"],
        )
        self.assertEqual(item["state"], "done")
        self.assertEqual(item["snapshot"]["node"]["provider"], "axeai")
        self.assertEqual(Path(item["outputs"][0]).read_bytes(), b"fixture video")
        self.assertEqual([request.full_url for request in requests], [
            "https://studio.axeai.top/v1/videos", "https://studio.axeai.top/v1/videos/video-id",
            "https://studio.axeai.top/v1/videos/video-id/content",
        ])
        self.assertTrue(all(request.get_header("Authorization") == "Bearer fixture-key" for request in requests))
        self.assertEqual(requests[0].get_header("Idempotency-key"), item["id"])
        self.assertEqual(json.loads(requests[0].data)["prompt"], "Night scene")

    def test_openai_synchronous_image_is_saved_from_base64(self):
        node = self.add_node("openai_images", "openai-image", "test-image")
        replies = [{"data": [{"b64_json": b64encode(b"fixture image").decode()}]}]
        item, requests = self.run_batch(node, "openai-image", replies, claims=2)
        self.assertEqual(item["state"], "done")
        self.assertEqual(Path(item["outputs"][0]).read_bytes(), b"fixture image")
        self.assertEqual(len(requests), 1)
        self.assertTrue(requests[0].full_url.endswith("/v1/images/generations"))
        self.assertEqual(json.loads(requests[0].data)["n"], 1)

    def test_replicate_binding_reaches_provider_after_restart(self):
        node = self.add_node("replicate", "replicate-video", "demo/video",
                             options={"input": {"seconds": 5}, "prompt_field": "caption"})
        self.app = Application(self.directory, credentials=self.credentials)
        item, requests = self.run_batch(node, "replicate-video", [
            {"id": "test-prediction"},
            {"status": "succeeded", "output": "https://assets.replicate.delivery/output.mp4"},
            b"fixture video",
        ])
        self.assertEqual(item["state"], "done")
        self.assertEqual(
            json.loads(requests[0].data), {"input": {"seconds": 5, "caption": "Night scene"}},
        )
        self.assertTrue(requests[0].full_url.endswith("/models/demo/video/predictions"))
        self.assertEqual(requests[-1].get_header("Authorization"), "Bearer fixture-key")

    def test_video_adapter_paths_and_payloads(self):
        workflows = {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "Shot: {{prompt}}"}}}
        cases = (
            ("runway", "runway-text", "gen4.5", {},
             ["/text_to_video", "/tasks/clip"], {"id": "clip"},
             {"status": "SUCCEEDED", "output": ["https://media.example.test/result.mp4"]}),
            ("ark", "ark-video", "seedance-test", {},
             ["/contents/generations/tasks", "/contents/generations/tasks/clip"], {"id": "clip"},
             {"status": "succeeded", "content": {"video_url": "https://media.example.test/result.mp4"}}),
            ("comfyui", "comfyui-video", "workflow", {"workflow": workflows},
             ["/prompt", "/history/clip", "/view?"], {"prompt_id": "clip"},
             {"clip": {"status": {"status_str": "success", "completed": True},
                       "outputs": {"2": {"videos": [{"filename": "result.mp4", "type": "output"}]}}}}),
        )
        for provider, model, endpoint, options, paths, submitted, polled in cases:
            with self.subTest(provider=provider):
                node_id = self.add_node(provider, model, endpoint, options=options)
                replies = [submitted, polled]
                if provider == "comfyui":
                    replies.append(b"fixture video")
                if provider == "runway":
                    replies.append({"cost": {"credits": 1}})
                item, requests = self.run_batch(node_id, model, replies, public_result=provider != "comfyui")
                self.assertEqual(item["state"], "done")
                node_url = item["snapshot"]["node"]["endpoint"]
                self.assertEqual([request.full_url.removeprefix(node_url) for request in requests[:2]], paths[:2])
                payload = json.loads(requests[0].data)
                if provider == "runway":
                    self.assertEqual(payload["promptText"], "Night scene")
                    self.assertEqual(requests[0].get_header("X-runway-version"), "2024-11-06")
                    self.assertEqual(item["actual"], {"amount": "1", "currency": "积分"})
                elif provider == "ark":
                    self.assertEqual(payload["content"], [{"type": "text", "text": "Night scene"}])
                else:
                    self.assertEqual(payload["prompt"]["1"]["inputs"]["text"], "Shot: Night scene")
                    self.assertTrue(requests[-1].full_url.removeprefix(node_url).startswith(paths[2]))
