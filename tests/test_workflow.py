from collections import Counter
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from frame_cadence.app import Application
from frame_cadence.provider import FalProvider, ProviderError


class Credentials(dict):
    def set(self, identity, key):
        self[identity] = key


class FakeProvider:
    def __init__(self):
        self.submissions = Counter()
        self.failures = {"reject": ProviderError("rejected"), "timeout": ProviderError("timeout", uncertain=True)}
        self.balance_error = False

    def submit(self, snapshot):
        prompt = snapshot["params"]["prompt"]
        self.submissions[prompt] += 1
        if prompt in self.failures:
            raise self.failures[prompt]
        return {"request_id": prompt}

    def poll(self, snapshot, remote):
        extension = {"image": "png", "video": "mp4"}[snapshot["kind"]]
        return [f"https://media.example/{remote['request_id']}.{extension}"]

    def cost(self, snapshot, remote, created):
        return {"amount": "0.12", "currency": "USD"}

    def balance(self, node):
        if self.balance_error:
            raise ProviderError("offline")
        return {"amount": "2.50", "currency": "USD"}

    def price(self, node, endpoint):
        return None


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.credentials = Credentials()
        self.provider = FakeProvider()
        self.fail_download = False
        self.open_app()
        self.first_account, self.first_node = self.add_node("first")
        self.second_account, self.second_node = self.add_node("second")
        self.app.catalog.save_settings({
            "directory": str(self.directory / "outputs"), "filename": "{model}-{task}-{index}", "workers": 2,
        })

    def open_app(self):
        self.app = Application(
            self.directory, credentials=self.credentials, provider=self.provider, download=self.download,
        )

    def add_node(self, label):
        account = self.app.catalog.save_account({"label": label, "key": f"test-secret-{label}"})
        node = self.app.catalog.save_node({
            "account_id": account, "label": label,
            "bindings": {"flux": "fal-ai/flux/schnell", "h3": "minimax/h3-max/text-to-video"},
        })
        return account, node

    def download(self, identity, snapshot, urls):
        if self.fail_download:
            raise OSError("offline")
        directory = Path(snapshot["directory"])
        directory.mkdir(exist_ok=True)
        suffix = Path(urls[0]).suffix
        target = directory / (identity + suffix)
        target.write_bytes(suffix.encode())
        return [str(target)]

    def submit(self, model, node, *prompts):
        return self.app.tasks.submit({"model": model, "node": node, "prompts": list(prompts), "params": {}})

    def drain(self):
        for _ in range(20):
            item = self.app.tasks.claim()
            if item is None:
                return
            self.app.tasks.execute(item)
        self.fail("queue did not drain")

    def test_batch_partial_success_and_same_model_on_two_nodes(self):
        batch = self.submit("flux", self.first_node, "image", "reject")
        self.submit("flux", self.second_node, "second-node")
        self.submit("h3", self.second_node, "video")
        self.drain()

        history = self.app.tasks.history()
        rows = {row["snapshot"]["params"]["prompt"]: row for row in history}
        self.assertEqual({row["state"] for row in history if row["batch_id"] == batch}, {"done", "failed"})
        self.assertEqual(rows["image"]["snapshot"]["node"]["account_id"], self.first_account)
        self.assertEqual(rows["second-node"]["snapshot"]["node"]["account_id"], self.second_account)
        self.assertEqual(Path(rows["image"]["outputs"][0]).read_bytes(), b".png")
        self.assertEqual(Path(rows["video"]["outputs"][0]).read_bytes(), b".mp4")
        self.assertEqual(rows["video"]["snapshot"]["estimate"], {"amount": "0.40", "currency": "USD"})
        self.assertEqual(rows["video"]["actual"], {"amount": "0.12", "currency": "USD"})
        self.assertNotIn("test-secret-", json.dumps(history))

        failed = rows["reject"]["id"]
        del self.provider.failures["reject"]
        retried = self.app.tasks.retry(failed)
        self.drain()
        self.assertEqual(self.app.tasks.attempt(failed)["state"], "failed")
        self.assertEqual(self.app.tasks.attempt(retried)["previous"], failed)
        self.assertEqual(self.app.tasks.attempt(retried)["state"], "done")
        self.assertEqual(self.provider.submissions["image"], 1)

    def test_timeout_and_interrupted_submit_do_not_resend(self):
        self.submit("flux", self.first_node, "timeout", "interrupted")
        self.app.tasks.execute(self.app.tasks.claim())
        interrupted = self.app.tasks.claim()
        self.assertEqual(interrupted["state"], "submitting")
        self.open_app()
        self.app.tasks.recover()
        self.assertIsNone(self.app.tasks.claim())
        for row in self.app.tasks.history():
            self.assertEqual(row["state"], "unknown")
            with self.assertRaises(ValueError):
                self.app.tasks.retry(row["id"])
        self.assertEqual(self.provider.submissions, {"timeout": 1})

    def test_poll_recovery_and_download_retry_keep_remote_identity(self):
        self.submit("h3", self.first_node, "video")
        self.app.tasks.execute(self.app.tasks.claim())
        polling = self.app.tasks.claim()
        self.assertEqual(polling["state"], "polling")
        self.open_app()
        self.app.tasks.recover()
        self.fail_download = True
        self.drain()
        row = self.app.tasks.attempt(polling["id"])
        self.assertEqual(row["state"], "download_failed")
        self.assertEqual(row["remote"]["request_id"], "video")

        self.fail_download = False
        self.app.tasks.action(row["id"], "download")
        self.drain()
        row = self.app.tasks.attempt(row["id"])
        self.assertEqual(row["state"], "done")
        self.assertTrue(Path(row["outputs"][0]).is_file())
        self.assertEqual(self.provider.submissions, {"video": 1})

    def test_balance_is_account_scoped_and_preserved_on_refresh_error(self):
        sibling = self.app.catalog.save_node({
            "account_id": self.first_account, "label": "sibling", "bindings": {"flux": "fal-ai/flux/schnell"},
        })
        refreshed = self.app.catalog.refresh_balance(self.first_node)
        self.assertEqual(refreshed["balance"]["amount"], "2.50")
        self.assertEqual(self.app.catalog.node(sibling)["balance"], refreshed["balance"])
        self.assertIsNone(self.app.catalog.node(self.second_node)["balance"])
        self.provider.balance_error = True
        stale = self.app.catalog.refresh_balance(sibling)
        self.assertEqual(stale["balance"], refreshed["balance"])
        self.assertEqual(stale["balance_at"], refreshed["balance_at"])
        self.assertTrue(stale["balance_error"])


    def test_video_batch_shares_duration_ratio_and_estimate(self):
        request = {
            "model": "h3", "node": self.first_node, "prompts": ["first", "second"],
            "params": {"duration": 12, "aspect_ratio": "9:16"},
        }
        quote = self.app.tasks.estimate(request | {"count": len(request["prompts"])})
        self.assertEqual(quote["total"], {"amount": "1.92", "currency": "USD"})

        batch = self.app.tasks.submit(request)
        snapshots = [row["snapshot"] for row in self.app.tasks.history() if row["batch_id"] == batch]
        self.assertCountEqual([item["params"]["prompt"] for item in snapshots], request["prompts"])
        for item in snapshots:
            self.assertEqual(item["params"]["duration"], 12)
            self.assertEqual(item["params"]["aspect_ratio"], "9:16")
            self.assertEqual(item["estimate"], {"amount": "0.96", "currency": "USD"})

    def test_submit_with_same_request_id_preserves_one_batch(self):
        request_id = uuid4()
        request = {
            "model": "flux", "node": self.first_node, "prompts": ["first", "second"],
            "request_id": request_id.hex,
        }
        original = self.app.tasks.submit(request)
        self.open_app()
        duplicate = self.app.tasks.submit(request | {"request_id": str(request_id)})
        self.assertEqual(original, duplicate)
        self.drain()
        self.assertEqual({row["batch_id"] for row in self.app.tasks.history()}, {original})
        self.assertEqual(self.provider.submissions, {"first": 1, "second": 1})
        self.assertEqual(len(self.app.tasks.history()), 2)

    def test_flux_official_mp_rounding_and_custom_node_rate(self):
        request = {"model": "flux", "node": self.first_node}
        self.assertEqual(self.app.tasks.estimate(request)["total"]["amount"], "0.003")
        params = {"image_size": "square_hd", "num_images": 2}
        self.assertEqual(self.app.tasks.estimate(request | {"params": params})["total"]["amount"], "0.012")
        custom = self.app.catalog.save_node({
            "account_id": self.second_account, "label": "custom", "endpoint": "https://queue.example",
            "bindings": {"flux": {"endpoint": "fal-ai/flux/schnell",
                                  "price": {"amount": "0.003", "unit": "megapixel", "currency": "USD"}}},
        })
        custom_quote = self.app.tasks.estimate(request | {"node": custom, "params": params})
        self.assertEqual(custom_quote["total"], {"amount": "0.006291456", "currency": "USD"})

class FalContractTests(unittest.TestCase):
    def test_queue_and_results_for_both_models(self):
        queue = "https://queue.fal.run"
        cases = [
            ("image", "fal-ai/flux/schnell", {"images": [{"url": "https://media.example/image.png"}]}),
            ("video", "minimax/h3-max/text-to-video", {"video": {"url": "https://media.example/video.mp4"}}),
        ]
        for kind, endpoint, data in cases:
            with self.subTest(kind=kind):
                response_url = f"{queue}/{endpoint}/requests/remote"
                remote = {"request_id": "remote", "status_url": response_url + "/status",
                          "response_url": response_url}
                provider = FalProvider(Credentials())
                request = Mock(side_effect=[remote, {"status": "IN_QUEUE"}, {"status": "COMPLETED"}, data])
                snapshot = {"node": {"account_id": "test", "endpoint": queue}, "endpoint": endpoint,
                            "params": {"prompt": "test"}, "kind": kind}
                with patch.object(provider, "request", request):
                    self.assertEqual(provider.submit(snapshot), remote)
                    self.assertIsNone(provider.poll(snapshot, remote))
                    self.assertEqual(len(provider.poll(snapshot, remote)), 1)
                self.assertEqual(request.call_args_list[0].args, ("test", f"{queue}/{endpoint}", {"prompt": "test"}))
                self.assertEqual(request.call_args_list[-1].args, ("test", response_url))
