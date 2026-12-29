from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
STYLE_PATH = ROOT / "static/css/style.css"


class TestTypography(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = STYLE_PATH.read_text(encoding="utf-8")

    def test_explicit_letter_spacing_is_neutral(self):
        values = re.findall(r"letter-spacing:\s*([^;]+);", self.css)
        self.assertTrue(values)
        self.assertEqual({value.strip() for value in values}, {"0"})

    def test_reading_and_ui_leading_are_scoped(self):
        self.assertIn("--leading-heading: 1.2;", self.css)
        self.assertIn("--leading-reading: 1.55;", self.css)
        self.assertIn("--leading-ui: 1.35;", self.css)
        self.assertIn("--reading-measure: 68ch;", self.css)
        self.assertIn(".start-psych p {", self.css)
        self.assertIn(".how-copy { max-width: var(--reading-measure);", self.css)
        self.assertIn(
            ".running-meta { color: var(--muted); font-size: 1rem; "
            "line-height: var(--leading-ui); }",
            self.css,
        )

    def test_microcopy_uses_a_readable_size_floor(self):
        for selector in (
            ".account-bar",
            ".benchmark-ranking",
            ".version-line",
            ".footer-meta",
        ):
            with self.subTest(selector=selector):
                block = re.search(rf"{re.escape(selector)}\s*\{{([^}}]+)\}}", self.css)
                self.assertIsNotNone(block)
                size = re.search(r"font-size:\s*([0-9.]+)rem", block.group(1))
                self.assertIsNotNone(size)
                self.assertGreaterEqual(float(size.group(1)), 0.72)

    def test_statistics_use_a_bundled_font_weight(self):
        self.assertNotIn("font-weight: 800", self.css)
        self.assertIn(
            ".stat-num { display: block; font-size: 1.6rem; font-weight: 700;",
            self.css,
        )


if __name__ == "__main__":
    unittest.main()
