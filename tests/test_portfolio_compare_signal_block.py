import os
import unittest

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from tools import portfolio_compare as pc  # noqa: E402


class TestPortfolioCompareSignalBlock(unittest.TestCase):
    def test_signal_block_default_enables_prev_bar_opposite(self) -> None:
        params = {}

        pc._apply_signal_block_params(params)

        self.assertIs(params["signal_block_prev_bar_opposite"], True)
        self.assertGreater(float(params["impulse_atr_mult"]), 0.0)

    def test_signal_block_preserves_override_false(self) -> None:
        params = {
            "signal_block_prev_bar_opposite": False,
            "impulse_atr_mult": 2.5,
        }

        pc._apply_signal_block_params(params)

        self.assertIs(params["signal_block_prev_bar_opposite"], False)
        self.assertEqual(float(params["impulse_atr_mult"]), 2.5)


if __name__ == "__main__":
    unittest.main()
