import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("node"), "Node is required to test theme selection")
class TestThemePreferences(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        bootstrap = (ROOT / "static/js/theme_bootstrap.js").read_text(encoding="utf-8")
        script = (ROOT / "static/js/app_main.js").read_text(encoding="utf-8")
        start = script.index("function getDefaultTheme()")
        helpers = script[start : script.index("const BULB_SVG", start)]
        cls.program = (
            "const bootstrap = "
            + json.dumps(bootstrap)
            + ";\n"
            + "const helpers = "
            + json.dumps(helpers)
            + ";\n"
            + """
const vm = require('node:vm');
const scenarios = JSON.parse(process.argv[1]);
const results = scenarios.map(scenario => {
  let systemDark = scenario.systemDark;
  const document = {documentElement: {dataset: {}}};
  Object.defineProperty(document, 'cookie', {get() {
    if (scenario.cookieBlocked) throw new Error('Cookies unavailable');
    return scenario.cookie || '';
  }});
  const context = vm.createContext({
    document,
    window: {matchMedia(query) {
      return {matches: query === '(max-width: 767px)' ? scenario.width <= 767 : systemDark};
    }},
    localStorage: {getItem() {
      if (scenario.storageBlocked) throw new Error('Storage unavailable');
      return scenario.saved || null;
    }},
    setToggleIcon(theme) {document.iconTheme = theme;},
  });
  vm.runInContext(bootstrap, context);
  const initial = document.documentElement.dataset.theme;
  vm.runInContext(helpers, context);
  const resolved = context.resolveTheme();
  delete document.documentElement.dataset.theme;
  const fallback = context.resolveTheme();
  context.syncThemeToSystem();
  const initialized = document.documentElement.dataset.theme;
  systemDark = !systemDark;
  context.syncThemeToSystem();
  return {initial, resolved, fallback, initialized, afterSystemChange: document.documentElement.dataset.theme, iconTheme: document.iconTheme};
});
console.log(JSON.stringify(results));
"""
        )

    def check_scenarios(self, scenarios):
        result = subprocess.run(
            ["node", "-e", self.program, json.dumps(scenarios)],
            check=True,
            capture_output=True,
            text=True,
        )
        for scenario, actual in zip(scenarios, json.loads(result.stdout), strict=True):
            with self.subTest(scenario=scenario):
                expected = scenario["expected"]
                for stage in ("initial", "resolved", "fallback", "initialized"):
                    self.assertEqual(actual[stage], expected, stage)
                after = scenario.get("expectedAfter", expected)
                self.assertEqual(actual["afterSystemChange"], after)
                self.assertEqual(actual["iconTheme"], after)

    def test_desktop_defaults_to_dark_regardless_of_system_theme(self):
        self.check_scenarios(
            [
                {"width": width, "systemDark": dark, "expected": "dark"}
                for width in (768, 1440)
                for dark in (False, True)
            ]
        )

    def test_desktop_keeps_saved_choices_ahead_of_cookie_and_system(self):
        self.check_scenarios(
            [
                {
                    "width": 1440,
                    "systemDark": dark,
                    "saved": saved,
                    "cookie": "theme=" + ("dark" if saved == "light" else "light"),
                    "expected": saved,
                }
                for dark in (False, True)
                for saved in ("light", "dark")
            ]
        )

    def test_desktop_cookie_fallback_works_with_missing_or_blocked_storage(self):
        self.check_scenarios(
            [
                {
                    "width": 1440,
                    "systemDark": True,
                    "saved": "invalid",
                    "storageBlocked": blocked,
                    "cookie": "lang=en; theme=" + saved + "; visited=1",
                    "expected": saved,
                }
                for blocked in (False, True)
                for saved in ("light", "dark")
            ]
        )

    def test_desktop_defaults_to_dark_with_invalid_or_unavailable_preferences(self):
        self.check_scenarios(
            [
                {
                    "width": 1440,
                    "systemDark": False,
                    "saved": "invalid",
                    "cookie": "theme=invalid",
                    "storageBlocked": blocked,
                    "cookieBlocked": blocked,
                    "expected": "dark",
                }
                for blocked in (False, True)
            ]
        )

    def test_mobile_still_follows_system_and_ignores_saved_desktop_choices(self):
        self.check_scenarios(
            [
                {
                    "width": width,
                    "systemDark": dark,
                    "saved": saved,
                    "cookie": "theme=" + saved,
                    "expected": "dark" if dark else "light",
                    "expectedAfter": "light" if dark else "dark",
                }
                for width in (390, 767)
                for dark in (False, True)
                for saved in ("light", "dark")
            ]
        )

    def test_mobile_follows_system_when_storage_is_unavailable(self):
        self.check_scenarios(
            [
                {
                    "width": 390,
                    "systemDark": dark,
                    "storageBlocked": True,
                    "cookieBlocked": True,
                    "expected": "dark" if dark else "light",
                    "expectedAfter": "light" if dark else "dark",
                }
                for dark in (False, True)
            ]
        )


if __name__ == "__main__":
    unittest.main()
