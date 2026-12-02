from contextlib import closing
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from frame_cadence.app import Application
from frame_cadence.store import SCHEMA

from test_workflow import Credentials


class MuseService(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, data, status=200, content_type="application/json"):
        body = json.dumps(data).encode() if content_type == "application/json" else data
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        if self.headers.get("Authorization") == "Bearer mock-muse-token":
            return True
        self.send({"error": "authorization required"}, 401)
        return False

    def do_GET(self):
        if self.path.startswith("/v1/media/"):
            if self.headers.get("Authorization"):
                return self.send({"error": "media received a key"}, 400)
            if self.path.endswith(".png"):
                return self.send(b"mock png", content_type="image/png")
            return self.send(b"mock mp4", content_type="video/mp4")
        if not self.authorized():
            return
        if self.path == "/admin/status":
            return self.send({"accounts": [
                {"id": "pool-a", "label": "Pool A", "enabled": True, "cookies": "private",
                 "quota": {"found": True, "weekly_used_pct": 0, "raw": "private"}},
                {"id": "pool-b", "label": "Pool B", "enabled": False, "quota": None},
            ]})
        if self.path == "/v1/models":
            return self.send({"object": "list", "data": [{"id": "muse-image"}, {"id": "muse-video"}]})
        if self.path.startswith(("/v1/images/tasks/", "/v1/videos/")):
            identity = self.path.rsplit("/", 1)[-1]
            submission = self.server.submissions.get(identity)
            if submission:
                path, _ = submission
                response = {"id": identity, "status": "completed", "progress": 100, "account": "pool-a"}
                if path == "/v1/images/tasks":
                    response["data"] = [{"url": "/v1/media/result.png"}]
                else:
                    response["video"] = {"url": "/v1/media/result.mp4"}
                return self.send(response)
        self.send({"error": "not found"}, 404)

    def do_POST(self):
        if not self.authorized():
            return
        if self.path == "/admin/accounts/pool-a/quota":
            self.server.quota_calls += 1
            return self.send({"found": True, "weekly_used_pct": 42, "extra_left": "2B tokens left", "raw": "private"})
        if self.path in ("/v1/images/tasks", "/v1/videos"):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            identity = f"task-{len(self.server.submissions) + 1}"
            self.server.submissions[identity] = (self.path, payload)
            return self.send({"id": identity, "task_id": identity, "status": "queued", "progress": 0},
                             202 if self.path.endswith("/tasks") else 200)
        self.send({"error": "not found"}, 404)


class MuseTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.service = ThreadingHTTPServer(("127.0.0.1", 0), MuseService)
        self.service.submissions = {}
        self.service.quota_calls = 0
        thread = Thread(target=self.service.serve_forever)
        thread.start()
        self.addCleanup(self.service.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.service.shutdown)
        self.base = f"http://127.0.0.1:{self.service.server_port}"

    def open_app(self):
        return Application(self.directory, credentials=Credentials())

    def muse_node(self, app):
        return app.catalog.save_muse({"label": "Muse", "endpoint": self.base, "key": "mock-muse-token"})

    def test_quota_cache_and_targeted_refresh(self):
        app = self.open_app()
        node = self.muse_node(app)
        quota = app.catalog.refresh_balance(node)["quota"]
        self.assertEqual(self.service.quota_calls, 0)
        first = next(account for account in quota if account["id"] == "pool-a")
        self.assertEqual(first["label"], "Pool A")
        self.assertEqual(first["quota"]["weekly_used_pct"], 0)
        self.assertNotIn("private", json.dumps(quota))
        updated = app.catalog.refresh_balance(node, "pool-a")["quota"]
        self.assertEqual(self.service.quota_calls, 1)
        first = next(account for account in updated if account["id"] == "pool-a")
        self.assertEqual(first["quota"]["weekly_used_pct"], 42)
        self.assertEqual(first["quota"]["extra_left"], "2B tokens left")
        self.assertNotIn("private", json.dumps(updated))

    def test_image_video_and_local_assets(self):
        app = self.open_app()
        node = self.muse_node(app)
        app.catalog.save_settings({
            "directory": str(self.directory / "outputs"), "filename": "{task}", "workers": 2,
        })
        prompts = [
            {"model": "muse-image", "prompts": ["image"], "params": {"aspect_ratio": "3:4"}},
            {"model": "muse-video", "prompts": ["video-a", "video-b"],
             "params": {"aspect_ratio": "4:3", "duration": 30}},
            {"model": "muse-video-image", "prompts": ["reference"], "reference": "https://media.example/input.png"},
        ]
        for job in prompts:
            app.tasks.submit({"node": node, **job})
        with self.assertRaises(ValueError):
            app.tasks.submit({"node": node, "model": "muse-video-image", "prompts": ["missing"]})
        for _ in range(3 * sum(len(job["prompts"]) for job in prompts)):
            action = app.tasks.claim()
            self.assertIsNotNone(action)
            app.tasks.execute(action)

        history = app.tasks.history()
        self.assertEqual(len(history), 4)
        for task in history:
            with self.subTest(model=task["snapshot"]["model"]):
                self.assertEqual(task["state"], "done")
                self.assertEqual(task["remote"]["account"], "pool-a")
                self.assertIsNone(task["actual"])
                self.assertIsNone(task["snapshot"]["estimate"])
                path = Path(task["outputs"][0])
                self.assertEqual(path.read_bytes(), b"mock png" if task["snapshot"]["kind"] == "image" else b"mock mp4")
        sent = {payload["prompt"].splitlines()[0]: (endpoint, payload)
                for endpoint, payload in self.service.submissions.values()}
        self.assertEqual(sent["image"][0], "/v1/images/tasks")
        self.assertEqual(sent["image"][1]["model"], "muse-image")
        self.assertEqual(sent["image"][1]["aspect_ratio"], "3:4")
        for prompt in ("video-a", "video-b"):
            endpoint, payload = sent[prompt]
            self.assertEqual(endpoint, "/v1/videos")
            self.assertEqual(payload["model"], "muse-video")
            self.assertEqual(payload["aspect_ratio"], "4:3")
            self.assertEqual(payload["duration"], 30)
            self.assertIn("4:3", payload["prompt"].splitlines()[1])
        self.assertEqual(sent["reference"][1]["image_url"], "https://media.example/input.png")
        self.assertEqual(sent["reference"][1]["duration"], 6)
        self.assertNotIn("aspect_ratio", sent["reference"][1])
        self.assertNotIn("mock-muse-token", json.dumps(history))

    def test_migration_preserves_fal_nodes_and_task_attempts(self):
        database = self.directory / "cadence.sqlite3"
        with closing(sqlite3.connect(database, autocommit=True)) as db:
            db.executescript(SCHEMA)
            db.execute("INSERT INTO accounts(id,label,enabled) VALUES ('old-account','Existing account',1)")
            db.execute("INSERT INTO nodes VALUES (?,?,?,?,?,?,?)", (
                "old-node", "old-account", "Existing fal", 1, "https://queue.fal.run",
                "https://api.fal.ai", '{"flux":{"endpoint":"fal-ai/flux/schnell","price":null}}',
            ))
            db.execute("INSERT INTO batches VALUES ('old-batch','2026-01-01','flux')")
            db.execute("""INSERT INTO attempts(id,batch_id,created,updated,state,snapshot)
                          VALUES ('old-attempt','old-batch','2026-01-01','2026-01-01','done',?)""",
                       (json.dumps({"model": "flux", "node": {"id": "old-node"}}),))
        app = self.open_app()
        old_node = app.catalog.node("old-node")
        self.assertEqual(old_node["provider"], "fal")
        self.assertEqual(old_node["bindings"]["flux"]["endpoint"], "fal-ai/flux/schnell")
        self.assertEqual(app.tasks.attempt("old-attempt")["snapshot"]["node"]["id"], "old-node")
        self.assertEqual(app.catalog.node(self.muse_node(app))["provider"], "muse")
