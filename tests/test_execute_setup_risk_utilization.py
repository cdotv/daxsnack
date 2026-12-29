import io
import json
import os
import tempfile
import time
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch
from django.test import override_settings

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from core.management.commands import execute_setup as execution  # noqa: E402
from core.capital_account import AccountFunds, AccountDataError  # noqa: E402


class _FakeResponse:
    def __init__(self, payload, *, ok=True, status_code=200):
        self._payload = payload
        self.ok = ok
        self.status_code = status_code
        self.text = str(payload)

    def json(self):
        return self._payload


class TestExecuteSetupRiskUtilization(unittest.TestCase):
    def _setup_payload(self):
        return {
            "best": {
                "instrument": {
                    "epic": "USDJPY",
                    "name": "USD/JPY",
                },
                "side": "long",
                "entry": 100.0,
                "stop": 99.0,
                "strategy": "Volume Second Entry",
                "raw": {"risk_pct": 0.01},
            }
        }

    def _run_demo(
        self,
        *,
        margin_per_unit,
        submit_results=None,
        live_enabled=False,
        account_responses=None,
        execution_retry=None,
        pre_submit_guard=None,
    ):
        responses = list(
            submit_results
            or [(True, {"dealId": "DEMO-1", "confirm_status": "ACCEPTED"}, "", None)]
        )
        submitted_sizes = []
        account_responses = list(account_responses or [])

        def _post(_base_url, order, **_kwargs):
            submitted_sizes.append(float(order["size"]))
            if responses:
                return responses.pop(0)
            return False, {}, "unexpected extra submission", None

        post = Mock(side_effect=_post)

        def _submit(_base_url, order, **kwargs):
            kwargs["before_submit"](order)
            return post(_base_url, order, **kwargs)

        def _get(url, **_kwargs):
            if str(url).endswith("/api/v1/session"):
                return _FakeResponse({"accountId": "demo-account", "currency": "EUR"})
            if str(url).endswith("/api/v1/accounts"):
                if account_responses:
                    return (
                        account_responses.pop(0)
                        if len(account_responses) > 1
                        else account_responses[0]
                    )
                return _FakeResponse(
                    {
                        "accounts": [
                            {
                                "accountId": "demo-account",
                                "balance": {"balance": 10000.0, "available": 10000.0},
                                "currency": "EUR",
                            }
                        ]
                    }
                )
            if "/api/v1/markets/" in str(url):
                return _FakeResponse({"instrument": {"guaranteedStopAllowed": False}})
            if str(url).endswith("/api/v1/positions"):
                return _FakeResponse({"positions": []})
            raise AssertionError(f"Unexpected GET in sizing test: {url}")

        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".json",
            delete=False,
            encoding="utf-8",
        ) as setup_file:
            payload = self._setup_payload()
            if execution_retry:
                payload["best"]["execution_retry"] = execution_retry
            json.dump(payload, setup_file)
            setup_path = setup_file.name

        stdout = io.StringIO()
        stderr = io.StringIO()
        command = execution.Command(stdout=stdout, stderr=stderr)
        command.pre_submit_guard = pre_submit_guard
        deferred_reason = None
        try:
            with ExitStack() as stack:
                base_dir = stack.enter_context(tempfile.TemporaryDirectory())
                stack.enter_context(override_settings(BASE_DIR=base_dir))
                stack.enter_context(
                    patch.object(
                        execution,
                        "get_token_headers_with_retry",
                        return_value={"CST": "test", "X-SECURITY-TOKEN": "test"},
                    )
                )
                stack.enter_context(
                    patch.object(
                        execution, "_resolve_min_risk_utilization", return_value=0.50
                    )
                )
                stack.enter_context(
                    patch.object(execution, "_count_open_trades", return_value=0)
                )
                stack.enter_context(
                    patch.object(execution.requests, "get", side_effect=_get)
                )
                stack.enter_context(patch("core.capital_account.time.sleep"))
                stack.enter_context(
                    patch.object(execution, "_get_size_rules", return_value=(0.1, 0.1))
                )
                stack.enter_context(
                    patch.object(
                        execution,
                        "_get_market_meta",
                        return_value={
                            "instrument": {
                                "currencyCode": "EUR",
                                "lotSize": 1.0,
                            }
                        },
                    )
                )
                stack.enter_context(
                    patch.object(execution, "_fx_rate", return_value=1.0)
                )
                stack.enter_context(
                    patch.object(
                        execution,
                        "_estimate_margin_required",
                        side_effect=lambda _epic, _headers, size, _entry, **_kwargs: (
                            float(size) * float(margin_per_unit)
                        ),
                    )
                )
                stack.enter_context(
                    patch.object(execution, "submit_open_order", side_effect=_submit)
                )
                submit_mock = post
                email_mock = stack.enter_context(
                    patch.object(execution, "_send_owner_email")
                )
                exclude_mock = stack.enter_context(
                    patch.object(execution, "_exclude_from_day_setups")
                )
                fallback_mock = stack.enter_context(
                    patch.object(execution, "_mark_setup_as_fallback_if_only")
                )
                stack.enter_context(
                    patch.object(
                        execution,
                        "get_trade_write_targets",
                        return_value=([{"name": "live"}] if live_enabled else []),
                    )
                )
                stack.enter_context(
                    patch.object(
                        execution,
                        "live_new_trades_enabled",
                        return_value=live_enabled,
                    )
                )
                snapshot_mock = stack.enter_context(
                    patch.object(execution.Command, "_update_account_snapshot")
                )
                persist_mock = stack.enter_context(
                    patch.object(execution.Command, "_persist_open_trade")
                )
                stack.enter_context(
                    patch.object(execution.Command, "_mirror_demo_record")
                )
                mirror_mock = stack.enter_context(
                    patch.object(
                        execution.Command,
                        "_submit_live_mirror_open",
                        return_value={"ok": False, "error": "test-live-skip"},
                    )
                )
                stack.enter_context(
                    patch.object(execution.Command, "_notify_live_mirror_failure")
                )

                try:
                    command.handle(
                        setup_path=setup_path,
                        risk_pct=None,
                        market=True,
                        dry_run=False,
                        debug=False,
                    )
                except execution.ExecutionDeferred as exc:
                    deferred_reason = exc.reason
        finally:
            os.unlink(setup_path)

        return {
            "submit": submit_mock,
            "submitted_sizes": submitted_sizes,
            "email": email_mock,
            "exclude": exclude_mock,
            "fallback": fallback_mock,
            "snapshot": snapshot_mock,
            "persist": persist_mock,
            "mirror": mirror_mock,
            "stdout": stdout.getvalue(),
            "stderr": stderr.getvalue(),
            "deferred_reason": deferred_reason,
        }

    def _zero_account(self, *, suspicious=True):
        return _FakeResponse(
            {
                "accounts": [
                    {
                        "accountId": "demo-account",
                        "currency": "EUR",
                        "balance": {
                            "balance": 0.0,
                            "available": 0.0,
                            "deposit": 10000.0 if suspicious else 0.0,
                            "profitLoss": -10000.0 if suspicious else 0.0,
                        },
                    }
                ]
            }
        )

    def test_reported_zero_balance_defers_without_an_order_or_consuming_setup(self):
        result = self._run_demo(
            margin_per_unit=1.0, account_responses=[self._zero_account()]
        )
        self.assertEqual(
            result["deferred_reason"], "account_zero_equity_with_cash_no_positions"
        )
        result["submit"].assert_not_called()
        result["persist"].assert_not_called()
        result["exclude"].assert_not_called()
        result["fallback"].assert_not_called()
        result["email"].assert_called_once()
        self.assertIn("broker account data", result["email"].call_args.args[1])
        self.assertNotIn("computed size", result["stdout"])

    def test_temporary_zero_recovers_and_submits_only_once(self):
        recovered = _FakeResponse(
            {
                "accounts": [
                    {
                        "accountId": "demo-account",
                        "currency": "EUR",
                        "balance": {"balance": 10000.0, "available": 10000.0},
                    }
                ]
            }
        )
        result = self._run_demo(
            margin_per_unit=1.0, account_responses=[self._zero_account(), recovered]
        )
        self.assertIsNone(result["deferred_reason"])
        self.assertEqual(result["submitted_sizes"], [100.0])
        result["persist"].assert_called_once()
        result["email"].assert_not_called()

    def test_confirmed_no_funds_is_reported_accurately(self):
        result = self._run_demo(
            margin_per_unit=1.0,
            account_responses=[self._zero_account(suspicious=False)],
        )
        self.assertIsNone(result["deferred_reason"])
        result["submit"].assert_not_called()
        self.assertEqual(
            result["email"].call_args.args[0], "Trade skipped: account funds"
        )
        self.assertNotIn("computed size", result["stdout"])

    def test_deferred_retries_do_not_send_repeated_owner_emails(self):
        result = self._run_demo(
            margin_per_unit=1.0,
            account_responses=[self._zero_account()],
            execution_retry={
                "attempts": 1,
                "reason": "account_zero_equity_with_cash_no_positions",
            },
        )
        self.assertIsNotNone(result["deferred_reason"])
        result["email"].assert_not_called()

    def test_final_precheck_refusal_happens_before_any_order_submission(self):
        def refuse(*_args):
            raise execution.ExecutionDeferred("pre_exec_watch_inactive")

        result = self._run_demo(margin_per_unit=1.0, pre_submit_guard=refuse)
        self.assertEqual(result["deferred_reason"], "pre_exec_watch_inactive")
        result["submit"].assert_not_called()

    def test_failed_api_read_does_not_use_a_saved_positive_balance(self):
        with tempfile.TemporaryDirectory() as directory:
            os.makedirs(os.path.join(directory, "data"))
            with open(
                os.path.join(directory, "data", "account_snapshot.json"),
                "w",
                encoding="utf-8",
            ) as output:
                json.dump({"equity": 100000.0}, output)
            with patch.object(execution.settings, "BASE_DIR", directory):
                result = self._run_demo(
                    margin_per_unit=1.0,
                    account_responses=[_FakeResponse({}, ok=False, status_code=503)],
                )
        result["submit"].assert_not_called()
        self.assertIsNotNone(result["deferred_reason"])

    def test_first_account_error_after_a_quote_hold_still_notifies_owner(self):
        result = self._run_demo(
            margin_per_unit=1.0,
            account_responses=[self._zero_account()],
            execution_retry={"attempts": 1, "reason": "pre_exec_stale_current_quote"},
        )
        result["email"].assert_called_once()

    def test_policy_rejects_36_8_percent_and_accepts_boundary(self):
        self.assertAlmostEqual(execution._risk_utilization(0.00368, 0.01), 0.368)
        self.assertFalse(execution._risk_utilization_is_sufficient(0.00368, 0.01, 0.50))
        self.assertTrue(execution._risk_utilization_is_sufficient(0.005, 0.01, 0.50))
        self.assertTrue(execution._risk_utilization_is_sufficient(0.01, 0.01, 0.50))
        self.assertFalse(execution._risk_utilization_is_sufficient(None, 0.01, 0.50))
        self.assertFalse(execution._risk_utilization_is_sufficient(0.005, 0.0, 0.50))
        self.assertAlmostEqual(
            execution._risk_retry_targets(0.008, 0.01, 0.50)[0],
            0.005,
        )

    def test_demo_skips_usdjpy_like_36_8_percent_utilization(self):
        result = self._run_demo(margin_per_unit=2000.0 / 36.81)

        result["submit"].assert_not_called()
        result["persist"].assert_not_called()
        result["snapshot"].assert_not_called()
        result["exclude"].assert_called_once()
        result["fallback"].assert_called_once()
        self.assertIn("36.8% of the 1.000% target", result["stdout"])
        self.assertIn("below the required 50.0%", result["stdout"])

    def test_demo_accepts_exact_50_percent_boundary_and_preserves_live_target(self):
        result = self._run_demo(margin_per_unit=40.0, live_enabled=True)

        self.assertEqual(result["submitted_sizes"], [50.0])
        result["persist"].assert_called_once()
        self.assertAlmostEqual(result["persist"].call_args.args[3], 0.005)
        result["mirror"].assert_called_once()
        self.assertAlmostEqual(
            result["mirror"].call_args.kwargs["risk_target_pct"],
            0.01,
        )
        self.assertAlmostEqual(
            result["mirror"].call_args.kwargs["min_risk_utilization"],
            0.50,
        )

    def test_demo_accepts_full_target_risk(self):
        result = self._run_demo(margin_per_unit=10.0)

        self.assertEqual(result["submitted_sizes"], [100.0])
        result["persist"].assert_called_once()
        self.assertAlmostEqual(result["persist"].call_args.args[3], 0.01)

    def test_demo_retry_allows_50_percent_but_not_25_percent(self):
        rejected = (False, {}, "insufficient funds", None)
        result = self._run_demo(
            margin_per_unit=10.0,
            submit_results=[rejected, rejected],
        )

        self.assertEqual(result["submitted_sizes"], [100.0, 50.0])
        result["persist"].assert_not_called()
        result["exclude"].assert_called_once()
        self.assertIn(
            "risk_utilization_below_min_after_retry",
            result["stderr"],
        )

    def test_demo_retry_from_80_percent_explicitly_tries_50_percent_floor(self):
        rejected = (False, {}, "insufficient funds", None)
        result = self._run_demo(
            margin_per_unit=2000.0 / 80.01,
            submit_results=[rejected, rejected],
        )

        self.assertEqual(result["submitted_sizes"], [80.0, 50.0])
        result["persist"].assert_not_called()
        result["exclude"].assert_called_once()

    def test_ambiguous_order_failures_are_never_resubmitted(self):
        for error, ack in (
            ("open_error: response lost", {}),
            ("open_http_502: upstream failure", {}),
            ("confirmation unavailable", {"dealReference": "possibly-open"}),
            ("unclassified failure", {}),
        ):
            with self.subTest(error=error):
                result = self._run_demo(
                    margin_per_unit=1.0, submit_results=[(False, ack, error, None)]
                )
                self.assertEqual(result["submitted_sizes"], [100.0])
                result["persist"].assert_not_called()

    def test_a_timeout_after_an_explicit_rejection_stops_further_retries(self):
        result = self._run_demo(
            margin_per_unit=1.0,
            submit_results=[
                (False, {}, "open_http_400: insufficient funds", None),
                (False, {}, "open_error: response lost", None),
            ],
        )
        self.assertEqual(result["submitted_sizes"], [100.0, 50.0])
        result["persist"].assert_not_called()

    def test_resize_retry_requires_an_explicit_rejection_for_both_accounts(self):
        for error, ack, expected in (
            ("open_http_400: insufficient funds", {}, True),
            (
                "open_confirm_rejected: INSUFFICIENT_FUNDS",
                {"confirm_status": "REJECTED"},
                True,
            ),
            ("open_error: insufficient funds", {}, False),
            ("open_http_503: insufficient funds", {}, False),
            ("unknown", {"dealReference": "possibly-open"}, False),
        ):
            with self.subTest(error=error):
                self.assertEqual(execution._resize_retry_allowed(error, ack), expected)

    def _run_live(self, *, submit_results=None, funds_error=None, guard=None):
        command = execution.Command(stdout=io.StringIO(), stderr=io.StringIO())
        command.pre_submit_guard = guard
        command.execution_quote_provider = lambda base, headers, epic, side, **kwargs: {
            "bid": 100.0,
            "ofr": 100.0,
            "timestamp": time.time(),
            "received_at_monotonic": time.monotonic(),
            "source": "rest",
            "base_url": base,
            "epic": epic,
        }
        submit = Mock(
            side_effect=submit_results or [(True, {"dealId": "LIVE-1"}, "", None)]
        )

        def _submit(base, order, **kwargs):
            kwargs["before_submit"](order)
            return submit(base, order, **kwargs)

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    execution,
                    "get_token_headers_with_retry_for_base",
                    return_value={"CST": "test"},
                )
            )
            stack.enter_context(
                patch.object(
                    execution,
                    "fetch_account_funds",
                    side_effect=funds_error,
                    return_value=AccountFunds("live", "EUR", 10000.0, 10000.0),
                )
            )
            stack.enter_context(
                patch.object(execution, "_get_size_rules", return_value=(0.1, 0.1))
            )
            stack.enter_context(
                patch.object(
                    execution,
                    "_get_market_meta",
                    return_value={
                        "instrument": {
                            "epic": "USDJPY",
                            "currencyCode": "EUR",
                            "lotSize": 1.0,
                        }
                    },
                )
            )
            stack.enter_context(patch.object(execution, "_fx_rate", return_value=1.0))
            stack.enter_context(
                patch.object(
                    execution,
                    "_estimate_margin_required",
                    side_effect=lambda _epic, _headers, size, *_args, **_kwargs: size,
                )
            )
            stack.enter_context(
                patch.object(execution, "submit_open_order", side_effect=_submit)
            )
            result = command._submit_live_mirror_open(
                best=self._setup_payload()["best"],
                direction="BUY",
                market=True,
                entry=100.0,
                stop=99.0,
                broker_stop=99.0,
                strat="Volume Second Entry",
                risk_target_pct=0.01,
                min_risk_utilization=0.5,
                use_gslo=False,
                debug=False,
            )
        return result, submit

    def test_live_account_data_error_prevents_a_mirror_order(self):
        result, submit = self._run_live(
            funds_error=AccountDataError("account_zero_equity_with_cash_no_positions")
        )
        submit.assert_not_called()
        self.assertEqual(
            result["error"], "live_account_zero_equity_with_cash_no_positions"
        )

    def test_live_ambiguous_response_is_not_resubmitted(self):
        result, submit = self._run_live(
            submit_results=[(False, {}, "open_error: response lost", None)]
        )
        submit.assert_called_once()
        self.assertFalse(result["ok"])

    def test_live_expiry_does_not_raise_a_retry_of_the_existing_demo_leg(self):
        def refuse(*_args):
            raise execution.ExecutionDeferred("pre_exec_watch_inactive")

        result, submit = self._run_live(guard=refuse)
        submit.assert_not_called()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "live_pre_exec_watch_inactive")

    def test_unexpected_live_guard_error_does_not_escape_after_demo_execution(self):
        def fail(*_args):
            raise RuntimeError("guard failed")

        result, submit = self._run_live(guard=fail)
        submit.assert_not_called()
        self.assertEqual(result["error"], "live_pre_submit_failed_RuntimeError")

    def test_demo_persists_the_risk_of_the_final_smaller_order(self):
        def resize(order, *_context):
            order["size"] = 60.0
            return {"price": 100.0, "per_unit_account": 1.0, "risk_pct": 0.006}

        result = self._run_demo(margin_per_unit=1.0, pre_submit_guard=resize)
        self.assertEqual(result["submitted_sizes"], [60.0])
        self.assertAlmostEqual(result["persist"].call_args.args[3], 0.006)

    def test_live_mirror_skips_usdjpy_like_36_8_percent_utilization(self):
        command = execution.Command(stdout=io.StringIO(), stderr=io.StringIO())

        def _get(url, **_kwargs):
            if str(url).endswith("/api/v1/session"):
                return _FakeResponse({"accountId": "live-account", "currency": "EUR"})
            if str(url).endswith("/api/v1/accounts"):
                return _FakeResponse(
                    {
                        "accounts": [
                            {
                                "accountId": "live-account",
                                "balance": {"balance": 10000.0, "available": 10000.0},
                                "currency": "EUR",
                            }
                        ]
                    }
                )
            raise AssertionError(f"Unexpected GET in live sizing test: {url}")

        with ExitStack() as stack:
            stack.enter_context(
                patch.object(
                    execution,
                    "get_token_headers_with_retry_for_base",
                    return_value={"CST": "test", "X-SECURITY-TOKEN": "test"},
                )
            )
            stack.enter_context(
                patch.object(execution.requests, "get", side_effect=_get)
            )
            stack.enter_context(
                patch.object(execution, "_get_size_rules", return_value=(0.1, 0.1))
            )
            stack.enter_context(
                patch.object(
                    execution,
                    "_get_market_meta",
                    return_value={
                        "instrument": {
                            "epic": "USDJPY",
                            "currencyCode": "EUR",
                            "lotSize": 1.0,
                        }
                    },
                )
            )
            stack.enter_context(patch.object(execution, "_fx_rate", return_value=1.0))
            stack.enter_context(
                patch.object(
                    execution,
                    "_estimate_margin_required",
                    side_effect=lambda _epic, _headers, size, _entry, **_kwargs: (
                        float(size) * (2000.0 / 36.81)
                    ),
                )
            )
            submit_mock = stack.enter_context(
                patch.object(execution, "submit_open_order")
            )

            result = command._submit_live_mirror_open(
                best=self._setup_payload()["best"],
                direction="BUY",
                market=True,
                entry=100.0,
                stop=99.0,
                broker_stop=99.0,
                strat="Volume Second Entry",
                risk_target_pct=0.01,
                min_risk_utilization=0.50,
                use_gslo=False,
                debug=False,
            )

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "live_risk_utilization_below_min")
        self.assertAlmostEqual(result["risk_actual_pct"], 0.00368)
        self.assertAlmostEqual(result["risk_utilization"], 0.368)
        submit_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
