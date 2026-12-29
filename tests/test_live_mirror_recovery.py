"""Offline fault injection at the HTTP boundary; never use broker credentials."""

import copy
import io
import json
import tempfile
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from django.test import override_settings

from core import execution_quotes as quotes
from core import live_mirror_state as state
from core.capital_account import AccountFunds, ExecutionDeferred
from core.management.commands import execute_setup as execution
from core.management.commands import stream_vse_entries as entries
from core.management.commands.close_position import Command as CloseCommand
from core.management.commands.monitor_vse_exits import Command as MonitorCommand


class Response:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status
        self.ok = 200 <= status < 300
        self.text = json.dumps(payload)
        self.headers = {"Content-Type": "application/json"}

    def json(self):
        return self.payload


def fresh_quote(price=100.0, **changes):
    quote = {
        "bid": price,
        "ofr": price,
        "timestamp": time.time(),
        "received_at_monotonic": time.monotonic(),
        "source": "rest",
        "base_url": execution.LIVE_CAPITAL_BASE,
        "epic": "PLATINUM",
    }
    return dict(quote, **changes)


class TestExecutionQuotes(unittest.TestCase):
    def test_side_and_broker_millisecond_timestamp(self):
        quote = fresh_quote(bid=100, ofr=100.2, timestamp=int(time.time() * 1000))
        self.assertEqual(quotes.validate_quote(quote, "long")["price"], 100.2)
        self.assertEqual(quotes.validate_quote(quote, "short")["price"], 100)

    def test_received_now_does_not_make_old_broker_quote_fresh(self):
        with self.assertRaisesRegex(ExecutionDeferred, "stale_current_quote"):
            quotes.validate_quote(fresh_quote(timestamp=time.time() - 3), "short")

    def test_quote_requires_valid_source_time_and_prices(self):
        for changes in (
            {"timestamp": None},
            {"timestamp": True},
            {"timestamp": 0},
            {"timestamp": time.time() + 10},
            {"bid": 0},
            {"ofr": float("nan")},
            {"bid": 102, "ofr": 101},
            {"received_at_monotonic": float("nan")},
            {"received_at_monotonic": time.monotonic() + 10},
        ):
            with self.subTest(changes=changes), self.assertRaises(ExecutionDeferred):
                quotes.validate_quote(fresh_quote(**changes), "long")

    def test_quote_is_checked_again_after_other_work(self):
        quote = fresh_quote()
        quotes.validate_quote(quote, "short")
        quote["received_at_monotonic"] -= 3
        with self.assertRaisesRegex(ExecutionDeferred, "stale_current_quote"):
            quotes.validate_quote(quote, "short")

    def market(self, **changes):
        return dict(
            {
                "epic": "PLATINUM",
                "bid": 100.0,
                "offer": 100.1,
                "updateTimeUTC": datetime.now(timezone.utc).isoformat(),
                "marketStatus": "TRADEABLE",
                "delayTime": 0,
            },
            **changes,
        )

    def test_rest_uses_requested_environment_epic_and_utc_source_time(self):
        with patch.object(
            quotes.requests, "get", return_value=Response({"markets": [self.market()]})
        ) as get:
            quote = quotes.fetch_execution_quote(
                "https://live.example", {"X-CAP-ACCOUNT-ID": "live"}, "PLATINUM", "long"
            )
        self.assertEqual(quote["price"], 100.1)
        self.assertEqual(quote["base_url"], "https://live.example")
        self.assertEqual(get.call_args.args[0], "https://live.example/api/v1/markets")
        self.assertEqual(get.call_args.kwargs["params"], {"epics": "PLATINUM"})
        self.assertEqual(get.call_args.kwargs["headers"]["X-CAP-ACCOUNT-ID"], "live")

    def test_rest_rejects_delayed_closed_wrong_ambiguous_or_undated_markets(self):
        undated = self.market()
        undated.pop("updateTimeUTC")
        undated["updateTime"] = "12:00:00"
        for markets in (
            [self.market(delayTime=15)],
            [self.market(marketStatus="CLOSED")],
            [self.market(epic="GOLD")],
            [self.market(), self.market()],
            [undated],
            [],
            None,
        ):
            with (
                self.subTest(markets=markets),
                patch.object(
                    quotes.requests, "get", return_value=Response({"markets": markets})
                ),
            ):
                with self.assertRaises(ExecutionDeferred):
                    quotes.fetch_execution_quote(
                        "https://live.example", {}, "PLATINUM", "short"
                    )

    def test_rest_http_failure_is_retryable_preflight_not_an_order(self):
        with patch.object(quotes.requests, "get", return_value=Response({}, 503)):
            with self.assertRaises(ExecutionDeferred) as error:
                quotes.fetch_execution_quote(
                    "https://live.example", {}, "PLATINUM", "short"
                )
        self.assertTrue(state.retryable_preflight(error.exception.reason))

    def detail(self, epic="GOLD", **snapshot):
        return {
            "instrument": {"epic": epic},
            "snapshot": {
                "bid": 3650.97,
                "offer": 3651.14,
                "marketStatus": "TRADEABLE",
                "delayTime": 0,
                "updateTime": "2026-12-21T04:00:03.005",
                **snapshot,
            },
        }

    def test_details_use_session_offset_not_host_clock_or_receipt_time(self):
        tick = datetime(2026, 12, 21, 3, 0, 3, 5000, tzinfo=timezone.utc)
        for offset in (1, 0, 5.5, -8):
            local = (tick + timedelta(hours=offset)).replace(tzinfo=None)
            data = {
                "marketDetails": [
                    self.detail("SILVER"),
                    self.detail(updateTime=local.isoformat()),
                ]
            }
            with (
                self.subTest(offset=offset),
                patch.object(quotes.time, "time", return_value=tick.timestamp() + 0.1),
                patch.object(
                    quotes.requests, "get", return_value=Response(data)
                ) as get,
            ):
                quote = quotes.fetch_execution_quote(
                    "https://live.example",
                    {},
                    "GOLD",
                    "short",
                    timezone_offset_hours=offset,
                )
            self.assertEqual(quote["price"], 3650.97)
            self.assertEqual(quote["timestamp"], tick.timestamp())
            get.assert_called_once()

    def test_missing_offset_uses_only_exact_separate_utc_quote(self):
        detail = Response({"marketDetails": [self.detail()]})
        flat = Response(
            {
                "markets": [
                    self.market(epic="GOLD.MINI"),
                    self.market(epic="GOLD", bid=99.5),
                ]
            }
        )
        with patch.object(quotes.requests, "get", side_effect=[detail, flat]) as get:
            quote = quotes.fetch_execution_quote(
                "https://live.example", {}, "GOLD", "short"
            )
        self.assertEqual(quote["price"], 99.5)
        self.assertEqual(get.call_args.kwargs["params"], {"searchTerm": "GOLD"})
        with (
            patch.object(quotes.requests, "get", return_value=detail),
            self.assertRaisesRegex(ExecutionDeferred, "timezone_missing"),
        ):
            quotes.fetch_execution_quote(
                "https://live.example", {}, "GOLD", "long", timezone_offset_hours=True
            )

    def test_unsafe_details_cannot_be_overridden_by_search(self):
        tick = datetime(2026, 12, 21, 3, 0, 3, 5000, tzinfo=timezone.utc)
        mismatched = self.detail()
        mismatched["snapshot"]["epic"] = "SILVER"
        for rows in (
            [self.detail("GOLD.MINI")],
            [self.detail(), self.detail()],
            [mismatched],
            [self.detail(delayTime=1)],
            [self.detail(marketStatus="CLOSED")],
            [self.detail(updateTime="2026-12-21T04:00:00")],
            [self.detail(updateTime="2026-12-21T04:01:00")],
            [self.detail(updateTime="04:00:03")],
            [self.detail(updateTimeUTC="invalid")],
            [self.detail(bid=True)],
            [self.detail(offer=3600)],
        ):
            with (
                self.subTest(rows=rows),
                patch.object(quotes.time, "time", return_value=tick.timestamp()),
                patch.object(
                    quotes.requests,
                    "get",
                    return_value=Response({"marketDetails": rows}),
                ) as get,
                self.assertRaises(ExecutionDeferred),
            ):
                quotes.fetch_execution_quote(
                    "https://live.example", {}, "GOLD", "short", timezone_offset_hours=1
                )
            get.assert_called_once()


class TestLiveMirrorRecovery(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.base = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.stack.enter_context(override_settings(BASE_DIR=self.base))
        # Catch a forgotten mock, including indirectly issued requests.
        self.network = self.stack.enter_context(
            patch.object(
                requests.sessions.Session,
                "request",
                side_effect=AssertionError("NETWORK FORBIDDEN"),
            )
        )
        self.addCleanup(lambda: self.network.assert_not_called())
        self.stack.enter_context(
            patch.dict(
                "os.environ",
                CAPITAL_LIVE_ACCESS_ENABLED="true",
                CAPITAL_LIVE_NEW_TRADES_ENABLED="true",
            )
        )
        now = datetime.now(timezone.utc)
        self.context = {
            "best": {
                "instrument": {"epic": "PLATINUM", "name": "Platinum"},
                "signal_id": "platinum-signal",
                "side": "long",
                "entry": 100.0,
                "stop": 99.0,
                "strategy": "Volume Second Entry",
                "next_day_touch": True,
                "valid_date": now.date().isoformat(),
                "valid_to_utc": (now + timedelta(minutes=1)).isoformat(),
            },
            "direction": "BUY",
            "market": True,
            "entry": 100.0,
            "stop": 99.0,
            "broker_stop": 99.0,
            "strat": "Volume Second Entry",
            "risk_target_pct": 0.01,
            "min_risk_utilization": 0.5,
            "use_gslo": False,
            "debug": False,
            "demo_ack": {"dealId": "DEMO-1", "size": 100.0},
            "demo_account": {
                "enabled": True,
                "deal_id": "DEMO-1",
                "risk_pct": 0.01,
                "equity_at_entry": 10000.0,
                "size": 100.0,
            },
        }
        self.store = state.MirrorStore(self.base)
        with self.store.lock("DEMO-1"):
            self.store.create("DEMO-1", copy.deepcopy(self.context))
        self.command = self.new_command()
        self.live_positions = []
        self.demo_positions = [
            {"position": {"dealId": "DEMO-1"}, "market": {"epic": "PLATINUM"}}
        ]
        self.confirm = {
            "dealStatus": "ACCEPTED",
            "affectedDeals": [{"dealId": "LIVE-1"}],
        }
        self.live_login = self.stack.enter_context(
            patch.object(
                execution,
                "get_token_headers_with_retry_for_base",
                return_value={"CST": "test"},
            )
        )
        self.demo_login = self.stack.enter_context(
            patch.object(
                execution,
                "get_token_headers_with_retry",
                return_value={"CST": "test-demo"},
            )
        )
        self.enabled = self.stack.enter_context(
            patch.object(execution, "live_new_trades_enabled", return_value=True)
        )
        self.funds = self.stack.enter_context(
            patch.object(
                execution,
                "fetch_account_funds",
                return_value=AccountFunds("live-account", "EUR", 10000.0, 10000.0),
            )
        )
        self.meta = self.stack.enter_context(
            patch.object(
                execution,
                "_get_market_meta",
                return_value={
                    "instrument": {
                        "epic": "PLATINUM",
                        "currencyCode": "EUR",
                        "lotSize": 1.0,
                    },
                    "dealingRules": {
                        "minSizeIncrement": {"value": 0.1},
                        "minDealSize": {"value": 0.1},
                    },
                },
            )
        )
        self.stack.enter_context(patch.object(execution, "_fx_rate", return_value=1.0))
        self.stack.enter_context(
            patch.object(
                execution,
                "_estimate_margin_required",
                side_effect=lambda _epic, _headers, size, *args, **kwargs: size,
            )
        )
        self.get = self.stack.enter_context(
            patch.object(execution.requests, "get", side_effect=self.http_get)
        )
        self.posts = []
        self.post = self.stack.enter_context(
            patch.object(execution.requests, "post", side_effect=self.http_post)
        )
        self.notify = self.stack.enter_context(
            patch.object(execution.Command, "_notify_live_mirror_failure")
        )
        self.candles = self.stack.enter_context(
            patch.object(
                execution,
                "fetch_last_n_day_candles",
                side_effect=AssertionError("No candle read for durable demo record"),
            )
        )

    def new_command(self):
        command = execution.Command(stdout=io.StringIO(), stderr=io.StringIO())
        command.execution_quote_provider = Mock(
            side_effect=lambda *args, **kwargs: fresh_quote()
        )
        return command

    def http_get(self, url, **kwargs):
        if url == execution.LIVE_CAPITAL_BASE + "/api/v1/positions":
            return Response({"positions": self.live_positions})
        if url == execution.CAPITAL_BASE + "/api/v1/positions":
            return Response({"positions": self.demo_positions})
        if url == execution.LIVE_CAPITAL_BASE + "/api/v1/confirms/LIVE-REF":
            self.assertEqual(kwargs["headers"]["X-CAP-ACCOUNT-ID"], "live-account")
            return Response(self.confirm)
        raise AssertionError("Unexpected HTTP GET: " + str(url))

    def http_post(self, url, **kwargs):
        self.assertEqual(url, execution.LIVE_CAPITAL_BASE + "/api/v1/positions")
        self.assertEqual(kwargs["headers"]["X-CAP-ACCOUNT-ID"], "live-account")
        # State must be durable before the request leaves this process.
        saved = self.store.load("DEMO-1")
        self.assertEqual(saved["state"], "submitting")
        self.assertEqual(saved["order"], kwargs["json"])
        self.posts.append(copy.deepcopy(kwargs["json"]))
        return Response({"dealReference": "LIVE-REF"})

    def recover(self, command=None):
        return (command or self.command).recover_live_mirror("DEMO-1")

    def due_again(self):
        job = self.store.load("DEMO-1")
        job["next_attempt_at"] = 0
        self.store.save(job)

    def records(self):
        return json.loads((self.base / "data" / "open_trades.json").read_text())

    def test_success_is_durable_idempotent_and_preserves_demo(self):
        result = self.recover()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["execution_status"], "confirmed")
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["size"], 100.0)
        self.assertEqual(self.records()[0]["id"], "DEMO-1")
        self.assertEqual(
            self.records()[0]["broker_accounts"]["live"]["deal_id"], "LIVE-1"
        )
        self.assertEqual(self.records()[0]["entry_price_est"], 100.0)
        self.assertTrue(self.recover(self.new_command())["ok"])
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.store.due(), [])
        self.notify.assert_not_called()
        self.candles.assert_not_called()

    def test_gold_short_stream_reads_real_snapshot_shape_and_only_submits_once(self):
        job = self.store.load("DEMO-1")
        ctx = job["context"]
        ctx.update(
            direction="SELL",
            entry=3650.97,
            stop=3760.74,
            broker_stop=3764.39,
            use_gslo=True,
        )
        ctx["best"].update(
            instrument={"epic": "GOLD", "name": "Gold"},
            side="short",
            entry=3650.76,
            stop=3760.74,
        )
        self.store.save(job)
        self.demo_positions[0]["market"]["epic"] = "GOLD"
        self.demo_positions[0]["position"]["direction"] = "SELL"
        self.funds.return_value = AccountFunds("live-account", "EUR", 10000, 10000, 1)
        self.meta.return_value = {
            "instrument": {
                "epic": "GOLD",
                "currency": "USD",
                "lotSize": 1,
                "guaranteedStopAllowed": True,
            },
            "dealingRules": {
                "minSizeIncrement": {"value": 0.01, "unit": "POINTS"},
                "minDealSize": {"value": 0.01, "unit": "POINTS"},
                "minGuaranteedStopDistance": {"unit": "PERCENTAGE", "value": 0.125},
            },
        }
        ticks = []

        def get(url, **kwargs):
            if url == execution.LIVE_CAPITAL_BASE + "/api/v1/markets":
                self.assertEqual(kwargs["params"], {"epics": "GOLD"})
                self.assertEqual(kwargs["headers"]["X-CAP-ACCOUNT-ID"], "live-account")
                # First snapshot is old, second is a new broker tick.
                local = datetime.now(timezone.utc) + timedelta(
                    hours=1, seconds=0 if ticks else -4
                )
                ticks.append(local)
                return Response(
                    {
                        "marketDetails": [
                            {
                                "instrument": {"epic": "GOLD"},
                                "snapshot": {
                                    "marketStatus": "TRADEABLE",
                                    "delayTime": 0,
                                    "bid": 3650.97,
                                    "offer": 3651.14,
                                    "updateTime": local.replace(tzinfo=None).isoformat(
                                        timespec="milliseconds"
                                    ),
                                },
                            }
                        ]
                    }
                )
            return self.http_get(url, **kwargs)

        self.get.side_effect = get
        worker = entries.Command(stdout=io.StringIO(), stderr=io.StringIO())
        with patch.object(execution, "_persist_gslo_min_stop_pct"):
            result = self.recover(worker._execution_command())
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(ticks), 2)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.posts[0]["direction"], "SELL")
        self.assertEqual(self.posts[0]["epic"], "GOLD")
        self.meta.assert_called_once()
        self.assertEqual(self.posts[0]["size"], 0.91)
        self.assertGreater(self.posts[0]["stopLevel"], 3760.74)
        self.assertLessEqual(self.posts[0]["size"] * (3760.74 - 3650.97), 100)
        self.assertEqual(self.store.load("DEMO-1")["quote"]["bid"], 3650.97)
        self.assertFalse(worker._mirror_sessions)

    def test_full_execution_demo_then_stale_live_then_live_only_recovery(self):
        # Start before the demo order and exercise the real handle + broker
        # service + journal, rather than mocking the mirror coordinator.
        self.store.path("DEMO-1").unlink()
        setup = self.base / "setup.json"
        state.atomic_json(setup, {"best": self.context["best"]})
        demo_posts = []
        original_get = self.http_get

        def get(url, **kwargs):
            if url == execution.CAPITAL_BASE + "/api/v1/confirms/DEMO-REF":
                return Response(
                    {"dealStatus": "ACCEPTED", "affectedDeals": [{"dealId": "DEMO-1"}]}
                )
            if "/api/v1/markets/" in url:
                return Response({"instrument": {"guaranteedStopAllowed": False}})
            return original_get(url, **kwargs)

        def post(url, **kwargs):
            if url == execution.CAPITAL_BASE + "/api/v1/positions":
                demo_posts.append(copy.deepcopy(kwargs["json"]))
                return Response({"dealReference": "DEMO-REF"})
            return self.http_post(url, **kwargs)

        self.get.side_effect = get
        self.post.side_effect = post
        self.command.execution_quote_provider.side_effect = ExecutionDeferred(
            "pre_exec_stale_current_quote"
        )
        with (
            patch.object(execution, "_count_open_trades", return_value=0),
            patch.object(execution, "_resolve_min_risk_utilization", return_value=0.5),
            patch.object(
                execution, "get_trade_write_targets", return_value=[{"name": "live"}]
            ),
            patch.object(execution.Command, "_update_account_snapshot"),
            patch.object(execution, "_send_owner_email") as mail,
        ):
            self.command.handle(
                setup_path=str(setup),
                risk_pct=None,
                market=True,
                dry_run=False,
                debug=False,
            )
        self.assertEqual(len(demo_posts), 1, self.command.stderr.getvalue())
        self.demo_login.assert_called_once()
        self.assertEqual(
            self.store.load("DEMO-1")["state"],
            "pending",
            self.command.stderr.getvalue(),
        )
        self.assertEqual(len(self.records()), 1)
        mail.assert_not_called()
        self.due_again()
        self.assertTrue(self.recover(self.new_command())["ok"])
        self.assertEqual(len(demo_posts), 1)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.records()), 1)

    def test_stale_live_quote_recovers_after_restart_without_another_demo(self):
        self.command.execution_quote_provider.side_effect = (
            lambda *args, **kwargs: fresh_quote(timestamp=time.time() - 5)
        )
        first = self.recover()
        self.assertEqual(first["execution_status"], "pending", first)
        self.post.assert_not_called()
        self.notify.assert_not_called()
        self.assertEqual(
            self.records()[0]["broker_accounts"]["live"]["execution_status"], "pending"
        )
        self.due_again()
        result = self.recover(self.new_command())
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["attempts"], 2)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.records()), 1)

    def test_retry_cooldown_is_persisted_and_honored(self):
        self.command.execution_quote_provider.side_effect = ExecutionDeferred(
            "pre_exec_stale_current_quote"
        )
        self.recover()
        self.recover(self.new_command())
        self.assertEqual(self.store.load("DEMO-1")["attempts"], 1)
        self.post.assert_not_called()

    def test_demo_login_error_defers_and_worker_reuses_live_session(self):
        worker = entries.Command(stdout=io.StringIO(), stderr=io.StringIO())
        self.demo_login.side_effect = [
            RuntimeError("private token"),
            {"CST": "private demo"},
        ]
        self.live_login.return_value = {"CST": "private live"}
        first = self.recover(worker._execution_command())
        self.assertEqual(first["execution_status"], "pending", first)
        self.assertEqual(first["error"], "live_pre_exec_demo_login_failed_RuntimeError")
        self.post.assert_not_called()
        self.notify.assert_not_called()
        self.due_again()
        retry = worker._execution_command()
        retry.execution_quote_provider = self.command.execution_quote_provider
        self.assertTrue(self.recover(retry)["ok"])
        self.assertEqual(len(self.posts), 1)
        self.live_login.assert_called_once()
        self.assertEqual(self.funds.call_count, 2)
        self.assertEqual(worker._mirror_sessions, {})
        self.assertNotIn("private", self.store.path("DEMO-1").read_text())

    def test_bad_live_rules_are_not_a_license_to_guess_size(self):
        self.meta.return_value["instrument"]["epic"] = "GOLD"
        self.assertIn("market_details_unavailable", self.recover()["error"])
        self.due_again()
        self.meta.return_value["instrument"]["epic"] = "PLATINUM"
        self.meta.return_value["dealingRules"].pop("minSizeIncrement")
        self.assertIn("size_rules_missing", self.recover()["error"])
        self.post.assert_not_called()
        self.notify.assert_not_called()

    def test_broker_increment_is_used_on_both_legs_without_rounding_up(self):
        self.meta.return_value["dealingRules"] = {
            "minDealSize": {"value": 0.01},
            "minSizeIncrement": {"value": 0.01},
        }
        self.assertEqual(execution._get_size_rules("PLATINUM", {}), (0.01, 0.01))
        self.assertEqual(execution._round_down_to_step(10.055, 0.01), 10.05)
        self.assertEqual(execution._round_down_to_step(0.29, 0.01), 0.29)
        self.assertEqual(execution._round_down_to_step(99.9, 100), 0)

    def test_positions_failures_refresh_only_the_expired_session(self):
        self.get.side_effect = [
            Response({}, 401),
            Response({"positions": self.demo_positions}),
            Response({}, 503),
        ]
        first = self.recover()
        self.assertEqual(first["error"], "live_pre_exec_demo_positions_http_401")
        self.due_again()
        second = self.recover()
        self.assertEqual(second["error"], "live_pre_exec_live_positions_http_503")
        self.post.assert_not_called()
        self.notify.assert_not_called()
        self.due_again()
        self.get.side_effect = self.http_get
        self.assertTrue(self.recover()["ok"])
        self.assertEqual(self.demo_login.call_count, 2)
        self.live_login.assert_called_once()
        self.assertEqual(len(self.posts), 1)

    def test_live_quote_unauthorized_cannot_retry_on_another_account(self):
        self.command.execution_quote_provider.side_effect = ExecutionDeferred(
            "pre_exec_quote_http_401"
        )
        self.assertEqual(self.recover()["execution_status"], "pending")
        self.due_again()
        self.funds.return_value = AccountFunds("other", "EUR", 10000, 10000)
        result = self.recover()
        self.assertEqual(result["error"], "live_mirror_account_changed")
        self.assertEqual(self.live_login.call_count, 2)
        self.post.assert_not_called()

    def test_expiry_notification_preserves_actual_last_failure(self):
        self.get.side_effect = requests.Timeout("private detail")
        self.assertEqual(self.recover()["execution_status"], "pending")
        with patch.object(state.time, "time", return_value=time.time() + 40):
            self.assertEqual(self.recover()["execution_status"], "expired")
        self.assertIn(
            "last_check=live_pre_exec_demo_positions_unavailable",
            self.notify.call_args.kwargs["reason"],
        )
        self.assertNotIn("private", self.notify.call_args.kwargs["reason"])
        self.post.assert_not_called()

    def test_pre_submit_write_failure_does_not_send_and_recovers(self):
        save = state.MirrorStore.save

        def fail_before_send(store, job):
            if job["state"] == "submitting":
                raise OSError("private path")
            return save(store, job)

        with patch.object(state.MirrorStore, "save", fail_before_send):
            result = self.recover()
        self.assertEqual(result["execution_status"], "pending")
        self.assertEqual(result["error"], "live_pre_submit_journal_failed_OSError")
        self.assertNotIn("submitted_at", self.store.load("DEMO-1"))
        self.post.assert_not_called()
        self.due_again()
        self.assertTrue(self.recover()["ok"])
        self.assertEqual(len(self.posts), 1)

    def test_ack_persistence_failure_only_reconciles_never_reposts(self):
        save = state.MirrorStore.save

        def fail_ack(store, job):
            if job["state"] == "submitting" and job.get("ack"):
                raise OSError("private path")
            return save(store, job)

        with patch.object(state.MirrorStore, "save", fail_ack):
            result = self.recover()
        self.assertEqual(result["execution_status"], "unknown", result)
        self.assertEqual(result["error"], "live_ack_persistence_failed_OSError")
        self.assertIn("live_reference=LIVE-REF", self.notify.call_args.kwargs["reason"])
        self.due_again()
        self.assertTrue(self.recover(self.new_command())["ok"])
        self.assertEqual(len(self.posts), 1)

    def test_expired_entry_still_records_demo_but_never_opens_live(self):
        job = self.store.load("DEMO-1")
        job.update(
            created_at=time.time() - 40, deadline=time.time() - 11, next_attempt_at=0
        )
        self.store.save(job)
        result = self.recover()
        self.assertEqual(result["execution_status"], "expired", result)
        self.post.assert_not_called()
        self.assertEqual(self.records()[0]["id"], "DEMO-1")
        self.assertAlmostEqual(
            datetime.fromisoformat(self.records()[0]["entry_time_utc"]).timestamp(),
            job["created_at"],
            places=5,
        )
        self.notify.assert_called_once()

    def test_slow_quote_reads_and_notifications_do_not_hold_monitor_lock(self):
        def provider(*args, **kwargs):
            with self.command._mirror_monitor_lock():
                return fresh_quote()

        def notify(**kwargs):
            with self.command._mirror_monitor_lock():
                pass

        self.command.execution_quote_provider.side_effect = provider
        self.notify.side_effect = notify
        self.post.side_effect = requests.Timeout("response lost")
        result = self.recover()
        self.assertEqual(result["execution_status"], "unknown", result)
        self.post.assert_called_once()
        self.notify.assert_called_once()

    def test_cannot_close_demo_in_the_final_live_submission_section(self):
        def post(url, **kwargs):
            with self.assertRaises(ExecutionDeferred):
                with self.command._mirror_monitor_lock():
                    pass
            return self.http_post(url, **kwargs)

        self.post.side_effect = post
        self.assertTrue(self.recover()["ok"])

    def test_invalid_day_price_drift_stop_hit_and_live_disabled_never_post(self):
        for cause in ("day", "price", "stop", "disabled", "account", "epic"):
            with self.subTest(cause=cause):
                job = self.store.load("DEMO-1")
                job.update(state="pending", error=None, next_attempt_at=0)
                job["context"]["best"]["valid_date"] = self.context["best"][
                    "valid_date"
                ]
                self.enabled.return_value = cause != "disabled"
                quote = fresh_quote()
                if cause == "day":
                    job["context"]["best"]["valid_date"] = "2000-01-01"
                elif cause == "price":
                    quote = fresh_quote(100.5)
                elif cause == "stop":
                    quote = fresh_quote(98.5)
                elif cause == "account":
                    quote["base_url"] = execution.CAPITAL_BASE
                elif cause == "epic":
                    quote["epic"] = "GOLD"
                self.command.execution_quote_provider.side_effect = (
                    lambda *args, **kwargs: quote
                )
                self.store.save(job)
                self.assertIn(
                    self.recover()["execution_status"], {"failed", "cancelled"}
                )
                self.post.assert_not_called()

    def test_demo_closed_or_existing_live_position_prevents_late_entry(self):
        self.demo_positions = []
        result = self.recover()
        self.assertIn("demo_closed", result["error"])
        self.post.assert_not_called()
        job = self.store.load("DEMO-1")
        job.update(state="pending", next_attempt_at=0)
        self.store.save(job)
        self.demo_positions = [{"position": {"dealId": "DEMO-1"}}]
        self.live_positions = [{"market": {"epic": "PLATINUM"}}]
        self.assertIn("position_already_exists", self.recover()["error"])
        self.post.assert_not_called()

    def test_stop_invalidation_is_not_forgotten_if_price_recovers(self):
        self.command.execution_quote_provider.side_effect = ExecutionDeferred(
            "pre_exec_stale_current_quote"
        )
        self.recover()
        records = self.records()
        records[0]["strategy_stop_hit"] = True
        state.atomic_json(self.base / "data" / "open_trades.json", records)
        self.due_again()
        self.assertIn(
            "closing_or_invalidated", self.recover(self.new_command())["error"]
        )
        self.post.assert_not_called()

    def test_price_refresh_never_raises_risk_quantity_or_checked_notional(self):
        self.command.execution_quote_provider.side_effect = (
            lambda *args, **kwargs: fresh_quote(100.05)
        )
        result = self.recover()
        self.assertTrue(result["ok"], result)
        size = self.posts[0]["size"]
        self.assertLess(size, 100)
        self.assertLessEqual(size * 1.05, 100.0)
        self.assertLessEqual(size * 100.05, 10000.0)
        self.assertLessEqual(result["risk_pct"], 0.01)

    def test_short_execution_uses_bid_and_ask_stop_safety(self):
        job = self.store.load("DEMO-1")
        job["context"].update(direction="SELL", stop=101.0, broker_stop=101.0)
        job["context"]["best"].update(side="short", stop=101.0)
        self.store.save(job)
        self.command.execution_quote_provider.side_effect = (
            lambda *args, **kwargs: fresh_quote(bid=100, ofr=100.04)
        )
        result = self.recover()
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.posts[0]["direction"], "SELL")
        self.assertEqual(self.posts[0]["size"], 100.0)

    def test_order_timeout_never_reposts_even_after_restart_and_expiry(self):
        def timeout(url, **kwargs):
            self.http_post(url, **kwargs)
            raise requests.Timeout("simulated lost response")

        self.post.side_effect = timeout
        first = self.recover()
        self.assertEqual(first["execution_status"], "unknown", first)
        self.assertTrue(first["open_outcome_unknown"])
        self.due_again()
        self.recover(self.new_command())
        self.assertEqual(len(self.posts), 1)
        self.notify.assert_called_once()
        self.assertEqual(self.store.load("DEMO-1")["state"], "unknown")

    def test_saved_reference_reconciles_after_deadline_without_new_post(self):
        self.confirm = {"dealStatus": "ACCEPTED"}  # Broker has not supplied dealId yet.
        first = self.recover()
        self.assertEqual(first["execution_status"], "unknown", first)
        self.assertEqual(self.store.load("DEMO-1")["ack"]["dealReference"], "LIVE-REF")
        self.confirm["affectedDeals"] = [{"dealId": "LIVE-1"}]
        self.due_again()
        self.enabled.return_value = False  # Disable new entries, not reconciliation.
        with patch.object(state.time, "time", return_value=time.time() + 60):
            result = self.recover(self.new_command())
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.records()[0]["live_deal_id"], "LIVE-1")

    def test_confirmed_rejection_is_not_reported_as_an_open_trade(self):
        self.confirm = {"dealStatus": "REJECTED", "reason": "INSUFFICIENT_FUNDS"}
        result = self.recover()
        self.assertEqual(result["execution_status"], "failed", result)
        self.assertFalse(result["enabled"])
        self.assertLessEqual(len(self.posts), 2)  # Existing bounded size-down retry.
        self.assertFalse(self.records()[0].get("live_deal_id"))

    def test_explicit_reject_rechecks_quote_before_any_size_down_retry(self):
        self.post.side_effect = lambda *args, **kwargs: Response(
            {"errorCode": "INSUFFICIENT_FUNDS"}, 400
        )
        self.command.execution_quote_provider.side_effect = [
            fresh_quote(),
            ExecutionDeferred("pre_exec_stale_current_quote"),
        ]
        self.assertEqual(self.recover()["execution_status"], "pending")
        self.assertEqual(self.post.call_count, 1)

    def test_previous_rejected_reference_cannot_resolve_a_new_timed_out_post(self):
        self.confirm = {"dealStatus": "REJECTED", "reason": "INSUFFICIENT_FUNDS"}

        def post(url, **kwargs):
            ack = self.http_post(url, **kwargs)
            if len(self.posts) == 2:
                raise requests.Timeout("second response lost")
            return ack

        self.post.side_effect = post
        result = self.recover()
        self.assertEqual(result["execution_status"], "unknown", result)
        self.assertEqual(len(self.posts), 2)
        self.assertEqual(self.store.load("DEMO-1")["ack"], {})
        self.due_again()
        result = self.recover(self.new_command())
        self.assertEqual(result["execution_status"], "unknown", result)
        self.assertEqual(len(self.posts), 2)

    def test_auth_rejection_can_retry_but_gateway_timeout_cannot(self):
        self.post.side_effect = lambda *args, **kwargs: Response({}, 401)
        self.assertEqual(self.recover()["execution_status"], "pending")
        self.due_again()
        self.post.side_effect = lambda *args, **kwargs: Response({}, 502)
        self.assertEqual(self.recover()["execution_status"], "unknown")
        self.due_again()
        self.recover(self.new_command())
        self.assertEqual(self.post.call_count, 2)

    def test_job_lock_prevents_concurrent_submission(self):
        with self.store.lock("DEMO-1"):
            self.assertEqual(self.recover()["error"], "mirror_busy")
        self.post.assert_not_called()

    def test_monitor_lock_defers_before_live_post(self):
        with self.command._mirror_monitor_lock():
            result = self.recover()
        self.assertEqual(result["execution_status"], "pending", result)
        self.post.assert_not_called()
        self.due_again()
        self.assertTrue(self.recover()["ok"])

    def test_journal_restores_metadata_for_stop_and_manual_close_paths(self):
        self.assertTrue(self.recover()["ok"])
        rec = {
            "id": "DEMO-1",
            "epic": "PLATINUM",
            "broker_accounts": {"live": {"enabled": False}},
        }
        for command in (MonitorCommand(), CloseCommand()):
            with self.subTest(command=type(command)):
                self.assertEqual(
                    command._get_live_account_meta(copy.deepcopy(rec))["deal_id"],
                    "LIVE-1",
                )

    def test_unknown_order_cannot_be_mistaken_for_already_closed(self):
        self.post.side_effect = requests.Timeout("response lost")
        self.recover()
        rec = self.records()[0]
        self.get.reset_mock()
        monitor = MonitorCommand()._resolve_live_close_target(rec, "SELL", False)
        manual = CloseCommand()._resolve_live_close_target(
            rec=rec, close_dir="SELL", debug=False
        )
        for result in (monitor, manual):
            self.assertFalse(result[0])
            self.assertEqual(result[3], "live_open_outcome_unresolved")
        self.get.assert_not_called()

    def test_malformed_journal_fails_closed_and_does_not_get_silently_skipped(self):
        state.atomic_json(self.store.path("DEMO-1"), {"demo_id": "DEMO-1"})
        with self.assertRaises(ValueError):
            self.store.due()
        self.assertTrue(
            state.journal_live_metadata({"id": "DEMO-1"}, self.base)[
                "open_outcome_unknown"
            ]
        )
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
