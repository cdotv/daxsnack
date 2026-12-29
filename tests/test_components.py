import os
import re
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.devsettings")
os.environ.setdefault(
    "SECRET_KEY",
    "public-tests-only-synthetic-signing-key-with-many-unique-characters",
)  # pragma: allowlist secret

import django

django.setup()

from django.test import Client, SimpleTestCase

from core.capital_auth import get_trade_write_targets, live_new_trades_enabled
from core.file_security import apply_private_umask
from core.mail_delivery import build_multipart_message, build_subscriber_message
from core.privacy import subscriber_log_id
from core.setup_provider import _validate_payload, empty_home_payload
from core.subscription_tokens import (
    SubscriptionTokenError,
    make_subscription_token,
    read_subscription_token,
)

ROOT = Path(__file__).resolve().parents[1]


class PublicComponentTests(unittest.TestCase):
    def test_private_umask_is_applied(self):
        previous = apply_private_umask()
        try:
            current = os.umask(previous)
        finally:
            os.umask(previous)
        self.assertEqual(current, 0o077)

    def test_subscriber_identifier_does_not_expose_address(self):
        address = "subscriber@example.com"
        identifier = subscriber_log_id(address)
        self.assertNotIn(address, identifier)
        self.assertEqual(identifier, subscriber_log_id(address.upper()))

    def test_subscription_tokens_are_tamper_evident_and_purpose_bound(self):
        subscription = SimpleNamespace(pk=42)
        token = make_subscription_token(subscription, "confirm")
        self.assertEqual(
            read_subscription_token(token, "confirm"),
            {"subscription_id": 42},
        )
        with self.assertRaises(SubscriptionTokenError):
            read_subscription_token(token + "x", "confirm")
        with self.assertRaises(SubscriptionTokenError):
            read_subscription_token(token, "unsubscribe")

    def test_mail_is_multipart_and_supports_one_click_unsubscribe(self):
        message = build_multipart_message(
            subject="Confirmation",
            text="Plain text",
            html="<p>HTML</p>",
            to="recipient@example.com",
        )
        self.assertEqual(message.body, "Plain text")
        self.assertEqual(message.alternatives[0].mimetype, "text/html")

        subscriber_message = build_subscriber_message(
            subject="Notification",
            text="Plain text",
            html="<p>HTML</p>",
            subscription=SimpleNamespace(pk=42, email="recipient@example.com"),
            site_url="https://example.com",
        )
        self.assertEqual(
            subscriber_message.extra_headers["List-Unsubscribe-Post"],
            "List-Unsubscribe=One-Click",
        )


class PublicApplicationTests(SimpleTestCase):
    def test_homepage_runs_without_a_private_provider(self):
        with patch("core.views.Quote.objects.order_by") as quotes:
            quotes.return_value.first.return_value = None
            response = Client().get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "ds-data")
        self.assertNotContains(response, "Configure SITE_OWNER_ADDRESS")

    def test_provider_boundary_accepts_only_strict_documented_payloads(self):
        payload = _validate_payload(
            {
                "setup_payload": {
                    "best": {
                        "instrument": {"name": "Example Market"},
                        "strategy": "example_strategy",
                    }
                }
            }
        )
        self.assertEqual(payload["running_items"], [])
        with self.assertRaises(Exception):
            _validate_payload({"private_internal_state": True})
        with self.assertRaises(Exception):
            _validate_payload({"setup_payload": float("nan")})

    def test_empty_payload_contains_no_market_or_performance_values(self):
        payload = empty_home_payload()
        self.assertIsNone(payload["setup_payload"])
        self.assertIsNone(payload["account_total_delta_pct"])
        self.assertEqual(payload["running_items"], [])

    def test_live_broker_writes_are_opt_in(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ["CAPITAL_LIVE_ACCESS_ENABLED"] = "false"
            os.environ["CAPITAL_LIVE_NEW_TRADES_ENABLED"] = "false"
            self.assertFalse(live_new_trades_enabled())
            self.assertEqual(
                [target["name"] for target in get_trade_write_targets()], ["demo"]
            )

    def test_research_and_execution_present(self):
        from core.strategies import get_registry

        REGISTRY = get_registry()
        self.assertIn("Volume Second Entry", REGISTRY)
        self.assertGreaterEqual(len(REGISTRY), 8)
        for path in [
            "data/overrides_custom.json",
            "backtest_all.py",
            "tools/vse_optimize_and_update.py",
            "core/management/commands/execute_setup.py",
        ]:
            self.assertTrue((ROOT / path).is_file(), path)

    def test_live_auth_is_disabled_even_for_explicit_endpoints(self):
        from core import capital_auth as auth

        with (
            patch.object(auth, "config", side_effect=lambda key, default=None: default),
            patch.object(auth.requests, "post") as post,
        ):
            self.assertEqual(auth.get_api_base(), auth.DEMO_CAPITAL_BASE)
            for url in [auth.LIVE_CAPITAL_BASE, "https://example.org"]:
                with self.assertRaises(ValueError):
                    auth.get_token_headers_for_base(url)
            post.assert_not_called()

    def test_frontend_avoids_codeql_blocking_patterns(self):
        loader = (ROOT / "static" / "js" / "app.js").read_text(encoding="utf-8")
        frontend = (ROOT / "static" / "js" / "app_main.js").read_text(encoding="utf-8")
        template = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")

        self.assertNotIn("data-main-src", loader)
        self.assertNotIn("dsAppMainSrc", loader)
        self.assertIn("hasAttribute('data-main-minified')", loader)
        self.assertNotIn("data-main-minified", template)
        self.assertNotIn("'pie' + Math.random()", frontend)
        self.assertNotIn("document.cookie.match('(^|;)\\s*' + name", frontend)
        self.assertIn("document.cookie.split(';')", frontend)

    def test_all_local_static_references_resolve_to_exported_files(self):
        references = set()
        template_references = set()
        for template in (ROOT / "templates").glob("*.html"):
            template_references.update(
                re.findall(
                    r"{%\s*static\s+['\"]([^'\"]+)['\"]\s*%}",
                    template.read_text(encoding="utf-8"),
                )
            )
        references.update(template_references)
        for stylesheet in (ROOT / "static" / "css").glob("*.css"):
            references.update(
                re.findall(
                    r"url\(\s*['\"]?/static/([^'\")]+)",
                    stylesheet.read_text(encoding="utf-8"),
                )
            )
        for script in (ROOT / "static" / "js").glob("*.js"):
            references.update(
                re.findall(
                    r"['\"]/static/([^'\"]+)['\"]",
                    script.read_text(encoding="utf-8"),
                )
            )

        optional_generated = {"js/app_main.min.js"}
        self.assertTrue(optional_generated.isdisjoint(template_references))
        missing = sorted(
            reference
            for reference in references
            if reference not in optional_generated
            if not (ROOT / "static" / reference).is_file()
        )
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()


class PublicBrokerGuards(unittest.TestCase):
    def test_explicit_headers_do_not_bypass_live_access(self):
        from core import capital_auth as auth, broker_trade_service as svc

        with (
            patch.object(auth, "config", side_effect=lambda key, default=None: default),
            patch.object(svc.requests.sessions.Session, "request") as http,
        ):
            for operation, args in [
                (svc.submit_open_order, ({},)),
                (svc.submit_close_order, ({},)),
                (svc.submit_stop_update, ("example", 1.0)),
            ]:
                with self.assertRaises(ValueError):
                    operation(
                        auth.LIVE_CAPITAL_BASE,
                        *args,
                        headers={"Accept": "application/json"},
                    )
            http.assert_not_called()

    def test_management_access_does_not_enable_new_orders(self):
        from core import capital_auth as auth, broker_trade_service as svc

        with (
            patch.dict(
                os.environ,
                CAPITAL_LIVE_ACCESS_ENABLED="true",
                CAPITAL_LIVE_NEW_TRADES_ENABLED="false",
            ),
            patch.object(svc.requests.sessions.Session, "request") as http,
        ):
            self.assertIn("live", [x["name"] for x in auth.get_trade_write_targets()])
            with self.assertRaises(ValueError):
                svc.submit_open_order(
                    auth.LIVE_CAPITAL_BASE, {}, headers={"X-CAP-ACCOUNT-ID": "test"}
                )
            http.assert_not_called()
