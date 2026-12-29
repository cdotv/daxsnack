import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.test import RequestFactory  # noqa: E402

from core import views  # noqa: E402


class TestVersionDisplay(unittest.TestCase):
    def test_format_version_display_uses_three_digits_on_right_side(self) -> None:
        self.assertEqual(views._format_version_display(0), "0.000")
        self.assertEqual(views._format_version_display(5), "0.005")
        self.assertEqual(views._format_version_display(1000), "1.000")
        self.assertEqual(views._format_version_display(12345), "12.345")
        self.assertIsNone(views._format_version_display(-1))
        self.assertIsNone(views._format_version_display("abc"))

    def test_best_trade_backfills_version_display_from_version_number(self) -> None:
        request = RequestFactory().get("/")
        fake_manager = MagicMock()
        fake_manager.order_by.return_value.first.return_value = None

        def _fake_render(_request, _template, context):
            return context

        with (
            patch.object(views.Quote, "objects", fake_manager),
            patch.object(
                views,
                "_load_precomputed_home_payload",
                return_value={"version_number": 1000},
            ),
            patch.object(views, "_load_benchmark_ranking_from_redis", return_value=[]),
            patch.object(views, "render", side_effect=_fake_render),
        ):
            context = views.best_trade.__wrapped__(request)

        self.assertEqual(context["version_number"], 1000)
        self.assertEqual(context["version_display"], "1.000")


if __name__ == "__main__":
    unittest.main()
