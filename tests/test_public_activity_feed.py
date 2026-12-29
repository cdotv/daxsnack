import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from core import views  # noqa: E402


class TestPublicActivityFeed(unittest.TestCase):
    def test_default_public_git_repo_root_prefers_live_bare_repo(self) -> None:
        with (
            patch.object(
                views.settings, "LIVE_REPO_BARE_PATH", "/srv/live.git", create=True
            ),
            patch.object(
                views.settings,
                "LIVE_REPO_CHECKOUT_PATH",
                "/srv/live-checkout",
                create=True,
            ),
            patch.object(views.settings, "BASE_DIR", "/srv/work", create=True),
            patch.object(
                views.os.path, "isdir", side_effect=lambda path: path == "/srv/live.git"
            ),
        ):
            root = views._default_public_git_repo_root()

        self.assertEqual(root, "/srv/live.git")

    def test_latest_git_commit_activity_uses_git_dir_for_bare_repo(self) -> None:
        fake_cache = MagicMock()
        fake_cache.get.return_value = None
        fake_proc = subprocess.CompletedProcess(
            args=["git"],
            returncode=0,
            stdout="2026-04-11T08:15:00+00:00\nadjusted logging for the optimizer\n",
            stderr="",
        )
        with (
            patch.object(views, "cache", fake_cache),
            patch.object(views.subprocess, "run", return_value=fake_proc) as run_mock,
        ):
            item = views._latest_git_commit_activity(
                repo_root="/srv/repos/daxsnack.git",
                cache_key="test_git_bare",
                ttl=15,
            )

        self.assertEqual(item["message"], "adjusted logging for the optimizer")
        self.assertEqual(
            run_mock.call_args.args[0],
            [
                "git",
                "--git-dir=/srv/repos/daxsnack.git",
                "log",
                "-12",
                "--date=iso-strict",
                "--pretty=format:%cI%x00%s%x1e",
            ],
        )

    def test_latest_git_commit_activity_parses_head_commit(self) -> None:
        fake_cache = MagicMock()
        fake_cache.get.return_value = None
        fake_proc = subprocess.CompletedProcess(
            args=["git"],
            returncode=0,
            stdout="2026-04-11T08:15:00+00:00\x00Improve stream VSE activity\x1e",
            stderr="",
        )
        with (
            patch.object(views, "cache", fake_cache),
            patch.object(views.subprocess, "run", return_value=fake_proc),
        ):
            item = views._latest_git_commit_activity(
                repo_root="/tmp/repo", cache_key="test_git_commit", ttl=15
            )

        self.assertEqual(
            item,
            {
                "type": "git_commit",
                "ts": "2026-04-11T08:15:00+00:00",
                "message": "Improve stream VSE activity",
            },
        )
        fake_cache.set.assert_called_once_with("test_git_commit", item, 15)

    def test_latest_git_commit_activity_skips_automated_update_commits(self) -> None:
        fake_cache = MagicMock()
        fake_cache.get.return_value = None
        fake_proc = subprocess.CompletedProcess(
            args=["git"],
            returncode=0,
            stdout=(
                "2026-04-12T08:15:00+00:00\x00Update overrides_custom.json\x1e"
                "2026-04-11T08:15:00+00:00\x00Update instrument_gate.json\x1e"
                "2026-04-10T08:15:00+00:00\x00Improve stream VSE activity\x1e"
            ),
            stderr="",
        )
        with (
            patch.object(views, "cache", fake_cache),
            patch.object(views.subprocess, "run", return_value=fake_proc),
        ):
            item = views._latest_git_commit_activity(
                repo_root="/tmp/repo", cache_key="test_git_skip", ttl=15
            )

        self.assertEqual(
            item,
            {
                "type": "git_commit",
                "ts": "2026-04-10T08:15:00+00:00",
                "message": "Improve stream VSE activity",
            },
        )

    def test_build_public_activity_feed_includes_latest_git_commit_message(
        self,
    ) -> None:
        latest_commit = {
            "type": "git_commit",
            "ts": "2026-04-11T08:15:00+00:00",
            "message": "Improve stream VSE activity",
        }
        with patch.object(
            views, "_latest_git_commit_activity", return_value=latest_commit
        ):
            feed = views._build_public_activity_feed(None, [], [])

        items = feed.get("items") if isinstance(feed, dict) else None
        self.assertIsInstance(items, list)
        commit_items = [
            item
            for item in items
            if isinstance(item, dict) and item.get("type") == "git_commit"
        ]
        self.assertEqual(len(commit_items), 1)
        self.assertEqual(commit_items[0].get("message"), "Improve stream VSE activity")

    def test_build_public_activity_feed_skips_no_setup_fallback_events(self) -> None:
        setup_payload = {
            "generated_at_utc": "2026-04-12T08:00:00+00:00",
            "best": {
                "raw": {"_fallback": True},
                "instrument": {},
                "side": "",
            },
        }
        with patch.object(views, "_latest_git_commit_activity", return_value=None):
            feed = views._build_public_activity_feed(setup_payload, [], [])

        items = feed.get("items") if isinstance(feed, dict) else None
        self.assertIsInstance(items, list)
        no_setup_items = [
            item
            for item in items
            if isinstance(item, dict) and item.get("type") == "no_setup"
        ]
        self.assertEqual(no_setup_items, [])

    def test_build_public_activity_feed_includes_public_override_events_without_internal_reasons(
        self,
    ) -> None:
        override_rows = [
            {
                "ts": "2026-04-12T10:00:00+00:00",
                "epic": "gold",
                "source": "sweep-best",
            },
            {
                "ts": "2026-04-12T11:00:00+00:00",
                "epic": "uscocoa",
                "action": "deactivate",
                "validation_failure_kind": "stability",
                "validation_reasons": ["internal reason"],
            },
        ]

        def _fake_tail(path: str, max_lines: int = 12):
            if path.endswith("override_events.jsonl"):
                return override_rows
            return []

        with (
            patch.object(views, "_latest_git_commit_activity", return_value=None),
            patch.object(views, "_read_tail_jsonl", side_effect=_fake_tail),
            patch.object(
                views.time,
                "time",
                return_value=datetime(2026, 4, 13, tzinfo=timezone.utc).timestamp(),
            ),
        ):
            feed = views._build_public_activity_feed(None, [], [])

        items = feed.get("items") if isinstance(feed, dict) else None
        self.assertIsInstance(items, list)
        applied = [
            item
            for item in items
            if isinstance(item, dict) and item.get("type") == "override_applied"
        ]
        disabled = [
            item
            for item in items
            if isinstance(item, dict) and item.get("type") == "override_disabled"
        ]
        self.assertEqual(len(applied), 1)
        self.assertEqual(len(disabled), 1)
        self.assertEqual(applied[0].get("epic"), "GOLD")
        self.assertEqual(disabled[0].get("epic"), "USCOCOA")
        self.assertNotIn("validation_failure_kind", disabled[0])
        self.assertNotIn("validation_reasons", disabled[0])

    def test_build_public_activity_feed_includes_gate_delta_lists(self) -> None:
        gate_rows = [
            {
                "ts": "2026-04-12T11:00:00+00:00",
                "enabled_epics": ["AAA", "BBB", "CCC"],
            },
            {
                "ts": "2026-04-12T09:00:00+00:00",
                "enabled_epics": ["BBB", "DDD"],
            },
        ]

        def _fake_tail(path: str, max_lines: int = 12):
            if path.endswith("instrument_gate_history.jsonl"):
                return gate_rows
            return []

        with (
            patch.object(views, "_latest_git_commit_activity", return_value=None),
            patch.object(views, "_read_tail_jsonl", side_effect=_fake_tail),
            patch.object(
                views.time,
                "time",
                return_value=datetime(2026, 4, 13, tzinfo=timezone.utc).timestamp(),
            ),
        ):
            feed = views._build_public_activity_feed(None, [], [])

        items = feed.get("items") if isinstance(feed, dict) else None
        self.assertIsInstance(items, list)
        gate_items = [
            item
            for item in items
            if isinstance(item, dict) and item.get("type") == "gate_updated"
        ]
        self.assertEqual(len(gate_items), 1)
        gate_item = gate_items[0]
        self.assertEqual(gate_item.get("enabled_count"), 3)
        self.assertEqual(gate_item.get("enabled_added"), ["AAA", "CCC"])
        self.assertEqual(gate_item.get("enabled_removed"), ["DDD"])


class TestSetupPublicationActivity(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(
            patch.object(views, "_latest_git_commit_activity", return_value=None)
        )
        self.enterContext(patch.object(views, "_read_tail_jsonl", return_value=[]))
        self.enterContext(
            patch.object(
                views.time,
                "time",
                return_value=datetime(2026, 9, 5, 12, tzinfo=timezone.utc).timestamp(),
            )
        )
        self.watch_payload = {
            "generated_at_utc": "2026-09-05T00:15:18+00:00",
            "next_day_touch": True,
            "best": {
                "instrument": {"epic": "SILVER"},
                "side": "SHORT",
                "next_day_touch": True,
                "watchlist": True,
                "valid_date": "2026-09-07",
            },
        }
        self.executed_setup = {
            "instrument": {"epic": "GOLD"},
            "side": "LONG",
            "generated_at_utc": "2026-09-05T00:15:18+00:00",
            "execution_status": "executed",
            "executed_at_utc": "2026-09-05T08:00:00+00:00",
        }
        self.expected_event = {
            "type": "setup_published",
            "ts": "2026-09-05T08:00:00+00:00",
            "epic": "GOLD",
            "side": "long",
        }

    def test_pending_watches_do_not_publish_on_any_date(self) -> None:
        for valid_date in ("2026-09-04", "2026-09-05", "2026-09-07"):
            with self.subTest(valid_date=valid_date):
                self.watch_payload["best"]["valid_date"] = valid_date
                feed = views._build_public_activity_feed(self.watch_payload, [], [])
                self.assertEqual(feed["items"], [])

    def test_confirmed_setups_use_execution_timestamp_and_instrument(self) -> None:
        later_setup = {
            **self.executed_setup,
            "instrument": {"epic": "COPPER"},
            "side": "SHORT",
            "executed_at_utc": "2026-09-05T10:00:00+00:00",
        }
        feed = views._build_public_activity_feed(
            self.watch_payload,
            [],
            [],
            day_setups_payload={"items": [self.executed_setup, later_setup]},
        )
        self.assertEqual(
            feed["items"],
            [
                {
                    "type": "setup_published",
                    "ts": "2026-09-05T10:00:00+00:00",
                    "epic": "COPPER",
                    "side": "short",
                },
                self.expected_event,
            ],
        )

    def test_unconfirmed_or_invalid_aggregate_rows_are_not_published(self) -> None:
        invalid_rows = [
            None,
            "invalid",
            self.watch_payload["best"],
            {**self.executed_setup, "execution_status": None},
            {**self.executed_setup, "execution_status": "skipped"},
            {**self.executed_setup, "execution_status": "failed"},
            {**self.executed_setup, "executed_at_utc": None},
            {**self.executed_setup, "executed_at_utc": "invalid"},
            {**self.executed_setup, "raw": {"_fallback": True}},
            {**self.executed_setup, "instrument": {}},
            {**self.executed_setup, "side": None},
        ]
        feed = views._build_public_activity_feed(
            self.watch_payload,
            [],
            [],
            day_setups_payload={"items": invalid_rows + [self.executed_setup]},
        )
        self.assertEqual(feed["items"], [self.expected_event])

    def test_legacy_setup_still_uses_publication_timestamp(self) -> None:
        payload = {
            "generated_at_utc": "2026-09-05T06:00:00+00:00",
            "best": {"instrument": {"epic": "SILVER"}, "side": "SHORT"},
        }
        feed = views._build_public_activity_feed(payload, [], [])
        self.assertEqual(
            feed["items"],
            [
                {
                    "type": "setup_published",
                    "ts": "2026-09-05T06:00:00+00:00",
                    "epic": "SILVER",
                    "side": "short",
                }
            ],
        )

    def test_home_payload_activity_uses_the_card_setup_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = os.path.join(tmpdir, "data")
            os.makedirs(data_dir)
            with open(os.path.join(data_dir, "setup_of_the_day.json"), "w") as f:
                json.dump(self.watch_payload, f)
            fake_cache = MagicMock()
            fake_cache.get.return_value = []
            with (
                patch.object(views.settings, "BASE_DIR", tmpdir),
                patch.object(views, "cache", fake_cache),
                patch.object(
                    views, "_load_benchmark_ranking_from_redis", return_value=[]
                ),
            ):
                for items in ([], [self.executed_setup]):
                    with self.subTest(executed=bool(items)):
                        day_setups = {"date": "2026-09-05", "items": items}
                        with open(os.path.join(data_dir, "day_setups.json"), "w") as f:
                            json.dump(day_setups, f)
                        payload = views._compute_home_payload_live()
                        self.assertEqual(payload["day_setups_payload"], day_setups)
                        self.assertEqual(
                            payload["public_activity"]["items"],
                            [self.expected_event] if items else [],
                        )


if __name__ == "__main__":
    unittest.main()
