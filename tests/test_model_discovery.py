from copy import deepcopy
import unittest
from unittest.mock import patch

from frame_cadence.model_discovery import normalize_models
from frame_cadence.new_providers import AnthropicProvider, OpenAIChatProvider
from frame_cadence.provider import ProviderError
import test_suppliers


class ModelListTests(unittest.TestCase):
    def test_model_ids_are_validated_deduplicated_and_sorted(self):
        rows = [{"id": "z-model", "display_name": "Z Model"}, {"id": "vendor/a", "name": "A Model"},
                {"id": "z-model", "name": "Duplicate"}, {"id": "bad model"}, {"id": "../bad"},
                {"id": ""}, {"id": None}, "model", {}]
        self.assertEqual(normalize_models({"data": rows}, "openai_chat"), [
            {"id": "vendor/a", "name": "A Model", "price": None},
            {"id": "z-model", "name": "Z Model", "price": None},
        ])

    def test_empty_list_is_valid_but_malformed_payload_is_an_error(self):
        self.assertEqual(normalize_models({"data": []}, "openai_chat"), [])
        for payload in (None, [], {}, {"data": {}}, {"data": "models"}):
            with self.subTest(payload=payload), self.assertRaises(ProviderError):
                normalize_models(payload, "openai_chat")

    def test_only_explicit_supported_prices_are_imported(self):
        prices = [None, {"input": "1", "output": "2"},
                  {"amount": "0.03", "unit": "request", "currency": "USD"},
                  {"amount": "1", "unit": "million_tokens", "currency": "USD"},
                  {"amount": "-1", "unit": "image", "currency": "USD"},
                  {"amount": "NaN", "unit": "image", "currency": "USD"},
                  {"amount": "1", "unit": "image"}]
        rows = [{"id": f"model-{index}", "price": price} for index, price in enumerate(prices)]
        result = normalize_models({"data": rows}, "openai_chat")
        self.assertEqual(result[2]["price"], prices[2])
        self.assertTrue(all(model["price"] is None for index, model in enumerate(result) if index != 2))


class ModelDiscoveryTests(unittest.TestCase):
    setUp = test_suppliers.SupplierTests.setUp
    connection = staticmethod(test_suppliers.SupplierTests.connection)
    supplier = test_suppliers.SupplierTests.supplier

    def test_unsaved_credentials_fetch_models_without_saving(self):
        before = deepcopy(self.app.catalog.state())
        with patch.object(OpenAIChatProvider, "request", return_value={"data": [{"id": "gpt-fixture"}]}) as request:
            result = self.app.catalog.discover_models({
                "provider": "openai_chat", "endpoint": "https://vendor.example.test/v1", "key": "draft-secret",
            })
        self.assertEqual(result, {"models": [{"id": "gpt-fixture", "name": "gpt-fixture", "price": None}]})
        self.assertEqual(request.call_args.args[0]["endpoint"], "https://vendor.example.test/v1")
        self.assertEqual(request.call_args.args[1], "/models")
        self.assertEqual(self.app.catalog.state(), before)
        self.assertEqual(self.credentials, {})

    def test_saved_credentials_can_only_be_reused_at_the_saved_origin(self):
        connection = self.connection()
        connection["endpoint"] = "https://vendor.example.test/v1"
        identity = self.app.catalog.save_supplier(self.supplier(connections=[connection]))
        data = {"id": identity, "provider": "openai_chat", "endpoint": "https://vendor.example.test/another"}
        with patch.object(OpenAIChatProvider, "request", return_value={"data": []}) as request:
            self.assertEqual(self.app.catalog.discover_models(data), {"models": []})
            request.assert_called_once()
            request.reset_mock()
            for endpoint in ("https://other.example.test/v1", "https://vendor.example.test:8443/v1"):
                with self.subTest(endpoint=endpoint), self.assertRaises(ValueError):
                    self.app.catalog.discover_models(data | {"endpoint": endpoint})
            request.assert_not_called()
            self.app.catalog.discover_models(data | {"endpoint": "https://other.example.test/v1", "key": "new-secret"})
            request.assert_called_once()
        self.assertEqual(self.credentials[identity], "shared-fixture-secret")

    def test_missing_key_unknown_supplier_and_unsupported_protocol_are_rejected(self):
        for data in (
            {"provider": "openai_chat", "endpoint": "https://vendor.example.test/v1"},
            {"provider": "openai_chat", "endpoint": "https://vendor.example.test/v1", "id": "missing"},
            {"provider": "runway", "endpoint": "https://vendor.example.test/v1", "key": "fixture"},
        ):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.app.catalog.discover_models(data)

    def test_protocol_specific_model_paths_use_existing_adapters(self):
        for provider, endpoint, expected, adapter in (
            ("muse", "http://127.0.0.1:18610/admin", "http://127.0.0.1:18610/v1", OpenAIChatProvider),
            ("anthropic", "https://api.anthropic.com/v1", "https://api.anthropic.com/v1", AnthropicProvider),
            ("openai_images", "https://vendor.example.test/v1", "https://vendor.example.test/v1", OpenAIChatProvider),
        ):
            with self.subTest(provider=provider), patch.object(adapter, "request", return_value={"data": []}) as request:
                self.app.catalog.discover_models({"provider": provider, "endpoint": endpoint, "key": "fixture"})
                self.assertEqual(request.call_args.args[0]["endpoint"], expected)
                self.assertEqual(request.call_args.args[1], "/models")


if __name__ == "__main__":
    unittest.main()
