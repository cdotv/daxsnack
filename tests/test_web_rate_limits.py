import json
import os
import unittest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.core.cache import caches
from django.test import Client, RequestFactory, SimpleTestCase, override_settings

from config import settings as project_settings
from core.ratelimit import get_client_ip
from core.views import _ratelimit_key_email, ratelimit

TEST_CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "web-rate-limit-default",
    },
    "ratelimit": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "web-rate-limit-counters",
    },
}


class TestRateLimitConfiguration(SimpleTestCase):
    def test_production_ratelimit_cache_is_shared_redis(self):
        self.assertEqual(project_settings.RATELIMIT_USE_CACHE, "ratelimit")
        self.assertEqual(
            project_settings.CACHES["ratelimit"]["BACKEND"],
            "django.core.cache.backends.redis.RedisCache",
        )
        self.assertFalse(project_settings.RATELIMIT_FAIL_OPEN)


@override_settings(
    ALLOWED_HOSTS=["testserver"],
    CACHES=TEST_CACHES,
    RATELIMIT_USE_CACHE="ratelimit",
    SECURE_SSL_REDIRECT=False,
)
class TestWebRateLimits(SimpleTestCase):
    def setUp(self):
        caches["ratelimit"].clear()
        self.client = Client()

    def test_django_ratelimit_v4_decorator_is_active(self):
        self.assertEqual(ratelimit.__module__, "django_ratelimit.decorators")

    def test_contact_returns_429_after_ip_burst_limit(self):
        for _ in range(5):
            response = self.client.post(
                "/contact/",
                data=json.dumps({}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.10",
            )
            self.assertEqual(response.status_code, 400)

        limited = self.client.post(
            "/contact/",
            data=json.dumps({}),
            content_type="application/json",
            REMOTE_ADDR="203.0.113.10",
        )
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited["Retry-After"], "60")

    def test_subscribe_returns_429_after_ip_burst_limit(self):
        for attempt in range(5):
            response = self.client.post(
                "/subscribe/",
                data=json.dumps({"email": f"invalid-{attempt}"}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.20",
            )
            self.assertEqual(response.status_code, 400)

        limited = self.client.post(
            "/subscribe/",
            data=json.dumps({"email": "invalid-limited"}),
            content_type="application/json",
            REMOTE_ADDR="203.0.113.20",
        )
        self.assertEqual(limited.status_code, 429)

    def test_ip_buckets_are_independent(self):
        for attempt in range(5):
            self.client.post(
                "/subscribe/",
                data=json.dumps({"email": f"first-ip-{attempt}"}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.30",
            )

        other_ip = self.client.post(
            "/subscribe/",
            data=json.dumps({"email": "other-ip"}),
            content_type="application/json",
            REMOTE_ADDR="203.0.113.31",
        )
        self.assertEqual(other_ip.status_code, 400)

    def test_subscribe_email_hour_limit_is_enforced_across_ips(self):
        for attempt in range(3):
            response = self.client.post(
                "/subscribe/",
                data=json.dumps({"email": "same-invalid-email"}),
                content_type="application/json",
                REMOTE_ADDR=f"203.0.113.{40 + attempt}",
            )
            self.assertEqual(response.status_code, 400)

        limited = self.client.post(
            "/subscribe/",
            data=json.dumps({"email": "same-invalid-email"}),
            content_type="application/json",
            REMOTE_ADDR="203.0.113.43",
        )
        self.assertEqual(limited.status_code, 429)

    def test_contact_global_hour_limit_is_enforced(self):
        for attempt in range(100):
            response = self.client.post(
                "/contact/",
                data=json.dumps({"email": f"invalid-{attempt}"}),
                content_type="application/json",
                REMOTE_ADDR=f"198.51.{attempt // 250}.{(attempt % 250) + 1}",
            )
            self.assertEqual(response.status_code, 400)

        limited = self.client.post(
            "/contact/",
            data=json.dumps({"email": "invalid-global-limit"}),
            content_type="application/json",
            REMOTE_ADDR="198.51.100.200",
        )
        self.assertEqual(limited.status_code, 429)

    def test_client_ip_uses_rightmost_valid_forwarded_value(self):
        request = RequestFactory().get(
            "/",
            HTTP_X_FORWARDED_FOR="198.51.100.99, 203.0.113.44",
            REMOTE_ADDR="100.64.0.1",
        )
        self.assertEqual(get_client_ip(request), "203.0.113.44")

    def test_client_ip_falls_back_to_remote_addr(self):
        request = RequestFactory().get(
            "/",
            HTTP_X_FORWARDED_FOR="not-an-ip",
            REMOTE_ADDR="203.0.113.45",
        )
        self.assertEqual(get_client_ip(request), "203.0.113.45")

    def test_client_ip_uses_fail_safe_bucket_when_missing(self):
        request = RequestFactory().get("/", REMOTE_ADDR="")
        self.assertEqual(get_client_ip(request), "unknown")

    def test_missing_and_invalid_email_keys_are_stable(self):
        missing = RequestFactory().post(
            "/subscribe/",
            data=json.dumps({}),
            content_type="application/json",
        )
        invalid = RequestFactory().post(
            "/subscribe/",
            data="{",
            content_type="application/json",
        )
        self.assertEqual(_ratelimit_key_email("test", missing), "email:missing")
        self.assertEqual(_ratelimit_key_email("test", invalid), "email:invalid")


if __name__ == "__main__":
    unittest.main()
