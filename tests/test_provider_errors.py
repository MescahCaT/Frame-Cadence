from http.client import IncompleteRead, RemoteDisconnected
from io import BytesIO
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError, URLError
from urllib.request import Request

from frame_cadence.provider import ProviderError, request_json


class ProviderErrorTests(unittest.TestCase):
    def test_transport_failure_categories_are_safe_and_uncertain(self):
        cases = [(TimeoutError("private transport detail"), "等待服务商响应超时"),
                 (URLError(TimeoutError()), "等待服务商响应超时"),
                 (URLError("private transport detail"), "无法连接服务商"),
                 (RemoteDisconnected("private transport detail"), "服务商连接提前关闭"),
                 (IncompleteRead(b"private bytes"), "服务商连接提前关闭")]
        for error, expected in cases:
            opener = Mock()
            opener.open.side_effect = error
            with self.subTest(error=type(error).__name__), self.assertRaises(ProviderError) as caught:
                request_json(opener, Request("https://fixture.example.test"))
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn("private", str(caught.exception))
            self.assertTrue(caught.exception.uncertain)

    def test_invalid_json_size_and_gateway_timeout_have_specific_messages(self):
        for body, limit, expected in ((b"<html>private body</html>", 100, "不是有效 JSON"),
                                      (b"x" * 11, 10, "大小限制")):
            opener = Mock()
            opener.open.return_value = BytesIO(body)
            with self.subTest(expected=expected), self.assertRaises(ProviderError) as caught:
                request_json(opener, Request("https://fixture.example.test"), max_bytes=limit)
            self.assertIn(expected, str(caught.exception))
            self.assertNotIn("private", str(caught.exception))
        opener = Mock()
        opener.open.side_effect = HTTPError("https://fixture.example.test", 504, "private reason", {}, None)
        with self.assertRaises(ProviderError) as caught:
            request_json(opener, Request("https://fixture.example.test"))
        self.assertIn("网关等待上游响应超时", str(caught.exception))
        self.assertEqual(caught.exception.status, 504)
        self.assertTrue(caught.exception.uncertain)


if __name__ == "__main__":
    unittest.main()
