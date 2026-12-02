from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from frame_cadence.app import Application
from frame_cadence.store import encode

from test_muse import MuseService
from test_workflow import Credentials, FakeProvider


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.credentials = Credentials()
        self.provider = FakeProvider()
        self.app = Application(self.directory, credentials=self.credentials, provider=self.provider)
        account = self.app.catalog.save_account({"label": "test", "key": "mock-key"})
        self.node = self.app.catalog.save_node({
            "account_id": account, "label": "test",
            "bindings": {"flux": "fal-ai/flux/schnell", "h3": "minimax/h3-max/text-to-video"},
        })

    def submit(self, model, count):
        self.app.tasks.submit({
            "model": model, "node": self.node, "prompts": [str(index) for index in range(count)],
        })

    def set_limits(self, image, video):
        self.app.catalog.save_settings(self.app.catalog.get_settings() | {
            "image_concurrency": image, "video_concurrency": video,
        })

    def test_existing_settings_use_new_defaults(self):
        with self.app.store.session() as db:
            db.execute("INSERT INTO settings VALUES (1,?)", (encode({
                "directory": str(self.directory), "filename": "{task}", "workers": 3,
            }),))
        settings = self.app.catalog.get_settings()
        self.assertEqual(settings["directory"], str(self.directory))
        self.assertEqual(settings["filename"], "{task}")
        self.assertEqual((settings["image_concurrency"], settings["video_concurrency"]), (4, 6))

    def test_parallel_claims_apply_independent_limits_and_preserve_pending_polls(self):
        self.submit("h3", 9)
        self.submit("flux", 7)
        with ThreadPoolExecutor(max_workers=12) as executor:
            claimed = [item for item in executor.map(lambda _: self.app.tasks.claim(), range(16)) if item]
        self.assertEqual(Counter(item["snapshot"]["kind"] for item in claimed), {"image": 4, "video": 6})
        self.assertEqual(len({item["id"] for item in claimed}), 10)
        self.assertTrue(all(item["state"] == "submitting" for item in claimed))

        for item in claimed:
            self.app.tasks.execute(item)
            with self.app.store.session() as db:
                db.execute("UPDATE attempts SET next=? WHERE id=?", (4_000_000_000, item["id"]))
        self.assertIsNone(self.app.tasks.claim())
        self.set_limits(4, 7)
        seventh = self.app.tasks.claim()
        self.assertEqual((seventh["snapshot"]["kind"], seventh["state"]), ("video", "submitting"))
        self.app.tasks.execute(seventh)
        self.app.tasks.update(seventh["id"], "remote", next=4_000_000_000)
        self.assertIsNone(self.app.tasks.claim())
        video = next(item for item in claimed if item["snapshot"]["kind"] == "video")
        with self.app.store.session() as db:
            db.execute("UPDATE attempts SET next=0 WHERE id=?", (video["id"],))

        self.app = Application(self.directory, credentials=self.credentials, provider=self.provider)
        self.app.tasks.recover()
        poll = self.app.tasks.claim()
        self.assertEqual((poll["id"], poll["state"]), (video["id"], "polling"))
        self.app.tasks.execute(poll)
        download = self.app.tasks.claim()
        self.assertEqual((download["id"], download["state"]), (video["id"], "downloading"))
        another = self.app.tasks.claim()
        self.assertEqual((another["snapshot"]["kind"], another["state"]), ("video", "submitting"))
        self.assertIsNone(self.app.tasks.claim())

    def test_reducing_limit_waits_for_existing_remote_tasks(self):
        self.submit("h3", 3)
        submitted = []
        for _ in range(2):
            item = self.app.tasks.claim()
            self.app.tasks.execute(item)
            self.app.tasks.update(item["id"], "remote", next=4_000_000_000)
            submitted.append(item["id"])
        self.set_limits(4, 1)
        self.assertIsNone(self.app.tasks.claim())

        self.app.tasks.update(submitted[0], "done")
        self.assertIsNone(self.app.tasks.claim())
        self.app.tasks.update(submitted[1], "done")
        self.assertEqual(self.app.tasks.claim()["state"], "submitting")


class RateLimitedMuse(MuseService):
    def do_POST(self):
        if self.path != "/v1/images/tasks":
            return super().do_POST()
        if not self.authorized():
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        self.server.headers_seen.append(self.headers.get("Idempotency-Key"))
        self.send({"error": "queue busy"}, self.server.test_status)


@contextmanager
def rejecting_muse():
    with ThreadingHTTPServer(("127.0.0.1", 0), RateLimitedMuse) as service:
        service.headers_seen = []
        thread = Thread(target=service.serve_forever)
        thread.start()
        try:
            yield service
        finally:
            service.shutdown()
            thread.join()


class RateLimitTests(unittest.TestCase):
    def test_only_muse_429_retries_same_attempt_with_delay_and_cap(self):
        with TemporaryDirectory() as directory, rejecting_muse() as service:
            app = Application(directory, credentials=Credentials())
            node = app.catalog.save_muse({
                "label": "test", "endpoint": f"http://127.0.0.1:{service.server_port}",
                "key": "mock-muse-token",
            })
            request = {"model": "muse-image", "node": node, "prompts": ["test"]}
            service.test_status = 429
            app.tasks.submit(request)
            for _ in range(10):
                action = app.tasks.claim()
                self.assertIsNotNone(action)
                app.tasks.execute(action)
                attempt = app.tasks.attempt(action["id"])
                if attempt["state"] != "queued":
                    break
                self.assertIsNone(app.tasks.claim())
                with app.store.session() as db:
                    db.execute("UPDATE attempts SET next=0 WHERE id=?", (action["id"],))
            self.assertEqual(attempt["state"], "failed")
            self.assertEqual(len(service.headers_seen), 6)
            self.assertEqual(set(service.headers_seen), {attempt["id"]})
            self.assertEqual(len(app.tasks.history()), 1)

            service.test_status = 408
            app.tasks.submit(request)
            action = app.tasks.claim()
            app.tasks.execute(action)
            self.assertEqual(app.tasks.attempt(action["id"])["state"], "unknown")
            self.assertIsNone(app.tasks.claim())
