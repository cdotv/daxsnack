#!/usr/bin/env python3
"""
VSE Multi-Window Stability Check

Evaluate the stability of a candidate "best by Sharpe" parameter set for
Volume Second Entry (VSE) across multiple windows, and compare it to the
current per-instrument overrides.

Inputs:
  - Candidate parameters are read from the JSON produced by
    tools/vse_find_best_by_sharpe.py (default: data/vse_best_runs.json).
  - When multiple runs exist for the same epic, the newest by run_ts is used.
    Use --days to select by window length (matches days_used first, then days).

Outputs:
  - Pass/Fail decision and concise summary printed to stdout.
  - Optional JSON dump with detailed per-window results via --out path.

Usage:
  python tools/vse_stability_check.py --epic SILVER \
    [--best-json data/vse_best_runs.json] [--days 250] \
    [--out data/vse_stability_SILVER.json]

Alternatively, you can pass a candidate params object directly using one of:
  --params '{"wma_period": 40, ...}'
  --params-json path/to/candidate.json
The JSON can be either a plain params dict, or the object produced by
tools/vse_refine_params.py (in which case the first item's "params" is used).

Notes:
  - Uses cached daily candles via setup_of_the_day._load_candles_cache(epic, 'DAY').
  - Skips weekends for non-crypto epics.
  - Only evaluates windows that have available data.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Tuple

# Ensure repo root in sys.path
HERE = os.path.abspath(os.path.dirname(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.input_validation import data_file
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd

from core.management.commands.setup_of_the_day import _load_candles_cache, _strategy_param_overrides  # type: ignore
from core.strategies import get_registry  # type: ignore
from tools.vse_touch_confirm_support import (
    apply_vse_touch_confirm_hourly_runtime,
    load_vse_touch_confirm_hourly_runtime,
    slice_vse_touch_confirm_hourly_runtime,
)
from core.strategies.vse_deterministic_filters import apply_vse_filter_defaults


def _crypto_epics() -> set[str]:
    return {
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


def _strip_gslo_min_stop(params: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    out = dict(params)
    out.pop("gslo_min_stop_pct", None)
    return out


def _ensure_impulse_block_params(params: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    out = dict(params)
    try:
        val = float(out.get("impulse_atr_mult", 0.0) or 0.0)
        if not math.isfinite(val) or val <= 0.0:
            out["impulse_atr_mult"] = 2.0
    except Exception:
        out["impulse_atr_mult"] = 2.0
    try:
        tail = float(out.get("impulse_tail_frac", 0.2) or 0.2)
        if (not math.isfinite(tail)) or tail <= 0.0 or tail >= 1.0:
            out["impulse_tail_frac"] = 0.2
    except Exception:
        out["impulse_tail_frac"] = 0.2
    try:
        cd = int(out.get("impulse_cooldown_bars", 0) or 0)
        if cd <= 0:
            out["impulse_cooldown_bars"] = 1
    except Exception:
        out["impulse_cooldown_bars"] = 1
    return out


def _apply_signal_block_params(
    params: Dict[str, Any], *, signal_block: bool
) -> Dict[str, Any]:
    out = dict(params or {})
    if signal_block:
        out.setdefault("signal_block_prev_bar_opposite", True)
        out = _ensure_impulse_block_params(out)
    else:
        out["signal_block_prev_bar_opposite"] = False
        out["impulse_atr_mult"] = 0.0
    return out


def _load_df(epic: str) -> pd.DataFrame:
    df = _load_candles_cache(epic, "DAY")
    if df is None or df.empty:
        return pd.DataFrame()
    # Drop weekends for non-crypto
    try:
        if epic not in _crypto_epics() and isinstance(df.index, pd.DatetimeIndex):
            df = df.loc[df.index.weekday < 5].copy()
    except Exception:
        pass
    return df


def _runner_for_vse(params: Dict[str, Any]):
    reg = get_registry()
    entry = reg.get("Volume Second Entry")
    if entry is None:
        raise RuntimeError("Volume Second Entry not in registry")
    try:
        return entry(**params)
    except TypeError:
        # Factory signature may not accept kwargs; return raw callable
        return entry


def _safe_float(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
        return v if np.isfinite(v) else default
    except Exception:
        return default


def _eval_params(
    epic: str,
    df: pd.DataFrame,
    params: Dict[str, Any],
    capital: float,
    risk: float,
    *,
    touch_hourly_confirm_df: Any = None,
) -> Dict[str, float]:
    # Merge kwargs carefully to avoid duplicate keys in the call
    kw = apply_vse_filter_defaults(dict(params or {}), strip_unused=True)
    kw["risk_pct"] = float(risk)
    kw["debug"] = False
    kw["collect_equity_metrics"] = True
    # Align weekend handling with live: crypto keeps weekends, others skip
    try:
        kw["skip_weekends"] = epic not in _crypto_epics()
    except Exception:
        pass
    kw["epic"] = epic
    if touch_hourly_confirm_df is not None and bool(kw.get("entry_on_touch")):
        kw = apply_vse_touch_confirm_hourly_runtime(kw, touch_hourly_confirm_df)
    r = _runner_for_vse(kw)
    try:
        out = r(df=df, initial_capital=float(capital), **kw)
    except TypeError:
        # Fallback for older runners that don't accept kwargs
        out = r(df, float(capital))
    return dict(
        sharpe=_safe_float(out.get("sharpe", 0.0), 0.0),
        ann=_safe_float(out.get("ann_return", 0.0), 0.0),
        dd=_safe_float(out.get("max_drawdown_pct", 0.0), 0.0),
        trades=int(out.get("trades", 0) or 0),
    )


def _build_windows(
    df: pd.DataFrame,
    *,
    anchored: List[int],
    roll_len: int,
    roll_step: int,
    roll_years: int,
) -> List[Tuple[str, pd.DataFrame]]:
    n = len(df)
    wins: List[Tuple[str, pd.DataFrame]] = []
    # Anchored windows by last N bars
    for L in anchored:
        if L > 0 and n >= L:
            wins.append((f"last_{L}", df.iloc[-L:].copy()))
    # Rolling windows (1y windows stepping quarterly across last X years)
    total = roll_len * max(1, roll_years)
    if n >= total and roll_len > 0 and roll_step > 0:
        start = n - total
        i = start + roll_len
        while i <= n:
            wins.append((f"roll_{i - roll_len}_{i}", df.iloc[i - roll_len : i].copy()))
            i += roll_step
    return wins


def _latest_candidate_from_json(
    best_json_path: str, epic: str, *, days: int | None = None
) -> Dict[str, Any] | None:
    best_json_path = data_file(best_json_path)
    if not os.path.exists(best_json_path) or os.path.getsize(best_json_path) == 0:
        return None
    try:
        with open(best_json_path, "r", encoding="utf-8") as f:
            arr = json.load(f)
        if not isinstance(arr, list):
            return None
    except Exception:
        return None

    epic_u = (epic or "").strip().upper()
    # Filter by epic
    cands = [
        r
        for r in arr
        if isinstance(r, dict) and (r.get("epic") or "").strip().upper() == epic_u
    ]
    if not cands:
        return None
    # Optional: filter by days_used (preferred) or days when --days is provided
    if days is not None:
        d = int(days)
        by_used = [r for r in cands if int(r.get("days_used") or -1) == d]
        by_req = [r for r in cands if int(r.get("days") or -1) == d]
        pool = by_used or by_req
        if not pool:
            return None
        cands = pool

    # Pick newest by run_ts
    def _ts(x: Dict[str, Any]) -> str:
        t = x.get("run_ts")
        return t if isinstance(t, str) else ""

    cands.sort(key=_ts, reverse=True)
    return cands[0]


def _effective_eval_days(
    args: argparse.Namespace, rec: Dict[str, Any] | None
) -> int | None:
    try:
        if args.days is not None:
            val = int(args.days)
            if val > 0:
                return val
    except Exception:
        pass
    if isinstance(rec, dict):
        for key in ("days_used", "days"):
            try:
                val = int(rec.get(key) or 0)
                if val > 0:
                    return val
            except Exception:
                continue
    return None


def main() -> int:
    ap = argparse.ArgumentParser(
        description="VSE multi-window stability check vs current overrides"
    )
    ap.add_argument(
        "--epic", required=True, help="Instrument epic, e.g., SILVER, GOLD, US500"
    )
    ap.add_argument(
        "--best-json",
        default=os.path.join(ROOT, "data", "vse_best_runs.json"),
        help="JSON path from vse_find_best_by_sharpe.py",
    )
    ap.add_argument(
        "--days",
        type=int,
        default=None,
        help="Pick candidate by requested/effective days (matches days_used first, then days)",
    )
    ap.add_argument(
        "--capital",
        type=float,
        default=None,
        help="Override capital; default uses candidate record or 10000",
    )
    ap.add_argument(
        "--risk",
        type=float,
        default=None,
        help="Override risk fraction; default uses candidate record or 0.01",
    )
    ap.add_argument(
        "--params",
        default=None,
        help="Inline JSON string of candidate params (overrides --best-json)",
    )
    ap.add_argument(
        "--params-json",
        default=None,
        help="Path to JSON file holding candidate params (overrides --best-json)",
    )
    ap.add_argument(
        "--entry-on-touch",
        action="store_true",
        help="Use entry-on-touch (intrabar trigger) instead of close-based entries.",
    )
    ap.add_argument(
        "--entry-on-touch-hourly",
        action="store_true",
        help="Freeze each completed daily signal and confirm it on the next trading day with cached closed 1h candles. Implies --entry-on-touch.",
    )

    # Window configuration
    ap.add_argument(
        "--anchored",
        default="252,504,756",
        help="Comma-separated anchored window lengths (bars)",
    )
    ap.add_argument(
        "--roll-len", type=int, default=252, help="Rolling window length in bars"
    )
    ap.add_argument("--roll-step", type=int, default=63, help="Rolling step in bars")
    ap.add_argument(
        "--roll-years",
        type=int,
        default=3,
        help="Total years to cover for rolling windows",
    )

    # Criteria thresholds
    ap.add_argument("--min-windows", type=int, default=6)
    ap.add_argument("--median-trades-min", type=int, default=10)
    ap.add_argument("--pos-sharpe-frac-min", type=float, default=0.7)
    ap.add_argument("--median-sharpe-min", type=float, default=0.5)
    ap.add_argument("--beat-frac-min", type=float, default=0.7)
    ap.add_argument("--median-sharpe-edge", type=float, default=0.1)
    ap.add_argument("--dd-worst-add-max", type=float, default=5.0)
    ap.add_argument("--dd-abs-max", type=float, default=30.0)

    ap.add_argument(
        "--out", default="-", help="Output JSON path or '-' for stdout only"
    )
    ap.add_argument("--debug", action="store_true")
    ap.add_argument(
        "--absolute-only",
        action="store_true",
        help="Ignore baseline outperformance checks and evaluate only absolute stability/risk criteria.",
    )
    signal_group = ap.add_mutually_exclusive_group()
    signal_group.add_argument(
        "--signal-block",
        dest="signal_block",
        action="store_true",
        help="Apply setup-of-the-day block defaults for VSE; preserve candidate previous-bar choice (default).",
    )
    signal_group.add_argument(
        "--no-signal-block",
        dest="signal_block",
        action="store_false",
        help="Disable setup-of-the-day blocks (previous-bar opposite and impulse block) for VSE.",
    )
    ap.set_defaults(signal_block=True)
    args = ap.parse_args()

    epic = args.epic.strip().upper()

    # Load candidate params: prefer explicit --params/--params-json, fallback to best-json
    import json as _json

    def _extract_params(obj: Any) -> Dict[str, Any] | None:
        # Accept plain dict of params
        if isinstance(obj, dict):
            # If this looks like the refine tool output with a 'top' list, use first item's params
            if "top" in obj and isinstance(obj["top"], list) and obj["top"]:
                first = obj["top"][0]
                if isinstance(first, dict) and isinstance(first.get("params"), dict):
                    return dict(first["params"])  # type: ignore[index]
            # Otherwise assume the dict is already the params mapping
            return dict(obj)
        # Accept list where first item has 'params'
        if (
            isinstance(obj, list)
            and obj
            and isinstance(obj[0], dict)
            and isinstance(obj[0].get("params"), dict)
        ):
            return dict(obj[0]["params"])  # type: ignore[index]
        return None

    candidate: Dict[str, Any] | None = None
    rec: Dict[str, Any] | None = None
    if args.params is not None:
        try:
            obj = _json.loads(args.params)
            candidate = _extract_params(obj)
        except Exception:
            candidate = None
        if candidate is None:
            print("[ERR] Could not parse --params JSON or extract params")
            return 2
    elif args.params_json is not None:
        path = data_file(args.params_json)
        try:
            with open(path, "r", encoding="utf-8") as f:
                obj = _json.load(f)
            candidate = _extract_params(obj)
        except Exception:
            candidate = None
        if candidate is None:
            print(f"[ERR] Could not read params from {path}")
            return 2
    else:
        # Fallback: use latest candidate from best_json
        rec = _latest_candidate_from_json(args.best_json, epic, days=args.days)
        if not rec:
            if args.days is None:
                print(f"[ERR] No candidate found for {epic} in {args.best_json}")
            else:
                print(
                    f"[ERR] No candidate found for {epic} with days={args.days} in {args.best_json}"
                )
            return 2
        candidate = rec.get("best_params") or {}
        if not isinstance(candidate, dict) or not candidate:
            print(f"[ERR] Candidate record missing best_params for {epic}")
            return 2
    # Normalize candidate to reflect live weekend handling in outputs, too
    try:
        cand_norm = apply_vse_filter_defaults(dict(candidate), strip_unused=True)
        cand_norm["skip_weekends"] = epic not in _crypto_epics()
        cand_norm["require_positive_for_exits"] = True
        cand_norm["htf_trend_wma_period"] = 200
        candidate = _strip_gslo_min_stop(cand_norm)
    except Exception:
        pass
    try:
        candidate = _apply_signal_block_params(
            candidate, signal_block=bool(args.signal_block)
        )
    except Exception:
        pass
    if args.entry_on_touch or args.entry_on_touch_hourly:
        try:
            candidate["entry_on_touch"] = True
            if args.entry_on_touch_hourly:
                candidate["entry_next_day_hourly"] = True
        except Exception:
            pass

    # Capital / risk defaults
    if rec is None:
        capital = float(args.capital if args.capital is not None else 10_000.0)
        risk = float(args.risk if args.risk is not None else 0.01)
    else:
        capital = float(
            args.capital
            if args.capital is not None
            else (rec.get("capital") or 10_000.0)
        )
        risk = float(
            args.risk if args.risk is not None else (rec.get("risk_pct") or 0.01)
        )

    # Baseline overrides
    baseline = _strip_gslo_min_stop(
        _strategy_param_overrides("Volume Second Entry", epic=epic, symbol=None) or {}
    )
    # Also reflect weekend handling on baseline in the output blob
    try:
        base_norm = apply_vse_filter_defaults(dict(baseline), strip_unused=True)
        base_norm["skip_weekends"] = epic not in _crypto_epics()
        base_norm["require_positive_for_exits"] = True
        base_norm["htf_trend_wma_period"] = 200
        baseline = base_norm
    except Exception:
        pass
    try:
        baseline = _apply_signal_block_params(
            baseline, signal_block=bool(args.signal_block)
        )
    except Exception:
        pass
    if args.entry_on_touch or args.entry_on_touch_hourly:
        try:
            baseline["entry_on_touch"] = True
            if args.entry_on_touch_hourly:
                baseline["entry_next_day_hourly"] = True
        except Exception:
            pass

    # Data
    df = _load_df(epic)
    if df is None or df.empty:
        print(f"[ERR] No cached candles for {epic}.")
        return 3
    eval_days = _effective_eval_days(args, rec)
    if eval_days is not None:
        try:
            if len(df) > int(eval_days):
                df = df.tail(int(eval_days)).copy()
        except Exception:
            pass
    touch_hourly_confirm_df = None
    if args.entry_on_touch_hourly:
        touch_hourly_confirm_df = load_vse_touch_confirm_hourly_runtime(epic, day_df=df)
        if touch_hourly_confirm_df is None:
            print(
                f"[ERR] No cached hourly candles for {epic}; cannot run --entry-on-touch-hourly."
            )
            return 3

    # Windows
    try:
        anchored = [int(x) for x in str(args.anchored).split(",") if str(x).strip()]
    except Exception:
        anchored = [252, 504, 756]
    windows = _build_windows(
        df,
        anchored=anchored,
        roll_len=int(args.roll_len),
        roll_step=int(args.roll_step),
        roll_years=int(args.roll_years),
    )
    if len(windows) < int(args.min_windows):
        print(
            f"[ERR] Insufficient windows: have {len(windows)}, need >= {args.min_windows}"
        )
        return 4

    # Evaluate per-window
    per_rows: List[Dict[str, Any]] = []
    for name, wdf in windows:
        window_touch_runtime = None
        if touch_hourly_confirm_df is not None:
            window_touch_runtime = slice_vse_touch_confirm_hourly_runtime(
                touch_hourly_confirm_df,
                day_df=wdf,
            )
        cand = _eval_params(
            epic,
            wdf,
            candidate,
            capital,
            risk,
            touch_hourly_confirm_df=window_touch_runtime,
        )
        base = (
            _eval_params(
                epic,
                wdf,
                baseline,
                capital,
                risk,
                touch_hourly_confirm_df=window_touch_runtime,
            )
            if baseline
            else {"sharpe": 0.0, "ann": 0.0, "dd": 0.0, "trades": 0}
        )
        per_rows.append({"window": name, "cand": cand, "base": base})

    # Aggregate summary
    def _median(x: List[float]) -> float:
        return float(np.median(x)) if x else 0.0

    cand_sh = [r["cand"]["sharpe"] for r in per_rows]
    base_sh = [r["base"]["sharpe"] for r in per_rows]
    cand_dd = [r["cand"]["dd"] for r in per_rows]
    base_dd = [r["base"]["dd"] for r in per_rows]
    cand_tr = [r["cand"]["trades"] for r in per_rows]
    base_tr = [r["base"]["trades"] for r in per_rows]

    pos_frac = (sum(1 for s in cand_sh if s > 0.0) / len(per_rows)) if per_rows else 0.0
    beat_frac = (
        (sum(1 for cs, bs in zip(cand_sh, base_sh) if cs >= bs) / len(per_rows))
        if (per_rows and any(base_sh))
        else None
    )

    cand_median_sh = _median(cand_sh)
    base_median_sh = _median(base_sh) if any(base_sh) else None
    # Drawdown convention in VSE is negative percentages (e.g., -12.3 for -12.3%).
    # "Worst" should mean the most negative value; using max() would incorrectly
    # pick 0.0 when any window has no trades. Use min() to reflect the most
    # severe drawdown.
    cand_worst_dd = min(cand_dd) if cand_dd else None
    base_worst_dd = min(base_dd) if base_dd else None
    cand_median_tr = _median(cand_tr)
    base_median_tr = _median(base_tr) if any(base_tr) else None

    median_floor = float(args.median_sharpe_min)
    enforce_median_floor = base_median_sh is not None and base_median_sh >= median_floor
    # Criteria
    enough_windows = len(per_rows) >= int(args.min_windows)
    # Trade-count gate: use absolute floor unless baseline is already below it.
    # If no baseline, skip the trade-count gate entirely.
    median_trades_floor = float(args.median_trades_min)
    trades_floor_label = "absolute"
    if args.absolute_only:
        enough_trades = cand_median_tr >= median_trades_floor
        trades_floor_label = "absolute_only"
    elif base_median_tr is None:
        enough_trades = True
        trades_floor_label = "none"
    elif base_median_tr < median_trades_floor:
        enough_trades = cand_median_tr >= float(base_median_tr)
        trades_floor_label = "baseline"
    else:
        enough_trades = cand_median_tr >= median_trades_floor
    median_ok = True
    if enforce_median_floor and cand_median_sh < median_floor:
        median_ok = False
    stable_sharpe = (pos_frac >= float(args.pos_sharpe_frac_min)) and median_ok

    edge_branch_min_beat_frac = 0.5
    if args.absolute_only or base_median_sh is None:
        outperform = True  # no baseline; judge on absolute stability only
    else:
        beat_val = float(beat_frac or 0.0)
        median_edge_ok = cand_median_sh >= (
            base_median_sh + float(args.median_sharpe_edge)
        )
        beat_primary_ok = beat_val >= float(args.beat_frac_min)
        beat_edge_ok = beat_val >= float(edge_branch_min_beat_frac)
        outperform = beat_primary_ok or (median_edge_ok and beat_edge_ok)

    # Risk limits compare absolute drawdown magnitudes; keep sign for reporting.
    # dd_abs_max is an absolute cap (e.g., 30 means max 30% drawdown allowed).
    # dd_worst_add_max allows the candidate to be up to N percentage points
    # worse than the baseline.
    if cand_worst_dd is None:
        risk_ok = False
    else:
        cand_abs = abs(float(cand_worst_dd))
        abs_cap = float(args.dd_abs_max)
        if args.absolute_only or base_worst_dd is None:
            risk_ok = cand_abs <= abs_cap
        else:
            base_abs = abs(float(base_worst_dd))
            allowed = min(base_abs + float(args.dd_worst_add_max), abs_cap)
            risk_ok = cand_abs <= allowed

    fail_reasons: List[str] = []
    if not enough_windows:
        fail_reasons.append(f"windows {len(per_rows)} < {int(args.min_windows)}")
    if not enough_trades:
        if trades_floor_label == "baseline":
            fail_reasons.append(
                f"median trades {cand_median_tr:.2f} < baseline median trades {float(base_median_tr):.2f}"
            )
        else:
            fail_reasons.append(
                f"median trades {cand_median_tr:.2f} < {median_trades_floor}"
            )
    if not stable_sharpe:
        if pos_frac < float(args.pos_sharpe_frac_min):
            fail_reasons.append(
                f"pos_sharpe_frac {pos_frac:.2f} < {float(args.pos_sharpe_frac_min)}"
            )
        if enforce_median_floor and cand_median_sh < median_floor:
            fail_reasons.append(
                f"median Sharpe {cand_median_sh:.2f} < {float(args.median_sharpe_min)}"
            )
    if not outperform:
        if base_median_sh is not None and not args.absolute_only:
            detail = []
            if beat_frac is not None:
                detail.append(
                    f"beat_frac {beat_frac:.2f} < {float(args.beat_frac_min)}"
                )
            if cand_median_sh < (base_median_sh + float(args.median_sharpe_edge)):
                detail.append(
                    f"median Sharpe {cand_median_sh:.2f} < baseline {base_median_sh:.2f} + edge {float(args.median_sharpe_edge)}"
                )
            elif (beat_frac or 0.0) < edge_branch_min_beat_frac:
                detail.append(
                    f"beat_frac {float(beat_frac or 0.0):.2f} < edge minimum {edge_branch_min_beat_frac:.2f}"
                )
            if detail:
                fail_reasons.append("; ".join(detail))
            else:
                fail_reasons.append("did not outperform baseline")
        else:
            fail_reasons.append("did not meet outperform criteria")
    if not risk_ok:
        if cand_worst_dd is None:
            fail_reasons.append("missing drawdown data")
        else:
            if args.absolute_only or base_worst_dd is None:
                fail_reasons.append(
                    f"worst DD {cand_worst_dd:.2f}% > abs cap {float(args.dd_abs_max)}%"
                )
            else:
                allowed = min(
                    abs(float(base_worst_dd)) + float(args.dd_worst_add_max),
                    float(args.dd_abs_max),
                )
                fail_reasons.append(
                    f"worst DD {cand_worst_dd:.2f}% > allowed {allowed:.2f}%"
                )

    passed = len(fail_reasons) == 0

    summary = {
        "windows": len(per_rows),
        "cand_median_sharpe": round(cand_median_sh, 4),
        "base_median_sharpe": (
            round(base_median_sh, 4) if base_median_sh is not None else None
        ),
        "cand_pos_sharpe_frac": round(pos_frac, 4),
        "cand_beats_base_frac": (
            round(beat_frac, 4) if beat_frac is not None else None
        ),
        "cand_worst_dd": round(cand_worst_dd, 4) if cand_worst_dd is not None else None,
        "base_worst_dd": round(base_worst_dd, 4) if base_worst_dd is not None else None,
        "cand_median_trades": round(cand_median_tr, 2),
        "base_median_trades": (
            round(base_median_tr, 2) if base_median_tr is not None else None
        ),
    }

    criteria = {
        "absolute_only": bool(args.absolute_only),
        "min_windows": int(args.min_windows),
        "median_trades_min": int(args.median_trades_min),
        "pos_sharpe_frac_min": float(args.pos_sharpe_frac_min),
        "median_sharpe_min": float(args.median_sharpe_min),
        "beat_frac_min": float(args.beat_frac_min),
        "median_sharpe_edge": float(args.median_sharpe_edge),
        "median_sharpe_edge_min_beat_frac": float(edge_branch_min_beat_frac),
        "dd_worst_add_max": float(args.dd_worst_add_max),
        "dd_abs_max": float(args.dd_abs_max),
    }

    out_obj = {
        "run_ts": datetime.now(timezone.utc).isoformat(),
        "epic": epic,
        "pass": bool(passed),
        "summary": summary,
        "criteria": criteria,
        "candidate": {
            "source_json": (
                (
                    os.path.relpath(args.best_json, ROOT)
                    if os.path.isabs(args.best_json)
                    else args.best_json
                )
                if rec is not None
                else (args.params_json or "inline" if args.params else None)
            ),
            "run_ts": rec.get("run_ts") if rec is not None else None,
            "capital": capital,
            "risk_pct": risk,
            "params": {
                k: v
                for k, v in dict(candidate or {}).items()
                if k != "entry_next_day_hourly"
            },
            "days": rec.get("days") if rec is not None else args.days,
            "days_used": rec.get("days_used") if rec is not None else None,
        },
        "baseline": baseline or None,
        "per_window": per_rows,
        "fail_reasons": fail_reasons,
    }

    # Console summary
    state = "PASS" if passed else "FAIL"
    extra = ""
    if fail_reasons:
        extra = " | " + "; ".join(fail_reasons)
    print(
        f"[{state}] VSE stability for {epic} | windows={summary['windows']} cand_med_sharpe={summary['cand_median_sharpe']} cand_worst_dd={summary['cand_worst_dd']}{extra}"
    )
    if summary.get("base_median_sharpe") is not None:
        print(
            f"       vs baseline | base_med_sharpe={summary['base_median_sharpe']} base_worst_dd={summary['base_worst_dd']}"
        )

    # Output JSON (optional)
    if args.out and args.out != "-":
        out_path = data_file(args.out)
        folder = os.path.dirname(out_path)
        if folder:
            os.makedirs(folder, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(out_obj, f, indent=2)
        print(f"Saved details → {out_path}")
    else:
        # Print compact JSON summary to stdout
        print(
            json.dumps(
                {k: out_obj[k] for k in ("epic", "pass", "summary", "criteria")},
                indent=2,
            )
        )

    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
