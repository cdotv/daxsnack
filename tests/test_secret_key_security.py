import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.core import signing
from django.core.checks.security.base import check_secret_key
from django.test import SimpleTestCase


class TestSecretKeySecurity(SimpleTestCase):
    def _settings_import(self, secret_key):
        env = os.environ.copy()
        env["DEBUG"] = "False"
        env["SECRET_KEY"] = secret_key
        return subprocess.run(
            [sys.executable, "-c", "import config.settings"],
            cwd=settings.BASE_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_runtime_secret_key_passes_django_deployment_check(self):
        self.assertGreaterEqual(len(settings.SECRET_KEY), 50)
        self.assertGreaterEqual(len(set(settings.SECRET_KEY)), 5)
        self.assertFalse(settings.SECRET_KEY.startswith("django-insecure-"))
        self.assertEqual(check_secret_key(None), [])

    def test_django_signing_round_trip_uses_rotated_key(self):
        payload = {"purpose": "secret-key-rotation", "version": 1}
        signed = signing.dumps(payload, salt="tests.secret-key")
        self.assertEqual(signing.loads(signed, salt="tests.secret-key"), payload)

    def test_missing_secret_key_fails_production_startup(self):
        result = self._settings_import("")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SECRET_KEY must be set", result.stderr)

    def test_weak_secret_key_fails_production_startup(self):
        result = self._settings_import("weak-production-key")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            "Production SECRET_KEY must be at least 50 characters", result.stderr
        )

    def test_settings_contains_no_unsafe_secret_fallback(self):
        source = (Path(settings.BASE_DIR) / "config" / "settings.py").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("unsafe-secret-key", source)
        self.assertNotIn("config('SECRET_KEY', default=", source)
