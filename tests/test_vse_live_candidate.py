import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from core.strategies.volume_second_entry import get_strategy
from core import vse_live_evaluator
from core.vse_live_evaluator import live_entry_candidate


class TestVseLiveCandidate(unittest.TestCase):
    def test_fast_gate_cannot_hide_known_full_strategy_signal(self):
        close = np.asarray([90, 91, 92, 93, 94, 95, 96, 95, 94, 95], dtype=float)
        open_ = np.r_[close[0] - 0.2, close[:-1]]
        index = pd.date_range("2026-01-01", periods=len(close), freq="D")
        frame = pd.DataFrame(
            {
                "open": open_,
                "high": np.maximum(open_, close) + 1.0,
                "low": np.minimum(open_, close) - 1.0,
                "close": close,
                "volume": 1000.0,
            },
            index=index,
        )
        params = {
            "wma_period": 3,
            "entry_on_touch": True,
            "record_entry_trigger": True,
            "regime_filter_mode": "er",
            "regime_er_min": 0.0,
            "collect_equity_metrics": False,
        }
        reference = get_strategy()(frame, 10_000.0, **params)
        with patch.object(
            vse_live_evaluator.strategy,
            "_detect_entries",
            side_effect=AssertionError("the fast gate must not run the full detector"),
        ):
            fast = live_entry_candidate(frame, **params)
        self.assertTrue(reference["signal_on_last_bar"])
        self.assertTrue(fast["candidate"])
        self.assertEqual(str(reference["side"]).lower(), fast["side"])
        self.assertAlmostEqual(reference["entry_trigger"], fast["entry_trigger"])

    def test_fast_gate_covers_a_late_breakout_in_the_current_run(self):
        close = np.asarray(
            [90, 91, 92, 93, 94, 95, 96, 95, 94, 94.5, 95.0], dtype=float
        )
        open_ = np.r_[close[0] - 0.2, close[:-1]]
        high = np.maximum(open_, close) + 0.1
        high[-1] = 97.0
        index = pd.date_range("2026-01-01", periods=len(close), freq="D")
        frame = pd.DataFrame(
            {
                "open": open_,
                "high": high,
                "low": np.minimum(open_, close) - 0.1,
                "close": close,
                "volume": 1000.0,
            },
            index=index,
        )
        params = {
            "wma_period": 3,
            "require_break_pullback_extreme": True,
            "entry_on_touch": True,
            "record_entry_trigger": True,
            "regime_filter_mode": "adx",
            "adx_period": 3,
            "min_adx": 0.0,
            "signal_block_prev_bar_opposite": False,
            "collect_equity_metrics": False,
        }
        reference = get_strategy()(frame, 10_000.0, **params)
        fast = live_entry_candidate(frame, **params)
        self.assertTrue(reference["signal_on_last_bar"])
        self.assertTrue(fast["candidate"])
        self.assertEqual(str(reference["side"]).lower(), fast["side"])
        self.assertAlmostEqual(reference["entry_trigger"], fast["entry_trigger"])


if __name__ == "__main__":
    unittest.main()
