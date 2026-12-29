import os
import calendar
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from core.management.commands import stream_vse_trail_touch as trail  # noqa: E402


class TestStreamVseTrailTouchPendingClose(unittest.TestCase):
    def _command(self, tmpdir: str) -> trail.Command:
        cmd = trail.Command()
        cmd.dry_run = False
        cmd.debug = False
        cmd.epic_filter = set()
        cmd.pending_close_reconcile_seconds = 300
        cmd._pending_reconcile_last_ts = {}
        cmd.lock_path = os.path.join(tmpdir, ".lock_vse_monitor")
        return cmd

    def test_pending_close_reconcile_uses_pending_only_monitor(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = self._command(tmpdir)
            rows = [
                {
                    "id": "gold-1",
                    "strategy": "Volume Second Entry",
                    "epic": "GOLD",
                    "direction": "SELL",
                    "close_pending": True,
                    "last_close_attempt_utc": "2026-05-04T15:00:00+00:00",
                }
            ]

            with (
                patch.object(
                    trail.time,
                    "time",
                    return_value=calendar.timegm((2026, 5, 4, 16, 0, 0)),
                ),
                patch.object(trail, "call_command") as call_mock,
            ):
                changed = cmd._maybe_reconcile_pending_closes(rows)

        self.assertTrue(changed)
        call_mock.assert_called_once_with(
            "monitor_vse_exits", "--pending-only", "--force-all", "--epic", "GOLD"
        )

    def test_recent_pending_close_attempt_is_rate_limited(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = self._command(tmpdir)
            rows = [
                {
                    "id": "gold-1",
                    "strategy": "Volume Second Entry",
                    "epic": "GOLD",
                    "direction": "SELL",
                    "close_pending": True,
                    "last_close_attempt_utc": "2026-05-04T15:58:00+00:00",
                }
            ]

            with (
                patch.object(
                    trail.time,
                    "time",
                    return_value=calendar.timegm((2026, 5, 4, 16, 0, 0)),
                ),
                patch.object(trail, "call_command") as call_mock,
            ):
                changed = cmd._maybe_reconcile_pending_closes(rows)

        self.assertFalse(changed)
        call_mock.assert_not_called()
