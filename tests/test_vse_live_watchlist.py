import json
import os
import tempfile
import threading
import unittest
from contextlib import ExitStack
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from core.management.commands import setup_of_the_day as setup_cmd  # noqa: E402
from core.management.commands import stream_vse_entries as stream  # noqa: E402


def _init_stream_command(tmpdir: str) -> stream.Command:
    data_dir = os.path.join(tmpdir, "data")
    os.makedirs(data_dir, exist_ok=True)
    cmd = stream.Command()
    cmd.base_dir = tmpdir
    cmd.setup_path = os.path.join(data_dir, "setup_of_the_day.json")
    cmd.open_path = os.path.join(data_dir, "open_trades.json")
    cmd.touch_state_path = os.path.join(data_dir, stream.SECOND_ENTRY_STATE_FILENAME)
    cmd.telemetry_path = os.path.join(data_dir, stream.STREAM_TELEMETRY_FILENAME)
    cmd.epic_filter = set()
    cmd.dry_run = True
    cmd.debug = False
    cmd._signals_lock = threading.Lock()
    cmd._signals_by_epic = {}
    cmd._signals_by_id = {}
    cmd._health_lock = threading.Lock()
    cmd._signal_health = {}
    cmd._touch_lock = threading.Lock()
    cmd._touch_state = {}
    cmd._telemetry_lock = threading.Lock()
    cmd._telemetry_last_emit = {}
    cmd._log_lock = threading.Lock()
    cmd._log_last_day = {}
    cmd._confirm_bar_lock = threading.Lock()
    cmd._confirm_bar_current = {}
    cmd._confirm_bar_closed = {}
    cmd._confirm_api_hydrate_ts = {}
    cmd._daily_cache = {}
    cmd._today_bar = {}
    cmd._last_daily_refresh_at = {}
    cmd._last_debug_vals = {}
    cmd._last_active_summary = None
    cmd._no_signals_logged = False
    return cmd


class TestVseLiveWatchlist(unittest.TestCase):
    def test_setup_sharpe_gate_is_one(self) -> None:
        self.assertEqual(setup_cmd.MIN_SETUP_SHARPE, 1.0)

    def test_strategy_overlay_preserves_false_prev_bar_sweep_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = os.path.join(tmpdir, "data")
            os.makedirs(data_dir, exist_ok=True)
            with open(
                os.path.join(data_dir, "overrides_custom.json"), "w", encoding="utf-8"
            ) as f:
                json.dump(
                    {
                        "volume second entry": {
                            "UNIUSD": {
                                "signal_block_prev_bar_opposite": False,
                                "entry_volume_filter_mode": "none",
                            }
                        }
                    },
                    f,
                )

            with patch.object(setup_cmd, "_repo_root", return_value=tmpdir):
                params = setup_cmd._strategy_param_overrides(
                    "Volume Second Entry",
                    epic="UNIUSD",
                    symbol="UNI/USD",
                )

            self.assertIs(params["signal_block_prev_bar_opposite"], False)

    def test_setup_respects_false_prev_bar_opposite_sweep_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = os.path.join(tmpdir, "data")
            os.makedirs(data_dir, exist_ok=True)
            best_path = os.path.join(data_dir, "best_strategies.json")
            with open(best_path, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {
                            "symbol": "UNI/USD",
                            "epic": "UNIUSD",
                            "strategy": "Volume Second Entry",
                        }
                    ],
                    f,
                )

            idx = pd.date_range("2026-04-01", periods=20, freq="D")
            day_df = pd.DataFrame(
                {
                    "open": [90.0 + i for i in range(20)],
                    "high": [92.0 + i for i in range(20)],
                    "low": [89.0 + i for i in range(20)],
                    "close": [91.0 + i for i in range(20)],
                    "volume": [1000.0] * 20,
                },
                index=idx,
            )
            call = {}

            def fake_runner(df, capital, name, debug=False, **kwargs):
                call["kwargs"] = dict(kwargs)
                return {
                    "signal_on_last_bar": True,
                    "side": "long",
                    "entry": 110.0,
                    "entry_trigger": 110.0,
                    "stop": 100.0,
                    "entry_time": df.index[-1].isoformat(),
                    "signal_block_prev_bar_opposite": kwargs.get(
                        "signal_block_prev_bar_opposite"
                    ),
                    "sharpe": 3.0,
                    "win_rate": 0.70,
                    "ann_return": 30.0,
                    "end_capital": 11200.0,
                    "trades": 40,
                }

            overrides = {
                "signal_block_prev_bar_opposite": False,
                "entry_volume_filter_mode": "none",
                "skip_weekends": False,
                "wma_period": 3,
                "htf_filter_mode": "off",
            }
            old_no_emails = os.environ.get("SETUP_NO_EMAILS")
            os.environ["SETUP_NO_EMAILS"] = "1"
            try:
                with ExitStack() as stack:
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "dj_settings", SimpleNamespace(BASE_DIR=tmpdir)
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "get_registry",
                            return_value={"Volume Second Entry": fake_runner},
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "build_instrument_universe",
                            return_value=[
                                {
                                    "symbol": "UNI/USD",
                                    "name": "Uniswap",
                                    "epic": "UNIUSD",
                                }
                            ],
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "get_token_headers_with_retry", return_value={}
                        )
                    )
                    stack.enter_context(
                        patch.object(setup_cmd, "get_token_headers", return_value={})
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "fetch_last_n_day_candles", return_value=day_df
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_merge_with_cache",
                            side_effect=lambda epic, df, resolution="DAY": df,
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_maybe_merge_partial_today",
                            side_effect=lambda df, *args, **kwargs: df,
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "build_vse_scored_frame",
                            side_effect=lambda df, score_bars, warmup_bars: (df, None),
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "_required_history_for_strategy", return_value=5
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_strategy_param_overrides",
                            return_value=overrides,
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_apply_vse_touch_confirm_hourly_setup_runtime",
                            side_effect=lambda epic, df, kwargs: (kwargs, True, None),
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_build_vse_recent_overlay_setup_summary",
                            return_value={},
                        )
                    )
                    stack.enter_context(
                        patch(
                            "tools.vse_selection_support.recent_overlay_setup_decision",
                            return_value=(
                                True,
                                {"applied": False, "passed": True, "reason": "test"},
                            ),
                        )
                    )
                    stack.enter_context(
                        patch(
                            "tools.vse_selection_support.recent_overlay_setup_adjusted_sharpe",
                            side_effect=lambda sharpe, summary, epic: sharpe,
                        )
                    )
                    stack.enter_context(
                        patch(
                            "tools.vse_stats_support.get_model_acceptance_record",
                            return_value={"passed": True},
                        )
                    )
                    setup_cmd.Command().handle(
                        best_path=best_path,
                        fetch_max=30,
                        capital=10000.0,
                        debug=False,
                        preview_only=False,
                        next_day_touch=False,
                        use_instrument_gate=False,
                        instrument_gate_path=os.path.join(
                            data_dir, "instrument_gate.json"
                        ),
                        emails_only=False,
                        universe="UNIUSD",
                        send_email=False,
                    )
            finally:
                if old_no_emails is None:
                    os.environ.pop("SETUP_NO_EMAILS", None)
                else:
                    os.environ["SETUP_NO_EMAILS"] = old_no_emails

            setup_path = os.path.join(data_dir, "setup_of_the_day.json")
            with open(setup_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            best = payload["best"]
            self.assertEqual(best["instrument"]["epic"], "UNIUSD")
            self.assertEqual(best["side"], "long")
            self.assertIs(call["kwargs"]["signal_block_prev_bar_opposite"], False)
            self.assertIs(best["raw"]["signal_block_prev_bar_opposite"], False)

    def test_setup_next_day_touch_writes_frozen_daily_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = os.path.join(tmpdir, "data")
            os.makedirs(data_dir, exist_ok=True)
            best_path = os.path.join(data_dir, "best_strategies.json")
            with open(best_path, "w", encoding="utf-8") as f:
                json.dump(
                    [
                        {
                            "symbol": "UNI/USD",
                            "epic": "UNIUSD",
                            "strategy": "Volume Second Entry",
                        }
                    ],
                    f,
                )

            idx = pd.date_range(end="2026-04-20", periods=440, freq="D")
            day_df = pd.DataFrame(
                {
                    "open": 109.0,
                    "high": 111.0,
                    "low": 108.0,
                    "close": 110.0,
                    "volume": 1000.0,
                },
                index=idx,
            )

            def fake_runner(df, capital, name, debug=False, **kwargs):
                # One gain on the first scored day. Including 260 warm-up days
                # would push the unadjusted Sharpe below the 1.0 floor.
                self.assertEqual(len(df), 440)
                self.assertEqual(kwargs["start_date"], idx[-180])
                return {
                    "signal_on_last_bar": True,
                    "signal_frozen": True,
                    "side": "long",
                    "entry": 110.0,
                    "entry_trigger": 110.0,
                    "stop": 100.0,
                    "structural_stop": 101.0,
                    "signal_atr": 4.0,
                    "signal_atr_period": 14,
                    "signal_atr_mult": 1.0,
                    "signal_date": df.index[-1].date().isoformat(),
                    "entry_time": df.index[-1].isoformat(),
                    "equity_index": [ts.isoformat() for ts in df.index],
                    "equity_curve": [capital] * 260 + [capital * 1.01] * 180,
                    "sharpe": (252 / 439) ** 0.5,
                    "trades": 1,
                    "wins": 1,
                    "trade_entry_times": [idx[-180].isoformat()],
                }

            recent_summary = {
                "recent_overlay_available": True,
                "recent_overlay_score": 1.0,
                "recent_short_used": True,
                "recent_short_trades": 5,
                "recent_short_sharpe": 3.0,
                "recent_short_effective_sharpe": 3.0,
                "recent_short_coverage": 1.0,
            }
            old_no_emails = os.environ.get("SETUP_NO_EMAILS")
            os.environ["SETUP_NO_EMAILS"] = "1"
            try:
                with ExitStack() as stack:
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "dj_settings", SimpleNamespace(BASE_DIR=tmpdir)
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "get_registry",
                            return_value={"Volume Second Entry": fake_runner},
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "build_instrument_universe",
                            return_value=[
                                {
                                    "symbol": "UNI/USD",
                                    "name": "Uniswap",
                                    "epic": "UNIUSD",
                                }
                            ],
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "get_token_headers_with_retry", return_value={}
                        )
                    )
                    stack.enter_context(
                        patch.object(setup_cmd, "get_token_headers", return_value={})
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "fetch_last_n_day_candles", return_value=day_df
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_merge_with_cache",
                            side_effect=lambda epic, df, resolution="DAY": df,
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_maybe_merge_partial_today",
                            side_effect=lambda df, *args, **kwargs: df,
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd, "_strategy_param_overrides", return_value={}
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_apply_vse_touch_confirm_hourly_setup_runtime",
                            side_effect=lambda epic, df, kwargs: (
                                dict(
                                    kwargs,
                                    entry_on_touch=True,
                                    record_entry_trigger=True,
                                ),
                                True,
                                None,
                            ),
                        )
                    )
                    stack.enter_context(
                        patch.object(
                            setup_cmd,
                            "_build_vse_recent_overlay_setup_summary",
                            return_value=recent_summary,
                        )
                    )
                    stack.enter_context(
                        patch(
                            "tools.vse_stats_support.get_model_acceptance_record",
                            return_value={"passed": True},
                        )
                    )
                    setup_cmd.Command().handle(
                        best_path=best_path,
                        fetch_max=30,
                        capital=10000.0,
                        debug=False,
                        preview_only=False,
                        next_day_touch=True,
                        use_instrument_gate=False,
                        instrument_gate_path=os.path.join(
                            data_dir, "instrument_gate.json"
                        ),
                        emails_only=False,
                        universe="UNIUSD",
                        send_email=False,
                    )
            finally:
                if old_no_emails is None:
                    os.environ.pop("SETUP_NO_EMAILS", None)
                else:
                    os.environ["SETUP_NO_EMAILS"] = old_no_emails

            setup_path = os.path.join(data_dir, "setup_of_the_day.json")
            with open(setup_path, "r", encoding="utf-8") as f:
                payload = json.load(f)
            best = payload["best"]
            self.assertTrue(best["next_day_touch"])
            self.assertTrue(best["watchlist"])
            self.assertEqual(best["execution_mode"], "vse_live_watchlist")
            self.assertTrue(best["frozen_daily_signal"])
            self.assertAlmostEqual(best["scores"]["sharpe"], (252 / 180) ** 0.5)
            self.assertEqual(best["raw"]["score_bars"], 180)
            self.assertEqual(best["raw"]["warmup_bars"], 260)
            self.assertEqual(best["side"], "long")
            self.assertEqual(best["entry"], 110.0)
            self.assertEqual(best["entry_trigger"], 110.0)
            self.assertEqual(best["stop"], 100.0)
            self.assertEqual(best["structural_stop"], 101.0)
            self.assertEqual(best["signal_atr"], 4.0)
            self.assertEqual(best["signal_date"], "2026-04-20")
            self.assertEqual(best["valid_date"], "2026-04-21")
            self.assertEqual(best["watch_id"], "UNIUSD:watch:2026-04-21")
            self.assertEqual(best["signal_id"], best["watch_id"])

    def test_signal_id_for_side_neutral_watchlist(self) -> None:
        today = datetime.utcnow().date().isoformat()
        sig = {
            "next_day_touch": True,
            "valid_date": today,
            "instrument": {"epic": "uniusd"},
            "side": None,
        }
        self.assertEqual(stream._signal_id_for(sig), f"UNIUSD:watch:{today}")

        sig["watch_id"] = f"UNIUSD:watch:{today}:custom"
        self.assertEqual(stream._signal_id_for(sig), f"UNIUSD:watch:{today}:custom")

    def test_refresh_signals_tracks_frozen_watchlist(self) -> None:
        today = datetime.utcnow().date().isoformat()
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = _init_stream_command(tmpdir)
            payload = {
                "next_day_touch": True,
                "candidates": [
                    {
                        "next_day_touch": True,
                        "frozen_daily_signal": True,
                        "execution_mode": "vse_live_watchlist",
                        "watchlist": True,
                        "signal_id": f"UNIUSD:watch:{today}",
                        "watch_id": f"UNIUSD:watch:{today}",
                        "valid_date": today,
                        "valid_from_utc": f"{today}T00:00:00+00:00",
                        "valid_to_utc": f"{today}T23:59:59+00:00",
                        "instrument": {"epic": "UNIUSD", "symbol": "UNI/USD"},
                        "strategy": "Volume Second Entry",
                        "side": "long",
                        "entry_trigger": 105.0,
                        "entry": 105.0,
                        "stop": 95.0,
                    }
                ],
            }
            with open(cmd.setup_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)

            with patch.object(cmd, "_hydrate_confirm_bars", return_value=None):
                cmd._refresh_signals()

            self.assertIn("UNIUSD", cmd._signals_by_epic)
            tracked = cmd._signals_by_epic["UNIUSD"][0]
            self.assertEqual(tracked["signal_id"], f"UNIUSD:watch:{today}")
            self.assertEqual(tracked["side"], "long")

    def test_recompute_live_signal_uses_frozen_daily_values(self) -> None:
        today = datetime.utcnow().date().isoformat()
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = _init_stream_command(tmpdir)
            idx = pd.date_range(
                end=pd.Timestamp.utcnow().normalize() - pd.Timedelta(days=1),
                periods=8,
                freq="D",
            )
            cmd._daily_cache["UNIUSD"] = pd.DataFrame(
                {
                    "open": [90.0, 91.0, 92.0, 93.0, 94.0, 95.0, 96.0, 97.0],
                    "high": [92.0, 93.0, 94.0, 95.0, 96.0, 97.0, 98.0, 99.0],
                    "low": [88.0, 89.0, 90.0, 91.0, 92.0, 93.0, 94.0, 95.0],
                    "close": [91.0, 92.0, 93.0, 94.0, 95.0, 96.0, 97.0, 98.0],
                    "volume": [1000.0] * 8,
                },
                index=idx,
            )
            wrapper = {
                "signal_id": f"UNIUSD:watch:{today}",
                "epic": "UNIUSD",
                "side": "long",
                "signal": {
                    "next_day_touch": True,
                    "frozen_daily_signal": True,
                    "execution_mode": "vse_live_watchlist",
                    "signal_id": f"UNIUSD:watch:{today}",
                    "watch_id": f"UNIUSD:watch:{today}",
                    "valid_date": today,
                    "instrument": {"epic": "UNIUSD", "symbol": "UNI/USD"},
                    "strategy": "Volume Second Entry",
                    "side": "long",
                    "entry_trigger": 105.0,
                    "entry": 105.0,
                    "stop": 95.0,
                },
            }

            call = {}

            def fake_runner(df, capital, name, debug=False, **kwargs):
                call["df"] = df.copy()
                call["kwargs"] = dict(kwargs)
                return {
                    "signal_on_last_bar": True,
                    "side": "long",
                    "entry_trigger": 105.0,
                    "entry": 105.0,
                    "stop": 95.0,
                    "entry_time": df.index[-1].isoformat(),
                    "risk_pct": 0.01,
                }

            cmd._get_vse_runner = lambda: fake_runner
            with patch(
                "core.management.commands.stream_vse_entries._strategy_param_overrides",
                return_value={},
            ):
                with patch(
                    "core.management.commands.stream_vse_entries._required_history_for_strategy",
                    return_value=3,
                ):
                    with patch(
                        "core.management.commands.stream_vse_entries._prev_bar_opposite_color",
                        return_value=True,
                    ):
                        live = cmd._recompute_live_signal(wrapper, bid=101.0, ofr=101.2)

            self.assertIsNotNone(live)
            assert live is not None
            self.assertEqual(live["signal_id"], f"UNIUSD:watch:{today}")
            self.assertEqual(live["watch_id"], f"UNIUSD:watch:{today}")
            self.assertEqual(live["live_signal_id"], f"UNIUSD:long:{today}")
            self.assertEqual(live["side"], "long")
            self.assertEqual(live["entry_trigger"], 105.0)
            self.assertEqual(live["stop"], 95.0)
            self.assertEqual(call, {})

    def test_recompute_live_signal_skips_prev_bar_guard_when_sweep_flag_false(
        self,
    ) -> None:
        today = datetime.utcnow().date().isoformat()
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = _init_stream_command(tmpdir)
            idx = pd.date_range(
                end=pd.Timestamp.utcnow().normalize() - pd.Timedelta(days=1),
                periods=8,
                freq="D",
            )
            # Match the absent file in this fixture so the stream does not
            # discard the synthetic frame and read an operator's candle cache.
            cmd._daily_cache_signature = {"UNIUSD": (0, 0)}
            cmd._daily_cache["UNIUSD"] = pd.DataFrame(
                {
                    "open": [90.0 + i for i in range(8)],
                    "high": [92.0 + i for i in range(8)],
                    "low": [88.0 + i for i in range(8)],
                    "close": [91.0 + i for i in range(8)],
                    "volume": [1000.0] * 8,
                },
                index=idx,
            )
            wrapper = {
                "signal_id": f"UNIUSD:watch:{today}",
                "epic": "UNIUSD",
                "side": "",
                "signal": {
                    "next_day_touch": True,
                    "execution_mode": "vse_live_watchlist",
                    "signal_id": f"UNIUSD:watch:{today}",
                    "watch_id": f"UNIUSD:watch:{today}",
                    "valid_date": today,
                    "instrument": {"epic": "UNIUSD", "symbol": "UNI/USD"},
                    "strategy": "Volume Second Entry",
                    "side": None,
                },
            }
            call = {}

            def fake_runner(df, capital, name, debug=False, **kwargs):
                call["kwargs"] = dict(kwargs)
                return {
                    "signal_on_last_bar": True,
                    "side": "long",
                    "entry_trigger": 105.0,
                    "entry": 105.0,
                    "stop": 95.0,
                    "entry_time": df.index[-1].isoformat(),
                    "risk_pct": 0.01,
                }

            cmd._get_vse_runner = lambda: fake_runner
            overrides = {
                "signal_block_prev_bar_opposite": False,
                "entry_volume_filter_mode": "none",
            }
            with patch(
                "core.management.commands.stream_vse_entries._strategy_param_overrides",
                return_value=overrides,
            ):
                with patch(
                    "core.management.commands.stream_vse_entries._required_history_for_strategy",
                    return_value=3,
                ):
                    with patch(
                        "core.management.commands.stream_vse_entries._prev_bar_opposite_color",
                        return_value=False,
                    ) as prev_guard:
                        live = cmd._recompute_live_signal(wrapper, bid=101.0, ofr=101.2)

            self.assertIsNotNone(live)
            self.assertIs(call["kwargs"]["signal_block_prev_bar_opposite"], False)
            prev_guard.assert_not_called()

    def test_refresh_signals_rejects_legacy_dynamic_watch(self) -> None:
        today = datetime.utcnow().date().isoformat()
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = _init_stream_command(tmpdir)
            payload = {
                "candidates": [
                    {
                        "next_day_touch": True,
                        "valid_date": today,
                        "instrument": {"epic": "UNIUSD"},
                        "side": None,
                    }
                ]
            }
            with open(cmd.setup_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)

            with patch.object(cmd, "_hydrate_confirm_bars", return_value=None):
                cmd._refresh_signals()

            self.assertEqual(cmd._signals_by_epic, {})

    def test_closed_hourly_stop_invalidation_cancels_frozen_setup(self) -> None:
        today = datetime.utcnow().date().isoformat()
        valid_from = f"{today}T00:00:00+00:00"
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = _init_stream_command(tmpdir)
            start_ms = int(pd.Timestamp(valid_from).timestamp() * 1000)
            cmd._confirm_bar_closed["UNIUSD"] = [
                {
                    "start_ms": start_ms,
                    "open": 100.0,
                    "high": 101.0,
                    "low": 96.0,
                    "low_bid": 94.5,
                    "close": 100.5,
                }
            ]

            status, info = cmd._advance_second_entry_confirmation(
                sid=f"UNIUSD:watch:{today}",
                epic_key="UNIUSD",
                side="long",
                hit=False,
                px=100.0,
                stop_val=95.0,
                ts_ms=start_ms + 3_600_000,
                cancel_on_stop=True,
                valid_from_utc=valid_from,
            )

            self.assertEqual(status, "reject_stop_invalidated")
            self.assertEqual(info["stop_extreme"], 94.5)

    def test_pre_execute_frozen_signal_does_not_reopen_daily_filters(self) -> None:
        today = datetime.utcnow().date().isoformat()
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = _init_stream_command(tmpdir)
            signal = {
                "next_day_touch": True,
                "frozen_daily_signal": True,
                "valid_date": today,
                "signal_date": today,
                "signal_id": f"UNIUSD:watch:{today}",
                "watch_id": f"UNIUSD:watch:{today}",
                "instrument": {"epic": "UNIUSD"},
                "epic": "UNIUSD",
                "side": "long",
                "entry": 105.0,
                "entry_trigger": 105.0,
                "stop": 95.0,
                "raw": {},
            }
            with (
                patch.object(cmd, "_record_valid_recompute", return_value=None),
                patch.object(cmd, "_has_consensus", return_value=True),
                patch.object(
                    cmd,
                    "_regime_filter_ok",
                    side_effect=AssertionError("daily regime reopened"),
                ),
                patch.object(
                    cmd,
                    "_htf_trend_ok",
                    side_effect=AssertionError("daily trend reopened"),
                ),
            ):
                ok, reason, live, info = cmd._pre_execute_revalidate(
                    sid=signal["signal_id"],
                    signal=signal,
                    bid=100.0,
                    ofr=100.2,
                )

            self.assertTrue(ok)
            self.assertEqual(reason, "")
            self.assertTrue(live["frozen_daily_signal"])
            self.assertTrue(info["frozen_daily_signal"])

    def test_pre_execute_frozen_signal_rejects_stop_cross_after_confirmation(
        self,
    ) -> None:
        today = datetime.utcnow().date().isoformat()
        with tempfile.TemporaryDirectory() as tmpdir:
            cmd = _init_stream_command(tmpdir)
            signal = {
                "next_day_touch": True,
                "frozen_daily_signal": True,
                "valid_date": today,
                "signal_date": today,
                "signal_id": f"UNIUSD:watch:{today}",
                "watch_id": f"UNIUSD:watch:{today}",
                "instrument": {"epic": "UNIUSD"},
                "epic": "UNIUSD",
                "side": "long",
                "entry": 105.0,
                "entry_trigger": 105.0,
                "stop": 95.0,
                "raw": {},
            }

            ok, reason, live, info = cmd._pre_execute_revalidate(
                sid=signal["signal_id"],
                signal=signal,
                bid=94.9,
                ofr=95.1,
            )

            self.assertFalse(ok)
            self.assertEqual(reason, "pre_exec_stop_invalidated_before_entry")
            self.assertIsNotNone(live)
            self.assertEqual(info["stop_quote"], 94.9)
            self.assertEqual(info["stop"], 95.0)


if __name__ == "__main__":
    unittest.main()
