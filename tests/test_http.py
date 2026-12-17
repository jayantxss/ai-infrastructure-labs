import json
import os
import threading
import unittest
from http.server import ThreadingHTTPServer
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from ledger.app import make_handler
from ledger.metrics import Metrics
from ledger.store import Ledger


class LedgerHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.previous_fault_setting = os.environ.get("ENABLE_FAULT_INJECTION")
        self.metrics = Metrics()
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(Ledger(os.path.join(self.temp_dir.name, "ledger.db")), self.metrics),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = "http://127.0.0.1:%d" % self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        if self.previous_fault_setting is None:
            os.environ.pop("ENABLE_FAULT_INJECTION", None)
        else:
            os.environ["ENABLE_FAULT_INJECTION"] = self.previous_fault_setting
        self.temp_dir.cleanup()

    def test_api_and_fault_injection_gate(self):
        account = self._request(
            "POST",
            "/api/accounts",
            {"account_id": "alice", "initial_balance_minor": 800},
        )
        self.assertEqual(account["balance_minor"], 800)
        self._request("POST", "/api/accounts", {"account_id": "bob"})
        payment = self._request(
            "POST",
            "/api/payments",
            {
                "idempotency_key": "http-test-1",
                "from_account": "alice",
                "to_account": "bob",
                "amount_minor": 300,
            },
        )
        self.assertEqual(payment["amount_minor"], 300)
        self.assertEqual(self._request("GET", "/api/accounts/alice", None)["balance_minor"], 500)

        with self.assertRaises(HTTPError) as raised:
            urlopen(self.base_url + "/debug/fail")
        self.assertEqual(raised.exception.code, 404)

        os.environ["ENABLE_FAULT_INJECTION"] = "true"
        with self.assertRaises(HTTPError) as raised:
            urlopen(self.base_url + "/debug/fail")
        self.assertEqual(raised.exception.code, 500)
        self.assertIn('status="500"', self._request("GET", "/metrics", None, raw=True))

    def _request(self, method, path, payload, raw=False):
        body = None if payload is None else json.dumps(payload).encode("utf-8")
        request = Request(
            self.base_url + path,
            data=body,
            headers={"Content-Type": "application/json"} if body else {},
            method=method,
        )
        with urlopen(request) as response:
            content = response.read().decode("utf-8")
        return content if raw else json.loads(content)


if __name__ == "__main__":
    unittest.main()
