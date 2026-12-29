import os
import unittest
from unittest.mock import patch
from core.capital_account import ExecutionDeferred

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from core import broker_trade_service as svc  # noqa: E402


class _FakeResponse:
    def __init__(
        self, payload, *, ok=True, status_code=200, content_type="application/json"
    ):
        self._payload = payload
        self.ok = ok
        self.status_code = status_code
        self.headers = {"Content-Type": content_type}
        self.text = str(payload)

    def json(self):
        return self._payload


class TestBrokerTradeService(unittest.TestCase):
    def test_final_guard_runs_after_account_selection_and_prevents_post(self):
        events = []

        def accounts(_base, headers):
            events.append("account")
            headers["X-CAP-ACCOUNT-ID"] = "verified"

        def guard(_order):
            events.append("guard")
            raise ExecutionDeferred("pre_exec_stale_current_quote")

        with (
            patch.object(svc, "ensure_account_header", side_effect=accounts),
            patch.object(svc.requests, "post") as post,
        ):
            with self.assertRaises(ExecutionDeferred):
                svc.submit_open_order(
                    "https://demo-api-capital.backend-capital.com",
                    {},
                    headers={"CST": "test"},
                    before_submit=guard,
                )
        self.assertEqual(events, ["account", "guard"])
        post.assert_not_called()

    def test_ack_is_persisted_before_polling_and_position_guessing_can_be_disabled(
        self,
    ):
        events = []

        def remember(ack):
            self.assertEqual(ack["dealReference"], "ref")
            events.append("saved")

        def confirm(*args, **kwargs):
            self.assertEqual(events, ["saved"])
            events.append("polled")
            self.assertEqual(kwargs["attempts"], 1)
            return {"dealReference": "ref"}

        with (
            patch.object(
                svc.requests,
                "post",
                return_value=_FakeResponse({"dealReference": "ref"}),
            ),
            patch.object(svc, "resolve_confirm", side_effect=confirm),
            patch.object(svc, "resolve_open_deal_id_from_positions") as guess,
        ):
            svc.submit_open_order(
                "https://demo-api-capital.backend-capital.com",
                {"size": 1},
                headers={"X-CAP-ACCOUNT-ID": "test"},
                on_ack=remember,
                confirm_attempts=1,
                recover_from_positions=False,
            )
        self.assertEqual(events, ["saved", "polled"])
        guess.assert_not_called()

    def test_resolve_confirm_preserves_rejection_reason(self) -> None:
        with (
            patch.object(
                svc.requests,
                "get",
                return_value=_FakeResponse(
                    {
                        "dealStatus": "REJECTED",
                        "reason": "INSUFFICIENT_FUNDS",
                    }
                ),
            ),
            patch.object(svc.time, "sleep", return_value=None),
        ):
            out = svc.resolve_confirm(
                "https://demo-api-capital.backend-capital.com",
                {"X-CAP-ACCOUNT-ID": "acct"},
                {"dealReference": "abc"},
            )

        self.assertEqual(out.get("confirm_status"), "REJECTED")
        self.assertEqual(out.get("reason"), "INSUFFICIENT_FUNDS")

    def test_resolve_confirm_polls_past_accepted_without_deal_id(self) -> None:
        responses = [
            _FakeResponse({"dealStatus": "ACCEPTED"}),
            _FakeResponse({"dealStatus": "ACCEPTED"}),
            _FakeResponse(
                {"dealStatus": "ACCEPTED", "affectedDeals": [{"dealId": "LIVE-123"}]}
            ),
        ]

        def _fake_get(*args, **kwargs):
            return responses.pop(0)

        with (
            patch.object(svc.requests, "get", side_effect=_fake_get),
            patch.object(svc.time, "sleep", return_value=None),
        ):
            out = svc.resolve_confirm(
                "https://demo-api-capital.backend-capital.com",
                {"X-CAP-ACCOUNT-ID": "acct"},
                {"dealReference": "abc"},
            )

        self.assertEqual(out.get("confirm_status"), "ACCEPTED")
        self.assertEqual(out.get("dealId"), "LIVE-123")

    def test_submit_open_order_recovers_missing_deal_id_from_positions(self) -> None:
        order = {
            "epic": "DOGEUSD",
            "direction": "SELL",
            "size": 9498.0,
            "guaranteedStop": True,
            "stopLevel": 0.09660068711428571,
        }
        pos_payload = {
            "positions": [
                {
                    "position": {
                        "dealId": "LIVE-456",
                        "direction": "SELL",
                        "size": 9498.0,
                        "guaranteedStop": True,
                        "stopLevel": 0.0966007,
                        "createdDateUTC": "2026-03-24T14:09:04.396",
                    },
                    "market": {"epic": "DOGEUSD"},
                }
            ]
        }

        with (
            patch.object(
                svc.requests,
                "post",
                return_value=_FakeResponse({"dealReference": "abc"}),
            ),
            patch.object(svc.requests, "get", return_value=_FakeResponse(pos_payload)),
            patch.object(
                svc,
                "resolve_confirm",
                return_value={"dealReference": "abc", "confirm_status": "ACCEPTED"},
            ),
            patch.object(svc.time, "sleep", return_value=None),
        ):
            ok, ack, err, _ = svc.submit_open_order(
                "https://demo-api-capital.backend-capital.com",
                order,
                headers={
                    "X-CAP-ACCOUNT-ID": "acct",
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )

        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertEqual(ack.get("dealId"), "LIVE-456")
        self.assertEqual(ack.get("confirm_status"), "ACCEPTED")

    def test_submit_open_order_fails_terminal_rejected_confirmations(self) -> None:
        order = {
            "epic": "USDJPY",
            "direction": "BUY",
            "size": 10.0,
        }
        headers = {
            "X-CAP-ACCOUNT-ID": "acct",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

        for status in ("REJECTED", "FAILED", "ERROR"):
            with (
                self.subTest(status=status),
                patch.object(
                    svc.requests,
                    "post",
                    return_value=_FakeResponse({"dealReference": "abc"}),
                ),
                patch.object(
                    svc,
                    "resolve_confirm",
                    return_value={
                        "dealReference": "abc",
                        "dealId": "MUST-NOT-BE-PERSISTED",
                        "confirm_status": status,
                        "reason": "INSUFFICIENT_FUNDS",
                    },
                ),
                patch.object(
                    svc,
                    "resolve_open_deal_id_from_positions",
                ) as recover,
            ):
                ok, ack, err, _ = svc.submit_open_order(
                    "https://demo-api-capital.backend-capital.com",
                    order,
                    headers=headers,
                )

            self.assertFalse(ok)
            self.assertEqual(ack.get("confirm_status"), status)
            self.assertEqual(
                err,
                f"open_confirm_{status.lower()}: INSUFFICIENT_FUNDS",
            )
            recover.assert_not_called()


if __name__ == "__main__":
    unittest.main()
