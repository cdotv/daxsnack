import os
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.template.loader import render_to_string  # noqa: E402

from core import views  # noqa: E402
from core.benchmark_catalog import BENCHMARKS  # noqa: E402
from core.management.commands import stream_benchmarks  # noqa: E402


class TestBenchmarkVisibility(unittest.TestCase):
    def setUp(self) -> None:
        self.rows = [
            {"key": "daxsnack", "label": "daxsnack", "pct": 4.2},
            {"key": "GOLD", "label": "gold", "pct": 2.1},
        ]

    def _render_index(self, **context) -> str:
        with patch(
            "django.contrib.staticfiles.storage.staticfiles_storage.url",
            side_effect=lambda path: f"/static/{path}",
        ):
            return render_to_string("index.html", context)

    def test_daxsnack_is_hidden_when_disabled(self) -> None:
        with patch.object(views.settings, "SHOW_DAXSNACK_BENCHMARK", False):
            visible = views._filter_benchmark_ranking_for_ui(self.rows)

        self.assertEqual(visible, [self.rows[1]])

    def test_daxsnack_can_be_restored_with_setting(self) -> None:
        with patch.object(views.settings, "SHOW_DAXSNACK_BENCHMARK", True):
            visible = views._filter_benchmark_ranking_for_ui(self.rows)

        self.assertEqual(visible, self.rows)

    def test_live_and_fallback_comparisons_share_the_extended_catalog(self) -> None:
        catalog = dict(BENCHMARKS)
        self.assertIs(stream_benchmarks.BENCHMARKS, BENCHMARKS)
        self.assertIs(views.BENCHMARKS, BENCHMARKS)
        self.assertEqual(catalog["US100"], "usa tech (nasdaq&nbsp;100)")
        self.assertEqual(catalog["RTY"], "usa small caps (russell&nbsp;2000)")
        self.assertEqual(catalog["OIL_CRUDE"], "oil (wti)")
        self.assertEqual(catalog["DXY"], "us dollar (dxy)")

    def test_account_total_performance_is_hidden_when_disabled(self) -> None:
        html = self._render_index(
            **{
                "account_total_delta_pct": 4.2,
                "show_account_total_performance": False,
                "show_account_summary": False,
            }
        )

        self.assertNotIn('id="acc-since-right"', html)
        self.assertNotIn('id="acc-since-only"', html)

    def test_account_total_performance_can_be_restored(self) -> None:
        html = self._render_index(
            **{
                "account_total_delta_pct": 4.2,
                "show_account_total_performance": True,
                "show_account_summary": True,
            }
        )

        self.assertIn('id="acc-since-right"', html)
        self.assertIn('id="acc-since-only"', html)

    def test_estimated_annual_return_is_hidden_when_disabled(self) -> None:
        html = self._render_index(
            **{
                "est_annual_return_pct": 12.34,
                "show_est_annual_return": False,
                "show_account_summary": False,
            }
        )

        self.assertNotIn('id="acc-ann-label-right"', html)
        self.assertNotIn('id="acc-ann-label-only"', html)
        self.assertNotIn('id="account-bar-right"', html)
        self.assertNotIn('id="account-bar-only"', html)

    def test_estimated_annual_return_can_be_restored(self) -> None:
        html = self._render_index(
            **{
                "est_annual_return_pct": 12.34,
                "show_est_annual_return": True,
                "show_account_summary": True,
            }
        )

        self.assertIn('id="acc-ann-label-right"', html)
        self.assertIn('id="acc-ann-label-only"', html)
        self.assertIn('id="acc-ann-value-right">12.34%', html)
        self.assertIn('id="acc-ann-value-only">12.34%', html)

    def test_live_benchmark_updates_highlight_changed_digits_individually(self) -> None:
        root = Path(__file__).resolve().parents[1]
        script = (root / "static/js/app_main.js").read_text(encoding="utf-8")
        style = (root / "static/css/style.css").read_text(encoding="utf-8")

        self.assertIn("function benchmarkDigitTokens(valueText)", script)
        self.assertIn("previousDigits[token.place] !== token.character", script)
        self.assertIn("benchmarkValueMarkup(benchmarkKey, txt)", script)
        self.assertIn(
            "class=\"benchmark-digit' + (changed ? ' is-changed' : '')",
            script,
        )
        self.assertIn("color: var(--text)", style)
        self.assertIn("animation: benchmark-digit-light-up 900ms ease-out 1", style)
        animation = style.split("@keyframes benchmark-digit-light-up", 1)[1].split(
            ".benchmark-digit.is-changed", 1
        )[0]
        self.assertNotIn("text-shadow", animation)


if __name__ == "__main__":
    unittest.main()
