import io
import json
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from core.capital_account import AccountDataError, AccountFunds
from core.management.commands import account_snapshot as snapshot
from core.management.commands import execute_setup as execution


class TestAccountSnapshotValidation(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base = self.directory.name
        self.data = os.path.join(self.base, "data")
        os.makedirs(self.data)
        self.settings_patch = patch.object(snapshot.settings, "BASE_DIR", self.base)
        self.settings_patch.start()
        self.addCleanup(self.settings_patch.stop)
        self.command = snapshot.Command(stdout=io.StringIO(), stderr=io.StringIO())

    def read(self, name):
        with open(os.path.join(self.data, name), encoding="utf-8") as source:
            return json.load(source)

    def write(self, name, payload):
        with open(os.path.join(self.data, name), "w", encoding="utf-8") as output:
            json.dump(payload, output)

    def test_invalid_broker_data_preserves_good_snapshot_and_history(self):
        prior = {"ts": 1790000000, "equity": 101149.87}
        history = [prior]
        self.write("account_snapshot.json", prior)
        self.write("account_history.json", history)
        with patch.object(
            snapshot,
            "fetch_account_funds",
            side_effect=AccountDataError("account_zero_equity_with_cash_no_positions"),
        ):
            self.command.handle(token_headers={"CST": "test"})
        self.assertEqual(self.read("account_snapshot.json"), prior)
        self.assertEqual(self.read("account_history.json"), history)
        self.assertEqual(self.read("account_data_status.json")["status"], "unavailable")
        self.assertIn("snapshot and history unchanged", self.command.stderr.getvalue())

    def test_valid_equity_is_saved_instead_of_available_margin(self):
        funds = AccountFunds("active", "EUR", 101149.87, 80000.0)
        with patch.object(snapshot, "fetch_account_funds", return_value=funds):
            self.command.handle(token_headers={"CST": "test"})
        self.assertEqual(self.read("account_snapshot.json")["equity"], 101149.87)
        self.assertEqual(self.read("account_data_status.json")["status"], "ok")
        self.assertEqual(self.read("account_history.json")[0]["equity"], 100000.0)
        self.assertEqual(self.read("account_history.json")[-1]["equity"], 101149.87)
        self.assertFalse(
            any(name.startswith(".account-") for name in os.listdir(self.data))
        )

    def test_confirmed_real_zero_is_not_hidden_from_performance(self):
        with patch.object(
            snapshot,
            "fetch_account_funds",
            return_value=AccountFunds("active", "EUR", 0.0, 0.0),
        ):
            self.command.handle(token_headers={"CST": "test"})
        self.assertEqual(self.read("account_snapshot.json")["equity"], 0.0)
        self.assertEqual(self.read("account_data_status.json")["status"], "ok")

    def test_post_trade_snapshot_uses_the_same_validation_and_preserves_anchor(self):
        anchor = {"ts": 1756684800, "equity": 100000.0}
        self.write("account_history.json", [anchor])
        headers = {"CST": "test", "X-SECURITY-TOKEN": "test"}
        with (
            patch.object(
                snapshot,
                "fetch_account_funds",
                return_value=AccountFunds("active", "EUR", 101149.87, 101149.87),
            ) as fetch,
            patch.object(snapshot, "get_token_headers_with_retry") as login,
        ):
            execution.Command(
                stdout=io.StringIO(), stderr=io.StringIO()
            )._update_account_snapshot(headers)
        fetch.assert_called_once()
        login.assert_not_called()
        self.assertEqual(self.read("account_history.json")[0], anchor)
        self.assertAlmostEqual(
            self.read("account_snapshot.json")["total_delta_pct"], 1.14987
        )

    def test_recovery_updates_status_after_an_unavailable_read(self):
        with patch.object(
            snapshot,
            "fetch_account_funds",
            side_effect=AccountDataError("account_accounts_http_503"),
        ):
            self.command.handle(token_headers={})
        with patch.object(
            snapshot,
            "fetch_account_funds",
            return_value=AccountFunds("active", "EUR", 101149.87, 101149.87),
        ):
            self.command.handle(token_headers={})
        self.assertEqual(self.read("account_data_status.json")["status"], "ok")
        self.assertEqual(len(self.read("account_history.json")), 2)

    def test_concurrent_refreshes_do_not_lose_history_or_anchor(self):
        with patch.object(
            snapshot,
            "fetch_account_funds",
            return_value=AccountFunds("active", "EUR", 101149.87, 101149.87),
        ):
            with ThreadPoolExecutor(max_workers=4) as workers:
                futures = [
                    workers.submit(
                        snapshot.Command(
                            stdout=io.StringIO(), stderr=io.StringIO()
                        ).handle,
                        token_headers={},
                    )
                    for _ in range(12)
                ]
                for future in futures:
                    future.result()
        history = self.read("account_history.json")
        self.assertEqual(len(history), 13)
        self.assertEqual(history[0]["equity"], 100000.0)
        self.assertEqual(self.read("account_snapshot.json")["equity"], 101149.87)

    def test_corrupt_history_is_not_silently_overwritten(self):
        self.write("account_history.json", {"unexpected": "shape"})
        prior = {"ts": 1790000000, "equity": 101149.87}
        self.write("account_snapshot.json", prior)
        with patch.object(
            snapshot,
            "fetch_account_funds",
            return_value=AccountFunds("active", "EUR", 101149.87, 101149.87),
        ):
            self.command.handle(token_headers={})
        self.assertEqual(self.read("account_history.json"), {"unexpected": "shape"})
        self.assertEqual(self.read("account_snapshot.json"), prior)


if __name__ == "__main__":
    unittest.main()
