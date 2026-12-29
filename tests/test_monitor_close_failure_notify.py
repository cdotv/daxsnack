import os
import unittest
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402
from django.test import override_settings  # noqa: E402

django.setup()

from core.management.commands.monitor_vse_exits import Command  # noqa: E402


class TestMonitorCloseFailureNotify(unittest.TestCase):
    @override_settings(
        NOTIFY_EMAIL="owner@example.com", DEFAULT_FROM_EMAIL="from@example.com"
    )
    def test_close_failure_notification_is_once_per_record(self) -> None:
        cmd = Command()
        rec = {"id": "deal-1", "epic": "COPPER"}

        with patch("django.core.mail.send_mail") as send_mail:
            first = cmd._notify_close_failure_once(
                rec=rec,
                epic="COPPER",
                subject="Close failure alert",
                text="first failure",
                reason="market_closed",
                scope="parallel",
            )
            second = cmd._notify_close_failure_once(
                rec=rec,
                epic="COPPER",
                subject="Close failure alert",
                text="second failure",
                reason="market_closed",
                scope="parallel",
            )

        self.assertTrue(first)
        self.assertFalse(second)
        send_mail.assert_called_once()
        self.assertIn("close_failure_notified_utc", rec)
        self.assertEqual(rec["close_failure_notified_reason"], "market_closed")
        self.assertEqual(rec["close_failure_notified_scope"], "parallel")

    def test_pending_parallel_record_preserves_notification_flag(self) -> None:
        cmd = Command()
        rec = {
            "id": "deal-1",
            "epic": "COPPER",
            "close_failure_notified_utc": "2026-05-30T07:15:00+00:00",
            "close_failure_notified_reason": "market_closed",
            "close_failure_notified_scope": "parallel",
        }
        demo_result = cmd._close_result(
            account="demo",
            ok=False,
            status="submit_failed",
            message="market_closed",
        )
        live_result = cmd._close_result(
            account="live",
            ok=False,
            status="submit_failed",
            message="market_closed",
        )

        rec2 = cmd._build_pending_parallel_close_record(
            rec=rec,
            reason="color_reversal",
            demo_result=demo_result,
            live_result=live_result,
        )

        self.assertEqual(
            rec2["close_failure_notified_utc"], "2026-05-30T07:15:00+00:00"
        )
        self.assertEqual(rec2["close_failure_notified_reason"], "market_closed")
        self.assertEqual(rec2["close_failure_notified_scope"], "parallel")
