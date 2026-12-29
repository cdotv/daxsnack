import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

from tools import portfolio_compare as portfolio
from tools import vse_build_instrument_gate as gate


class TestPortfolioCompareHistorical(unittest.TestCase):
    def test_cli_defaults_to_twenty_percent_cash_and_current_strategy(self) -> None:
        with patch("sys.argv", ["portfolio_compare.py"]):
            args = portfolio.parse_args()

        self.assertEqual(args.cash_per_trade, 0.20)
        self.assertEqual(args.max_concurrent_trades, 4)
        self.assertEqual(args.max_concurrent_crypto_trades, 2)
        self.assertFalse(args.historical_strategies)
        self.assertEqual(args.strategy_history, "data/strategy_history.json")

        with patch("sys.argv", ["vse_build_instrument_gate.py"]):
            gate_args = gate.parse_args()
        self.assertEqual(gate_args.grid_cash_per_trade, 0.20)
        self.assertEqual(gate_args.grid_max_concurrent_trades, 4)
        self.assertEqual(gate_args.grid_max_concurrent_crypto_trades, 2)

    def test_cash_mode_matches_production_total_and_crypto_caps(self) -> None:
        index = pd.date_range("2026-01-01", periods=2, freq="D")
        returns_matrix = np.asarray(
            [
                [0.01, 0.0],
                [0.02, 0.0],
                [0.04, 0.0],
                [0.08, 0.0],
                [0.16, 0.0],
                [0.32, 0.0],
            ],
            dtype=float,
        )
        active_matrix = np.asarray(
            [[True, False] for _ in range(len(returns_matrix))], dtype=bool
        )

        returns, meta = portfolio._cash_mode_portfolio(
            returns_matrix,
            active_matrix,
            index,
            cash_per_trade=0.20,
            ranked_indices=range(6),
            epics=["BTCUSD", "ETHUSD", "SOLUSD", "GOLD", "US100", "COPPER"],
            max_concurrent_trades=4,
            max_concurrent_crypto_trades=2,
        )

        self.assertAlmostEqual(float(returns.iloc[0]), 0.27)
        self.assertEqual(meta["cash_capacity_from_fraction"], 5)
        self.assertEqual(meta["max_concurrent_limit"], 4)
        self.assertEqual(meta["max_concurrent_crypto_limit"], 2)
        self.assertEqual(meta["max_concurrent"], 4)
        self.assertEqual(meta["max_concurrent_crypto"], 2)
        self.assertEqual(meta["skipped_entries"], 2)
        self.assertEqual(meta["skipped_total_capacity"], 1)
        self.assertEqual(meta["skipped_crypto_capacity"], 1)

    def test_gate_portfolio_exclusion_does_not_remove_instrument_metrics(self) -> None:
        captured = {}

        def fake_compare(path, _args):
            with open(path, "r", encoding="utf-8") as f:
                captured.update(json.load(f))
            return {"config": {}}

        args = SimpleNamespace(portfolio_exclude="DXY|DOGEUSD")
        with patch.object(gate, "_run_portfolio_compare", side_effect=fake_compare):
            result = gate._evaluate_gate_portfolio(
                "Volume Second Entry",
                ["DXY", "DOGEUSD", "GOLD"],
                {"DXY", "DOGEUSD", "GOLD"},
                args,
            )

        self.assertEqual(set(captured["instruments"]), {"DXY", "DOGEUSD", "GOLD"})
        self.assertTrue(captured["instruments"]["GOLD"]["enabled"])
        self.assertFalse(captured["instruments"]["DXY"]["enabled"])
        self.assertFalse(captured["instruments"]["DOGEUSD"]["enabled"])
        self.assertEqual(
            result["config"]["portfolio_excluded_epics"],
            ["DOGEUSD", "DXY"],
        )

    def test_history_loader_sorts_epochs_and_ignores_invalid_rows(self) -> None:
        payload = [
            {
                "strategy": "volume second entry",
                "epic": "BTCUSD",
                "params": {"wma_period": 20},
                "ts": "2026-02-01T08:00:00+00:00",
            },
            {
                "strategy": "volume second entry",
                "epic": "BTCUSD",
                "params": {"wma_period": 10},
                "ts": "2026-01-01T08:00:00+00:00",
            },
            {
                "strategy": "another strategy",
                "epic": "BTCUSD",
                "params": {"wma_period": 1},
                "ts": "2025-01-01T08:00:00+00:00",
            },
            {"strategy": "volume second entry", "epic": "ETHUSD"},
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "history.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f)

            loaded = portfolio._load_historical_strategy_epochs(path)

        self.assertEqual(list(loaded), ["BTCUSD"])
        self.assertEqual(
            [row["params"]["wma_period"] for row in loaded["BTCUSD"]],
            [10, 20],
        )

    def test_epoch_activated_during_day_applies_to_that_days_signal(self) -> None:
        records = [
            {
                "_activation_ts": pd.Timestamp("2026-01-01T08:00:00"),
                "_history_order": 0,
            },
            {
                "_activation_ts": pd.Timestamp("2026-01-03T08:00:00"),
                "_history_order": 1,
            },
        ]

        active = portfolio._active_historical_epoch(records, pd.Timestamp("2026-01-03"))

        self.assertIs(active, records[1])

    def test_explicit_historical_params_bypass_current_override(self) -> None:
        idx = pd.date_range("2026-01-01", periods=6, freq="D")
        day_df = pd.DataFrame(
            {
                "open": range(6),
                "high": range(1, 7),
                "low": range(6),
                "close": range(1, 7),
                "volume": [100] * 6,
            },
            index=idx,
        )
        captured = {}

        def factory(**kwargs):
            captured.update(kwargs)

            def runner(df, initial_capital, **_call_kwargs):
                return {
                    "trades": 0,
                    "equity_index": [pd.Timestamp(ts).isoformat() for ts in df.index],
                    "equity_curve": [float(initial_capital)] * len(df),
                }

            return runner

        row = {
            "epic": "BTCUSD",
            "symbol": "BTC/USD",
            "strategy": "Volume Second Entry",
        }
        with (
            patch.object(portfolio, "_load_candles_cache", return_value=day_df),
            patch.object(portfolio, "_required_history_for_strategy", return_value=1),
            patch.object(portfolio, "_strategy_param_overrides") as current_mock,
        ):
            portfolio._run_forward_series(
                {"Volume Second Entry": factory},
                row,
                back=2,
                fwd=2,
                base_risk=0.01,
                debug=False,
                strategy_params_override={"wma_period": 17},
            )

        current_mock.assert_not_called()
        self.assertEqual(captured["wma_period"], 17)

    def test_historical_series_uses_epoch_active_on_frozen_signal_day(self) -> None:
        forward_index = pd.date_range("2026-01-01", periods=5, freq="D")
        records = [
            {
                "params": {"epoch": "a"},
                "_params_key": "a",
                "_activation_ts": pd.Timestamp("2026-01-01T08:00:00"),
                "_history_order": 0,
            },
            {
                "params": {"epoch": "b"},
                "_params_key": "b",
                "_activation_ts": pd.Timestamp("2026-01-03T08:00:00"),
                "_history_order": 1,
            },
        ]

        strategy_starts = []

        def fake_run(
            *_args,
            strategy_params_override=None,
            strategy_start_date_override=None,
            **_kwargs,
        ):
            strategy_starts.append(pd.Timestamp(strategy_start_date_override))
            rets = pd.Series(0.0, index=forward_index, dtype=float)
            epoch = strategy_params_override["epoch"]
            if epoch == "a":
                rets.loc[pd.Timestamp("2026-01-03")] = 0.01
                meta = {
                    "trade_entry_times": ["2026-01-03T10:00:00"],
                    "trade_exit_times": ["2026-01-03T20:00:00"],
                    "trade_return_pcts": [1.0],
                    "trade_sides": ["LONG"],
                }
            else:
                rets.loc[pd.Timestamp("2026-01-04")] = -0.005
                meta = {
                    "trade_entry_times": ["2026-01-04T10:00:00"],
                    "trade_exit_times": ["2026-01-04T20:00:00"],
                    "trade_return_pcts": [-0.5],
                    "trade_sides": ["SHORT"],
                }
            return rets, rets.ne(0.0), meta

        row = {
            "epic": "BTCUSD",
            "symbol": "BTC/USD",
            "strategy": "Volume Second Entry",
        }
        with (
            patch.object(
                portfolio,
                "_historical_forward_index",
                return_value=forward_index,
            ),
            patch.object(portfolio, "_run_forward_series", side_effect=fake_run),
        ):
            rets, active, meta = portfolio._run_forward_series_historical(
                {},
                row,
                back=10,
                fwd=5,
                base_risk=0.01,
                debug=False,
                history_records=records,
                hourly_exact=True,
            )

        self.assertAlmostEqual(float(rets.loc["2026-01-03"]), 0.01)
        self.assertAlmostEqual(float(rets.loc["2026-01-04"]), -0.005)
        self.assertTrue(bool(active.loc["2026-01-03"]))
        self.assertTrue(bool(active.loc["2026-01-04"]))
        self.assertEqual(meta["trades"], 2)
        self.assertEqual(meta["historical_parameter_epochs_used"], 2)
        self.assertEqual(meta["win_ratio"], 0.5)
        self.assertEqual(meta["trade_return_pcts"], [1.0, -0.5])
        self.assertEqual(
            strategy_starts,
            [pd.Timestamp("2026-01-02"), pd.Timestamp("2026-01-04")],
        )
        self.assertAlmostEqual(float((1.0 + rets).prod() - 1.0), 0.00495)

    def test_repeated_parameter_set_is_replayed_for_each_activation_epoch(self) -> None:
        forward_index = pd.date_range("2026-01-01", periods=5, freq="D")
        records = [
            {
                "params": {"epoch": "same"},
                "_params_key": "same",
                "_activation_ts": pd.Timestamp("2026-01-01T08:00:00"),
                "_history_order": 10,
            },
            {
                "params": {"epoch": "same"},
                "_params_key": "same",
                "_activation_ts": pd.Timestamp("2026-01-03T08:00:00"),
                "_history_order": 11,
            },
        ]
        starts = []

        def fake_run(*_args, strategy_start_date_override=None, **_kwargs):
            start = pd.Timestamp(strategy_start_date_override)
            starts.append(start)
            rets = pd.Series(0.0, index=forward_index, dtype=float)
            if start == pd.Timestamp("2026-01-02"):
                entry = "2026-01-02T10:00:00"
                rets.loc["2026-01-02"] = 0.01
            else:
                entry = "2026-01-04T10:00:00"
                rets.loc["2026-01-04"] = 0.02
            return (
                rets,
                rets.ne(0.0),
                {
                    "trade_entry_times": [entry],
                    "trade_exit_times": [entry],
                    "trade_return_pcts": [float(rets.sum() * 100.0)],
                    "trade_sides": ["LONG"],
                },
            )

        row = {
            "epic": "BTCUSD",
            "symbol": "BTC/USD",
            "strategy": "Volume Second Entry",
        }
        with (
            patch.object(
                portfolio,
                "_historical_forward_index",
                return_value=forward_index,
            ),
            patch.object(portfolio, "_run_forward_series", side_effect=fake_run),
        ):
            rets, _active, meta = portfolio._run_forward_series_historical(
                {},
                row,
                back=10,
                fwd=5,
                base_risk=0.01,
                debug=False,
                history_records=records,
                hourly_exact=True,
            )

        self.assertEqual(
            starts,
            [pd.Timestamp("2026-01-02"), pd.Timestamp("2026-01-04")],
        )
        self.assertEqual(meta["trades"], 2)
        self.assertEqual(meta["historical_parameter_epochs"], 2)
        self.assertEqual(meta["historical_parameter_sets"], 1)
        self.assertEqual(meta["historical_parameter_epochs_used"], 2)
        self.assertAlmostEqual(float(rets.loc["2026-01-02"]), 0.01)
        self.assertAlmostEqual(float(rets.loc["2026-01-04"]), 0.02)


if __name__ == "__main__":
    unittest.main()
