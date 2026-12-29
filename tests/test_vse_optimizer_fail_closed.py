import argparse
import os
import unittest
from unittest.mock import patch

import pandas as pd

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from tools import vse_optimize_and_update as opt  # noqa: E402


class TestVseOptimizerFailClosed(unittest.TestCase):
    @staticmethod
    def _args(**overrides: object) -> argparse.Namespace:
        base = {
            "apply": True,
            "signal_block": True,
            "entry_on_touch": False,
            "entry_on_touch_hourly": False,
            "trade_side": None,
            "capital": 10000.0,
            "risk": 0.01,
            "_current_overrides": {"wma_period": 25, "max_hold_days": 3},
        }
        base.update(overrides)
        return argparse.Namespace(**base)

    @staticmethod
    def _profile(*, passed: bool, reasons: list[str]) -> dict:
        return {
            "stats_policy_version": "v3",
            "acceptance_class": "noncrypto",
            "passed": passed,
            "reasons": list(reasons),
            "train": {"dsr": 0.72, "trades": 30, "effective_n": 100.0},
            "holdout": {
                "psr": 0.68,
                "trades": 8,
                "effective_n": 28.0,
                "total_return_pct": 12.0,
            },
            "search": {
                "effective_trials": 2.5,
                "family_count": 7,
                "pbo": 0.15,
                "pbo_combos": 12,
                "pbo_enforced": True,
            },
            "mc": {"mc_p05_total_return_pct": 11.0, "mc_p95_max_dd_pct": 6.5},
            "simplicity_score": 0.6,
        }

    def test_current_override_stat_profile_reuses_saved_family_count(self) -> None:
        args = self._args()
        df = pd.DataFrame(
            {
                "open": [1.0, 2.0, 3.0],
                "high": [1.1, 2.1, 3.1],
                "low": [0.9, 1.9, 2.9],
                "close": [1.05, 2.05, 3.05],
            },
            index=pd.date_range("2026-01-01", periods=3, freq="D", tz="UTC"),
        )
        acceptance = self._profile(passed=True, reasons=[])
        with (
            patch.object(
                opt,
                "_load_stat_eval_environment",
                return_value={"df": df, "touch_hourly_source": None},
            ),
            patch.object(opt, "get_model_acceptance_record", return_value=acceptance),
            patch.object(
                opt, "build_stat_profile", return_value={"passed": True}
            ) as build_mock,
        ):
            prof = opt._current_override_stat_profile(
                "US100",
                args,
                days_value=1000,
                env_cache={},
                profile_cache={},
            )
        self.assertEqual(prof, {"passed": True})
        self.assertEqual(build_mock.call_args.kwargs["search_family_count"], 7)

    def test_persist_current_override_deactivation_skips_operational_failures(
        self,
    ) -> None:
        args = self._args()
        profile = self._profile(
            passed=False, reasons=["missing_exact_optimizer_acceptance"]
        )
        with (
            patch.object(opt, "save_model_acceptance_record") as save_mock,
            patch.object(opt, "append_override_event_record") as event_mock,
        ):
            out = opt._persist_current_override_deactivation(
                "US100",
                args,
                days_value=1000,
                current_params=args._current_overrides,
                current_stat_profile=profile,
            )
        self.assertIsNone(out)
        save_mock.assert_not_called()
        event_mock.assert_not_called()

    def test_persist_current_override_deactivation_writes_failed_record_for_stat_failure(
        self,
    ) -> None:
        args = self._args()
        profile = self._profile(passed=False, reasons=["holdout_trades 2 < 3"])
        with (
            patch.object(opt, "save_model_acceptance_record") as save_mock,
            patch.object(
                opt,
                "append_override_event_record",
                return_value="/tmp/override_events.jsonl",
            ) as event_mock,
        ):
            out = opt._persist_current_override_deactivation(
                "US100",
                args,
                days_value=1000,
                current_params=args._current_overrides,
                current_stat_profile=profile,
            )
        self.assertIsNotNone(out)
        self.assertEqual(out["failure_kind"], "statistical_acceptance")
        save_mock.assert_called_once()
        event_mock.assert_called_once()
        saved_epic, saved_params, saved_record = save_mock.call_args.args
        self.assertEqual(saved_epic, "US100")
        self.assertEqual(saved_params["wma_period"], 25)
        self.assertFalse(saved_record["passed"])
        self.assertEqual(
            saved_record["validation_failure"]["kind"], "statistical_acceptance"
        )
        self.assertIn("holdout_trades 2 < 3", saved_record["reasons"])

    def test_persist_current_override_deactivation_writes_failed_record_for_stability_failure(
        self,
    ) -> None:
        args = self._args()
        profile = self._profile(passed=True, reasons=[])
        with (
            patch.object(opt, "save_model_acceptance_record") as save_mock,
            patch.object(
                opt,
                "append_override_event_record",
                return_value="/tmp/override_events.jsonl",
            ),
        ):
            out = opt._persist_current_override_deactivation(
                "US100",
                args,
                days_value=1000,
                current_params=args._current_overrides,
                current_stat_profile=profile,
                stability_fail_reasons=["median Sharpe 0.82 < 1.00"],
            )
        self.assertIsNotNone(out)
        self.assertEqual(out["failure_kind"], "stability")
        saved_record = save_mock.call_args.args[2]
        self.assertFalse(saved_record["passed"])
        self.assertEqual(saved_record["validation_failure"]["kind"], "stability")
        self.assertIn("stability:median Sharpe 0.82 < 1.00", saved_record["reasons"])


if __name__ == "__main__":
    unittest.main()
