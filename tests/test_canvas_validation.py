from copy import deepcopy
from http.client import HTTPConnection
import json
from threading import Thread
import unittest

from frame_cadence.canvas_validation import CanvasValidationError
from frame_cadence.server import create_server
import test_canvas_generation as fixtures


class CanvasValidationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CanvasGenerationTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.app = self.fixture.app

    def invalid_canvas(self):
        first = self.fixture.card("text", "Keep original text", mode="input", title="场景描述",
                                  input_name="scene", input_label="")
        second = self.fixture.card("image", mode="input", title="人物参考",
                                   input_name="Invalid Name", input_label="人物参考图")
        target = self.fixture.generate("text", "openai-chat", "Use the scene")
        return self.fixture.canvas([first, second, target], [(first, target)]), target

    def assert_node_issues(self, issues, canvas):
        self.assertEqual([item["node_id"] for item in issues],
                         [node["id"] for node in canvas["graph"]["nodes"][:2]])
        self.assertEqual([item["field"] for item in issues], ["input_label", "input_name"])
        self.assertEqual([item["node_title"] for item in issues], ["场景描述", "人物参考"])
        self.assertIn("1 至 80", issues[0]["message"])
        self.assertIn("小写", issues[1]["message"])

    def test_collects_each_invalid_node_and_remains_value_error(self):
        canvas, _ = self.invalid_canvas()
        original = deepcopy(canvas)
        with self.assertRaises(CanvasValidationError) as caught:
            self.app.canvases.graph(canvas["graph"])
        self.assertIsInstance(caught.exception, ValueError)
        self.assertIn("场景描述", str(caught.exception))
        self.assertIn("2 个节点", str(caught.exception))
        self.assert_node_issues(caught.exception.issues, canvas)
        self.assertEqual(canvas, original)

    def test_invalid_save_and_preview_preserve_documents_and_task_queue(self):
        valid = self.fixture.canvas([self.fixture.card("text", "Saved text", mode="input")])
        self.app.canvases.save(valid)
        saved = self.app.canvases.load(valid["id"])
        canvas, target = self.invalid_canvas()
        canvas.update(id=valid["id"], revision=saved["revision"])
        actions = [lambda: self.app.canvases.save(canvas),
                   lambda: self.app.canvases.preview({"graph": canvas["graph"], "card_id": target["id"]}, self.app.tasks),
                   lambda: self.app.canvas_execution.validate(canvas)]
        for action in actions:
            with self.assertRaises(CanvasValidationError) as caught:
                action()
            self.assert_node_issues(caught.exception.issues, canvas)
        self.assertEqual(self.app.canvases.load(valid["id"]), saved)
        self.assertEqual(self.app.tasks.history(), [])
        self.assertEqual(self.fixture.text.calls, [])

    def test_fixed_and_legacy_nodes_keep_existing_defaults(self):
        fixed = self.fixture.card("text", "Fixed prompt", mode="input", role="fixed")
        legacy = self.fixture.card("text", "User text")
        graph = self.app.canvases.graph(self.fixture.canvas([fixed, legacy])["graph"])
        self.assertEqual(graph["nodes"][0]["data"]["text"], "Fixed prompt")
        self.assertEqual(graph["nodes"][1]["data"]["input_label"], "input_" + legacy["id"][:8])

    def test_fixed_prompt_ignores_invalid_hidden_form_fields(self):
        for name, label in (("", ""), (" ", " \t"), ("Bad Name", "x" * 81), (None, 17)):
            with self.subTest(name=name, label=label):
                fixed = self.fixture.card("text", "Keep this fixed prompt", mode="input", role="fixed",
                                          title="造型分析提示词", input_name=name, input_label=label)
                target = self.fixture.generate("text", "openai-chat", "Apply the instruction")
                canvas = self.fixture.canvas([fixed, target], [(fixed, target)])
                self.app.canvases.save(canvas)
                saved = self.app.canvases.load(canvas["id"])
                fields = saved["graph"]["nodes"][0]["data"]
                fallback = "input_" + fixed["id"][:8]
                self.assertEqual((fields["input_name"], fields["input_label"]), (fallback, fallback))
                self.assertEqual((fields["title"], fields["text"]), ("造型分析提示词", "Keep this fixed prompt"))
                preview = self.app.canvases.preview({"graph": saved["graph"], "card_id": target["id"]}, self.app.tasks)
                self.assertEqual(preview["prompt"], "Keep this fixed prompt\n\nApply the instruction")
                result = self.fixture.run_card(saved, target)
                self.assertEqual(self.app.tasks.attempt(result["task_id"])["snapshot"]["params"]["prompt"], preview["prompt"])

    def test_fixed_prompt_preserves_valid_form_fields_for_switching_back(self):
        fixed = self.fixture.card("text", "Fixed", mode="input", role="fixed",
                                  input_name="analysis", input_label="Analysis input")
        canvas = self.fixture.canvas([fixed])
        self.app.canvases.save(canvas)
        saved = self.app.canvases.load(canvas["id"])
        fields = saved["graph"]["nodes"][0]["data"]
        self.assertEqual((fields["input_name"], fields["input_label"]), ("analysis", "Analysis input"))
        fields["role"] = "input"
        self.app.canvases.save(saved)
        restored = self.app.canvases.load(canvas["id"])["graph"]["nodes"][0]["data"]
        self.assertEqual((restored["input_name"], restored["input_label"]), ("analysis", "Analysis input"))

    def test_user_input_still_rejects_invalid_form_fields(self):
        for values, field in (({"input_name": "Bad Name", "input_label": "Name"}, "input_name"),
                              ({"input_name": "name", "input_label": ""}, "input_label"),
                              ({"input_name": "name", "input_label": "x" * 81}, "input_label")):
            with self.subTest(values=values):
                card = self.fixture.card("text", "User input", mode="input", role="input", **values)
                with self.assertRaises(CanvasValidationError) as caught:
                    self.app.canvases.graph(self.fixture.canvas([card])["graph"])
                self.assertEqual(caught.exception.issues[0]["node_id"], card["id"])
                self.assertEqual(caught.exception.issues[0]["field"], field)

    def test_fixing_one_node_leaves_other_issue_and_then_validates(self):
        canvas, _ = self.invalid_canvas()
        canvas["graph"]["nodes"][0]["data"]["input_label"] = "场景"
        with self.assertRaises(CanvasValidationError) as caught:
            self.app.canvases.graph(canvas["graph"])
        self.assertEqual(len(caught.exception.issues), 1)
        self.assertEqual(caught.exception.issues[0]["field"], "input_name")
        canvas["graph"]["nodes"][1]["data"]["input_name"] = "character"
        self.assertEqual(len(self.app.canvases.graph(canvas["graph"])["nodes"]), 3)

    def test_http_save_preview_and_validate_return_structured_issues(self):
        server = create_server(self.app)
        worker = Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        canvas, target = self.invalid_canvas()
        headers = {"Content-Type": "application/json", "X-Cadence": "1",
                   "Origin": f"http://127.0.0.1:{server.server_port}"}
        for path in ("canvas", "canvas-preview", "canvas-validate"):
            with self.subTest(path=path):
                connection.request("POST", "/api/" + path,
                                   json.dumps(canvas | {"card_id": target["id"]}), headers)
                response = connection.getresponse()
                body = json.loads(response.read())
                self.assertEqual(response.status, 400)
                self.assertIn("场景描述", body["error"])
                self.assert_node_issues(body["issues"], canvas)
        self.assertEqual(self.app.canvases.list(), [])
        self.assertEqual(self.app.tasks.history(), [])


if __name__ == "__main__":
    unittest.main()
