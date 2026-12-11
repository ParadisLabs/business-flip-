import contextlib
import io
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import flip_broker as fb


class HubWebhookUrlTests(unittest.TestCase):
    def test_base_url_resolves_to_ingest(self):
        self.assertEqual(
            fb.hub_ingest_url("https://opshub.example.workers.dev"),
            "https://opshub.example.workers.dev/ingest",
        )

    def test_ingest_url_is_not_doubled(self):
        self.assertEqual(
            fb.hub_ingest_url("https://opshub.example.workers.dev/ingest/"),
            "https://opshub.example.workers.dev/ingest",
        )

    def test_dashboard_subpath_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Worker base URL"):
            fb.hub_ingest_url("https://opshub.example.workers.dev/dashboard")


class HubWebhookDiagnosticsTests(unittest.TestCase):
    def test_signed_healthcheck_sends_the_non_mutating_probe_event(self):
        secret = "test-shared-secret"
        captured = {}

        class Response:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *args):
                return False

        def fake_urlopen(request, timeout=15):
            captured["url"] = request.full_url
            captured["body"] = request.data.decode("utf-8")
            captured["headers"] = dict(request.header_items())
            return Response()

        with patch.dict(os.environ, {
            "HUB_URL": "https://opshub.example.workers.dev",
            "HUB_WEBHOOK_SECRET": secret,
        }), patch("urllib.request.urlopen", side_effect=fake_urlopen):
            result = fb.hub_emit("system.healthcheck", "webhook", {})

        self.assertTrue(result)
        self.assertEqual(captured["url"], "https://opshub.example.workers.dev/ingest")
        import json
        body = json.loads(captured["body"])
        self.assertEqual(body["type"], "system.healthcheck")
        self.assertEqual(body["source"], "flip")
        self.assertEqual(body["event_id"], "flip-webhook-healthcheck")
        headers = {key.lower(): value for key, value in captured["headers"].items()}
        expected = "sha256=" + __import__("hmac").new(secret.encode(), captured["body"].encode(), __import__("hashlib").sha256).hexdigest()
        self.assertEqual(headers["x-hub-signature-256"], expected)
        self.assertEqual(
            headers["user-agent"],
            "ParadisLabs-BusinessFlip/1.0 (+https://github.com/ParadisLabs/business-flip-)",
        )

    def test_http_error_body_is_reported_without_secret_leak(self):
        secret = "test-shared-secret"
        captured = {}
        error = HTTPError(
            "https://opshub.example.workers.dev/ingest",
            403,
            "Forbidden",
            hdrs=None,
            fp=io.BytesIO(b"Cloudflare Access denied"),
        )

        def fake_urlopen(request, timeout=15):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.header_items())
            raise error

        output = io.StringIO()
        with patch.dict(os.environ, {
            "HUB_URL": "https://opshub.example.workers.dev/ingest",
            "HUB_WEBHOOK_SECRET": secret,
        }), patch("urllib.request.urlopen", side_effect=fake_urlopen), contextlib.redirect_stdout(output):
            result = fb.hub_emit("flip.search_completed", "search-1", {"status": "completed"})

        self.assertFalse(result)
        self.assertEqual(captured["url"], "https://opshub.example.workers.dev/ingest")
        self.assertIn("x-hub-signature-256", {key.lower() for key in captured["headers"]})
        self.assertIn("HTTP 403", output.getvalue())
        self.assertIn("Cloudflare Access denied", output.getvalue())
        self.assertNotIn(secret, output.getvalue())


if __name__ == "__main__":
    unittest.main()
