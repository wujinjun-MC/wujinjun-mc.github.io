"""End-to-end tests for backend/visits/server.py."""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config import Config  # noqa: E402
from server import create_server  # noqa: E402
from store import VisitsStore  # noqa: E402

ALLOWED = "https://site.example"
OTHER = "https://other.example"
SALT = b"test-salt-0123456789abcdef"


def header(headers, name):
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


class ServerTestCase(unittest.TestCase):
    trust_proxy = False

    def setUp(self):
        logging.getLogger("visits.server").setLevel(logging.CRITICAL)
        self.temp_dir = tempfile.TemporaryDirectory()
        data_dir = Path(self.temp_dir.name)
        self.config = Config(
            bind="127.0.0.1",
            port=0,
            data_dir=data_dir,
            salt_file=data_dir / "salt",
            allowed_origins=frozenset({ALLOWED, OTHER}),
            trust_proxy=self.trust_proxy,
            retention_days=90,
            max_unique_hashes=1000,
        )
        self.store = VisitsStore(data_dir, SALT)
        self.server = create_server(self.config, self.store)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self.store.close()
        self.temp_dir.cleanup()

    # ----------------------------------------------------------------- helpers

    def request(self, method, path, origin=ALLOWED, headers=None, body=None):
        url = "http://127.0.0.1:{}{}".format(self.port, path)
        request = urllib.request.Request(url, data=body, method=method)
        if origin is not None:
            request.add_header("Origin", origin)
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, dict(exc.headers), exc.read()
            finally:
                exc.close()

    def json_body(self, body):
        return json.loads(body.decode("utf-8"))

    # -------------------------------------------------------------------- CORS

    def test_stats_sets_exact_cors_headers(self):
        status, headers, body = self.request("GET", "/api/stats")
        self.assertEqual(status, 200)
        self.assertEqual(header(headers, "Access-Control-Allow-Origin"), ALLOWED)
        self.assertEqual(header(headers, "Vary"), "Origin")
        self.assertEqual(header(headers, "Cache-Control"), "no-store")
        self.assertIsNone(header(headers, "Set-Cookie"))
        self.assertIn("application/json", header(headers, "Content-Type"))
        payload = self.json_body(body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["totals"], {"views": 0, "visitors": 0})

    def test_cors_echoes_the_raw_origin(self):
        status, headers, _ = self.request(
            "GET", "/api/stats", origin="https://site.example:443"
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            header(headers, "Access-Control-Allow-Origin"),
            "https://site.example:443",
        )

    def test_unknown_origin_is_rejected_without_cors(self):
        status, headers, body = self.request(
            "GET", "/api/stats", origin="https://evil.example"
        )
        self.assertEqual(status, 403)
        self.assertIsNone(header(headers, "Access-Control-Allow-Origin"))
        self.assertEqual(self.json_body(body)["error"], "origin_not_allowed")

    def test_missing_origin_is_rejected(self):
        status, _, _ = self.request("GET", "/api/stats", origin=None)
        self.assertEqual(status, 403)

    def test_referer_fallback_selects_the_site(self):
        status, _, body = self.request(
            "GET",
            "/api/stats",
            origin=None,
            headers={"Referer": ALLOWED + "/some/page?x=1"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["origin"], ALLOWED)

    def test_options_preflight(self):
        status, headers, body = self.request("OPTIONS", "/api/hit")
        self.assertEqual(status, 204)
        self.assertEqual(body, b"")
        self.assertEqual(header(headers, "Access-Control-Allow-Origin"), ALLOWED)
        self.assertIn("POST", header(headers, "Access-Control-Allow-Methods"))
        self.assertEqual(header(headers, "Access-Control-Max-Age"), "600")

    def test_options_rejects_unknown_origin(self):
        status, headers, _ = self.request(
            "OPTIONS", "/api/hit", origin="https://evil.example"
        )
        self.assertEqual(status, 403)
        self.assertIsNone(header(headers, "Access-Control-Allow-Origin"))

    # ------------------------------------------------------------------ routes

    def test_hit_returns_updated_snapshot(self):
        status, headers, body = self.request("POST", "/api/hit")
        self.assertEqual(status, 200)
        self.assertEqual(header(headers, "Access-Control-Allow-Origin"), ALLOWED)
        payload = self.json_body(body)
        self.assertEqual(payload["totals"], {"views": 1, "visitors": 1})

        status, _, body = self.request("POST", "/api/hit")
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["totals"], {"views": 2, "visitors": 1})

        status, _, body = self.request("GET", "/api/stats")
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["totals"], {"views": 2, "visitors": 1})

    def test_method_not_allowed(self):
        status, headers, body = self.request("GET", "/api/hit")
        self.assertEqual(status, 405)
        self.assertEqual(header(headers, "Allow"), "POST")
        self.assertEqual(self.json_body(body)["error"], "method_not_allowed")

        status, headers, _ = self.request("POST", "/api/stats")
        self.assertEqual(status, 405)
        self.assertEqual(header(headers, "Allow"), "GET")

    def test_unknown_path_is_404(self):
        status, _, body = self.request("GET", "/api/unknown")
        self.assertEqual(status, 404)
        self.assertEqual(self.json_body(body)["error"], "not_found")

    def test_unimplemented_method_is_405(self):
        status, headers, _ = self.request("PUT", "/api/stats")
        self.assertEqual(status, 405)
        self.assertIn("GET", header(headers, "Allow"))

    def test_healthz_does_not_require_an_origin(self):
        status, _, body = self.request("GET", "/healthz", origin=None)
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body), {"ok": True, "schemaVersion": 1})

    def test_oversized_body_is_rejected(self):
        status, _, body = self.request("POST", "/api/hit", body=b"x" * 2048)
        self.assertEqual(status, 413)
        self.assertEqual(self.json_body(body)["error"], "payload_too_large")

    # -------------------------------------------------------------- proxy IPs

    def test_proxy_header_is_ignored_when_untrusted(self):
        if self.trust_proxy:
            self.skipTest("untrusted proxy behavior is covered by the base test case")
        headers = {"X-Real-IP": "198.51.100.1", "User-Agent": "Browser/1.0"}
        self.request("POST", "/api/hit", headers=headers)
        headers = {"X-Real-IP": "198.51.100.2", "User-Agent": "Browser/1.0"}
        status, _, body = self.request("POST", "/api/hit", headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["totals"]["visitors"], 1)


class TrustedProxyServerTests(ServerTestCase):
    trust_proxy = True

    def test_x_real_ip_creates_distinct_visitors(self):
        headers = {"X-Real-IP": "198.51.100.1", "User-Agent": "Browser/1.0"}
        self.request("POST", "/api/hit", headers=headers)
        headers = {"X-Real-IP": "198.51.100.2", "User-Agent": "Browser/1.0"}
        status, _, body = self.request("POST", "/api/hit", headers=headers)
        self.assertEqual(status, 200)
        self.assertEqual(self.json_body(body)["totals"]["visitors"], 2)


if __name__ == "__main__":
    unittest.main()
