from base64 import b64encode
from copy import deepcopy
import json
from pathlib import Path
import threading
from tempfile import TemporaryDirectory
import time
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from frame_cadence.app import Application
from frame_cadence.provider import ProviderError
from frame_cadence.server import create_server
from test_workflow import Credentials


class WorkflowCredentials(Credentials):
    def delete(self, identity):
        self.pop(identity, None)


class TextAdapter:
    def __init__(self):
        self.calls = []
        self.fail_on = None

    def submit(self, snapshot, identity):
        prompt = snapshot["params"]["prompt"]
        self.calls.append(prompt)
        if self.fail_on and self.fail_on in prompt:
            raise ProviderError("fixture provider failed", terminal=True)
        return {"request_id": identity, "text": "answer: " + prompt, "usage": {},
                "model": snapshot["endpoint"], "finish_reason": "stop"}


class ImmediateTaskRunner:
    def __init__(self, tasks):
        self.tasks = tasks
        self.catalog = tasks.catalog
        self.reference_directory = tasks.reference_directory

    def submit(self, data):
        batch = self.tasks.submit(data)
        claim = self.tasks.claim()
        if claim is None or claim["batch_id"] != batch:
            raise AssertionError("workflow task was not queued")
        self.tasks.execute(claim)
        return batch

    def latest_attempt(self, identity):
        return self.tasks.latest_attempt(identity)


class HoldingExecutor:
    def __init__(self):
        self.calls = []

    def submit(self, function, *args):
        self.calls.append((function, args))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        area = TemporaryDirectory()
        self.addCleanup(area.cleanup)
        self.directory = Path(area.name)
        self.credentials = WorkflowCredentials()
        self.app = Application(self.directory, credentials=self.credentials)
        self.addCleanup(self.app.workflows.executor.shutdown, wait=True)
        self.adapter = TextAdapter()
        self.app.catalog.adapters["openai_chat"] = self.adapter
        self.node = self.app.catalog.save_node({"provider": "openai_chat", "label": "Fixture model",
            "endpoint": "https://text.example/v1", "key": "fixture-workflow-key",
            "bindings": {"openai-chat": "vendor/model"}})

    @staticmethod
    def text_node(value, *, role="input", name="subject", label="Subject"):
        return {"id": str(uuid4()), "type": "text", "position": {"x": 0, "y": 0},
                "data": {"mode": "input", "text": value, "role": role,
                         "input_name": name, "input_label": label}}

    @staticmethod
    def image_node(name="reference"):
        return {"id": str(uuid4()), "type": "image", "position": {"x": 0, "y": 0},
                "data": {"mode": "input", "text": "", "input_name": name,
                         "input_label": "Reference image"}}

    def generate(self, prompt, *, model="openai-chat", node=None):
        return {"id": str(uuid4()), "type": "text", "position": {"x": 0, "y": 0},
                "data": {"mode": "generate", "text": prompt, "node": node or self.node,
                         "model": model, "system": "", "params": {}}}

    @staticmethod
    def canvas(nodes, edges=()):
        return {"id": str(uuid4()), "name": "Fixture workflow", "revision": 0,
                "graph": {"version": 1, "nodes": nodes,
                          "edges": [{"source": source["id"], "target": target["id"]}
                                    for source, target in edges],
                          "viewport": {"x": 0, "y": 0, "zoom": 1}}}

    def save_workflow(self, graph):
        canvas = self.app.canvases.save(graph)
        return canvas, self.app.workflows.create(canvas["id"])

    def fixture_graph(self):
        fixed = self.text_node("Fixed prompt", role="fixed", name="fixed")
        subject = self.text_node("")
        reference = self.image_node()
        first = self.generate("First stage")
        second = self.generate("Second stage")
        graph = self.canvas([fixed, subject, reference, first, second],
                            [(fixed, first), (subject, first), (reference, first), (first, second)])
        return graph, fixed, subject, reference, first, second

    def text_graph(self):
        fixed = self.text_node("Fixed prompt", role="fixed", name="fixed")
        subject = self.text_node("")
        first = self.generate("First stage")
        second = self.generate("Second stage")
        return self.canvas([fixed, subject, first, second], [(fixed, first), (subject, first), (first, second)])

    def start_and_wait(self, workflow, inputs, request_id=None):
        result = self.app.workflows.start(workflow["id"],
            {"request_id": request_id or str(uuid4()), "inputs": inputs})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = self.app.workflows.status(workflow["id"], result["run_id"])
            if current["state"] not in ("queued", "running"):
                return result, current
            time.sleep(.01)
        self.fail("workflow did not finish in the fixture")

    def test_schema_separates_fixed_text_user_text_and_image_fields(self):
        graph, fixed, subject, reference, first, _ = self.fixture_graph()
        canvas, workflow = self.save_workflow(graph)
        self.assertEqual(workflow["inputs"], [
            {"name": "subject", "kind": "text", "label": "Subject"},
            {"name": "reference", "kind": "image", "label": "Reference image"},
        ])
        self.assertEqual(self.app.workflows.get(canvas["id"])["inputs"], workflow["inputs"])

    def test_schema_requires_user_input_and_ai_output_and_rejects_video_inputs(self):
        fixed = self.text_node("Only fixed", role="fixed")
        with self.assertRaisesRegex(ValueError, "绿色输入"):
            self.app.workflows.input_schema(self.app.canvases.graph(self.canvas([fixed])["graph"]))
        subject = self.text_node("")
        with self.assertRaisesRegex(ValueError, "蓝色 AI"):
            self.app.workflows.input_schema(self.app.canvases.graph(self.canvas([fixed, subject])["graph"]))
        video = {"id": str(uuid4()), "type": "video", "position": {"x": 0, "y": 0},
                 "data": {"mode": "input", "text": "", "input_name": "clip", "input_label": "Clip"}}
        graph = self.app.canvases.graph(self.canvas([fixed, subject, video, self.generate("run")])["graph"])
        with self.assertRaisesRegex(ValueError, "暂不支持参考视频"):
            self.app.workflows.input_schema(graph)

    def test_input_values_are_exact_and_images_accept_only_https_or_bounded_data_urls(self):
        source, fixed, subject, reference, first, _ = self.fixture_graph()
        graph = self.app.canvases.graph(source["graph"])
        workflow = self.app.workflows
        with self.assertRaisesRegex(ValueError, "准确包含"):
            workflow._resolve_inputs(deepcopy(graph), {"subject": "Ada"})
        with self.assertRaisesRegex(ValueError, "准确包含"):
            workflow._resolve_inputs(deepcopy(graph), {"subject": "Ada", "reference": {"url": "https://img.test/a.png"}, "extra": "x"})
        for value in ("", "  ", 42, "x" * 20001):
            with self.subTest(value_type=type(value).__name__, length=len(value) if isinstance(value, str) else None):
                with self.assertRaises(ValueError):
                    workflow._resolve_inputs(deepcopy(graph), {"subject": value, "reference": {"url": "https://img.test/a.png"}})
        for value in ("http://img.test/a.png", "https://img.test/a.png#fragment"):
            with self.subTest(url=value), self.assertRaises(ValueError):
                workflow._resolve_inputs(deepcopy(graph), {"subject": "Ada", "reference": {"url": value}})
        for value in ("data:image/svg+xml;base64,YWJj", "data:image/png;base64,***"):
            with self.subTest(data=value[:32]), self.assertRaises(ValueError):
                workflow._resolve_inputs(deepcopy(graph), {"subject": "Ada", "reference": {"data_url": value}})
        resolved = workflow._resolve_inputs(deepcopy(graph), {"subject": "Ada",
            "reference": {"data_url": "data:image/png;base64," + b64encode(b"fixture image").decode()}})
        image = next(node for node in resolved["nodes"] if node["id"] == reference["id"])
        self.assertTrue((self.app.tasks.reference_directory / image["data"]["file"]).is_file())
        self.assertEqual(next(node for node in resolved["nodes"] if node["id"] == subject["id"])["data"]["text"], "Ada")

    def test_run_executes_ai_nodes_in_topological_order_and_returns_outputs(self):
        graph = self.text_graph()
        _, workflow = self.save_workflow(graph)
        self.app.workflows.tasks = ImmediateTaskRunner(self.app.tasks)
        result, status = self.start_and_wait(workflow, {"subject": "Ada"})
        self.assertEqual(status["state"], "done")
        self.assertEqual(status["progress"], {"completed": 2, "total": 2})
        self.assertEqual(len(status["result"]), 2)
        self.assertEqual(len(self.adapter.calls), 2)
        self.assertIn("Fixed prompt", self.adapter.calls[0])
        self.assertIn("Ada", self.adapter.calls[0])
        self.assertIn("First stage", self.adapter.calls[0])
        self.assertIn("answer: ", self.adapter.calls[1])
        self.assertIn("Second stage", self.adapter.calls[1])

    def test_failed_ai_node_stops_later_nodes(self):
        graph = self.text_graph()
        graph["graph"]["nodes"][2]["data"]["text"] = "Fail this stage"
        _, workflow = self.save_workflow(graph)
        self.app.workflows.tasks = ImmediateTaskRunner(self.app.tasks)
        self.adapter.fail_on = "Fail this stage"
        _, status = self.start_and_wait(workflow, {"subject": "Ada"})
        self.assertEqual(status["state"], "failed")
        self.assertEqual(len(self.adapter.calls), 1)

    def test_api_bearer_auth_idempotency_and_status_endpoint(self):
        graph = self.text_graph()
        canvas = self.app.canvases.save(graph)
        holding = HoldingExecutor()
        self.app.workflows.executor = holding
        server = create_server(self.app, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(thread.join, 2)
        origin = f"http://127.0.0.1:{server.server_port}"
        create_request = Request(origin + "/api/workflow-create",
            data=json.dumps({"canvas_id": canvas["id"]}).encode(), method="POST",
            headers={"Content-Type": "application/json", "Origin": origin, "X-Cadence": "1"})
        with urlopen(create_request, timeout=3) as response:
            self.assertEqual(response.status, 200)
            workflow = json.loads(response.read())
        token = self.credentials["workflow-" + workflow["id"]]
        lookup = Request(origin + "/api/workflow?canvas_id=" + canvas["id"])
        with urlopen(lookup, timeout=3) as response:
            public_workflow = json.loads(response.read())
        self.assertNotIn("token", public_workflow)
        request_id = str(uuid4())
        payload = json.dumps({"request_id": request_id,
            "inputs": {"subject": "Ada"}}).encode()
        endpoint = f"http://127.0.0.1:{server.server_port}/api/workflows/{workflow['id']}/runs"
        def call(method, authorization="", host=None):
            headers = {"Content-Type": "application/json"}
            if authorization:
                headers["Authorization"] = authorization
            if host:
                headers["Host"] = host
            request = Request(endpoint, data=payload if method == "POST" else None, headers=headers, method=method)
            try:
                with urlopen(request, timeout=3) as response:
                    return response.status, json.loads(response.read())
            except HTTPError as error:
                with error:
                    return error.code, json.loads(error.read())
        self.assertEqual(call("POST")[0], 401)
        self.assertEqual(call("POST", "Bearer wrong-token")[0], 401)
        self.assertEqual(call("POST", "Bearer " + token, "localhost:" + str(server.server_port))[0], 403)
        status, first = call("POST", "Bearer " + token)
        self.assertEqual(status, 200)
        repeated_status, repeated = call("POST", "Bearer " + token)
        self.assertEqual(repeated_status, 200)
        self.assertEqual(repeated["run_id"], first["run_id"])
        self.assertEqual(len(holding.calls), 1)
        run_status = f"http://127.0.0.1:{server.server_port}" + first["status_url"]
        request = Request(run_status, headers={"Authorization": "Bearer wrong-token"})
        try:
            with urlopen(request, timeout=3) as response:
                self.fail("wrong bearer token unexpectedly read workflow status")
        except HTTPError as error:
            self.assertEqual(error.code, 401)
            error.close()
        request = Request(run_status, headers={"Authorization": "Bearer " + token})
        with urlopen(request, timeout=3) as response:
            status, current = response.status, json.loads(response.read())
        self.assertEqual(status, 200)
        self.assertEqual(current["state"], "queued")
        self.assertTrue(self.app.workflows.has_active_runs(workflow["id"]))
        with self.assertRaisesRegex(ValueError, "仍有运行任务"):
            self.app.workflows.rotate(workflow["id"])
        self.assertEqual(self.app.workflows.get(canvas["id"])["enabled"], True)

    def test_token_rotation_and_revoke_require_inactive_workflow(self):
        graph, _, _, _, _, _ = self.fixture_graph()
        canvas, workflow = self.save_workflow(graph)
        original = self.credentials["workflow-" + workflow["id"]]
        rotated = self.app.workflows.rotate(workflow["id"])["token"]
        self.assertNotEqual(rotated, original)
        self.assertEqual(self.app.workflows.authorize(workflow["id"], rotated), workflow["id"])
        self.assertEqual(self.app.workflows.revoke(workflow["id"]), {"disabled": workflow["id"]})
        self.assertIsNone(self.credentials.get("workflow-" + workflow["id"]))
        self.assertEqual(self.app.workflows.get(canvas["id"]), {"enabled": False})


if __name__ == "__main__":
    unittest.main()
