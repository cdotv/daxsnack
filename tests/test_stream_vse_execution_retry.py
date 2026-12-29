import io
import json
import os
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.capital_account import ExecutionDeferred
from core.management.commands import stream_vse_entries as entries


class TestStreamExecutionRetry(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        base = self.directory.name
        os.makedirs(os.path.join(base, "data"))
        now = datetime.now(timezone.utc)
        self.sid = f"GOLD:watch:{now.date().isoformat()}"
        self.signal = {
            "signal_id": self.sid,
            "epic": "GOLD",
            "instrument": {"epic": "GOLD"},
            "side": "short",
            "entry": 4301.37,
            "entry_trigger": 4301.37,
            "stop": 4301.37,
            "raw": {"risk_pct": 0.01},
            "next_day_touch": True,
            "frozen_daily_signal": True,
            "valid_date": now.date().isoformat(),
            "valid_from_utc": now.replace(
                hour=0, minute=0, second=0, microsecond=0
            ).isoformat(),
            "valid_to_utc": (
                now.replace(hour=0, minute=0, second=0, microsecond=0)
                + timedelta(days=1)
            ).isoformat(),
        }
        command = entries.Command(stdout=io.StringIO(), stderr=io.StringIO())
        command.base_dir = base
        command.setup_path = os.path.join(base, "data", "setup_of_the_day.json")
        command.lock_path = os.path.join(base, ".lock_vse_entries")
        command.open_path = os.path.join(base, "data", "open_trades.json")
        command.dry_run = False
        command.debug = False
        command._inflight_lock = threading.Lock()
        command._inflight_ids = set()
        command._execution_retry_after = {}
        command._signals_lock = threading.Lock()
        command._health_lock = threading.Lock()
        command._signal_health = {}
        command._signals_by_epic = {}
        command._signals_by_id = {}
        command.epic_filter = set()
        command._tokens = {}
        command._open_trade_exists = Mock(return_value=False)
        command._broker_has_open_epic = Mock(return_value=False)
        command._fresh_execution_quote = Mock(
            return_value=(True, "", {"bid": 4131.22, "ofr": 4131.5, "price": 4131.22})
        )
        command._pre_execute_revalidate = Mock(return_value=(True, "", self.signal, {}))
        command._load_open_trades = lambda: self.read_open()
        command._drop_touch_state = Mock()
        command._emit_telemetry = Mock()
        command._append_day_setup = Mock()
        command._notify_entry_subscribers = Mock()
        command._prune_signal_health = Mock()
        command._prune_touch_state = Mock()
        command._hydrate_confirm_bars = Mock()
        command._health = Mock()
        self.command = command
        self.write_setup()

    def write_setup(self, signal=None):
        with open(self.command.setup_path, "w", encoding="utf-8") as output:
            json.dump(
                {"best": signal or self.signal, "candidates": [signal or self.signal]},
                output,
            )

    def read_signal(self):
        with open(self.command.setup_path, encoding="utf-8") as source:
            return json.load(source)["candidates"][0]

    def read_open(self):
        if not os.path.exists(self.command.open_path):
            return []
        with open(self.command.open_path, encoding="utf-8") as source:
            return json.load(source)

    def success(self, _command, **_opts):
        with open(self.command.open_path, "w", encoding="utf-8") as output:
            json.dump(
                [
                    {
                        "id": "DEMO-1",
                        "epic": "GOLD",
                        "entry_time_utc": datetime.now(timezone.utc).isoformat(),
                    }
                ],
                output,
            )

    def test_pre_order_account_failure_keeps_watch_retryable(self):
        with patch.object(
            entries,
            "call_command",
            side_effect=ExecutionDeferred("account_zero_equity_with_cash_no_positions"),
        ) as execute:
            self.command._attempt_entry(self.signal, 4131.22)
        signal = self.read_signal()
        self.assertNotIn("consumed_at_utc", signal)
        self.assertNotIn("execution_status", signal)
        self.assertEqual(signal["execution_retry"]["attempts"], 1)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.read_open(), [])
        self.command._drop_touch_state.assert_not_called()

    def test_cooldown_survives_refresh_and_rejects_queued_work(self):
        self.command._defer_execution(self.sid, "account_accounts_http_503")
        self.command._execution_retry_after = {}
        self.command._refresh_signals()
        self.assertGreater(self.command._execution_retry_after[self.sid], time.time())
        self.command._action_worker = Mock()
        self.command._trigger_entry(self.signal, 4131.22, None)
        self.command._action_worker.submit.assert_not_called()
        with patch.object(entries, "call_command") as execute:
            self.command._attempt_entry(self.signal, 4131.22)
        execute.assert_not_called()

    def test_recovery_executes_once_and_consumes_watch(self):
        self.command._defer_execution(self.sid, "account_accounts_http_503")
        future = time.time() + 31.0
        with (
            patch.object(entries.time, "time", return_value=future),
            patch.object(entries, "call_command", side_effect=self.success) as execute,
        ):
            self.command._attempt_entry(self.signal, 4131.22)
            self.command._attempt_entry(self.signal, 4131.22)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.read_signal()["execution_status"], "executed")
        self.assertEqual(len(self.read_open()), 1)
        self.command._notify_entry_subscribers.assert_called_once()

    def test_ambiguous_order_error_is_not_automatically_retried(self):
        with patch.object(
            entries, "call_command", side_effect=RuntimeError("order response lost")
        ) as execute:
            self.command._attempt_entry(self.signal, 4131.22)
            self.command._attempt_entry(self.signal, 4131.22)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.read_signal()["execution_status"], "failed")
        self.assertNotIn("execution_retry", self.read_signal())

    def test_retry_rechecks_existing_broker_position(self):
        self.command._defer_execution(self.sid, "account_accounts_http_503")
        self.command._broker_has_open_epic.return_value = True
        with (
            patch.object(entries.time, "time", return_value=time.time() + 31.0),
            patch.object(entries, "call_command") as execute,
        ):
            self.command._attempt_entry(self.signal, 4131.22)
        execute.assert_not_called()
        self.assertEqual(
            self.read_signal()["execution_reason"], "broker_position_exists"
        )

    def test_unavailable_positions_feed_prevents_submission(self):
        self.command._broker_has_open_epic.return_value = None
        with patch.object(entries, "call_command") as execute:
            self.command._attempt_entry(self.signal, 4131.22)
        execute.assert_not_called()
        self.assertEqual(
            self.read_signal()["execution_retry"]["reason"],
            "account_positions_unavailable",
        )

    def test_expired_watch_is_never_retried(self):
        signal = dict(
            self.signal,
            valid_to_utc=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat(),
        )
        self.write_setup(signal)
        with patch.object(entries, "call_command") as execute:
            self.command._attempt_entry(signal, 4131.22)
        execute.assert_not_called()
        self.assertNotIn("execution_retry", self.read_signal())

    def test_final_recheck_rejects_expiry_during_api_reads(self):
        signal = dict(
            self.signal,
            valid_to_utc=(
                datetime.now(timezone.utc) - timedelta(seconds=1)
            ).isoformat(),
        )
        self.write_setup(signal)
        with self.assertRaises(ExecutionDeferred) as error:
            self.command._pre_submit_entry_guard(
                self.sid,
                signal,
                {"size": 1.0},
                10000.0,
                0.01,
                1.0,
                100.0,
                101.0,
                0.0001,
                0.0001,
                0.5,
            )
        self.assertEqual(error.exception.reason, "pre_exec_watch_inactive")

    def test_retry_revalidates_current_quote_and_strategy(self):
        self.command._pre_execute_revalidate.return_value = (
            False,
            "pre_exec_stop_invalidated_before_entry",
            None,
            {},
        )
        self.command._drop_signal = Mock()
        with patch.object(entries, "call_command") as execute:
            self.command._attempt_entry(self.signal, 4131.22)
        execute.assert_not_called()
        self.command._drop_signal.assert_called_once()

    def test_retry_backoff_is_capped_and_persisted_consistently(self):
        for _attempt in range(8):
            self.command._defer_execution(self.sid, "account_accounts_http_503")
        signal = self.read_signal()
        retry_at = datetime.fromisoformat(
            signal["execution_retry"]["not_before_utc"]
        ).timestamp()
        self.assertEqual(signal["execution_retry"]["attempts"], 8)
        self.assertLessEqual(retry_at - time.time(), 300.0)
        with open(self.command.setup_path, encoding="utf-8") as source:
            payload = json.load(source)
        self.assertEqual(payload["best"]["execution_retry"]["attempts"], 8)

    def test_price_movement_cannot_increase_risk_size_or_checked_notional(self):
        for side, stop, prices in (
            ("long", 99.0, (100.0, 101.0, 99.7)),
            ("short", 101.0, (100.0, 99.0, 100.3)),
        ):
            for price in prices:
                with self.subTest(side=side, price=price):
                    self.command._fresh_execution_quote.return_value = (
                        True,
                        "",
                        {
                            "bid": price,
                            "ofr": price,
                            "price": price,
                            "timestamp": time.time(),
                            "received_at_monotonic": time.monotonic(),
                        },
                    )
                    order = {"size": 100.0}
                    result = self.command._pre_submit_entry_guard(
                        self.sid,
                        dict(self.signal, side=side),
                        order,
                        10000.0,
                        0.01,
                        1.0,
                        100.0,
                        stop,
                        0.0001,
                        0.0001,
                        0.5,
                    )
                    self.assertLessEqual(order["size"], 100.0)
                    self.assertLessEqual(
                        order["size"] * abs(price - stop), 100.0 + 1e-8
                    )
                    self.assertLessEqual(order["size"] * price, 10000.0 + 1e-8)
                    self.assertGreaterEqual(result["risk_pct"], 0.005 - 1e-9)

    def test_final_recheck_cannot_use_a_stale_quote(self):
        self.command._execution_quote_for_account = Mock(
            side_effect=ExecutionDeferred("pre_exec_stale_current_quote")
        )
        self.command._fresh_execution_quote.return_value = (
            False,
            "pre_exec_stale_current_quote",
            None,
        )
        with self.assertRaises(ExecutionDeferred) as error:
            self.command._pre_submit_entry_guard(
                self.sid,
                self.signal,
                {"size": 1.0},
                10000.0,
                0.01,
                1.0,
                100.0,
                101.0,
                0.0001,
                0.0001,
                0.5,
            )
        self.assertEqual(error.exception.reason, "pre_exec_stale_current_quote")

    def test_stale_demo_stream_can_fall_back_to_a_fresh_account_quote(self):
        self.command._fresh_execution_quote.return_value = (
            False,
            "pre_exec_stale_current_quote",
            None,
        )
        self.command._execution_quote_for_account = Mock(
            return_value={
                "bid": 100.0,
                "ofr": 100.0,
                "price": 100.0,
                "timestamp": time.time(),
                "received_at_monotonic": time.monotonic(),
            }
        )
        result = self.command._pre_submit_entry_guard(
            self.sid,
            self.signal,
            {"size": 100},
            10000,
            0.01,
            1,
            100,
            101,
            0.1,
            0.1,
            0.5,
        )
        self.assertEqual(result["price"], 100)
        self.command._execution_quote_for_account.assert_called_once_with(
            entries.CAPITAL_BASE, {}, "GOLD", "short"
        )

    def test_live_quote_never_uses_demo_stream(self):
        quote = {"source": "rest"}
        with patch.object(entries, "fetch_execution_quote", return_value=quote) as rest:
            result = self.command._execution_quote_for_account(
                "https://live.example", {}, "GOLD", "short"
            )
        self.assertIs(result, quote)
        self.command._fresh_execution_quote.assert_not_called()
        rest.assert_called_once_with(
            "https://live.example", {}, "GOLD", "short", timezone_offset_hours=None
        )

    def test_recovery_is_scheduled_even_without_active_signals(self):
        job = {"demo_id": "DEMO-1", "context": {"best": self.signal}}
        self.command._action_worker = Mock()
        self.command._refresh_signals = Mock()
        with patch.object(entries.MirrorStore, "due", return_value=[job]):
            self.assertEqual(self.command._run_stream_session(), "idle")
        self.command._action_worker.submit.assert_called_once_with(
            "mirror:DEMO-1", self.command._recover_mirror_action, "DEMO-1"
        )

    def test_durable_intent_prevents_demo_reexecution_after_a_crash(self):
        job = {
            "demo_id": "DEMO-1",
            "state": "pending",
            "context": {"best": self.signal},
        }
        with (
            patch.object(entries.MirrorStore, "jobs", return_value=[job]),
            patch.object(entries, "call_command") as execute,
        ):
            self.command._attempt_entry(self.signal, 4131.22)
        execute.assert_not_called()
        self.assertEqual(self.read_signal()["execution_status"], "partial")
        self.assertEqual(self.read_signal()["deal_id"], "DEMO-1")

    def test_partial_execution_is_not_reported_as_fully_executed(self):
        def partial(command, **opts):
            self.success(command, **opts)
            records = self.read_open()
            records[0]["broker_accounts"] = {
                "live": {"enabled": False, "execution_status": "pending"}
            }
            with open(self.command.open_path, "w") as output:
                json.dump(records, output)

        with patch.object(entries, "call_command", side_effect=partial):
            self.command._attempt_entry(self.signal, 4131.22)
        self.assertEqual(self.read_signal()["execution_status"], "partial")
        self.assertEqual(self.read_signal()["execution_reason"], "live_mirror_pending")

    def test_inflight_guard_prevents_duplicate_action_queue_items(self):
        self.command._action_worker = Mock()
        self.command._trigger_entry(self.signal, 4131.22, None)
        self.command._trigger_entry(self.signal, 4131.22, None)
        self.command._action_worker.submit.assert_called_once()

    def test_positions_probe_distinguishes_empty_from_unavailable(self):
        command = entries.Command()
        command._tokens = {}
        for payload, ok, expected in (
            ({"positions": []}, True, False),
            ({"positions": [{"market": {"epic": "GOLD"}}]}, True, True),
            ({}, True, None),
            ({}, False, None),
        ):
            with (
                self.subTest(payload=payload, ok=ok),
                patch.object(
                    entries.requests,
                    "get",
                    return_value=SimpleNamespace(ok=ok, json=lambda: payload),
                ),
            ):
                self.assertIs(command._broker_has_open_epic("GOLD"), expected)

    def test_expired_positions_auth_is_refreshed_without_allowing_execution(self):
        command = entries.Command()
        command._tokens = {"CST": "old"}
        command.debug = False
        command._ensure_tokens = Mock(return_value=True)
        with patch.object(
            entries.requests,
            "get",
            return_value=SimpleNamespace(ok=False, status_code=401),
        ):
            self.assertIsNone(command._broker_has_open_epic("GOLD"))
        self.assertEqual(command._tokens, {})
        command._ensure_tokens.assert_called_once()

    def test_stop_invalidation_in_final_guard_consumes_the_watch(self):
        self.command._drop_signal = Mock()
        with patch.object(
            entries,
            "call_command",
            side_effect=ExecutionDeferred("pre_exec_stop_invalidated_before_entry"),
        ):
            self.command._attempt_entry(self.signal, 4131.22)
        self.command._drop_signal.assert_called_once()
        self.assertNotIn("execution_retry", self.read_signal())


if __name__ == "__main__":
    unittest.main()
