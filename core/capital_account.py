"""Read and validate current broker funds without using persisted balances."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

import requests
from django.core.management.base import CommandError


class AccountDataError(RuntimeError):
    def __init__(self, reason: str, *, retryable: bool = True):
        self.reason = reason
        self.retryable = retryable
        super().__init__(reason)


class ExecutionDeferred(CommandError):
    """An execution was deferred before any order was submitted."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(f"Execution deferred: {reason}")


@dataclass(frozen=True)
class AccountFunds:
    account_id: str
    currency: str
    equity: float
    cash_balance: float
    timezone_offset_hours: float | None = None


def session_offset_hours(value: Any) -> float | None:
    """Capital snapshot clocks use the authenticated session's UTC offset."""
    if isinstance(value, bool):
        return None
    try:
        hours = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if -12 <= hours <= 14 and (hours * 4).is_integer():
        return hours
    return None


def _number(value: Any) -> float:
    if isinstance(value, dict):
        value = value.get("value")
    if isinstance(value, bool) or value is None:
        raise AccountDataError("account_balance_invalid")
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AccountDataError("account_balance_invalid") from exc
    if not math.isfinite(result):
        raise AccountDataError("account_balance_invalid")
    return result


def _first_number(values: dict, keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key in values:
            return _number(values[key])
    return None


def fetch_account_funds(
    api_base: str,
    headers: dict[str, str],
    *,
    require_positive: bool = False,
    attempts: int = 3,
    timeout: float = 5.0,
) -> AccountFunds:
    """Select the session's account and retry suspicious or unavailable data.

    Normal reads need only session + accounts. The positions endpoint is used
    only when a zero equity reading conflicts with positive settled cash.
    Never substitute the deposit or a saved snapshot for current funds.
    """
    base = str(api_base).rstrip("/")
    attempts = max(1, min(int(attempts), 3))
    deadline = time.monotonic() + 15.0
    last_error = AccountDataError("account_data_unavailable")

    def get_json(endpoint: str) -> dict:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AccountDataError("account_read_deadline_exceeded")
        try:
            response = requests.get(
                f"{base}/api/v1/{endpoint}",
                headers=headers,
                timeout=min(float(timeout), remaining),
            )
            if not response.ok:
                raise AccountDataError(
                    f"account_{endpoint}_http_{response.status_code}"
                )
            payload = response.json()
        except AccountDataError:
            raise
        except (requests.RequestException, ValueError, TypeError) as exc:
            raise AccountDataError(f"account_{endpoint}_unavailable") from exc
        if not isinstance(payload, dict):
            raise AccountDataError(f"account_{endpoint}_invalid")
        return payload

    for attempt in range(attempts):
        try:
            session = get_json("session")
            account_id = session.get("accountId") or session.get("currentAccountId")
            if not isinstance(account_id, str) or not account_id:
                raise AccountDataError("account_session_id_missing")
            requested_id = headers.get("X-CAP-ACCOUNT-ID")
            if requested_id and requested_id != account_id:
                raise AccountDataError("account_session_mismatch")
            accounts = get_json("accounts").get("accounts")
            if not isinstance(accounts, list):
                raise AccountDataError("account_list_invalid")
            matches = [
                a
                for a in accounts
                if isinstance(a, dict) and a.get("accountId") == account_id
            ]
            if len(matches) != 1:
                raise AccountDataError("account_session_not_found")
            account = matches[0]
            if str(account.get("status") or "ENABLED").upper() != "ENABLED":
                raise AccountDataError("account_disabled", retryable=False)
            currency = account.get("currency") or account.get("currencyCode")
            if not isinstance(currency, str) or not currency.strip():
                raise AccountDataError("account_currency_missing")
            currency = currency.strip().upper()
            if len(currency) != 3 or not currency.isascii() or not currency.isalpha():
                raise AccountDataError("account_currency_invalid")
            session_currency = session.get("currency")
            if session_currency and str(session_currency).strip().upper() != currency:
                raise AccountDataError("account_currency_mismatch")

            balance = account.get("balance")
            fields = balance if isinstance(balance, dict) else account
            equity = (
                _first_number(fields, ("balance", "equity", "cash"))
                if isinstance(balance, dict)
                else (_number(balance) if balance is not None else None)
            )
            if equity is None:
                equity = _first_number(account, ("equity", "cash"))
            if equity is None:
                raise AccountDataError("account_equity_missing")
            available = _first_number(fields, ("available", "availableToDeal"))
            if available is None:
                available = _first_number(account, ("available", "availableToDeal"))
            if require_positive and available is None:
                raise AccountDataError("account_available_missing")
            cash = equity if available is None else available
            if equity >= 0.0 and cash > equity + 0.02:
                raise AccountDataError("account_available_exceeds_equity")
            deposit = _first_number(fields, ("deposit",))
            pnl = _first_number(fields, ("profitLoss",))
            if (
                deposit is not None
                and pnl is not None
                and not math.isclose(equity, deposit + pnl, rel_tol=1e-7, abs_tol=0.02)
            ):
                raise AccountDataError("account_balance_components_disagree")
            if equity <= 0.0 and deposit is not None and deposit > 0.0:
                positions = get_json("positions").get("positions")
                if not isinstance(positions, list):
                    raise AccountDataError("account_positions_invalid")
                if not positions:
                    raise AccountDataError("account_zero_equity_with_cash_no_positions")
            if require_positive and (equity <= 0.0 or cash <= 0.0):
                raise AccountDataError("account_no_available_funds", retryable=False)
            headers["X-CAP-ACCOUNT-ID"] = account_id
            return AccountFunds(
                account_id,
                currency,
                equity,
                cash,
                session_offset_hours(session.get("timezoneOffset")),
            )
        except AccountDataError as exc:
            last_error = exc
            if not exc.retryable or time.monotonic() >= deadline:
                break
            if attempt + 1 < attempts:
                time.sleep(
                    min(0.25 * (2**attempt), max(0.0, deadline - time.monotonic()))
                )
    raise last_error
