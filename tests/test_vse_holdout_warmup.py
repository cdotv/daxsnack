import math
import os
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from core.strategies import volume_second_entry as vse  # noqa: E402
from tools import vse_stats_support as stats  # noqa: E402
from tools.vse_touch_confirm_support import (  # noqa: E402
    prepare_vse_touch_confirm_hourly_runtime,
)


class TestVseHoldoutWarmup(unittest.TestCase):
    @staticmethod
    def frame(n=330, *, tz=None):
        index = pd.date_range("2024-01-01", periods=n, freq="D", tz=tz)
        close = np.linspace(100.0, 130.0, n)
        return pd.DataFrame(
            {
                "open": close - 0.2,
                "high": close + 1.0,
                "low": close - 1.0,
                "close": close,
                "volume": np.full(n, 1000.0),
            },
            index=index,
        )

    @staticmethod
    def result(frame, equity):
        return {
            "equity_index": [ts.isoformat() for ts in frame.index],
            "equity_curve": list(equity),
            "trades": 0,
            "trade_entry_times": [],
            "in_market_bars": 2,
            "sharpe": 999.0,
            "ann_return": 999.0,
            "total_return": 999.0,
            "max_drawdown_pct": 999.0,
        }

    def test_scores_only_holdout_and_preserves_first_day_return(self):
        frame = self.frame(8)
        raw = self.result(frame, [10000.0] * 5 + [9500.0, 10450.0, 10450.0])
        with patch.object(stats, "_runner_for_vse", return_value=lambda **_kw: raw):
            result = stats.run_vse_full_metrics(
                "BTCUSD",
                frame,
                {},
                capital=10000.0,
                risk=0.01,
                signal_block=False,
                score_start_date=frame.index[5],
            )
        self.assertEqual(result["score_bars"], 3)
        self.assertEqual(result["warmup_bars"], 5)
        self.assertEqual(len(result["equity_index"]), 3)
        returns = stats.daily_returns_from_result(result)
        np.testing.assert_allclose(returns, [-0.05, 0.10, 0.0], atol=1e-12)
        self.assertEqual(returns.index[0], frame.index[5])
        self.assertAlmostEqual(stats.total_return_pct_from_result(result), 4.5)
        self.assertAlmostEqual(result["total_return"], 4.5)
        self.assertAlmostEqual(result["end_capital"], 10450.0)
        self.assertAlmostEqual(result["max_drawdown_pct"], -5.0)
        self.assertAlmostEqual(result["ann_return"], (1.045 ** (252 / 3) - 1) * 100)
        self.assertAlmostEqual(
            result["sharpe"], returns.mean() / returns.std() * math.sqrt(252)
        )
        self.assertAlmostEqual(
            result["vol_annualized_pct"], returns.std() * math.sqrt(252) * 100
        )
        self.assertAlmostEqual(result["time_in_market_frac"], 2 / 3)
        self.assertAlmostEqual(
            result["bh_return"], (frame.close.iloc[-1] / frame.close.iloc[5] - 1) * 100
        )
        self.assertEqual(raw["sharpe"], 999.0)  # Caller-owned output is not mutated.

    def test_warmup_length_does_not_change_metrics_or_observation_count(self):
        scored = self.frame(300).tail(3)
        outputs = []
        for prefix_size in (0, 40, 260):
            full = self.frame(300).tail(prefix_size + 3)
            raw = self.result(
                full, [10000.0] * prefix_size + [9900.0, 10000.0, 10200.0]
            )
            outputs.append(stats._score_vse_window(raw, scored, capital=10000.0))
        for key in (
            "sharpe",
            "ann_return",
            "max_drawdown_pct",
            "total_return",
            "equity_curve",
        ):
            self.assertEqual(outputs[0][key], outputs[1][key], key)
            self.assertEqual(outputs[0][key], outputs[2][key], key)
        self.assertEqual(len(stats.daily_returns_from_result(outputs[2])), 3)

    def test_one_scored_day_keeps_its_loss_and_drawdown(self):
        frame = self.frame(3)
        result = stats._score_vse_window(
            self.result(frame, [10000.0, 10000.0, 9900.0]),
            frame.tail(1),
            capital=10000.0,
        )
        self.assertEqual(len(stats.daily_returns_from_result(result)), 1)
        self.assertAlmostEqual(stats.total_return_pct_from_result(result), -1.0)
        self.assertAlmostEqual(result["max_drawdown_pct"], -1.0)
        self.assertEqual(result["sharpe"], 0.0)

    def test_legacy_results_keep_existing_return_convention(self):
        frame = self.frame(3)
        result = self.result(frame, [9900.0, 10000.0, 10200.0])
        self.assertEqual(stats.daily_returns_from_result(result).iloc[0], 0.0)

    def test_rejects_incomplete_equity_or_warmup_trades(self):
        frame = self.frame(5)
        valid = self.result(frame, [10000.0] * 5)
        variants = [
            {**valid, "equity_curve": [10000.0]},
            {**valid, "equity_curve": [10000.0, np.nan, 10000.0, 10000.0, 10000.0]},
            {**valid, "equity_curve": [10000.0, 10010.0, 10000.0, 10000.0, 10000.0]},
            {**valid, "trades": 1},
            {**valid, "trades": 1, "trade_entry_times": [frame.index[0].isoformat()]},
            {
                **valid,
                "trades": 1,
                "trade_entry_times": [
                    (frame.index[-1] + pd.Timedelta(days=1)).isoformat()
                ],
            },
            {**valid, "equity_index": [frame.index[0].isoformat()] * 5},
            self.result(frame.drop(frame.index[-1]), [10000.0] * 4),
        ]
        for result in variants:
            with self.subTest(result=result), self.assertRaises(ValueError):
                stats._score_vse_window(result, frame.tail(2), capital=10000.0)

    def test_scoring_does_not_fall_back_to_a_runner_ignoring_start_date(self):
        def legacy_runner(frame, capital):
            return self.result(frame, [capital] * len(frame))

        with patch.object(stats, "_runner_for_vse", return_value=legacy_runner):
            with self.assertRaises(TypeError):
                stats.run_vse_full_metrics(
                    "BTCUSD",
                    self.frame(),
                    {},
                    capital=10000.0,
                    risk=0.01,
                    signal_block=False,
                    score_start_date=pd.Timestamp("2024-08-01"),
                )

    def test_timezone_aware_boundary_and_frames_are_not_mutated(self):
        frame = self.frame(8, tz="UTC")
        original = frame.copy()
        params = {"wma_period": 35, "start_date": frame.index[0]}
        calls = []

        def runner(df, initial_capital, **kwargs):
            calls.append((df, kwargs))
            return self.result(df, [initial_capital] * len(df))

        with patch.object(stats, "_runner_for_vse", return_value=runner):
            result = stats.run_vse_full_metrics(
                "BTCUSD",
                frame,
                params,
                capital=10000.0,
                risk=0.01,
                signal_block=False,
                score_start_date=frame.index[5].tz_convert("Europe/Berlin"),
            )
        pd.testing.assert_frame_equal(frame, original)
        self.assertEqual(params["start_date"], frame.index[0])
        self.assertEqual(calls[0][1]["start_date"], frame.index[5].tz_localize(None))
        self.assertEqual(result["warmup_bars"], 5)
        self.assertEqual(result["score_bars"], 3)

    def test_invalid_scoring_window_fails_closed(self):
        frame = self.frame(8)
        for df, start in (
            (frame, pd.NaT),
            (frame, frame.index[-1] + pd.Timedelta(days=1)),
            (frame.iloc[::-1], frame.index[5]),
        ):
            with self.subTest(start=start), self.assertRaises(ValueError):
                stats.run_vse_full_metrics(
                    "BTCUSD",
                    df,
                    {},
                    capital=10000.0,
                    risk=0.01,
                    signal_block=False,
                    score_start_date=start,
                )

    def test_profile_keeps_training_split_but_warms_holdout_with_embargo(self):
        for epic, holdout_days, embargo_days in (
            ("BTCUSD", 84, 7),
            ("SILVER", 126, 10),
        ):
            with self.subTest(epic=epic):
                frame = self.frame(500)
                if epic == "SILVER":
                    frame.index = pd.bdate_range("2024-01-01", periods=len(frame))
                expected = stats.build_optimizer_split(frame, epic=epic)
                calls = []

                def runner(df, initial_capital, **kwargs):
                    calls.append((df.copy(), dict(kwargs)))
                    start = kwargs.get("start_date", df.index[0])
                    equity = np.where(
                        df.index >= start, initial_capital * 1.02, initial_capital
                    )
                    return self.result(df, equity)

                with (
                    patch.object(stats, "_runner_for_vse", return_value=runner),
                    patch.object(stats, "monte_carlo_trade_summary", return_value={}),
                ):
                    profile = stats.build_stat_profile(
                        epic,
                        frame,
                        {"wma_period": 35, "htf_filter_mode": "off"},
                        capital=10000.0,
                        risk=0.01,
                        signal_block=False,
                    )
                pd.testing.assert_frame_equal(calls[0][0], expected["train_df"])
                self.assertNotIn("start_date", calls[0][1])
                pd.testing.assert_frame_equal(calls[1][0], frame)
                start = expected["holdout_df"].index[0]
                self.assertEqual(calls[1][1]["start_date"], start)
                self.assertLess(
                    calls[0][0].index[-1], start - pd.Timedelta(days=embargo_days)
                )
                self.assertEqual(profile["split"]["holdout_days"], holdout_days)
                self.assertEqual(profile["split"]["embargo_days"], embargo_days)
                self.assertEqual(
                    profile["holdout"]["daily_obs"], len(expected["holdout_df"])
                )
                self.assertEqual(
                    profile["holdout"]["warmup_bars"],
                    len(frame) - len(expected["holdout_df"]),
                )
                self.assertAlmostEqual(profile["holdout"]["total_return_pct"], 2.0)
                self.assertEqual(profile["_holdout_returns"].index[0], start)
                self.assertAlmostEqual(profile["_holdout_returns"].iloc[0], 0.02)
                self.assertEqual(profile["stats_policy_version"], "v4")

    def test_insufficient_warmup_aborts_instead_of_inventing_failed_statistics(self):
        with patch.object(stats, "_runner_for_vse") as runner:
            with self.assertRaisesRegex(
                ValueError, "insufficient daily holdout warm-up"
            ):
                stats.build_stat_profile(
                    "BTCUSD",
                    self.frame(100),
                    {"wma_period": 35},
                    capital=10000.0,
                    risk=0.01,
                    signal_block=False,
                )
        runner.assert_not_called()
        self.assertEqual(stats._holdout_warmup_requirement({"wma_period": 400}), 460)

    def test_days_window_does_not_discard_available_indicator_history(self):
        frame = self.frame(500)
        expected = stats.build_optimizer_split(frame.tail(200), epic="BTCUSD")
        calls = []

        def runner(df, initial_capital, **kwargs):
            calls.append((df.copy(), dict(kwargs)))
            return self.result(df, [initial_capital] * len(df))

        with (
            patch.object(stats, "_runner_for_vse", return_value=runner),
            patch.object(stats, "monte_carlo_trade_summary", return_value={}),
        ):
            profile = stats.build_stat_profile(
                "BTCUSD",
                frame,
                {"wma_period": 35, "htf_filter_mode": "off"},
                days_window=200,
                capital=10000.0,
                risk=0.01,
                signal_block=False,
            )
        pd.testing.assert_frame_equal(calls[0][0], expected["train_df"])
        pd.testing.assert_frame_equal(calls[1][0], frame)
        self.assertEqual(profile["days_window"], 200)
        self.assertEqual(profile["holdout"]["daily_obs"], 85)
        self.assertEqual(profile["holdout"]["warmup_bars"], 415)

    def test_noncrypto_scoring_does_not_count_weekend_observations(self):
        frame = self.frame()
        start = frame.index[-85]
        result = stats.run_vse_full_metrics(
            "SILVER",
            frame,
            {"wma_period": 35, "htf_filter_mode": "off"},
            capital=10000.0,
            risk=0.01,
            signal_block=False,
            score_start_date=start,
        )
        returns = stats.daily_returns_from_result(result)
        self.assertTrue((returns.index.weekday < 5).all())
        self.assertEqual(
            len(returns),
            len(frame.loc[(frame.index >= start) & (frame.index.weekday < 5)]),
        )

    def test_missing_training_hours_abort_without_a_false_strategy_failure(self):
        frame = self.frame(500)
        hourly = prepare_vse_touch_confirm_hourly_runtime(frame.tail(85))
        with patch.object(stats, "_runner_for_vse") as runner:
            with self.assertRaisesRegex(ValueError, "training evaluation unavailable"):
                stats.build_stat_profile(
                    "BTCUSD",
                    frame,
                    {"wma_period": 35, "entry_on_touch": True},
                    capital=10000.0,
                    risk=0.01,
                    signal_block=False,
                    touch_hourly_source=hourly,
                    require_touch_hourly=True,
                )
        runner.assert_not_called()

    def test_real_indicators_have_history_on_first_scored_day(self):
        frame = self.frame()
        start = frame.index[-85]
        observations = {}
        original_wma = vse._wma

        def observe_wma(close, period):
            result = original_wma(close, period)
            observations[int(period)] = result.copy()
            return result

        with patch.object(vse, "_wma", side_effect=observe_wma):
            result = stats.run_vse_full_metrics(
                "BTCUSD",
                frame,
                {"wma_period": 35, "htf_filter_mode": "wma100"},
                capital=10000.0,
                risk=0.01,
                signal_block=False,
                score_start_date=start,
            )
        for period in (35, 100):
            self.assertTrue(math.isfinite(observations[period].loc[start]))
            self.assertEqual(
                observations[period].loc[start],
                original_wma(frame.close, period).loc[start],
            )
        self.assertEqual(len(result["equity_curve"]), 85)

    def hourly_case(self):
        frame = self.frame(6)
        frame.loc[:, ["open", "high", "low", "close"]] = [99.0, 105.0, 98.0, 103.0]
        start = frame.index[3]
        entries = pd.Series([0, 1, 1, 0, 0, 0], index=frame.index, dtype="int8")
        levels = pd.Series(
            [np.nan, 100.0, 100.0, np.nan, np.nan, np.nan], index=frame.index
        )
        rows = []
        # Deliberately NO hourly candles during the daily warm-up.
        for day in frame.index[3:]:
            for hour, o, h, low, c in (
                (9, 99.8, 100.2, 99.7, 100.1),
                (10, 100.1, 100.2, 99.6, 99.8),
                (11, 99.8, 100.5, 99.7, 100.4),
            ):
                rows.append((day + pd.Timedelta(hours=hour), o, h, low, c))
        hourly = pd.DataFrame(
            [row[1:] for row in rows],
            columns=["open", "high", "low", "close"],
            index=[row[0] for row in rows],
        )
        params = {
            "wma_period": 2,
            "htf_filter_mode": "off",
            "entry_on_touch": True,
            "max_hold_days": 1,
            "stop_atr_mult": 0.0,
            "require_positive_for_exits": False,
            "exit_on_color_reversal": False,
        }
        return frame, start, entries, levels, hourly, params

    def test_d_plus_one_uses_last_warmup_signal_without_trading_warmup(self):
        frame, start, entries, levels, hourly, params = self.hourly_case()
        runtime = prepare_vse_touch_confirm_hourly_runtime(hourly)
        with patch.object(vse, "_detect_entries", return_value=(entries, levels, {})):
            result = stats.run_vse_full_metrics(
                "BTCUSD",
                frame,
                params,
                capital=10000.0,
                risk=0.01,
                signal_block=False,
                touch_hourly_source=runtime,
                require_touch_hourly=True,
                score_start_date=start,
            )
        self.assertEqual(result["trades"], 1)
        self.assertEqual(
            pd.Timestamp(result["trade_entry_times"][0]).normalize(), start
        )
        self.assertEqual(result["warmup_bars"], 3)
        self.assertTrue(result["entry_next_day_hourly"])
        self.assertEqual(result["entry_touch_confirm_resolution"], "HOUR")

    def test_missing_scored_hourly_coverage_still_fails_closed(self):
        frame, start, _, _, hourly, params = self.hourly_case()
        late_hours = hourly.loc[hourly.index.normalize() > start]
        middle_gap = hourly.loc[hourly.index.normalize() != frame.index[4]]
        for runtime in (
            None,
            prepare_vse_touch_confirm_hourly_runtime(late_hours),
            prepare_vse_touch_confirm_hourly_runtime(middle_gap),
        ):
            with self.subTest(runtime=runtime is None):
                with self.assertRaisesRegex(ValueError, "hourly"):
                    stats.run_vse_full_metrics(
                        "BTCUSD",
                        frame,
                        params,
                        capital=10000.0,
                        risk=0.01,
                        signal_block=False,
                        touch_hourly_source=runtime,
                        require_touch_hourly=True,
                        score_start_date=start,
                    )

    def test_warmed_long_term_filter_rejects_wrong_direction(self):
        frame = self.frame()
        start = frame.index[-85]
        entries = pd.Series(0, index=frame.index, dtype="int8")
        entries.loc[start] = -1  # A short against a fully formed rising WMA100.
        results = []
        with patch.object(vse, "_detect_entries", return_value=(entries, None, {})):
            for mode in ("off", "wma100"):
                results.append(
                    stats.run_vse_full_metrics(
                        "BTCUSD",
                        frame,
                        {
                            "wma_period": 35,
                            "htf_filter_mode": mode,
                            "max_hold_days": 1,
                            "require_positive_for_exits": False,
                        },
                        capital=10000.0,
                        risk=0.01,
                        signal_block=False,
                        score_start_date=start,
                    )
                )
        self.assertEqual(results[0]["trades"], 1)
        self.assertEqual(results[1]["trades"], 0)
        self.assertEqual(results[1]["htf_trend_blocked_entries"], 1)

    def test_real_signals_and_equity_before_future_change_are_causal(self):
        frame = self.frame(500)
        values = np.arange(len(frame))
        frame["close"] = 100.0 + 0.2 * values + 2.0 * np.sin(values * 0.7)
        frame["open"] = frame.close.shift(1).fillna(frame.close.iloc[0])
        frame["high"] = frame[["open", "close"]].max(axis=1) + 0.5
        frame["low"] = frame[["open", "close"]].min(axis=1) - 0.5
        start = frame.index[-85]
        cutoff = frame.index[-20]
        mutated = frame.copy()
        mutated.loc[mutated.index >= cutoff, ["open", "high", "low", "close"]] *= 5.0
        params = {
            "wma_period": 35,
            "htf_filter_mode": "wma100",
            "regime_er_window": 2,
            "regime_er_min": 0.0,
            "max_hold_days": 1,
            "require_positive_for_exits": False,
        }
        results = [
            stats.run_vse_full_metrics(
                "BTCUSD",
                candles,
                params,
                capital=10000.0,
                risk=0.01,
                signal_block=False,
                score_start_date=start,
            )
            for candles in (frame, mutated)
        ]
        entries = [
            [ts for ts in result["trade_entry_times"] if pd.Timestamp(ts) < cutoff]
            for result in results
        ]
        self.assertTrue(entries[0])
        self.assertEqual(entries[0], entries[1])
        np.testing.assert_allclose(
            results[0]["equity_curve"][:-20], results[1]["equity_curve"][:-20]
        )

    def test_future_candles_do_not_change_first_scored_signal_or_entry(self):
        frame, start, entries, levels, hourly, params = self.hourly_case()
        mutated = frame.copy()
        mutated.loc[mutated.index > start, ["open", "high", "low", "close"]] *= 5.0
        outputs = []
        with patch.object(vse, "_detect_entries", return_value=(entries, levels, {})):
            for candles in (frame, mutated):
                outputs.append(
                    stats.run_vse_full_metrics(
                        "BTCUSD",
                        candles,
                        params,
                        capital=10000.0,
                        risk=0.01,
                        signal_block=False,
                        touch_hourly_source=prepare_vse_touch_confirm_hourly_runtime(
                            hourly
                        ),
                        require_touch_hourly=True,
                        score_start_date=start,
                    )
                )
        self.assertEqual(
            outputs[0]["trade_entry_times"], outputs[1]["trade_entry_times"]
        )
        self.assertEqual(outputs[0]["equity_curve"][0], outputs[1]["equity_curve"][0])


if __name__ == "__main__":
    unittest.main()
