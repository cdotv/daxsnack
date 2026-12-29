"""
Lightweight metrics aggregator for realized trade statistics.

Reads closed_trades.json and produces per-instrument and aggregate stats into
instrument_stats.json. Intended to be called from cron-driven commands after
trade lifecycle events (e.g., monitor_vse_exits).
"""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple


def _now_iso() -> str:
    try:
        return datetime.now(timezone.utc).isoformat()
    except Exception:
        return ""


def _safe_num(x: Any) -> float | None:
    try:
        n = float(x)
        if math.isfinite(n):
            return n
    except Exception:
        return None
    return None


def _norm_epic(rec: dict) -> str:
    try:
        ep = (
            rec.get("epic")
            or (rec.get("instrument") or {}).get("epic")
            or (rec.get("instrument") or {}).get("symbol")
        )
        if ep:
            return str(ep).upper()
    except Exception:
        pass
    return "UNKNOWN"


def _init_bucket(ccy: str) -> Dict[str, Any]:
    empty_side = {"trades": 0, "wins": 0, "losses": 0, "draws": 0, "pnl_total": 0.0}
    return {
        "trades": 0,
        "wins": 0,
        "losses": 0,
        "draws": 0,
        "win_rate": 0.0,
        "pnl_total": 0.0,
        "pnl_avg": 0.0,
        "pnl_best": None,
        "pnl_worst": None,
        "pnl_ccy": ccy,
        "returns": [],
        "ret_best": None,
        "ret_worst": None,
        "ret_avg_win": None,
        "ret_avg_loss": None,
        "volatility": None,
        "volatility_ann": None,
        "sharpe": None,
        "return_dates": [],
        "by_side": {
            "long": dict(empty_side),
            "short": dict(empty_side),
            "": dict(empty_side),
        },
        "reasons": {},
    }


def _accumulate(
    bucket: Dict[str, Any],
    pnl: float,
    side: str,
    reason: str,
    pct_ret: float | None,
    dt_iso: str | None,
) -> None:
    bucket["trades"] += 1
    bucket["pnl_total"] += pnl
    if pnl > 0:
        bucket["wins"] += 1
    elif pnl < 0:
        bucket["losses"] += 1
    else:
        bucket["draws"] += 1
    bucket["pnl_best"] = (
        pnl if bucket["pnl_best"] is None else max(bucket["pnl_best"], pnl)
    )
    bucket["pnl_worst"] = (
        pnl if bucket["pnl_worst"] is None else min(bucket["pnl_worst"], pnl)
    )
    # Per-side counters
    s = side or ""
    if "by_side" not in bucket:
        bucket["by_side"] = {}
    if s not in bucket["by_side"] or not bucket["by_side"].get(s):
        bucket["by_side"][s] = {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "draws": 0,
            "pnl_total": 0.0,
        }
    bside = bucket["by_side"][s]
    bside["trades"] += 1
    bside["pnl_total"] += pnl
    if pnl > 0:
        bside["wins"] += 1
    elif pnl < 0:
        bside["losses"] += 1
    else:
        bside["draws"] += 1
    # Reason histogram
    bucket["reasons"][reason] = bucket["reasons"].get(reason, 0) + 1
    # Returns tracking for simple Sharpe approximation
    if pct_ret is not None and math.isfinite(pct_ret):
        bucket.setdefault("returns", []).append(float(pct_ret))
        try:
            if bucket.get("ret_best") is None or pct_ret > bucket.get("ret_best"):
                bucket["ret_best"] = pct_ret
            if bucket.get("ret_worst") is None or pct_ret < bucket.get("ret_worst"):
                bucket["ret_worst"] = pct_ret
        except Exception:
            pass
    if dt_iso:
        try:
            bucket.setdefault("return_dates", []).append(dt_iso)
        except Exception:
            pass


def _finalize(bucket: Dict[str, Any]) -> Dict[str, Any]:
    trades = bucket.get("trades", 0) or 0
    if trades > 0:
        bucket["win_rate"] = bucket.get("wins", 0) / float(trades)
        bucket["pnl_avg"] = bucket.get("pnl_total", 0.0) / float(trades)
    else:
        bucket["win_rate"] = 0.0
        bucket["pnl_avg"] = 0.0
    rets = bucket.get("returns") or []
    rdates = bucket.get("return_dates") or []
    # Avg win/loss from returns (available even with a single trade)
    if isinstance(rets, list) and rets:
        try:
            wins_list = [r for r in rets if r > 0]
            losses_list = [r for r in rets if r < 0]
            if wins_list:
                bucket["ret_avg_win"] = sum(wins_list) / len(wins_list)
            if losses_list:
                bucket["ret_avg_loss"] = sum(losses_list) / len(losses_list)
        except Exception:
            bucket["ret_avg_win"] = bucket.get("ret_avg_win")
            bucket["ret_avg_loss"] = bucket.get("ret_avg_loss")
    if isinstance(rets, list) and len(rets) > 1:
        try:
            # Convert percent returns to fractional for Sharpe calc
            refl = [float(r) / 100.0 for r in rets]
            mu = sum(refl) / len(refl)
            var = sum((r - mu) ** 2 for r in refl) / (len(refl) - 1)
            sd = math.sqrt(var)
            # Annualization based on calendar span when dates are available
            periods_per_year = 252.0
            if isinstance(rdates, list) and len(rdates) >= 2:
                try:
                    from datetime import datetime as _dt

                    dates = [
                        _dt.fromisoformat(str(x).replace("Z", "+00:00"))
                        for x in rdates
                        if x
                    ]
                    dates = sorted(dates)
                    days = (dates[-1] - dates[0]).days
                    years = days / 365.25 if days > 0 else 0.0
                    if years > 0:
                        periods_per_year = float(len(refl)) / years
                except Exception:
                    periods_per_year = 252.0
            bucket["volatility"] = (sd * 100.0) if sd >= 0 else None
            bucket["volatility_ann"] = (
                (sd * math.sqrt(periods_per_year) * 100.0) if sd >= 0 else None
            )
            bucket["sharpe"] = (
                (mu / sd) * math.sqrt(periods_per_year) if sd > 0 else 0.0
            )
        except Exception:
            bucket["volatility"] = None
            bucket["volatility_ann"] = None
            bucket["sharpe"] = None
    else:
        bucket["volatility"] = None
        bucket["volatility_ann"] = None
        bucket["sharpe"] = None
    # Finalize per-side buckets
    for s, bs in list(bucket.get("by_side", {}).items()):
        t = bs.get("trades", 0) or 0
        bs["win_rate"] = (bs.get("wins", 0) / float(t)) if t > 0 else 0.0
        bs["pnl_avg"] = (bs.get("pnl_total", 0.0) / float(t)) if t > 0 else 0.0
        bucket["by_side"][s] = {
            "trades": t,
            "wins": bs.get("wins", 0),
            "losses": bs.get("losses", 0),
            "draws": bs.get("draws", 0),
            "win_rate": bs.get("win_rate", 0.0),
            "pnl_total": bs.get("pnl_total", 0.0),
            "pnl_avg": bs.get("pnl_avg", 0.0),
        }
    return bucket


def _load_closed(path: str) -> List[dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f) or []
        return data if isinstance(data, list) else []
    except Exception:
        return []


def build_instrument_stats(closed_trades: List[dict]) -> Dict[str, Any]:
    ccy_hint = "EUR"
    instruments: Dict[str, Dict[str, Any]] = {}
    aggregate = _init_bucket(ccy_hint)
    # Baseline equity used when only PnL-in-ccy is available (fallback)
    try:
        BASE_EQUITY = float(os.environ.get("METRICS_BASE_EQUITY", "100000"))
    except Exception:
        BASE_EQUITY = 100000.0

    for rec in closed_trades:
        pnl_eur = _safe_num(rec.get("pnl_estimate_eur"))
        pnl_raw = _safe_num(rec.get("pnl_estimate"))
        pnl = pnl_eur if pnl_eur is not None else pnl_raw
        if pnl is None:
            continue
        # Return based on realized PnL relative to baseline equity (account-level impact)
        pct_ret = None
        if BASE_EQUITY > 0:
            pct_ret = (pnl / BASE_EQUITY) * 100.0

        try:
            if pct_ret is not None and math.isfinite(pct_ret):
                pct_ret = max(-50.0, min(50.0, pct_ret))
        except Exception:
            pass

        ccy = rec.get("pnl_ccy") or ccy_hint
        if isinstance(ccy, str) and ccy:
            ccy_hint = ccy
        epic = _norm_epic(rec)
        side = (rec.get("side") or "").strip().lower()
        reason = (rec.get("reason") or "unknown").strip().lower() or "unknown"

        bucket = instruments.get(epic)
        if bucket is None:
            bucket = _init_bucket(ccy_hint)
            instruments[epic] = bucket
        _accumulate(bucket, pnl, side, reason, pct_ret, rec.get("closed_at_utc"))
        _accumulate(aggregate, pnl, side, reason, pct_ret, rec.get("closed_at_utc"))

    instruments = {k: _finalize(v) for k, v in instruments.items()}
    aggregate = _finalize(aggregate)

    return {
        "meta": {
            "updated_at": _now_iso(),
            "pnl_ccy": ccy_hint,
            "source": "monitor_vse_exits",
        },
        "all": aggregate,
        "instruments": instruments,
    }


def update_instrument_stats(closed_path: str, out_path: str) -> Tuple[bool, str]:
    """
    Rebuild instrument_stats.json from closed_trades.json.

    Returns (ok, message) for logging.
    """
    closed = _load_closed(closed_path)
    stats = build_instrument_stats(closed)
    try:
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        tmp = out_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(stats, f, indent=2, sort_keys=True)
        os.replace(tmp, out_path)
        return True, f"instrument stats updated → {out_path}"
    except Exception as e:
        return False, f"instrument stats write failed: {e}"
