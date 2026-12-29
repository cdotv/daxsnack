import json
import threading
import time
import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from core.capital_stream import merge_quote_payload
from core.management.commands import stream_vse_entries as entries


class _CaptureWorker:
    def __init__(self):
        self.items = []

    def submit(self, key, payload):
        self.items.append((key, payload))
        return True


class TestEntryQuoteRuntime(unittest.TestCase):
    def test_websocket_callback_only_enqueues(self):
        command = entries.Command()
        command._quote_worker = _CaptureWorker()
        session = SimpleNamespace(session_id="session-a")
        message = json.dumps(
            {
                "destination": "quote",
                "payload": {
                    "epic": "GOLD",
                    "bid": 2400.0,
                    "ofr": 2400.5,
                    "timestamp": 1,
                },
            }
        )
        started = time.perf_counter()
        for _number in range(5000):
            command._on_message(session, None, message)
        elapsed = time.perf_counter() - started
        self.assertEqual(len(command._quote_worker.items), 5000)
        self.assertLess(elapsed, 1.0)
        key, payload = command._quote_worker.items[-1]
        self.assertEqual(key, "session-a:GOLD")
        self.assertEqual(payload["_stream_session_id"], "session-a")
        latest = command._latest_quotes["GOLD"]
        self.assertEqual(latest["session_id"], "session-a")
        self.assertEqual(latest["bid"], 2400.0)
        self.assertEqual(latest["ofr"], 2400.5)

    def test_execution_quote_is_side_aware_and_must_be_fresh(self):
        command = entries.Command()
        command._latest_quote_lock = threading.Lock()
        command._latest_quotes = {}
        command._session = SimpleNamespace(session_id="session-a")
        command._remember_latest_quote(
            session_id="session-a",
            epic="GOLD",
            bid=100.0,
            ofr=100.2,
            timestamp=int(time.time() * 1000),
        )

        long_ok, long_reason, long_quote = command._fresh_execution_quote(
            "GOLD", "long"
        )
        short_ok, short_reason, short_quote = command._fresh_execution_quote(
            "GOLD", "short"
        )
        self.assertTrue(long_ok, long_reason)
        self.assertTrue(short_ok, short_reason)
        self.assertEqual(long_quote["price"], 100.2)
        self.assertEqual(short_quote["price"], 100.0)

        command._latest_quotes["GOLD"]["received_at_monotonic"] -= (
            entries.LATEST_EXECUTION_QUOTE_MAX_AGE_SEC + 1.0
        )
        stale_ok, stale_reason, _stale_quote = command._fresh_execution_quote(
            "GOLD", "long"
        )
        self.assertFalse(stale_ok)
        self.assertEqual(stale_reason, "pre_exec_stale_current_quote")

    def test_pre_execute_uses_two_sided_quote_and_rejects_a_lapsed_touch(self):
        command = entries.Command()
        observed = []
        command._daily_cache = {}
        command._recompute_live_signal = (
            lambda _signal, bid, ofr, **_kwargs: observed.append((bid, ofr))
            or {
                "side": "long",
                "entry": 101.0,
                "entry_trigger": 101.0,
                "stop": 99.0,
                "raw": {},
            }
        )
        command._record_valid_recompute = lambda *_args, **_kwargs: None
        command._has_consensus = lambda *_args, **_kwargs: True
        command._validate_live_signal_for_hit = lambda **_kwargs: (True, "", {})
        signal = {
            "epic": "GOLD",
            "side": "long",
            "entry": 101.0,
            "entry_trigger": 101.0,
            "stop": 99.0,
        }

        ok, reason, _live, info = command._pre_execute_revalidate(
            sid="watch",
            signal=signal,
            bid=99.8,
            ofr=100.0,
        )

        self.assertFalse(ok)
        self.assertEqual(reason, "pre_exec_trigger_not_hit")
        self.assertEqual(observed, [(99.8, 100.0)])
        self.assertEqual(info["quote_mid"], 99.9)

    def test_each_side_is_evaluated_at_its_preserved_touch_extreme(self):
        command = entries.Command()
        command._signals_lock = threading.Lock()
        command.debug = False
        command._signals_by_epic = {
            "GOLD": [
                {"signal_id": "long", "side": "long"},
                {"signal_id": "short", "side": "short"},
            ]
        }
        command._signal_is_dropped = lambda _sid: False
        command._tick_ts_ms = lambda value: int(value or 0)
        command._update_confirm_bar_from_tick = lambda *_args, **_kwargs: None
        command._today_bar = {}
        command._last_daily_refresh_at = {}
        command._seed_today_bar_from_daily = lambda *_args, **_kwargs: None
        observed = []

        def recompute(signal, bid, ask, **_kwargs):
            observed.append((signal["side"], bid, ask))
            return None

        command._recompute_live_signal = recompute
        merged = None
        for quote in (
            {"epic": "GOLD", "bid": 100.0, "ofr": 100.2, "timestamp": 1},
            {"epic": "GOLD", "bid": 98.0, "ofr": 98.2, "timestamp": 2},
            {"epic": "GOLD", "bid": 102.0, "ofr": 102.2, "timestamp": 3},
            {"epic": "GOLD", "bid": 101.0, "ofr": 101.2, "timestamp": 4},
        ):
            merged = merge_quote_payload(merged, quote)
        command._process_quote_message(
            json.dumps({"destination": "quote", "payload": merged})
        )
        self.assertEqual(observed, [("long", 102.0, 102.2), ("short", 98.0, 98.2)])

    def test_side_neutral_watchlist_checks_both_touch_extremes(self):
        command = entries.Command()
        command.debug = False
        command._signals_lock = threading.Lock()
        command._signals_by_epic = {"GOLD": [{"signal_id": "neutral", "side": ""}]}
        command._signal_is_dropped = lambda _sid: False
        command._tick_ts_ms = lambda value: int(value or 0)
        command._update_confirm_bar_from_tick = lambda *_args, **_kwargs: None
        command._today_bar = {}
        command._last_daily_refresh_at = {}
        command._seed_today_bar_from_daily = lambda *_args, **_kwargs: None
        observed = []
        command._recompute_live_signal = (
            lambda _signal, bid, ask, **_kwargs: observed.append((bid, ask))
        )

        merged = None
        for quote in (
            {"epic": "GOLD", "bid": 100.0, "ofr": 100.2, "timestamp": 1},
            {"epic": "GOLD", "bid": 98.0, "ofr": 98.2, "timestamp": 2},
            {"epic": "GOLD", "bid": 102.0, "ofr": 102.2, "timestamp": 3},
            {"epic": "GOLD", "bid": 101.0, "ofr": 101.2, "timestamp": 4},
        ):
            merged = merge_quote_payload(merged, quote)
        command._process_quote_message(
            json.dumps({"destination": "quote", "payload": merged})
        )
        self.assertIn((102.0, 102.2), observed)
        self.assertIn((98.0, 98.2), observed)

    def test_incremental_gate_reuses_recent_full_reference(self):
        command = entries.Command()
        command.debug = False
        command._reference_last_at = {}
        command._live_reference_cache = {}
        command._fast_gate_disabled_ids = set()
        command._last_debug_vals = {}
        index = pd.date_range("2026-01-01", periods=20, freq="D")
        frame = pd.DataFrame(
            {
                "open": [100.0] * 20,
                "high": [102.0] * 20,
                "low": [98.0] * 20,
                "close": [101.0] * 20,
                "volume": [1000.0] * 20,
            },
            index=index,
        )
        command._get_daily_df = lambda _epic: frame.copy()
        command._get_today_bar = lambda _epic, _mid, **_kwargs: {
            "date": date(2026, 1, 20),
            "open": 100.0,
            "high": 102.0,
            "low": 98.0,
            "close": 101.0,
            "volume": 1000.0,
            "volume_known": True,
        }
        command._apply_today_bar = lambda _frame, _bar: frame.copy()
        runner_calls = []

        def runner(*_args, **_kwargs):
            runner_calls.append(1)
            return {
                "signal_on_last_bar": True,
                "side": "long",
                "entry_trigger": 101.0,
                "entry": 101.0,
                "stop": 98.0,
                "entry_time": index[-1].isoformat(),
            }

        command._get_vse_runner = lambda: runner
        signal = {
            "signal_id": "watch",
            "epic": "GOLD",
            "side": "long",
            "signal": {
                "signal_id": "watch",
                "valid_date": "2026-01-20",
                "instrument": {"epic": "GOLD"},
                "side": "long",
            },
        }
        with (
            patch.object(entries, "_required_history_for_strategy", return_value=10),
            patch.object(
                entries,
                "_strategy_param_overrides",
                return_value={
                    "signal_block_prev_bar_opposite": False,
                },
            ),
            patch.object(
                entries,
                "live_entry_candidate",
                side_effect=[
                    {"candidate": True, "side": "long", "entry_trigger": 101.0},
                    {"candidate": True, "side": "long", "entry_trigger": 101.5},
                ],
            ),
        ):
            first = command._recompute_live_signal(
                signal, bid=101.0, ofr=101.2, use_fast_gate=True
            )
            second = command._recompute_live_signal(
                signal, bid=101.1, ofr=101.3, use_fast_gate=True
            )
        self.assertEqual(len(runner_calls), 1)
        self.assertEqual(first["entry_trigger"], 101.0)
        self.assertEqual(second["entry_trigger"], 101.5)

    def test_fast_gate_side_mismatch_fails_closed_and_disables_shortcut(self):
        command = entries.Command()
        command.debug = False
        command._reference_last_at = {}
        command._live_reference_cache = {}
        command._fast_gate_disabled_ids = set()
        command._last_debug_vals = {}
        index = pd.date_range("2026-01-01", periods=20, freq="D")
        frame = pd.DataFrame(
            {
                "open": [100.0] * 20,
                "high": [102.0] * 20,
                "low": [98.0] * 20,
                "close": [101.0] * 20,
                "volume": [1000.0] * 20,
            },
            index=index,
        )
        command._get_daily_df = lambda _epic: frame.copy()
        command._get_today_bar = lambda _epic, _mid, **_kwargs: {
            "date": date(2026, 1, 20),
            "open": 100.0,
            "high": 102.0,
            "low": 98.0,
            "close": 101.0,
            "volume": 1000.0,
            "volume_known": True,
        }
        command._apply_today_bar = lambda _frame, _bar: frame.copy()
        command._get_vse_runner = lambda: (
            lambda *_args, **_kwargs: {
                "signal_on_last_bar": True,
                "side": "short",
                "entry_trigger": 99.0,
                "entry": 99.0,
                "stop": 102.0,
                "entry_time": index[-1].isoformat(),
            }
        )
        signal = {
            "signal_id": "neutral-watch",
            "epic": "GOLD",
            "side": "",
            "signal": {
                "signal_id": "neutral-watch",
                "valid_date": "2026-01-20",
                "instrument": {"epic": "GOLD"},
            },
        }
        with (
            patch.object(entries, "_required_history_for_strategy", return_value=10),
            patch.object(
                entries,
                "_strategy_param_overrides",
                return_value={"signal_block_prev_bar_opposite": False},
            ),
            patch.object(
                entries,
                "live_entry_candidate",
                return_value={
                    "candidate": True,
                    "side": "long",
                    "entry_trigger": 101.0,
                },
            ),
        ):
            result = command._recompute_live_signal(
                signal, bid=100.0, ofr=100.2, use_fast_gate=True
            )

        self.assertIsNone(result)
        self.assertIn("neutral-watch", command._fast_gate_disabled_ids)
        self.assertNotIn("neutral-watch", command._live_reference_cache)


if __name__ == "__main__":
    unittest.main()
