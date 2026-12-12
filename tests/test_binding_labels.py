from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from frame_cadence.app import Application
from frame_cadence.catalog import normalize_bindings
from frame_cadence.config import MUSE_MODELS
from frame_cadence.tasks import input_revision
from test_workflow import Credentials


class BindingLabelTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.credentials = Credentials()
        self.app = Application(self.directory, credentials=self.credentials)

    def muse_bindings(self):
        return {model["id"]: {"endpoint": model["endpoint"], "label": "Custom " + model["id"]}
                for model in MUSE_MODELS}

    def test_optional_labels_validate_and_keep_legacy_bindings(self):
        legacy = normalize_bindings("openai_chat", {"openai-chat": "vendor/chat"})
        self.assertEqual(legacy, {"openai-chat": {"endpoint": "vendor/chat", "price": None}})
        for value in ("", "   "):
            self.assertEqual(normalize_bindings("openai_chat", {
                "openai-chat": {"endpoint": "vendor/chat", "label": value}}), legacy)
        value = normalize_bindings("openai_chat", {
            "openai-chat": {"endpoint": "vendor/chat", "label": "  My model  "}})
        self.assertEqual(value["openai-chat"]["label"], "My model")
        for label in (None, 1, [], "x" * 161):
            with self.subTest(label_type=type(label).__name__), self.assertRaisesRegex(ValueError, "显示名称"):
                normalize_bindings("openai_chat", {"openai-chat": {"endpoint": "vendor/chat", "label": label}})

    def test_supplier_labels_persist_without_changing_model_route_credentials_or_revision(self):
        identity = self.app.catalog.save_supplier({
            "label": "Supplier", "key": "fixture-token", "connections": [{
                "label": "Shared connection", "provider": "muse", "bindings": self.muse_bindings()}]})
        supplier = next(item for item in self.app.catalog.suppliers() if item["id"] == identity)
        node = supplier["connections"][0]
        request = {"node": node["id"], "model": "muse-video", "prompts": ["Fixture"]}
        before = self.app.tasks.prepare(request)
        changed = deepcopy(supplier)
        changed["connections"][0]["bindings"]["muse-video"]["label"] = "Video alias"
        self.app.catalog.save_supplier(changed)
        reopened = Application(self.directory, credentials=self.credentials)
        result = reopened.catalog.node(node["id"])
        self.assertEqual(result["bindings"]["muse-video"]["label"], "Video alias")
        self.assertEqual(result["bindings"]["muse-image"]["label"], "Custom muse-image")
        self.assertEqual(result["endpoint"], node["endpoint"])
        self.assertEqual(result["account_id"], identity)
        self.assertEqual(self.credentials[identity], "fixture-token")
        after = reopened.tasks.prepare(request)
        self.assertEqual(input_revision(before, "Fixture"), input_revision(after, "Fixture"))
        self.assertNotIn("label", after["params"])
        self.assertEqual(after["endpoint"], "muse-video")

    def test_muse_quick_save_preserves_omitted_bindings_and_clears_explicit_empty_label(self):
        identity = self.app.catalog.save_muse({"label": "Muse", "key": "fixture-token",
                                                "bindings": self.muse_bindings()})
        before = self.app.catalog.node(identity)
        self.app.catalog.save_muse({"id": identity, "label": "Renamed", "endpoint": before["endpoint"]})
        self.assertEqual(self.app.catalog.node(identity)["bindings"], before["bindings"])
        self.app.catalog.save_node({"id": identity, "provider": "muse", "label": "Renamed",
                                   "endpoint": before["endpoint"], "bindings": {
                                       "muse-video": {"endpoint": "muse-video", "label": ""}}})
        after = self.app.catalog.node(identity)
        self.assertNotIn("label", after["bindings"]["muse-video"])
        self.assertEqual(after["bindings"]["muse-image"], before["bindings"]["muse-image"])
        self.assertEqual(after["bindings"]["muse-video-image"], before["bindings"]["muse-video-image"])
        self.app.catalog.save_muse({"id": identity, "label": "Renamed", "endpoint": before["endpoint"],
                                   "bindings": {"muse-image": "muse-image"}})
        self.assertEqual(self.app.catalog.node(identity)["bindings"]["muse-image"]["label"], "Custom muse-image")

    def test_direct_protocol_and_fal_save_keep_labels(self):
        protocol = self.app.catalog.save_node({"provider": "openai_chat", "label": "Chat", "key": "fixture-token",
                                              "bindings": {"openai-chat": {"endpoint": "vendor/chat", "label": "Writer"}}})
        account = self.app.catalog.save_account({"label": "Fal", "key": "fixture-fal"})
        fal = self.app.catalog.save_node({"account_id": account, "label": "Media", "bindings": {
            "flux": {"endpoint": "fal-ai/flux/schnell", "label": "Fast image"},
            "h3": {"endpoint": "minimax/h3-max/text-to-video", "label": "Movie"}}})
        self.assertEqual(self.app.catalog.node(protocol)["bindings"]["openai-chat"]["label"], "Writer")
        self.assertEqual(self.app.catalog.node(fal)["bindings"]["flux"]["label"], "Fast image")
        state = self.app.catalog.state()
        self.assertTrue(any(node["bindings"].get("h3", {}).get("label") == "Movie" for node in state["nodes"]))


if __name__ == "__main__":
    unittest.main()
