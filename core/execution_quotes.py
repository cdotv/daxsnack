"""Execution quotes, never candle closes or cached market metadata.

The markets endpoint can return flat markets or nested marketDetails with
account-local timestamps. A new HTTP response does not make an old price fresh.
Both its broker timestamp and local receipt age must be valid.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta, timezone

import requests

from core.capital_account import ExecutionDeferred, session_offset_hours

MAX_QUOTE_AGE_SECONDS = 2.0
MAX_FUTURE_SKEW_SECONDS = 1.0


def quote_timestamp(value):
    if isinstance(value, bool) or value is None:
        raise ValueError("missing quote timestamp")
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 10_000_000_000:
            timestamp /= 1000.0
    else:
        raw = str(value).replace("Z", "+00:00")
        if len(raw) < 16 or raw[10] not in ("T", " "):
            raise ValueError("missing quote date or time")
        parsed = datetime.fromisoformat(raw)
        timestamp = parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).timestamp()
    if not math.isfinite(timestamp) or timestamp <= 0:
        raise ValueError("invalid quote timestamp")
    return timestamp


def validate_quote(quote, side):
    """Validate again just before POST, including time spent in other guards."""
    try:
        if side not in {"long", "short"}:
            raise ValueError("side")
        if isinstance(quote["bid"], bool) or isinstance(quote["ofr"], bool):
            raise ValueError("prices")
        bid, ask = float(quote["bid"]), float(quote["ofr"])
        if not (math.isfinite(bid) and math.isfinite(ask) and 0 < bid <= ask):
            raise ValueError("prices")
        received = float(quote["received_at_monotonic"])
        timestamp = quote_timestamp(quote["timestamp"])
        if not math.isfinite(received):
            raise ValueError("receipt")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ExecutionDeferred("pre_exec_invalid_current_quote") from exc
    age = time.time() - timestamp
    local_age = time.monotonic() - received
    if age < -MAX_FUTURE_SKEW_SECONDS or local_age < 0:
        raise ExecutionDeferred("pre_exec_invalid_quote_timestamp")
    if max(age, local_age) > MAX_QUOTE_AGE_SECONDS:
        raise ExecutionDeferred("pre_exec_stale_current_quote")
    return {
        **quote,
        "bid": bid,
        "ofr": ask,
        "price": ask if side == "long" else bid,
        "age_seconds": max(0.0, age, local_age),
    }


def _market_for_epic(payload, epic):
    if not isinstance(payload, dict):
        raise ExecutionDeferred("pre_exec_quote_invalid_response")
    nested = "marketDetails" in payload
    rows = payload.get("marketDetails" if nested else "markets")
    if not isinstance(rows, list) or (nested and "markets" in payload):
        raise ExecutionDeferred("pre_exec_quote_invalid_response")
    matches = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        instrument = row.get("instrument") if nested else row
        if isinstance(instrument, dict) and instrument.get("epic") == epic:
            matches.append(row.get("snapshot") if nested else row)
    if len(matches) != 1:
        raise ExecutionDeferred("pre_exec_quote_epic_not_unique")
    market = matches[0]
    if not isinstance(market, dict) or market.get("epic", epic) != epic:
        raise ExecutionDeferred("pre_exec_quote_invalid_snapshot")
    if str(market.get("marketStatus") or "").upper() != "TRADEABLE":
        raise ExecutionDeferred("pre_exec_market_not_tradeable")
    delay = market.get("delayTime")
    if isinstance(delay, bool) or float(delay) != 0:
        raise ExecutionDeferred("pre_exec_delayed_market_quote")
    return market


def _snapshot_time(market, offset):
    if "updateTimeUTC" in market:
        return quote_timestamp(market["updateTimeUTC"])
    raw = str(market.get("updateTime") or "")
    if len(raw) < 16 or raw[10] not in ("T", " "):
        raise ExecutionDeferred("pre_exec_quote_missing_timestamp")
    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        hours = session_offset_hours(offset)
        if hours is None:
            return None
        parsed = parsed.replace(tzinfo=timezone(timedelta(hours=hours)))
    return parsed.timestamp()


def fetch_execution_quote(
    base_url, headers, epic, side, *, timezone_offset_hours=None, timeout=2.0
):
    def read_market(params):
        response = requests.get(
            f"{base_url.rstrip('/')}/api/v1/markets",
            headers=headers,
            params=params,
            timeout=timeout,
        )
        received = time.monotonic()
        if not response.ok:
            raise ExecutionDeferred(f"pre_exec_quote_http_{response.status_code}")
        return _market_for_epic(response.json(), epic), received

    try:
        market, received = read_market({"epics": epic})
        timestamp = _snapshot_time(market, timezone_offset_hours)
        if timestamp is None:
            # No trustworthy session offset. Search can supply an explicit UTC
            # tick for some epics. Never combine prices and times across reads.
            market, received = read_market({"searchTerm": epic})
            timestamp = _snapshot_time(market, None)
            if timestamp is None:
                raise ExecutionDeferred("pre_exec_quote_timezone_missing")
        return validate_quote(
            {
                "bid": market["bid"],
                "ofr": market["offer"],
                "timestamp": timestamp,
                "received_at_monotonic": received,
                "source": "rest",
                "base_url": base_url.rstrip("/"),
                "epic": epic,
            },
            side,
        )
    except ExecutionDeferred:
        raise
    except requests.RequestException as exc:
        raise ExecutionDeferred("pre_exec_quote_unavailable") from exc
    except (KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
        raise ExecutionDeferred("pre_exec_quote_invalid_response") from exc
