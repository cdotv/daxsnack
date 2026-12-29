from pathlib import Path
import re
import struct
import unittest

ROOT = Path(__file__).resolve().parents[1]


class TestBranding(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = (ROOT / "templates/index.html").read_text(encoding="utf-8")
        cls.subscription = (ROOT / "templates/subscription_action.html").read_text(
            encoding="utf-8"
        )
        cls.css = (ROOT / "static/css/style.css").read_text(encoding="utf-8")
        cls.script = (ROOT / "static/js/app_main.js").read_text(encoding="utf-8")

    def test_redesigned_logo_is_used_in_every_public_placement(self):
        logo_names = ("logo_badge_v6_512.webp", "logo_badge_v6_512.png")
        for name in logo_names:
            with self.subTest(name=name):
                self.assertIn(name, self.index)
                self.assertTrue((ROOT / "static/images" / name).is_file())
        self.assertIn("logo_badge_v6_512.webp", self.subscription)
        self.assertNotIn("logo_badge_v5", self.index)
        self.assertNotIn("logo_badge_v5", self.subscription)
        self.assertNotIn("logo_badge_v4", self.index)
        self.assertNotIn("logo_badge_v4", self.subscription)
        self.assertNotIn("logo_badge_v3", self.index)
        self.assertNotIn("logo_badge_v3", self.subscription)
        self.assertNotIn("logo_redesign_v2", self.index)
        self.assertNotIn("logo_redesign_v2", self.subscription)

        png = (ROOT / "static/images/logo_badge_v6_512.png").read_bytes()
        self.assertEqual(png[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(struct.unpack(">II", png[16:24]), (512, 512))
        self.assertEqual(png[25], 6)  # RGBA: the round badge keeps transparent corners.

    def test_simplified_toast_browser_icons_are_used_at_native_sizes(self):
        icon_names = (
            "favicon_redesign_v3.ico",
            "favicon_redesign_v3_32.png",
            "apple-touch-icon_redesign_v3.png",
        )
        for name in icon_names:
            with self.subTest(name=name):
                self.assertIn(name, self.index)
                self.assertIn(name, self.subscription)
                self.assertTrue((ROOT / "static/images" / name).is_file())
        self.assertNotIn("favicon_redesign_v2", self.index)
        self.assertNotIn("favicon_redesign_v2", self.subscription)
        self.assertNotIn("apple-touch-icon_redesign_v2", self.index)
        self.assertNotIn("apple-touch-icon_redesign_v2", self.subscription)
        self.assertNotIn("images/favicon.ico", self.index)
        self.assertNotIn("images/favicon.ico", self.subscription)

        favicon = (ROOT / "static/images/favicon_redesign_v3.ico").read_bytes()
        reserved, image_type, count = struct.unpack_from("<HHH", favicon)
        self.assertEqual((reserved, image_type, count), (0, 1, 3))
        ico_sizes = []
        for index in range(count):
            width, height = struct.unpack_from("<BB", favicon, 6 + (index * 16))
            ico_sizes.append((width or 256, height or 256))
        self.assertEqual(ico_sizes, [(16, 16), (32, 32), (48, 48)])

        for name, expected_size in (
            ("favicon_redesign_v3_32.png", (32, 32)),
            ("apple-touch-icon_redesign_v3.png", (180, 180)),
        ):
            payload = (ROOT / "static/images" / name).read_bytes()
            self.assertEqual(payload[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual(struct.unpack(">II", payload[16:24]), expected_size)

    def test_toast_favicon_is_reused_as_a_visible_playful_watermark(self):
        watermark_names = (
            "toast_watermark_v3_320.webp",
            "toast_watermark_v3_512.webp",
        )
        for name in watermark_names:
            with self.subTest(name=name):
                self.assertIn(name, self.index)
                self.assertTrue((ROOT / "static/images" / name).is_file())
        watermark = re.search(r"\.page-watermark\s*\{(?P<body>.*?)\}", self.css, re.S)
        self.assertIsNotNone(watermark)
        self.assertIn(
            "opacity: var(--footer-watermark-opacity)", watermark.group("body")
        )
        self.assertIn("transform: rotate(-8deg)", watermark.group("body"))
        self.assertIn("filter: none", watermark.group("body"))
        self.assertIn("--footer-watermark-opacity: 0.26", self.css)
        self.assertIn("--footer-watermark-opacity: 0.24", self.css)
        self.assertNotIn("bwSelective", self.index)

    def test_homepage_and_intro_logo_use_the_canonical_url(self):
        canonical_url = "{{ site_profile.url }}/"
        self.assertIn(f'<link rel="canonical" href="{canonical_url}" />', self.index)
        self.assertIn(
            f'<a id="brand-home" href="{canonical_url}" class="start-logo-link"',
            self.index,
        )
        self.assertRegex(
            self.index,
            re.compile(
                r'<a id="brand-home"[^>]*>\s*'
                r'<picture class="start-logo-picture">.*?</picture>\s*'
                r'<h1 id="intro-title".*?</h1>\s*</a>',
                re.S,
            ),
        )
        self.assertNotIn('id="nav-home"', self.index)
        self.assertNotIn("nav-logo", self.index)
        self.assertNotIn(".nav-logo", self.css)
        self.assertNotIn("getElementById('nav-home')", self.script)

    def test_intro_has_one_visible_page_level_heading_before_subheadings(self):
        heading = '<h1 id="intro-title" class="start-wordmark" aria-label="daxsnack">'
        self.assertEqual(self.index.count("<h1"), 1)
        self.assertIn(heading, self.index)
        self.assertLess(self.index.index(heading), self.index.index("<h2"))
        self.assertIn('<title id="intro-wordmark-title">daxsnack</title>', self.index)
        letters = re.findall(
            r'<tspan class="start-wordmark-letter start-wordmark-(?:dax|snack)">([^<])</tspan>',
            self.index,
        )
        self.assertEqual("".join(letters), "daxsnack")

    def test_startup_reveals_permanent_intro_wordmark(self):
        brand = '<div class="intro-brand">'
        self.assertIn(brand, self.index)
        self.assertLess(self.index.index("</header>"), self.index.index(brand))
        self.assertLess(
            self.index.index(brand), self.index.index('<div class="intro-grid">')
        )
        self.assertIn("brand.classList.add('is-revealed')", self.script)
        self.assertNotIn("start-overlay", self.index)
        self.assertNotIn(".start-overlay", self.css)
        self.assertNotIn("start-overlay", self.script)
        self.assertNotIn("brand.classList.add('is-hiding')", self.script)
        self.assertNotIn("brand.style.display", self.script)
        self.assertNotIn("start-logo-flight", self.script)
        self.assertNotIn("navLogoSlot", self.script)
        self.assertNotIn("--start-target-", self.script)

    def test_intro_wordmark_follows_the_logo_upper_outer_ring(self):
        brand = re.search(r"\.intro-brand\s*\{(?P<body>.*?)\}", self.css, re.S)
        self.assertIsNotNone(brand)
        self.assertIn(
            "--start-lockup-size: clamp(196px, 25vw, 252px)", brand.group("body")
        )
        self.assertIn("width: var(--start-lockup-size)", brand.group("body"))
        self.assertIn('id="intro-wordmark-arc"', self.index)
        self.assertIn('d="M 36 78 A 98 98 0 0 1 204 78"', self.index)
        self.assertIn('href="#intro-wordmark-arc"', self.index)
        wordmark = re.search(r"\.start-wordmark\s*\{(?P<body>.*?)\}", self.css, re.S)
        self.assertIsNotNone(wordmark)
        self.assertIn("position: absolute", wordmark.group("body"))
        picture = re.search(r"\.start-logo-picture\s*\{(?P<body>.*?)\}", self.css, re.S)
        self.assertIsNotNone(picture)
        self.assertIn("top: 13%", picture.group("body"))
        self.assertIn("width: 82%", picture.group("body"))

    def test_intro_wordmark_reveals_each_letter_from_left_to_right(self):
        self.assertEqual(self.index.count('class="start-wordmark-letter '), 8)
        self.assertIn("transition: opacity 80ms ease-out", self.css)
        self.assertIn(".intro-brand.is-revealed .start-wordmark-letter", self.css)
        for child, delay in enumerate(range(75, 526, 75), start=2):
            with self.subTest(child=child):
                self.assertIn(
                    f".start-wordmark-letter:nth-child({child}) {{ transition-delay: {delay}ms; }}",
                    self.css,
                )

    def test_intro_badge_is_static_before_the_wordmark_reveal(self):
        brand = re.search(r"\.intro-brand\s*\{(?P<body>.*?)\}", self.css, re.S)
        logo = re.search(r"\.start-logo\s*\{(?P<body>.*?)\}", self.css, re.S)

        self.assertIsNotNone(brand)
        self.assertIsNotNone(logo)
        self.assertIn("opacity: 1", brand.group("body"))
        self.assertNotIn("transition:", brand.group("body"))
        self.assertNotIn("will-change:", brand.group("body"))
        self.assertIn("opacity: 1", logo.group("body"))
        self.assertNotIn("transform:", logo.group("body"))
        self.assertNotIn("transition:", logo.group("body"))
        self.assertNotIn("will-change:", logo.group("body"))
        self.assertNotIn(".intro-brand.is-ready", self.css)
        self.assertNotIn("brand.classList.add('is-ready')", self.script)

    def test_brand_badge_keeps_balanced_space_above_the_intro_grid(self):
        brand = re.search(r"\.intro-brand\s*\{(?P<body>.*?)\}", self.css, re.S)
        self.assertIsNotNone(brand)
        self.assertIn(
            "margin: 0 auto clamp(1.75rem, 3.5vw, 2.5rem)",
            brand.group("body"),
        )
        self.assertIn("@media (min-width: 769px) and (min-height: 720px)", self.css)
        self.assertIn("top: clamp(-190px, calc(170px - 25vh), -20px)", self.css)

    def test_wordmark_uses_money_green_and_theme_contrast_without_a_gradient(self):
        dark_theme = re.search(
            r'\[data-theme="dark"\]\s*\{(?P<body>.*?)\}',
            self.css,
            re.S,
        )
        light_theme = re.search(
            r'\[data-theme="light"\]\s*\{(?P<body>.*?)\}',
            self.css,
            re.S,
        )
        self.assertIsNotNone(dark_theme)
        self.assertIsNotNone(light_theme)
        self.assertIn("--brand-wordmark-contrast: #f5f7f7", dark_theme.group("body"))
        self.assertIn("--brand-wordmark-contrast: #111315", light_theme.group("body"))
        self.assertIn(".start-wordmark-dax", self.css)
        self.assertIn("fill: var(--money-green)", self.css)
        self.assertIn(".start-wordmark-snack", self.css)
        self.assertIn("fill: var(--brand-wordmark-contrast)", self.css)
        self.assertNotIn("brand-toast-gradient", self.css)
        self.assertNotIn("background-clip: text", self.css)
        self.assertNotIn("logo-gold-filter", self.css)
        self.assertNotIn("start-logo-gold", self.index)
        self.assertNotIn("start-logo-gold", self.script)

    def test_trade_cards_share_chart_colors_and_keep_directional_left_edge(self):
        self.assertIn(".return-pos { color: var(--money-green); }", self.css)
        self.assertIn(".return-neg { color: var(--money-red); }", self.css)
        self.assertIn(".trade-card-flash.trade-side-long", self.css)
        self.assertIn("--money-flash-color: var(--money-green)", self.css)
        self.assertIn(".trade-card-flash.trade-side-short", self.css)
        self.assertIn("--money-flash-color: var(--money-red)", self.css)
        self.assertIn("--money-flash-final-top-width: 0", self.css)
        self.assertIn("--money-flash-final-right-height: 0", self.css)
        self.assertIn("--money-flash-final-bottom-width: 0", self.css)
        self.assertIn("--money-flash-final-left-height: 100%", self.css)
        self.assertIn("animation-fill-mode: forwards", self.css)
        self.assertIn("function tradeCardFlashClass(side)", self.script)
        self.assertEqual(self.script.count("tradeCardFlashClass("), 5)

    def test_wordmark_uses_the_local_hubot_sans_light_font(self):
        font_path = ROOT / "static/fonts/HubotSans/HubotSans-Light.woff2"
        license_path = ROOT / "static/fonts/HubotSans/OFL.txt"
        self.assertTrue(font_path.is_file())
        self.assertTrue(license_path.is_file())
        self.assertIn(
            "url('/static/fonts/HubotSans/HubotSans-Light.woff2') format('woff2')",
            self.css,
        )
        self.assertIn(
            "font-family: 'Hubot Sans', 'IBM Plex Mono', sans-serif", self.css
        )
        self.assertIn("font-weight: 300", self.css)
        self.assertIn("fonts/HubotSans/HubotSans-Light.woff2", self.index)
        self.assertNotIn("HubotSans-Bold.woff2", self.index)
        self.assertFalse(
            (ROOT / "static/fonts/HubotSans/HubotSans-Bold.woff2").exists()
        )
        self.assertNotIn("Hubot Sans Bold", self.script)
        self.assertIn("Hubot Sans Light", self.script)
        self.assertIn(
            "const HUBOT_SANS_LICENSE_URL = '/static/fonts/HubotSans/OFL.txt';",
            self.script,
        )
        self.assertIn("<h4>Hubot Sans</h4>", self.script)
        self.assertNotIn("Syne", self.css)
        self.assertNotIn("Syne", self.index)
        self.assertNotIn("Syne", self.script)
        self.assertFalse((ROOT / "static/fonts/Syne").exists())


if __name__ == "__main__":
    unittest.main()
