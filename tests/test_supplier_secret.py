import json
from threading import Thread
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from frame_cadence.server import create_server
import test_suppliers


class SupplierSecretTests(unittest.TestCase):
    setUp = test_suppliers.SupplierTests.setUp
    connection = staticmethod(test_suppliers.SupplierTests.connection)
    supplier = test_suppliers.SupplierTests.supplier

    def test_secrets_are_read_on_demand_and_never_in_state(self):
        identity = self.app.catalog.save_supplier(self.supplier(billing_key="billing-fixture-secret"))
        before = json.dumps(self.app.catalog.state())
        self.assertEqual(self.app.catalog.supplier_secret({"id": identity, "field": "key"}),
                         {"key": "shared-fixture-secret"})
        self.assertEqual(self.app.catalog.supplier_secret({"id": identity, "field": "billing_key"}),
                         {"key": "billing-fixture-secret"})
        self.assertEqual(json.dumps(self.app.catalog.state()), before)
        self.assertNotIn("shared-fixture-secret", before)
        self.assertNotIn("billing-fixture-secret", before)

    def test_missing_optional_secret_returns_empty_but_invalid_identity_or_field_is_rejected(self):
        identity = self.app.catalog.save_supplier(self.supplier())
        self.assertEqual(self.app.catalog.supplier_secret({"id": identity, "field": "billing_key"}), {"key": ""})
        for data in ({}, {"id": "missing"}, {"id": identity, "field": "unknown"},
                     {"id": identity, "field": None}, {"id": []}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.app.catalog.supplier_secret(data)

    def test_http_secret_route_requires_local_origin_and_application_header(self):
        identity = self.app.catalog.save_supplier(self.supplier())
        server = create_server(self.app)
        worker = Thread(target=server.serve_forever)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        origin = f"http://127.0.0.1:{server.server_port}"
        body = json.dumps({"id": identity, "field": "key"}).encode()
        for headers in ({}, {"Origin": "https://other.example", "X-Cadence": "1"}, {"Origin": origin}):
            request = Request(origin + "/api/supplier-secret", data=body,
                              headers={"Content-Type": "application/json"} | headers)
            with self.subTest(headers=headers), self.assertRaises(HTTPError) as caught:
                urlopen(request)
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()
        request = Request(origin + "/api/supplier-secret", data=body, headers={
            "Content-Type": "application/json", "Origin": origin, "X-Cadence": "1",
        })
        with urlopen(request) as response:
            self.assertEqual(json.load(response), {"key": "shared-fixture-secret"})


if __name__ == "__main__":
    unittest.main()
