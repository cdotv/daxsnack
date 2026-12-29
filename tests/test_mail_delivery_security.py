import os
import subprocess
import sys
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.test import SimpleTestCase, override_settings

from core.mail_delivery import build_multipart_message, build_subscriber_message
from core.subscription_tokens import read_subscription_token


@override_settings(
    DEFAULT_FROM_EMAIL="mail@example.com",
    SUBSCRIBER_LIST_ID="alerts <alerts.example.com>",
    EMAIL_FROM_NAME="daxsnack",
    SITE_URL="https://example.com",
)
class TestMailDeliverySecurity(SimpleTestCase):
    def test_confirmation_message_is_branded_multipart_and_domain_aligned(self):
        message = build_multipart_message(
            subject="Confirm subscription",
            text="Plain confirmation",
            html="<p>HTML confirmation</p>",
            to="recipient@example.com",
        )

        self.assertEqual(message.from_email, "daxsnack <mail@example.com>")
        self.assertEqual(message.body, "Plain confirmation")
        self.assertEqual(message.alternatives[0].content, "<p>HTML confirmation</p>")
        self.assertEqual(message.alternatives[0].mimetype, "text/html")
        self.assertTrue(message.extra_headers["Message-ID"].endswith("@example.com>"))

    def test_subscriber_message_has_rfc8058_headers_with_signed_token(self):
        subscription = SimpleNamespace(pk=42, email="recipient@example.com")
        message = build_subscriber_message(
            subject="Setup of the Day",
            text="Setup",
            html="<p>Setup</p>",
            subscription=subscription,
            site_url="https://example.com",
        )

        self.assertEqual(
            message.extra_headers["List-Unsubscribe-Post"],
            "List-Unsubscribe=One-Click",
        )
        self.assertIn("<alerts.example.com>", message.extra_headers["List-ID"])
        header_url = message.extra_headers["List-Unsubscribe"].strip("<>")
        parsed = urlparse(header_url)
        self.assertEqual(parsed.path, "/unsubscribe/one-click/")
        token = parse_qs(parsed.query)["t"][0]
        self.assertEqual(
            read_subscription_token(token, "unsubscribe"),
            {"subscription_id": subscription.pk},
        )

    def test_production_settings_require_tls_and_sender_alignment(self):
        base_env = os.environ.copy()
        base_env.update(
            {
                "DEBUG": "False",
                "EMAIL_BACKEND": "django.core.mail.backends.smtp.EmailBackend",
                "SECRET_KEY": os.urandom(40).hex(),
                "EMAIL_HOST_USER": "mail@example.com",
            }
        )

        no_tls = base_env | {
            "EMAIL_USE_TLS": "False",
            "DEFAULT_FROM_EMAIL": "mail@example.com",
        }
        tls_result = subprocess.run(
            [sys.executable, "-c", "import config.settings"],
            cwd=settings.BASE_DIR,
            env=no_tls,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(tls_result.returncode, 0)
        self.assertIn("Production SMTP must use STARTTLS", tls_result.stderr)

        misaligned = base_env | {
            "EMAIL_USE_TLS": "True",
            "DEFAULT_FROM_EMAIL": "other@example.com",
        }
        alignment_result = subprocess.run(
            [sys.executable, "-c", "import config.settings"],
            cwd=settings.BASE_DIR,
            env=misaligned,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(alignment_result.returncode, 0)
        self.assertIn("must match EMAIL_HOST_USER", alignment_result.stderr)
