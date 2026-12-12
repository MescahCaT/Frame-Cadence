import unittest
from unittest.mock import Mock

from frame_cadence.muse import MuseProvider
from frame_cadence.provider import ProviderError


class MuseErrorTests(unittest.TestCase):
    def test_failed_task_keeps_upstream_cause_bounded_and_terminal(self):
        provider = MuseProvider({})
        error = "Chromium 启动失败: " + "x" * 1000
        provider.request = Mock(return_value={"status": "failed", "error": error})
        with self.assertRaises(ProviderError) as caught:
            provider.poll({"node": {}, "kind": "image"}, {"request_id": "fixture"})
        self.assertEqual(str(caught.exception), error[:800])
        self.assertTrue(caught.exception.terminal)

    def test_missing_or_nontext_error_uses_existing_fallback(self):
        provider = MuseProvider({})
        for error in (None, {}, " "):
            provider.request = Mock(return_value={"status": "cancelled", "error": error})
            with self.subTest(error=error), self.assertRaises(ProviderError) as caught:
                provider.poll({"node": {}, "kind": "video"}, {"request_id": "fixture"})
            self.assertEqual(str(caught.exception), "Muse 任务失败或已取消")


if __name__ == "__main__":
    unittest.main()
