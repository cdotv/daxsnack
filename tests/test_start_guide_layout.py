from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class TestStartGuideLayout(unittest.TestCase):
    def test_open_guide_panels_share_one_grid_cell(self):
        css = (ROOT / "static/css/style.css").read_text(encoding="utf-8")

        self.assertIn('.guide-stepper[data-guide-open="true"] .guide-step-panels', css)
        self.assertIn("display: grid;", css)
        self.assertIn("grid-area: 1 / 1;", css)
        self.assertIn("visibility: hidden;", css)
        self.assertIn("visibility: visible;", css)

    def test_inactive_panels_remain_measurable_but_noninteractive(self):
        script = (ROOT / "static/js/app_main.js").read_text(encoding="utf-8")

        self.assertIn("panel.removeAttribute('hidden');", script)
        self.assertIn(
            "panel.setAttribute('aria-hidden', isActive ? 'false' : 'true');", script
        )
        self.assertIn("panel.setAttribute('inert', '');", script)
        self.assertNotIn("else panel.setAttribute('hidden', '');", script)

    def test_desktop_opening_keeps_the_intro_anchor_while_mobile_still_scrolls(self):
        css = (ROOT / "static/css/style.css").read_text(encoding="utf-8")
        script = (ROOT / "static/js/app_main.js").read_text(encoding="utf-8")

        self.assertIn(".section-intro.is-guide-open", css)
        self.assertIn("align-items: flex-start;", css)
        self.assertIn("margin-top: var(--guide-intro-offset, 0px);", css)
        self.assertIn("function lockDesktopIntroPosition()", script)
        self.assertIn("var shouldScrollToGuide = isMobile();", script)
        self.assertIn("if (!shouldScrollToGuide) lockDesktopIntroPosition();", script)
        self.assertIn("if (shouldScrollToGuide) {", script)
        self.assertIn("var guideTopOffset = headerHeight + 8;", script)
        self.assertIn("window.scrollY - guideTopOffset", script)
        self.assertIn(
            "window.scrollTo({ top: Math.max(0, top), behavior: 'smooth' });", script
        )

    def test_opening_the_guide_hides_the_setup_down_arrow(self):
        css = (ROOT / "static/css/style.css").read_text(encoding="utf-8")
        script = (ROOT / "static/js/app_main.js").read_text(encoding="utf-8")

        self.assertIn("var introDown = document.getElementById('intro-down');", script)
        self.assertIn("if (introDown) introDown.hidden = true;", script)
        self.assertIn(".intro-down[hidden] { display: none !important; }", css)

    def test_mobile_logo_keeps_clear_of_the_sticky_menu(self):
        css = (ROOT / "static/css/style.css").read_text(encoding="utf-8")

        self.assertIn("position: sticky;", css)
        self.assertIn("background: var(--bg);", css)
        self.assertIn("margin-bottom: 4rem;", css)


if __name__ == "__main__":
    unittest.main()
