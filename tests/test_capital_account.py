import copy
import unittest
from unittest.mock import patch

import requests

from core import capital_account as account


class Response:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status_code = status
        self.ok = status == 200

    def json(self):
        return self.payload


def account_payload(*, equity=101149.87, deposit=None, pnl=0.0, available=None):
    return {
        "accountId": "active",
        "currency": "EUR",
        "status": "ENABLED",
        "balance": {
            "balance": equity,
            "deposit": equity if deposit is None else deposit,
            "profitLoss": pnl,
            "available": equity if available is None else available,
        },
    }


class TestCapitalAccount(unittest.TestCase):
    def read(
        self,
        rows,
        *,
        positions=None,
        session=None,
        require_positive=False,
        headers=None,
    ):
        rows = list(rows)
        self.calls = []

        def get(url, **kwargs):
            endpoint = url.rsplit("/", 1)[-1]
            self.calls.append(endpoint)
            if endpoint == "session":
                return Response(session or {"accountId": "active", "currency": "EUR"})
            if endpoint == "accounts":
                return Response({"accounts": rows.pop(0) if len(rows) > 1 else rows[0]})
            if endpoint == "positions":
                return Response({"positions": [] if positions is None else positions})
            raise AssertionError(endpoint)

        with (
            patch.object(account.requests, "get", side_effect=get),
            patch.object(account.time, "sleep"),
        ):
            return account.fetch_account_funds(
                "https://broker",
                headers if headers is not None else {},
                require_positive=require_positive,
            )

    def test_reported_false_zero_recovers_from_fresh_read(self):
        zero = account_payload(equity=0.0, deposit=101149.87, pnl=-101149.87)
        funds = self.read([[zero], [account_payload()]], require_positive=True)
        self.assertEqual(funds.cash_balance, 101149.87)
        self.assertEqual(self.calls.count("accounts"), 2)
        self.assertEqual(self.calls.count("positions"), 1)

    def test_persistent_false_zero_is_rejected_after_three_reads(self):
        zero = account_payload(equity=0.0, deposit=101149.87, pnl=-101149.87)
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[zero]])
        self.assertEqual(
            error.exception.reason, "account_zero_equity_with_cash_no_positions"
        )
        self.assertTrue(error.exception.retryable)
        self.assertEqual(self.calls.count("accounts"), 3)

    def test_normal_read_needs_only_two_requests_and_binds_active_account(self):
        wrong = account_payload(equity=0.0)
        wrong["accountId"] = "other"
        headers = {}
        funds = self.read([[wrong, account_payload()]], headers=headers)
        self.assertEqual(funds.account_id, "active")
        self.assertEqual(headers["X-CAP-ACCOUNT-ID"], "active")
        self.assertEqual(self.calls, ["session", "accounts"])

    def test_positive_alternative_account_is_never_used_for_empty_active_account(self):
        alternative = account_payload()
        alternative["accountId"] = "other"
        with self.assertRaises(account.AccountDataError) as error:
            self.read(
                [[alternative, account_payload(equity=0.0)]], require_positive=True
            )
        self.assertEqual(error.exception.reason, "account_no_available_funds")
        self.assertFalse(error.exception.retryable)

    def test_genuine_empty_account_can_be_snapshotted_but_cannot_trade(self):
        funds = self.read([[account_payload(equity=0.0)]])
        self.assertEqual(funds.equity, 0.0)
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[account_payload(equity=0.0)]], require_positive=True)
        self.assertFalse(error.exception.retryable)

    def test_legitimate_zero_available_margin_is_not_replaced_with_equity(self):
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[account_payload(available=0.0)]], require_positive=True)
        self.assertEqual(error.exception.reason, "account_no_available_funds")

    def test_equity_and_available_funds_remain_distinct(self):
        funds = self.read([[account_payload(available=50000.0)]])
        self.assertEqual(funds.equity, 101149.87)
        self.assertEqual(funds.cash_balance, 50000.0)

    def test_available_funds_cannot_exceed_verified_equity(self):
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[account_payload(available=1e12)]], require_positive=True)
        self.assertEqual(error.exception.reason, "account_available_exceeds_equity")

    def test_malformed_account_currency_cannot_fall_back_to_a_wrong_fx_rate(self):
        row = account_payload()
        row["currency"] = "EUR-invalid"
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[row]], session={"accountId": "active"})
        self.assertEqual(error.exception.reason, "account_currency_invalid")

    def test_real_loss_with_open_positions_is_not_hidden(self):
        zero = account_payload(equity=0.0, deposit=101149.87, pnl=-101149.87)
        funds = self.read([[zero]], positions=[{"position": {"dealId": "open"}}])
        self.assertEqual(funds.equity, 0.0)

    def test_nonfinite_and_boolean_balances_fail_closed(self):
        for value in (float("nan"), float("inf"), True, None, "not-a-number"):
            with self.subTest(value=value), self.assertRaises(account.AccountDataError):
                row = account_payload()
                row["balance"]["available"] = value
                self.read([[row]], require_positive=True)

    def test_missing_equity_does_not_parse_an_unrelated_numeric_field(self):
        row = account_payload()
        row["balance"] = {"deposit": 100000, "profitLoss": 0.0}
        row["leverage"] = 20.0
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[row]])
        self.assertEqual(error.exception.reason, "account_equity_missing")

    def test_missing_available_funds_cannot_be_used_for_execution(self):
        row = account_payload()
        del row["balance"]["available"]
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[row]], require_positive=True)
        self.assertEqual(error.exception.reason, "account_available_missing")

    def test_read_deadline_stops_requests_when_the_budget_is_spent(self):
        with (
            patch.object(account.time, "monotonic", side_effect=[0.0, 16.0, 16.0]),
            patch.object(account.requests, "get") as get,
            self.assertRaises(account.AccountDataError) as error,
        ):
            account.fetch_account_funds("https://broker", {})
        get.assert_not_called()
        self.assertEqual(error.exception.reason, "account_read_deadline_exceeded")

    def test_balance_components_must_agree(self):
        row = account_payload(deposit=10000.0, pnl=20.0)
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[row]])
        self.assertEqual(error.exception.reason, "account_balance_components_disagree")

    def test_currency_and_account_selection_must_match_session(self):
        for session in (
            {"accountId": "active", "currency": "USD"},
            {"accountId": "missing"},
        ):
            with (
                self.subTest(session=session),
                self.assertRaises(account.AccountDataError),
            ):
                self.read([[account_payload()]], session=session)
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[account_payload()]], headers={"X-CAP-ACCOUNT-ID": "other"})
        self.assertEqual(error.exception.reason, "account_session_mismatch")

    def test_http_failures_and_timeouts_have_bounded_retries(self):
        for response in (Response({}, 503), requests.Timeout("sensitive response")):
            with self.subTest(response=response):
                kwargs = (
                    {"side_effect": response}
                    if isinstance(response, Exception)
                    else {"return_value": response}
                )
                with (
                    patch.object(account.requests, "get", **kwargs) as get,
                    patch.object(account.time, "sleep"),
                    self.assertRaises(account.AccountDataError) as error,
                ):
                    account.fetch_account_funds("https://broker", {})
                self.assertEqual(get.call_count, 3)
                self.assertNotIn("sensitive", str(error.exception))

    def test_malformed_positions_cannot_validate_a_suspicious_balance(self):
        zero = account_payload(equity=0.0, deposit=101149.87, pnl=-101149.87)
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[zero]], positions={})
        self.assertEqual(error.exception.reason, "account_positions_invalid")

    def test_disabled_account_is_not_retried_or_used(self):
        row = copy.deepcopy(account_payload())
        row["status"] = "DISABLED"
        with self.assertRaises(account.AccountDataError) as error:
            self.read([[row]])
        self.assertFalse(error.exception.retryable)
        self.assertEqual(self.calls.count("accounts"), 1)


if __name__ == "__main__":
    unittest.main()
