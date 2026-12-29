from pathlib import Path
import ast
import unittest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = ROOT / "static/js/app_main.js"
STYLE_PATH = ROOT / "static/css/style.css"
VIEWS_PATH = ROOT / "core/views.py"
MONITOR_PATH = ROOT / "core/management/commands/monitor_vse_exits.py"


class TestClosedTradesUi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = SCRIPT_PATH.read_text(encoding="utf-8")
        cls.style = STYLE_PATH.read_text(encoding="utf-8")
        cls.views = VIEWS_PATH.read_text(encoding="utf-8")
        cls.monitor = MONITOR_PATH.read_text(encoding="utf-8")

    def test_closed_trade_cards_are_limited_to_positive_profit(self):
        self.assertIn("function closedTradeProfitPct(it)", self.script)
        self.assertIn("return pnlPctR != null ? pnlPctR : pnlPctEquity;", self.script)
        self.assertIn("return profitPct != null && profitPct > 0;", self.script)
        self.assertIn(
            "const items = allClosedItems.filter(isProfitableClosedTrade);",
            self.script,
        )

    def test_closed_trade_profit_line_uses_the_same_profit_helper(self):
        self.assertIn("const profitPct = closedTradeProfitPct(it);", self.script)

    def test_trade_cards_show_open_and_close_timestamps_in_separate_rows(self):
        self.assertIn("label_opened_at: 'opened'", self.script)
        self.assertIn("label_closed_at: 'closed'", self.script)
        self.assertIn("label_opened_at: 'eröffnet'", self.script)
        self.assertGreaterEqual(
            self.script.count('class="trade-card-time trade-card-time-opened"'), 2
        )
        self.assertIn('class="trade-card-time trade-card-time-closed"', self.script)
        divider_color = "color-mix(in srgb, var(--muted) 65%, transparent)"
        self.assertIn(f"border-bottom: 1px solid {divider_color}", self.style)
        self.assertIn(f"border-top: 1px solid {divider_color}", self.style)

    def test_closed_trade_payload_and_ledger_preserve_opening_time(self):
        self.assertIn('"entry_time_utc": (', self.views)
        self.assertIn('r.get("entry_time_utc")', self.views)
        # Check the timestamp fallback itself, not Black's quote/line wrapping.
        entry_time_fallbacks = [
            value
            for node in ast.walk(ast.parse(self.monitor))
            if isinstance(node, ast.Dict)
            for key, value in zip(node.keys, node.values)
            if isinstance(key, ast.Constant)
            and key.value == "entry_time_utc"
            and isinstance(value, ast.BoolOp)
            and any(
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == "get"
                and child.args
                and isinstance(child.args[0], ast.Constant)
                and child.args[0].value == "entry_time_utc"
                for child in ast.walk(value)
            )
        ]
        self.assertGreaterEqual(len(entry_time_fallbacks), 7)

    def test_trade_direction_and_daxsnack_result_label_use_brand_theme(self):
        self.assertEqual(self.script.count("label_pnl: 'daxsnack'"), 2)
        self.assertIn(
            ".trade-side-long .side-strong { color: var(--money-green); }",
            self.style,
        )
        self.assertIn(
            ".trade-side-short .side-strong { color: var(--money-red); }",
            self.style,
        )
