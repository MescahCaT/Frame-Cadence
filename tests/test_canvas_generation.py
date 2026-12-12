from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from uuid import uuid4

from frame_cadence.app import Application
from frame_cadence.references import save_reference
from test_workflow import Credentials, FakeProvider


class TextAdapter:
    def __init__(self):
        self.calls = []

    def submit(self, snapshot, identity):
        self.calls.append(deepcopy(snapshot))
        return {"request_id": identity, "text": "Generated scene", "usage": {},
                "model": snapshot["endpoint"], "finish_reason": "stop"}


class CanvasGenerationTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.credentials = Credentials()
        self.provider = FakeProvider()
        self.app = Application(self.directory, credentials=self.credentials, provider=self.provider,
                               download=self.download)
        self.app.catalog.save_settings({"directory": str(self.directory / "outputs"),
                                        "filename": "{task}-{index}"})
        account = self.app.catalog.save_account({"label": "Media", "key": "fixture-media-key"})
        self.media_node = self.app.catalog.save_node({
            "account_id": account, "label": "Media", "bindings": {
                "flux": "fal-ai/flux/schnell", "h3": "minimax/h3-max/text-to-video",
                "h3-image": "minimax/h3-max/image-to-video",
                "h3-reference": "minimax/h3-max/reference-to-video",
            },
        })
        self.text_node = self.app.catalog.save_node({
            "provider": "openai_chat", "label": "Text", "endpoint": "https://text.example/v1",
            "key": "fixture-text-key", "bindings": {"openai-chat": "vendor/model"},
        })
        self.text = TextAdapter()
        self.app.catalog.adapters["openai_chat"] = self.text

    def download(self, identity, snapshot, urls):
        directory = Path(snapshot["directory"])
        directory.mkdir(parents=True, exist_ok=True)
        suffix = ".png" if snapshot["kind"] == "image" else ".mp4"
        path = directory / (identity + suffix)
        path.write_bytes(b"fixture media")
        return [str(path)]

    def card(self, kind, text="", **fields):
        return {"id": str(uuid4()), "type": kind, "position": {"x": 1, "y": 2},
                "data": {"text": text, **fields}}

    def generate(self, kind, model, text="Generate", **fields):
        node = self.text_node if kind == "text" else self.media_node
        return self.card(kind, text, mode="generate", node=node, model=model, params={}, **fields)

    def canvas(self, nodes, edges=()):
        return {"id": str(uuid4()), "name": "Generation workflow", "revision": 0,
                "graph": {"version": 1, "nodes": nodes,
                          "edges": [{"source": source["id"], "target": target["id"]} for source, target in edges],
                          "viewport": {"x": 0, "y": 0, "zoom": 1}}}

    def run_card(self, canvas, card, request_id=None):
        data = deepcopy(canvas) | {"card_id": card["id"], "request_id": request_id or str(uuid4())}
        return self.app.canvases.run(data, self.app.tasks)

    def drain(self):
        for _ in range(20):
            item = self.app.tasks.claim()
            if item is None:
                return
            self.app.tasks.execute(item)
        self.fail("Task queue did not drain")

    def imported(self, kind, name):
        content = ("fixture " + kind).encode()
        file_id = save_reference(self.app.tasks.reference_directory, BytesIO(content), len(content),
                                 name.rsplit(".", 1)[1])
        return self.card(kind, mode="input", file=file_id, name=name)

    def test_old_llm_and_media_cards_normalize_without_losing_content(self):
        legacy = self.card("llm", "Legacy prompt", node=self.text_node, system="Legacy system")
        image = self.imported("image", "input.png")
        image["data"].pop("mode")
        canvas = self.canvas([legacy, image])
        self.app.canvases.save(canvas)
        loaded = self.app.canvases.load(canvas["id"])
        text, media = loaded["graph"]["nodes"]
        self.assertEqual((text["type"], text["data"]["mode"]), ("text", "generate"))
        self.assertEqual(text["data"]["system"], "Legacy system")
        self.assertEqual(text["data"]["text"], "Legacy prompt")
        self.assertEqual(media["data"]["mode"], "input")
        self.assertEqual(media["data"]["file"], image["data"]["file"])

    def test_legacy_task_model_is_inferred_from_its_snapshot(self):
        legacy = self.card("llm", "Legacy prompt", node=self.text_node, system="System")
        canvas = self.canvas([legacy])
        result = self.run_card(canvas, legacy)
        loaded = self.app.canvases.load(canvas["id"])
        loaded["graph"]["nodes"][0]["data"].pop("model", None)
        loaded["graph"]["nodes"][0]["type"] = "llm"
        loaded["graph"]["nodes"][0]["data"]["node"] = ""
        normalized = self.app.canvases.graph(loaded["graph"])["nodes"][0]
        self.assertEqual(normalized["data"]["model"], "openai-chat")
        self.assertEqual(normalized["data"]["task_id"], result["task_id"])

    def test_each_generation_kind_runs_and_persists_result_link(self):
        for kind, model in (("text", "openai-chat"), ("image", "flux"), ("video", "h3")):
            with self.subTest(kind=kind):
                card = self.generate(kind, model)
                canvas = self.canvas([card])
                result = self.run_card(canvas, card)
                self.drain()
                task = self.app.tasks.latest_attempt(result["task_id"])
                self.assertEqual((task["state"], task["snapshot"]["kind"]), ("done", kind))
                if kind == "text":
                    self.assertEqual(task["remote"]["text"], "Generated scene")
                else:
                    self.assertTrue(Path(task["outputs"][0]).is_file())
                reopened = Application(self.directory, credentials=self.credentials)
                saved = reopened.canvases.load(canvas["id"])["graph"]["nodes"][0]
                self.assertEqual(saved["data"]["task_id"], task["id"])
                self.assertEqual(saved["data"]["model"], model)

    def test_linked_manual_text_keeps_edge_order_before_local_prompt(self):
        first = self.card("text", "First input", mode="input")
        second = self.card("text", "Second input", mode="input")
        target = self.generate("text", "openai-chat", "Local instruction")
        canvas = self.canvas([first, second, target], [(second, target), (first, target)])
        result = self.run_card(canvas, target)
        prompt = self.app.tasks.attempt(result["task_id"])["snapshot"]["params"]["prompt"]
        self.assertLess(prompt.index("Second input"), prompt.index("First input"))
        self.assertLess(prompt.index("First input"), prompt.index("Local instruction"))

    def test_completed_text_output_becomes_downstream_image_prompt(self):
        source = self.generate("text", "openai-chat", "Write a scene")
        target = self.generate("image", "flux", "Draw it")
        canvas = self.canvas([source, target], [(source, target)])
        self.run_card(canvas, source)
        self.drain()
        loaded = self.app.canvases.load(canvas["id"])
        result = self.run_card(loaded, target)
        prompt = self.app.tasks.attempt(result["task_id"])["snapshot"]["params"]["prompt"]
        self.assertIn("Generated scene", prompt)
        self.assertIn("Draw it", prompt)
        self.assertNotIn("Write a scene", prompt)

    def test_imported_image_is_transmitted_as_video_reference(self):
        source = self.imported("image", "input.png")
        source["data"]["image_mode"] = "first_frame"
        target = self.generate("video", "h3-image", "Animate it")
        canvas = self.canvas([source, target], [(source, target)])
        result = self.run_card(canvas, target)
        task = self.app.tasks.attempt(result["task_id"])
        self.assertEqual(task["snapshot"]["references"], [{"kind": "image", "file": source["data"]["file"],
                                                            "name": "input.png", "role": "first_frame"}])
        self.drain()
        self.assertEqual(self.app.tasks.attempt(task["id"])["state"], "done")

    def test_generated_local_media_can_feed_downstream_reference(self):
        source = self.generate("image", "flux", "Still frame")
        target = self.generate("video", "h3-image", "Animate")
        canvas = self.canvas([source, target], [(source, target)])
        first = self.run_card(canvas, source)
        self.drain()
        source_task = self.app.tasks.attempt(first["task_id"])
        source_task_path = Path(source_task["outputs"][0])
        with self.app.store.session() as db:
            db.execute("UPDATE attempts SET media=NULL,remote=NULL WHERE id=?", (first["task_id"],))
        loaded = self.app.canvases.load(canvas["id"])
        result = self.run_card(loaded, target)
        reference = self.app.tasks.attempt(result["task_id"])["snapshot"]["references"][0]
        self.assertEqual(reference["kind"], "image")
        copied = self.app.tasks.reference_directory / reference["file"]
        self.assertEqual(copied.read_bytes(), source_task_path.read_bytes())

    def test_pending_upstream_refuses_enqueue_and_keeps_saved_graph(self):
        source = self.generate("text", "openai-chat")
        target = self.generate("image", "flux")
        canvas = self.canvas([source, target], [(source, target)])
        self.run_card(canvas, source)
        loaded = self.app.canvases.load(canvas["id"])
        with self.assertRaises(ValueError):
            self.run_card(loaded, target)
        self.assertEqual(len(self.app.tasks.history()), 1)
        self.assertEqual(self.app.canvases.load(canvas["id"]), loaded)

    def test_cycles_and_model_kind_mismatch_create_no_tasks(self):
        first = self.generate("text", "openai-chat")
        second = self.generate("text", "openai-chat")
        cycle = self.canvas([first, second], [(first, second), (second, first)])
        with self.assertRaises(ValueError):
            self.run_card(cycle, first)
        mismatch = self.generate("image", "h3")
        with self.assertRaises(ValueError):
            self.run_card(self.canvas([mismatch]), mismatch)
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.app.canvases.list(), [])

    def test_input_mode_cannot_accidentally_call_a_model(self):
        card = self.card("text", "Manual content", mode="input", node=self.text_node, model="openai-chat")
        with self.assertRaises(ValueError):
            self.run_card(self.canvas([card]), card)
        self.assertEqual(self.text.calls, [])
        self.assertEqual(self.app.tasks.history(), [])

    def test_unsupported_reference_is_rejected_without_enqueue(self):
        source = self.imported("video", "input.mp4")
        target = self.generate("image", "flux", "Generate")
        with self.assertRaises(ValueError):
            self.run_card(self.canvas([source, target], [(source, target)]), target)
        self.assertEqual(self.app.tasks.history(), [])

    def test_same_run_request_never_duplicates_media_generation(self):
        card = self.generate("image", "flux", "Unique image")
        canvas = self.canvas([card])
        request_id = str(uuid4())
        first = self.run_card(canvas, card, request_id)
        second = self.run_card(canvas, card, request_id)
        self.assertEqual(first["task_id"], second["task_id"])
        self.drain()
        self.assertEqual(self.provider.submissions["Unique image"], 1)
        self.assertEqual(len(self.app.tasks.history()), 1)

    def test_only_direct_text_inputs_are_transmitted(self):
        ancestor = self.card("text", "Ancestor text", mode="input")
        source = self.card("text", "Direct text", mode="input")
        target = self.generate("text", "openai-chat", "Instruction")
        canvas = self.canvas([ancestor, source, target], [(ancestor, source), (source, target)])
        result = self.run_card(canvas, target)
        prompt = self.app.tasks.attempt(result["task_id"])["snapshot"]["params"]["prompt"]
        self.assertIn("Direct text", prompt)
        self.assertNotIn("Ancestor text", prompt)
