import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from core import capital_auth


class TestCapitalLiveTradeSwitch(unittest.TestCase):
    def test_live_new_trades_default_to_disabled(self) -> None:
        with patch.object(
            capital_auth, "config", side_effect=lambda key, default=None: default
        ):
            self.assertFalse(capital_auth.live_new_trades_enabled())

    def test_live_new_trades_can_be_enabled(self) -> None:
        with patch.object(capital_auth, "config", return_value="true"):
            self.assertTrue(capital_auth.live_new_trades_enabled())

    def test_switch_does_not_disable_existing_live_trade_management(self) -> None:
        after_dual_write_start = datetime(2026, 3, 2, tzinfo=timezone.utc)
        with patch.object(
            capital_auth,
            "config",
            side_effect=lambda key, default=None: (
                "true" if key == "CAPITAL_LIVE_ACCESS_ENABLED" else "false"
            ),
        ):
            targets = capital_auth.get_trade_write_targets(after_dual_write_start)

        self.assertIn("live", {target["name"] for target in targets})


if __name__ == "__main__":
    unittest.main()
