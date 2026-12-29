import json
import os
import sys
import argparse
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import numpy as np
import pandas as pd

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from core.strategies import volume_second_entry as vse_strategy  # noqa: E402
from core.strategies.vse_deterministic_filters import (  # noqa: E402
    apply_regime_filter_defaults,
    apply_vse_filter_defaults,
    htf_filter_is_compatible,
    htf_trend_allows,
    regime_filter_allows,
)
from core.management.commands import setup_of_the_day as sotd  # noqa: E402
from tools import vse_find_best_by_sharpe as find  # noqa: E402
from tools import vse_build_instrument_gate as gate  # noqa: E402
from tools import vse_history_support as hist  # noqa: E402
from tools import vse_monte_carlo as mc  # noqa: E402
from tools import vse_optimize_and_update as opt  # noqa: E402
from tools import vse_policy_support as policy  # noqa: E402
from tools import vse_refine_params as ref  # noqa: E402
from tools import vse_selection_support as sel  # noqa: E402
from tools import vse_stability_check as stab  # noqa: E402
from tools import vse_stats_support as stats  # noqa: E402
from tools.vse_touch_confirm_support import (  # noqa: E402
    prepare_vse_touch_confirm_hourly_runtime,
    slice_vse_touch_confirm_hourly_runtime,
    trim_daily_df_to_touch_hourly_coverage,
)


class TestVseOptimizerParity(unittest.TestCase):
    def setUp(self) -> None:
        self.params = {
            "entry_on_touch": True,
            "entry_volume_filter_mode": "none",
            "min_adx": 5.0,
            "wma_slope_lookback": 0,
            "min_wma_slope_bps_per_bar": 0.0,
            "impulse_atr_mult": 0.0,
            "max_hold_days": 3,
        }
        self.summary = {
            "windows": 4,
            "median_sharpe": 1.25,
            "pos_sharpe_frac": 0.75,
            "median_trades": 22.0,
            "worst_dd": -8.5,
            "beat_frac": 0.75,
            "base_median_sharpe": 0.8,
            "per": [
                ("w1", 1.0, -4.0, 20, 0.8, -5.0, 18),
                ("w2", 1.7, -8.5, 24, 0.6, -7.0, 19),
                ("w3", 1.2, -6.0, 23, 0.9, -6.2, 21),
                ("w4", 1.3, -7.5, 21, 0.7, -6.8, 20),
            ],
        }
        self.metrics = {
            "sharpe": 1.1,
            "annual_return_pct": 18.0,
            "max_drawdown_pct": -8.5,
            "trades": 22,
            "winrate_pct": 58.0,
        }
        self.find_metrics = {
            "sharpe": self.metrics["sharpe"],
            "ann_return": self.metrics["annual_return_pct"],
            "max_drawdown_pct": self.metrics["max_drawdown_pct"],
            "trades": self.metrics["trades"],
        }

    @staticmethod
    def _guard_summary(
        short_sharpe: float, long_sharpe: float, median_sharpe: float
    ) -> dict:
        return {
            "median_sharpe": float(median_sharpe),
            "per": [
                ("last_252", float(short_sharpe), -4.0, 20, 0.0, -5.0, 18),
                ("last_504", float(long_sharpe), -6.0, 22, 0.0, -6.5, 20),
            ],
        }

    @staticmethod
    def _refine_candidate(
        mode: str,
        *,
        wma: int,
        short_sharpe: float,
        long_sharpe: float,
        median_sharpe: float,
    ) -> tuple[dict, dict, dict]:
        params = apply_vse_filter_defaults(
            {
                "wma_period": int(wma),
                "max_hold_days": 3,
                "entry_on_touch": True,
                "entry_volume_filter_mode": "none",
                "regime_filter_mode": "er",
                "regime_er_window": 7,
                "regime_er_min": 0.25,
                "htf_filter_mode": mode,
            },
            strip_unused=True,
        )
        summary = TestVseOptimizerParity._guard_summary(
            short_sharpe, long_sharpe, median_sharpe
        )
        metrics = {
            "sharpe": float(median_sharpe),
            "annual_return_pct": 20.0,
            "max_drawdown_pct": -5.0,
            "trades": 24,
            "winrate_pct": 60.0,
        }
        return params, summary, metrics

    @staticmethod
    def _opt_candidate(
        mode: str,
        *,
        day: int,
        wma: int,
        median_sharpe: float,
        score_summary: dict | None = None,
        label: str = "refined",
    ) -> dict:
        params = apply_vse_filter_defaults(
            {
                "wma_period": int(wma),
                "max_hold_days": 3,
                "entry_on_touch": True,
                "entry_volume_filter_mode": "none",
                "regime_filter_mode": "er",
                "regime_er_window": 7,
                "regime_er_min": 0.25,
                "htf_filter_mode": mode,
            },
            strip_unused=True,
        )
        summary = score_summary or {
            "median_sharpe": float(median_sharpe),
            "pos_sharpe_frac": 0.75,
            "median_trades": 22.0,
            "worst_dd": -8.5,
            "beat_frac": 0.75,
            "base_median_sharpe": 0.8,
            "per": [
                ("last_252", float(median_sharpe), -4.0, 20, 0.8, -5.0, 18),
                ("last_504", float(median_sharpe), -6.0, 22, 0.6, -7.0, 19),
            ],
        }
        metrics = {
            "sharpe": float(median_sharpe),
            "annual_return_pct": 18.0,
            "max_drawdown_pct": -8.5,
            "trades": 22,
            "winrate_pct": 58.0,
        }
        cand = {
            "params": params,
            "summary": summary,
            "metrics": metrics,
            "days": int(day),
            "label": label,
            "source": label,
        }
        cand["score"] = opt._score_candidate(
            cand, epic="NATURALGAS", objective="robust"
        )
        cand["robust_score"] = cand["score"]
        cand["selection_reason"] = {}
        return cand

    @staticmethod
    def _touch_hourly_case() -> tuple[pd.DataFrame, pd.Series, pd.Series, pd.DataFrame]:
        day_idx = pd.bdate_range("2024-01-01", periods=5)
        day_df = pd.DataFrame(
            {
                "open": [99.0, 100.0, 101.0, 102.0, 103.0],
                "high": [100.0, 101.0, 102.0, 103.0, 104.0],
                "low": [98.0, 99.0, 100.0, 101.0, 102.0],
                "close": [99.5, 100.2, 101.2, 102.2, 103.2],
                "volume": [1000.0, 1100.0, 1200.0, 1300.0, 1400.0],
            },
            index=day_idx,
        )
        entries = pd.Series([0, 1, 0, 0, 0], index=day_idx, dtype="int8")
        entry_levels = pd.Series(
            [np.nan, 100.0, np.nan, np.nan, np.nan], index=day_idx, dtype=float
        )
        signal_day = day_idx[1]
        hourly_idx = pd.to_datetime(
            [
                signal_day + pd.Timedelta(hours=9),
                signal_day + pd.Timedelta(hours=10),
                signal_day + pd.Timedelta(hours=11),
                signal_day + pd.Timedelta(hours=12),
            ]
        )
        hourly_df = pd.DataFrame(
            {
                "open": [99.9, 100.2, 99.9, 100.6],
                "high": [100.1, 100.4, 100.6, 100.8],
                "low": [99.8, 99.7, 99.9, 100.1],
                "close": [100.0, 99.8, 100.5, 100.7],
                "volume": [100.0, 110.0, 120.0, 130.0],
            },
            index=hourly_idx,
        )
        return day_df, entries, entry_levels, hourly_df

    def test_rank_parity_robust(self) -> None:
        candidate = {
            "params": dict(self.params),
            "summary": dict(self.summary),
            "metrics": dict(self.metrics),
        }
        opt_rank = opt._score_candidate(candidate, epic="DOGEUSD", objective="robust")
        ref_rank = ref._robust_rank(
            dict(self.params),
            dict(self.summary),
            dict(self.metrics),
            "DOGEUSD",
            objective="robust",
        )
        find_rank = find._rank_result(
            dict(self.summary),
            dict(self.find_metrics),
            params=dict(self.params),
            epic="DOGEUSD",
            objective="robust",
        )

        self.assertEqual(opt_rank, ref_rank)
        self.assertEqual(opt_rank, find_rank)

    def test_rank_parity_raw(self) -> None:
        candidate = {
            "params": dict(self.params),
            "summary": dict(self.summary),
            "metrics": dict(self.metrics),
        }
        opt_rank = opt._score_candidate(candidate, epic="DOGEUSD", objective="raw")
        ref_rank = ref._robust_rank(
            dict(self.params),
            dict(self.summary),
            dict(self.metrics),
            "DOGEUSD",
            objective="raw",
        )
        find_rank = find._rank_result(
            dict(self.summary),
            dict(self.find_metrics),
            params=dict(self.params),
            epic="DOGEUSD",
            objective="raw",
        )

        self.assertEqual(opt_rank, ref_rank)
        self.assertEqual(opt_rank, find_rank)

    def test_recent_overlay_window_days_follow_cron_cadence(self) -> None:
        self.assertEqual(sel.recent_overlay_window_days("DOGEUSD"), (42, 84))
        self.assertEqual(sel.recent_overlay_window_days("BTCUSD"), (42, 84))
        self.assertEqual(sel.recent_overlay_window_days("SILVER"), (63, 126))
        self.assertEqual(sel.recent_overlay_window_days("GOLD"), (63, 126))

    def test_setup_scored_frame_keeps_warmup_but_scores_recent_180(self) -> None:
        idx = pd.bdate_range("2025-01-01", periods=500)
        df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 200.0, len(idx)),
                "high": np.linspace(101.0, 201.0, len(idx)),
                "low": np.linspace(99.0, 199.0, len(idx)),
                "close": np.linspace(100.5, 200.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )
        scored_df, start_date = policy.build_vse_scored_frame(
            df, score_bars=180, warmup_bars=260
        )
        self.assertEqual(len(scored_df), 440)
        self.assertEqual(pd.Timestamp(start_date), df.index[-180])
        self.assertEqual(scored_df.index[0], df.index[-440])

    def test_gate_and_recent_setup_sharpe_ignore_indicator_history(self) -> None:
        # A Monday end date leaves Sunday bars in the input for weekday markets.
        index = pd.date_range(end="2026-04-20", periods=440, freq="D")
        daily = pd.DataFrame({"close": 100.0}, index=index)

        def runner(df, initial_capital, *, start_date, skip_weekends, **kwargs):
            sessions = df.index[df.index.weekday < 5] if skip_weekends else df.index
            first = sessions.searchsorted(start_date)
            # The only nonzero return occurs on the first eligible session.
            return {
                "equity_index": [ts.isoformat() for ts in sessions],
                "equity_curve": [initial_capital] * first
                + [initial_capital * 1.01] * (len(sessions) - first),
                "sharpe": -99.0,
                "trades": 1,
                "wins": 1,
                "trade_entry_times": [sessions[first].isoformat()],
            }

        for epic, skip_weekends in (("GOLD", True), ("BTCUSD", False)):
            kw = {"skip_weekends": skip_weekends}
            for warmup in (40, 260):
                with self.subTest(epic=epic, warmup=warmup):
                    frame = daily.tail(180 + warmup)
                    gate_metrics = gate._window_metrics(runner, frame, 180, warmup, kw)
                    sessions = 128 if skip_weekends else 180
                    self.assertAlmostEqual(
                        gate_metrics["sharpe"], (252 / sessions) ** 0.5
                    )
                    self.assertAlmostEqual(
                        gate_metrics["ann_return_pct"],
                        (1.01 ** (252 / sessions) - 1) * 100,
                    )
                    recent = sotd._build_vse_recent_overlay_setup_summary(
                        epic,
                        frame,
                        runner=runner,
                        strat_nm="Volume Second Entry",
                        capital=10000.0,
                        run_kwargs=kw,
                    )
                    short, medium = (45, 90) if skip_weekends else (42, 84)
                    self.assertAlmostEqual(
                        recent["recent_short_sharpe"], (252 / short) ** 0.5
                    )
                    self.assertAlmostEqual(
                        recent["recent_medium_sharpe"], (252 / medium) ** 0.5
                    )

    def test_recent_setup_rejects_missing_equity_instead_of_using_raw_score(self):
        frame = pd.DataFrame(
            {"close": 100.0}, index=pd.bdate_range("2025-01-01", periods=440)
        )
        with self.assertRaisesRegex(ValueError, "equity"):
            sotd._build_vse_recent_overlay_setup_summary(
                "GOLD",
                frame,
                runner=lambda *args, **kwargs: {"sharpe": 9.0},
                strat_nm="Volume Second Entry",
                capital=10000.0,
                run_kwargs={"skip_weekends": True},
            )

    def test_scored_setup_keeps_zero_return_after_first_day_loss_is_recovered(self):
        frame = pd.DataFrame(
            {"close": 100.0}, index=pd.bdate_range("2025-01-01", periods=3)
        )
        result = stats.score_vse_from_start(
            {
                "equity_index": [ts.isoformat() for ts in frame.index],
                "equity_curve": [10000.0, 9900.0, 10000.0],
                "trades": 1,
                "trade_entry_times": [frame.index[1].isoformat()],
            },
            frame,
            capital=10000.0,
            start_date=frame.index[1],
            skip_weekends=True,
        )
        self.assertEqual(sotd._normalize_scores(result)["ann_return"], 0.0)

    def test_policy_prechecks_match_direct_filter_calls(self) -> None:
        idx = pd.bdate_range("2025-01-01", periods=320)
        df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 150.0, len(idx)),
                "high": np.linspace(101.0, 151.0, len(idx)),
                "low": np.linspace(99.0, 149.0, len(idx)),
                "close": np.linspace(100.5, 150.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )
        params = apply_vse_filter_defaults(
            {
                "regime_filter_mode": "wma_slope",
                "wma_period": 60,
                "wma_slope_lookback": 3,
                "min_wma_slope_bps_per_bar": 2.5,
                "htf_filter_mode": "wma100",
            },
            strip_unused=True,
        )
        expected_regime_ok, expected_regime_info = regime_filter_allows(
            df,
            "long",
            mode=params.get("regime_filter_mode"),
            asof_ts=df.index[-1],
            regime_er_window=params.get("regime_er_window", 7),
            regime_er_min=params.get("regime_er_min", 0.25),
            adx_period=params.get("adx_period", 14),
            min_adx=params.get("min_adx", 10.0),
            wma_period=params.get("wma_period", 60),
            wma_slope_lookback=params.get("wma_slope_lookback", 3),
            min_wma_slope_bps_per_bar=params.get("min_wma_slope_bps_per_bar", 2.5),
            allow_when_unknown=bool(params.get("stoch_side_allow_unknown", False)),
            stoch_side_mode=params.get("stoch_side_mode", "w7"),
            stoch_side_upper=params.get("stoch_side_upper", 80.0),
            stoch_side_lower=params.get("stoch_side_lower", 20.0),
            stoch_side_direction_mode=params.get(
                "stoch_side_direction_mode", "previous"
            ),
            stoch_side_calc_style=params.get("stoch_side_calc_style", "current"),
        )
        expected_htf_ok, expected_htf_info = htf_trend_allows(
            df,
            "long",
            mode=params.get("htf_filter_mode"),
            period=params.get("htf_trend_wma_period"),
            asof_ts=df.index[-1],
            allow_when_unknown=True,
        )
        regime_ok, regime_info, htf_ok, htf_info = policy.evaluate_vse_filter_prechecks(
            df,
            "long",
            params,
            asof_ts=df.index[-1],
            htf_allow_when_unknown=True,
        )
        self.assertEqual(regime_ok, expected_regime_ok)
        self.assertEqual(htf_ok, expected_htf_ok)
        self.assertEqual(regime_info.get("reason"), expected_regime_info.get("reason"))
        self.assertEqual(htf_info.get("reason"), expected_htf_info.get("reason"))

    def test_trade_monte_carlo_summary_returns_tail_metrics(self) -> None:
        summary = mc.monte_carlo_trade_summary(
            {
                "trade_return_pcts": [1.0, -0.5, 1.5, -0.25, 0.9, 1.2, -0.4, 0.8],
            },
            paths=200,
            block_len=2,
            seed=7,
        )
        self.assertGreater(summary.get("mc_paths", 0), 0)
        self.assertIn("mc_p05_total_return_pct", summary)
        self.assertIn("mc_p95_max_dd_pct", summary)
        self.assertEqual(summary.get("mc_source"), "trade_return_pcts")

    def test_trade_monte_carlo_fallback_source_is_labeled_proxy(self) -> None:
        summary = mc.monte_carlo_trade_summary(
            {
                "trade_r_multiples": [1.0, -0.5, 1.5, -0.25, 0.9, 1.2, -0.4, 0.8],
            },
            paths=200,
            block_len=2,
            seed=7,
        )
        self.assertEqual(summary.get("mc_source"), "trade_r_multiples_proxy")
        self.assertEqual(summary.get("mc_input_count"), 8)

    def test_optimizer_policy_qualification_rejects_weak_baseline_outperformance(
        self,
    ) -> None:
        summary = dict(self.summary)
        summary["beat_frac"] = 0.40
        summary["base_median_sharpe"] = 1.20
        qual = policy.qualify_optimizer_candidate(
            summary, self.metrics, epic="GOLD", objective="robust"
        )
        self.assertFalse(qual["passed"])
        self.assertTrue(
            any("baseline_outperformance" in reason for reason in qual["reasons"])
        )

    def test_optimizer_candidate_qualification_relaxes_baseline_only_without_exact_baseline(
        self,
    ) -> None:
        candidate = {
            "selection_reason": {
                "qualification_passed": False,
                "qualification_reasons": [
                    "baseline_outperformance (beat=0.00, edge=-0.47)"
                ],
            }
        }
        allowed = opt._candidate_meets_policy_qualification(
            candidate,
            current_override_profile={
                "passed": False,
                "reasons": ["missing_exact_optimizer_acceptance"],
            },
        )
        self.assertTrue(allowed)
        self.assertTrue(candidate["selection_reason"].get("qualification_relaxed"))
        reason_txt = opt._format_selection_reason(candidate["selection_reason"])
        self.assertIn("qual=relaxed-pass", reason_txt)

    def test_optimizer_candidate_qualification_keeps_exact_baseline_veto(self) -> None:
        candidate = {
            "selection_reason": {
                "qualification_passed": False,
                "qualification_reasons": [
                    "baseline_outperformance (beat=0.00, edge=-0.47)"
                ],
            }
        }
        allowed = opt._candidate_meets_policy_qualification(
            candidate,
            current_override_profile={"passed": True, "reasons": []},
        )
        self.assertFalse(allowed)

    def test_optimizer_policy_score_prefers_balanced_candidate(self) -> None:
        better_sharpe = dict(self.summary)
        better_sharpe["median_sharpe"] = 2.30
        better_sharpe["beat_frac"] = 0.56
        better_sharpe["pos_sharpe_frac"] = 0.74
        better_sharpe["worst_dd"] = -10.8
        better_sharpe["recent_overlay_available"] = 1
        better_sharpe["recent_overlay_score"] = 0.15
        better_metrics = dict(self.metrics)
        better_metrics.update(
            {
                "mc_p05_total_return_pct": -8.0,
                "mc_p95_max_dd_pct": 19.0,
                "mc_prob_dd_gt_10": 0.58,
            }
        )

        balanced = dict(self.summary)
        balanced["median_sharpe"] = 2.10
        balanced["beat_frac"] = 0.78
        balanced["pos_sharpe_frac"] = 0.92
        balanced["worst_dd"] = -5.6
        balanced["recent_overlay_available"] = 1
        balanced["recent_overlay_score"] = 0.85
        balanced_metrics = dict(self.metrics)
        balanced_metrics.update(
            {
                "mc_p05_total_return_pct": 6.0,
                "mc_p95_max_dd_pct": 9.5,
                "mc_prob_dd_gt_10": 0.18,
            }
        )

        s1 = policy.score_optimizer_candidate(
            better_sharpe, better_metrics, epic="GOLD", objective="robust"
        )
        s2 = policy.score_optimizer_candidate(
            balanced, balanced_metrics, epic="GOLD", objective="robust"
        )
        self.assertGreater(s2["score"], s1["score"])

    def test_biweekly_epic_missing_recent_overlay_is_seen_by_ranker(self) -> None:
        candidate = {
            "params": {"wma_period": 25, "max_hold_days": 3},
            "summary": {
                "windows": 6,
                "median_sharpe": 2.1,
                "pos_sharpe_frac": 0.85,
                "median_trades": 22.0,
                "worst_dd": -4.5,
                "beat_frac": 0.72,
                "base_median_sharpe": 1.7,
                "recent_overlay_available": 0,
                "recent_overlay_score": 0.0,
            },
            "metrics": {
                "sharpe": 2.0,
                "annual_return_pct": 22.0,
                "max_drawdown_pct": -4.5,
                "trades": 22,
            },
        }
        rank = opt._score_candidate(candidate, epic="BTCUSD", objective="robust")
        self.assertEqual(rank[0], 0)

    def test_collect_refined_candidates_uses_top_bank(self) -> None:
        args = argparse.Namespace(
            scan_lower_max_hold=False,
            signal_block=True,
            entry_on_touch=False,
            trade_side=None,
        )
        top_container = {
            "top": [
                {
                    "params": {"wma_period": 20, "max_hold_days": 3},
                    "summary": {
                        "median_sharpe": 2.0,
                        "windows": 6,
                        "median_trades": 20,
                    },
                    "metrics": {"sharpe": 2.0, "trades": 20},
                    "selection_reason": {"qualification_passed": True},
                },
                {
                    "params": {"wma_period": 25, "max_hold_days": 3},
                    "summary": {
                        "median_sharpe": 1.9,
                        "windows": 6,
                        "median_trades": 19,
                    },
                    "metrics": {"sharpe": 1.9, "trades": 19},
                    "selection_reason": {"qualification_passed": True},
                },
                {
                    "params": {"wma_period": 30, "max_hold_days": 3},
                    "summary": {
                        "median_sharpe": 1.8,
                        "windows": 6,
                        "median_trades": 18,
                    },
                    "metrics": {"sharpe": 1.8, "trades": 18},
                    "selection_reason": {"qualification_passed": True},
                },
            ]
        }
        entries = opt._collect_refined_candidates_for_day(
            args,
            {
                "days": 480,
                "refined_source": "refined",
                "top_container": top_container,
            },
        )
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["label"], "refined")
        self.assertEqual(entries[1]["label"], "refined-top2")

    def test_collect_refined_candidates_preserves_prev_bar_false(self) -> None:
        args = argparse.Namespace(
            scan_lower_max_hold=False,
            signal_block=True,
            entry_on_touch=False,
            trade_side=None,
        )
        top_container = {
            "top": [
                {
                    "params": {
                        "wma_period": 20,
                        "max_hold_days": 3,
                        "signal_block_prev_bar_opposite": False,
                    },
                    "summary": {
                        "median_sharpe": 2.0,
                        "windows": 6,
                        "median_trades": 20,
                    },
                    "metrics": {"sharpe": 2.0, "trades": 20},
                    "selection_reason": {"qualification_passed": True},
                },
            ]
        }
        entries = opt._collect_refined_candidates_for_day(
            args,
            {
                "days": 480,
                "refined_source": "refined",
                "top_container": top_container,
            },
        )
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0]["params"]["signal_block_prev_bar_opposite"], False)

    def test_collect_sweep_candidates_uses_best_params_as_true_sweep_best(self) -> None:
        args = argparse.Namespace(
            signal_block=True,
            entry_on_touch=False,
            trade_side=None,
        )
        day_data = {
            "days": 600,
            "sweep_record": {
                "best_params": {
                    "wma_period": 35,
                    "max_hold_days": 3,
                    "htf_filter_mode": "wma100",
                },
                "summary": {"median_sharpe": 2.2, "windows": 6, "median_trades": 22},
                "metrics": {"sharpe": 2.2, "trades": 22},
                "selection_reason": {"qualification_passed": True},
                "top_candidates": [
                    {
                        "params": {
                            "wma_period": 35,
                            "max_hold_days": 3,
                            "htf_filter_mode": "off",
                        },
                        "summary": {
                            "median_sharpe": 2.1,
                            "windows": 6,
                            "median_trades": 21,
                        },
                        "metrics": {"sharpe": 2.1, "trades": 21},
                        "selection_reason": {"qualification_passed": True},
                    },
                    {
                        "params": {
                            "wma_period": 35,
                            "max_hold_days": 3,
                            "htf_filter_mode": "wma100",
                        },
                        "summary": {
                            "median_sharpe": 2.0,
                            "windows": 6,
                            "median_trades": 20,
                        },
                        "metrics": {"sharpe": 2.0, "trades": 20},
                        "selection_reason": {"qualification_passed": True},
                    },
                    {
                        "params": {
                            "wma_period": 35,
                            "max_hold_days": 3,
                            "htf_filter_mode": "wma200",
                        },
                        "summary": {
                            "median_sharpe": 1.9,
                            "windows": 6,
                            "median_trades": 19,
                        },
                        "metrics": {"sharpe": 1.9, "trades": 19},
                        "selection_reason": {"qualification_passed": True},
                    },
                ],
            },
        }
        entries = opt._collect_sweep_candidates_for_day(args, day_data)
        self.assertEqual(
            [entry["label"] for entry in entries],
            ["sweep-best", "sweep-top2", "sweep-top3"],
        )
        self.assertEqual(entries[0]["params"]["htf_filter_mode"], "wma100")
        self.assertEqual(entries[1]["params"]["htf_filter_mode"], "off")
        self.assertEqual(entries[2]["params"]["htf_filter_mode"], "wma200")

    def test_find_stage1_sweeps_prev_bar_opposite_when_signal_block_enabled(
        self,
    ) -> None:
        vals = set()
        for params in find._stage1_param_iter(
            {"skip_weekends": True, "signal_block_prev_bar_opposite": True},
            exhaustive=False,
            max_wma=20,
            sweep_prev_bar_opposite=True,
        ):
            vals.add(bool(params.get("signal_block_prev_bar_opposite")))
            if vals == {True, False}:
                break
        self.assertEqual(vals, {True, False})

    def test_find_eval_preserves_explicit_prev_bar_false_with_signal_block(
        self,
    ) -> None:
        idx = pd.date_range("2025-01-01", periods=20, freq="D")
        day_df = pd.DataFrame(
            {
                "open": np.full(len(idx), 100.0),
                "high": np.full(len(idx), 101.0),
                "low": np.full(len(idx), 99.0),
                "close": np.full(len(idx), 100.5),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )
        seen: dict[str, object] = {}

        def fake_runner(*args, **kwargs):
            seen.update(kwargs)
            return {
                "sharpe": 1.0,
                "ann_return": 10.0,
                "max_drawdown_pct": -1.0,
                "trades": 5,
                "wins": 3,
                "win_ratio": 0.6,
            }

        with patch.object(find, "_runner_for_vse", return_value=fake_runner):
            find._run_vse_eval(
                "GOLD",
                day_df,
                {"signal_block_prev_bar_opposite": False, "max_hold_days": 3},
                capital=10_000.0,
                risk=0.01,
                skip_weekends=True,
                signal_block=True,
            )

        self.assertIs(seen.get("signal_block_prev_bar_opposite"), False)
        self.assertGreater(float(seen.get("impulse_atr_mult") or 0.0), 0.0)

    def test_family_diversify_candidate_pool_limits_near_clone_bank(self) -> None:
        def _cand(
            score_tail: float,
            *,
            wma: int,
            hold: int,
            regime: str,
            htf: str,
            stop: float,
            volf: float,
        ) -> dict:
            params = apply_vse_filter_defaults(
                {
                    "wma_period": wma,
                    "max_hold_days": hold,
                    "regime_filter_mode": regime,
                    "htf_filter_mode": htf,
                    "stop_atr_mult": stop,
                    "vol_exit_mode": "avg20",
                    "vol_exit_factor": volf,
                    "trailing_stop_extreme": True,
                    "entry_volume_filter_mode": "none",
                },
                strip_unused=True,
            )
            return {
                "days": 700,
                "params": params,
                "score": (1, score_tail),
                "label": f"c_{wma}_{hold}_{htf}_{stop}_{volf}",
            }

        candidates = [
            _cand(
                0.95, wma=34, hold=4, regime="wma_slope", htf="off", stop=0.0, volf=1.5
            ),
            _cand(
                0.93, wma=34, hold=4, regime="wma_slope", htf="off", stop=1.0, volf=1.0
            ),
            _cand(
                0.91, wma=34, hold=4, regime="wma_slope", htf="off", stop=1.0, volf=1.5
            ),
            _cand(
                0.89,
                wma=34,
                hold=4,
                regime="wma_slope",
                htf="wma200",
                stop=0.0,
                volf=1.5,
            ),
            _cand(
                0.87, wma=24, hold=4, regime="wma_slope", htf="off", stop=1.0, volf=1.1
            ),
        ]
        diversified = opt._family_diversify_candidate_pool(candidates, per_family_cap=2)
        self.assertEqual(len(diversified), 4)
        family_counts: dict[tuple, int] = {}
        for cand in diversified:
            fam = opt._candidate_family_key(cand)
            family_counts[fam] = int(family_counts.get(fam, 0)) + 1
        self.assertLessEqual(max(family_counts.values()), 2)

    def test_optimize_and_update_returns_success_when_current_overrides_still_pass(
        self,
    ) -> None:
        candidate = {
            "params": {"wma_period": 25, "max_hold_days": 3},
            "summary": {
                "median_sharpe": 2.1,
                "windows": 6,
                "median_trades": 22.0,
                "worst_dd": -4.5,
                "beat_frac": 0.72,
                "pos_sharpe_frac": 0.8,
            },
            "metrics": {
                "sharpe": 2.0,
                "annual_return_pct": 18.0,
                "max_drawdown_pct": -4.5,
                "trades": 22,
                "winrate_pct": 58.0,
            },
            "days": 500,
            "label": "refined",
            "source": "refined",
        }
        args = argparse.Namespace(
            epic="UNIUSD",
            days=[500],
            capital=10000.0,
            risk=0.01,
            objective="robust",
            min_trades=30,
            min_winrate=None,
            fast=False,
            stage2_mode="local",
            target_dd=5.0,
            top=5,
            apply=False,
            max_wma=45,
            scan_lower_max_hold=False,
            refresh_gslo=False,
            signal_block=True,
            entry_on_touch=False,
            entry_on_touch_hourly=False,
            trade_side=None,
            stab_min_windows=None,
            stab_median_trades_min=None,
            stab_pos_sharpe_frac_min=None,
            stab_median_sharpe_min=1.0,
            stab_beat_frac_min=None,
            stab_median_sharpe_edge=None,
            stab_dd_worst_add_max=None,
            stab_dd_abs_max=None,
        )
        with patch("argparse.ArgumentParser.parse_args", return_value=args):
            with patch.object(opt, "_refresh_candles", return_value=None):
                with patch.object(
                    opt,
                    "_strategy_param_overrides",
                    return_value={"wma_period": 30, "max_hold_days": 3},
                ):
                    with patch.object(
                        opt,
                        "_prepare_pipeline_for_days",
                        return_value={"exit_code": 0, "days": 500},
                    ):
                        with patch.object(
                            opt,
                            "_collect_refined_candidates_for_day",
                            return_value=[candidate],
                        ):
                            with patch.object(
                                opt,
                                "_collect_sweep_candidates_for_day",
                                return_value=[],
                            ):
                                with patch.object(
                                    opt,
                                    "_load_stat_eval_environment",
                                    return_value={
                                        "df": pd.DataFrame(),
                                        "touch_hourly_source": None,
                                    },
                                ):
                                    with patch.object(
                                        opt,
                                        "_current_override_stat_profile",
                                        return_value={
                                            "passed": True,
                                            "acceptance_class": "crypto",
                                            "train": {"dsr": 1.0},
                                            "holdout": {
                                                "psr": 1.0,
                                                "total_return_pct": 5.0,
                                            },
                                            "search": {"effective_trials": 1.0},
                                        },
                                    ):
                                        with patch.object(
                                            opt,
                                            "_run_candidate_stability",
                                            return_value={"passed": True},
                                        ):
                                            exit_code = opt.main()
        self.assertEqual(exit_code, 0)

    def test_optimize_and_update_non_apply_uses_temp_artifacts_but_still_refreshes_candles(
        self,
    ) -> None:
        args = argparse.Namespace(
            epic="UNIUSD",
            days=[500],
            capital=10000.0,
            risk=0.01,
            objective="robust",
            min_trades=30,
            min_winrate=None,
            fast=False,
            stage2_mode="local",
            target_dd=5.0,
            top=5,
            apply=False,
            max_wma=None,
            scan_lower_max_hold=False,
            refresh_gslo=False,
            signal_block=True,
            entry_on_touch=False,
            entry_on_touch_hourly=False,
            trade_side=None,
            stab_min_windows=None,
            stab_median_trades_min=None,
            stab_pos_sharpe_frac_min=None,
            stab_median_sharpe_min=1.0,
            stab_beat_frac_min=None,
            stab_median_sharpe_edge=None,
            stab_dd_worst_add_max=None,
            stab_dd_abs_max=None,
        )
        captured: dict[str, str] = {}

        def _fake_prepare(
            epic: str, parsed_args: argparse.Namespace, days_value: int | None
        ) -> dict:
            captured["artifact_root"] = str(getattr(parsed_args, "_artifact_root", ""))
            return {"exit_code": 0, "days": days_value}

        with patch("argparse.ArgumentParser.parse_args", return_value=args):
            with patch.object(
                opt, "_refresh_candles", return_value=None
            ) as mocked_refresh:
                with patch.object(opt, "_strategy_param_overrides", return_value={}):
                    with patch.object(
                        opt, "_prepare_pipeline_for_days", side_effect=_fake_prepare
                    ):
                        with patch.object(
                            opt, "_collect_refined_candidates_for_day", return_value=[]
                        ):
                            with patch.object(
                                opt,
                                "_collect_sweep_candidates_for_day",
                                return_value=[],
                            ):
                                exit_code = opt.main()

        self.assertEqual(exit_code, 1)
        self.assertTrue(captured["artifact_root"])
        self.assertNotEqual(captured["artifact_root"], os.path.join(opt.ROOT, "data"))
        self.assertTrue(os.path.isabs(captured["artifact_root"]))
        mocked_refresh.assert_called_once()

    def test_optimize_startup_login_jitter_applies_only_once_per_process(self) -> None:
        orig_flag = opt._STARTUP_LOGIN_JITTER_DONE
        opt._STARTUP_LOGIN_JITTER_DONE = False
        try:
            with (
                patch.object(opt, "sample_login_jitter_delay", return_value=1.75),
                patch.object(opt.time, "sleep") as mocked_sleep,
            ):
                first = opt._apply_startup_login_jitter_once()
                second = opt._apply_startup_login_jitter_once()
            self.assertAlmostEqual(first, 1.75, places=6)
            self.assertEqual(second, 0.0)
            mocked_sleep.assert_called_once_with(1.75)
        finally:
            opt._STARTUP_LOGIN_JITTER_DONE = orig_flag

    def test_optimize_owner_notification_sends_recorded_issues(self) -> None:
        from django.conf import settings as dj_settings

        orig_issues = list(opt._RUN_ISSUES)
        orig_epic = opt._CURRENT_RUN_EPIC
        try:
            opt._RUN_ISSUES.clear()
            opt._RUN_ISSUES.append("Login failed: Capital login HTTP 429")
            opt._CURRENT_RUN_EPIC = "SOLUSD"
            with (
                patch.object(
                    dj_settings, "NOTIFY_EMAIL", "owner@example.com", create=True
                ),
                patch.object(
                    dj_settings,
                    "DEFAULT_FROM_EMAIL",
                    "fallback@example.com",
                    create=True,
                ),
                patch("django.core.mail.send_mail") as mocked_send,
            ):
                opt._notify_owner_run_issues(
                    exit_code=4,
                    started_at=datetime(2026, 4, 10, 0, 30, tzinfo=timezone.utc),
                    finished_at=datetime(2026, 4, 10, 3, 47, tzinfo=timezone.utc),
                    runtime_seconds=11820.0,
                    exception_text=None,
                )
            mocked_send.assert_called_once()
            args, kwargs = mocked_send.call_args
            self.assertIn("SOLUSD", args[0])
            self.assertIn("HTTP 429", args[1])
            self.assertEqual(args[3], ["owner@example.com"])
            self.assertTrue(kwargs.get("fail_silently"))
        finally:
            opt._RUN_ISSUES.clear()
            opt._RUN_ISSUES.extend(orig_issues)
            opt._CURRENT_RUN_EPIC = orig_epic

    def test_crypto_stability_short_eval_uses_feasible_min_windows(self) -> None:
        args = argparse.Namespace(
            _artifact_root="/tmp",
            entry_on_touch=False,
            entry_on_touch_hourly=True,
            stab_min_windows=None,
            stab_median_trades_min=None,
            stab_pos_sharpe_frac_min=None,
            stab_median_sharpe_min=1.0,
            stab_beat_frac_min=None,
            stab_median_sharpe_edge=None,
            stab_dd_worst_add_max=None,
            stab_dd_abs_max=None,
            signal_block=True,
        )
        captured: dict[str, list[str]] = {}

        def _fake_run(cmd: list[str]):
            captured["cmd"] = list(cmd)
            return argparse.Namespace(returncode=0, stdout="", stderr="")

        with (
            patch.object(opt, "_run", side_effect=_fake_run),
            patch.object(opt, "_load_json_file", return_value={"pass": True}),
        ):
            passed, reasons = opt._stability_check_params(
                "SOLUSD",
                {"wma_period": 10, "entry_on_touch": True},
                args,
                suffix="d500",
                days=500,
                absolute_only=True,
            )

        self.assertTrue(passed)
        self.assertEqual(reasons, [])
        cmd = captured["cmd"]
        self.assertIn("--anchored", cmd)
        self.assertEqual(cmd[cmd.index("--anchored") + 1], "500,180,252")
        self.assertIn("--min-windows", cmd)
        self.assertEqual(cmd[cmd.index("--min-windows") + 1], "3")

    def test_crypto_promotion_confirmation_days_uses_longest_explicit_horizon(
        self,
    ) -> None:
        self.assertEqual(opt._crypto_promotion_confirmation_days([500, 700]), 700)
        self.assertEqual(opt._crypto_promotion_confirmation_days([500, 700, 900]), 900)
        self.assertIsNone(opt._crypto_promotion_confirmation_days([500, 600]))

    def test_optimize_crypto_short_horizon_winner_requires_longer_confirmation(
        self,
    ) -> None:
        candidate = {
            "params": {
                "wma_period": 30,
                "max_hold_days": 4,
                "htf_filter_mode": "wma100",
            },
            "summary": {
                "median_sharpe": 2.8,
                "windows": 7,
                "median_trades": 30.0,
                "worst_dd": -4.3,
                "beat_frac": 1.0,
                "pos_sharpe_frac": 1.0,
            },
            "metrics": {
                "sharpe": 3.0,
                "annual_return_pct": 15.5,
                "max_drawdown_pct": -4.3,
                "trades": 34,
                "winrate_pct": 85.0,
            },
            "days": 500,
            "label": "refined",
            "source": "refined",
        }
        args = argparse.Namespace(
            epic="SOLUSD",
            days=[500, 700],
            capital=10000.0,
            risk=0.01,
            objective="robust",
            min_trades=30,
            min_winrate=None,
            fast=False,
            stage2_mode="local",
            target_dd=5.0,
            top=5,
            apply=False,
            max_wma=45,
            scan_lower_max_hold=False,
            refresh_gslo=False,
            signal_block=True,
            entry_on_touch=False,
            entry_on_touch_hourly=False,
            trade_side=None,
            stab_min_windows=None,
            stab_median_trades_min=None,
            stab_pos_sharpe_frac_min=None,
            stab_median_sharpe_min=1.0,
            stab_beat_frac_min=None,
            stab_median_sharpe_edge=None,
            stab_dd_worst_add_max=None,
            stab_dd_abs_max=None,
        )
        seen_calls: list[tuple[object, object]] = []
        passed_profile = {
            "passed": True,
            "acceptance_class": "crypto",
            "train": {"dsr": 1.0},
            "holdout": {"psr": 0.9, "total_return_pct": 5.0},
            "search": {"effective_trials": 1.0},
            "mc": {},
            "simplicity_score": 0.5,
        }

        def _fake_run_candidate_stability(
            epic: str, parsed_args: argparse.Namespace, cand: dict
        ) -> dict:
            seen_calls.append((cand.get("days"), cand.get("label")))
            return {"passed": True}

        with patch("argparse.ArgumentParser.parse_args", return_value=args):
            with patch.object(opt, "_refresh_candles", return_value=None):
                with patch.object(opt, "_strategy_param_overrides", return_value={}):
                    with patch.object(
                        opt,
                        "_prepare_pipeline_for_days",
                        side_effect=[
                            {"exit_code": 0, "days": 500},
                            {"exit_code": 0, "days": 700},
                        ],
                    ):
                        with patch.object(
                            opt,
                            "_collect_refined_candidates_for_day",
                            side_effect=[[candidate], []],
                        ):
                            with patch.object(
                                opt,
                                "_collect_sweep_candidates_for_day",
                                side_effect=[[], []],
                            ):
                                with patch.object(
                                    opt,
                                    "_apply_cross_run_small_wma_off_guard",
                                    side_effect=lambda candidates, **kwargs: candidates,
                                ):
                                    with patch.object(
                                        opt,
                                        "_candidate_meets_policy_qualification",
                                        return_value=True,
                                    ):
                                        with patch.object(
                                            opt,
                                            "_load_stat_eval_environment",
                                            return_value={
                                                "df": pd.DataFrame(
                                                    {"close": [1.0, 2.0, 3.0]}
                                                ),
                                                "touch_hourly_source": None,
                                            },
                                        ):
                                            with patch.object(
                                                opt,
                                                "build_stat_profile",
                                                return_value=passed_profile,
                                            ):
                                                with patch.object(
                                                    opt,
                                                    "finalize_stat_profile",
                                                    side_effect=lambda profile, **kwargs: profile,
                                                ):
                                                    with patch.object(
                                                        opt,
                                                        "score_statistical_acceptance",
                                                        return_value={
                                                            "score": 0.95,
                                                            "components": {},
                                                        },
                                                    ):
                                                        with patch.object(
                                                            opt,
                                                            "_current_override_stat_profile",
                                                            return_value={
                                                                "passed": False,
                                                                "acceptance_class": "crypto",
                                                                "train": {},
                                                                "holdout": {},
                                                                "search": {},
                                                            },
                                                        ):
                                                            with patch.object(
                                                                opt,
                                                                "_run_candidate_stability",
                                                                side_effect=_fake_run_candidate_stability,
                                                            ):
                                                                exit_code = opt.main()

        self.assertEqual(exit_code, 0)
        self.assertEqual(seen_calls[0], (500, "refined"))
        self.assertEqual(seen_calls[1], (700, "refined-confirm700"))

    def test_stability_check_trims_eval_frame_before_hourly_runtime_load(self) -> None:
        idx = pd.bdate_range("2025-01-01", periods=300)
        df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 200.0, len(idx)),
                "high": np.linspace(101.0, 201.0, len(idx)),
                "low": np.linspace(99.0, 199.0, len(idx)),
                "close": np.linspace(100.5, 200.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )
        seen: dict[str, int] = {}

        def _fake_load_runtime(epic: str, *, day_df: pd.DataFrame | None = None):
            seen["rows"] = 0 if day_df is None else int(len(day_df))
            return None

        argv = [
            "vse_stability_check.py",
            "--epic",
            "USCOCOA",
            "--params",
            '{"max_hold_days": 3}',
            "--days",
            "100",
            "--entry-on-touch-hourly",
        ]
        with patch.object(sys, "argv", argv):
            with patch.object(stab, "_load_df", return_value=df):
                with patch.object(
                    stab,
                    "load_vse_touch_confirm_hourly_runtime",
                    side_effect=_fake_load_runtime,
                ):
                    exit_code = stab.main()
        self.assertEqual(exit_code, 3)
        self.assertEqual(seen.get("rows"), 100)

    def test_optimize_current_fallback_uses_max_configured_days(self) -> None:
        candidate = {
            "params": {"wma_period": 25, "max_hold_days": 3},
            "summary": {
                "median_sharpe": 2.1,
                "windows": 6,
                "median_trades": 22.0,
                "worst_dd": -4.5,
                "beat_frac": 0.72,
                "pos_sharpe_frac": 0.8,
            },
            "metrics": {
                "sharpe": 2.0,
                "annual_return_pct": 18.0,
                "max_drawdown_pct": -4.5,
                "trades": 22,
                "winrate_pct": 58.0,
            },
            "days": 600,
            "label": "refined",
            "source": "refined",
        }
        args = argparse.Namespace(
            epic="USCOCOA",
            days=[600, 1000],
            capital=10000.0,
            risk=0.01,
            objective="robust",
            min_trades=24,
            min_winrate=None,
            fast=False,
            stage2_mode="local",
            target_dd=5.0,
            top=5,
            apply=False,
            max_wma=45,
            scan_lower_max_hold=False,
            refresh_gslo=False,
            signal_block=True,
            entry_on_touch=False,
            entry_on_touch_hourly=True,
            trade_side=None,
            stab_min_windows=None,
            stab_median_trades_min=None,
            stab_pos_sharpe_frac_min=None,
            stab_median_sharpe_min=1.0,
            stab_beat_frac_min=None,
            stab_median_sharpe_edge=None,
            stab_dd_worst_add_max=None,
            stab_dd_abs_max=None,
        )
        seen: dict[str, object] = {}

        def _fake_run_candidate_stability(
            epic: str, parsed_args: argparse.Namespace, cand: dict
        ) -> dict:
            if cand.get("source") == "current":
                seen["days"] = cand.get("days")
            return {"passed": True}

        with patch("argparse.ArgumentParser.parse_args", return_value=args):
            with patch.object(opt, "_refresh_candles", return_value=None):
                with patch.object(
                    opt,
                    "_strategy_param_overrides",
                    return_value={"wma_period": 30, "max_hold_days": 3},
                ):
                    with patch.object(
                        opt,
                        "_prepare_pipeline_for_days",
                        side_effect=[
                            {"exit_code": 0, "days": 600},
                            {"exit_code": 0, "days": 1000},
                        ],
                    ):
                        with patch.object(
                            opt,
                            "_collect_refined_candidates_for_day",
                            return_value=[candidate],
                        ):
                            with patch.object(
                                opt,
                                "_collect_sweep_candidates_for_day",
                                return_value=[],
                            ):
                                with patch.object(
                                    opt,
                                    "_load_stat_eval_environment",
                                    return_value={
                                        "df": pd.DataFrame({"close": [1.0]}),
                                        "touch_hourly_source": None,
                                    },
                                ):
                                    with patch.object(
                                        opt,
                                        "build_stat_profile",
                                        return_value={
                                            "passed": False,
                                            "acceptance_class": "noncrypto",
                                            "reasons": ["holdout_psr low"],
                                            "train": {"dsr": 0.9},
                                            "holdout": {
                                                "psr": 0.4,
                                                "total_return_pct": 0.5,
                                            },
                                            "search": {
                                                "effective_trials": 1.0,
                                                "pbo": None,
                                                "pbo_combos": 0,
                                            },
                                            "mc": {},
                                            "simplicity_score": 0.5,
                                        },
                                    ):
                                        with patch.object(
                                            opt,
                                            "_current_override_stat_profile",
                                            return_value={
                                                "passed": True,
                                                "acceptance_class": "noncrypto",
                                                "train": {"dsr": 1.0},
                                                "holdout": {
                                                    "psr": 1.0,
                                                    "total_return_pct": 5.0,
                                                },
                                                "search": {"effective_trials": 1.0},
                                            },
                                        ):
                                            with patch.object(
                                                opt,
                                                "_run_candidate_stability",
                                                side_effect=_fake_run_candidate_stability,
                                            ):
                                                exit_code = opt.main()
        self.assertEqual(seen.get("days"), 1000)

    def test_current_override_stat_profile_requires_exact_acceptance_record(
        self,
    ) -> None:
        args = argparse.Namespace(
            _current_overrides={"wma_period": 45, "max_hold_days": 4},
            capital=10000.0,
            risk=0.01,
            signal_block=True,
            entry_on_touch=False,
            entry_on_touch_hourly=False,
            trade_side=None,
        )
        env_cache: dict = {}
        profile_cache: dict = {}
        df = pd.DataFrame(
            {
                "open": [100.0, 101.0, 102.0],
                "high": [101.0, 102.0, 103.0],
                "low": [99.0, 100.0, 101.0],
                "close": [100.5, 101.5, 102.5],
                "volume": [1000.0, 1000.0, 1000.0],
            },
            index=pd.bdate_range("2026-01-01", periods=3),
        )
        with (
            patch.object(
                opt,
                "_load_stat_eval_environment",
                return_value={"df": df, "touch_hourly_source": None},
            ),
            patch.object(opt, "get_model_acceptance_record", return_value=None),
            patch.object(opt, "build_stat_profile") as mocked_build,
        ):
            profile = opt._current_override_stat_profile(
                "GOLD",
                args,
                days_value=1000,
                env_cache=env_cache,
                profile_cache=profile_cache,
            )
        self.assertFalse(profile["passed"])
        self.assertEqual(profile["reasons"], ["missing_exact_optimizer_acceptance"])
        mocked_build.assert_not_called()

    def test_gate_combo_score_rewards_tail_safety(self) -> None:
        risky = policy.score_gate_combo(
            {"sharpe": 6.8, "ann_return_pct": 700.0, "total_return_pct": 320.0},
            mc_summary={"mc_p05_total_return_pct": 40.0, "mc_p95_max_dd_pct": 16.0},
            skipped_entries=140,
            skipped_cap=200,
        )
        safer = policy.score_gate_combo(
            {"sharpe": 6.6, "ann_return_pct": 680.0, "total_return_pct": 315.0},
            mc_summary={"mc_p05_total_return_pct": 90.0, "mc_p95_max_dd_pct": 8.0},
            skipped_entries=110,
            skipped_cap=200,
        )
        self.assertGreater(safer["score"], risky["score"])

    def test_setup_policy_score_prefers_better_recent_mix(self) -> None:
        weak = policy.score_setup_candidate(
            {
                "scores": {
                    "sharpe_recent_adjusted": 2.8,
                    "recent_overlay_score": 0.05,
                    "ann_return": 18.0,
                    "win_rate": 0.61,
                },
                "raw": {"end_capital": 10650.0},
            }
        )
        strong = policy.score_setup_candidate(
            {
                "scores": {
                    "sharpe_recent_adjusted": 2.7,
                    "recent_overlay_score": 0.95,
                    "ann_return": 28.0,
                    "win_rate": 0.68,
                },
                "raw": {"end_capital": 11050.0},
            }
        )
        self.assertGreater(strong["score"], weak["score"])

    def test_gate_daily_fetch_bars_expand_for_non_crypto(self) -> None:
        self.assertEqual(
            gate._required_daily_fetch_bars_for_gate("DOGEUSD", "DOGE/USD", 620), 623
        )
        self.assertEqual(
            gate._required_daily_fetch_bars_for_gate("NATURALGAS", "Natural Gas", 620),
            898,
        )

    def test_first_swing_profiles_expand_to_explicit_numeric_values(self) -> None:
        profiles = sel.first_swing_profiles(
            {"disable_min_first_swing": True}, exhaustive=False
        )
        mins = sorted(
            int(profile.get("min_first_swing", 0) or 0) for profile in profiles
        )
        self.assertEqual(mins, [1, 2, 3, 4])
        disabled_lookup = {
            int(p.get("min_first_swing", 0) or 0): bool(
                p.get("disable_min_first_swing")
            )
            for p in profiles
        }
        self.assertTrue(disabled_lookup[1])
        self.assertFalse(disabled_lookup[2])
        self.assertFalse(disabled_lookup[3])
        self.assertFalse(disabled_lookup[4])

    def test_robust_window_recency_weights_favor_nearer_windows(self) -> None:
        labels = ["last_756", "last_504", "last_252", "roll_496_748", "roll_748_1000"]
        weights = sel.robust_window_recency_weights(labels, 1000)
        weight_map = dict(zip(labels, weights))
        self.assertGreater(weight_map["last_252"], weight_map["last_504"])
        self.assertGreater(weight_map["last_504"], weight_map["last_756"])
        self.assertGreater(weight_map["roll_748_1000"], weight_map["roll_496_748"])

    def test_touch_fragility_penalty_includes_first_swing_disabled(self) -> None:
        penalty, comps = sel.touch_fragility_penalty(
            {
                "entry_on_touch": True,
                "disable_min_first_swing": True,
                "entry_volume_filter_mode": "high_vs_avg",
                "regime_filter_mode": "er",
                "impulse_atr_mult": 2.0,
            },
            epic="SILVER",
        )
        self.assertAlmostEqual(penalty, 0.08, places=6)
        self.assertAlmostEqual(comps.get("first_swing_disabled", 0.0), 0.08, places=6)

    def test_recent_behavior_penalty_targets_biweekly_crypto_only(self) -> None:
        summary = {
            "recent_overlay_available": 1,
            "recent_short_trades": 7,
            "recent_medium_trades": 11,
            "recent_short_cluster_count_3d": 2,
            "recent_short_loss_rate": 0.75,
        }
        penalty_crypto, comps_crypto = sel.recent_behavior_penalty(summary, "DOGEUSD")
        penalty_monthly, comps_monthly = sel.recent_behavior_penalty(summary, "SILVER")
        self.assertGreater(penalty_crypto, 0.0)
        self.assertTrue(any(float(v) > 0.0 for v in comps_crypto.values()))
        self.assertEqual(penalty_monthly, 0.0)
        self.assertTrue(all(float(v) == 0.0 for v in comps_monthly.values()))

    def test_recent_overlay_gate_decision_requires_recent_sharpe_above_min(
        self,
    ) -> None:
        passed, info = sel.recent_overlay_gate_decision(
            {
                "recent_overlay_available": 1,
                "recent_short_used": True,
                "recent_short_sharpe": 1.9,
                "recent_medium_used": True,
                "recent_medium_sharpe": 1.8,
                "recent_overlay_score": 1.85,
            },
            "DOGEUSD",
        )
        self.assertFalse(passed)
        self.assertEqual(info["reason"], "recent_sharpe_below_min")

    def test_recent_overlay_setup_decision_softens_weak_recent_sharpe(self) -> None:
        passed, info = sel.recent_overlay_setup_decision(
            {
                "recent_overlay_available": 1,
                "recent_short_used": True,
                "recent_short_trades": 3,
                "recent_short_sharpe": 0.5,
                "recent_short_coverage": 1.0,
                "recent_medium_used": True,
                "recent_medium_trades": 5,
                "recent_medium_sharpe": 1.2,
                "recent_medium_coverage": 1.0,
                "recent_overlay_score": 0.8,
            },
            "USCOCOA",
        )
        self.assertTrue(passed)
        self.assertEqual(info["reason"], "recent_sharpe_soft_weak")
        self.assertAlmostEqual(info["recent_best_sharpe"], 1.2)

    def test_recent_overlay_setup_decision_rejects_both_negative_full_windows(
        self,
    ) -> None:
        passed, info = sel.recent_overlay_setup_decision(
            {
                "recent_overlay_available": 1,
                "recent_short_used": True,
                "recent_short_trades": 3,
                "recent_short_sharpe": -0.1,
                "recent_short_coverage": 1.0,
                "recent_medium_used": True,
                "recent_medium_trades": 5,
                "recent_medium_sharpe": -0.2,
                "recent_medium_coverage": 1.0,
                "recent_overlay_score": -0.15,
            },
            "USCOCOA",
        )
        self.assertFalse(passed)
        self.assertEqual(info["reason"], "recent_both_windows_negative")

    def test_recent_overlay_setup_decision_rejects_recent_loss_cluster(self) -> None:
        passed, info = sel.recent_overlay_setup_decision(
            {
                "recent_overlay_available": 1,
                "recent_short_used": True,
                "recent_short_trades": 5,
                "recent_short_sharpe": 1.4,
                "recent_short_coverage": 1.0,
                "recent_short_loss_rate": 0.6,
                "recent_short_cluster_count_3d": 1,
                "recent_medium_used": True,
                "recent_medium_trades": 6,
                "recent_medium_sharpe": 1.6,
                "recent_medium_coverage": 1.0,
                "recent_overlay_score": 1.5,
            },
            "DOGEUSD",
        )
        self.assertFalse(passed)
        self.assertEqual(info["reason"], "recent_short_loss_cluster")

    def test_recent_overlay_gate_decision_passes_if_any_usable_recent_window_is_strong(
        self,
    ) -> None:
        passed, info = sel.recent_overlay_gate_decision(
            {
                "recent_overlay_available": 1,
                "recent_short_used": False,
                "recent_medium_used": True,
                "recent_medium_sharpe": 2.4,
                "recent_overlay_score": 2.4,
            },
            "DOGEUSD",
        )
        self.assertTrue(passed)
        self.assertEqual(info["reason"], "passed")

    def test_setup_normalize_scores_computes_annual_return_from_equity(self) -> None:
        scores = sotd._normalize_scores(
            {
                "win_ratio": 0.5,
                "sharpe": 2.1,
                "ann_return": 0.0,
                "equity_index": [
                    "2026-01-01T00:00:00",
                    "2026-01-02T00:00:00",
                    "2026-01-05T00:00:00",
                    "2026-01-06T00:00:00",
                ],
                "equity_curve": [10000.0, 10100.0, 10250.0, 10300.0],
            }
        )
        self.assertIsInstance(scores["ann_return"], float)
        self.assertGreater(scores["ann_return"], 0.0)

    def test_load_candles_cache_uses_alternate_repo_history_without_overwriting_current_rows(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            work_root = os.path.join(tmpdir, "work")
            live_root = os.path.join(tmpdir, "live")
            os.makedirs(os.path.join(work_root, "data", "candles"), exist_ok=True)
            os.makedirs(os.path.join(live_root, "data", "candles"), exist_ok=True)

            work_df = pd.DataFrame(
                {
                    "date": ["2026-01-02T00:00:00Z"],
                    "open": [100.0],
                    "high": [101.0],
                    "low": [99.0],
                    "close": [100.5],
                    "volume": [1000.0],
                }
            )
            live_df = pd.DataFrame(
                {
                    "date": ["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"],
                    "open": [98.0, 200.0],
                    "high": [99.0, 201.0],
                    "low": [97.0, 199.0],
                    "close": [98.5, 200.5],
                    "volume": [900.0, 1900.0],
                }
            )
            work_df.to_csv(
                os.path.join(work_root, "data", "candles", "DOGEUSD_DAY.csv"),
                index=False,
            )
            live_df.to_csv(
                os.path.join(live_root, "data", "candles", "DOGEUSD_DAY.csv"),
                index=False,
            )

            with patch.object(
                sotd, "_candles_cache_repo_roots", return_value=[work_root, live_root]
            ):
                df = sotd._load_candles_cache("DOGEUSD", "DAY")

            self.assertEqual(len(df), 2)
            self.assertIn(pd.Timestamp("2026-01-01T00:00:00"), df.index)
            self.assertAlmostEqual(
                float(df.loc[pd.Timestamp("2026-01-02T00:00:00"), "close"]),
                100.5,
                places=6,
            )

    def test_candles_cache_read_and_save_drop_malformed_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = os.path.join(tmpdir, "GOLD_DAY.csv")
            pd.DataFrame(
                {
                    "date": ["2026-04-28", None],
                    "open": [4692.125, 4822.12],
                    "high": [4701.365, np.nan],
                    "low": [4554.785, np.nan],
                    "close": [4590.14, np.nan],
                    "volume": [457003.0, np.nan],
                }
            ).to_csv(cache_path, index=False)

            read_df = sotd._read_candles_cache_file(cache_path)
            self.assertEqual(len(read_df), 1)
            self.assertFalse(read_df.index.hasnans)
            self.assertEqual(pd.Timestamp("2026-04-28"), read_df.index[0])

            new_df = pd.DataFrame(
                {
                    "open": [4595.78],
                    "high": [4610.54],
                    "low": [4534.70],
                    "close": [4538.74],
                    "volume": [240037.0],
                },
                index=pd.DatetimeIndex([pd.Timestamp("2026-04-29")], name="date"),
            )
            with patch.object(sotd, "_candles_cache_path", return_value=cache_path):
                sotd._save_candles_cache("GOLD", new_df, resolution="DAY")

            saved = pd.read_csv(cache_path)
            parsed_dates = pd.to_datetime(saved["date"], errors="coerce")
            self.assertEqual(int(parsed_dates.isna().sum()), 0)
            self.assertEqual(
                int(
                    saved[["open", "high", "low", "close", "volume"]]
                    .isna()
                    .any(axis=1)
                    .sum()
                ),
                0,
            )
            self.assertEqual(len(saved), 2)

    def test_gate_passes_gate_forwards_epic_to_recent_decision(self) -> None:
        metrics = {"180": {"sharpe": 2.5, "ann_return_pct": 20.0}}
        with patch.object(
            gate, "recent_overlay_gate_decision", return_value=(True, {"passed": True})
        ) as mocked:
            passed = gate._passes_gate(
                metrics,
                [180],
                2.0,
                12.5,
                "all",
                epic="DOGEUSD",
                recent_summary={"recent_overlay_available": 1},
            )
        self.assertTrue(passed)
        mocked.assert_called_once()
        args, _kwargs = mocked.call_args
        self.assertEqual(args[1], "DOGEUSD")

    def test_gate_decision_requires_model_acceptance(self) -> None:
        metrics = {"180": {"sharpe": 2.5, "ann_return_pct": 20.0}}
        with patch.object(
            gate,
            "recent_overlay_gate_decision",
            return_value=(True, {"passed": True, "reason": "passed"}),
        ):
            decision = gate._gate_decision(
                metrics,
                [180],
                2.0,
                12.5,
                "all",
                epic="GOLD",
                recent_summary={"recent_overlay_available": 1},
                stat_profile={"passed": False, "reasons": ["train_dsr 0.100 < 0.750"]},
            )
        self.assertFalse(decision["passed"])
        self.assertFalse(decision["model_passed"])
        self.assertIn("stat_accept:train_dsr 0.100 < 0.750", decision["reasons"])

    def test_gate_main_requires_exact_optimizer_acceptance_record(self) -> None:
        idx = pd.bdate_range("2024-01-01", periods=520)
        day_df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 110.0, len(idx)),
                "high": np.linspace(101.0, 111.0, len(idx)),
                "low": np.linspace(99.0, 109.0, len(idx)),
                "close": np.linspace(100.5, 110.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "gate.json")
            argv = [
                "vse_build_instrument_gate.py",
                "--strategy",
                "Volume Second Entry",
                "--universe",
                "dogeusd",
                "--output",
                out_path,
            ]
            with (
                patch("sys.argv", argv),
                patch.object(
                    gate,
                    "_load_best_rows",
                    return_value=[
                        {
                            "epic": "DOGEUSD",
                            "symbol": "DOGE/USD",
                            "instrument_name": "DogeCoin",
                        }
                    ],
                ),
                patch.object(gate, "_required_history_for_strategy", return_value=80),
                patch.object(gate, "_refresh_candles", return_value=None),
                patch.object(gate, "_load_candles_cache", return_value=day_df),
                patch.object(
                    gate,
                    "_window_metrics",
                    return_value={
                        "sharpe": 2.5,
                        "ann_return_pct": 20.0,
                        "trades": 20,
                        "wins": 12,
                        "win_ratio": 0.6,
                        "winrate_pct": 60.0,
                        "trade_entry_times": [],
                    },
                ),
                patch.object(
                    gate,
                    "build_recent_overlay_summary",
                    return_value={"recent_overlay_available": 1},
                ),
                patch.object(
                    gate,
                    "recent_overlay_gate_decision",
                    return_value=(True, {"passed": True, "reason": "passed"}),
                ),
                patch.object(gate, "get_model_acceptance_record", return_value=None),
                patch.object(
                    gate,
                    "_evaluate_gate_portfolio",
                    return_value={
                        "take_all_cash_skip": {
                            "skipped_entries": 0,
                            "sharpe": 0.0,
                            "ann_return_pct": 0.0,
                            "total_return_pct": 0.0,
                        }
                    },
                ),
                patch.object(
                    gate, "monte_carlo_daily_return_summary", return_value=None
                ),
                patch.object(gate, "append_gate_history_record", return_value=None),
                patch.object(
                    gate,
                    "get_registry",
                    return_value={
                        "Volume Second Entry": lambda **_kw: (lambda *_a, **_k: {})
                    },
                ),
            ):
                gate.main()

            with open(out_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            entry = data["instruments"]["DOGEUSD"]
            self.assertFalse(entry["enabled"])
            self.assertFalse(entry["model_accepted"])
            self.assertEqual(
                entry["statistical_acceptance_source"], "missing_optimizer_record"
            )
            self.assertIn(
                "missing_exact_optimizer_acceptance",
                entry["statistical_acceptance"]["reasons"],
            )
            self.assertIn(
                "stat_accept:missing_exact_optimizer_acceptance",
                entry["gate_decision"]["reasons"],
            )

    def test_get_model_acceptance_record_accepts_v2_and_v3_only(self) -> None:
        params = {"wma_period": 34, "entry_on_touch": True}
        hashed = stats.params_hash(params)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "model_acceptance.json")

            def write_record(version: str) -> None:
                payload = {
                    "version": version,
                    "generated_at": "2026-04-08T00:00:00+00:00",
                    "records": {
                        "UNIUSD": {
                            "epic": "UNIUSD",
                            "params_hash": hashed,
                            "stats_policy_version": version,
                            "passed": True,
                            "proxy_mode": False,
                        }
                    },
                }
                with open(path, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh)

            write_record("v2")
            rec_v2 = stats.get_model_acceptance_record("UNIUSD", params, path=path)
            self.assertIsInstance(rec_v2, dict)
            self.assertEqual(rec_v2["stats_policy_version"], "v2")

            write_record("v3")
            rec_v3 = stats.get_model_acceptance_record("UNIUSD", params, path=path)
            self.assertIsInstance(rec_v3, dict)
            self.assertEqual(rec_v3["stats_policy_version"], "v3")

            write_record("v1")
            self.assertIsNone(
                stats.get_model_acceptance_record("UNIUSD", params, path=path)
            )

    def test_get_model_acceptance_record_ignores_runtime_only_fields(self) -> None:
        params = {
            "wma_period": 45,
            "entry_on_touch": True,
            "vol_exit_mode": "avg20",
        }
        runtime_params = {
            **params,
            "gslo_min_stop_pct": 1.5,
            "entry_touch_confirm_resolution": "HOUR",
            "intraday_runtime": {
                "__kind__": "vse_touch_confirm_hourly_runtime_v1",
                "by_day": {},
            },
            "risk_pct": 0.01,
            "epic": "USCOCOA",
            "symbol": "USCOCOA",
        }
        hashed = stats.params_hash(params)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "model_acceptance.json")
            payload = {
                "version": "v2",
                "generated_at": "2026-04-08T00:00:00+00:00",
                "records": {
                    "USCOCOA": {
                        "epic": "USCOCOA",
                        "params_hash": hashed,
                        "stats_policy_version": "v2",
                        "passed": True,
                        "proxy_mode": False,
                    }
                },
            }
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            rec = stats.get_model_acceptance_record(
                "USCOCOA", runtime_params, path=path
            )
            self.assertIsInstance(rec, dict)
            self.assertEqual(rec["params_hash"], hashed)

    def test_finalize_stat_profile_rejects_low_holdout_sample(self) -> None:
        profile = {
            "acceptance_class": "crypto",
            "train": {
                "trades": 40,
                "effective_n": 120.0,
                "sharpe_hac_period": 0.35,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "holdout": {
                "trades": 3,
                "effective_n": 14.0,
                "sharpe_hac_period": 0.15,
                "total_return_pct": -1.0,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "search": {"effective_trials": 24.0},
            "mc": {
                "mc_p05_total_return_pct": -12.0,
                "mc_p95_max_dd_pct": 16.0,
            },
            "simplicity_score": 0.5,
        }
        finalized = stats.finalize_stat_profile(
            profile,
            search_effective_trials=24.0,
            pbo=0.10,
            pbo_combos=12,
            proxy_mode=False,
        )
        self.assertFalse(finalized["passed"])
        reasons = " | ".join(finalized["reasons"])
        self.assertIn("holdout_trades 3 < 4", reasons)
        self.assertIn("holdout_neff 14.0 < 15.0", reasons)
        self.assertIn("holdout_total_return_pct -1.00 <= 0.00", reasons)

    def test_finalize_stat_profile_rejects_tighter_mc_dd_cap(self) -> None:
        profile = {
            "acceptance_class": "crypto",
            "train": {
                "trades": 40,
                "effective_n": 120.0,
                "sharpe_hac_period": 0.35,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "holdout": {
                "trades": 8,
                "effective_n": 40.0,
                "sharpe_hac_period": 0.20,
                "total_return_pct": 3.0,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "search": {"effective_trials": 2.0},
            "mc": {
                "mc_p05_total_return_pct": 5.0,
                "mc_p95_max_dd_pct": 12.5,
            },
            "simplicity_score": 0.5,
        }
        finalized = stats.finalize_stat_profile(
            profile,
            search_effective_trials=2.0,
            search_family_count=5,
            pbo=0.10,
            pbo_combos=12,
            proxy_mode=False,
        )
        self.assertFalse(finalized["passed"])
        self.assertIn(
            "mc_p95_max_dd_pct 12.50 > 12.00", " | ".join(finalized["reasons"])
        )

    def test_finalize_stat_profile_softens_high_pbo_for_clone_bank(self) -> None:
        profile = {
            "acceptance_class": "crypto",
            "train": {
                "trades": 40,
                "effective_n": 120.0,
                "sharpe_hac_period": 0.35,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "holdout": {
                "trades": 8,
                "effective_n": 40.0,
                "sharpe_hac_period": 0.20,
                "total_return_pct": 3.0,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "search": {"effective_trials": 1.2},
            "mc": {
                "mc_p05_total_return_pct": 5.0,
                "mc_p95_max_dd_pct": 8.0,
            },
            "simplicity_score": 0.5,
        }
        finalized = stats.finalize_stat_profile(
            profile,
            search_effective_trials=1.2,
            search_family_count=3,
            pbo=0.95,
            pbo_combos=70,
            proxy_mode=False,
        )
        self.assertTrue(finalized["passed"])
        self.assertFalse(finalized["search"]["pbo_enforced"])
        self.assertNotIn("pbo 0.950 > 0.200", " | ".join(finalized["reasons"]))

    def test_finalize_stat_profile_enforces_high_pbo_for_diverse_bank(self) -> None:
        profile = {
            "acceptance_class": "crypto",
            "train": {
                "trades": 40,
                "effective_n": 120.0,
                "sharpe_hac_period": 0.35,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "holdout": {
                "trades": 8,
                "effective_n": 40.0,
                "sharpe_hac_period": 0.20,
                "total_return_pct": 3.0,
                "skew": 0.0,
                "kurtosis": 3.0,
            },
            "search": {"effective_trials": 2.0},
            "mc": {
                "mc_p05_total_return_pct": 5.0,
                "mc_p95_max_dd_pct": 8.0,
            },
            "simplicity_score": 0.5,
        }
        finalized = stats.finalize_stat_profile(
            profile,
            search_effective_trials=2.0,
            search_family_count=5,
            pbo=0.95,
            pbo_combos=70,
            proxy_mode=False,
        )
        self.assertFalse(finalized["passed"])
        self.assertTrue(finalized["search"]["pbo_enforced"])
        self.assertIn("pbo 0.950 > 0.200", " | ".join(finalized["reasons"]))

    def test_gate_main_writes_disabled_entry_for_insufficient_history(self) -> None:
        idx = pd.bdate_range("2026-01-01", periods=40)
        short_df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 110.0, len(idx)),
                "high": np.linspace(101.0, 111.0, len(idx)),
                "low": np.linspace(99.0, 109.0, len(idx)),
                "close": np.linspace(100.5, 110.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "gate.json")
            argv = [
                "vse_build_instrument_gate.py",
                "--strategy",
                "Volume Second Entry",
                "--universe",
                "dogeusd",
                "--output",
                out_path,
            ]
            with (
                patch("sys.argv", argv),
                patch.object(
                    gate,
                    "_load_best_rows",
                    return_value=[
                        {
                            "epic": "DOGEUSD",
                            "symbol": "DOGE/USD",
                            "instrument_name": "DogeCoin",
                        }
                    ],
                ),
                patch.object(gate, "_required_history_for_strategy", return_value=80),
                patch.object(gate, "_refresh_candles", return_value=None),
                patch.object(gate, "_load_candles_cache", return_value=short_df),
                patch.object(gate, "append_gate_history_record", return_value=None),
                patch.object(
                    gate,
                    "get_registry",
                    return_value={
                        "Volume Second Entry": lambda **_kw: (lambda *_a, **_k: {})
                    },
                ),
            ):
                gate.main()

            with open(out_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            entry = data["instruments"]["DOGEUSD"]
            self.assertFalse(entry["enabled"])
            self.assertEqual(
                entry["gate_error"]["reason"], "insufficient_daily_history"
            )
            self.assertEqual(entry["gate_error"]["available_daily_bars"], len(short_df))
            self.assertIn("DOGEUSD", data["instruments"])

    def test_gate_main_fails_closed_when_hourly_touch_runtime_missing(self) -> None:
        idx = pd.bdate_range("2024-01-01", periods=520)
        day_df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 110.0, len(idx)),
                "high": np.linspace(101.0, 111.0, len(idx)),
                "low": np.linspace(99.0, 109.0, len(idx)),
                "close": np.linspace(100.5, 110.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "gate.json")
            argv = [
                "vse_build_instrument_gate.py",
                "--strategy",
                "Volume Second Entry",
                "--universe",
                "dogeusd",
                "--output",
                out_path,
                "--vse-entry-on-touch-hourly",
            ]
            with (
                patch("sys.argv", argv),
                patch.object(
                    gate,
                    "_load_best_rows",
                    return_value=[
                        {
                            "epic": "DOGEUSD",
                            "symbol": "DOGE/USD",
                            "instrument_name": "DogeCoin",
                        }
                    ],
                ),
                patch.object(gate, "_required_history_for_strategy", return_value=80),
                patch.object(gate, "_refresh_candles", return_value=None),
                patch.object(gate, "_load_candles_cache", return_value=day_df),
                patch.object(
                    gate, "load_vse_touch_confirm_hourly_runtime", return_value=None
                ),
                patch.object(gate, "append_gate_history_record", return_value=None),
                patch.object(
                    gate,
                    "get_registry",
                    return_value={
                        "Volume Second Entry": lambda **_kw: (lambda *_a, **_k: {})
                    },
                ),
            ):
                gate.main()

            with open(out_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            entry = data["instruments"]["DOGEUSD"]
            self.assertFalse(entry["enabled"])
            self.assertEqual(
                entry["gate_error"]["reason"], "hourly_touch_confirm_missing"
            )

    def test_gate_main_trims_trailing_daily_bar_when_hourly_lags(self) -> None:
        idx = pd.bdate_range("2024-01-01", periods=520)
        day_df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 110.0, len(idx)),
                "high": np.linspace(101.0, 111.0, len(idx)),
                "low": np.linspace(99.0, 109.0, len(idx)),
                "close": np.linspace(100.5, 110.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )
        last_hourly_day = idx[-2]
        hourly_idx = pd.date_range(
            last_hourly_day,
            last_hourly_day + pd.Timedelta(hours=5),
            freq="h",
        )
        hour_df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 101.0, len(hourly_idx)),
                "high": np.linspace(101.0, 102.0, len(hourly_idx)),
                "low": np.linspace(99.0, 100.0, len(hourly_idx)),
                "close": np.linspace(100.5, 101.5, len(hourly_idx)),
                "volume": np.full(len(hourly_idx), 100.0),
            },
            index=hourly_idx,
        )
        acceptance = {
            "stats_policy_version": stats.STATS_POLICY_VERSION,
            "passed": True,
            "proxy_mode": False,
            "search": {"effective_trials": 1.0},
        }
        runtime = {
            "__kind__": "vse_touch_confirm_hourly_runtime_v1",
            "use_side": False,
            "by_day": {last_hourly_day.date(): {}},
            "start_day": last_hourly_day.date(),
            "end_day": last_hourly_day.date(),
        }

        def fake_load_cache(_epic: str, timeframe: str):
            if str(timeframe).upper() == "DAY":
                return day_df
            if str(timeframe).upper() == "HOUR":
                return hour_df
            return None

        def fake_load_runtime(_epic: str, *, day_df: pd.DataFrame | None = None):
            if not isinstance(day_df, pd.DataFrame) or day_df.empty:
                return None
            if (
                pd.Timestamp(day_df.index.max()).normalize()
                > pd.Timestamp(last_hourly_day).normalize()
            ):
                return None
            return runtime

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "gate.json")
            argv = [
                "vse_build_instrument_gate.py",
                "--strategy",
                "Volume Second Entry",
                "--universe",
                "dogeusd",
                "--output",
                out_path,
                "--vse-entry-on-touch-hourly",
            ]
            with (
                patch("sys.argv", argv),
                patch.object(
                    gate,
                    "_load_best_rows",
                    return_value=[
                        {
                            "epic": "DOGEUSD",
                            "symbol": "DOGE/USD",
                            "instrument_name": "DogeCoin",
                        }
                    ],
                ),
                patch.object(gate, "_required_history_for_strategy", return_value=80),
                patch.object(gate, "_refresh_candles", return_value=None),
                patch.object(gate, "_load_candles_cache", side_effect=fake_load_cache),
                patch.object(
                    gate,
                    "load_vse_touch_confirm_hourly_runtime",
                    side_effect=fake_load_runtime,
                ),
                patch.object(
                    gate,
                    "_window_metrics",
                    return_value={
                        "sharpe": 2.5,
                        "ann_return_pct": 20.0,
                        "trades": 20,
                        "wins": 12,
                        "win_ratio": 0.6,
                        "winrate_pct": 60.0,
                        "trade_entry_times": [],
                    },
                ),
                patch.object(
                    gate,
                    "build_recent_overlay_summary",
                    return_value={"recent_overlay_available": 1},
                ),
                patch.object(
                    gate,
                    "recent_overlay_gate_decision",
                    return_value=(True, {"passed": True, "reason": "passed"}),
                ),
                patch.object(
                    gate, "get_model_acceptance_record", return_value=acceptance
                ),
                patch.object(
                    gate,
                    "_evaluate_gate_portfolio",
                    return_value={
                        "take_all_cash_skip": {
                            "skipped_entries": 0,
                            "sharpe": 3.0,
                            "ann_return_pct": 25.0,
                            "total_return_pct": 12.0,
                            "daily_returns": [0.01, -0.005],
                            "daily_return_index": ["2024-01-01", "2024-01-02"],
                        }
                    },
                ),
                patch.object(
                    gate,
                    "monte_carlo_daily_return_summary",
                    return_value={
                        "mc_p95_max_dd_pct": 5.0,
                        "mc_p05_total_return_pct": 2.0,
                    },
                ),
                patch.object(gate, "append_gate_history_record", return_value=None),
                patch.object(
                    gate,
                    "get_registry",
                    return_value={
                        "Volume Second Entry": lambda **_kw: (lambda *_a, **_k: {})
                    },
                ),
            ):
                gate.main()

            with open(out_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            entry = data["instruments"]["DOGEUSD"]
            self.assertTrue(entry["enabled"])
            self.assertEqual(entry["statistical_acceptance_source"], "optimizer_record")
            self.assertEqual(entry.get("gate_error"), {})

    def test_gate_main_rejects_portfolio_mc_drawdown_above_cap(self) -> None:
        idx = pd.bdate_range("2024-01-01", periods=520)
        day_df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 110.0, len(idx)),
                "high": np.linspace(101.0, 111.0, len(idx)),
                "low": np.linspace(99.0, 109.0, len(idx)),
                "close": np.linspace(100.5, 110.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )
        acceptance = {
            "stats_policy_version": stats.STATS_POLICY_VERSION,
            "acceptance_class": "crypto",
            "days_window": 700,
            "proxy_mode": False,
            "passed": True,
            "reasons": [],
            "train": {"dsr": 0.95},
            "holdout": {"psr": 0.75, "total_return_pct": 4.0},
            "search": {
                "effective_trials": 2.0,
                "pbo": 0.10,
                "pbo_combos": 12,
                "pbo_enforced": True,
            },
            "mc": {"mc_p05_total_return_pct": 5.0, "mc_p95_max_dd_pct": 8.0},
            "simplicity_score": 0.5,
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            out_path = os.path.join(tmpdir, "gate.json")
            argv = [
                "vse_build_instrument_gate.py",
                "--strategy",
                "Volume Second Entry",
                "--universe",
                "dogeusd",
                "--output",
                out_path,
                "--portfolio-mc-p95-max-dd",
                "10.0",
            ]
            with (
                patch("sys.argv", argv),
                patch.object(
                    gate,
                    "_load_best_rows",
                    return_value=[
                        {
                            "epic": "DOGEUSD",
                            "symbol": "DOGE/USD",
                            "instrument_name": "DogeCoin",
                        }
                    ],
                ),
                patch.object(gate, "_required_history_for_strategy", return_value=80),
                patch.object(gate, "_refresh_candles", return_value=None),
                patch.object(gate, "_load_candles_cache", return_value=day_df),
                patch.object(
                    gate,
                    "_window_metrics",
                    return_value={
                        "sharpe": 2.5,
                        "ann_return_pct": 20.0,
                        "trades": 20,
                        "wins": 12,
                        "win_ratio": 0.6,
                        "winrate_pct": 60.0,
                        "trade_entry_times": [],
                    },
                ),
                patch.object(
                    gate,
                    "build_recent_overlay_summary",
                    return_value={"recent_overlay_available": 1},
                ),
                patch.object(
                    gate,
                    "recent_overlay_gate_decision",
                    return_value=(True, {"passed": True, "reason": "passed"}),
                ),
                patch.object(
                    gate, "get_model_acceptance_record", return_value=acceptance
                ),
                patch.object(
                    gate,
                    "_evaluate_gate_portfolio",
                    return_value={
                        "take_all_cash_skip": {
                            "skipped_entries": 0,
                            "sharpe": 3.0,
                            "ann_return_pct": 25.0,
                            "total_return_pct": 12.0,
                            "daily_returns": [0.01, -0.005],
                            "daily_return_index": ["2024-01-01", "2024-01-02"],
                        }
                    },
                ),
                patch.object(
                    gate,
                    "monte_carlo_daily_return_summary",
                    return_value={
                        "mc_p95_max_dd_pct": 11.0,
                        "mc_p05_total_return_pct": 2.0,
                    },
                ),
                patch.object(gate, "append_gate_history_record", return_value=None),
                patch.object(
                    gate,
                    "get_registry",
                    return_value={
                        "Volume Second Entry": lambda **_kw: (lambda *_a, **_k: {})
                    },
                ),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    gate.main()
            self.assertIn(
                "Portfolio MC drawdown cap exceeded for final gate", str(ctx.exception)
            )

    def test_recent_overlay_setup_adjusted_sharpe_uses_overlay(self) -> None:
        adjusted = sel.recent_overlay_setup_adjusted_sharpe(
            2.0,
            {"recent_overlay_available": 1, "recent_overlay_score": 1.2},
            "DOGEUSD",
        )
        self.assertAlmostEqual(adjusted, 2.3, places=6)

    def test_recent_overlay_setup_adjusted_sharpe_penalizes_weak_recent_window(
        self,
    ) -> None:
        adjusted = sel.recent_overlay_setup_adjusted_sharpe(
            2.0,
            {
                "recent_overlay_available": 1,
                "recent_overlay_score": 0.8,
                "recent_short_used": True,
                "recent_short_sharpe": 0.5,
                "recent_short_coverage": 1.0,
                "recent_medium_used": True,
                "recent_medium_sharpe": 1.2,
                "recent_medium_coverage": 1.0,
            },
            "USCOCOA",
        )
        self.assertAlmostEqual(adjusted, 2.04, places=6)

    def test_recent_overlay_unavailable_blocks_gate_for_biweekly_and_monthly(
        self,
    ) -> None:
        passed_crypto, info_crypto = sel.recent_overlay_gate_decision(
            {"recent_overlay_available": 0},
            "DOGEUSD",
        )
        passed_monthly, info_monthly = sel.recent_overlay_gate_decision(
            {"recent_overlay_available": 0},
            "SILVER",
        )
        self.assertFalse(passed_crypto)
        self.assertEqual(info_crypto["reason"], "no_recent_trades_biweekly")
        self.assertTrue(passed_monthly)
        self.assertEqual(info_monthly["reason"], "no_recent_trades_monthly_soft")

    def test_recent_overlay_unavailable_setup_blocks_biweekly_but_softens_monthly(
        self,
    ) -> None:
        passed_crypto, info_crypto = sel.recent_overlay_setup_decision(
            {"recent_overlay_available": 0},
            "DOGEUSD",
        )
        passed_monthly, info_monthly = sel.recent_overlay_setup_decision(
            {"recent_overlay_available": 0},
            "SILVER",
        )
        self.assertFalse(passed_crypto)
        self.assertEqual(info_crypto["reason"], "no_recent_trades_biweekly")
        self.assertTrue(passed_monthly)
        self.assertEqual(info_monthly["reason"], "no_recent_trades_monthly_soft")
        adjusted_monthly = sel.recent_overlay_setup_adjusted_sharpe(
            2.0,
            {"recent_overlay_available": 0},
            "SILVER",
        )
        self.assertAlmostEqual(adjusted_monthly, 1.25, places=6)

    def test_recent_overlay_gate_monthly_thin_sample_uses_recent_sharpe(self) -> None:
        passed, info = sel.recent_overlay_gate_decision(
            {
                "recent_overlay_available": 1,
                "recent_medium_trades": 2,
                "recent_medium_sharpe": 2.4,
                "recent_medium_coverage": 0.4,
                "recent_overlay_score": 0.96,
            },
            "GOLD",
        )
        self.assertTrue(passed)
        self.assertEqual(info["reason"], "recent_sample_thin_monthly_soft")

    def test_build_recent_overlay_summary_uses_lower_recent_trade_floors(self) -> None:
        idx = pd.bdate_range("2026-01-01", periods=30)
        df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 110.0, len(idx)),
                "high": np.linspace(101.0, 111.0, len(idx)),
                "low": np.linspace(99.0, 109.0, len(idx)),
                "close": np.linspace(100.5, 110.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )

        def eval_window(label: str, wdf: pd.DataFrame) -> dict:
            trades = 3 if label == "short" else 5
            return {
                "trades": trades,
                "sharpe": 2.2 if label == "short" else 2.4,
                "annual_return_pct": 15.0,
                "wins": max(1, trades - 1),
                "trade_entry_times": [ts.isoformat() for ts in wdf.index[:trades]],
            }

        summary = sel.build_recent_overlay_summary(df, "DOGEUSD", eval_window)
        self.assertTrue(summary["recent_short_used"])
        self.assertTrue(summary["recent_medium_used"])
        self.assertEqual(summary["recent_overlay_available"], 1)

    def test_build_recent_overlay_summary_reads_ann_return_pct_key(self) -> None:
        idx = pd.bdate_range("2026-01-01", periods=30)
        df = pd.DataFrame(
            {
                "open": np.linspace(100.0, 110.0, len(idx)),
                "high": np.linspace(101.0, 111.0, len(idx)),
                "low": np.linspace(99.0, 109.0, len(idx)),
                "close": np.linspace(100.5, 110.5, len(idx)),
                "volume": np.full(len(idx), 1000.0),
            },
            index=idx,
        )

        def eval_window(label: str, wdf: pd.DataFrame) -> dict:
            trades = 3 if label == "short" else 5
            annual = 11.0 if label == "short" else 17.0
            return {
                "trades": trades,
                "sharpe": 2.2 if label == "short" else 2.4,
                "ann_return_pct": annual,
                "wins": max(1, trades - 1),
                "trade_entry_times": [ts.isoformat() for ts in wdf.index[:trades]],
            }

        summary = sel.build_recent_overlay_summary(df, "DOGEUSD", eval_window)
        self.assertAlmostEqual(
            summary["recent_short_annual_return_pct"], 11.0, places=6
        )
        self.assertAlmostEqual(
            summary["recent_medium_annual_return_pct"], 17.0, places=6
        )
        self.assertGreater(summary["recent_overlay_annual_return_pct"], 0.0)

    def test_recent_overlay_affects_robust_rank(self) -> None:
        candidate_base = {
            "params": {
                "entry_on_touch": True,
                "disable_min_first_swing": False,
            },
            "summary": {
                "windows": 4,
                "median_sharpe": 2.0,
                "pos_sharpe_frac": 1.0,
                "median_trades": 20.0,
                "worst_dd": -3.0,
                "beat_frac": 1.0,
                "base_median_sharpe": 1.5,
                "recent_overlay_available": 1,
                "recent_overlay_score": 1.2,
                "recent_overlay_annual_return_pct": 12.0,
                "per": [
                    ("w1", 2.0, -2.0, 20, 1.5, -3.0, 18),
                    ("w2", 2.1, -3.0, 22, 1.4, -3.2, 19),
                ],
            },
            "metrics": {
                "sharpe": 1.8,
                "annual_return_pct": 18.0,
                "max_drawdown_pct": -3.0,
                "trades": 21,
                "winrate_pct": 60.0,
            },
        }
        candidate_better_recent = json.loads(json.dumps(candidate_base))
        candidate_better_recent["summary"]["recent_overlay_score"] = 1.8

        rank_base = opt._score_candidate(
            candidate_base, epic="DOGEUSD", objective="robust"
        )
        rank_better_recent = opt._score_candidate(
            candidate_better_recent, epic="DOGEUSD", objective="robust"
        )

        self.assertGreater(rank_better_recent, rank_base)

    def test_missing_recent_overlay_gets_small_rank_penalty(self) -> None:
        candidate_available = {
            "params": {
                "entry_on_touch": True,
                "disable_min_first_swing": False,
            },
            "summary": {
                "windows": 4,
                "median_sharpe": 2.0,
                "pos_sharpe_frac": 1.0,
                "median_trades": 20.0,
                "worst_dd": -3.0,
                "beat_frac": 1.0,
                "base_median_sharpe": 1.5,
                "recent_overlay_available": 1,
                "recent_overlay_score": 0.4,
                "recent_overlay_annual_return_pct": 10.0,
                "per": [
                    ("w1", 2.0, -2.0, 20, 1.5, -3.0, 18),
                    ("w2", 2.1, -3.0, 22, 1.4, -3.2, 19),
                ],
            },
            "metrics": {
                "sharpe": 1.8,
                "annual_return_pct": 18.0,
                "max_drawdown_pct": -3.0,
                "trades": 21,
                "winrate_pct": 60.0,
            },
        }
        candidate_missing_recent = json.loads(json.dumps(candidate_available))
        candidate_missing_recent["summary"]["recent_overlay_available"] = 0
        candidate_missing_recent["summary"]["recent_overlay_score"] = 0.0
        candidate_missing_recent["summary"]["recent_overlay_annual_return_pct"] = 0.0

        rank_available = opt._score_candidate(
            candidate_available, epic="COFFEEARABICA", objective="robust"
        )
        rank_missing_recent = opt._score_candidate(
            candidate_missing_recent, epic="COFFEEARABICA", objective="robust"
        )

        self.assertGreater(rank_available, rank_missing_recent)

    def test_selection_reason_preserves_recent_overlay_fields(self) -> None:
        summary = dict(self.summary)
        summary.update(
            {
                "recent_overlay_available": 1,
                "recent_overlay_windows": 2,
                "recent_overlay_score": 1.7,
                "recent_overlay_annual_return_pct": 14.5,
                "recent_short_days": 42,
                "recent_short_trades": 6,
                "recent_short_sharpe": 1.9,
                "recent_short_annual_return_pct": 15.0,
                "recent_short_used": True,
                "recent_medium_days": 84,
                "recent_medium_trades": 9,
                "recent_medium_sharpe": 1.4,
                "recent_medium_annual_return_pct": 13.5,
                "recent_medium_used": True,
            }
        )
        reason = find.build_selection_reason(
            summary, self.metrics, penalty=0.08, objective="robust"
        )
        self.assertEqual(reason["recent_overlay_available"], 1)
        self.assertEqual(reason["recent_overlay_windows"], 2)
        self.assertAlmostEqual(reason["recent_overlay_score"], 1.7, places=6)
        self.assertAlmostEqual(reason["recent_overlay_score_adjusted"], 1.62, places=6)
        self.assertAlmostEqual(reason["recent_overlay_missing_penalty"], 0.0, places=6)
        self.assertEqual(reason["recent_short_days"], 42)
        self.assertEqual(reason["recent_medium_days"], 84)

    def test_strategy_history_append_writes_json_and_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            paths = hist.append_strategy_history_record(
                repo_root=tmpdir,
                record={
                    "strategy": "volume second entry",
                    "epic": "DOGEUSD",
                    "params": {"max_hold_days": 3},
                    "source": "optimizer",
                },
            )
            legacy_path = paths["json"]
            jsonl_path = paths["jsonl"]
            self.assertTrue(os.path.exists(legacy_path))
            self.assertTrue(os.path.exists(jsonl_path))
            with open(legacy_path, "r", encoding="utf-8") as f:
                legacy = json.load(f)
            self.assertEqual(len(legacy), 1)
            self.assertEqual(legacy[0]["epic"], "DOGEUSD")
            with open(jsonl_path, "r", encoding="utf-8") as f:
                lines = [line.strip() for line in f if line.strip()]
            self.assertEqual(len(lines), 1)
            record = json.loads(lines[0])
            self.assertEqual(record["epic"], "DOGEUSD")

    def test_fixed_htf_wma_present_in_refine_eval(self) -> None:
        idx = pd.date_range("2023-01-01", periods=800, freq="D")
        df = pd.DataFrame(
            {
                "open": [100.0] * len(idx),
                "high": [101.0] * len(idx),
                "low": [99.0] * len(idx),
                "close": [100.5] * len(idx),
                "volume": [1000.0] * len(idx),
            },
            index=idx,
        )
        seen = []

        def fake_runner_factory(params=None, **kwargs):
            def _runner(*args, **kwargs):
                seen.append(kwargs.get("htf_trend_wma_period"))
                return {"sharpe": 1.0, "max_drawdown_pct": -1.0, "trades": 12}

            return _runner

        with (
            patch.object(ref, "_runner_for_vse", side_effect=fake_runner_factory),
            patch.object(ref, "_strategy_param_overrides", return_value={}),
        ):
            summary = ref._eval_on_windows(
                "SILVER",
                df,
                {"max_hold_days": 3},
                capital=10_000.0,
                risk=0.01,
                eval_cache={},
            )

        self.assertGreater(summary.get("windows", 0), 0)
        self.assertTrue(seen)
        self.assertTrue(all(v == 200 for v in seen))

    def test_fixed_htf_wma_present_in_sweep_and_output(self) -> None:
        idx = pd.date_range("2024-01-01", periods=300, freq="D")
        df = pd.DataFrame(
            {
                "open": [100.0] * len(idx),
                "high": [101.0] * len(idx),
                "low": [99.0] * len(idx),
                "close": [100.5] * len(idx),
                "volume": [1000.0] * len(idx),
            },
            index=idx,
        )
        seen: dict[str, dict] = {}

        def fake_stage1(base, exhaustive=False, max_wma=None, **kwargs):
            seen["stage1_base"] = dict(base)
            yield dict(base, max_hold_days=3)

        def fake_stage2(seed, exhaustive=False, max_wma=None, mode="local", **kwargs):
            seen["stage2_seed"] = dict(seed)
            yield dict(seed, max_hold_days=3)

        def fake_runner_factory(params=None, **kwargs):
            def _runner(*args, **kwargs):
                return {
                    "trades": 12,
                    "win_ratio": 0.6,
                    "sharpe": 1.1,
                    "ann_return": 9.5,
                    "max_drawdown_pct": -3.2,
                    "equity_index": [],
                    "equity_curve": [],
                }

            return _runner

        with tempfile.NamedTemporaryFile("w+", suffix=".json", delete=False) as tmp:
            out_path = tmp.name

        try:
            with (
                patch.object(find, "_load_df", return_value=df),
                patch.object(find, "_strategy_param_overrides", return_value={}),
                patch.object(find, "_stage1_param_iter", side_effect=fake_stage1),
                patch.object(find, "_stage2_refine_iter", side_effect=fake_stage2),
                patch.object(find, "_runner_for_vse", side_effect=fake_runner_factory),
            ):
                code = find._run_search(
                    "SILVER",
                    10_000.0,
                    0.01,
                    exhaustive=False,
                    out_path=out_path,
                    objective="raw",
                )
            self.assertEqual(code, 0)
            self.assertEqual(seen["stage1_base"]["htf_trend_wma_period"], 200)
            self.assertEqual(seen["stage1_base"]["htf_filter_mode"], "wma200")
            self.assertEqual(seen["stage1_base"]["regime_filter_mode"], "er")
            self.assertEqual(seen["stage1_base"]["regime_er_window"], 7)
            self.assertEqual(seen["stage1_base"]["regime_er_min"], 0.25)
            self.assertEqual(seen["stage2_seed"]["htf_trend_wma_period"], 200)
            self.assertEqual(seen["stage2_seed"]["htf_filter_mode"], "wma200")
            with open(out_path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
            best_params = payload[-1]["best_params"]
            self.assertIn(best_params["htf_filter_mode"], {"off", "wma100", "wma200"})
            expected_period = {"off": 0, "wma100": 100, "wma200": 200}[
                best_params["htf_filter_mode"]
            ]
            self.assertEqual(best_params["htf_trend_wma_period"], expected_period)
            self.assertNotEqual(
                payload[-1]["best_params"].get("regime_filter_mode"), "off"
            )
        finally:
            try:
                os.remove(out_path)
            except OSError:
                pass

    def test_force_positive_exits_adds_fixed_htf(self) -> None:
        params = opt._force_positive_exits({"regime_filter_mode": "off"})
        self.assertEqual(params["htf_trend_wma_period"], 200)
        self.assertEqual(params["htf_filter_mode"], "wma200")
        self.assertEqual(params["regime_filter_mode"], "er")
        self.assertEqual(params["regime_er_window"], 7)
        self.assertEqual(params["regime_er_min"], 0.25)

    def test_stage2_local_refine_caps_apply_in_both_modes(self) -> None:
        seed = apply_vse_filter_defaults(
            {
                "wma_period": 40,
                "skip_weekends": True,
                "entry_requires_wick_bias": False,
                "entry_min_pullback_retrace_pct": 0.0,
                "trailing_update_requires_full_body_and_entry_color": True,
                "trailing_update_anchor_body": True,
            },
            strip_unused=True,
        )

        count_fast = sum(
            1 for _ in find._stage2_refine_local_iter(dict(seed), exhaustive=False)
        )
        count_exhaustive = sum(
            1 for _ in find._stage2_refine_local_iter(dict(seed), exhaustive=True)
        )

        self.assertEqual(count_fast, 20000)
        self.assertEqual(count_exhaustive, 80000)

    def test_apply_regime_defaults_rejects_off(self) -> None:
        params = apply_regime_filter_defaults(
            {"regime_filter_mode": "off"}, strip_unused=True
        )
        self.assertEqual(params["regime_filter_mode"], "er")
        self.assertEqual(params["regime_er_window"], 7)
        self.assertEqual(params["regime_er_min"], 0.25)
        self.assertNotIn("stoch_side_mode", params)

    def test_apply_vse_defaults_falls_back_to_wma200(self) -> None:
        params = apply_vse_filter_defaults({}, strip_unused=True)
        self.assertEqual(params["htf_filter_mode"], "wma200")
        self.assertEqual(params["htf_trend_wma_period"], 200)

    def test_htf_compatibility_rules(self) -> None:
        self.assertTrue(htf_filter_is_compatible(75, "wma100"))
        self.assertFalse(htf_filter_is_compatible(100, "wma100"))
        self.assertTrue(htf_filter_is_compatible(100, "wma200"))
        self.assertFalse(htf_filter_is_compatible(200, "wma200"))
        self.assertTrue(htf_filter_is_compatible(75, "wma100", for_search=True))
        self.assertFalse(htf_filter_is_compatible(80, "wma100", for_search=True))
        self.assertTrue(htf_filter_is_compatible(100, "wma200", for_search=True))
        self.assertFalse(htf_filter_is_compatible(120, "wma200", for_search=True))

    def test_find_small_wma_off_guard_rejects_when_not_better_on_both_horizons(
        self,
    ) -> None:
        off_summary = self._guard_summary(1.35, 1.05, 1.30)
        filtered_summary = self._guard_summary(1.20, 1.10, 1.15)
        allowed, details = find._htf_off_small_wma_guard(
            strategy_wma=10,
            off_summary=off_summary,
            filtered_summary=filtered_summary,
            filtered_mode="wma100",
        )
        self.assertFalse(allowed)
        self.assertEqual(details["reason"], "long_horizon_not_better")

    def test_find_small_wma_off_guard_rejects_when_median_edge_too_small(self) -> None:
        off_summary = self._guard_summary(1.35, 1.25, 1.24)
        filtered_summary = self._guard_summary(1.20, 1.10, 1.15)
        allowed, details = find._htf_off_small_wma_guard(
            strategy_wma=12,
            off_summary=off_summary,
            filtered_summary=filtered_summary,
            filtered_mode="wma200",
        )
        self.assertFalse(allowed)
        self.assertEqual(details["reason"], "median_sharpe_edge_below_0.10")

    def test_find_small_wma_off_guard_allows_clear_two_horizon_win(self) -> None:
        off_summary = self._guard_summary(1.40, 1.32, 1.28)
        filtered_summary = self._guard_summary(1.20, 1.10, 1.15)
        allowed, details = find._htf_off_small_wma_guard(
            strategy_wma=15,
            off_summary=off_summary,
            filtered_summary=filtered_summary,
            filtered_mode="wma200",
        )
        self.assertTrue(allowed)
        self.assertEqual(details["reason"], "passed")
        self.assertGreaterEqual(details["median_sharpe_edge"], 0.10)

    def test_refine_guard_drops_small_wma_off_when_filtered_is_robust_better(
        self,
    ) -> None:
        variants = [
            self._refine_candidate(
                "off", wma=10, short_sharpe=1.35, long_sharpe=1.05, median_sharpe=1.30
            ),
            self._refine_candidate(
                "wma100",
                wma=10,
                short_sharpe=1.20,
                long_sharpe=1.10,
                median_sharpe=1.15,
            ),
        ]
        filtered = ref._apply_small_wma_htf_off_guard(list(variants), epic="NATURALGAS")
        modes = {item[0]["htf_filter_mode"] for item in filtered}
        self.assertNotIn("off", modes)
        self.assertIn("wma100", modes)

    def test_refine_guard_keeps_off_when_no_filtered_alternative_exists(self) -> None:
        variants = [
            self._refine_candidate(
                "off", wma=10, short_sharpe=1.40, long_sharpe=1.32, median_sharpe=1.28
            ),
        ]
        filtered = ref._apply_small_wma_htf_off_guard(list(variants), epic="NATURALGAS")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0][0]["htf_filter_mode"], "off")
        self.assertEqual(
            filtered[0][1]["htf_off_small_wma_guard"]["reason"],
            "no_filtered_alternative",
        )

    def test_optimize_cross_run_guard_rejects_off_when_it_loses_one_day_run(
        self,
    ) -> None:
        candidates = [
            self._opt_candidate(
                "off", day=480, wma=10, median_sharpe=1.40, label="off-480"
            ),
            self._opt_candidate(
                "wma100", day=480, wma=10, median_sharpe=1.20, label="filt-480"
            ),
            self._opt_candidate(
                "off", day=1000, wma=10, median_sharpe=1.10, label="off-1000"
            ),
            self._opt_candidate(
                "wma100", day=1000, wma=10, median_sharpe=1.35, label="filt-1000"
            ),
        ]
        guarded = opt._apply_cross_run_small_wma_off_guard(
            list(candidates), epic="NATURALGAS", day_values=[480, 1000]
        )
        modes_by_day = {
            (cand["days"], cand["params"]["htf_filter_mode"]) for cand in guarded
        }
        self.assertNotIn((480, "off"), modes_by_day)
        self.assertNotIn((1000, "off"), modes_by_day)
        self.assertIn((480, "wma100"), modes_by_day)
        self.assertIn((1000, "wma100"), modes_by_day)

    def test_optimize_cross_run_guard_keeps_off_when_it_wins_both_day_runs(
        self,
    ) -> None:
        candidates = [
            self._opt_candidate(
                "off", day=480, wma=10, median_sharpe=1.40, label="off-480"
            ),
            self._opt_candidate(
                "wma100", day=480, wma=10, median_sharpe=1.20, label="filt-480"
            ),
            self._opt_candidate(
                "off", day=1000, wma=10, median_sharpe=1.33, label="off-1000"
            ),
            self._opt_candidate(
                "wma100", day=1000, wma=10, median_sharpe=1.10, label="filt-1000"
            ),
        ]
        guarded = opt._apply_cross_run_small_wma_off_guard(
            list(candidates), epic="NATURALGAS", day_values=[480, 1000]
        )
        modes_by_day = {
            (cand["days"], cand["params"]["htf_filter_mode"]) for cand in guarded
        }
        self.assertIn((480, "off"), modes_by_day)
        self.assertIn((1000, "off"), modes_by_day)

    def test_prepared_hourly_runtime_matches_raw_hourly_df(self) -> None:
        day_df, entries, entry_levels, hourly_df = self._touch_hourly_case()
        prepared_runtime = prepare_vse_touch_confirm_hourly_runtime(hourly_df)
        self.assertIsNotNone(prepared_runtime)
        for payload in prepared_runtime.get("by_day", {}).values():
            self.assertNotIn("df", payload)

        def fake_detect_entries(*args, **kwargs):
            return (
                entries.copy(),
                entry_levels.copy(),
                {"regime_filter_mode": "off", "regime_filter_blocked_entries": 0},
            )

        with patch.object(
            vse_strategy, "_detect_entries", side_effect=fake_detect_entries
        ):
            raw_stats = vse_strategy._run_trades(
                day_df,
                10_000.0,
                stop_atr_mult=0.0,
                max_hold_days=1,
                exit_on_color_reversal=False,
                require_positive_for_exits=False,
                signal_block_prev_bar_opposite=False,
                impulse_atr_mult=0.0,
                entry_on_touch=True,
                entry_touch_confirm_resolution="HOUR",
                intraday_df=hourly_df,
                collect_equity_metrics=True,
            )
            runtime_stats = vse_strategy._run_trades(
                day_df,
                10_000.0,
                stop_atr_mult=0.0,
                max_hold_days=1,
                exit_on_color_reversal=False,
                require_positive_for_exits=False,
                signal_block_prev_bar_opposite=False,
                impulse_atr_mult=0.0,
                entry_on_touch=True,
                entry_touch_confirm_resolution="HOUR",
                intraday_runtime=prepared_runtime,
                collect_equity_metrics=True,
            )

        self.assertEqual(raw_stats.get("trades"), 1)
        self.assertEqual(runtime_stats.get("trades"), 1)
        for key in (
            "trades",
            "wins",
            "win_ratio",
            "total_return",
            "ann_return",
            "end_capital",
            "entry_touch_confirm_resolution",
        ):
            self.assertEqual(raw_stats.get(key), runtime_stats.get(key), key)

    def test_next_day_hourly_ignores_same_day_confirmation(self) -> None:
        day_idx = pd.bdate_range("2024-01-01", periods=5)
        day_df = pd.DataFrame(
            {
                "open": [99.0] * 5,
                "high": [101.0] * 5,
                "low": [98.0] * 5,
                "close": [100.0, 100.0, 101.0, 102.0, 103.0],
                "volume": [1000.0] * 5,
            },
            index=day_idx,
        )
        entries = pd.Series([0, 1, 0, 0, 0], index=day_idx, dtype="int8")
        levels = pd.Series([np.nan, 100.0, np.nan, np.nan, np.nan], index=day_idx)
        rows = []
        for day in (day_idx[1], day_idx[2]):
            rows.extend(
                [
                    (day + pd.Timedelta(hours=9), 99.8, 100.2, 99.7, 100.1),
                    (day + pd.Timedelta(hours=10), 100.1, 100.2, 99.6, 99.8),
                    (day + pd.Timedelta(hours=11), 99.8, 100.5, 99.7, 100.4),
                ]
            )
        hourly_df = pd.DataFrame(
            [row[1:] for row in rows],
            columns=["open", "high", "low", "close"],
            index=[row[0] for row in rows],
        )
        hourly_df["volume"] = 100.0
        runtime = prepare_vse_touch_confirm_hourly_runtime(hourly_df)

        with patch.object(
            vse_strategy,
            "_detect_entries",
            return_value=(
                entries,
                levels,
                {"regime_filter_mode": "off", "regime_filter_blocked_entries": 0},
            ),
        ):
            stats = vse_strategy._run_trades(
                day_df,
                10_000.0,
                entry_on_touch=True,
                entry_touch_confirm_resolution="HOUR",
                entry_next_day_hourly=True,
                intraday_runtime=runtime,
                signal_block_prev_bar_opposite=False,
                impulse_atr_mult=0.0,
                stop_atr_mult=0.0,
                max_hold_days=1,
                require_positive_for_exits=False,
                exit_on_color_reversal=False,
                collect_equity_metrics=True,
                htf_filter_mode="off",
            )

        self.assertEqual(stats.get("trades"), 1)
        entry_ts = pd.Timestamp(stats["trade_entry_times"][0])
        self.assertEqual(entry_ts.date(), day_idx[2].date())
        self.assertEqual(entry_ts.hour, 11)

    def test_next_day_hourly_cancels_when_frozen_stop_is_invalidated(self) -> None:
        day_idx = pd.bdate_range("2024-01-01", periods=5)
        day_df = pd.DataFrame(
            {
                "open": [99.0] * 5,
                "high": [101.0] * 5,
                "low": [98.0] * 5,
                "close": [100.0, 100.0, 101.0, 102.0, 103.0],
                "volume": [1000.0] * 5,
            },
            index=day_idx,
        )
        entries = pd.Series([0, 1, 0, 0, 0], index=day_idx, dtype="int8")
        levels = pd.Series([np.nan, 100.0, np.nan, np.nan, np.nan], index=day_idx)
        execution_day = day_idx[2]
        hourly_df = pd.DataFrame(
            {
                "open": [98.5, 99.8, 100.1, 99.8],
                "high": [99.0, 100.2, 100.2, 100.5],
                "low": [97.9, 99.7, 99.6, 99.7],
                "close": [98.8, 100.1, 99.8, 100.4],
                "volume": [100.0] * 4,
            },
            index=[execution_day + pd.Timedelta(hours=h) for h in (8, 9, 10, 11)],
        )
        runtime = prepare_vse_touch_confirm_hourly_runtime(hourly_df)

        with patch.object(
            vse_strategy,
            "_detect_entries",
            return_value=(
                entries,
                levels,
                {"regime_filter_mode": "off", "regime_filter_blocked_entries": 0},
            ),
        ):
            stats = vse_strategy._run_trades(
                day_df,
                10_000.0,
                entry_on_touch=True,
                entry_touch_confirm_resolution="HOUR",
                entry_next_day_hourly=True,
                intraday_runtime=runtime,
                signal_block_prev_bar_opposite=False,
                impulse_atr_mult=0.0,
                stop_atr_mult=0.0,
                require_positive_for_exits=False,
                exit_on_color_reversal=False,
                htf_filter_mode="off",
            )

        self.assertEqual(stats.get("trades"), 0)

    def test_next_day_hourly_does_not_execute_on_day_after_valid_window(self) -> None:
        day_idx = pd.bdate_range("2024-01-01", periods=5)
        day_df = pd.DataFrame(
            {
                "open": [99.0] * 5,
                "high": [101.0] * 5,
                "low": [98.0] * 5,
                "close": [100.0, 100.0, 101.0, 102.0, 103.0],
                "volume": [1000.0] * 5,
            },
            index=day_idx,
        )
        entries = pd.Series([0, 1, 0, 0, 0], index=day_idx, dtype="int8")
        levels = pd.Series([np.nan, 100.0, np.nan, np.nan, np.nan], index=day_idx)
        expired_day = day_idx[3]
        hourly_df = pd.DataFrame(
            {
                "open": [99.8, 100.1, 99.8],
                "high": [100.2, 100.2, 100.5],
                "low": [99.7, 99.6, 99.7],
                "close": [100.1, 99.8, 100.4],
                "volume": [100.0] * 3,
            },
            index=[expired_day + pd.Timedelta(hours=h) for h in (9, 10, 11)],
        )
        runtime = prepare_vse_touch_confirm_hourly_runtime(hourly_df)

        with patch.object(
            vse_strategy,
            "_detect_entries",
            return_value=(
                entries,
                levels,
                {"regime_filter_mode": "off", "regime_filter_blocked_entries": 0},
            ),
        ):
            stats = vse_strategy._run_trades(
                day_df,
                10_000.0,
                entry_on_touch=True,
                entry_touch_confirm_resolution="HOUR",
                entry_next_day_hourly=True,
                intraday_runtime=runtime,
                signal_block_prev_bar_opposite=False,
                impulse_atr_mult=0.0,
                stop_atr_mult=0.0,
                require_positive_for_exits=False,
                exit_on_color_reversal=False,
                htf_filter_mode="off",
            )

        self.assertEqual(stats.get("trades"), 0)

    def test_next_day_hourly_surfaces_frozen_last_daily_signal(self) -> None:
        day_idx = pd.bdate_range("2024-01-01", periods=3)
        day_df = pd.DataFrame(
            {
                "open": [99.0, 100.0, 101.0],
                "high": [101.0, 102.0, 103.0],
                "low": [98.0, 99.0, 100.0],
                "close": [100.0, 101.0, 102.0],
                "volume": [1000.0] * 3,
            },
            index=day_idx,
        )
        entries = pd.Series([0, 0, 1], index=day_idx, dtype="int8")
        levels = pd.Series([np.nan, np.nan, 102.5], index=day_idx)

        with patch.object(
            vse_strategy,
            "_detect_entries",
            return_value=(
                entries,
                levels,
                {"regime_filter_mode": "off", "regime_filter_blocked_entries": 0},
            ),
        ):
            stats = vse_strategy._run_trades(
                day_df,
                10_000.0,
                entry_on_touch=True,
                entry_touch_confirm_resolution="HOUR",
                entry_next_day_hourly=True,
                intraday_df=pd.DataFrame(),
                signal_block_prev_bar_opposite=False,
                impulse_atr_mult=0.0,
                stop_atr_mult=0.0,
                htf_filter_mode="off",
            )

        self.assertTrue(stats.get("signal_on_last_bar"))
        self.assertTrue(stats.get("signal_frozen"))
        self.assertEqual(stats.get("side"), "LONG")
        self.assertEqual(stats.get("entry_trigger"), 102.5)
        self.assertEqual(stats.get("structural_stop"), 100.0)
        self.assertEqual(stats.get("stop"), 100.0)
        self.assertEqual(stats.get("signal_date"), day_idx[-1].date().isoformat())

    def test_setup_of_day_applies_hourly_touch_runtime_when_cache_exists(self) -> None:
        day_df, _, _, hourly_df = self._touch_hourly_case()
        prepared_runtime = prepare_vse_touch_confirm_hourly_runtime(hourly_df)
        self.assertIsNotNone(prepared_runtime)

        with patch(
            "tools.vse_touch_confirm_support.load_vse_touch_confirm_hourly_runtime",
            return_value=prepared_runtime,
        ):
            run_kwargs, applied, reason = (
                sotd._apply_vse_touch_confirm_hourly_setup_runtime(
                    "GOLD",
                    day_df,
                    {"collect_equity_metrics": True},
                )
            )

        self.assertTrue(applied)
        self.assertIsNone(reason)
        self.assertTrue(run_kwargs.get("entry_on_touch"))
        self.assertEqual(run_kwargs.get("entry_touch_confirm_resolution"), "HOUR")
        self.assertTrue(run_kwargs.get("entry_next_day_hourly"))
        self.assertIn("intraday_runtime", run_kwargs)
        self.assertNotIn("intraday_df", run_kwargs)

    def test_setup_of_day_reports_missing_hourly_touch_runtime(self) -> None:
        day_df, _, _, _ = self._touch_hourly_case()
        base_kwargs = {
            "collect_equity_metrics": True,
            "entry_on_touch": True,
            "entry_touch_confirm_resolution": "OFF",
        }

        with patch(
            "tools.vse_touch_confirm_support.load_vse_touch_confirm_hourly_runtime",
            return_value=None,
        ):
            run_kwargs, applied, reason = (
                sotd._apply_vse_touch_confirm_hourly_setup_runtime(
                    "GOLD",
                    day_df,
                    base_kwargs,
                )
            )

        self.assertFalse(applied)
        self.assertEqual(reason, "hourly_touch_confirm_missing")
        self.assertEqual(run_kwargs, base_kwargs)

    def test_trim_daily_df_to_touch_hourly_coverage_drops_only_trailing_days(
        self,
    ) -> None:
        day_idx = pd.to_datetime(
            [
                "2026-04-25",
                "2026-04-26",
                "2026-04-27",
                "2026-04-28",
            ]
        )
        day_df = pd.DataFrame(
            {
                "open": [100.0, 101.0, 102.0, 103.0],
                "high": [101.0, 102.0, 103.0, 104.0],
                "low": [99.0, 100.0, 101.0, 102.0],
                "close": [100.5, 101.5, 102.5, 103.5],
                "volume": [1000.0] * 4,
            },
            index=day_idx,
        )
        hourly_idx = pd.date_range(
            "2026-04-25 00:00:00", "2026-04-27 17:00:00", freq="h"
        )
        hourly_df = pd.DataFrame(
            {
                "open": np.full(len(hourly_idx), 100.0),
                "high": np.full(len(hourly_idx), 101.0),
                "low": np.full(len(hourly_idx), 99.0),
                "close": np.full(len(hourly_idx), 100.5),
                "volume": np.full(len(hourly_idx), 100.0),
            },
            index=hourly_idx,
        )

        with patch(
            "tools.vse_touch_confirm_support._load_candles_cache",
            return_value=hourly_df,
        ):
            trimmed, dropped, last_hourly_day = trim_daily_df_to_touch_hourly_coverage(
                "USCOCOA", day_df
            )

        self.assertEqual(dropped, 1)
        self.assertEqual(pd.Timestamp(last_hourly_day), pd.Timestamp("2026-04-27"))
        self.assertEqual(pd.Timestamp(trimmed.index.max()), pd.Timestamp("2026-04-27"))
        self.assertNotIn(pd.Timestamp("2026-04-28"), trimmed.index)

    def test_trim_daily_df_to_touch_hourly_coverage_does_not_hide_stale_hourly_cache(
        self,
    ) -> None:
        day_idx = pd.to_datetime(
            [
                "2026-04-25",
                "2026-04-26",
                "2026-04-27",
                "2026-04-28",
            ]
        )
        day_df = pd.DataFrame(
            {
                "open": [100.0, 101.0, 102.0, 103.0],
                "high": [101.0, 102.0, 103.0, 104.0],
                "low": [99.0, 100.0, 101.0, 102.0],
                "close": [100.5, 101.5, 102.5, 103.5],
                "volume": [1000.0] * 4,
            },
            index=day_idx,
        )
        hourly_idx = pd.date_range(
            "2026-04-25 00:00:00", "2026-04-26 17:00:00", freq="h"
        )
        hourly_df = pd.DataFrame(
            {
                "open": np.full(len(hourly_idx), 100.0),
                "high": np.full(len(hourly_idx), 101.0),
                "low": np.full(len(hourly_idx), 99.0),
                "close": np.full(len(hourly_idx), 100.5),
                "volume": np.full(len(hourly_idx), 100.0),
            },
            index=hourly_idx,
        )

        with patch(
            "tools.vse_touch_confirm_support._load_candles_cache",
            return_value=hourly_df,
        ):
            trimmed, dropped, last_hourly_day = trim_daily_df_to_touch_hourly_coverage(
                "USCOCOA", day_df
            )

        self.assertEqual(dropped, 0)
        self.assertEqual(pd.Timestamp(last_hourly_day), pd.Timestamp("2026-04-26"))
        self.assertEqual(pd.Timestamp(trimmed.index.max()), pd.Timestamp("2026-04-28"))

    def test_setup_aligns_vse_daily_frame_to_hourly_coverage(self) -> None:
        day_idx = pd.to_datetime(
            [
                "2026-04-25",
                "2026-04-26",
                "2026-04-27",
                "2026-04-28",
            ]
        )
        day_df = pd.DataFrame(
            {
                "open": [100.0, 101.0, 102.0, 103.0],
                "high": [101.0, 102.0, 103.0, 104.0],
                "low": [99.0, 100.0, 101.0, 102.0],
                "close": [100.5, 101.5, 102.5, 103.5],
                "volume": [1000.0] * 4,
            },
            index=day_idx,
        )
        hourly_idx = pd.date_range(
            "2026-04-25 00:00:00", "2026-04-27 17:00:00", freq="h"
        )
        hourly_df = pd.DataFrame(
            {
                "open": np.full(len(hourly_idx), 100.0),
                "high": np.full(len(hourly_idx), 101.0),
                "low": np.full(len(hourly_idx), 99.0),
                "close": np.full(len(hourly_idx), 100.5),
                "volume": np.full(len(hourly_idx), 100.0),
            },
            index=hourly_idx,
        )

        with patch(
            "tools.vse_touch_confirm_support._load_candles_cache",
            return_value=hourly_df,
        ):
            trimmed, dropped, last_hourly_day = (
                sotd._align_vse_daily_frame_to_touch_hourly_coverage(
                    "USCOCOA",
                    day_df,
                )
            )
            run_kwargs, applied, reason = (
                sotd._apply_vse_touch_confirm_hourly_setup_runtime(
                    "USCOCOA",
                    trimmed,
                    {"collect_equity_metrics": True},
                )
            )

        self.assertEqual(dropped, 1)
        self.assertEqual(pd.Timestamp(last_hourly_day), pd.Timestamp("2026-04-27"))
        self.assertEqual(pd.Timestamp(trimmed.index.max()), pd.Timestamp("2026-04-27"))
        self.assertTrue(applied)
        self.assertIsNone(reason)
        self.assertIn("intraday_runtime", run_kwargs)

    def test_slice_touch_hourly_runtime_keeps_only_window_days(self) -> None:
        day_idx = pd.date_range("2024-01-01", periods=10, freq="D")
        day_df = pd.DataFrame(
            {
                "open": np.arange(10, dtype=float) + 100.0,
                "high": np.arange(10, dtype=float) + 101.0,
                "low": np.arange(10, dtype=float) + 99.0,
                "close": np.arange(10, dtype=float) + 100.5,
                "volume": [1000.0] * 10,
            },
            index=day_idx,
        )
        hourly_idx = pd.date_range("2023-12-31 00:00:00", periods=12 * 24, freq="h")
        hourly_df = pd.DataFrame(
            {
                "open": np.full(len(hourly_idx), 100.0),
                "high": np.full(len(hourly_idx), 101.0),
                "low": np.full(len(hourly_idx), 99.0),
                "close": np.full(len(hourly_idx), 100.5),
                "volume": np.full(len(hourly_idx), 100.0),
            },
            index=hourly_idx,
        )
        runtime = prepare_vse_touch_confirm_hourly_runtime(hourly_df)
        self.assertIsNotNone(runtime)

        window_df = day_df.iloc[3:6].copy()
        sliced = slice_vse_touch_confirm_hourly_runtime(runtime, day_df=window_df)
        self.assertIsNotNone(sliced)
        by_day = sliced.get("by_day")
        self.assertIsInstance(by_day, dict)
        self.assertTrue(by_day)

        req_start = pd.Timestamp(window_df.index.min()).date()
        req_end = pd.Timestamp(window_df.index.max()).date()
        allowed_start = req_start - timedelta(days=1)
        allowed_end = req_end + timedelta(days=1)
        for day_key in by_day.keys():
            self.assertGreaterEqual(day_key, allowed_start)
            self.assertLessEqual(day_key, allowed_end)
        self.assertIn(req_start, by_day)
        self.assertIn(req_end, by_day)

    def test_find_eval_result_compacts_heavy_runner_payload(self) -> None:
        day_idx = pd.date_range("2024-01-01", periods=5, freq="D")
        day_df = pd.DataFrame(
            {
                "open": np.full(len(day_idx), 100.0),
                "high": np.full(len(day_idx), 101.0),
                "low": np.full(len(day_idx), 99.0),
                "close": np.full(len(day_idx), 100.5),
                "volume": np.full(len(day_idx), 1000.0),
            },
            index=day_idx,
        )
        fake_out = {
            "trades": 3,
            "wins": 2,
            "win_ratio": 2.0 / 3.0,
            "sharpe": 1.25,
            "max_drawdown_pct": -4.5,
            "ann_return": 12.3,
            "equity_index": [ts.isoformat() for ts in day_idx],
            "equity_curve": [10_000.0, 10_100.0, 10_200.0, 10_050.0, 10_300.0],
            "trade_entry_times": [day_idx[0].isoformat(), day_idx[2].isoformat()],
            "trade_exit_times": [day_idx[1].isoformat(), day_idx[3].isoformat()],
            "trade_pnls": [100.0, -50.0],
            "trade_sides": ["LONG", "SHORT"],
        }

        with patch.object(
            find, "_runner_for_vse", return_value=lambda *args, **kwargs: dict(fake_out)
        ):
            res = find._run_vse_eval(
                "GOLD",
                day_df,
                {"max_hold_days": 3},
                capital=10_000.0,
                risk=0.01,
                skip_weekends=True,
                signal_block=False,
            )

        self.assertEqual(res["trades"], 3)
        self.assertEqual(res["wins"], 2)
        self.assertAlmostEqual(res["win_ratio"], 2.0 / 3.0)
        self.assertEqual(res["trade_entry_times"], fake_out["trade_entry_times"])
        self.assertIn("annual_return_pct", res)
        self.assertNotIn("equity_curve", res)
        self.assertNotIn("equity_index", res)
        self.assertNotIn("trade_exit_times", res)
        self.assertEqual(res["trade_pnls"], fake_out["trade_pnls"])
        self.assertEqual(res["trade_return_pcts"], [])
        self.assertEqual(res["trade_r_multiples"], [])
        self.assertNotIn("trade_sides", res)

    def test_find_robust_context_uses_window_specific_touch_runtime(self) -> None:
        day_idx = pd.date_range("2023-01-01", periods=300, freq="D")
        day_df = pd.DataFrame(
            {
                "open": np.full(len(day_idx), 100.0),
                "high": np.full(len(day_idx), 101.0),
                "low": np.full(len(day_idx), 99.0),
                "close": np.full(len(day_idx), 100.5),
                "volume": np.full(len(day_idx), 1000.0),
            },
            index=day_idx,
        )
        hourly_idx = pd.date_range("2022-12-31 00:00:00", periods=302 * 24, freq="h")
        hourly_df = pd.DataFrame(
            {
                "open": np.full(len(hourly_idx), 100.0),
                "high": np.full(len(hourly_idx), 101.0),
                "low": np.full(len(hourly_idx), 99.0),
                "close": np.full(len(hourly_idx), 100.5),
                "volume": np.full(len(hourly_idx), 100.0),
            },
            index=hourly_idx,
        )
        runtime = prepare_vse_touch_confirm_hourly_runtime(hourly_df)
        self.assertIsNotNone(runtime)
        seen: list[tuple[pd.Timestamp, pd.Timestamp, list]] = []

        def fake_run(epic, df, params, **kwargs):
            rt = kwargs.get("touch_hourly_confirm_df")
            days = (
                sorted((rt or {}).get("by_day", {}).keys())
                if isinstance(rt, dict)
                else []
            )
            seen.append(
                (pd.Timestamp(df.index.min()), pd.Timestamp(df.index.max()), days)
            )
            return {"sharpe": 1.0, "max_drawdown_pct": -1.0, "trades": 10}

        with patch.object(find, "_run_vse_eval", side_effect=fake_run):
            ctx = find._build_robust_context(
                "GOLD",
                day_df,
                {"entry_on_touch": True, "max_hold_days": 3},
                capital=10_000.0,
                risk=0.01,
                skip_weekends=False,
                signal_block=False,
                touch_hourly_confirm_df=runtime,
            )

        self.assertTrue(seen)
        self.assertIsInstance(ctx.get("window_touch_hourly_confirm_runtime"), dict)
        for win_start, win_end, days in seen:
            self.assertTrue(days)
            allowed_start = (win_start.normalize() - pd.Timedelta(days=1)).date()
            allowed_end = (win_end.normalize() + pd.Timedelta(days=1)).date()
            for day_key in days:
                self.assertGreaterEqual(day_key, allowed_start)
                self.assertLessEqual(day_key, allowed_end)
            self.assertIn(win_start.normalize().date(), days)
            self.assertIn(win_end.normalize().date(), days)


if __name__ == "__main__":
    unittest.main()
