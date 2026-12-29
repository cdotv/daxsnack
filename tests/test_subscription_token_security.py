import json
import os
import re
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django

django.setup()

from django.conf import settings
from django.core.cache import caches
from django.test import Client, SimpleTestCase, override_settings

from core.subscription_tokens import (
    SubscriptionTokenError,
    build_confirmation_link,
    build_one_click_unsubscribe_link,
    build_unsubscribe_link,
    make_subscription_token,
    read_subscription_token,
)

TEST_STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

TEST_CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "subscription-token-default",
    },
    "ratelimit": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "subscription-token-rate-limits",
    },
}


class _CsrfInputParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.token = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "input":
            return
        values = dict(attrs)
        if values.get("name") == "csrfmiddlewaretoken":
            self.token = values.get("value")


def _subscription(**overrides):
    values = {
        "pk": 42,
        "email": "subscriber@example.com",
        "language": "en",
        "is_active": True,
        "confirmed_at": object(),
        "unsubscribe_token_hash": "database-readable-hash",
        "save": Mock(),
        "delete": Mock(),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@override_settings(
    ALLOWED_HOSTS=["testserver", "daxsnack.com"],
    CACHES=TEST_CACHES,
    RATELIMIT_USE_CACHE="ratelimit",
    SECURE_SSL_REDIRECT=False,
    STORAGES=TEST_STORAGES,
)
class TestSubscriptionTokenSecurity(SimpleTestCase):
    def setUp(self):
        caches["ratelimit"].clear()

    def test_signed_links_do_not_expose_email_or_database_hash(self):
        subscription = _subscription()
        link = build_unsubscribe_link(subscription, "https://daxsnack.com")
        query = parse_qs(urlparse(link).query)

        self.assertEqual(set(query), {"t"})
        self.assertNotIn(subscription.email, link)
        self.assertNotIn(subscription.unsubscribe_token_hash, link)
        claims = read_subscription_token(query["t"][0], "unsubscribe")
        self.assertEqual(claims, {"subscription_id": subscription.pk})

    def test_tokens_are_tamper_evident_and_purpose_bound(self):
        subscription = _subscription()
        token = make_subscription_token(subscription, "confirm")

        with self.assertRaises(SubscriptionTokenError):
            read_subscription_token(token + "x", "confirm")
        with self.assertRaises(SubscriptionTokenError):
            read_subscription_token(token, "unsubscribe")

    def test_confirmation_get_does_not_activate_and_post_requires_csrf(self):
        subscription = _subscription(is_active=False, confirmed_at=None)
        client = Client(enforce_csrf_checks=True)
        with patch("core.views._subscription_from_token", return_value=subscription):
            page = client.get(
                "/subscribe/confirm/?t=signed-token",
                secure=True,
                HTTP_HOST="daxsnack.com",
            )
            active_after_get = subscription.is_active
            save_calls_after_get = subscription.save.call_count
            forbidden = client.post(
                "/subscribe/confirm/",
                {"t": "signed-token"},
                secure=True,
                HTTP_HOST="daxsnack.com",
                HTTP_REFERER="https://daxsnack.com/",
            )

            parser = _CsrfInputParser()
            parser.feed(page.content.decode("utf-8"))
            confirmed = client.post(
                "/subscribe/confirm/",
                {
                    "t": "signed-token",
                    "csrfmiddlewaretoken": parser.token,
                },
                secure=True,
                HTTP_HOST="daxsnack.com",
                HTTP_REFERER="https://daxsnack.com/",
            )

        self.assertEqual(page.status_code, 200)
        self.assertFalse(active_after_get)
        self.assertEqual(save_calls_after_get, 0)
        self.assertEqual(forbidden.status_code, 403)
        self.assertIsNotNone(parser.token)
        self.assertEqual(confirmed.status_code, 200)
        self.assertTrue(subscription.is_active)
        subscription.save.assert_called_once_with(
            update_fields=["is_active", "confirmed_at"]
        )

    def test_unsubscribe_get_does_not_delete_and_post_requires_csrf(self):
        subscription = _subscription()
        client = Client(enforce_csrf_checks=True)
        with patch("core.views._subscription_from_token", return_value=subscription):
            page = client.get(
                "/unsubscribe/?t=signed-token",
                secure=True,
                HTTP_HOST="daxsnack.com",
            )
            delete_calls_after_get = subscription.delete.call_count
            forbidden = client.post(
                "/unsubscribe/",
                {"t": "signed-token"},
                secure=True,
                HTTP_HOST="daxsnack.com",
                HTTP_REFERER="https://daxsnack.com/",
            )

            parser = _CsrfInputParser()
            parser.feed(page.content.decode("utf-8"))
            removed = client.post(
                "/unsubscribe/",
                {
                    "t": "signed-token",
                    "csrfmiddlewaretoken": parser.token,
                },
                secure=True,
                HTTP_HOST="daxsnack.com",
                HTTP_REFERER="https://daxsnack.com/",
            )

        self.assertEqual(page.status_code, 200)
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page["Referrer-Policy"], "origin")
        self.assertEqual(page["X-Robots-Tag"], "noindex, nofollow, noarchive")
        self.assertEqual(delete_calls_after_get, 0)
        self.assertEqual(forbidden.status_code, 403)
        self.assertIsNotNone(parser.token)
        self.assertEqual(removed.status_code, 200)
        subscription.delete.assert_called_once_with()

    def test_one_click_unsubscribe_requires_signed_post_and_is_get_safe(self):
        subscription = _subscription()
        link = build_one_click_unsubscribe_link(subscription, "https://daxsnack.com")
        parsed = urlparse(link)
        request_path = f"{parsed.path}?{parsed.query}"
        client = Client(enforce_csrf_checks=True)

        with patch("core.views.Subscription.objects.filter") as lookup:
            lookup.return_value.first.return_value = subscription
            scanner_get = client.get(
                request_path, secure=True, HTTP_HOST="daxsnack.com"
            )
            malformed_post = client.post(
                request_path,
                data="wrong=value",
                content_type="application/x-www-form-urlencoded",
                secure=True,
                HTTP_HOST="daxsnack.com",
            )
            removed = client.post(
                request_path,
                data="List-Unsubscribe=One-Click",
                content_type="application/x-www-form-urlencoded",
                secure=True,
                HTTP_HOST="daxsnack.com",
            )

        self.assertEqual(scanner_get.status_code, 405)
        self.assertEqual(scanner_get["Allow"], "POST")
        self.assertEqual(malformed_post.status_code, 400)
        self.assertEqual(removed.status_code, 204)
        subscription.delete.assert_called_once_with()

    def test_one_click_unsubscribe_rejects_tampered_token(self):
        subscription = _subscription()
        link = (
            build_one_click_unsubscribe_link(subscription, "https://daxsnack.com") + "x"
        )
        parsed = urlparse(link)
        response = self.client.post(
            f"{parsed.path}?{parsed.query}",
            data="List-Unsubscribe=One-Click",
            content_type="application/x-www-form-urlencoded",
        )

        self.assertEqual(response.status_code, 400)

    def test_legacy_database_hash_is_not_an_unsubscribe_credential(self):
        client = Client()
        with patch("core.views.Subscription.objects.filter") as lookup:
            response = client.get(
                "/unsubscribe/?e=subscriber%40example.com&t=database-readable-hash"
            )

        self.assertEqual(response.status_code, 400)
        lookup.assert_not_called()

    def test_confirmation_and_unsubscribe_links_use_distinct_paths(self):
        subscription = _subscription()
        confirm = urlparse(
            build_confirmation_link(subscription, "https://daxsnack.com")
        )
        unsubscribe = urlparse(
            build_unsubscribe_link(subscription, "https://daxsnack.com")
        )
        self.assertEqual(confirm.path, "/subscribe/confirm/")
        self.assertEqual(unsubscribe.path, "/unsubscribe/")
        self.assertNotEqual(
            parse_qs(confirm.query)["t"][0], parse_qs(unsubscribe.query)["t"][0]
        )

    def test_new_subscription_email_uses_signed_token_and_stores_no_bearer_hash(self):
        subscription = _subscription(pk=77, is_active=False, confirmed_at=None)
        subscription_model = Mock(return_value=subscription)
        subscription_model.objects.filter.return_value.first.return_value = None
        email_message = Mock()
        email_message.return_value.send.return_value = 1

        with (
            patch("core.views.Subscription", subscription_model),
            patch("core.views.build_multipart_message", email_message),
            patch("core.views.send_mail"),
        ):
            response = self.client.post(
                "/subscribe/",
                data=json.dumps({"email": subscription.email}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.80",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(subscription.confirm_token_hash, "")
        self.assertEqual(subscription.unsubscribe_token_hash, "")
        subscription.save.assert_called_once_with()
        html = email_message.call_args.kwargs["html"]
        self.assertIn(
            "Please confirm your email", email_message.call_args.kwargs["text"]
        )
        match = re.search(r'href="([^"]+)"', html)
        self.assertIsNotNone(match)
        link = match.group(1)
        query = parse_qs(urlparse(link).query)
        self.assertEqual(set(query), {"t"})
        claims = read_subscription_token(query["t"][0], "confirm")
        self.assertEqual(claims["subscription_id"], subscription.pk)

    def test_german_subscription_keeps_language_and_localizes_confirmation_email(self):
        subscription = _subscription(pk=78, is_active=False, confirmed_at=None)
        subscription_model = Mock(return_value=subscription)
        subscription_model.objects.filter.return_value.first.return_value = None
        email_message = Mock()
        email_message.return_value.send.return_value = 1

        with (
            patch("core.views.Subscription", subscription_model),
            patch("core.views.build_multipart_message", email_message),
            patch("core.views.send_mail"),
        ):
            response = self.client.post(
                "/subscribe/",
                data=json.dumps({"email": subscription.email, "lang": "de"}),
                content_type="application/json",
                REMOTE_ADDR="203.0.113.81",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(subscription.language, "de")
        self.assertEqual(
            email_message.call_args.kwargs["subject"],
            "daxsnack-Abonnement bestätigen",
        )
        self.assertIn(
            "Bitte bestätige deine E-Mail-Adresse",
            email_message.call_args.kwargs["text"],
        )
        self.assertIn(
            ">Abonnement bestätigen</a>",
            email_message.call_args.kwargs["html"],
        )

    def test_all_email_generators_use_the_signed_link_helper(self):
        relative_paths = (
            "core/management/commands/setup_of_the_day.py",
            "core/management/commands/monitor_vse_exits.py",
            "core/management/commands/stream_vse_entries.py",
        )
        for relative_path in relative_paths:
            source = (Path(settings.BASE_DIR) / relative_path).read_text(
                encoding="utf-8"
            )
            self.assertIn("build_unsubscribe_link", source, relative_path)
            self.assertIn("build_subscriber_message", source, relative_path)
            self.assertNotIn("unsubscribe_token_hash", source, relative_path)

    def test_action_template_contains_only_post_state_change_forms(self):
        source = (
            Path(settings.BASE_DIR) / "templates" / "subscription_action.html"
        ).read_text(encoding="utf-8")
        self.assertIn('method="post"', source)
        self.assertIn("{% csrf_token %}", source)
        self.assertNotIn('method="get"', source)
