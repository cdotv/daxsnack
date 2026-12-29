import os
import json
from typing import Optional, Dict, Any, Tuple
import time
import math
from contextlib import ExitStack, contextmanager
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from core.broker_url import broker_url
import requests

from core.capital_auth import (
    get_token_headers,
    get_token_headers_with_retry,
    get_token_headers_with_retry_for_base,
    get_trade_write_targets,
    live_new_trades_enabled,
    LIVE_CAPITAL_BASE,
    CAPITAL_BASE,
)
from core.broker_trade_service import submit_open_order, resolve_confirm
from core.execution_quotes import fetch_execution_quote, validate_quote
from core.live_mirror_state import (
    MirrorStore,
    UNCERTAIN_STATES,
    TERMINAL_STATES,
    MIRROR_RETRY_SECONDS,
    MIRROR_RECONCILE_SECONDS,
    atomic_json,
    check_entry_intent,
    live_metadata,
    retryable_preflight,
)
from core.capital_account import (
    AccountDataError,
    ExecutionDeferred,
    fetch_account_funds,
)
from core.management.commands.setup_of_the_day import fetch_last_n_day_candles
from core.management.commands.setup_of_the_day import _load_candles_cache  # type: ignore
from core.management.commands.setup_of_the_day import _maybe_merge_partial_today  # type: ignore
from core.management.commands.setup_of_the_day import _persist_gslo_min_stop_pct  # type: ignore
from core.management.commands.setup_of_the_day import _get_gslo_min_stop_pct  # type: ignore

CRYPTO_EPICS = {
    "BTCUSD",
    "BTCGBP",
    "BTCEUR",
    "ETHUSD",
    "ETHGBP",
    "ETHEUR",
    "UNIUSD",
    "DOGEUSD",
    "DOTUSD",
    "SOLUSD",
    "XRPUSD",
}

GSLO_STRATEGY_BUFFER_PCT = 0.10
DEFAULT_MIN_RISK_UTILIZATION = 0.50
RISK_UTILIZATION_EPSILON = 1e-9
RISK_RETRY_FACTORS = (0.5, 0.25, 0.1, 0.05, 0.01)


def _resize_retry_allowed(error: str, ack: Dict[str, Any]) -> bool:
    """A timeout/5xx or unresolved acknowledgement may conceal an open order."""
    message = str(error or "").strip().lower()
    status = str((ack or {}).get("confirm_status") or "").upper()
    if message.startswith("open_error"):
        return False
    if message.startswith("open_http_"):
        return message.startswith("open_http_400:")
    if status in {"REJECTED", "FAILED", "ERROR"}:
        return True
    if (ack or {}).get("dealReference") or (ack or {}).get("dealId"):
        return False
    # Compatibility with callers that return a bare, explicit funds rejection.
    return message in {"insufficient funds", "insufficient_funds"}


def _is_crypto_epic(epic: Optional[str]) -> bool:
    ep = (str(epic or "")).upper()
    return ep in CRYPTO_EPICS


def _fmt_px(x: Any) -> str:
    """Format a price like the UI: up to 4 decimals, trim trailing zeros/dot."""
    try:
        if x is None:
            return "—"
        n = float(x)
        if not math.isfinite(n):
            return "—"
        s = f"{n:.4f}".rstrip("0").rstrip(".")
        return s or "0"
    except Exception:
        return "—"


def _fmt_qty(x: Any) -> str:
    """Format size/qty with exactly 4 decimals to mirror UI list."""
    try:
        if x is None:
            return "—"
        n = float(x)
        if not math.isfinite(n):
            return "—"
        return f"{n:.4f}"
    except Exception:
        return "—"


def _risk_utilization(
    actual_risk_pct: Optional[float],
    target_risk_pct: Optional[float],
) -> Optional[float]:
    """Return the fraction of configured risk represented by the final size."""
    try:
        actual = float(actual_risk_pct)
        target = float(target_risk_pct)
    except Exception:
        return None
    if (
        not math.isfinite(actual)
        or not math.isfinite(target)
        or actual < 0.0
        or target <= 0.0
    ):
        return None
    return float(actual / target)


def _risk_utilization_is_sufficient(
    actual_risk_pct: Optional[float],
    target_risk_pct: Optional[float],
    minimum: float,
) -> bool:
    """Fail closed unless final risk reaches the configured utilization floor."""
    utilization = _risk_utilization(actual_risk_pct, target_risk_pct)
    try:
        min_value = float(minimum)
    except Exception:
        return False
    if (
        utilization is None
        or not math.isfinite(min_value)
        or not (0.0 <= min_value <= 1.0)
    ):
        return False
    if min_value <= 0.0:
        return True
    return bool(
        utilization > min_value
        or math.isclose(
            utilization,
            min_value,
            rel_tol=0.0,
            abs_tol=RISK_UTILIZATION_EPSILON,
        )
    )


def _resolve_min_risk_utilization() -> float:
    """Read and validate the execution policy once for an execution run."""
    raw = getattr(
        settings,
        "EXECUTION_MIN_RISK_UTILIZATION",
        DEFAULT_MIN_RISK_UTILIZATION,
    )
    try:
        value = float(raw)
    except Exception as exc:
        raise ValueError(
            "EXECUTION_MIN_RISK_UTILIZATION must be a number from 0 to 1"
        ) from exc
    if not math.isfinite(value) or not (0.0 <= value <= 1.0):
        raise ValueError("EXECUTION_MIN_RISK_UTILIZATION must be a number from 0 to 1")
    return value


def _risk_retry_targets(
    current_risk_pct: float,
    target_risk_pct: float,
    minimum: float,
) -> list[float]:
    """Return descending retry risks, explicitly including the policy floor."""
    try:
        current = float(current_risk_pct)
        target = float(target_risk_pct)
        min_value = float(minimum)
    except Exception:
        return []
    if (
        not math.isfinite(current)
        or not math.isfinite(target)
        or not math.isfinite(min_value)
        or current <= 0.0
        or target <= 0.0
        or not (0.0 <= min_value <= 1.0)
    ):
        return []

    candidates = [current * float(factor) for factor in RISK_RETRY_FACTORS]
    floor_risk = target * min_value
    if 0.0 < floor_risk < current:
        candidates.append(float(floor_risk))

    ordered: list[float] = []
    for candidate in sorted(candidates, reverse=True):
        if not math.isfinite(candidate) or candidate <= 0.0 or candidate >= current:
            continue
        if any(
            math.isclose(candidate, existing, rel_tol=0.0, abs_tol=1e-12)
            for existing in ordered
        ):
            continue
        ordered.append(float(candidate))
    return ordered


def _load_setup(path: str) -> Optional[Dict[str, Any]]:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if isinstance(data, dict):
        return data.get("best") or None
    return None


def _direction(side: str) -> Optional[str]:
    s = (side or "").strip().lower()
    if s == "long":
        return "BUY"
    if s == "short":
        return "SELL"
    return None


def _compute_broker_stop_from_strategy(
    entry_price: Optional[float],
    strategy_stop: Optional[float],
    direction: Optional[str],
    *,
    gslo_min_pct: Optional[float] = None,
    extra_buffer_pct: float = GSLO_STRATEGY_BUFFER_PCT,
) -> Optional[float]:
    """
    Derive broker GSLO stop from strategy stop:
      - keep GSLO further away than strategy stop by a small buffer (default +0.10% of entry)
      - still respect broker minimum guaranteed-stop distance when available
    """
    try:
        ep = float(entry_price) if entry_price is not None else None
        st = float(strategy_stop) if strategy_stop is not None else None
    except Exception:
        ep = None
        st = None
    if (
        ep is None
        or st is None
        or not math.isfinite(ep)
        or not math.isfinite(st)
        or ep <= 0
    ):
        return st
    d = str(direction or "").strip().upper()
    if d not in {"BUY", "SELL"}:
        return st

    try:
        strat_abs = (ep - st) if d == "BUY" else (st - ep)
    except Exception:
        strat_abs = None
    if strat_abs is None or not math.isfinite(float(strat_abs)):
        return st
    strat_abs = abs(float(strat_abs))

    try:
        extra_abs = ep * (max(float(extra_buffer_pct), 0.0) / 100.0)
    except Exception:
        extra_abs = 0.0

    min_abs = None
    try:
        if gslo_min_pct is not None:
            pct = float(gslo_min_pct)
            if math.isfinite(pct) and pct > 0:
                min_abs = ep * (pct / 100.0)
    except Exception:
        min_abs = None

    target_abs = strat_abs + extra_abs
    if isinstance(min_abs, float) and math.isfinite(min_abs):
        target_abs = max(target_abs, float(min_abs))
    if target_abs <= 0 or not math.isfinite(target_abs):
        return st

    if d == "BUY":
        out = ep - target_abs
        if out >= st:
            out = st - 1e-9
    else:
        out = ep + target_abs
        if out <= st:
            out = st + 1e-9
    return float(out)


def _num(x: Any) -> Optional[float]:
    """Best-effort parse of a numeric that may be nested as {'value': ..} or a scalar.
    Returns float or None when not available/parseable.
    """
    try:
        v = x
        if isinstance(v, dict):
            # common shapes: { 'value': 0.1, ... }
            for k in ("value", "min", "val"):
                if k in v:
                    v = v.get(k)
                    break
        if v is None:
            return None
        f = float(v)
        if math.isfinite(f):
            return f
        return None
    except Exception:
        return None


def _mirror_positions(base_url, headers, leg):
    """An unavailable positions list is not proof that the account is flat."""
    reason = f"pre_exec_{leg}_positions"
    try:
        response = requests.get(
            f"{base_url}/api/v1/positions",
            headers=headers,
            allow_redirects=False,
            timeout=2,
        )
        if not response.ok:
            raise ExecutionDeferred(f"{reason}_http_{response.status_code}")
        positions = response.json().get("positions")
        if not isinstance(positions, list):
            raise ValueError("positions")
        for item in positions:
            position = item.get("position") or {}
            market = item.get("market") or {}
            if not isinstance(position, dict) or not isinstance(market, dict):
                raise ValueError("position")
            if leg == "live" and not (market.get("epic") or position.get("epic")):
                raise ValueError("unknown live instrument")
        return positions
    except requests.RequestException as exc:
        raise ExecutionDeferred(f"{reason}_unavailable") from exc
    except (ValueError, TypeError, AttributeError) as exc:
        raise ExecutionDeferred(f"{reason}_invalid") from exc


def _get_size_rules(
    epic: str,
    headers: Dict[str, str],
    debug: bool = False,
    base_url: str = CAPITAL_BASE,
    *,
    market_meta: Optional[Dict[str, Any]] = None,
) -> tuple[float, float]:
    """Use the broker's minimum and step, including nested POINTS values."""
    market = (
        market_meta
        if market_meta is not None
        else _get_market_meta(epic, headers, debug=debug, base_url=base_url)
    )

    def rule(*keys):
        for section in ("dealingRules", "instrument"):
            fields = market.get(section)
            if not isinstance(fields, dict):
                continue
            for key in keys:
                value = _num(fields.get(key))
                if value is not None and value > 0:
                    return value
        if market_meta is not None:
            # Never guess an increment on an actual live mirror order.
            raise ExecutionDeferred("pre_exec_size_rules_missing")
        return 0.0001

    return (
        rule("minDealSize", "minDeal", "minSize"),
        rule(
            "minSizeIncrement",
            "sizeIncrement",
            "increment",
            "minStep",
            "dealSizeIncrement",
        ),
    )


def _mid_price_from_prices_payload(payload: Dict[str, Any]) -> Optional[float]:
    try:
        prices = (payload or {}).get("prices") or []
        if not prices:
            return None
        q = prices[0] or {}
        cp = q.get("closePrice") or {}
        bid = float((cp or {}).get("bid") or q.get("bid") or 0)
        ask = float((cp or {}).get("ask") or q.get("ask") or 0)
        if bid > 0 and ask > 0 and math.isfinite(bid) and math.isfinite(ask):
            return (bid + ask) / 2.0
        if bid > 0 and math.isfinite(bid):
            return bid
        if ask > 0 and math.isfinite(ask):
            return ask
    except Exception:
        return None
    return None


def _extract_inst_ccy_and_multiplier(
    mkt_json: Dict[str, Any],
) -> Tuple[Optional[str], float]:
    """Best-effort instrument currency and a notional multiplier per unit size.

    - currency from instrument.currencyCode | instrument.currency | instrument.settlementCurrency
    - multiplier from instrument.lotSize | instrument.contractSize; defaults to 1.0
    """
    try:
        inst = (mkt_json or {}).get("instrument") or {}
        ccy = None
        for key in (
            "currencyCode",
            "currency",
            "settlementCurrency",
            "quoteCurrency",
            "marketCurrency",
        ):
            v = inst.get(key)
            if v:
                ccy = str(v).strip().upper()
                break
        mult = None
        for key in ("lotSize", "contractSize", "unitMultiplier", "pointValue"):
            v = inst.get(key)
            try:
                if v is not None:
                    f = float(v)
                    if math.isfinite(f) and f > 0:
                        mult = f
                        break
            except Exception:
                continue
        return (ccy, float(mult) if isinstance(mult, (int, float)) else 1.0)
    except Exception:
        return (None, 1.0)


def _normalize_ccy(ccy: Optional[str]) -> Optional[str]:
    try:
        s = (ccy or "").strip().upper()
        if not s:
            return None
        # Capital demo sometimes reports 'EURD', 'USDD' etc. → strip trailing 'D'
        if len(s) == 4 and s.endswith("D"):
            s = s[:-1]
        # Only accept 3-letter A-Z
        if len(s) == 3 and s.isalpha():
            return s
        # Fallback: map common non-standard tokens
        aliases = {
            "EURO": "EUR",
            "EUROD": "EUR",
            "EURD": "EUR",
            "USDD": "USD",
            "DOLLAR": "USD",
            "GBPD": "GBP",
            "POUND": "GBP",
            "JPYD": "JPY",
            "YEN": "JPY",
            "CHFD": "CHF",
        }
        return aliases.get(s, None) or None
    except Exception:
        return None


def _fx_rate(
    from_ccy: Optional[str],
    to_ccy: Optional[str],
    headers: Dict[str, str],
    debug: bool = False,
    base_url: str = CAPITAL_BASE,
) -> float:
    """Return multiplier to convert an amount in from_ccy to to_ccy using Capital prices.

    Tries direct pair FROMTO, then reverse TOfrom (as 1/mid), then pivots via USD and EUR.
    Falls back to 1.0 on failure.
    """
    try:
        a = (_normalize_ccy(from_ccy) or "").strip().upper()
        b = (_normalize_ccy(to_ccy) or "").strip().upper()
        if not a or not b or a == b:
            return 1.0

        def _try_pair(epic: str) -> Optional[float]:
            try:
                r = requests.get(
                    broker_url(str(base_url).rstrip("/"), "prices", epic),
                    headers=headers,
                    params={"resolution": "DAY", "max": 1},
                    allow_redirects=False,
                    timeout=15,
                )
                if r.ok:
                    mid = _mid_price_from_prices_payload(r.json() or {})
                    if mid is not None and mid > 0 and math.isfinite(mid):
                        return float(mid)
            except Exception:
                return None
            return None

        # Direct attempt: FROM->TO quoted as TO per 1 FROM
        direct = _try_pair(f"{a}{b}")
        if direct is not None:
            return float(direct)
        # Reverse attempt: TO->FROM quoted as FROM per 1 TO → invert
        rev = _try_pair(f"{b}{a}")
        if rev is not None and rev > 0:
            return 1.0 / float(rev)

        # Pivot via USD when needed
        if a != "USD" and b != "USD":
            a_usd = _try_pair(f"{a}USD") or (
                lambda x: (1.0 / x) if (x and x > 0) else None
            )(_try_pair(f"USD{a}"))
            usd_b = _try_pair(f"USD{b}") or (
                lambda x: (1.0 / x) if (x and x > 0) else None
            )(_try_pair(f"{b}USD"))
            if a_usd and usd_b and a_usd > 0 and usd_b > 0:
                return float(a_usd) * float(usd_b)

        # Pivot via EUR as last resort
        if a != "EUR" and b != "EUR":
            a_eur = _try_pair(f"{a}EUR") or (
                lambda x: (1.0 / x) if (x and x > 0) else None
            )(_try_pair(f"EUR{a}"))
            eur_b = _try_pair(f"EUR{b}") or (
                lambda x: (1.0 / x) if (x and x > 0) else None
            )(_try_pair(f"{b}EUR"))
            if a_eur and eur_b and a_eur > 0 and eur_b > 0:
                return float(a_eur) * float(eur_b)

        if debug:
            try:
                print(f"[DBG] FX rate fallback 1.0 for {a}->{b}", flush=True)
            except Exception:
                pass
        return 1.0
    except Exception:
        return 1.0


def _round_down_to_step(x: float, step: float) -> float:
    """Round x down to nearest multiple of step (to not exceed requested risk)."""
    try:
        if step <= 0 or not math.isfinite(x):
            return float(x)
        amount, increment = Decimal(str(x)), Decimal(str(step))
        return float((amount // increment) * increment)
    except Exception:
        return float(x)


def _load_open_trades(base_dir: str) -> list:
    path = os.path.join(str(base_dir), "data", "open_trades.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f) or []
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _is_stopped_out_local(rec: Dict[str, Any]) -> bool:
    """Best-effort local stop-out detection using cached daily candles.

    Only considers bars strictly after the entry day to avoid false positives
    from intraday spikes before the order actually filled.
    Returns True when confirmed stopped-out; False otherwise (including unknown).
    """
    try:
        inst = rec.get("instrument") or {}
        epic = inst.get("epic") or rec.get("epic")
        side = (rec.get("side") or "").strip().lower()
        stop = rec.get("stop")
        et = rec.get("entry_time_utc") or (rec.get("date") or None)
        if not (epic and side in ("long", "short") and stop is not None and et):
            return False
        # Parse date part only
        try:
            from datetime import datetime

            dt = datetime.fromisoformat(str(et).split("T")[0])
        except Exception:
            return False
        df = _load_candles_cache(str(epic), "DAY")  # type: ignore
        if df is None or df.empty:
            return False
        try:
            df_after = df[df.index > dt]
        except Exception:
            df_after = df.iloc[0:0]
        if df_after is None or df_after.empty:
            return False
        s = float(stop)
        if side == "long":
            return bool((df_after["low"] <= s).any())
        else:
            return bool((df_after["high"] >= s).any())
    except Exception:
        return False


def _count_open_trades(base_dir: str) -> int:
    """Count open trades from open_trades.json without API calls."""
    try:
        rows = _load_open_trades(base_dir)
        if not isinstance(rows, list):
            return 0
        n = 0
        for rec in rows:
            try:
                if not isinstance(rec, dict):
                    continue
                # Skip dry-run/preview records
                if bool(rec.get("dry_run")):
                    continue
                n += 1
            except Exception:
                n += 1
        return n
    except Exception:
        return 0


def _count_open_crypto_trades(base_dir: str) -> int:
    """Count currently open crypto trades from open_trades.json."""
    try:
        rows = _load_open_trades(base_dir)
        if not isinstance(rows, list):
            return 0
        n = 0
        for rec in rows:
            try:
                if not isinstance(rec, dict):
                    continue
                if bool(rec.get("dry_run")):
                    continue
                ep = rec.get("epic") or (rec.get("instrument") or {}).get("epic") or ""
                if _is_crypto_epic(ep):
                    n += 1
            except Exception:
                continue
        return n
    except Exception:
        return 0


def _exclude_from_day_setups(best: Dict[str, Any]) -> None:
    """Remove a skipped setup from the aggregated same-day list (day_setups.json).

    Matches by (epic, strategy, side). The aggregator resets daily, so we do not
    need an explicit date filter here. Best-effort and silent on failure.
    """
    try:
        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        path = os.path.join(str(base_dir), "data", "day_setups.json")
        if not os.path.exists(path):
            return
        with open(path, "r", encoding="utf-8") as f:
            agg = json.load(f) or {}
        items = agg.get("items") if isinstance(agg, dict) else None
        if not isinstance(items, list) or not items:
            return

        inst = (best.get("instrument") or {}) if isinstance(best, dict) else {}
        epic = (inst.get("epic") or "").strip().upper()
        strat = (best.get("strategy") or "").strip().lower()
        side = (str(best.get("side") or "")).strip().lower()
        if not (epic and strat and side):
            return

        def _keep(it: Dict[str, Any]) -> bool:
            try:
                i = it.get("instrument") or {}
                ep = (i.get("epic") or "").strip().upper()
                st = (it.get("strategy") or "").strip().lower()
                sd = (str(it.get("side") or "")).strip().lower()
                # Keep when any of the tuple parts differ
                return not (ep == epic and st == strat and sd == side)
            except Exception:
                return True

        new_items = [it for it in items if _keep(it)]
        if len(new_items) == len(items):
            return  # nothing to change
        agg["items"] = new_items
        with open(path, "w", encoding="utf-8") as f:
            json.dump(agg, f, indent=2)
    except Exception:
        # Silent best-effort; frontend will naturally hide on next generator run too
        return


def _mark_setup_as_fallback_if_only(best: Dict[str, Any]) -> None:
    """If the daily aggregator has no items after exclusions, mark today's
    setup_of_the_day.json as fallback for this run so the UI shows
    "no setup found" instead of the skipped candidate.

    Only flips to fallback when current setup_of_the_day.json's best matches
    the skipped candidate by (epic, strategy, side).
    """
    try:
        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        agg_path = os.path.join(str(base_dir), "data", "day_setups.json")
        items_empty = False
        if os.path.exists(agg_path):
            try:
                with open(agg_path, "r", encoding="utf-8") as f:
                    agg = json.load(f) or {}
                items = agg.get("items") if isinstance(agg, dict) else None
                items_empty = (not isinstance(items, list)) or (len(items) == 0)
            except Exception:
                items_empty = True
        else:
            # No aggregator file yet → treat as empty
            items_empty = True

        if not items_empty:
            return

        setup_path = os.path.join(str(base_dir), "data", "setup_of_the_day.json")
        if not os.path.exists(setup_path):
            return
        with open(setup_path, "r", encoding="utf-8") as f:
            payload = json.load(f) or {}
        if not isinstance(payload, dict):
            return
        cur_best = (
            payload.get("best") if isinstance(payload.get("best"), dict) else None
        )
        if not cur_best:
            return

        def _sig(x: Dict[str, Any]) -> tuple:
            try:
                inst = x.get("instrument") or {}
                return (
                    (inst.get("epic") or "").strip().upper(),
                    (x.get("strategy") or "").strip().lower(),
                    (str(x.get("side") or "")).strip().lower(),
                )
            except Exception:
                return ("", "", "")

        if _sig(cur_best) != _sig(best):
            return

        # Flip to explicit fallback shape, preserving generated_at_utc
        fb = dict(cur_best)
        fb["strategy"] = "—"
        fb["side"] = None
        fb["entry"] = None
        fb["stop"] = None
        raw = dict(fb.get("raw") or {})
        raw["_fallback"] = True
        fb["raw"] = raw
        payload["best"] = fb
        with open(setup_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except Exception:
        return


def _send_owner_email(subject: str, text: str, html: Optional[str] = None) -> None:
    try:
        to_addr = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
            settings, "DEFAULT_FROM_EMAIL", None
        )
        if not to_addr:
            return
        msg = EmailMultiAlternatives(subject, text, to=[to_addr])
        if html:
            msg.attach_alternative(html, "text/html")
        msg.send(fail_silently=True)
    except Exception:
        # Silent fail; CLI will already print context
        pass


def _get_market_meta(
    epic: str,
    headers: Dict[str, str],
    debug: bool = False,
    base_url: str = CAPITAL_BASE,
) -> Dict[str, Any]:
    try:
        r = requests.get(
            broker_url(str(base_url).rstrip("/"), "markets", epic),
            headers=headers,
            allow_redirects=False,
            timeout=3 if base_url == LIVE_CAPITAL_BASE else 20,
        )
        if r.ok:
            market = r.json()
            if isinstance(market, dict):
                return market
    except Exception:
        pass
    return {}


def _margin_rate_override_for_epic(epic: Optional[str]) -> Optional[float]:
    """
    User-defined leverage overrides mapped to a margin rate (fraction).
    - BTCUSD: 2:1 → 0.50
    - GOLD (or XAU*): 20:1 → 0.05
    - Everything else: 10:1 → 0.10
    Returns None to fall back to broker values when epic is missing.
    """
    try:
        e = (epic or "").upper()
        if not e:
            return None
        if "BTC" in e:
            return 0.50
        if "GOLD" in e or "XAU" in e:
            return 0.05
        # default for all other markets
        return 0.10
    except Exception:
        return None


def _extract_margin_rate(mkt_json: Dict[str, Any]) -> Optional[float]:
    """
    Best-effort extraction of margin rate (fraction 0..1) from Capital/IG market payload.
    Tries several common fields and returns a conservative estimate when ambiguous.
    """
    if not isinstance(mkt_json, dict):
        return None
    rules = mkt_json.get("dealingRules") or {}
    inst = mkt_json.get("instrument") or {}

    candidates: list[float] = []

    def _push(v: Any):
        try:
            if v is None:
                return
            f = float(v)
            if not math.isfinite(f) or f <= 0:
                return
            # Interpret values >= 1 as percentages (e.g., 5 -> 5%)
            frac = f / 100.0 if f > 1.0 else f
            if 0 < frac <= 1.0 and math.isfinite(frac):
                candidates.append(frac)
        except Exception:
            return

    # Common keys observed across brokers/APIs
    for src in (rules, inst):
        for key in (
            "marginRate",
            "marginDepositRate",
            "marginRequirement",
            "margin",
            "marginFactor",
        ):
            _push((src or {}).get(key))
        # leverage expressed as X (e.g., 20 = 20x) → marginRate ~ 1/X
        lev = (src or {}).get("leverage")
        try:
            if lev is not None:
                lf = float(lev)
                if math.isfinite(lf) and lf > 1:
                    candidates.append(1.0 / lf)
        except Exception:
            pass

    if not candidates:
        return None
    # Be conservative: choose the maximum rate (most margin required)
    try:
        return max(candidates)
    except Exception:
        return None


def _estimate_margin_required(
    epic: str,
    headers: Dict[str, str],
    size: float,
    entry_price: Optional[float],
    debug: bool = False,
    account_ccy: Optional[str] = None,
    base_url: str = CAPITAL_BASE,
    *,
    market_meta: Optional[Dict[str, Any]] = None,
    conversion_rate: Optional[float] = None,
) -> Optional[float]:
    """
    Estimate broker margin required for a given size at an approximate entry price.
    Falls back to notional (size*price) if margin rate data isn't available.
    Returns value in account currency when possible.
    """
    if size is None or size <= 0:
        return 0.0
    try:
        px = float(entry_price) if entry_price is not None else None
    except Exception:
        px = None
    # Apply user override first; otherwise fetch market metadata for margin hints
    rate = _margin_rate_override_for_epic(epic)
    mkt = market_meta
    if rate is None:
        mkt = mkt or _get_market_meta(epic, headers, debug=debug, base_url=base_url)
        rate = _extract_margin_rate(mkt)
    if debug:
        try:
            print(
                f"[DBG] margin_rate for {epic}: {rate if rate is not None else 'fallback to notional'}",
                flush=True,
            )
        except Exception:
            pass
    # Use price when available; if unknown, assume 1.0 notional unit for conservative bound
    inst_ccy, mult = _extract_inst_ccy_and_multiplier(
        mkt or _get_market_meta(epic, headers, debug=debug, base_url=base_url)
    )
    acc_ccy = (account_ccy or "").strip().upper() or None
    fx = (
        conversion_rate
        if conversion_rate is not None
        else (
            _fx_rate(inst_ccy, acc_ccy, headers, debug=debug, base_url=base_url)
            if inst_ccy and acc_ccy
            else 1.0
        )
    )
    price_used = px if (px is not None and math.isfinite(px) and px > 0) else 1.0
    notional = (
        abs(float(size))
        * float(price_used)
        * float(fx)
        * float(mult if (isinstance(mult, (int, float)) and mult > 0) else 1.0)
    )
    if rate is not None and rate > 0:
        return float(notional) * float(rate)
    # No margin hints available; conservative fallback assumes 100% margin
    return float(notional)


class Command(BaseCommand):
    help = "Place a Capital.com order for today's Setup of the Day (DEMO by default)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--setup-path", default=os.path.abspath("data/setup_of_the_day.json")
        )
        parser.add_argument(
            "--risk-pct",
            type=float,
            default=None,
            help="Override risk per trade fraction. If omitted, uses strategy default (e.g., VSE=0.01).",
        )
        parser.add_argument(
            "--market",
            action="store_true",
            help="Place market order instead of limit at entry",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Do not place an order; print the payload only",
        )
        parser.add_argument("--debug", action="store_true")

    def _skip_for_low_risk_utilization(
        self,
        *,
        best: Dict[str, Any],
        epic: str,
        side: str,
        strategy: Optional[str],
        actual_risk_pct: Optional[float],
        target_risk_pct: Optional[float],
        minimum: float,
    ) -> bool:
        if _risk_utilization_is_sufficient(
            actual_risk_pct,
            target_risk_pct,
            minimum,
        ):
            return False

        utilization = _risk_utilization(actual_risk_pct, target_risk_pct)
        if utilization is None:
            msg = (
                "Skip execution: unable to verify final risk utilization "
                f"against the required minimum of {float(minimum) * 100:.1f}%."
            )
        else:
            msg = (
                "Skip execution: attainable risk "
                f"{float(actual_risk_pct) * 100:.3f}% is "
                f"{float(utilization) * 100:.1f}% of the "
                f"{float(target_risk_pct) * 100:.3f}% target, below the "
                f"required {float(minimum) * 100:.1f}% utilization."
            )
        self.stdout.write(self.style.WARNING(msg))

        inst = (best.get("instrument") or {}) if isinstance(best, dict) else {}
        nm = inst.get("name") or inst.get("symbol") or epic
        try:
            subj = "Trade skipped: risk utilization below minimum"
            text = (
                f"Instrument: {nm} ({epic})\n"
                f"Strategy: {strategy or 'Volume Second Entry'}\n"
                f"Side: {side}\n\n"
                f"{msg}\n"
            )
            html = (
                f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                f'<h2 style="margin:0 0 12px 0;">Trade skipped</h2>'
                f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                f"<p><strong>Strategy:</strong> {strategy or 'Volume Second Entry'} "
                f"&nbsp; <strong>Side:</strong> {side}</p>"
                f'<p style="margin-top:12px;">{msg}</p>'
                f"</div>"
            )
            _send_owner_email(subj, text, html)
        except Exception:
            pass
        try:
            _exclude_from_day_setups(best)
            _mark_setup_as_fallback_if_only(best)
        except Exception:
            pass
        return True

    def handle(self, *args, **opts):
        setup_path = opts["setup_path"]
        risk_pct_opt = opts.get("risk_pct", None)
        risk_pct = float(risk_pct_opt) if risk_pct_opt is not None else None
        market = bool(opts["market"])
        dry = bool(opts["dry_run"])
        debug = bool(opts["debug"])
        try:
            min_risk_utilization = _resolve_min_risk_utilization()
        except ValueError as exc:
            self.stderr.write(f"Invalid execution risk-utilization policy: {exc}")
            return
        # Initialize shared sizing context placeholders for optional retries
        min_size_used: Optional[float] = None
        size_step_used: float = 0.0001
        stop_dist: Optional[float] = None
        per_unit_account_used: Optional[float] = None
        px_entry_ref: Optional[float] = None
        stop_adj_ref: Optional[float] = None
        risk_final: float = 0.01

        best = _load_setup(setup_path)
        if not best:
            self.stderr.write("No setup found.")
            return

        inst = (best.get("instrument") or {}) if isinstance(best, dict) else {}
        epic = inst.get("epic")
        side = best.get("side")
        entry = best.get("entry")
        stop = best.get("stop")
        strategy_stop = None
        broker_stop: Optional[float] = None
        order_stop_level: Optional[float] = None
        try:
            if stop is not None:
                strategy_stop = float(stop)
        except Exception:
            strategy_stop = None
        strat = best.get("strategy")
        if not (epic and side and stop is not None):
            self.stderr.write("Setup missing epic/side/stop; cannot trade.")
            return
        direction = _direction(side)
        if not direction:
            self.stderr.write(f"Unsupported side: {side}")
            return
        if not market and entry is None:
            self.stderr.write(
                "Entry price missing for limit order; use --market or provide entry."
            )
            return
        # Enforce stop for VSE so trailing adjustments can be applied later
        if (str(strat or "").strip() == "Volume Second Entry") and (stop is None):
            self.stderr.write(
                "Skip execution: stop is required for Volume Second Entry to allow trailing updates."
            )
            try:
                _exclude_from_day_setups(best)
                _mark_setup_as_fallback_if_only(best)
            except Exception:
                pass
            return

        # Enforce concurrent-trade cap (max 4 including existing open trades)
        try:
            base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
            current_trades = _count_open_trades(base_dir)
            if current_trades >= 4:
                nm = inst.get("name") or inst.get("symbol") or epic
                reason = f"Skip trade: max 4 concurrent trades reached (current={current_trades})."
                self.stdout.write(self.style.WARNING(reason))
                subj = "Trade skipped: max 4 concurrent reached"
                text = (
                    f"Instrument: {nm} ({epic})\n"
                    f"Strategy: {strat or 'Volume Second Entry'}\nSide: {side}\n\n"
                    f"{reason}\n"
                )
                html = (
                    f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                    f'<h2 style="margin:0 0 12px 0;">Trade skipped</h2>'
                    f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                    f"<p><strong>Strategy:</strong> {strat or 'Volume Second Entry'} &nbsp; <strong>Side:</strong> {side}</p>"
                    f'<p style="margin-top:12px;">{reason}</p>'
                    f"</div>"
                )
                _send_owner_email(subj, text, html)
                try:
                    _exclude_from_day_setups(best)
                    _mark_setup_as_fallback_if_only(best)
                except Exception:
                    pass
                return
            if _is_crypto_epic(epic):
                current_crypto = _count_open_crypto_trades(base_dir)
                if current_crypto >= 2:
                    nm = inst.get("name") or inst.get("symbol") or epic
                    reason = f"Skip trade: max 2 concurrent crypto trades reached (current={current_crypto})."
                    self.stdout.write(self.style.WARNING(reason))
                    subj = "Trade skipped: max 2 concurrent crypto reached"
                    text = (
                        f"Instrument: {nm} ({epic})\n"
                        f"Strategy: {strat or 'Volume Second Entry'}\nSide: {side}\n\n"
                        f"{reason}\n"
                    )
                    html = (
                        f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                        f'<h2 style="margin:0 0 12px 0;">Trade skipped</h2>'
                        f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                        f"<p><strong>Strategy:</strong> {strat or 'Volume Second Entry'} &nbsp; <strong>Side:</strong> {side}</p>"
                        f'<p style="margin-top:12px;">{reason}</p>'
                        f"</div>"
                    )
                    _send_owner_email(subj, text, html)
                    try:
                        _exclude_from_day_setups(best)
                        _mark_setup_as_fallback_if_only(best)
                    except Exception:
                        pass
                    return
        except Exception:
            pass

        # Login (with small retry/backoff for 429s)
        try:
            headers = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception:
            try:
                headers = get_token_headers(debug=debug)
            except Exception as e:
                raise ExecutionDeferred("account_login_unavailable") from e

        # Build authenticated headers for subsequent API calls (tokens + API key)
        # Some Capital.com endpoints (including order placement) can require the API key
        # even after session tokens are issued.
        hdrs = dict(headers)
        try:
            from decouple import config as _dc

            api_key = _dc("CAPITAL_API_KEY", default=None)
            if api_key:
                hdrs["X-CAP-API-KEY"] = api_key
        except Exception:
            pass
        # Always send JSON accept/content-type for POSTs to be safe
        hdrs.setdefault("Accept", "application/json")
        hdrs.setdefault("Content-Type", "application/json")

        # Get cash balance + account currency (per risk policy)
        # Default GSLO flag (may be enabled later)
        use_gslo = False
        try:
            funds = fetch_account_funds(CAPITAL_BASE, hdrs, require_positive=True)
        except AccountDataError as exc:
            message = (
                f"Execution deferred: broker account data could not be verified ({exc.reason}). "
                "No order was submitted. A stream watch can retry while it remains valid."
                if exc.retryable
                else f"Skip execution: broker account cannot fund a trade ({exc.reason})."
            )
            self.stderr.write(message)
            retry = best.get("execution_retry") or {}
            if (
                not exc.retryable
                or not isinstance(retry, dict)
                or not str(retry.get("reason") or "").startswith("account_")
            ):
                _send_owner_email(
                    (
                        "Trade deferred: broker account data"
                        if exc.retryable
                        else "Trade skipped: account funds"
                    ),
                    f"Instrument: {epic}\nStrategy: {strat}\nSide: {side}\n\n{message}\n",
                )
            if exc.retryable:
                raise ExecutionDeferred(exc.reason) from exc
            _exclude_from_day_setups(best)
            _mark_setup_as_fallback_if_only(best)
            return
        cash_balance = funds.cash_balance
        account_ccy = funds.currency
        hdrs["X-CAP-ACCOUNT-ID"] = funds.account_id
        equity_at_entry = float(cash_balance)
        if debug:
            try:
                print(
                    f"[DBG] cash_balance: {cash_balance if cash_balance is not None else 'unavailable'}",
                    flush=True,
                )
            except Exception:
                pass

        # Resolve entry/stop refs and apply GSLO policy before sizing.
        # `strategy_stop` remains the UI/email stop; broker GSLO can sit further away.
        px_entry = float(entry) if entry is not None else None
        if px_entry is None:
            try:
                pr = requests.get(
                    broker_url(CAPITAL_BASE, "prices", epic),
                    headers=hdrs,
                    params={"resolution": "DAY", "max": 1},
                    allow_redirects=False,
                    timeout=20,
                )
                if pr.ok:
                    p = (pr.json() or {}).get("prices") or []
                    if p:
                        mid = (
                            lambda q: ((q.get("bid") or 0) + (q.get("ask") or 0)) / 2.0
                        )
                        px_entry = mid(p[0].get("closePrice") or {})
            except Exception:
                px_entry = None
        try:
            px_stop = float(strategy_stop) if strategy_stop is not None else None
        except Exception:
            px_stop = None

        # Enable GSLO where possible and enforce min distance
        try:
            use_gslo = (px_entry is not None) and (px_stop is not None)
        except Exception:
            use_gslo = False
        gslo_min_pct = None
        if use_gslo:
            try:
                mkt = requests.get(
                    broker_url(CAPITAL_BASE, "markets", epic),
                    headers=hdrs,
                    allow_redirects=False,
                    timeout=20,
                )
                if mkt.ok:
                    j = mkt.json() or {}
                    inst = j.get("instrument") or {}
                    gslo_allowed = inst.get("guaranteedStopAllowed")
                    if gslo_allowed is False:
                        use_gslo = False
                        try:
                            print(
                                f"[WARN] GSLO not allowed for {epic}; using normal stop",
                                flush=True,
                            )
                        except Exception:
                            pass
                    else:
                        gslo_allowed = True if gslo_allowed is True else None
                    rules = j.get("dealingRules") or {}
                    mg = rules.get("minGuaranteedStopDistance") or {}
                    if (
                        use_gslo
                        and isinstance(mg, dict)
                        and (mg.get("unit") or "").upper() == "PERCENTAGE"
                    ):
                        gslo_min_pct = float(mg.get("value"))
            except Exception:
                gslo_min_pct = None
        if use_gslo and gslo_min_pct is None:
            fallback_pct = _get_gslo_min_stop_pct(epic)
            if fallback_pct is not None:
                gslo_min_pct = fallback_pct
        if use_gslo and isinstance(gslo_min_pct, float):
            _persist_gslo_min_stop_pct(epic, gslo_min_pct)
        # Broker stop is derived from strategy stop plus a small distance buffer,
        # and still respects broker min GSLO distance.
        broker_stop = px_stop
        if use_gslo and px_entry is not None and px_stop is not None:
            try:
                bs = _compute_broker_stop_from_strategy(
                    px_entry,
                    px_stop,
                    direction,
                    gslo_min_pct=gslo_min_pct,
                )
                if isinstance(bs, (int, float)) and math.isfinite(float(bs)):
                    broker_stop = float(bs)
            except Exception:
                pass
        order_stop_level = broker_stop if broker_stop is not None else px_stop
        # Keep outward-facing stop fields on strategy stop.
        try:
            if strategy_stop is not None:
                stop = float(strategy_stop)
        except Exception:
            pass

        # Preserve the original strategy stop (before GSLO widening) for monitoring.
        try:
            if strategy_stop is not None:
                best["strategy_stop"] = float(strategy_stop)
        except Exception:
            pass

        # Compute position size by risk
        qty = None
        risk_used_actual: Optional[float] = None
        if cash_balance is not None:
            # Resolve risk fraction: CLI override (capped) > strategy defaults > 1%
            risk_final = None
            if isinstance(risk_pct, (int, float)) and risk_pct is not None:
                try:
                    if float(risk_pct) > 0:
                        risk_final = float(risk_pct)
                except Exception:
                    risk_final = None
            if risk_final is None:
                raw = best.get("raw") if isinstance(best, dict) else None
                try:
                    rp = (raw or {}).get("risk_pct") if isinstance(raw, dict) else None
                    risk_final = float(rp) if rp is not None else None
                except Exception:
                    risk_final = None
            if risk_final is None:
                # Strategy-specific default fallbacks
                strat_name = (strat or "").strip()
                if strat_name == "Volume Second Entry":
                    risk_final = 0.01
            if risk_final is None:
                risk_final = 0.01  # last-resort conservative default
            # Enforce per-trade cap 1%
            try:
                risk_cap = 0.01
                if risk_final > risk_cap:
                    risk_final = risk_cap
            except Exception:
                pass

            # price references
            px_entry = float(entry) if entry is not None else None
            # For market, approximate by last close from prices endpoint
            if px_entry is None:
                try:
                    # Use authenticated + API-key headers for better compatibility
                    pr = requests.get(
                        broker_url(CAPITAL_BASE, "prices", epic),
                        headers=hdrs,
                        params={"resolution": "DAY", "max": 1},
                        allow_redirects=False,
                        timeout=20,
                    )
                    if pr.ok:
                        p = (pr.json() or {}).get("prices") or []
                        if p:
                            mid = (
                                lambda q: ((q.get("bid") or 0) + (q.get("ask") or 0))
                                / 2.0
                            )
                            px_entry = mid(p[0].get("closePrice") or {})
                except Exception:
                    px_entry = None
            try:
                px_stop = float(strategy_stop) if strategy_stop is not None else None
            except Exception:
                px_stop = None

            # Risk sizing is based on strategy stop (target 1% risk), not broker GSLO.
            stop_adj = px_stop
            if px_entry and stop_adj and px_entry != stop_adj:
                # Risk by fraction of total cash balance (per policy)
                avail_cap = float(cash_balance)
                risk_amt = float(avail_cap) * float(risk_final)
                stop_dist = abs(px_entry - stop_adj)
                px_entry_ref = float(px_entry)
                stop_adj_ref = float(stop_adj)
                if stop_dist > 0:
                    # Per-instrument size constraints
                    min_size, size_step = _get_size_rules(epic, hdrs, debug=debug)
                    min_size_used = float(min_size)
                    size_step_used = float(size_step)
                    # Currency-aware position sizing
                    mkt_meta = _get_market_meta(epic, hdrs, debug=debug)
                    inst_ccy, mult = _extract_inst_ccy_and_multiplier(mkt_meta)
                    fx = (
                        _fx_rate(inst_ccy, account_ccy, hdrs, debug=debug)
                        if inst_ccy and account_ccy
                        else 1.0
                    )
                    per_unit_account = (
                        float(stop_dist)
                        * float(
                            mult
                            if (isinstance(mult, (int, float)) and mult > 0)
                            else 1.0
                        )
                        * float(fx)
                    )
                    if per_unit_account <= 0 or not math.isfinite(per_unit_account):
                        per_unit_account = float(stop_dist)
                    per_unit_account_used = float(per_unit_account)
                    if debug:
                        try:
                            print(
                                f"[DBG] sizing {epic}: stop_dist={stop_dist:.6f} inst_ccy={inst_ccy or '-'} acc_ccy={account_ccy or '-'} mult={mult} fx={fx:.6f} per_unit_account={per_unit_account:.6f}",
                                flush=True,
                            )
                        except Exception:
                            pass
                    raw_qty = risk_amt / per_unit_account
                    rounded = _round_down_to_step(raw_qty, size_step)
                    # Floor to the instrument's step; never increase beyond risk-based size.
                    if rounded < size_step:
                        # Cannot place an order without exceeding intended risk (would need to round up)
                        msg = (
                            f"Skip execution: computed size {raw_qty:.6f} is below instrument size step {size_step:.6f}; "
                            "would require rounding up and exceeding configured risk."
                        )
                        self.stdout.write(self.style.WARNING(msg))
                        try:
                            nm = inst.get("name") or inst.get("symbol") or epic
                            subj = "Trade skipped: min size exceeds risk sizing"
                            text = (
                                f"Instrument: {nm} ({epic})\nStrategy: {strat or 'Volume Second Entry'}\nSide: {side}\n\n"
                                + msg
                                + "\n"
                            )
                            html = (
                                f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                                f'<h2 style="margin:0 0 12px 0;">Trade skipped</h2>'
                                f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                                f"<p><strong>Strategy:</strong> {strat or 'Volume Second Entry'} &nbsp; <strong>Side:</strong> {side}</p>"
                                f'<p style="margin-top:12px;">{msg}</p>'
                                f"</div>"
                            )
                            _send_owner_email(subj, text, html)
                        except Exception:
                            pass
                        try:
                            _exclude_from_day_setups(best)
                            _mark_setup_as_fallback_if_only(best)
                        except Exception:
                            pass
                        return
                    qty = float(rounded)
                    # Guard: if the instrument's minimum tradable size exceeds our risk-based size,
                    # we cannot achieve the configured risk% with this instrument. Skip with reason.
                    try:
                        if float(qty) < float(min_size):
                            needed_risk_amt = float(min_size) * float(per_unit_account)
                            needed_risk_pct = needed_risk_amt / float(cash_balance)
                            msg = (
                                f"Skip execution: instrument min size {float(min_size)} > computed size {float(qty)}. "
                                f"Requires risk≈{needed_risk_pct*100:.3f}% > configured {float(risk_final)*100:.3f}%."
                            )
                            self.stdout.write(self.style.WARNING(msg))
                            try:
                                nm = inst.get("name") or inst.get("symbol") or epic
                                subj = "Trade skipped: min size too large for risk cap"
                                text = (
                                    f"Instrument: {nm} ({epic})\nStrategy: {strat or 'Volume Second Entry'}\nSide: {side}\n\n"
                                    + msg
                                    + "\n"
                                )
                                html = (
                                    f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                                    f'<h2 style="margin:0 0 12px 0;">Trade skipped</h2>'
                                    f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                                    f"<p><strong>Strategy:</strong> {strat or 'Volume Second Entry'} &nbsp; <strong>Side:</strong> {side}</p>"
                                    f'<p style="margin-top:12px;">{msg}</p>'
                                    f"</div>"
                                )
                                _send_owner_email(subj, text, html)
                            except Exception:
                                pass
                            try:
                                _exclude_from_day_setups(best)
                                _mark_setup_as_fallback_if_only(best)
                            except Exception:
                                pass
                            return
                    except Exception:
                        pass

                    # Step 4: ensure broker margin per trade ≤ 20% of cash
                    try:
                        margin_cap = 0.20 * float(cash_balance)
                        # Estimate margin at current qty
                        est_margin = _estimate_margin_required(
                            epic,
                            hdrs,
                            float(qty),
                            px_entry_ref,
                            debug=debug,
                            account_ccy=account_ccy,
                        )
                        if est_margin is None:
                            est_margin = float(
                                "inf"
                            )  # force adjustment under uncertainty
                        if est_margin > margin_cap + 1e-9:
                            # Compute scaling factor based on linearity of margin with size
                            # target_qty ≈ qty * (margin_cap / est_margin)
                            factor = max(
                                0.0, min(1.0, float(margin_cap) / float(est_margin))
                            )
                            original_qty = float(qty)
                            original_risk_pct = float(risk_final)
                            # Derive new risk fraction
                            new_risk = float(risk_final) * float(factor)
                            # Guard against zero
                            if new_risk <= 0:
                                new_risk = min(0.0001, float(risk_final))
                            # Compute size from new risk
                            raw_qty2 = (float(cash_balance) * new_risk) / float(
                                per_unit_account
                            )
                            rounded2 = _round_down_to_step(raw_qty2, size_step)
                            if rounded2 < size_step:
                                rounded2 = size_step
                            qty = float(rounded2)
                            # Re-check margin after rounding; if still above cap, iteratively reduce
                            for _ in range(8):
                                est_m2 = (
                                    _estimate_margin_required(
                                        epic,
                                        hdrs,
                                        float(qty),
                                        px_entry_ref,
                                        debug=debug,
                                        account_ccy=account_ccy,
                                    )
                                    or 0.0
                                )
                                if est_m2 <= margin_cap + 1e-9:
                                    break
                                # Reduce by half each time, respecting step
                                qty = _round_down_to_step(float(qty) * 0.5, size_step)
                                if qty < size_step:
                                    qty = size_step
                                    break
                            adjusted_risk_for_notice = (
                                float(per_unit_account) * float(qty)
                            ) / float(cash_balance)
                            # A later pre-submit gate emits the single skip notification
                            # when the margin-capped size is below policy.
                            if _risk_utilization_is_sufficient(
                                adjusted_risk_for_notice,
                                risk_final,
                                min_risk_utilization,
                            ):
                                try:
                                    nm = inst.get("name") or inst.get("symbol") or epic
                                    subj = "Risk adjusted for 20% margin cap"
                                    text = (
                                        f"Instrument: {nm} ({epic})\nStrategy: {strat or 'Volume Second Entry'}\nSide: {side}\n\n"
                                        f"Original risk%: {original_risk_pct*100:.3f}% size≈{_fmt_qty(original_qty)}\n"
                                        f"Adjusted size≈{_fmt_qty(qty)} to keep margin ≤ 20% of cash.\n"
                                    )
                                    html = (
                                        f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                                        f'<h2 style="margin:0 0 12px 0;">Risk adjusted</h2>'
                                        f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                                        f"<p><strong>Strategy:</strong> {strat or 'Volume Second Entry'} &nbsp; <strong>Side:</strong> {side}</p>"
                                        f"<p>Original risk: {original_risk_pct*100:.3f}% &nbsp; size≈{_fmt_qty(original_qty)}</p>"
                                        f"<p>Adjusted size≈{_fmt_qty(qty)} to satisfy ≤20% margin cap.</p>"
                                        f"</div>"
                                    )
                                    _send_owner_email(subj, text, html)
                                except Exception:
                                    pass

                        # If even minimum size violates 20% cap, skip and email
                        est_min_margin = _estimate_margin_required(
                            epic,
                            hdrs,
                            float(min_size),
                            px_entry_ref,
                            debug=debug,
                            account_ccy=account_ccy,
                        )
                        if (
                            est_min_margin is not None
                            and est_min_margin > margin_cap + 1e-9
                        ):
                            msg = f"Skip execution: instrument min size {float(min_size)} would require margin exceeding 20% of cash."
                            self.stdout.write(self.style.WARNING(msg))
                            try:
                                nm = inst.get("name") or inst.get("symbol") or epic
                                subj = "Trade skipped: min size exceeds 20% margin cap"
                                text = f"Instrument: {nm} ({epic})\nStrategy: {strat or 'Volume Second Entry'}\nSide: {side}\n\n{msg}\n"
                                html = (
                                    f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                                    f'<h2 style="margin:0 0 12px 0;">Trade skipped</h2>'
                                    f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                                    f"<p><strong>Strategy:</strong> {strat or 'Volume Second Entry'} &nbsp; <strong>Side:</strong> {side}</p>"
                                    f'<p style="margin-top:12px;">{msg}</p>'
                                    f"</div>"
                                )
                                _send_owner_email(subj, text, html)
                            except Exception:
                                pass
                            try:
                                _exclude_from_day_setups(best)
                                _mark_setup_as_fallback_if_only(best)
                            except Exception:
                                pass
                            return
                    except Exception:
                        pass

                    # Record actual risk fraction used for persistence/preview (account-currency aware)
                    try:
                        risk_used_actual = (
                            float(stop_dist)
                            * float(qty)
                            * float(fx)
                            * float(
                                mult
                                if (isinstance(mult, (int, float)) and mult > 0)
                                else 1.0
                            )
                        ) / float(cash_balance)
                    except Exception:
                        risk_used_actual = None

        if qty is not None and self._skip_for_low_risk_utilization(
            best=best,
            epic=str(epic),
            side=str(side),
            strategy=strat,
            actual_risk_pct=risk_used_actual,
            target_risk_pct=risk_final,
            minimum=min_risk_utilization,
        ):
            return

        if qty is None:
            # Do not place a minimum-size order; skip when we cannot compute a risk-based size.
            try:
                nm = inst.get("name") or inst.get("symbol") or epic
            except Exception:
                nm = str(epic)
            msg = "Skip execution: unable to compute risk-based size (missing cash balance or stop distance)."
            self.stdout.write(self.style.WARNING(msg))
            try:
                subj = "Trade skipped: sizing unavailable"
                text = f"Instrument: {nm} ({epic})\nStrategy: {strat or 'Volume Second Entry'}\nSide: {side}\n\n{msg}\n"
                html = (
                    f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                    f'<h2 style="margin:0 0 12px 0;">Trade skipped</h2>'
                    f"<p><strong>Instrument:</strong> {nm} ({epic})</p>"
                    f"<p><strong>Strategy:</strong> {strat or 'Volume Second Entry'} &nbsp; <strong>Side:</strong> {side}</p>"
                    f'<p style="margin-top:12px;">{msg}</p>'
                    f"</div>"
                )
                _send_owner_email(subj, text, html)
            except Exception:
                pass
            try:
                _exclude_from_day_setups(best)
                _mark_setup_as_fallback_if_only(best)
            except Exception:
                pass
            return

        # Build position payload per Capital/IG style (positions/otc)
        order: Dict[str, Any] = {
            "epic": epic,
            "direction": direction,
            "size": round(qty, 6),
            "forceOpen": True,
            "guaranteedStop": bool(use_gslo),
            "expiry": "-",
        }
        if market:
            order.update({"orderType": "MARKET", "timeInForce": "FILL_OR_KILL"})
        else:
            order.update(
                {
                    "orderType": "LIMIT",
                    "level": float(entry),
                    "timeInForce": "GOOD_TILL_CANCELLED",
                }
            )
        # Attach stop if available
        try:
            if order_stop_level is not None:
                order["stopLevel"] = float(order_stop_level)
            elif strategy_stop is not None:
                order["stopLevel"] = float(strategy_stop)
        except Exception:
            pass
        # Tag with metadata
        order["metadata"] = {
            "strategy": strat or "unknown",
            "source": "daxsnack.setup_of_the_day",
        }

        if dry:
            self.stdout.write(self.style.WARNING(f"Order preview → {order}"))
            self.stdout.write(self.style.SUCCESS("Dry-run: no order placed."))
            # Even in dry-run, persist an open-trade preview so monitor logic can be validated
            try:
                if bool(use_gslo):
                    best["guaranteed_stop"] = True
                if strategy_stop is not None:
                    try:
                        best["stop"] = float(strategy_stop)
                    except Exception:
                        best["stop"] = strategy_stop
                if order_stop_level is not None:
                    try:
                        best["broker_stop"] = float(order_stop_level)
                    except Exception:
                        best["broker_stop"] = order_stop_level
                # Provide a lightweight ack with size so preview reflects actual sizing
                ack_preview = {"size": order.get("size")}
                self._persist_open_trade_preview(
                    best,
                    direction,
                    ack_preview,
                    risk_used_actual,
                    equity_at_entry,
                    headers,
                    debug,
                )
            except Exception as e:
                self.stderr.write(f"Open-trade preview persist failed: {e}")
            return

        # Attempt to submit; Capital.com accepts opening trades at /api/v1/positions
        # Persist the actual risk used if we computed it; otherwise fall back to configured CLI risk
        base_risk_pct = (
            risk_used_actual
            if isinstance(risk_used_actual, (int, float))
            else (risk_pct if isinstance(risk_pct, (int, float)) else None)
        )
        risk_used = (
            float(base_risk_pct) if isinstance(base_risk_pct, (int, float)) else None
        )
        # The stream checks its latest quote and watch again after account/API
        # reads. A refusal here is guaranteed to precede the first order POST.
        pre_submit_guard = getattr(self, "pre_submit_guard", None)

        def _before_demo_open(current_order):
            nonlocal risk_used, per_unit_account_used, px_entry_ref
            if callable(pre_submit_guard):
                refreshed = pre_submit_guard(
                    current_order,
                    cash_balance,
                    risk_final,
                    per_unit_account_used,
                    px_entry_ref,
                    stop_adj_ref,
                    min_size_used,
                    size_step_used,
                    min_risk_utilization,
                )
                risk_used = refreshed["risk_pct"]
                per_unit_account_used = refreshed["per_unit_account"]
                px_entry_ref = refreshed["price"]

        self.stdout.write(self.style.WARNING(f"Placing order → {order}"))
        # On failure (e.g., margin/insufficient funds), progressively reduce risk% and retry.
        try:
            # Use combined headers (tokens + API key) for better compatibility
            url = f"{CAPITAL_BASE}/api/v1/positions"

            def _emit_retry_reason(prefix: str, err_msg: str) -> None:
                msg = str(err_msg or "").strip() or "unknown_broker_error"
                try:
                    self.stderr.write(f"{prefix}: {msg}")
                except Exception:
                    pass

            def _submit_demo_open(
                cur_order: Dict[str, Any],
            ) -> tuple[bool, Dict[str, Any], str]:
                if debug:
                    try:
                        self.stdout.write(
                            self.style.WARNING(f"POST {url} → {cur_order}")
                        )
                    except Exception:
                        pass
                ok_demo, ack_demo, err_demo, _ = submit_open_order(
                    CAPITAL_BASE,
                    cur_order,
                    debug=debug,
                    headers=hdrs,
                    before_submit=_before_demo_open,
                )
                ack_out = ack_demo if isinstance(ack_demo, dict) else {}
                return bool(ok_demo), ack_out, str(err_demo or "")

            ok_demo, ack, err_demo = _submit_demo_open(order)
            if not ok_demo:
                # Try to reduce size by lowering risk% if we have sizing context
                if (
                    _resize_retry_allowed(err_demo, ack)
                    and (per_unit_account_used is not None)
                    and (size_step_used is not None)
                    and (px_entry_ref is not None)
                    and (stop_adj_ref is not None)
                ):
                    retry_base_risk = (
                        float(risk_used)
                        if isinstance(risk_used, (int, float)) and float(risk_used) > 0
                        else float(risk_final)
                    )
                    _emit_retry_reason(
                        f"Initial order rejected at risk%≈{retry_base_risk*100:.3f}",
                        err_demo or "demo_order_failed",
                    )
                    risk_used = float(retry_base_risk)

                    def _risk_for_qty(qty_value: float) -> Optional[float]:
                        try:
                            if qty_value <= 0 or per_unit_account_used is None:
                                return None
                            return (
                                float(per_unit_account_used) * float(qty_value)
                            ) / float(cash_balance)
                        except Exception:
                            return None

                    def _size_for_risk(rfrac: float) -> Optional[float]:
                        try:
                            if (
                                rfrac <= 0
                                or per_unit_account_used is None
                                or not math.isfinite(rfrac)
                            ):
                                return None
                            amt = float(cash_balance) * float(rfrac)
                            raw = amt / float(per_unit_account_used)
                            rnd = _round_down_to_step(raw, float(size_step_used))
                            if rnd < float(size_step_used):
                                return None
                            return float(round(rnd, 6))
                        except Exception:
                            return None

                    for next_risk in _risk_retry_targets(
                        retry_base_risk,
                        risk_final,
                        min_risk_utilization,
                    ):
                        q2 = _size_for_risk(next_risk)
                        if q2 is None:
                            continue
                        if min_size_used is not None and q2 < float(min_size_used):
                            break
                        if q2 >= order.get("size", 0.0):
                            # No further reduction possible (likely at size step floor)
                            continue
                        candidate_risk = _risk_for_qty(q2)
                        if not _risk_utilization_is_sufficient(
                            candidate_risk,
                            risk_final,
                            min_risk_utilization,
                        ):
                            candidate_utilization = _risk_utilization(
                                candidate_risk,
                                risk_final,
                            )
                            err_demo = "risk_utilization_below_min_after_retry"
                            _emit_retry_reason(
                                "Retry skipped",
                                (
                                    f"{err_demo}: risk≈"
                                    f"{float(candidate_risk or 0.0) * 100:.3f}% "
                                    f"utilization≈"
                                    f"{float(candidate_utilization or 0.0) * 100:.1f}% "
                                    f"minimum={float(min_risk_utilization) * 100:.1f}%"
                                ),
                            )
                            self._skip_for_low_risk_utilization(
                                best=best,
                                epic=str(epic),
                                side=str(side),
                                strategy=strat,
                                actual_risk_pct=candidate_risk,
                                target_risk_pct=risk_final,
                                minimum=min_risk_utilization,
                            )
                            return
                        order["size"] = q2
                        risk_used = float(candidate_risk)
                        if debug:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Retry with lower risk%≈{risk_used*100:.3f} size={_fmt_qty(q2)}"
                                )
                            )
                        ok_demo, ack, err_demo = _submit_demo_open(order)
                        if ok_demo:
                            break
                        if not _resize_retry_allowed(err_demo, ack):
                            break
                        _emit_retry_reason(
                            f"Retry rejected at risk%≈{risk_used*100:.3f} size={_fmt_qty(q2)}",
                            err_demo or "demo_order_failed",
                        )
                if not ok_demo:
                    self.stderr.write(
                        f"Order failed: {err_demo or 'demo_order_failed'}"
                    )
                    return
            # Ensure requested size is carried into ack for persistence
            try:
                if isinstance(ack, dict) and "size" not in ack:
                    ack["size"] = order.get("size")
            except Exception:
                pass
            self.stdout.write(self.style.SUCCESS(f"Order accepted: {ack}"))
            broker_accounts: Dict[str, Any] = {
                "demo": {
                    "enabled": True,
                    "base_url": CAPITAL_BASE,
                    "deal_id": (ack.get("dealId") if isinstance(ack, dict) else None),
                    "size": float(order.get("size") or 0.0),
                    "direction": str(direction),
                    "risk_pct": (
                        float(risk_used)
                        if isinstance(risk_used, (int, float))
                        else None
                    ),
                    "risk_target_pct": float(risk_final),
                    "risk_actual_pct": (
                        float(risk_used)
                        if isinstance(risk_used, (int, float))
                        else None
                    ),
                    "risk_utilization": _risk_utilization(risk_used, risk_final),
                    "min_risk_utilization": float(min_risk_utilization),
                    "equity_at_entry": (
                        float(equity_at_entry)
                        if isinstance(equity_at_entry, (int, float))
                        else None
                    ),
                    "guaranteed_stop": bool(use_gslo),
                    "stop": (
                        float(order.get("stopLevel"))
                        if isinstance(order.get("stopLevel"), (int, float))
                        else None
                    ),
                }
            }

            # From March 1, 2026 UTC onward, mirror trade writes to LIVE account too.
            try:
                dual_targets = get_trade_write_targets()
                live_enabled = live_new_trades_enabled() and any(
                    (t or {}).get("name") == "live" for t in (dual_targets or [])
                )
            except Exception:
                live_enabled = False
            if live_enabled:
                mirror_context = dict(
                    best=best,
                    direction=direction,
                    market=bool(market),
                    entry=px_entry_ref if px_entry_ref is not None else entry,
                    stop=(
                        float(strategy_stop)
                        if isinstance(strategy_stop, (int, float))
                        else None
                    ),
                    broker_stop=(
                        float(order.get("stopLevel"))
                        if isinstance(order.get("stopLevel"), (int, float))
                        else None
                    ),
                    strat=strat,
                    risk_target_pct=float(risk_final),
                    min_risk_utilization=float(min_risk_utilization),
                    use_gslo=bool(use_gslo),
                    debug=debug,
                )
                store = MirrorStore(getattr(settings, "BASE_DIR", None) or os.getcwd())
                demo_id = str(ack.get("dealId") or "")
                if not demo_id:
                    raise RuntimeError("Cannot mirror an unconfirmed demo order")
                # Journal before live I/O; persist the successful demo separately.
                # A crash must never turn mirror recovery into another demo open.
                mirror_context["demo_ack"] = ack
                mirror_context["demo_account"] = broker_accounts["demo"]
                with store.lock(demo_id):
                    job = store.create(demo_id, mirror_context)
                self._intent_sessions(demo_id)["demo"] = dict(hdrs)
                broker_accounts["live"] = live_metadata(job)
                live_res = self.recover_live_mirror(demo_id)
                if bool(live_res.get("ok")):
                    broker_accounts["live"] = {
                        "enabled": True,
                        "base_url": LIVE_CAPITAL_BASE,
                        "deal_id": live_res.get("deal_id"),
                        "size": live_res.get("size"),
                        "direction": live_res.get("direction"),
                        "risk_pct": live_res.get("risk_pct"),
                        "risk_target_pct": live_res.get("risk_target_pct"),
                        "risk_actual_pct": live_res.get("risk_actual_pct"),
                        "risk_utilization": live_res.get("risk_utilization"),
                        "min_risk_utilization": live_res.get("min_risk_utilization"),
                        "equity_at_entry": live_res.get("equity_at_entry"),
                        "guaranteed_stop": live_res.get("guaranteed_stop"),
                        "stop": live_res.get("stop"),
                        "execution_status": "confirmed",
                        "attempts": live_res.get("attempts"),
                    }
                    try:
                        self.stdout.write(
                            self.style.SUCCESS(
                                f"LIVE mirror order accepted: dealId={live_res.get('deal_id')}"
                            )
                        )
                    except Exception:
                        pass
                else:
                    live_failure = {
                        "enabled": False,
                        "base_url": LIVE_CAPITAL_BASE,
                        "error": live_res.get("error") or "unknown_live_mirror_failure",
                    }
                    job = store.load(demo_id)
                    if job:
                        live_failure.update(live_metadata(job))
                    for key in (
                        "risk_target_pct",
                        "risk_actual_pct",
                        "risk_utilization",
                        "min_risk_utilization",
                    ):
                        if key in live_res:
                            live_failure[key] = live_res.get(key)
                    broker_accounts["live"] = live_failure
                    # recover_live_mirror sends one actionable notification for
                    # terminal/uncertain outcomes; transient deferrals are quiet.
            # After successful order, refresh account and persist a snapshot + history.
            try:
                self._update_account_snapshot(headers)
            except Exception as e:
                self.stderr.write(f"Post-trade account snapshot failed: {e}")

            # Persist an open-trade record for monitoring Volume Second Entry exits
            try:
                # Surface GSLO and any adjusted stop for monitoring/UI
                if bool(use_gslo):
                    best["guaranteed_stop"] = True
                if strategy_stop is not None:
                    try:
                        best["stop"] = float(strategy_stop)
                    except Exception:
                        best["stop"] = strategy_stop
                if order_stop_level is not None:
                    try:
                        best["broker_stop"] = float(order_stop_level)
                    except Exception:
                        best["broker_stop"] = order_stop_level
                if not live_enabled:
                    self._persist_open_trade(
                        best,
                        direction,
                        ack,
                        risk_used,
                        equity_at_entry,
                        headers,
                        debug,
                        broker_accounts=broker_accounts,
                    )
            except Exception as e:
                self.stderr.write(f"Persist open trade failed: {e}")
        except ExecutionDeferred:
            raise
        except Exception as e:
            self.stderr.write(f"Order failed: {e}")

    def _intent_sessions(self, demo_id):
        if not hasattr(self, "_mirror_sessions"):
            self._mirror_sessions = {}
        return self._mirror_sessions.setdefault(demo_id, {})

    def recover_live_mirror(self, demo_id: str) -> Dict[str, Any]:
        """One bounded LIVE-only attempt, or read-only uncertain-POST recovery."""
        base = str(getattr(settings, "BASE_DIR", None) or os.getcwd())
        store = MirrorStore(base)
        self._mirror_monitor_locked = False
        try:
            with store.lock(demo_id), ExitStack() as resources:
                job = store.load(demo_id)
                if job is None:
                    return {"ok": False, "error": "mirror_intent_missing"}
                if (
                    job["state"] not in TERMINAL_STATES
                    and job["next_attempt_at"] > time.time()
                ):
                    return {"ok": False, **live_metadata(job)}
                if job["state"] in TERMINAL_STATES:
                    getattr(self, "_mirror_sessions", {}).pop(demo_id, None)
                    try:
                        self._ensure_mirror_demo_record(job, store)
                    except ExecutionDeferred:
                        job.update(
                            published=False,
                            next_attempt_at=time.time() + MIRROR_RETRY_SECONDS,
                        )
                        store.save(job)
                        return {"ok": job["state"] == "confirmed", **live_metadata(job)}
                    job["published"] = self._sync_mirror_metadata(job)
                    store.save(job)
                    self._notify_mirror_job(job, store)
                    return {"ok": job["state"] == "confirmed", **live_metadata(job)}
                self._mirror_job = job
                self._mirror_store = store
                self._mirror_resources = resources
                self._mirror_monitor_locked = False
                try:
                    if job["state"] in UNCERTAIN_STATES:
                        result = self._reconcile_live_open(job)
                        if result.get("ok"):
                            job.update(state="confirmed", result=result, error=None)
                        elif result.get("definitively_rejected"):
                            job.update(state="failed", error=result["error"])
                        else:
                            job.update(
                                state="unknown",
                                error=result["error"],
                                next_attempt_at=time.time() + MIRROR_RECONCILE_SECONDS,
                            )
                    else:
                        # Persist the already-confirmed demo without candle/API
                        # reads. This also recovers a crash just after journaling.
                        self._ensure_mirror_demo_record(job, store)
                        check_entry_intent(job)
                        if not live_new_trades_enabled():
                            raise ExecutionDeferred("mirror_live_trading_disabled")
                        context = dict(job["context"])
                        context.pop("demo_ack", None)
                        context.pop("demo_account", None)
                        job["attempts"] += 1
                        store.save(job)
                        result = self._submit_live_mirror_open(**context)
                        if result.get("ok"):
                            job.update(state="confirmed", result=result, error=None)
                        elif job["state"] in UNCERTAIN_STATES:
                            job.update(
                                state="unknown",
                                error=result.get("error"),
                                next_attempt_at=time.time() + MIRROR_RECONCILE_SECONDS,
                            )
                        else:
                            reason = result.get("error") or "live_mirror_failed"
                            if reason == "live_mirror_entry_deadline_expired":
                                raise ExecutionDeferred("mirror_entry_deadline_expired")
                            job.update(
                                state=(
                                    "pending"
                                    if retryable_preflight(reason)
                                    else "failed"
                                ),
                                error=reason,
                                next_attempt_at=time.time() + MIRROR_RETRY_SECONDS,
                            )
                except ExecutionDeferred as exc:
                    if job["state"] in UNCERTAIN_STATES:
                        job.update(
                            state="unknown",
                            error=exc.reason,
                            next_attempt_at=time.time() + MIRROR_RECONCILE_SECONDS,
                        )
                    else:
                        job.update(
                            state=(
                                "pending"
                                if retryable_preflight(exc.reason)
                                else (
                                    "expired"
                                    if "expired" in exc.reason
                                    else "cancelled"
                                )
                            ),
                            error=exc.reason,
                            next_attempt_at=time.time() + MIRROR_RETRY_SECONDS,
                        )
                except Exception as exc:
                    # Never turn an uncertain submission/persistence failure into
                    # a new order. No credentials or response bodies in the journal.
                    job.update(
                        state=(
                            "unknown" if job["state"] in UNCERTAIN_STATES else "pending"
                        ),
                        error=f"mirror_internal_{type(exc).__name__}",
                        next_attempt_at=time.time()
                        + (
                            MIRROR_RECONCILE_SECONDS
                            if job["state"] in UNCERTAIN_STATES
                            else MIRROR_RETRY_SECONDS
                        ),
                    )
                finally:
                    self._mirror_job = None
                    # Release the monitor before notifications or metadata I/O;
                    # the durable submitting/confirmed state protects the live
                    # leg while stop and exit processing proceeds independently.
                    resources.close()
                    self._mirror_monitor_locked = False
                if job["state"] == "pending":
                    job["last_preflight_error"] = job.get("error")
                if job["state"] == "pending" and time.time() >= job["deadline"]:
                    job.update(state="expired", error="mirror_entry_deadline_expired")
                if job["state"] != "pending":
                    getattr(self, "_mirror_sessions", {}).pop(demo_id, None)
                store.save(job)
                job["published"] = self._sync_mirror_metadata(job)
                store.save(job)
                self._notify_mirror_job(job, store)
                self.stdout.write(
                    f"[live-mirror] demo={demo_id} state={job['state']} attempts={job['attempts']} reason={job.get('error') or ''}"
                )
                return {"ok": job["state"] == "confirmed", **live_metadata(job)}
        except BlockingIOError:
            return {"ok": False, "error": "mirror_busy", "execution_status": "pending"}

    def _notify_mirror_job(self, job, store):
        if job["state"] in {
            "unknown",
            "failed",
            "expired",
            "cancelled",
        } and not job.get("notified"):
            detail = job.get("error")
            if job["state"] == "expired" and job.get("last_preflight_error"):
                detail = f"{detail}; last_check={job['last_preflight_error']}"
            self._notify_live_mirror_failure(
                epic=job["context"]["best"]["instrument"]["epic"],
                side=str(job["context"]["best"].get("side") or ""),
                reason=f"{job['state']}: {detail}; demo={job['demo_id']}; live_reference={(job.get('ack') or {}).get('dealReference') or 'unavailable'}",
            )
            job["notified"] = True
            store.save(job)

    @contextmanager
    def _mirror_monitor_lock(self):
        import fcntl

        base = str(getattr(settings, "BASE_DIR", None) or os.getcwd())
        with open(os.path.join(base, ".lock_vse_monitor"), "a+") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ExecutionDeferred("mirror_monitor_busy") from exc
            yield

    def _mirror_demo_record(self, job):
        base = str(getattr(settings, "BASE_DIR", None) or os.getcwd())
        path = os.path.join(base, "data", "open_trades.json")
        try:
            with open(path, encoding="utf-8") as source:
                records = json.load(source)
            rec = next((r for r in records if r.get("id") == job["demo_id"]), None)
        except (OSError, ValueError, TypeError):
            raise ExecutionDeferred("mirror_demo_not_persisted")
        if rec is None:
            raise ExecutionDeferred("mirror_demo_closed_or_missing")
        if any(
            rec.get(k)
            for k in (
                "dry_run",
                "close_pending",
                "strategy_stop_hit",
                "strategy_stop_hit_ts_utc",
                "trail_touch_hit",
                "trail_touch_hit_ts_utc",
                "demo_closed_at_utc",
                "demo_close_pending",
                "live_close_pending",
            )
        ):
            raise ExecutionDeferred("mirror_demo_closing_or_invalidated")
        return rec

    def _ensure_mirror_demo_record(self, job, store):
        if job.get("demo_persisted"):
            return
        context = job["context"]
        demo = context["demo_account"]
        best = dict(
            context["best"],
            stop=context["stop"],
            broker_stop=context["broker_stop"],
            guaranteed_stop=context["use_gslo"],
        )
        with self._mirror_monitor_lock():
            path = os.path.join(str(store.base_dir), "data", "open_trades.json")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as source:
                    records = json.load(source)
                if any(r.get("id") == job["demo_id"] for r in records):
                    job["demo_persisted"] = True
                    store.save(job)
                    return
            self._persist_open_trade(
                best,
                context["direction"],
                context["demo_ack"],
                demo["risk_pct"],
                demo["equity_at_entry"],
                {},
                False,
                broker_accounts={"demo": demo, "live": live_metadata(job)},
                entry_price=context["entry"],
                entry_timestamp=job["created_at"],
                fetch_entry_candle=False,
            )
            self._mirror_demo_record(job)
        job["demo_persisted"] = True
        store.save(job)

    def _sync_mirror_metadata(self, job):
        """Denormalize for display; exit paths also read the durable journal."""
        try:
            if getattr(self, "_mirror_monitor_locked", False):
                return self._write_mirror_metadata(job)
            with self._mirror_monitor_lock():
                return self._write_mirror_metadata(job)
        except ExecutionDeferred:
            return False

    def _write_mirror_metadata(self, job):
        base = str(getattr(settings, "BASE_DIR", None) or os.getcwd())
        path = os.path.join(base, "data", "open_trades.json")
        try:
            with open(path, encoding="utf-8") as source:
                records = json.load(source)
            changed = False
            for rec in records:
                if rec.get("id") != job["demo_id"]:
                    continue
                rec.setdefault("broker_accounts", {})["live"] = live_metadata(job)
                rec["mirror_status"] = job["state"]
                if job["state"] == "confirmed":
                    rec["live_deal_id"] = job["result"]["deal_id"]
                changed = True
            if changed:
                atomic_json(path, records)
            return True
        except (OSError, ValueError, TypeError):
            # Journal remains authoritative; a later monitor can recover metadata.
            self.stderr.write("[live-mirror] trade metadata sync deferred")
            return False

    def _reconcile_live_open(self, job):
        """Only resolve the saved broker reference. Never guess or resubmit."""
        ack = job.get("ack") or {}
        if not ack.get("dealReference"):
            return {
                "ok": False,
                "error": "live_open_outcome_unknown_no_reference_manual_reconciliation_required",
            }
        headers = get_token_headers_with_retry_for_base(
            LIVE_CAPITAL_BASE, retries=1, debug=False
        )
        headers = dict(headers)
        headers["X-CAP-ACCOUNT-ID"] = job["account_id"]
        confirmed = resolve_confirm(
            LIVE_CAPITAL_BASE,
            headers,
            {"dealReference": ack["dealReference"]},
            attempts=1,
            timeout=3,
        )
        status = str(confirmed.get("confirm_status") or "").upper()
        if status in {"REJECTED", "FAILED", "ERROR"}:
            return {
                "ok": False,
                "definitively_rejected": True,
                "error": f"live_confirm_{status.lower()}",
            }
        if status == "ACCEPTED" and confirmed.get("dealId"):
            return {
                "ok": True,
                **job["prepared_result"],
                "deal_id": confirmed["dealId"],
            }
        return {"ok": False, "error": "live_confirmation_pending"}

    def _notify_live_mirror_failure(self, epic: str, side: str, reason: str) -> None:
        try:
            uncertain = str(reason).startswith("unknown:")
            subj = (
                "Live mirror outcome unresolved"
                if uncertain
                else "Live mirror execution failed"
            )
            explanation = (
                "The demo trade opened. The live order may also have opened, but its outcome is not confirmed. "
                "No duplicate order will be submitted. A saved broker reference is reconciled automatically; "
                "if no reference is available, verify the live position in the broker account manually."
                if uncertain
                else "The demo trade opened, but the live mirror did not complete within its safety checks. "
                "The failed live entry will not be chased later."
            )
            text = (
                f"Instrument: {epic}\n"
                f"Side: {side}\n\n"
                f"{explanation}\n"
                f"Reason: {reason}\n"
            )
            html = (
                f'<div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;">'
                f'<h2 style="margin:0 0 12px 0;">{subj}</h2>'
                f"<p><strong>Instrument:</strong> {epic}</p>"
                f"<p><strong>Side:</strong> {side}</p>"
                f"<p>{explanation}</p>"
                f'<p style="margin-top:12px;">{reason}</p>'
                f"</div>"
            )
            _send_owner_email(subj, text, html)
        except Exception:
            pass

    def _submit_live_mirror_open(
        self,
        *,
        best: Dict[str, Any],
        direction: str,
        market: bool,
        entry: Optional[float],
        stop: Optional[float],
        broker_stop: Optional[float],
        strat: Optional[str],
        risk_target_pct: float,
        min_risk_utilization: float,
        use_gslo: bool,
        debug: bool,
    ) -> Dict[str, Any]:
        """
        Best-effort live mirror open on Capital LIVE base.
        Returns {'ok': bool, ...details...}.
        """
        out: Dict[str, Any] = {
            "ok": False,
            "account": "live",
            "base_url": LIVE_CAPITAL_BASE,
        }
        inst = (best.get("instrument") or {}) if isinstance(best, dict) else {}
        epic = inst.get("epic")
        if not epic:
            out["error"] = "missing_epic"
            return out

        job = getattr(self, "_mirror_job", None)
        sessions = self._intent_sessions(job["demo_id"]) if job else {}
        if "live" not in sessions:
            try:
                sessions["live"] = get_token_headers_with_retry_for_base(
                    LIVE_CAPITAL_BASE,
                    debug=debug,
                    retries=1 if job else 3,
                    base_delay=0.7,
                )
            except Exception as exc:
                out["error"] = f"live_login_failed_{type(exc).__name__}"
                return out

        hdrs = dict(sessions["live"])
        try:
            from decouple import config as _dc

            api_key = _dc("CAPITAL_API_KEY", default=None)
            if api_key:
                hdrs["X-CAP-API-KEY"] = api_key
        except Exception:
            pass
        hdrs.setdefault("Accept", "application/json")
        hdrs.setdefault("Content-Type", "application/json")

        try:
            funds = fetch_account_funds(
                LIVE_CAPITAL_BASE, hdrs, require_positive=True, attempts=1 if job else 3
            )
        except AccountDataError as exc:
            if exc.reason.endswith(("_http_401", "_http_403")):
                sessions.pop("live", None)
            out["error"] = f"live_{exc.reason}"
            return out
        if job and job.setdefault("account_id", funds.account_id) != funds.account_id:
            out["error"] = "live_mirror_account_changed"
            return out
        cash_balance = funds.cash_balance
        account_ccy = funds.currency
        hdrs["X-CAP-ACCOUNT-ID"] = funds.account_id

        try:
            live_risk_target = float(risk_target_pct)
        except Exception:
            live_risk_target = 0.0
        if not math.isfinite(live_risk_target) or live_risk_target <= 0:
            out["error"] = "live_risk_pct_invalid"
            return out
        live_risk_target = min(float(live_risk_target), 0.01)
        try:
            min_risk_utilization = float(min_risk_utilization)
        except Exception:
            out["error"] = "live_min_risk_utilization_invalid"
            return out
        if not math.isfinite(min_risk_utilization) or not (
            0.0 <= min_risk_utilization <= 1.0
        ):
            out["error"] = "live_min_risk_utilization_invalid"
            return out

        px_entry = None
        try:
            if entry is not None:
                px_entry = float(entry)
        except Exception:
            px_entry = None
        if px_entry is None:
            try:
                pr = requests.get(
                    broker_url(LIVE_CAPITAL_BASE, "prices", epic),
                    headers=hdrs,
                    params={"resolution": "DAY", "max": 1},
                    allow_redirects=False,
                    timeout=20,
                )
                if pr.ok:
                    p = (pr.json() or {}).get("prices") or []
                    if p:
                        cp = p[0].get("closePrice") or {}
                        bid = float(cp.get("bid") or 0.0)
                        ask = float(cp.get("ask") or 0.0)
                        if bid > 0 and ask > 0:
                            px_entry = (bid + ask) / 2.0
                        elif bid > 0:
                            px_entry = bid
                        elif ask > 0:
                            px_entry = ask
            except Exception:
                px_entry = None
        try:
            px_strategy_stop = float(stop) if stop is not None else None
        except Exception:
            px_strategy_stop = None
        try:
            px_broker_stop = float(broker_stop) if broker_stop is not None else None
        except Exception:
            px_broker_stop = None
        if px_broker_stop is None:
            px_broker_stop = px_strategy_stop
        if not (
            isinstance(px_entry, (int, float))
            and isinstance(px_strategy_stop, (int, float))
            and px_entry != px_strategy_stop
        ):
            out["error"] = "invalid_entry_or_stop_for_live"
            return out

        # Use a single live rules snapshot for GSLO, order increments and
        # margin sizing. The executable price is still read separately, last.
        mkt_meta = _get_market_meta(epic, hdrs, debug=debug, base_url=LIVE_CAPITAL_BASE)
        instrument = mkt_meta.get("instrument")
        if not isinstance(instrument, dict) or instrument.get("epic") != epic:
            out["error"] = "live_pre_exec_market_details_unavailable"
            return out
        live_use_gslo = (
            bool(use_gslo) and instrument.get("guaranteedStopAllowed") is not False
        )
        gslo_min_pct = None
        if live_use_gslo:
            rules = mkt_meta.get("dealingRules") or {}
            mg = rules.get("minGuaranteedStopDistance") or {}
            if isinstance(mg, dict) and str(mg.get("unit")).upper() == "PERCENTAGE":
                gslo_min_pct = _num(mg)
        if live_use_gslo and isinstance(gslo_min_pct, float):
            try:
                _persist_gslo_min_stop_pct(epic, gslo_min_pct)
            except Exception:
                pass

        # Keep broker GSLO away from strategy stop and clamp by live broker minimum.
        if live_use_gslo:
            try:
                bs = _compute_broker_stop_from_strategy(
                    float(px_entry),
                    float(px_strategy_stop),
                    direction,
                    gslo_min_pct=gslo_min_pct,
                )
                if isinstance(bs, (int, float)) and math.isfinite(float(bs)):
                    px_broker_stop = float(bs)
            except Exception:
                pass
        elif px_broker_stop is None:
            px_broker_stop = float(px_strategy_stop)

        # Risk sizing stays tied to strategy stop (1% policy).
        stop_dist = abs(float(px_entry) - float(px_strategy_stop))
        if not (stop_dist > 0 and math.isfinite(stop_dist)):
            out["error"] = "live_stop_distance_invalid"
            return out

        min_size, size_step = _get_size_rules(
            epic, hdrs, debug=debug, base_url=LIVE_CAPITAL_BASE, market_meta=mkt_meta
        )
        inst_ccy, mult = _extract_inst_ccy_and_multiplier(mkt_meta)
        fx = (
            _fx_rate(
                inst_ccy, account_ccy, hdrs, debug=debug, base_url=LIVE_CAPITAL_BASE
            )
            if inst_ccy and account_ccy
            else 1.0
        )
        per_unit_account = (
            float(stop_dist)
            * float(mult if (isinstance(mult, (int, float)) and mult > 0) else 1.0)
            * float(fx)
        )
        if not (per_unit_account > 0 and math.isfinite(per_unit_account)):
            per_unit_account = float(stop_dist)

        def _risk_for_qty(qty_value: float) -> Optional[float]:
            try:
                if qty_value <= 0 or not math.isfinite(qty_value):
                    return None
                return (float(per_unit_account) * float(qty_value)) / float(
                    cash_balance
                )
            except Exception:
                return None

        def _qty_for_risk(rfrac: float) -> Tuple[Optional[float], Optional[float]]:
            try:
                if rfrac <= 0 or not math.isfinite(rfrac):
                    return None, None
                amt = float(cash_balance) * float(rfrac)
                raw = amt / float(per_unit_account)
                rounded = _round_down_to_step(raw, size_step)
                if rounded < float(size_step):
                    return None, float(raw)
                return float(round(rounded, 6)), float(raw)
            except Exception:
                return None, None

        qty, raw_qty = _qty_for_risk(live_risk_target)
        if qty is None:
            out["error"] = (
                f"live_size_below_step raw={(raw_qty if isinstance(raw_qty, (int, float)) else 0.0):.8f} step={float(size_step):.8f}"
            )
            return out
        if qty < float(min_size):
            out["error"] = (
                f"live_min_size_exceeds_risk min={float(min_size):.8f} qty={float(qty):.8f}"
            )
            return out

        def _live_margin(size):
            return _estimate_margin_required(
                epic,
                hdrs,
                float(size),
                px_entry,
                debug=debug,
                account_ccy=account_ccy,
                base_url=LIVE_CAPITAL_BASE,
                market_meta=mkt_meta,
                conversion_rate=fx,
            )

        margin_cap = 0.20 * float(cash_balance)
        try:
            est_min_margin = _live_margin(min_size)
        except Exception:
            est_min_margin = None
        if est_min_margin is not None and est_min_margin > margin_cap + 1e-9:
            out["error"] = (
                f"live_min_size_exceeds_margin_cap min={float(min_size):.8f} "
                f"margin_cap={float(margin_cap):.8f} est_margin={float(est_min_margin):.8f}"
            )
            return out

        try:
            est_margin = _live_margin(qty)
        except Exception:
            est_margin = None
        if est_margin is None:
            est_margin = float("inf")
        if est_margin > margin_cap + 1e-9:
            factor = max(0.0, min(1.0, float(margin_cap) / float(est_margin)))
            original_qty = float(qty)
            original_risk = float(_risk_for_qty(original_qty) or live_risk_target)
            adjusted_risk = float(live_risk_target) * float(factor)
            if adjusted_risk <= 0:
                adjusted_risk = min(0.0001, float(live_risk_target))
            qty2, _ = _qty_for_risk(adjusted_risk)
            if qty2 is None:
                out["error"] = "live_margin_cap_reduction_below_step"
                return out
            qty = float(qty2)
            final_est_margin = None
            for _ in range(8):
                final_est_margin = _live_margin(qty)
                if (
                    final_est_margin is not None
                    and final_est_margin <= margin_cap + 1e-9
                ):
                    break
                reduced_qty = _round_down_to_step(float(qty) * 0.5, size_step)
                if reduced_qty < float(size_step):
                    break
                qty = float(round(reduced_qty, 6))
            if qty < float(min_size):
                out["error"] = (
                    f"live_min_size_exceeds_margin_cap min={float(min_size):.8f} qty={float(qty):.8f}"
                )
                return out
            final_est_margin = _live_margin(qty)
            if final_est_margin is None or final_est_margin > margin_cap + 1e-9:
                out["error"] = "live_margin_cap_unresolved_after_reduction"
                return out
            if debug:
                try:
                    self.stdout.write(
                        self.style.WARNING(
                            "LIVE mirror risk adjusted for 20% margin cap: "
                            f"risk≈{original_risk*100:.3f}% size={_fmt_qty(original_qty)} "
                            f"-> risk≈{float(_risk_for_qty(qty) or 0.0)*100:.3f}% size={_fmt_qty(qty)}"
                        )
                    )
                except Exception:
                    pass

        risk_used_live_raw = _risk_for_qty(qty)
        risk_utilization_live = _risk_utilization(
            risk_used_live_raw,
            live_risk_target,
        )
        if not _risk_utilization_is_sufficient(
            risk_used_live_raw,
            live_risk_target,
            min_risk_utilization,
        ):
            out.update(
                {
                    "error": "live_risk_utilization_below_min",
                    "risk_target_pct": float(live_risk_target),
                    "risk_actual_pct": (
                        float(risk_used_live_raw)
                        if isinstance(risk_used_live_raw, (int, float))
                        else None
                    ),
                    "risk_utilization": (
                        float(risk_utilization_live)
                        if isinstance(risk_utilization_live, (int, float))
                        else None
                    ),
                    "min_risk_utilization": float(min_risk_utilization),
                }
            )
            return out
        risk_used_live = float(risk_used_live_raw)

        order: Dict[str, Any] = {
            "epic": epic,
            "direction": direction,
            "size": round(qty, 6),
            "forceOpen": True,
            "guaranteedStop": bool(live_use_gslo),
            "expiry": "-",
            "metadata": {
                "strategy": strat or "unknown",
                "source": "daxsnack.setup_of_the_day.live_mirror",
            },
        }
        if market:
            order.update({"orderType": "MARKET", "timeInForce": "FILL_OR_KILL"})
        else:
            if entry is None:
                out["error"] = "live_limit_missing_entry"
                return out
            order.update(
                {
                    "orderType": "LIMIT",
                    "level": float(entry),
                    "timeInForce": "GOOD_TILL_CANCELLED",
                }
            )
        order["stopLevel"] = (
            float(px_broker_stop)
            if isinstance(px_broker_stop, (int, float))
            else float(px_strategy_stop)
        )

        def _submit_live_open(
            cur_order: Dict[str, Any],
        ) -> tuple[bool, Dict[str, Any], str]:
            stage = "pre_submit"

            def guard(order):
                nonlocal stage
                _before_live_open(order)
                stage = "submit"

            def remember(ack):
                nonlocal stage
                stage = "ack_persistence"
                job["ack"] = dict(ack)
                self._mirror_store.save(job)
                stage = "confirmation"

            try:
                ok_live, ack_live, err_live, _ = submit_open_order(
                    LIVE_CAPITAL_BASE,
                    cur_order,
                    debug=debug,
                    headers=hdrs,
                    before_submit=guard,
                    on_ack=remember if job else None,
                    confirm_attempts=1 if job else 7,
                    confirm_timeout=3 if job else 20,
                    recover_from_positions=not bool(job),
                    timeout=5 if job else 30,
                )
            except Exception as exc:
                # Only a guard refusal proves POST did not run. After that
                # boundary, keep the submitting journal for reconciliation.
                error = f"live_{stage}_failed_{type(exc).__name__}"
                if stage == "pre_submit":
                    if job:
                        if job["state"] == "submitting":
                            # The journal write or its final checks failed
                            # inside before_submit. POST has not been called.
                            error = (
                                f"live_pre_submit_journal_failed_{type(exc).__name__}"
                            )
                            for field in (
                                "submitted_at",
                                "order",
                                "quote",
                                "prepared_result",
                            ):
                                job.pop(field, None)
                        job["state"] = "pending"
                    if isinstance(exc, ExecutionDeferred):
                        error = f"live_{exc.reason}"
                        if exc.reason.endswith(("_http_401", "_http_403")):
                            sessions.pop(
                                (
                                    "demo"
                                    if exc.reason.startswith("pre_exec_demo_")
                                    else "live"
                                ),
                                None,
                            )
                return False, {}, error
            if str(err_live).startswith(("open_http_401:", "open_http_403:")):
                sessions.pop("live", None)
            ack_out = ack_live if isinstance(ack_live, dict) else {}
            rejected = _resize_retry_allowed(err_live, ack_out) or str(
                err_live
            ).startswith(
                tuple(
                    f"open_http_{status}:" for status in (401, 403, 404, 405, 422, 429)
                )
            )
            if job and not ok_live and rejected:
                # Only an explicit rejection makes another POST safe.
                job.update(
                    state="pending",
                    ack=ack_out,
                    last_rejection={"error": str(err_live), "ack": ack_out},
                )
                self._mirror_store.save(job)
            return bool(ok_live), ack_out, str(err_live or "")

        def _emit_live_retry_reason(prefix: str, err_msg: str) -> None:
            msg = str(err_msg or "").strip() or "live_order_failed"
            try:
                self.stderr.write(f"{prefix}: {msg}")
            except Exception:
                pass

        def _before_live_open(cur_order):
            nonlocal risk_used_live, per_unit_account, px_entry
            job = getattr(self, "_mirror_job", None)
            if job:
                check_entry_intent(job)
                if not live_new_trades_enabled():
                    raise ExecutionDeferred("mirror_live_trading_disabled")
                self._mirror_demo_record(job)
                if "demo" not in sessions:
                    try:
                        sessions["demo"] = get_token_headers_with_retry(
                            debug=False, retries=1
                        )
                    except Exception as exc:
                        raise ExecutionDeferred(
                            f"pre_exec_demo_login_failed_{type(exc).__name__}"
                        ) from exc
                demo_positions = _mirror_positions(
                    CAPITAL_BASE, sessions["demo"], "demo"
                )
                matches = [
                    p
                    for p in demo_positions
                    if (p.get("position") or {}).get("dealId") == job["demo_id"]
                ]
                if not matches:
                    raise ExecutionDeferred("mirror_demo_closed_or_missing")
                position = matches[0]["position"]
                demo_epic = (matches[0].get("market") or {}).get(
                    "epic"
                ) or position.get("epic")
                if (
                    len(matches) != 1
                    or (demo_epic and demo_epic != epic)
                    or position.get("direction", direction) != direction
                ):
                    raise ExecutionDeferred("mirror_demo_position_mismatch")
                positions = _mirror_positions(LIVE_CAPITAL_BASE, hdrs, "live")
                if any(
                    str(
                        (p.get("market") or {}).get("epic")
                        or (p.get("position") or {}).get("epic")
                    ).upper()
                    == str(epic).upper()
                    for p in positions
                ):
                    raise ExecutionDeferred("mirror_live_position_already_exists")
            else:
                # Preserve the legacy injected guard for direct callers. Stream
                # mirror intents instead retain their already-validated D signal.
                pre_submit_guard = getattr(self, "pre_submit_guard", None)
                if callable(pre_submit_guard):
                    refreshed = pre_submit_guard(
                        cur_order,
                        cash_balance,
                        live_risk_target,
                        per_unit_account,
                        px_entry,
                        px_strategy_stop,
                        min_size,
                        size_step,
                        min_risk_utilization,
                    )
                    risk_used_live = refreshed["risk_pct"]
                    per_unit_account = refreshed["per_unit_account"]
                    px_entry = refreshed["price"]
            provider = getattr(self, "execution_quote_provider", fetch_execution_quote)
            side_name = "long" if direction == "BUY" else "short"
            quote = provider(
                LIVE_CAPITAL_BASE,
                hdrs,
                str(epic),
                side_name,
                timezone_offset_hours=funds.timezone_offset_hours,
            )
            quote = validate_quote(quote, side_name)
            if quote.get("base_url") != LIVE_CAPITAL_BASE.rstrip("/") or quote.get(
                "epic"
            ) != str(epic):
                raise ExecutionDeferred("pre_exec_quote_account_or_epic_mismatch")
            if job:
                check_entry_intent(job, quote)
            if (side_name == "long" and quote["bid"] <= px_strategy_stop) or (
                side_name == "short" and quote["ofr"] >= px_strategy_stop
            ):
                raise ExecutionDeferred("pre_exec_stop_invalidated_before_entry")
            price = quote["price"]
            old_distance = abs(float(px_entry) - px_strategy_stop)
            new_per_unit = (
                per_unit_account * abs(price - px_strategy_stop) / old_distance
            )
            original_qty = float(cur_order["size"])
            revised_qty = _round_down_to_step(
                min(
                    original_qty,
                    cash_balance * live_risk_target / new_per_unit,
                    original_qty * px_entry / price,
                ),
                size_step,
            )
            revised_risk = revised_qty * new_per_unit / cash_balance
            if revised_qty < min_size or not _risk_utilization_is_sufficient(
                revised_risk, live_risk_target, min_risk_utilization
            ):
                raise ExecutionDeferred("pre_exec_quote_requires_resizing")
            cur_order["size"] = revised_qty
            if live_use_gslo:
                cur_order["stopLevel"] = _compute_broker_stop_from_strategy(
                    price, px_strategy_stop, direction, gslo_min_pct=gslo_min_pct
                )
            risk_used_live, per_unit_account, px_entry = (
                revised_risk,
                new_per_unit,
                price,
            )
            if job:
                # Slow quote/account reads happen outside the exit-monitor lock.
                # Serialize only the final local recheck and order submission.
                if not self._mirror_monitor_locked:
                    self._mirror_resources.enter_context(self._mirror_monitor_lock())
                    self._mirror_monitor_locked = True
                self._mirror_demo_record(job)
                check_entry_intent(job, quote)
                validate_quote(quote, side_name)
                job.update(
                    state="submitting",
                    submitted_at=time.time(),
                    ack={},
                    order=dict(cur_order),
                    account_id=funds.account_id,
                    quote={
                        k: quote[k]
                        for k in ("bid", "ofr", "timestamp", "age_seconds", "source")
                    },
                    prepared_result={
                        "size": revised_qty,
                        "direction": direction,
                        "risk_pct": revised_risk,
                        "risk_actual_pct": revised_risk,
                        "risk_target_pct": live_risk_target,
                        "risk_utilization": revised_risk / live_risk_target,
                        "min_risk_utilization": min_risk_utilization,
                        "equity_at_entry": cash_balance,
                        "guaranteed_stop": live_use_gslo,
                        "stop": cur_order["stopLevel"],
                        "strategy_stop": px_strategy_stop,
                        "base_url": LIVE_CAPITAL_BASE,
                    },
                )
                self._mirror_store.save(job)
                check_entry_intent(job, quote)
            validate_quote(quote, side_name)

        ok_open, ack, err_open = _submit_live_open(order)
        if not ok_open and _resize_retry_allowed(err_open, ack):
            retry_base_risk = float(risk_used_live)
            _emit_live_retry_reason(
                f"LIVE mirror initial order rejected at risk%≈{retry_base_risk*100:.3f}",
                err_open or "live_order_failed",
            )
            for next_risk in _risk_retry_targets(
                retry_base_risk,
                live_risk_target,
                min_risk_utilization,
            ):
                q2, _ = _qty_for_risk(next_risk)
                if q2 is None or q2 < float(min_size):
                    continue
                if q2 >= float(order.get("size") or 0.0):
                    continue
                candidate_risk = _risk_for_qty(q2)
                candidate_utilization = _risk_utilization(
                    candidate_risk,
                    live_risk_target,
                )
                if not _risk_utilization_is_sufficient(
                    candidate_risk,
                    live_risk_target,
                    min_risk_utilization,
                ):
                    err_open = "live_risk_utilization_below_min_after_retry"
                    out.update(
                        {
                            "risk_target_pct": float(live_risk_target),
                            "risk_actual_pct": (
                                float(candidate_risk)
                                if isinstance(candidate_risk, (int, float))
                                else None
                            ),
                            "risk_utilization": (
                                float(candidate_utilization)
                                if isinstance(candidate_utilization, (int, float))
                                else None
                            ),
                            "min_risk_utilization": float(min_risk_utilization),
                        }
                    )
                    _emit_live_retry_reason(
                        "LIVE mirror retry skipped",
                        (
                            f"{err_open}: risk≈"
                            f"{float(candidate_risk or 0.0) * 100:.3f}% "
                            f"utilization≈"
                            f"{float(candidate_utilization or 0.0) * 100:.1f}% "
                            f"minimum={float(min_risk_utilization) * 100:.1f}%"
                        ),
                    )
                    break
                order["size"] = float(round(q2, 6))
                risk_used_live = float(candidate_risk)
                if debug:
                    try:
                        self.stdout.write(
                            self.style.WARNING(
                                f"LIVE mirror retry with lower risk%≈{risk_used_live*100:.3f} size={_fmt_qty(order['size'])}"
                            )
                        )
                    except Exception:
                        pass
                ok_open, ack, err_open = _submit_live_open(order)
                if ok_open:
                    break
                if not _resize_retry_allowed(err_open, ack):
                    break
                _emit_live_retry_reason(
                    f"LIVE mirror retry rejected at risk%≈{risk_used_live*100:.3f} size={_fmt_qty(order['size'])}",
                    err_open or "live_order_failed",
                )
        if not ok_open:
            out["error"] = err_open or "live_order_failed"
            return out

        try:
            if isinstance(ack, dict) and "size" not in ack:
                ack["size"] = order.get("size")
        except Exception:
            pass

        deal_id = ack.get("dealId") if isinstance(ack, dict) else None
        if (
            getattr(self, "_mirror_job", None)
            and ack.get("confirm_status") != "ACCEPTED"
        ):
            out["error"] = "live_confirmation_pending"
            return out
        if not isinstance(deal_id, str) or not deal_id:
            out["error"] = "live_order_missing_deal_id"
            return out

        out.update(
            {
                "ok": True,
                "deal_id": str(deal_id),
                "size": float(order.get("size") or qty),
                "risk_pct": float(risk_used_live),
                "risk_target_pct": float(live_risk_target),
                "risk_actual_pct": float(risk_used_live),
                "risk_utilization": float(
                    _risk_utilization(risk_used_live, live_risk_target) or 0.0
                ),
                "min_risk_utilization": float(min_risk_utilization),
                "equity_at_entry": float(cash_balance),
                "direction": str(direction),
                "stop": float(order.get("stopLevel")),
                "strategy_stop": float(px_strategy_stop),
                "guaranteed_stop": bool(live_use_gslo),
                "ack": ack,
            }
        )
        return out

    def _update_account_snapshot(self, headers: Dict[str, str]) -> None:
        from core.management.commands.account_snapshot import Command as SnapshotCommand

        SnapshotCommand(stdout=self.stdout, stderr=self.stderr).handle(
            debug=False, token_headers=headers
        )

    # --- open trade persistence -------------------------------------------------
    def _persist_open_trade_preview(
        self,
        best: Dict[str, Any],
        direction: str,
        ack: Optional[Dict[str, Any]],
        risk_pct: Optional[float],
        equity_at_entry: Optional[float],
        headers: Dict[str, str],
        debug: bool,
        broker_accounts: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Persist an open-trade preview when --dry-run is used so the monitoring job can be vetted.
        """
        self._persist_open_trade(
            best,
            direction,
            ack,
            risk_pct,
            equity_at_entry,
            headers,
            debug,
            dry_run=True,
            broker_accounts=broker_accounts,
        )

    def _persist_open_trade(
        self,
        best: Dict[str, Any],
        direction: str,
        ack: Optional[Dict[str, Any]],
        risk_pct: Optional[float],
        equity_at_entry: Optional[float],
        headers: Dict[str, str],
        debug: bool,
        dry_run: bool = False,
        broker_accounts: Optional[Dict[str, Any]] = None,
        entry_price: Optional[float] = None,
        entry_timestamp: Optional[float] = None,
        fetch_entry_candle: bool = True,
    ) -> None:
        import time
        from datetime import datetime, timezone

        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        path = os.path.join(str(base_dir), "data", "open_trades.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)

        # Load current open trades
        open_trades = []
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    open_trades = json.load(f) or []
                if not isinstance(open_trades, list):
                    raise ValueError("open_trades must be a list")
            except (OSError, ValueError) as exc:
                raise RuntimeError("Cannot safely update open_trades.json") from exc

        # The demo leg is persisted before live I/O. Updating its mirror result
        # must not append a duplicate or fetch another candle as an entry price.
        deal_id = ack.get("dealId") if isinstance(ack, dict) else None
        for existing in open_trades:
            if deal_id and existing.get("id") == deal_id:
                if broker_accounts is not None:
                    existing["broker_accounts"] = broker_accounts
                    live = broker_accounts.get("live") or {}
                    if live.get("deal_id"):
                        existing["live_deal_id"] = live["deal_id"]
                    existing["mirror_status"] = live.get(
                        "execution_status",
                        "confirmed" if live.get("deal_id") else "pending",
                    )
                    atomic_json(path, open_trades)
                return

        # Determine sizing used
        qty = None
        try:
            # ack may include deal size; otherwise derive from best/raw if present
            if isinstance(ack, dict):
                qty = ack.get("size") or ack.get("qty")
            if qty is None:
                # We mirrored qty from risk sizing in execute_setup; not directly exposed here.
                # Best-effort: default to 1.0 when missing.
                qty = 1.0
            qty = float(qty)
        except Exception:
            qty = 1.0

        # Instrument / strategy context
        inst = (best.get("instrument") or {}) if isinstance(best, dict) else {}
        epic = inst.get("epic")
        side = (best.get("side") or "").strip().lower() or (
            "long" if direction == "BUY" else "short"
        )
        strat = (best.get("strategy") or "").strip()

        # Capture entry candle volume and entry price reference
        entry_px = entry_price
        entry_vol = None
        entry_candle_ts = None
        try:
            # Pull last daily candle and merge partial for today to align with entry time
            df = (
                fetch_last_n_day_candles(
                    epic=epic, token_headers=headers, max_n=3, debug=debug
                )
                if fetch_entry_candle
                else None
            )
            df = (
                _maybe_merge_partial_today(
                    df,
                    epic,
                    headers,
                    tz_name="UTC",  # align entry candle synthesis with UTC day boundary
                    intraday_resolution="HOUR",
                    debug=debug,
                )
                if fetch_entry_candle
                else None
            )
            if df is not None and not df.empty:
                entry_px = float(df["close"].iloc[-1])
                entry_vol = float(df["volume"].iloc[-1])
                try:
                    entry_candle_ts = (
                        df.index[-1]
                        .to_pydatetime()
                        .astimezone(timezone.utc)
                        .isoformat()
                    )
                except Exception:
                    entry_candle_ts = df.index[-1].isoformat()
        except Exception:
            pass

        # Time bookkeeping for scheduler alignment
        now = (
            datetime.fromtimestamp(entry_timestamp, timezone.utc)
            if entry_timestamp is not None
            else datetime.now(timezone.utc)
        )
        check_minute_utc = now.hour * 60 + now.minute

        # Build trade record
        # Instrument details for UI
        instrument = {
            "epic": epic,
            "symbol": inst.get("symbol"),
            "name": inst.get("name") or inst.get("symbol"),
            "tv_symbol": inst.get("tv_symbol"),
        }

        rec: Dict[str, Any] = {
            "id": (ack.get("dealId") if isinstance(ack, dict) else None)
            or f"local-{int(time.time())}",
            "source": "daxsnack.setup_of_the_day",
            "strategy": strat or "Volume Second Entry",
            "epic": epic,
            "instrument": instrument,
            "direction": direction,
            "side": side,
            "size": float(qty),
            "risk_pct": float(risk_pct) if isinstance(risk_pct, (int, float)) else None,
            "risk_pct_initial": (
                float(risk_pct) if isinstance(risk_pct, (int, float)) else None
            ),
            "equity_at_entry": (
                float(equity_at_entry)
                if isinstance(equity_at_entry, (int, float))
                else None
            ),
            "entry_time_utc": now.isoformat(),
            "entry_candle_ts_utc": entry_candle_ts,
            "entry_price_est": (
                float(entry_px) if isinstance(entry_px, (int, float)) else None
            ),
            "entry_volume": (
                float(entry_vol) if isinstance(entry_vol, (int, float)) else None
            ),
            "stop": (
                float(best.get("stop"))
                if isinstance(best.get("stop"), (int, float))
                else best.get("stop")
            ),
            "broker_stop": (
                float(best.get("broker_stop"))
                if isinstance(best.get("broker_stop"), (int, float))
                else best.get("broker_stop")
            ),
            # Persist the initial stop at entry time for correct UI/email labelling later
            "initial_stop": (
                float(best.get("stop"))
                if isinstance(best.get("stop"), (int, float))
                else None
            ),
            "strategy_stop": (
                float(best.get("strategy_stop"))
                if isinstance(best.get("strategy_stop"), (int, float))
                else (
                    float(best.get("stop"))
                    if isinstance(best.get("stop"), (int, float))
                    else best.get("strategy_stop")
                )
            ),
            "check_minute_utc": int(check_minute_utc),
            "dry_run": bool(dry_run),
        }

        # Hidden multi-account trade metadata (not rendered in UI).
        if isinstance(broker_accounts, dict) and broker_accounts:
            rec["broker_accounts"] = broker_accounts
            try:
                demo_acc = broker_accounts.get("demo") or {}
                live_acc = broker_accounts.get("live") or {}
                if isinstance(demo_acc, dict):
                    ddid = demo_acc.get("deal_id")
                    if isinstance(ddid, str) and ddid:
                        rec["demo_deal_id"] = ddid
                if isinstance(live_acc, dict):
                    ldid = live_acc.get("deal_id")
                    if isinstance(ldid, str) and ldid:
                        rec["live_deal_id"] = ldid
            except Exception:
                pass

        # Persist broker references when available
        try:
            if isinstance(ack, dict):
                ref = ack.get("dealReference")
                if ref:
                    rec["deal_reference"] = ref
        except Exception:
            pass

        # Tag GSLO usage if present in best
        try:
            if bool(best.get("guaranteed_stop")):
                rec["guaranteed_stop"] = True
        except Exception:
            pass

        # Only persist for Volume Second Entry
        if rec.get("strategy") != "Volume Second Entry":
            return

        open_trades.append(rec)
        try:
            atomic_json(path, open_trades)
            self.stdout.write(
                self.style.SUCCESS(f"Open trade recorded for monitoring → {path}")
            )
        except Exception as e:
            self.stderr.write(f"Failed to write {path}: {e}")
