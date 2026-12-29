import html
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("node"), "Node is required to test metric rendering")
class TestLiveMetricDisplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = (ROOT / "static/js/app_main.js").read_text(encoding="utf-8")

        def section(start, end):
            first = source.index(start)
            return source[first : source.index(end, first)]

        program = (
            section("const i18n = {", "let currentLang = 'en';")
            + section("function escapeHtml(value)", "function formatActivityDateTime(")
            + section(
                "function benchmarkDigitTokens(", "function benchmarkValueMarkup("
            )
            + section(
                "function tradeValueMarkup(", "function refreshRunningCardsLiveMetrics("
            )
            + section("function renderSetupMetrics(", "function benchmarkDigitTokens(")
            + r"""
const changes = [
  ['50.21', undefined], ['50.21', '50.21'], ['55.24', '50.21'],
  ['56.30', '55.24'], ['56.40', '56.30'], ['10.00', '9.99'],
  ['9.01', '10.01'], ['-1.24', '+1.23'],
].map(([value, previous]) => {
  const markup = tradeValueMarkup(value + '\u00a0%', previous === undefined ? undefined : previous + '\u00a0%');
  const digits = [...markup.matchAll(/class="trade-digit( is-changed)?">([0-9])<\/span>/g)];
  return {value, digits: digits.map(match => match[2]).join(''), changed: digits.flatMap((match, index) => match[1] ? [index] : [])};
});
const values = {};
for (const side of ['long', 'short']) {
  const item = {entry: 100, stop: side === 'long' ? 90 : 110, risk_pct_initial: 0.01, status: {last_close: 90}};
  values[side] = {
    return: computeRunningRetInlineHtml(item, side),
    profit: computeRunningProfitValueHtml(item, side, i18n.en),
  };
}
values.empty = {
  return: computeRunningRetInlineHtml({}, 'long'),
  profit: computeRunningProfitValueHtml({}, 'long', i18n.en),
};
values.server = computeRunningProfitValueHtml({pnl_pct_r: -0.74}, 'short', i18n.de);
const host = {innerHTML: '', style: {}};
const document = {getElementById() { return host; }};
const window = {};
let currentLang = 'en';
const bucket = {trades: 10, win_rate: 0.6, sharpe: 1.2, volatility: 4.2, ret_best: 2, ret_worst: -1, ret_avg_win: 1.2, ret_avg_loss: -0.5, by_side: {long: {trades: 6}, short: {trades: 4}}};
let injectedInstrumentStats;
const metrics = {};
for (const lang of ['en', 'de']) {
  currentLang = lang;
  metrics[lang] = {};
  for (const mode of ['overall', 'fallback', 'single', 'multiple', 'empty_overall']) {
    injectedInstrumentStats = {all: {...bucket, trades: mode === 'empty_overall' ? 0 : 100}, instruments: {GOLD: bucket, SILVER: bucket}};
    const item = {instrument: {epic: mode === 'fallback' ? 'UNKNOWN' : 'GOLD', name: 'gold'}};
    const agg = {items: mode === 'multiple' ? [{instrument: {epic: 'SILVER', name: 'silver'}}] : []};
    renderSetupMetrics(item, agg, {hasAnySetupDisplayed: !['overall', 'empty_overall'].includes(mode)});
    metrics[lang][mode] = host.innerHTML;
  }
}
console.log(JSON.stringify({changes, values, metrics}));
"""
        )
        result = subprocess.run(
            ["node", "-e", program], check=True, capture_output=True, text=True
        )
        cls.output = json.loads(result.stdout)

    def test_initial_and_unchanged_values_do_not_flash(self):
        for result in self.output["changes"][:2]:
            self.assertEqual(result["changed"], [])

    def test_only_changed_decimal_places_flash(self):
        for index, expected in ((2, [1, 3]), (3, [1, 2, 3]), (4, [2])):
            with self.subTest(index=index):
                self.assertEqual(self.output["changes"][index]["changed"], expected)

    def test_integer_rollovers_compare_by_place_not_character_offset(self):
        self.assertEqual(self.output["changes"][5]["changed"], [0, 1, 2, 3])
        self.assertEqual(self.output["changes"][6]["changed"], [0])

    def test_sign_and_separators_are_not_highlighted_digits(self):
        result = self.output["changes"][7]
        self.assertEqual(result["digits"], "124")
        self.assertEqual(result["changed"], [2])

    def test_return_and_profit_keep_their_independent_signs_and_values(self):
        for side in ("long", "short"):
            values = self.output["values"][side]
            self.assertIn('class="return-neg"', values["return"])
            self.assertIn(
                "▼\xa0-10.00\xa0%",
                html.unescape(re.sub(r"<[^>]*>", "", values["return"])),
            )
            color = "return-pos" if side == "short" else "return-neg"
            sign = "+" if side == "short" else "-"
            self.assertIn(f'class="{color}"', values["profit"])
            self.assertEqual(
                html.unescape(re.sub(r"<[^>]*>", "", values["profit"])),
                f"daxsnack:\xa0{sign}1.00\xa0%",
            )
            self.assertNotIn("is-changed", values["return"] + values["profit"])

    def test_missing_values_and_server_profit_fallback(self):
        self.assertEqual(self.output["values"]["empty"], {"return": "", "profit": ""})
        markup = self.output["values"]["server"]
        self.assertEqual(
            html.unescape(re.sub(r"<[^>]*>", "", markup)), "daxsnack:\xa0-0.74\xa0%"
        )

    def test_overall_and_fallback_metrics_hide_weight_in_both_languages(self):
        for lang, label in (("en", "weight"), ("de", "anteil")):
            for mode in ("overall", "fallback", "empty_overall"):
                with self.subTest(lang=lang, mode=mode):
                    markup = self.output["metrics"][lang][mode]
                    self.assertIn('class="benchmark-since">daxsnack</div>', markup)
                    self.assertNotIn(f'class="metric-label">{label}</span>', markup)
                    self.assertIn('class="metric-label">trades</span>', markup)

    def test_individual_strategy_metrics_keep_weight_as_the_last_row(self):
        for lang, label in (("en", "weight"), ("de", "anteil")):
            for mode, count in (("single", 1), ("multiple", 2)):
                with self.subTest(lang=lang, mode=mode):
                    markup = self.output["metrics"][lang][mode]
                    labels = re.findall(r'class="metric-label">([^<]+)</span>', markup)
                    self.assertEqual(labels.count(label), count)
                    self.assertEqual(labels[-1], label)


if __name__ == "__main__":
    unittest.main()
