from copy import deepcopy
from base64 import b64encode
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock
from uuid import uuid4

from frame_cadence.app import Application
from test_protocols import Response
from test_workflow import Credentials


class SupplierTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.credentials = Credentials()
        self.download = Mock(return_value=[str(self.directory / "fixture-output")])
        self.app = Application(self.directory, credentials=self.credentials, download=self.download)

    @staticmethod
    def connection(provider="openai_chat", model="openai-chat", external="vendor/chat"):
        return {"provider": provider, "label": external,
                "bindings": {model: {"endpoint": external}}}

    def supplier(self, **values):
        return {"label": "Fixture supplier", "key": "shared-fixture-secret",
                "connections": [self.connection()], **values}

    def saved(self, identity):
        return next(item for item in self.app.catalog.suppliers() if item["id"] == identity)

    def drain(self, node_id, model, replies):
        node = self.app.catalog.node(node_id)
        transport = Mock()
        transport.open.side_effect = [Response(reply) for reply in replies]
        adapter = self.app.catalog.adapter(node)
        adapter.http = adapter.local_http = transport
        batch = self.app.tasks.submit({"model": model, "node": node_id, "prompts": ["Fixture prompt"]})
        for _ in range(5):
            claim = self.app.tasks.claim()
            if claim is None:
                break
            self.assertEqual(claim["batch_id"], batch)
            self.app.tasks.execute(claim)
        item = next(item for item in self.app.tasks.history() if item["batch_id"] == batch)
        self.assertEqual(item["state"], "done")
        return item, [call.args[0] for call in transport.open.call_args_list]

    def test_text_image_and_video_share_one_key_and_keep_protocol_calls(self):
        identity = self.app.catalog.save_supplier(self.supplier(connections=[
            self.connection(), self.connection("openai_images", "openai-image", "image-fixture"),
            self.connection("runway", "runway-text", "video-fixture"),
        ]))
        supplier = self.saved(identity)
        self.assertEqual(len(supplier["connections"]), 3)
        self.assertEqual({node["account_id"] for node in supplier["connections"]}, {identity})
        self.assertEqual(self.credentials, {identity: "shared-fixture-secret"})
        nodes = {node["provider"]: node for node in supplier["connections"]}
        chat, chat_requests = self.drain(nodes["openai_chat"]["id"], "openai-chat", [{
            "id": "chat-result", "choices": [{"message": {"content": "Fixture answer"}, "finish_reason": "stop"}],
        }])
        self.assertEqual(chat["remote"]["text"], "Fixture answer")
        self.download.assert_not_called()
        _, image_requests = self.drain(nodes["openai_images"]["id"], "openai-image", [{
            "data": [{"url": "https://media.example.test/image.png"}],
        }])
        _, video_requests = self.drain(nodes["runway"]["id"], "runway-text", [
            {"id": "video-result"}, {"status": "SUCCEEDED", "output": ["https://media.example.test/video.mp4"]},
            {"status": "SUCCEEDED", "cost": None},
        ])
        self.assertTrue(chat_requests[0].full_url.endswith("/chat/completions"))
        self.assertTrue(image_requests[0].full_url.endswith("/images/generations"))
        self.assertTrue(video_requests[0].full_url.endswith("/text_to_video"))
        for request in chat_requests + image_requests + video_requests:
            self.assertEqual(request.get_header("Authorization"), "Bearer shared-fixture-secret")
        self.assertEqual(self.download.call_count, 2)
        state = self.app.catalog.state()
        self.assertIn("supplier_presets", state)
        self.assertNotIn("shared-fixture-secret", json.dumps(state))

    def test_legacy_fal_and_muse_preserve_ids_bindings_and_task_references(self):
        account = self.app.catalog.save_account({"label": "Legacy fal", "key": "fal-fixture"})
        fal = self.app.catalog.save_node({"account_id": account, "label": "Old node", "bindings": {
            "flux": "fal-ai/flux/schnell", "h3": "minimax/h3-max/text-to-video",
        }})
        muse = self.app.catalog.save_muse({"label": "Legacy Muse", "key": "muse-fixture"})
        batch = self.app.tasks.submit({"model": "flux", "node": fal, "prompts": ["Legacy task"]})
        for supplier_id in (account, self.app.catalog.node(muse)["account_id"]):
            supplier = self.saved(supplier_id)
            previous = deepcopy(supplier["connections"])
            self.app.catalog.save_supplier(supplier | {"label": "Renamed supplier"})
            loaded = self.saved(supplier_id)
            self.assertEqual([node["id"] for node in loaded["connections"]], [node["id"] for node in previous])
            self.assertEqual([node["bindings"] for node in loaded["connections"]],
                             [node["bindings"] for node in previous])
        task = next(item for item in self.app.tasks.history() if item["batch_id"] == batch)
        self.assertEqual(task["snapshot"]["node"]["id"], fal)
        self.assertEqual(len(self.app.catalog.node(muse)["bindings"]), 3)
        self.assertEqual(self.app.catalog.node(fal)["account_id"], account)

    def test_edit_preserves_or_rotates_shared_credentials_and_advanced_values(self):
        options = {"input": {"steps": 6}, "prompt_field": "caption"}
        route = self.connection("replicate", "replicate-image", "fixture/image")
        route["bindings"]["replicate-image"].update(
            input=options, price={"amount": "0.03", "unit": "request", "currency": "USD"})
        identity = self.app.catalog.save_supplier(self.supplier(connections=[route]))
        supplier = self.saved(identity)
        old_node = supplier["connections"][0]
        self.app.catalog.save_supplier(supplier | {"key": "", "label": "Renamed"})
        self.assertEqual(self.credentials[identity], "shared-fixture-secret")
        self.assertEqual(self.app.catalog.node(old_node["id"])["bindings"], old_node["bindings"])
        self.app.catalog.save_supplier(self.saved(identity) | {"key": "replacement-fixture", "billing_key": "billing-fixture"})
        self.assertEqual(self.credentials[identity], "replacement-fixture")
        self.assertEqual(self.credentials[identity + "/billing"], "billing-fixture")
        self.app = Application(self.directory, credentials=self.credentials, download=self.download)
        self.assertEqual(self.app.catalog.node(old_node["id"])["bindings"], old_node["bindings"])

    def test_cross_supplier_node_id_is_rejected_without_writing_key_or_label(self):
        first = self.app.catalog.save_supplier(self.supplier(label="First"))
        second = self.app.catalog.save_supplier(self.supplier(label="Second", key="second-secret"))
        foreign = self.saved(second)["connections"][0]
        before = deepcopy(self.app.catalog.state())
        with self.assertRaises(ValueError):
            self.app.catalog.save_supplier(self.supplier(id=first, label="Must roll back", key="must-not-store",
                                                         connections=[foreign]))
        self.assertEqual(self.app.catalog.state(), before)
        self.assertNotIn("must-not-store", self.credentials.values())

    def test_invalid_last_connection_does_not_partially_save_supplier_or_secrets(self):
        bad = self.connection("runway", "openai-chat", "wrong-template")
        with self.assertRaises(ValueError):
            self.app.catalog.save_supplier(self.supplier(connections=[self.connection(), bad]))
        self.assertEqual(self.app.catalog.suppliers(), [])
        self.assertEqual(self.credentials, {})

    def test_disable_keeps_node_and_old_snapshot_but_blocks_new_submissions(self):
        identity = self.app.catalog.save_supplier(self.supplier())
        supplier = self.saved(identity)
        node = supplier["connections"][0]
        batch = self.app.tasks.submit({"model": "openai-chat", "node": node["id"], "prompts": ["Existing"]})
        self.app.catalog.save_supplier(supplier | {"enabled": False})
        with self.assertRaises(ValueError):
            self.app.tasks.submit({"model": "openai-chat", "node": node["id"], "prompts": ["New"]})
        self.assertEqual(self.app.catalog.node(node["id"])["id"], node["id"])
        self.assertTrue(any(task["batch_id"] == batch for task in self.app.tasks.history()))

    def test_local_comfyui_can_save_without_key(self):
        route = self.connection("comfyui", "comfyui-image", "workflow")
        route["bindings"]["comfyui-image"]["input"] = {
            "workflow": {"1": {"class_type": "CLIPTextEncode", "inputs": {"text": "{{prompt}}"}}},
        }
        identity = self.app.catalog.save_supplier(self.supplier(key="", connections=[route]))
        self.assertEqual(self.credentials, {})
        self.assertEqual(len(self.saved(identity)["connections"]), 1)

    def test_existing_connection_protocol_cannot_change(self):
        identity = self.app.catalog.save_supplier(self.supplier())
        supplier = self.saved(identity)
        node = supplier["connections"][0]
        node.update(provider="openai_images", bindings={"openai-image": {"endpoint": "image-fixture"}})
        with self.assertRaises(ValueError):
            self.app.catalog.save_supplier(supplier)
        self.assertEqual(self.app.catalog.node(node["id"])["provider"], "openai_chat")

    def test_chat_root_base_url_is_used_without_inventing_version_path(self):
        route = self.connection()
        route["endpoint"] = "https://models.example.test/"
        identity = self.app.catalog.save_supplier(self.supplier(connections=[route]))
        node = self.saved(identity)["connections"][0]
        self.assertEqual(node["endpoint"], "https://models.example.test")
        _, requests = self.drain(node["id"], "openai-chat", [{
            "choices": [{"message": {"content": "Root URL answer"}, "finish_reason": "stop"}],
        }])
        self.assertEqual(requests[0].full_url, "https://models.example.test/chat/completions")

    def test_anthropic_canvas_uses_native_messages_and_normalizes_text_usage(self):
        identity = self.app.catalog.save_supplier(self.supplier(connections=[
            self.connection("anthropic", "anthropic-chat", "claude-fixture"),
        ]))
        node = self.saved(identity)["connections"][0]
        canvas = {"id": str(uuid4()), "name": "Claude canvas", "revision": 0,
                  "graph": {"version": 1, "nodes": [{
                      "id": str(uuid4()), "type": "llm", "position": {"x": 1, "y": 2},
                      "data": {"node": node["id"], "text": "Write a scene", "system": "Only scenes"},
                  }], "edges": [], "viewport": {"x": 0, "y": 0, "zoom": 1}}}
        request = canvas | {"card_id": canvas["graph"]["nodes"][0]["id"], "request_id": str(uuid4())}
        saved = self.app.canvases.run(request, self.app.tasks)
        adapter = self.app.catalog.adapter(node)
        transport = Mock()
        transport.open.return_value = Response({
            "id": "msg-fixture", "model": "claude-fixture", "stop_reason": "max_tokens",
            "content": [{"type": "thinking", "thinking": "not output"},
                        {"type": "text", "text": "Scene one"}, {"type": "text", "text": "Scene two"}],
            "usage": {"input_tokens": 9, "output_tokens": 11},
        })
        adapter.http = transport
        claimed = self.app.tasks.claim()
        self.assertEqual(claimed["snapshot"]["model"], "anthropic-chat")
        self.app.tasks.execute(claimed)
        result = self.app.tasks.attempt(saved["task_id"])
        self.assertEqual(result["state"], "done")
        self.assertEqual(result["remote"]["text"], "Scene one\nScene two")
        self.assertEqual(result["remote"]["usage"], {"prompt_tokens": 9, "completion_tokens": 11, "total_tokens": 20})
        self.assertEqual(result["remote"]["finish_reason"], "length")
        call = transport.open.call_args.args[0]
        self.assertEqual(call.full_url, "https://api.anthropic.com/v1/messages")
        self.assertEqual(call.get_header("Authorization"), "Bearer shared-fixture-secret")
        self.assertEqual(call.get_header("Anthropic-version"), "2026-10-21")
        payload = json.loads(call.data)
        self.assertEqual(payload, {"model": "claude-fixture", "max_tokens": 4096, "stream": False,
                                   "messages": [{"role": "user", "content": "Write a scene"}],
                                   "system": "Only scenes"})
        self.assertIsNone(self.app.tasks.claim())
        self.download.assert_not_called()
        self.app = Application(self.directory, credentials=self.credentials, download=self.download)
        self.assertEqual(self.app.canvases.load(canvas["id"])["graph"]["nodes"][0]["data"]["task_id"], saved["task_id"])

    def test_anthropic_tool_only_response_is_not_reported_as_success(self):
        identity = self.app.catalog.save_supplier(self.supplier(connections=[
            self.connection("anthropic", "anthropic-chat", "claude-fixture"),
        ]))
        node = self.saved(identity)["connections"][0]
        adapter = self.app.catalog.adapter(node)
        transport = Mock()
        transport.open.return_value = Response({"content": [{"type": "tool_use", "name": "tool-fixture"}]})
        adapter.http = transport
        self.app.tasks.submit({"model": "anthropic-chat", "node": node["id"], "prompts": ["Use tool"]})
        claim = self.app.tasks.claim()
        self.app.tasks.execute(claim)
        self.assertEqual(self.app.tasks.attempt(claim["id"])["state"], "unknown")
        self.assertIsNone(self.app.tasks.claim())
        self.download.assert_not_called()

    def test_local_text_and_image_models_share_base_url_and_key(self):
        text = self.connection()
        image = self.connection("openai_images", "openai-image", "vendor/image-v1")
        text["endpoint"] = image["endpoint"] = "http://127.0.0.1:8123/v1"
        identity = self.app.catalog.save_supplier(self.supplier(connections=[text, image]))
        nodes = {node["provider"]: node for node in self.saved(identity)["connections"]}
        self.assertEqual({node["endpoint"] for node in nodes.values()}, {"http://127.0.0.1:8123/v1"})
        _, chat_requests = self.drain(nodes["openai_chat"]["id"], "openai-chat", [{
            "choices": [{"message": {"content": "Local answer"}, "finish_reason": "stop"}],
        }])
        _, image_requests = self.drain(nodes["openai_images"]["id"], "openai-image", [{
            "data": [{"b64_json": b64encode(b"fixture image").decode()}],
        }])
        self.assertEqual(chat_requests[0].full_url, "http://127.0.0.1:8123/v1/chat/completions")
        self.assertEqual(image_requests[0].full_url, "http://127.0.0.1:8123/v1/images/generations")
        self.assertEqual(chat_requests[0].get_header("Authorization"), image_requests[0].get_header("Authorization"))
