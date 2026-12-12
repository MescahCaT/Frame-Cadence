from copy import deepcopy
from http.client import HTTPConnection
import json
from threading import Thread
import unittest
from uuid import uuid4

from frame_cadence.server import create_server
import test_canvas_generation as fixtures
import test_workflows as workflows


class CanvasContractTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CanvasGenerationTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app

    def preview(self, canvas, card):
        return self.app.canvases.preview({"graph": canvas["graph"], "card_id": card["id"]}, self.app.tasks)

    def test_legacy_metadata_defaults_and_saved_fields_survive(self):
        source = self.fixture.card("text", "Original input", mode="input")
        target = self.fixture.generate("text", "openai-chat", "Original instruction", system="Original system")
        canvas = self.fixture.canvas([source, target], [(source, target)])
        self.app.canvases.save(canvas)
        loaded = self.app.canvases.load(canvas["id"])
        data = loaded["graph"]["nodes"][1]["data"]
        self.assertEqual(data["input_order"], [source["id"]])
        self.assertEqual((data["title"], data["description"], data["result_revision"]), ("", "", ""))
        self.assertEqual((data["text"], data["system"]), ("Original instruction", "Original system"))
        data.update(title="Scene writer", description="Preserve this note", result_revision="a" * 64)
        self.app.canvases.save(loaded)
        saved = self.app.canvases.load(canvas["id"])["graph"]["nodes"][1]["data"]
        for key in ("title", "description", "result_revision", "input_order", "text", "system"):
            self.assertEqual(saved[key], data[key])

    def test_explicit_order_survives_new_edges_and_removes_disconnected_inputs(self):
        first = self.fixture.card("text", "First", mode="input")
        second = self.fixture.card("text", "Second", mode="input")
        third = self.fixture.card("text", "Third", mode="input")
        target = self.fixture.generate("text", "openai-chat", "Local")
        target["data"]["input_order"] = [second["id"], first["id"]]
        canvas = self.fixture.canvas([first, second, third, target],
                                     [(first, target), (second, target), (third, target)])
        preview = self.preview(canvas, target)
        self.assertEqual(preview["prompt"], "Second\n\nFirst\n\nThird\n\nLocal")
        canvas["graph"]["edges"].pop(1)
        normalized = self.app.canvases.graph(canvas["graph"])
        self.assertEqual(normalized["nodes"][-1]["data"]["input_order"], [first["id"], third["id"]])
        self.assertEqual(self.preview(canvas, target)["prompt"], "First\n\nThird\n\nLocal")

    def test_preview_matches_queued_snapshot_and_idempotent_run(self):
        source = self.fixture.card("text", "Source", mode="input")
        target = self.fixture.generate("text", "openai-chat", "Local", system="Separate system")
        canvas = self.fixture.canvas([source, target], [(source, target)])
        preview = self.preview(canvas, target)
        self.assertEqual(self.app.canvases.list(), [])
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.fixture.text.calls, [])
        identity = str(uuid4())
        run = self.fixture.run_card(canvas, target, identity)
        repeated = self.fixture.run_card(canvas, target, identity)
        self.assertEqual(run, repeated)
        snapshot = self.app.tasks.attempt(run["task_id"])["snapshot"]
        self.assertEqual(preview["prompt"], snapshot["params"]["prompt"])
        self.assertEqual(preview["system"], snapshot["params"]["system"])
        self.assertEqual(preview["input_revision"], snapshot["input_revision"])
        self.assertEqual(run["result_revision"], preview["input_revision"])
        self.assertEqual(len(self.app.tasks.history()), 1)
        saved = self.app.canvases.load(canvas["id"])
        self.assertEqual(saved["graph"]["nodes"][1]["data"]["result_revision"], run["result_revision"])

    def test_preview_does_not_mutate_existing_canvas_or_expose_credentials(self):
        card = self.fixture.generate("text", "openai-chat")
        canvas = self.fixture.canvas([card])
        self.app.canvases.save(canvas)
        before = self.app.canvases.load(canvas["id"])
        preview = self.preview(before, card)
        self.assertEqual(self.app.canvases.load(canvas["id"]), before)
        self.assertEqual(self.app.tasks.history(), [])
        rendered = json.dumps(preview)
        self.assertNotIn("fixture-text-key", rendered)
        self.assertNotIn("account_id", rendered)
        self.assertNotIn(str(self.fixture.directory), rendered)

    def test_preview_and_run_reject_same_invalid_inputs_without_creating_tasks(self):
        missing = self.fixture.generate("text", "openai-chat", "Text")
        missing["data"]["node"] = ""
        no_reference = self.fixture.generate("video", "h3-image", "Video")
        too_long = self.fixture.generate("video", "h3", "x" * 8001)
        for card in (missing, no_reference, too_long):
            with self.subTest(model=card["data"]["model"]):
                canvas = self.fixture.canvas([card])
                with self.assertRaises(ValueError) as preview_error:
                    self.preview(canvas, card)
                with self.assertRaises(ValueError) as run_error:
                    self.fixture.run_card(canvas, card)
                self.assertEqual(str(preview_error.exception), str(run_error.exception))
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.app.canvases.list(), [])
        accepted = self.fixture.generate("video", "h3", "x" * 8000)
        self.assertEqual(self.preview(self.fixture.canvas([accepted]), accepted)["limit"], 8000)

    def test_revision_ignores_presentation_changes_but_tracks_submission_input(self):
        source = self.fixture.card("text", "Source", mode="input")
        target = self.fixture.generate("text", "openai-chat", "Local", system="System")
        canvas = self.fixture.canvas([source, target], [(source, target)])
        original = self.preview(canvas, target)["input_revision"]
        target["position"] = {"x": 900, "y": -800}
        target["data"].update(title="New title", description="A note", result_revision="f" * 64)
        canvas["graph"]["viewport"] = {"x": 1, "y": 2, "zoom": 2}
        self.assertEqual(self.preview(canvas, target)["input_revision"], original)
        target["data"]["system"] = "Changed system"
        changed = self.preview(canvas, target)["input_revision"]
        self.assertNotEqual(changed, original)
        source["data"]["text"] = "Changed source"
        self.assertNotEqual(self.preview(canvas, target)["input_revision"], changed)

    def test_reference_roles_and_model_parameters_are_in_revision_and_preview(self):
        image = self.fixture.imported("image", "first.png")
        image["data"]["image_mode"] = "first_frame"
        target = self.fixture.generate("video", "h3-reference", "Animate")
        canvas = self.fixture.canvas([image, target], [(image, target)])
        preview = self.preview(canvas, target)
        self.assertEqual(preview["references"][0]["role"], "first_frame")
        image["data"]["image_mode"] = "reference"
        reference = self.preview(canvas, target)
        self.assertEqual(reference["references"][0]["role"], "reference_image")
        self.assertNotEqual(reference["input_revision"], preview["input_revision"])
        target["data"]["params"] = {"duration": 7}
        changed = self.preview(canvas, target)
        self.assertNotEqual(changed["input_revision"], reference["input_revision"])
        result = self.fixture.run_card(canvas, target)
        snapshot = self.app.tasks.attempt(result["task_id"])["snapshot"]
        self.assertEqual(changed["references"], snapshot["references"])
        self.assertEqual(changed["params"], {key: value for key, value in snapshot["params"].items() if key != "prompt"})

    def test_implicit_and_explicit_defaults_have_same_input_revision(self):
        card = self.fixture.generate("video", "h3", "Animate")
        canvas = self.fixture.canvas([card])
        implicit = self.preview(canvas, card)
        card["data"]["params"] = {"resolution": "768P", "aspect_ratio": "16:9", "duration": 5}
        explicit = self.preview(canvas, card)
        self.assertEqual(implicit["params"], explicit["params"])
        self.assertEqual(implicit["input_revision"], explicit["input_revision"])

    def test_rebinding_same_connection_changes_input_revision_without_enqueue(self):
        card = self.fixture.generate("video", "h3", "Animate")
        canvas = self.fixture.canvas([card])
        original = self.preview(canvas, card)["input_revision"]
        connection = self.app.catalog.node(self.fixture.media_node)
        connection["bindings"]["h3"]["endpoint"] = "vendor/replacement-video"
        self.assertEqual(self.app.catalog.save_node(connection), self.fixture.media_node)
        rebound = self.preview(canvas, card)["input_revision"]
        self.assertNotEqual(rebound, original)
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.app.canvases.list(), [])

    def test_invalid_metadata_and_duplicate_order_are_rejected(self):
        card = self.fixture.generate("text", "openai-chat")
        canvas = self.fixture.canvas([card])
        for key, value in (("title", "x" * 81), ("description", "x" * 2001),
                           ("result_revision", "invalid"), ("input_order", [card["id"], card["id"]])):
            with self.subTest(field=key):
                invalid = deepcopy(canvas)
                invalid["graph"]["nodes"][0]["data"][key] = value
                with self.assertRaises(ValueError):
                    self.preview(invalid, card)

    def test_http_preview_requires_local_origin_and_publishes_contract(self):
        server = create_server(self.app)
        thread = Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port = server.server_port
        card = self.fixture.generate("text", "openai-chat", "Preview me")
        canvas = self.fixture.canvas([card])
        payload = json.dumps({"graph": canvas["graph"], "card_id": card["id"]})
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/state")
        state_response = connection.getresponse()
        self.assertEqual(state_response.status, 200)
        contract = json.loads(state_response.read())["canvas_contract"]
        self.assertEqual(contract["prompt_limits"], {"text": 20000, "image": 8000, "video": 8000})
        self.assertEqual(contract["task_labels"]["unknown"], "受理待确认")
        for origin, status in (("https://external.example", 403), (f"http://127.0.0.1:{port}", 200)):
            connection.request("POST", "/api/canvas-preview", payload, {
                "Content-Type": "application/json", "Origin": origin, "X-Cadence": "1"})
            response = connection.getresponse()
            body = json.loads(response.read())
            self.assertEqual(response.status, status)
            if status == 200:
                self.assertEqual(body["prompt"], "Preview me")
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.app.canvases.list(), [])

    def test_workflow_and_preview_use_same_submission_revision(self):
        fixture = workflows.WorkflowTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        canvas = fixture.text_graph()
        _, workflow = fixture.save_workflow(canvas)
        normalized = fixture.app.canvases.graph(canvas["graph"])
        resolved = fixture.app.workflows._resolve_inputs(normalized, {"subject": "Ada"})
        card = resolved["nodes"][2]
        preview = fixture.app.canvases.preview({"graph": resolved, "card_id": card["id"]}, fixture.app.tasks)
        fixture.app.workflows.tasks = workflows.ImmediateTaskRunner(fixture.app.tasks)
        _, status = fixture.start_and_wait(workflow, {"subject": "Ada"})
        self.assertEqual(status["state"], "done")
        task_id = status["result"][0]["task_id"]
        snapshot = fixture.app.tasks.attempt(task_id)["snapshot"]
        self.assertEqual(preview["prompt"], snapshot["params"]["prompt"])
        self.assertEqual(preview["input_revision"], snapshot["input_revision"])


if __name__ == "__main__":
    unittest.main()
