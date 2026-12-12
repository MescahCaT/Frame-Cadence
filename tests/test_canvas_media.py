from http.client import HTTPConnection
import json
from pathlib import Path
from threading import Thread
import unittest

from frame_cadence.server import create_server
import test_canvas_generation as fixtures


class CanvasMediaTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.CanvasGenerationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.app = self.fixture.app
        self.addCleanup(self.app.canvas_execution.close)
        self.addCleanup(self.app.workflows.stop)
        self.server = create_server(self.app)
        self.thread = Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, data, authorized=True):
        connection = HTTPConnection("127.0.0.1", self.server.server_port)
        headers = {"Content-Type": "application/json"}
        if authorized:
            headers.update(Origin=f"http://127.0.0.1:{self.server.server_port}", **{"X-Cadence": "1"})
        connection.request("POST", "/api/canvas-result-input", json.dumps(data), headers)
        response = connection.getresponse()
        result = response.status, json.loads(response.read())
        connection.close()
        return result

    def generate(self, kind, model, finish=True):
        card = self.fixture.generate(kind, model)
        run = self.fixture.run_card(self.fixture.canvas([card]), card)
        if finish:
            self.fixture.drain()
        return run["task_id"]

    def test_image_and_video_convert_to_reference_without_generating_or_removing_outputs(self):
        for kind, model in (("image", "flux"), ("video", "h3")):
            with self.subTest(kind=kind):
                task_id = self.generate(kind, model)
                original = Path(self.app.tasks.attempt(task_id)["outputs"][0])
                content = original.read_bytes()
                task_count = len(self.app.tasks.history())
                status, value = self.request({"task_id": task_id, "index": 0})
                self.assertEqual(status, 200)
                self.assertEqual(value["name"], original.name)
                self.assertEqual((self.app.tasks.reference_directory / value["file"]).read_bytes(), content)
                self.assertEqual(original.read_bytes(), content)
                self.assertEqual(len(self.app.tasks.history()), task_count)
                self.assertNotIn("directory", value)
                repeated = self.request({"task_id": task_id})
                self.assertEqual(repeated, (status, value))

    def test_unfinished_and_text_results_are_rejected(self):
        unfinished = self.generate("image", "flux", finish=False)
        status, value = self.request({"task_id": unfinished})
        self.assertEqual(status, 400)
        self.assertIn("已完成", value["error"])
        self.fixture.drain()
        text = self.generate("text", "openai-chat")
        self.assertEqual(self.request({"task_id": text})[0], 400)

    def test_invalid_index_and_missing_output_do_not_create_reference(self):
        task = self.generate("image", "flux")
        before = set(self.app.tasks.reference_directory.glob("*"))
        for index in (True, False, -1, 1, "0", None):
            with self.subTest(index=index):
                self.assertEqual(self.request({"task_id": task, "index": index})[0], 400)
        self.assertEqual(set(self.app.tasks.reference_directory.glob("*")), before)
        Path(self.app.tasks.attempt(task)["outputs"][0]).unlink()
        self.assertEqual(self.request({"task_id": task})[0], 503)
        self.assertEqual(set(self.app.tasks.reference_directory.glob("*")), before)

    def test_origin_is_required_before_reading_task(self):
        self.assertEqual(self.request({"task_id": "not-a-task"}, authorized=False)[0], 403)
        self.assertEqual(self.app.tasks.history(), [])


if __name__ == "__main__":
    unittest.main()
