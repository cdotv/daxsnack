import json
import os
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.core.cache import caches
from django.test import Client, SimpleTestCase, override_settings

from core.views import LIVE_SNAPSHOT_MAX_BYTES

TEST_CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "live-snapshot-default",
    },
    "ratelimit": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "live-snapshot-rate-limits",
    },
}


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    CACHES=TEST_CACHES,
    RATELIMIT_USE_CACHE="ratelimit",
    SECURE_SSL_REDIRECT=False,
)
class TestLiveSnapshotEndpoints(SimpleTestCase):
    def setUp(self):
        caches["ratelimit"].clear()
        self.client = Client()

    def test_snapshot_endpoints_return_immediate_json(self):
        redis_client = Mock()
        redis_client.get.side_effect = lambda key: {
            "bench:latest": json.dumps([{"key": "GOLD", "label": "gold", "pct": 2.5}]),
            "open:latest": json.dumps([{"epic": "GOLD", "bid": 2400.0, "ask": 2400.5}]),
        }[key]

        with patch("core.views.get_redis_client", return_value=redis_client):
            benchmarks = self.client.get(
                "/api/live/benchmarks/", REMOTE_ADDR="203.0.113.10"
            )
            open_trades = self.client.get(
                "/api/live/open-trades/", REMOTE_ADDR="203.0.113.10"
            )

        self.assertEqual(benchmarks.status_code, 200)
        self.assertEqual(
            benchmarks.json(), [{"key": "GOLD", "label": "gold", "pct": 2.5}]
        )
        self.assertFalse(benchmarks.streaming)
        self.assertEqual(open_trades.status_code, 200)
        self.assertEqual(open_trades.json()[0]["epic"], "GOLD")
        self.assertFalse(open_trades.streaming)
        self.assertEqual(
            open_trades["Cache-Control"],
            "public, max-age=2, stale-while-revalidate=3",
        )

    def test_missing_snapshot_is_an_empty_list(self):
        redis_client = Mock()
        redis_client.get.return_value = None
        with patch("core.views.get_redis_client", return_value=redis_client):
            response = self.client.get(
                "/api/live/open-trades/", REMOTE_ADDR="203.0.113.11"
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_invalid_and_oversized_snapshots_are_rejected(self):
        redis_client = Mock()
        with patch("core.views.get_redis_client", return_value=redis_client):
            redis_client.get.return_value = "{"
            invalid = self.client.get(
                "/api/live/open-trades/", REMOTE_ADDR="203.0.113.12"
            )
            redis_client.get.return_value = "x" * (LIVE_SNAPSHOT_MAX_BYTES + 1)
            oversized = self.client.get(
                "/api/live/open-trades/", REMOTE_ADDR="203.0.113.12"
            )

        self.assertEqual(invalid.status_code, 502)
        self.assertEqual(oversized.status_code, 502)

    def test_redis_failure_is_bounded(self):
        with patch(
            "core.views.get_redis_client",
            side_effect=ConnectionError("redis unavailable"),
        ):
            response = self.client.get(
                "/api/live/benchmarks/", REMOTE_ADDR="203.0.113.13"
            )
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.streaming)

    def test_snapshot_endpoint_rejects_queries_and_non_get_methods(self):
        query = self.client.get(
            "/api/live/benchmarks/?watch=1", REMOTE_ADDR="203.0.113.14"
        )
        post = self.client.post("/api/live/benchmarks/", REMOTE_ADDR="203.0.113.14")
        self.assertEqual(query.status_code, 400)
        self.assertEqual(post.status_code, 405)

    def test_shared_ip_limit_covers_both_snapshot_endpoints(self):
        redis_client = Mock()
        redis_client.get.return_value = "[]"
        ip = "203.0.113.15"
        with patch("core.views.get_redis_client", return_value=redis_client):
            for _ in range(119):
                response = self.client.get("/api/live/benchmarks/", REMOTE_ADDR=ip)
                self.assertEqual(response.status_code, 200)
            final_allowed = self.client.get("/api/live/open-trades/", REMOTE_ADDR=ip)
            limited = self.client.get("/api/live/open-trades/", REMOTE_ADDR=ip)

        self.assertEqual(final_allowed.status_code, 200)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited["Retry-After"], "60")

    def test_legacy_sse_urls_stop_eventsource_reconnects(self):
        for url in ("/sse/benchmarks/", "/sse/open-trades/"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 204)
            self.assertFalse(response.streaming)

    def test_frontend_uses_bounded_polling_instead_of_eventsource(self):
        source = (Path(settings.BASE_DIR) / "static" / "js" / "app_main.js").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("EventSource", source)
        self.assertIn("startSnapshotPolling", source)
        self.assertIn("document.hidden", source)
        self.assertIn("state.inFlight", source)
        self.assertIn("new AbortController()", source)
        self.assertIn("benchmarkSnapshotUrl, 15000", source)
        self.assertIn("openTradesSnapshotUrl, 5000", source)

    def test_views_contain_no_streaming_response_or_sse_loop(self):
        source = (Path(settings.BASE_DIR) / "core" / "views.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("StreamingHttpResponse", source)
        self.assertNotIn("SSE_MAX_SECONDS", source)
