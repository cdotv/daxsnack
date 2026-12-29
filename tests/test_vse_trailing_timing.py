import os
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from core.strategies import volume_second_entry as vse  # noqa: E402
from tools.vse_touch_confirm_support import (  # noqa: E402
    prepare_vse_touch_confirm_hourly_runtime,
)


class TestVseTrailingTiming(unittest.TestCase):
    @staticmethod
    def candles(*, evening_close=114.0, direction=1, side_prices=False):
        daily = pd.DataFrame(
            [
                [99, 102, 95, 100],
                [100, 105, 99, 104],
                [106, 109, 103, 108],
                [109, 115, 100, evening_close],
                [110, 116, 101, 112],
                [112, 117, 110, 116],
            ],
            columns=["open", "high", "low", "close"],
            index=pd.date_range("2024-01-01", periods=6, freq="D"),
            dtype=float,
        )
        rows = [
            ("2024-01-02 10:00", 100, 100.5, 99.8, 100.1),
            ("2024-01-02 11:00", 100.1, 100.5, 99, 99.5),
            ("2024-01-02 12:00", 99.5, 101.3, 99.3, 101),
            ("2024-01-02 23:00", 101, 105, 100, 104),
            ("2024-01-03 10:00", 106, 109, 103, 108),
            ("2024-01-04 09:00", 109, 110, 100, 109),
            ("2024-01-04 23:00", 109, 115, 105, evening_close),
            ("2024-01-05 10:00", 110, 116, 101, 112),
            ("2024-01-06 10:00", 112, 117, 110, 116),
        ]
        hourly = pd.DataFrame(
            [row[1:] for row in rows],
            columns=["open", "high", "low", "close"],
            index=pd.to_datetime([row[0] for row in rows]),
            dtype=float,
        )
        for frame in (daily, hourly):
            if direction < 0:
                original = frame.copy()
                frame["open"] = 200.0 - original.open
                frame["close"] = 200.0 - original.close
                frame["high"] = 200.0 - original.low
                frame["low"] = 200.0 - original.high
            if side_prices:
                frame["low_bid"] = frame.low - 0.1
                frame["high_ask"] = frame.high + 0.1
                frame["close_bid"] = frame.close - 0.1
                frame["close_ask"] = frame.close + 0.1
            frame["volume"] = 1000.0
        return daily, hourly

    def run_case(
        self,
        daily,
        hourly,
        *,
        direction=1,
        max_concurrent=1,
        source="frame",
        signal_positions=(0,),
        **overrides,
    ):
        entries = pd.Series(0, index=daily.index, dtype="int8")
        levels = pd.Series(np.nan, index=daily.index)
        for position in signal_positions:
            entries.iloc[position] = direction
            levels.iloc[position] = 100.0
        params = {
            "wma_period": 2,
            "htf_filter_mode": "off",
            "risk_pct": 0.01,
            "entry_on_touch": True,
            "entry_next_day_hourly": True,
            "entry_touch_confirm_resolution": "HOUR",
            "stop_atr_mult": 0.0,
            "impulse_atr_mult": 0.0,
            "signal_block_prev_bar_opposite": False,
            "trailing_stop_extreme": True,
            "trailing_update_anchor_body": True,
            "trailing_update_requires_full_body_and_entry_color": True,
            "max_hold_days": 99,
            "vol_exit_mode": "none",
            "require_positive_for_exits": False,
            "collect_equity_metrics": True,
            "max_concurrent": max_concurrent,
        }
        if source == "runtime":
            params["intraday_runtime"] = prepare_vse_touch_confirm_hourly_runtime(
                hourly
            )
        else:
            params["intraday_df"] = hourly
        params.update(overrides)
        with patch.object(vse, "_detect_entries", return_value=(entries, levels, {})):
            return vse._run_trades(daily, 10000.0, **params)

    def test_evening_confirmation_cannot_stop_out_the_same_morning(self):
        for direction in (1, -1):
            for concurrency in (1, 2):
                for source in ("frame", "runtime"):
                    with self.subTest(
                        direction=direction, concurrency=concurrency, source=source
                    ):
                        results = []
                        for evening_close in (114.0, 106.0):
                            daily, hourly = self.candles(
                                evening_close=evening_close, direction=direction
                            )
                            result = self.run_case(
                                daily,
                                hourly,
                                direction=direction,
                                max_concurrent=concurrency,
                                source=source,
                            )
                            self.assertEqual(result["trades"], 1)
                            self.assertGreaterEqual(
                                pd.Timestamp(result["trade_exit_times"][0]),
                                daily.index[4],
                            )
                            results.append(result)
                        # The confirmed adjustment is active the NEXT day, not lost.
                        self.assertEqual(
                            pd.Timestamp(results[0]["trade_exit_times"][0]),
                            daily.index[4],
                        )
                        self.assertEqual(
                            pd.Timestamp(results[1]["trade_exit_times"][0]),
                            daily.index[5],
                        )
                        self.assertAlmostEqual(results[0]["trade_pnls"][0], 100.0 / 3.0)

    def test_preexisting_stop_has_priority_over_later_confirmation(self):
        for direction in (1, -1):
            for concurrency in (1, 2):
                with self.subTest(direction=direction, concurrency=concurrency):
                    daily, hourly = self.candles(direction=direction)
                    column = "low" if direction > 0 else "high"
                    price = 98.0 if direction > 0 else 102.0
                    daily.loc[daily.index[3], column] = price
                    hourly.loc[pd.Timestamp("2024-01-04 09:00"), column] = price
                    result = self.run_case(
                        daily, hourly, direction=direction, max_concurrent=concurrency
                    )
                    self.assertEqual(
                        pd.Timestamp(result["trade_exit_times"][0]), daily.index[3]
                    )
                    # Stop 99 (101 for shorts) was already active. The future
                    # confirmation must not substitute stop 103 (97 for shorts).
                    self.assertAlmostEqual(result["trade_pnls"][0], -100.0 / 3.0)

    def test_ungated_prior_extreme_remains_available_at_start_of_bar(self):
        for direction in (1, -1):
            for concurrency in (1, 2):
                with self.subTest(direction=direction, concurrency=concurrency):
                    daily, hourly = self.candles(direction=direction)
                    result = self.run_case(
                        daily,
                        hourly,
                        direction=direction,
                        max_concurrent=concurrency,
                        trailing_update_anchor_body=False,
                        trailing_update_requires_full_body_and_entry_color=False,
                    )
                    self.assertEqual(
                        pd.Timestamp(result["trade_exit_times"][0]), daily.index[3]
                    )
                    self.assertAlmostEqual(result["trade_pnls"][0], 100.0 / 3.0)

    def test_body_gate_and_anchor_gate_each_require_a_completed_candle(self):
        for color_gate, anchor_gate in ((False, True), (True, False)):
            with self.subTest(color_gate=color_gate, anchor_gate=anchor_gate):
                daily, hourly = self.candles()
                result = self.run_case(
                    daily,
                    hourly,
                    trailing_update_anchor_body=anchor_gate,
                    trailing_update_requires_full_body_and_entry_color=color_gate,
                )
                self.assertEqual(
                    pd.Timestamp(result["trade_exit_times"][0]), daily.index[4]
                )

    def test_trailing_disabled_preserves_original_stop(self):
        for concurrency in (1, 2):
            with self.subTest(concurrency=concurrency):
                daily, hourly = self.candles()
                result = self.run_case(
                    daily,
                    hourly,
                    max_concurrent=concurrency,
                    trailing_stop_extreme=False,
                )
                self.assertEqual(
                    pd.Timestamp(result["trade_exit_times"][0]), daily.index[5]
                )
                self.assertAlmostEqual(result["trade_pnls"][0], 250.0)

    def test_bid_ask_extremes_are_used_without_retroactive_updates(self):
        for direction in (1, -1):
            for source in ("frame", "runtime"):
                with self.subTest(direction=direction, source=source):
                    daily, hourly = self.candles(direction=direction, side_prices=True)
                    result = self.run_case(
                        daily, hourly, direction=direction, source=source
                    )
                    self.assertEqual(
                        pd.Timestamp(result["trade_exit_times"][0]), daily.index[4]
                    )
                    self.assertAlmostEqual(result["trade_pnls"][0], 100.0 * 1.8 / 6.2)

    def test_delay_applies_to_confirmation_bar_not_execution_bar(self):
        for concurrency in (1, 2):
            with self.subTest(concurrency=concurrency):
                daily, hourly = self.candles()
                result = self.run_case(
                    daily,
                    hourly,
                    max_concurrent=concurrency,
                    trailing_start_delay_bars=2,
                )
                self.assertEqual(
                    pd.Timestamp(result["trade_exit_times"][0]), daily.index[5]
                )
                self.assertAlmostEqual(result["trade_pnls"][0], 250.0)

    def test_stop_exit_is_recorded_before_max_hold_in_concurrent_engine(self):
        daily, hourly = self.candles()
        for concurrency in (1, 2):
            with self.subTest(concurrency=concurrency):
                breached_daily, breached_hourly = daily.copy(), hourly.copy()
                breached_daily.loc[daily.index[3], "low"] = 94.0
                breached_hourly.loc[pd.Timestamp("2024-01-04 09:00"), "low"] = 94.0
                result = self.run_case(
                    breached_daily,
                    breached_hourly,
                    max_concurrent=concurrency,
                    trailing_stop_extreme=False,
                )
                self.assertEqual(
                    pd.Timestamp(result["trade_exit_times"][0]), daily.index[3]
                )
                self.assertAlmostEqual(result["trade_pnls"][0], -100.0)

    def test_daily_only_engine_also_waits_for_completed_confirmation(self):
        for direction in (1, -1):
            for concurrency in (1, 2):
                with self.subTest(direction=direction, concurrency=concurrency):
                    daily, hourly = self.candles(direction=direction)
                    result = self.run_case(
                        daily,
                        hourly,
                        direction=direction,
                        max_concurrent=concurrency,
                        signal_positions=(1,),
                        entry_on_touch=False,
                        entry_next_day_hourly=False,
                        intraday_df=None,
                    )
                    self.assertEqual(
                        pd.Timestamp(result["trade_exit_times"][0]), daily.index[4]
                    )
                    self.assertAlmostEqual(result["trade_pnls"][0], -20.0)

    def test_daily_fallback_for_missing_stop_hours_is_also_causal(self):
        for source in ("frame", "runtime"):
            with self.subTest(source=source):
                daily, hourly = self.candles()
                hourly = hourly.loc[hourly.index.normalize() != daily.index[3]]
                result = self.run_case(daily, hourly, source=source)
                self.assertEqual(
                    pd.Timestamp(result["trade_exit_times"][0]), daily.index[4]
                )
                self.assertAlmostEqual(result["trade_pnls"][0], 100.0 / 3.0)

    def test_first_rejected_body_gate_does_not_advance_anchor_or_crash(self):
        results = []
        for concurrency in (1, 2):
            daily, hourly = self.candles()
            daily.loc[daily.index[2], "close"] = 105.0
            hourly.loc[pd.Timestamp("2024-01-03 10:00"), "close"] = 105.0
            result = self.run_case(daily, hourly, max_concurrent=concurrency)
            self.assertEqual(
                pd.Timestamp(result["trade_exit_times"][0]), daily.index[4]
            )
            results.append(result)
        self.assertEqual(results[0]["trade_pnls"], results[1]["trade_pnls"])

    def test_two_positions_keep_independent_trailing_state(self):
        for direction in (1, -1):
            with self.subTest(direction=direction):
                daily, hourly = self.candles()
                additional = pd.DataFrame(
                    [
                        [106, 106.5, 105.8, 106.2, 1000],
                        [106.2, 106.5, 105, 105.5, 1000],
                        [105.5, 109, 103, 108, 1000],
                    ],
                    columns=hourly.columns,
                    index=pd.to_datetime(
                        [
                            "2024-01-03 09:00",
                            "2024-01-03 10:00",
                            "2024-01-03 11:00",
                        ]
                    ),
                )
                hourly = pd.concat(
                    [
                        hourly.loc[hourly.index.normalize() != daily.index[2]],
                        additional,
                    ]
                ).sort_index()
                if direction < 0:
                    for frame in (daily, hourly):
                        original = frame.copy()
                        frame["open"] = 200.0 - original.open
                        frame["close"] = 200.0 - original.close
                        frame["high"] = 200.0 - original.low
                        frame["low"] = 200.0 - original.high
                result = self.run_case(
                    daily,
                    hourly,
                    direction=direction,
                    max_concurrent=2,
                    signal_positions=(0, 1),
                )
                self.assertEqual(result["trades"], 2)
                self.assertEqual(result["wins"], 1)
                self.assertEqual(
                    [pd.Timestamp(ts) for ts in result["trade_exit_times"]],
                    [daily.index[4], daily.index[4]],
                )
                np.testing.assert_allclose(
                    result["trade_pnls"], [100.0 / 3.0, -500.0 / 9.0]
                )
                self.assertAlmostEqual(
                    result["end_capital"], 10000.0 + sum(result["trade_pnls"])
                )

    def test_gslo_clamp_and_premium_are_preserved(self):
        for direction in (1, -1):
            for concurrency in (1, 2):
                with self.subTest(direction=direction, concurrency=concurrency):
                    daily, hourly = self.candles(direction=direction)
                    column = "low" if direction > 0 else "high"
                    daily.loc[daily.index[5], column] = 98.0 if direction > 0 else 102.0
                    hourly.loc[pd.Timestamp("2024-01-06 10:00"), column] = daily.loc[
                        daily.index[5], column
                    ]
                    result = self.run_case(
                        daily,
                        hourly,
                        direction=direction,
                        max_concurrent=concurrency,
                        gslo_min_stop_pct=1.0,
                    )
                    entry_fill = 101.0 if direction > 0 else 99.0
                    expected_stop = entry_fill - direction * (
                        1.0 + vse.GSLO_DISTANCE_EPS
                    )
                    qty = 100.0 / 6.0
                    premium = qty * entry_fill * 0.01
                    self.assertEqual(
                        pd.Timestamp(result["trade_exit_times"][0]), daily.index[5]
                    )
                    self.assertEqual(result["gslo_premium_trades"], 1)
                    self.assertAlmostEqual(result["gslo_premium_paid"], premium)
                    self.assertAlmostEqual(
                        result["trade_pnls"][0],
                        (expected_stop - entry_fill) * direction * qty - premium,
                    )

    def test_later_candles_cannot_change_an_already_stopped_trade(self):
        daily, hourly = self.candles()
        baseline = self.run_case(daily, hourly)
        mutated_daily, mutated_hourly = daily.copy(), hourly.copy()
        for frame in (mutated_daily, mutated_hourly):
            frame.loc[
                frame.index >= daily.index[5], ["open", "high", "low", "close"]
            ] *= 4.0
        mutated = self.run_case(mutated_daily, mutated_hourly)
        for key in (
            "trade_entry_times",
            "trade_exit_times",
            "trade_pnls",
            "end_capital",
        ):
            self.assertEqual(baseline[key], mutated[key], key)
        np.testing.assert_allclose(
            baseline["equity_curve"][:5], mutated["equity_curve"][:5]
        )

    def test_daily_equity_is_not_realized_at_a_retroactive_stop(self):
        daily, hourly = self.candles()
        result = self.run_case(daily, hourly)
        # The Jan 4 morning never hit the then-active stop 99. Mark to its
        # close 114, and realize the newly active stop 103 only on Jan 5.
        self.assertAlmostEqual(result["equity_curve"][3], 10000.0 + 1300.0 / 6.0)
        self.assertAlmostEqual(result["equity_curve"][4], 10000.0 + 100.0 / 3.0)

    def test_live_recommendation_at_close_matches_next_bar_stop(self):
        import django

        django.setup()
        from core.management.commands.monitor_vse_exits import (
            _compute_backtest_like_trailing_stop,
        )

        for direction in (1, -1):
            with self.subTest(direction=direction):
                daily, hourly = self.candles(direction=direction)
                entry_fill = 101.0 if direction > 0 else 99.0
                recommendation = _compute_backtest_like_trailing_stop(
                    daily.iloc[1:4],
                    side="long" if direction > 0 else "short",
                    entry_price=entry_fill,
                    base_stop=95.0 if direction > 0 else 105.0,
                    overrides={
                        "trailing_update_anchor_body": True,
                        "trailing_update_requires_full_body_and_entry_color": True,
                    },
                )
                result = self.run_case(daily, hourly, direction=direction)
                inferred_exit = entry_fill + direction * result["trade_pnls"][0] / (
                    100.0 / 6.0
                )
                self.assertAlmostEqual(inferred_exit, recommendation)
                self.assertEqual(
                    pd.Timestamp(result["trade_exit_times"][0]), daily.index[4]
                )

    def test_weekends_do_not_add_an_extra_trailing_session(self):
        daily, hourly = self.candles()
        old_index = daily.index.copy()
        daily.index = pd.bdate_range("2024-01-04", periods=len(daily))
        date_map = dict(zip(old_index, daily.index))
        hourly.index = pd.DatetimeIndex(
            [date_map[ts.normalize()] + (ts - ts.normalize()) for ts in hourly.index]
        )
        result = self.run_case(daily, hourly, skip_weekends=True)
        self.assertEqual(
            pd.Timestamp(result["trade_entry_times"][0]).normalize(), daily.index[1]
        )
        self.assertEqual(pd.Timestamp(result["trade_exit_times"][0]), daily.index[4])
        self.assertAlmostEqual(result["trade_pnls"][0], 100.0 / 3.0)

    def test_utc_aware_hourly_input_matches_naive_utc(self):
        for source in ("frame", "runtime"):
            with self.subTest(source=source):
                daily, hourly = self.candles()
                naive = self.run_case(daily, hourly, source=source)
                hourly.index = hourly.index.tz_localize("UTC").tz_convert(
                    "Europe/Berlin"
                )
                aware = self.run_case(daily, hourly, source=source)
                self.assertEqual(naive["trade_exit_times"], aware["trade_exit_times"])
                self.assertEqual(naive["trade_pnls"], aware["trade_pnls"])

    def test_nonfinite_confirmation_does_not_tighten_stop(self):
        for concurrency in (1, 2):
            with self.subTest(concurrency=concurrency):
                daily, hourly = self.candles()
                # Jan 4's unknown body cannot justify stop 103 on Jan 5.
                daily.loc[daily.index[3], "close"] = np.nan
                result = self.run_case(daily, hourly, max_concurrent=concurrency)
                self.assertEqual(
                    pd.Timestamp(result["trade_exit_times"][0]), daily.index[5]
                )
                self.assertAlmostEqual(result["trade_pnls"][0], 250.0)
