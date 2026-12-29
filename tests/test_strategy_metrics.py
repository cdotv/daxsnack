import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from core import views  # noqa: E402
from core.metrics import build_instrument_stats  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class TestStrategyMetrics(unittest.TestCase):
    def test_stale_snapshot_is_rebuilt_from_the_complete_closed_ledger(self) -> None:
        closed = [
            {
                "epic": "GOLD",
                "side": "long",
                "reason": "volume_exit",
                "pnl_estimate_eur": 120.0,
                "closed_at_utc": "2026-09-01T10:00:00+00:00",
            },
            {
                "epic": "GOLD",
                "side": "short",
                "reason": "stopped",
                "pnl_estimate_eur": -80.0,
                "closed_at_utc": "2026-09-02T10:00:00+00:00",
            },
        ]
        stale = build_instrument_stats(closed[:1])

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir) / "data"
            data_dir.mkdir()
            (data_dir / "closed_trades.json").write_text(
                json.dumps(closed), encoding="utf-8"
            )
            with patch.object(views.settings, "BASE_DIR", Path(tmpdir)):
                refreshed = views._current_instrument_stats(stale)

        self.assertEqual(refreshed["all"]["trades"], 2)
        self.assertEqual(refreshed["all"]["ret_best"], 0.12)
        self.assertEqual(refreshed["all"]["ret_worst"], -0.08)
        self.assertEqual(refreshed["all"]["ret_avg_win"], 0.12)
        self.assertEqual(refreshed["all"]["ret_avg_loss"], -0.08)

    def test_strategy_metrics_copy_and_weight_order(self) -> None:
        script = (ROOT / "static/js/app_main.js").read_text(encoding="utf-8")
        self.assertEqual(script.count("metrics_trades: 'trades'"), 2)
        self.assertIn("metrics_side_mix: 'direction'", script)
        self.assertIn("metrics_side_mix: 'richtung'", script)
        self.assertIn("metrics_best: 'best trade'", script)
        self.assertIn("metrics_worst: 'worst trade'", script)

        card_markup_start = script.index("const showTitle =")
        card_markup_end = script.index("host.style.display = '';", card_markup_start)
        card_markup = script[card_markup_start:card_markup_end]
        self.assertLess(card_markup.find("tradesLabel"), card_markup.find("winLabel"))
        self.assertLess(card_markup.find("winLabel"), card_markup.find("shLabel"))
        self.assertLess(card_markup.find("shLabel"), card_markup.find("volLabel"))
        self.assertLess(card_markup.find("volLabel"), card_markup.find("sideMixLabel"))
        self.assertGreater(card_markup.rfind("wtLabel"), card_markup.rfind("shLabel"))
        self.assertGreater(
            card_markup.rfind("wtLabel"), card_markup.rfind("makePairBars")
        )


if __name__ == "__main__":
    unittest.main()
