from base64 import b64decode, b64encode
from copy import deepcopy
from http.client import HTTPConnection
from io import BytesIO
import json
from pathlib import Path
from threading import Thread
import time
import unittest
from uuid import uuid4

from openpyxl import Workbook

from frame_cadence.references import reference_file
from frame_cadence.server import create_server
from frame_cadence.workflow_output import write_outputs
import test_workflows as fixtures


class WorkflowImportHTTPTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.WorkflowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.app = self.fixture.app
        self.addCleanup(self.app.workflows.stop)
        self.server = create_server(self.app)
        thread = Thread(target=self.server.serve_forever)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.connection = HTTPConnection("127.0.0.1", self.server.server_port, timeout=8)
        self.addCleanup(self.connection.close)

    def post(self, path, data):
        self.connection.request("POST", "/api/" + path, json.dumps(data), {
            "Content-Type": "application/json", "X-Cadence": "1",
            "Origin": f"http://127.0.0.1:{self.server.server_port}"})
        response = self.connection.getresponse()
        payload = json.loads(response.read())
        self.assertEqual(response.status, 200, payload)
        return payload

    def finish(self, batch):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            while task := self.app.tasks.claim():
                self.app.tasks.execute(task)
            status = self.post("workflow-batch-status", {"batch_id": batch})
            if status["state"] not in ("queued", "running"):
                return status
            time.sleep(.02)
        self.fail("batch did not finish")

    def test_xlsx_real_http_media_freeze_rows_and_terminal_export(self):
        root = self.fixture.directory
        image = root / "reference.png"
        video = root / "reference.mp4"
        image.write_bytes(b"original image bytes")
        video.write_bytes(b"original video bytes")
        text = self.fixture.text_node("")
        picture = self.fixture.image_node("picture")
        clip = self.fixture.image_node("clip")
        clip["type"] = "video"
        first = self.fixture.generate("Analyze")
        final = self.fixture.generate("Finalize")
        graph = self.fixture.canvas([text, picture, clip, first, final],
                                    [(text, first), (picture, first), (clip, first), (first, final)])
        saved, workflow = self.fixture.save_workflow(graph)
        original = self.app.canvases.load(saved["id"])
        settings = deepcopy(self.app.catalog.get_settings())
        destination = root / "exports"
        workbook = Workbook()
        workbook.active.append(["subject", "picture", "clip", "output-install"])
        workbook.active.append(["First | quoted", "reference.png", str(video), str(destination)])
        workbook.active.append(["Second\nline", "reference.png", str(video), None])
        stream = BytesIO()
        workbook.save(stream)
        workbook.close()
        preview = self.post("workflow-batch-preview", {"id": workflow["id"], "filename": "rows.xlsx",
                           "content": b64encode(stream.getvalue()).decode(), "media_root": str(root)})
        self.assertTrue(preview["can_run"], preview)
        self.assertEqual(len(preview["rows"]), 2)
        self.assertFalse(destination.exists())
        self.assertEqual(self.app.tasks.history(), [])
        for row in preview["rows"]:
            for field, expected in (("picture", b"original image bytes"), ("clip", b"original video bytes")):
                frozen = row["inputs"][field]
                path, _ = reference_file(self.app.tasks.reference_directory, frozen["file"], frozen["kind"])
                self.assertEqual(path.read_bytes(), expected)
        image.write_bytes(b"changed image")
        video.write_bytes(b"changed video")
        expected = [b"original image bytes", b"original video bytes"]
        calls = []
        adapter = self.fixture.adapter
        original_submit = adapter.submit
        def submit(snapshot, identity):
            if snapshot.get("references"):
                from frame_cadence.references import reference_params
                content = reference_params(self.app.tasks.reference_directory, snapshot["references"],
                                           {"references": {"image": "chat_content", "video": "chat_content"}})
                values = [next(value["url"] for key, value in block.items() if key.endswith("_url"))
                          for block in content["reference_content"]]
                self.assertEqual([b64decode(value.split(",", 1)[1]) for value in values], expected)
            calls.append(snapshot)
            return original_submit(snapshot, identity)
        adapter.submit = submit
        request = {"preview_id": preview["preview_id"], "request_id": str(uuid4()), "concurrency": 2}
        batch = self.post("workflow-batch-start", request)
        self.assertEqual(self.post("workflow-batch-start", request)["batch_id"], batch["batch_id"])
        finished = self.finish(batch["batch_id"])
        self.assertEqual(finished["state"], "done", finished)
        self.assertEqual(len(calls), 4)
        files = [path for row in finished["rows"] for path in row["result"]["files"]]
        self.assertEqual(len(set(files)), 2)
        self.assertIn("First | quoted", Path(files[0]).read_text(encoding="utf-8"))
        self.assertIn("Second\nline", Path(files[1]).read_text(encoding="utf-8"))
        for row in finished["rows"]:
            self.assertEqual(write_outputs(original["graph"], row["result"]["outputs"], str(destination), row["id"]),
                             row["result"]["files"])
        self.assertFalse(list(destination.glob("*.partial")))
        self.assertEqual(self.app.canvases.load(saved["id"]), original)
        self.assertEqual(self.app.catalog.get_settings(), settings)

    def test_http_xlsx_formula_and_missing_first_directory_never_enqueue(self):
        _, workflow = self.fixture.save_workflow(self.fixture.text_graph())
        for value, destination in (("=1+1", str(self.fixture.directory / "out")), ("text", None)):
            workbook = Workbook()
            workbook.active.append(["subject", "output-install"])
            workbook.active.append([value, destination])
            stream = BytesIO()
            workbook.save(stream)
            workbook.close()
            preview = self.post("workflow-batch-preview", {"id": workflow["id"], "filename": "rows.xlsx",
                                "content": b64encode(stream.getvalue()).decode()})
            self.assertFalse(preview["can_run"])
            self.assertEqual(preview["errors"][0]["line"], 2)
            self.assertEqual(self.app.tasks.history(), [])
        self.assertFalse((self.fixture.directory / "out").exists())


if __name__ == "__main__":
    unittest.main()
