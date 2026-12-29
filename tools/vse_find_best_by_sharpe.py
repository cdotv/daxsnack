#!/usr/bin/env python3
"""
Find the best Volume Second Entry (VSE) parameter combo by Sharpe ratio for a given epic.

Replicates the two-stage search used interactively:
  - Stage 1: coarse grid across key params + core on/off toggles
  - Stage 2: refinement over additional gates/exits/filters

Outputs:
  - BEST PARAMS block (all parameters used in the best combo)
  - Summary line with HOLD/TRADES/WINRATE%/SHARPE/MAX DD%/ANNUAL %
  - Newest 5 trades table parsed from debug output

Usage:
  python tools/vse_find_best_by_sharpe.py --epic SILVER [--capital 10000] [--risk 0.01] [--min-winrate 50]

Notes:
  - Uses cached daily candles via _load_candles_cache(epic, 'DAY')
  - Skips weekends for non-crypto epics
  - Uses equity metrics to compute Sharpe/Drawdown
  - No spread is applied by default (spread_bps=0)
  - Optional --min-winrate (percentage) filters candidates by final win rate
"""

from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timezone
import io
import os
import re
import sys
import itertools
from contextlib import redirect_stdout
from typing import Any, Dict, Iterable, Tuple

# Ensure repo root in sys.path
HERE = os.path.abspath(os.path.dirname(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.input_validation import data_file
from core.broker_url import broker_url
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd
import requests
from decouple import config as _dc

from core.capital_auth import get_token_headers_with_retry, CAPITAL_BASE
from core.management.commands.setup_of_the_day import (
    _load_candles_cache,
    _strategy_param_overrides,
    _persist_gslo_min_stop_pct,
)
from core.strategies import get_registry
from core.strategies.vse_deterministic_filters import (
    apply_vse_filter_defaults,
    htf_filter_is_compatible,
    resolve_htf_filter_mode,
    normalize_regime_filter_mode,
)
from tools.vse_objective import (
    build_selection_reason,
    normalize_objective,
    params_cache_key,
    rank_candidate,
)
from tools.vse_monte_carlo import monte_carlo_trade_summary
from tools.vse_stats_support import build_optimizer_split
from tools.vse_selection_support import (
    build_recent_overlay_summary,
    first_swing_profiles,
    robust_window_recency_weights,
    selection_penalty,
    weighted_mean,
)
from tools.vse_touch_confirm_support import (
    apply_vse_touch_confirm_hourly_runtime,
    load_vse_touch_confirm_hourly_runtime,
    slice_vse_touch_confirm_hourly_runtime,
)


def _enable_line_buffered_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(line_buffering=True)
            except Exception:
                pass


def _crypto_epics() -> set[str]:
    # Treat common crypto epics as 7-day assets (do not drop weekends)
    return {
        "BTCUSD",
        "BTCGBP",
        "BTCEUR",
        "UNIUSD",
        "DOGEUSD",
        "ETHUSD",
        "ETHGBP",
        "ETHEUR",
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


def _prev_bar_opposite_options(
    params: Dict[str, Any] | None, *, sweep: bool
) -> list[bool]:
    base = True
    if isinstance(params, dict) and "signal_block_prev_bar_opposite" in params:
        base = bool(params.get("signal_block_prev_bar_opposite"))
    out = [base]
    if sweep:
        out.append(not base)
    deduped: list[bool] = []
    seen: set[bool] = set()
    for val in out:
        b = bool(val)
        if b in seen:
            continue
        seen.add(b)
        deduped.append(b)
    return deduped


def _merge_regime_profile(
    params: Dict[str, Any] | None, profile: Dict[str, Any] | None
) -> Dict[str, Any]:
    out = dict(params or {})
    if isinstance(profile, dict):
        out.update(profile)
    return apply_vse_filter_defaults(out, strip_unused=True)


_DEFAULT_STAGE1_REGIME_PROFILE: Dict[str, Any] = {
    "regime_filter_mode": "er",
    "regime_er_window": 7,
    "regime_er_min": 0.25,
}


def _stage1_seed_regime_profile(params: Dict[str, Any] | None) -> Dict[str, Any]:
    raw = dict(params or {})
    if "regime_filter_mode" not in raw:
        return dict(_DEFAULT_STAGE1_REGIME_PROFILE)
    mode = normalize_regime_filter_mode(raw.get("regime_filter_mode"))
    seeded = apply_vse_filter_defaults(raw, strip_unused=True)
    out: Dict[str, Any] = {"regime_filter_mode": mode}
    if mode == "er":
        out["regime_er_window"] = int(seeded.get("regime_er_window", 7) or 7)
        out["regime_er_min"] = float(seeded.get("regime_er_min", 0.25) or 0.25)
    elif mode == "adx":
        out["adx_period"] = int(seeded.get("adx_period", 14) or 14)
        out["min_adx"] = float(seeded.get("min_adx", 10.0) or 10.0)
    elif mode == "wma_slope":
        out["wma_slope_lookback"] = int(seeded.get("wma_slope_lookback", 3) or 3)
        out["min_wma_slope_bps_per_bar"] = float(
            seeded.get("min_wma_slope_bps_per_bar", 2.5) or 2.5
        )
    else:
        out["stoch_side_mode"] = str(seeded.get("stoch_side_mode", "w7"))
        out["stoch_side_upper"] = float(seeded.get("stoch_side_upper", 80.0) or 80.0)
        out["stoch_side_lower"] = float(seeded.get("stoch_side_lower", 20.0) or 20.0)
        out["stoch_side_allow_unknown"] = bool(
            seeded.get("stoch_side_allow_unknown", False)
        )
        out["stoch_side_direction_mode"] = str(
            seeded.get("stoch_side_direction_mode", "previous")
        )
        out["stoch_side_calc_style"] = str(
            seeded.get("stoch_side_calc_style", "current")
        )
    return apply_vse_filter_defaults(out, strip_unused=True)


def _regime_profile_shortlist() -> list[Dict[str, Any]]:
    return [
        {"regime_filter_mode": "er", "regime_er_window": 7, "regime_er_min": 0.25},
        {"regime_filter_mode": "er", "regime_er_window": 7, "regime_er_min": 0.20},
        {"regime_filter_mode": "er", "regime_er_window": 5, "regime_er_min": 0.15},
        {"regime_filter_mode": "er", "regime_er_window": 10, "regime_er_min": 0.20},
        {"regime_filter_mode": "adx", "adx_period": 14, "min_adx": 10.0},
        {"regime_filter_mode": "adx", "adx_period": 14, "min_adx": 15.0},
        {
            "regime_filter_mode": "wma_slope",
            "wma_slope_lookback": 3,
            "min_wma_slope_bps_per_bar": 2.5,
        },
        {
            "regime_filter_mode": "wma_slope",
            "wma_slope_lookback": 3,
            "min_wma_slope_bps_per_bar": 5.0,
        },
    ]


def _htf_mode_shortlist_for_wma(strategy_wma: Any) -> list[Dict[str, Any]]:
    out: list[Dict[str, Any]] = []
    for mode in ("off", "wma100", "wma200"):
        if not htf_filter_is_compatible(strategy_wma, mode, for_search=True):
            continue
        out.append({"htf_filter_mode": mode})
    return out or [{"htf_filter_mode": "off"}]


def _regime_family_refine_profiles(seed: Dict[str, Any]) -> list[Dict[str, Any]]:
    base = apply_vse_filter_defaults(seed or {}, strip_unused=True)
    mode = str(base.get("regime_filter_mode", "er"))
    profiles: list[Dict[str, Any]] = [dict(base)]
    if mode == "er":
        try:
            base_window = int(base.get("regime_er_window", 7) or 7)
        except Exception:
            base_window = 7
        try:
            base_min = float(base.get("regime_er_min", 0.25) or 0.25)
        except Exception:
            base_min = 0.25
        window_vals = sorted({5, 7, 10, 14, max(2, base_window)})
        min_vals = sorted(
            {
                0.15,
                0.20,
                0.25,
                max(0.05, round(base_min - 0.05, 4)),
                round(base_min, 4),
                min(0.95, round(base_min + 0.05, 4)),
            }
        )
        for win in window_vals:
            for min_val in min_vals:
                profiles.append(
                    {
                        "regime_filter_mode": "er",
                        "regime_er_window": int(win),
                        "regime_er_min": float(min_val),
                    }
                )
    elif mode == "adx":
        try:
            base_period = int(base.get("adx_period", 14) or 14)
        except Exception:
            base_period = 14
        try:
            base_min = float(base.get("min_adx", 10.0) or 10.0)
        except Exception:
            base_min = 10.0
        for min_val in sorted(
            {5.0, 10.0, 15.0, 20.0, max(1.0, base_min - 5.0), base_min, base_min + 5.0}
        ):
            profiles.append(
                {
                    "regime_filter_mode": "adx",
                    "adx_period": int(base_period),
                    "min_adx": float(min_val),
                }
            )
    elif mode == "wma_slope":
        try:
            base_lb = int(base.get("wma_slope_lookback", 3) or 3)
        except Exception:
            base_lb = 3
        try:
            base_thr = float(base.get("min_wma_slope_bps_per_bar", 2.5) or 2.5)
        except Exception:
            base_thr = 2.5
        lb_vals = sorted({3, 5, 7, max(1, base_lb)})
        thr_vals = sorted(
            {
                2.5,
                5.0,
                max(0.25, round(base_thr - 2.5, 4)),
                round(base_thr, 4),
                round(base_thr + 2.5, 4),
            }
        )
        for lb in lb_vals:
            for thr in thr_vals:
                profiles.append(
                    {
                        "regime_filter_mode": "wma_slope",
                        "wma_slope_lookback": int(lb),
                        "min_wma_slope_bps_per_bar": float(thr),
                    }
                )
    seen: set[tuple] = set()
    out: list[Dict[str, Any]] = []
    for item in profiles:
        merged = _merge_regime_profile(base, item)
        key = tuple(sorted((k, repr(v)) for k, v in merged.items()))
        if key in seen:
            continue
        seen.add(key)
        out.append(merged)
    return out


def _refresh_gslo_min_stop(epic: str) -> None:
    """Best-effort refresh of GSLO min stop distance for an epic."""
    try:
        headers = get_token_headers_with_retry(debug=False, retries=3, base_delay=0.7)
    except Exception as e:
        print(f"[WARN] GSLO refresh: auth failed ({e}); continuing")
        return
    hdrs = dict(headers)
    try:
        api_key = _dc("CAPITAL_API_KEY", default=None)
        if api_key:
            hdrs["X-CAP-API-KEY"] = api_key
    except Exception:
        pass
    try:
        r = requests.get(
            broker_url(CAPITAL_BASE, "markets", epic),
            headers=hdrs,
            allow_redirects=False,
            timeout=20,
        )
    except Exception as e:
        print(f"[WARN] GSLO refresh: request failed for {epic} ({e}); continuing")
        return
    if not r.ok:
        print(f"[WARN] GSLO refresh: HTTP {r.status_code} for {epic}; continuing")
        return
    try:
        j = r.json() or {}
    except Exception as e:
        print(f"[WARN] GSLO refresh: bad JSON for {epic} ({e}); continuing")
        return
    inst = j.get("instrument") or {}
    if inst.get("guaranteedStopAllowed") is False:
        print(f"> GSLO refresh: not allowed for {epic}")
        return
    rules = j.get("dealingRules") or {}
    mg = rules.get("minGuaranteedStopDistance") or {}
    if not isinstance(mg, dict) or (mg.get("unit") or "").upper() != "PERCENTAGE":
        print(f"[WARN] GSLO refresh: missing minGuaranteedStopDistance for {epic}")
        return
    try:
        pct = float(mg.get("value"))
    except Exception:
        pct = None
    if pct is None or pct <= 0:
        print(f"[WARN] GSLO refresh: invalid minGuaranteedStopDistance for {epic}")
        return
    _persist_gslo_min_stop_pct(epic, pct)
    print(f"> GSLO refresh: {epic} min stop = {pct}%")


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


def _ann_from_equity(index: list[Any] | None, equity: list[float] | None) -> float:
    if not index or not equity or len(index) != len(equity):
        return 0.0
    try:
        idx = pd.DatetimeIndex([pd.Timestamp(x) for x in index])
    except Exception:
        idx = pd.Index(range(len(equity)))
    s = pd.Series([float(v) for v in equity], index=idx)
    r = s.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    if len(r) < 2:
        return 0.0
    growth = float((1.0 + r).prod())
    ann = (growth ** (252.0 / len(r)) - 1.0) * 100.0
    return float(ann)


def _annual_from_result(out: Dict[str, Any] | None) -> float:
    if not isinstance(out, dict):
        return 0.0
    ann_from_equity = _ann_from_equity(out.get("equity_index"), out.get("equity_curve"))
    if math.isfinite(ann_from_equity) and ann_from_equity != 0.0:
        return float(ann_from_equity)
    for key in ("annual_return_pct", "ann_return"):
        try:
            val = float(out.get(key, 0.0) or 0.0)
            if math.isfinite(val):
                return float(val)
        except Exception:
            pass
    return float(ann_from_equity) if math.isfinite(ann_from_equity) else 0.0


def _compact_eval_result(
    out: Dict[str, Any] | None,
    *,
    include_trade_entry_times: bool = True,
) -> Dict[str, Any]:
    if not isinstance(out, dict):
        return {}
    trades = int(out.get("trades", 0) or 0)
    try:
        win_ratio = float(out.get("win_ratio", 0.0) or 0.0)
    except Exception:
        win_ratio = 0.0
    annual = _annual_from_result(out)
    compact: Dict[str, Any] = {
        "trades": trades,
        "wins": int(out.get("wins", 0) or 0),
        "win_ratio": float(win_ratio),
        "winrate_pct": float(win_ratio) * 100.0,
        "sharpe": float(out.get("sharpe", 0.0) or 0.0),
        "max_drawdown_pct": float(out.get("max_drawdown_pct", 0.0) or 0.0),
        "ann_return": float(annual),
        "annual_return_pct": float(annual),
        "trade_pnls": [float(v) for v in (out.get("trade_pnls") or [])],
        "trade_return_pcts": [float(v) for v in (out.get("trade_return_pcts") or [])],
        "trade_r_multiples": [float(v) for v in (out.get("trade_r_multiples") or [])],
    }
    if include_trade_entry_times:
        compact["trade_entry_times"] = list(out.get("trade_entry_times") or [])
    return compact


_PREFERRED_IMPULSE = (2.0, 0.2, 1)


def _selection_penalty(
    params: Dict[str, Any] | None,
    summary: Dict[str, Any] | None,
    epic: str,
) -> Tuple[float, Dict[str, Any]]:
    return selection_penalty(params, summary, epic=epic)


def _score(
    res: Dict[str, Any],
    *,
    params: Dict[str, Any] | None = None,
    epic: str = "",
) -> Tuple[float, float, float, float]:
    sharpe_raw = float(res.get("sharpe", 0.0) or 0.0)
    pen, _ = _selection_penalty(params, None, epic)
    sharpe_adj = float(sharpe_raw) - float(pen)
    ann = float(res.get("ann_return", 0.0) or 0.0)
    mdd = float(res.get("max_drawdown_pct", 0.0) or 0.0)
    return (sharpe_adj, sharpe_raw, ann, -mdd)


def _rank_result(
    summary: Dict[str, Any] | None,
    res: Dict[str, Any],
    *,
    params: Dict[str, Any] | None = None,
    epic: str = "",
    objective: str = "robust",
) -> tuple:
    pen, _ = _selection_penalty(params, summary, epic)
    metrics = {
        "sharpe": res.get("sharpe"),
        "sharpe_adjusted": (float(res.get("sharpe", 0.0) or 0.0) - float(pen)),
        "ann_return": res.get("ann_return"),
        "max_drawdown_pct": res.get("max_drawdown_pct"),
        "trades": res.get("trades"),
    }
    return rank_candidate(
        summary or {}, metrics, epic=epic, penalty=pen, objective=objective
    )


def _format_selection_reason(reason: Dict[str, Any]) -> str:
    beat_val = reason.get("beat_frac")
    beat_txt = f"{float(beat_val):.2f}" if beat_val is not None else "n/a"
    recent_txt = "n/a"
    if int(float(reason.get("recent_overlay_available") or 0.0)) > 0:
        recent_txt = f"{float(reason.get('recent_overlay_score') or 0.0):.3f}"
    qual_txt = "pass" if bool(reason.get("qualification_passed")) else "fail"
    policy_txt = f"{float(reason.get('policy_score') or 0.0):.3f}"
    return (
        f"objective={reason.get('objective')} "
        f"policy={policy_txt} "
        f"qual={qual_txt} "
        f"median_sh={float(reason.get('median_sharpe') or 0.0):.3f} "
        f"recent={recent_txt} "
        f"beat={beat_txt} "
        f"pos={float(reason.get('pos_sharpe_frac') or 0.0):.2f} "
        f"worst_dd={float(reason.get('worst_dd') or 0.0):.2f} "
        f"annual={float(reason.get('annual_return_pct') or 0.0):.2f} "
        f"mc_p05={float(reason.get('mc_p05_total_return_pct') or 0.0):.2f} "
        f"mc_dd95={float(reason.get('mc_p95_max_dd_pct') or 0.0):.2f} "
        f"touch_pen={float(reason.get('touch_fragility_penalty') or 0.0):.3f} "
        f"recent_pen={float(reason.get('recent_behavior_penalty') or 0.0):.3f}"
    )


def _safe_num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else float(default)
    except Exception:
        return float(default)


def _main_horizon_sharpes(summary: Dict[str, Any] | None) -> list[tuple[str, float]]:
    per = summary.get("per") if isinstance(summary, dict) else None
    if not isinstance(per, list) or not per:
        return []
    anchored: list[tuple[int, str, float]] = []
    fallback: list[tuple[str, float]] = []
    for row in per:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        label = str(row[0])
        sharpe = _safe_num(row[1], 0.0)
        m = re.match(r"^last_(\d+)$", label)
        if m:
            anchored.append((int(m.group(1)), label, sharpe))
        else:
            fallback.append((label, sharpe))
    if len(anchored) >= 2:
        anchored.sort(key=lambda it: it[0])
        picked = anchored[-2:]
        return [(label, sharpe) for _, label, sharpe in picked]
    rows: list[tuple[str, float]] = []
    for row in per:
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        rows.append((str(row[0]), _safe_num(row[1], 0.0)))
    return rows[:2]


def _htf_off_small_wma_guard(
    *,
    strategy_wma: Any,
    off_summary: Dict[str, Any] | None,
    filtered_summary: Dict[str, Any] | None,
    filtered_mode: str,
) -> tuple[bool, Dict[str, Any]]:
    try:
        strategy_wma_i = int(strategy_wma or 0)
    except Exception:
        strategy_wma_i = 0
    details: Dict[str, Any] = {
        "applied": True,
        "strategy_wma": strategy_wma_i,
        "filtered_mode": str(filtered_mode or ""),
    }
    off_horizons = _main_horizon_sharpes(off_summary)
    filtered_horizons = _main_horizon_sharpes(filtered_summary)
    if len(off_horizons) < 2 or len(filtered_horizons) < 2:
        details.update(
            {
                "passed": False,
                "reason": "insufficient_main_horizons",
                "main_horizons_off": list(off_horizons),
                "main_horizons_filtered": list(filtered_horizons),
            }
        )
        return False, details
    short_label, short_off = off_horizons[0]
    _, short_filtered = filtered_horizons[0]
    long_label, long_off = off_horizons[1]
    _, long_filtered = filtered_horizons[1]
    median_off = _safe_num((off_summary or {}).get("median_sharpe"), 0.0)
    median_filtered = _safe_num((filtered_summary or {}).get("median_sharpe"), 0.0)
    short_ok = float(short_off) > float(short_filtered)
    long_ok = float(long_off) > float(long_filtered)
    median_ok = float(median_off) >= (float(median_filtered) + 0.10)
    reasons: list[str] = []
    if not short_ok:
        reasons.append("short_horizon_not_better")
    if not long_ok:
        reasons.append("long_horizon_not_better")
    if not median_ok:
        reasons.append("median_sharpe_edge_below_0.10")
    passed = bool(short_ok and long_ok and median_ok)
    details.update(
        {
            "passed": passed,
            "reason": "passed" if passed else ",".join(reasons),
            "short_label": short_label,
            "long_label": long_label,
            "short_sharpe_off": float(short_off),
            "short_sharpe_filtered": float(short_filtered),
            "long_sharpe_off": float(long_off),
            "long_sharpe_filtered": float(long_filtered),
            "median_sharpe_off": float(median_off),
            "median_sharpe_filtered": float(median_filtered),
            "median_sharpe_edge": float(median_off) - float(median_filtered),
        }
    )
    return passed, details


def _run_vse_eval(
    epic: str,
    df: pd.DataFrame,
    params: Dict[str, Any],
    *,
    capital: float,
    risk: float,
    skip_weekends: bool,
    signal_block: bool,
    touch_hourly_confirm_df: Any = None,
    debug: bool = False,
) -> Dict[str, Any]:
    runner = _runner_for_vse(params)
    try:
        kw = apply_vse_filter_defaults(dict(params), strip_unused=True)
        kw["risk_pct"] = float(risk)
        kw["debug"] = bool(debug)
        kw["collect_equity_metrics"] = True
        kw["skip_weekends"] = bool(skip_weekends)
        kw["epic"] = epic
        if touch_hourly_confirm_df is not None and bool(kw.get("entry_on_touch")):
            kw = apply_vse_touch_confirm_hourly_runtime(kw, touch_hourly_confirm_df)
        kw = _apply_signal_block_params(kw, signal_block=bool(signal_block))
        out = runner(df=df, initial_capital=float(capital), **kw)
    except TypeError:
        out = runner(df, float(capital))
    return _compact_eval_result(out, include_trade_entry_times=True)


def _build_robust_windows(df: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    n = len(df)
    wins: list[tuple[str, pd.DataFrame]] = []
    seen: set[str] = set()

    def _add(label: str, frame: pd.DataFrame) -> None:
        if label in seen or frame is None or frame.empty:
            return
        seen.add(label)
        wins.append((label, frame.copy()))

    if n >= 756:
        for length in (252, 504, 756):
            _add(f"last_{length}", df.iloc[-length:])

        start = n - 504
        end = start + 252
        while end <= n:
            _add(f"roll_{start}_{end}", df.iloc[start:end])
            start += 63
            end = start + 252
        return wins

    if n >= 252:
        adaptive_lengths: list[int] = []

        def _add_length(length: int) -> None:
            if any(abs(length - existing) < 12 for existing in adaptive_lengths):
                return
            adaptive_lengths.append(length)

        for length in (252, round(n * 0.75), n):
            try:
                length_i = int(length)
            except Exception:
                continue
            if length_i < 126 or length_i > n:
                continue
            _add_length(length_i)
        if n >= 300:
            half_len = int(round(n * 0.5))
            if 126 <= half_len <= n and not any(
                abs(half_len - existing) < 12 for existing in adaptive_lengths
            ):
                adaptive_lengths.insert(0, half_len)
        for length in sorted(adaptive_lengths):
            _add(f"last_{length}", df.iloc[-length:])

        roll_len = max(126, n // 2)
        if roll_len < n:
            span = n - roll_len
            starts = [0, span]
            if span >= 2:
                starts.insert(1, span // 2)
            seen_starts: set[int] = set()
            for start in starts:
                start_i = int(max(0, min(span, start)))
                if start_i in seen_starts:
                    continue
                seen_starts.add(start_i)
                end_i = start_i + roll_len
                _add(f"roll_{start_i}_{end_i}", df.iloc[start_i:end_i])
        return wins

    if n >= 180:
        _add(f"last_{max(90, n // 2)}", df.iloc[-max(90, n // 2) :])
    if n >= 120:
        _add(f"last_{max(60, (n * 3) // 4)}", df.iloc[-max(60, (n * 3) // 4) :])
    if n >= 60:
        _add("all", df)

    return wins


def _build_robust_context(
    epic: str,
    df: pd.DataFrame,
    base_params: Dict[str, Any],
    *,
    capital: float,
    risk: float,
    skip_weekends: bool,
    signal_block: bool,
    touch_hourly_confirm_df: Any = None,
) -> Dict[str, Any]:
    windows = _build_robust_windows(df)
    window_touch_hourly_confirm_runtime: dict[str, Any] = {}
    base_rows: list[dict[str, float]] = []
    for label, wdf in windows:
        window_touch_runtime = None
        if touch_hourly_confirm_df is not None:
            window_touch_runtime = slice_vse_touch_confirm_hourly_runtime(
                touch_hourly_confirm_df,
                day_df=wdf,
            )
        window_touch_hourly_confirm_runtime[str(label)] = window_touch_runtime
        out = _run_vse_eval(
            epic,
            wdf,
            base_params,
            capital=capital,
            risk=risk,
            skip_weekends=skip_weekends,
            signal_block=signal_block,
            touch_hourly_confirm_df=window_touch_runtime,
            debug=False,
        )
        base_rows.append(
            {
                "sharpe": _safe_num(out.get("sharpe"), 0.0),
                "dd": _safe_num(out.get("max_drawdown_pct"), 0.0),
                "trades": _safe_num(out.get("trades"), 0.0),
            }
        )
    return {
        "df": df,
        "windows": windows,
        "base_rows": base_rows,
        "capital": float(capital),
        "risk": float(risk),
        "skip_weekends": bool(skip_weekends),
        "signal_block": bool(signal_block),
        "touch_hourly_confirm_df": touch_hourly_confirm_df,
        "window_touch_hourly_confirm_runtime": window_touch_hourly_confirm_runtime,
        "eval_cache": {},
        "summary_cache": {},
        "recent_cache": {},
        "recent_eval_cache": {},
    }


def _summarize_candidate_recent(
    epic: str,
    params: Dict[str, Any],
    context: Dict[str, Any],
) -> Dict[str, Any]:
    if not isinstance(context, dict):
        return {}
    recent_cache = context.get("recent_cache")
    if not isinstance(recent_cache, dict):
        recent_cache = {}
        context["recent_cache"] = recent_cache
    summary_key = params_cache_key(params)
    cached = recent_cache.get(summary_key)
    if isinstance(cached, dict):
        return dict(cached)

    df = context.get("df")
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}
    recent_eval_cache = context.get("recent_eval_cache")
    if not isinstance(recent_eval_cache, dict):
        recent_eval_cache = {}
        context["recent_eval_cache"] = recent_eval_cache

    capital = float(context.get("capital") or 0.0)
    risk = float(context.get("risk") or 0.0)
    skip_weekends = bool(context.get("skip_weekends"))
    signal_block = bool(context.get("signal_block"))
    touch_runtime_full = context.get("touch_hourly_confirm_df")

    def _eval_window(label: str, wdf: pd.DataFrame) -> Dict[str, Any]:
        cache_key = (f"recent:{label}", summary_key)
        out = recent_eval_cache.get(cache_key)
        if isinstance(out, dict):
            return dict(out)
        window_touch_runtime = None
        if touch_runtime_full is not None:
            window_touch_runtime = slice_vse_touch_confirm_hourly_runtime(
                touch_runtime_full,
                day_df=wdf,
            )
        out = _run_vse_eval(
            epic,
            wdf,
            params,
            capital=capital,
            risk=risk,
            skip_weekends=skip_weekends,
            signal_block=signal_block,
            touch_hourly_confirm_df=window_touch_runtime,
            debug=False,
        )
        recent_eval_cache[cache_key] = dict(out)
        return dict(out)

    summary = build_recent_overlay_summary(df, epic, _eval_window)
    recent_cache[summary_key] = dict(summary)
    return dict(summary)


def _summarize_candidate_for_ranking(
    epic: str,
    params: Dict[str, Any],
    context: Dict[str, Any],
) -> Dict[str, Any]:
    summary = _summarize_candidate_robust(epic, params, context)
    recent = _summarize_candidate_recent(epic, params, context)
    if not recent:
        return summary
    merged = dict(summary)
    merged.update(recent)
    return merged


def _summarize_candidate_robust(
    epic: str,
    params: Dict[str, Any],
    context: Dict[str, Any],
) -> Dict[str, Any]:
    windows = context.get("windows") if isinstance(context, dict) else None
    base_rows = context.get("base_rows") if isinstance(context, dict) else None
    df = context.get("df") if isinstance(context, dict) else None
    if not isinstance(windows, list) or not windows:
        return {"windows": 0}
    if not isinstance(base_rows, list):
        base_rows = []
    summary_cache = context.get("summary_cache") if isinstance(context, dict) else None
    if not isinstance(summary_cache, dict):
        summary_cache = {}
        context["summary_cache"] = summary_cache
    summary_key = params_cache_key(params)
    cached_summary = summary_cache.get(summary_key)
    if isinstance(cached_summary, dict):
        return dict(cached_summary)
    eval_cache = context.get("eval_cache") if isinstance(context, dict) else None
    if not isinstance(eval_cache, dict):
        eval_cache = {}
        context["eval_cache"] = eval_cache

    shs: list[float] = []
    dds: list[float] = []
    trs: list[float] = []
    base_shs: list[float] = []
    base_dds: list[float] = []
    base_trs: list[float] = []
    per_rows: list[
        tuple[str, float, float, int, float | None, float | None, int | None]
    ] = []
    beat_count = 0

    for idx, (label, wdf) in enumerate(windows):
        cache_key = (str(label), summary_key)
        window_touch_runtime = None
        runtime_map = (
            context.get("window_touch_hourly_confirm_runtime")
            if isinstance(context, dict)
            else None
        )
        if isinstance(runtime_map, dict):
            window_touch_runtime = runtime_map.get(str(label))
        if cache_key in eval_cache:
            out = eval_cache[cache_key]
        else:
            out = _run_vse_eval(
                epic,
                wdf,
                params,
                capital=float(context.get("capital") or 0.0),
                risk=float(context.get("risk") or 0.0),
                skip_weekends=bool(context.get("skip_weekends")),
                signal_block=bool(context.get("signal_block")),
                touch_hourly_confirm_df=window_touch_runtime,
                debug=False,
            )
            eval_cache[cache_key] = dict(out)
        sh = _safe_num(out.get("sharpe"), 0.0)
        dd = _safe_num(out.get("max_drawdown_pct"), 0.0)
        tr = _safe_num(out.get("trades"), 0.0)
        shs.append(sh)
        dds.append(dd)
        trs.append(tr)
        if idx < len(base_rows) and isinstance(base_rows[idx], dict):
            base_sh = _safe_num(base_rows[idx].get("sharpe"), 0.0)
            base_dd = _safe_num(base_rows[idx].get("dd"), 0.0)
            base_tr = _safe_num(base_rows[idx].get("trades"), 0.0)
            base_shs.append(base_sh)
            base_dds.append(base_dd)
            base_trs.append(base_tr)
            if sh >= base_sh:
                beat_count += 1
            per_rows.append(
                (str(label), sh, dd, int(tr), base_sh, base_dd, int(base_tr))
            )
        else:
            per_rows.append((str(label), sh, dd, int(tr), None, None, None))

    if not shs:
        return {"windows": 0}

    total_bars = len(df) if isinstance(df, pd.DataFrame) else len(shs)
    weights = robust_window_recency_weights([row[0] for row in per_rows], total_bars)
    base_present = any(abs(v) > 1e-12 for v in base_shs)
    weighted_beat = None
    if base_present:
        weighted_beat = weighted_mean(
            [1.0 if sh >= bsh else 0.0 for sh, bsh in zip(shs, base_shs)],
            weights[: len(base_shs)],
        )
    summary = {
        "windows": len(shs),
        "median_sharpe": weighted_mean(shs, weights),
        "median_sharpe_unweighted": float(np.median(shs)),
        "pos_sharpe_frac": weighted_mean(
            [1.0 if s > 0.0 else 0.0 for s in shs], weights
        ),
        "median_trades": weighted_mean(trs, weights),
        "median_trades_unweighted": float(np.median(trs)),
        "worst_dd": float(min(dds)),
        "beat_frac": weighted_beat,
        "beat_frac_unweighted": (
            (float(beat_count) / float(len(shs))) if base_present else None
        ),
        "beat_count": beat_count if base_present else None,
        "base_median_sharpe": (
            weighted_mean(base_shs, weights[: len(base_shs)]) if base_present else None
        ),
        "base_median_sharpe_unweighted": (
            float(np.median(base_shs)) if base_present else None
        ),
        "base_median_trades": (
            weighted_mean(base_trs, weights[: len(base_trs)]) if base_present else None
        ),
        "base_median_trades_unweighted": (
            float(np.median(base_trs)) if base_present else None
        ),
        "base_worst_dd": float(min(base_dds)) if base_present and base_dds else None,
        "window_weights": [
            (str(label), float(weight))
            for (label, *_), weight in zip(per_rows, weights)
        ],
        "per": per_rows,
    }
    summary_cache[summary_key] = dict(summary)
    return summary


def _robust_rank(
    summary: Dict[str, Any] | None,
    res: Dict[str, Any],
    *,
    params: Dict[str, Any] | None = None,
    epic: str = "",
) -> tuple:
    penalty, _ = _selection_penalty(params, summary, epic)
    metrics = {
        "sharpe": res.get("sharpe"),
        "sharpe_adjusted": (float(res.get("sharpe", 0.0) or 0.0) - float(penalty)),
        "annual_return_pct": res.get("ann_return"),
        "max_drawdown_pct": res.get("max_drawdown_pct"),
        "trades": res.get("trades"),
    }
    return rank_candidate(
        summary or {}, metrics, epic=epic, penalty=penalty, objective="robust"
    )


def _shortlist_limit(*, exhaustive: bool) -> int:
    return 32 if exhaustive else 16


def _append_shortlist(
    bucket: list[dict[str, Any]],
    *,
    params: Dict[str, Any],
    res: Dict[str, Any],
    score: tuple,
    limit: int,
) -> None:
    bucket.append(
        {
            "params": dict(params),
            "res": dict(res),
            "score": tuple(score),
        }
    )
    if len(bucket) > (limit * 4):
        bucket.sort(
            key=lambda item: (
                item["score"],
                _impulse_tuple(item["params"]) == _PREFERRED_IMPULSE,
            ),
            reverse=True,
        )
        del bucket[limit:]


def _select_robust_shortlist(
    bucket: list[dict[str, Any]],
    *,
    epic: str,
    context: Dict[str, Any],
    objective: str = "robust",
) -> tuple[Dict[str, Any] | None, Dict[str, Any] | None, Dict[str, Any] | None]:
    ranked_entries = _rank_shortlist_candidates(
        bucket,
        epic=epic,
        context=context,
        objective=objective,
        top_n=1,
    )
    if not ranked_entries:
        return None, None, None
    top = ranked_entries[0]
    return top["params"], top["res"], top["summary"]


def _rank_shortlist_candidates(
    bucket: list[dict[str, Any]],
    *,
    epic: str,
    context: Dict[str, Any],
    objective: str = "robust",
    top_n: int = 3,
) -> list[dict[str, Any]]:
    if not bucket:
        return []
    ranked: list[dict[str, Any]] = []
    for item in bucket:
        params = item.get("params")
        res = item.get("res")
        if not isinstance(params, dict) or not isinstance(res, dict):
            continue
        summary = _summarize_candidate_for_ranking(epic, params, context)
        mc_summary = monte_carlo_trade_summary(res)
        if mc_summary:
            summary = dict(summary)
            summary.update(mc_summary)
        rank = _rank_result(summary, res, params=params, epic=epic, objective=objective)
        penalty_total, penalty_info = _selection_penalty(params, summary, epic)
        touch_penalty = float(penalty_info.get("touch_fragility_penalty", 0.0) or 0.0)
        recent_penalty = float(penalty_info.get("recent_behavior_penalty", 0.0) or 0.0)
        metrics = {
            "trades": int(res.get("trades", 0) or 0),
            "winrate_pct": float(res.get("win_ratio", 0.0) or 0.0) * 100.0,
            "sharpe": float(res.get("sharpe", 0.0) or 0.0),
            "sharpe_adjusted": float(res.get("sharpe", 0.0) or 0.0)
            - float(penalty_total),
            "max_drawdown_pct": float(res.get("max_drawdown_pct", 0.0) or 0.0),
            "annual_return_pct": _annual_from_result(res),
            **(
                {k: v for k, v in mc_summary.items()}
                if isinstance(mc_summary, dict)
                else {}
            ),
        }
        selection_reason = build_selection_reason(
            summary,
            metrics,
            epic=epic,
            penalty=penalty_total,
            objective=objective,
            touch_penalty=touch_penalty,
            recent_penalty=recent_penalty,
        )
        if mc_summary:
            selection_reason.update(mc_summary)
        selection_reason["touch_fragility_penalty_components"] = dict(
            penalty_info.get("touch_fragility_penalty_components") or {}
        )
        selection_reason["recent_behavior_penalty_components"] = dict(
            penalty_info.get("recent_behavior_penalty_components") or {}
        )
        ranked.append(
            {
                "rank": tuple(rank),
                "impulse_pref": (
                    1 if _impulse_tuple(params) == _PREFERRED_IMPULSE else 0
                ),
                "params": dict(params),
                "res": dict(res),
                "summary": dict(summary),
                "metrics": metrics,
                "selection_reason": selection_reason,
            }
        )
    if not ranked:
        return []
    ranked.sort(key=lambda item: (item["rank"], item["impulse_pref"]), reverse=True)
    return ranked[: max(1, int(top_n))]


def _impulse_tuple(params: Dict[str, Any] | None) -> Tuple[float, float, int]:
    if not isinstance(params, dict):
        return (2.0, 0.2, 1)
    try:
        atr_raw = params.get("impulse_atr_mult", 2.0)
        if atr_raw is None:
            atr_raw = 2.0
        atr = float(atr_raw)
        if not np.isfinite(atr) or atr <= 0.0:
            atr = 0.0
    except Exception:
        atr = 0.0
    try:
        tail_raw = params.get("impulse_tail_frac", 0.2)
        if tail_raw is None:
            tail_raw = 0.2
        tail = float(tail_raw)
        if not np.isfinite(tail) or tail <= 0.0 or tail >= 1.0:
            tail = 0.2
    except Exception:
        tail = 0.2
    try:
        cd_raw = params.get("impulse_cooldown_bars", 1)
        if cd_raw is None:
            cd_raw = 1
        cd = int(cd_raw)
        if cd <= 0:
            cd = 1
    except Exception:
        cd = 1
    return (atr, tail, cd)


def _prefer_impulse_on_equal(
    best_params: Dict[str, Any] | None, cand_params: Dict[str, Any] | None
) -> bool:
    if _impulse_tuple(cand_params) != _PREFERRED_IMPULSE:
        return False
    return _impulse_tuple(best_params) != _PREFERRED_IMPULSE


def _stage1_param_iter(
    base: Dict[str, Any],
    exhaustive: bool = False,
    *,
    max_wma: int | None = None,
    sweep_prev_bar_opposite: bool = False,
):
    base = _merge_regime_profile(base, _stage1_seed_regime_profile(base))
    # Coarse grid (fast) and broader grid (exhaustive)
    if exhaustive:
        wmas = list(range(20, 41, 2)) + [45, 50, 55, 60, 70, 80, 100, 120, 150, 200]
        holds = [1, 2, 3, 4]
        vol_modes = ["entry", "avg20", "none"]
        vol_factors = [1.0, 1.1, 1.2, 1.5]
        enforce_flags = (False, True)
    else:
        wmas = [20, 24, 27, 28, 30, 32, 40, 50, 80, 120]
        holds = [1, 2, 3]
        vol_modes = ["entry", "avg20", "none"]
        vol_factors = [1.0, 1.2, 1.5]
        enforce_flags = (True,)

    if isinstance(max_wma, int) and max_wma >= 20:
        wmas = [w for w in wmas if w <= max_wma]
    htf_mode = resolve_htf_filter_mode(base)
    wmas = [w for w in wmas if htf_filter_is_compatible(w, htf_mode, for_search=True)]

    # Respect skip_weekends from base overrides if provided; default True otherwise
    _skip_wknds = bool(base.get("skip_weekends", True))
    try:
        _base_pullback = float(base.get("entry_min_pullback_retrace_pct", 0.0) or 0.0)
    except Exception:
        _base_pullback = 0.0
    base_imp_atr, base_imp_tail, base_imp_cd = _impulse_tuple(base)
    base_wick_bias = bool(base.get("entry_requires_wick_bias", False))
    prev_bar_opts = _prev_bar_opposite_options(base, sweep=sweep_prev_bar_opposite)

    for w in wmas:
        for h in holds:
            for mode in vol_modes:
                factors = vol_factors if mode != "none" else [1.0]
                for f in factors:
                    for first_swing_profile in first_swing_profiles(
                        base, exhaustive=exhaustive
                    ):
                        for pb in (False, True):
                            for req_pos in (True,):
                                for trail in (False, True):
                                    for exit_col in (False, True):
                                        for enf_col in enforce_flags:
                                            for prev_bar_opposite in prev_bar_opts:
                                                params = dict(base)
                                                params.update(
                                                    {
                                                        "collect_equity_metrics": True,
                                                        # Use base or epic-aware default
                                                        "skip_weekends": _skip_wknds,
                                                        "enforce_color_swings": bool(
                                                            enf_col
                                                        ),
                                                        "wma_period": w,
                                                        "max_hold_days": h,
                                                        "vol_exit_mode": mode,
                                                        "vol_exit_factor": f,
                                                        "require_break_pullback_extreme": pb,
                                                        "require_positive_for_exits": req_pos,
                                                        "trailing_stop_extreme": trail,
                                                        "exit_on_color_reversal": exit_col,
                                                        "signal_block_prev_bar_opposite": bool(
                                                            prev_bar_opposite
                                                        ),
                                                        # Entry small-body gate (off in Stage 1)
                                                        "entry_requires_small_body": False,
                                                        "entry_small_body_lookback": 20,
                                                        "entry_small_body_frac_of_avg_range": 0.35,
                                                        "entry_min_pullback_retrace_pct": float(
                                                            _base_pullback
                                                        ),
                                                        "entry_requires_wick_bias": bool(
                                                            base_wick_bias
                                                        ),
                                                        # Defaults for others in stage 1
                                                        "trailing_start_delay_bars": 0,
                                                        "trailing_update_requires_full_body_and_entry_color": True,
                                                        "trailing_update_anchor_body": True,
                                                        "require_exit_same_color": True,
                                                        "vol_exit_delay_days": 0,
                                                        "stop_atr_period": 14,
                                                        "stop_atr_mult": 0.0,
                                                        "entry_volume_filter_mode": "none",
                                                        "entry_volume_lookback": 20,
                                                        "entry_volume_multiplier": 1.0,
                                                        "impulse_atr_mult": float(
                                                            base_imp_atr
                                                        ),
                                                        "impulse_tail_frac": float(
                                                            base_imp_tail
                                                        ),
                                                        "impulse_cooldown_bars": int(
                                                            base_imp_cd
                                                        ),
                                                    }
                                                )
                                                params.update(first_swing_profile)
                                                yield apply_vse_filter_defaults(
                                                    params, strip_unused=True
                                                )


def _stage2_refine_iter(
    seed: Dict[str, Any],
    exhaustive: bool = False,
    *,
    max_wma: int | None = None,
    mode: str = "local",
    sweep_prev_bar_opposite: bool = False,
):
    mode_normalized = (mode or "local").strip().lower()
    if mode_normalized == "grid":
        yield from _stage2_refine_grid_iter(
            seed,
            exhaustive=exhaustive,
            max_wma=max_wma,
            sweep_prev_bar_opposite=sweep_prev_bar_opposite,
        )
    else:
        yield from _stage2_refine_local_iter(
            seed,
            exhaustive=exhaustive,
            sweep_prev_bar_opposite=sweep_prev_bar_opposite,
        )


def _stage2_refine_grid_iter(
    seed: Dict[str, Any],
    exhaustive: bool = False,
    *,
    max_wma: int | None = None,
    sweep_prev_bar_opposite: bool = False,
):
    seed = apply_vse_filter_defaults(dict(seed), strip_unused=True)
    seed["trailing_update_requires_full_body_and_entry_color"] = True
    seed["trailing_update_anchor_body"] = True
    seed["entry_requires_wick_bias"] = bool(seed.get("entry_requires_wick_bias", False))
    # Refinement around the best stage-1 set
    if exhaustive:
        trail_delay_vals = [0, 1, 2]
        upd_full_vals = [True]
        anchor_vals = [True]
        req_same_vals = [True]
        vol_delay_vals = [0, 1, 2]
        entry_vol_modes = ["none", "high_vs_avg", "low_vs_avg"]
        entry_vol_mults = [1.0, 1.1, 1.2]
        stop_atr_mults = [0.0, 0.5, 1.0]
        exit_color_vals = [False, True]
        req_pos_vals = [True, False]
    else:
        trail_delay_vals = [0, 1]
        upd_full_vals = [True]
        anchor_vals = [True]
        req_same_vals = [True]
        vol_delay_vals = [0, 1]
        entry_vol_modes = ["none", "high_vs_avg"]
        entry_vol_mults = [1.1]
        stop_atr_mults = [0.0, 0.5]
        exit_color_vals = [False, True]
        req_pos_vals = [True, False]

    regime_profiles = _regime_profile_shortlist()
    htf_profiles = _htf_mode_shortlist_for_wma(seed.get("wma_period"))

    # Respect optional WMA cap: if the seeded WMA exceeds the cap, abort refinement
    if isinstance(max_wma, int) and max_wma >= 20:
        try:
            if int(seed.get("wma_period", 0)) > max_wma:
                return
        except Exception:
            return

    # Entry small-body gate explored in Stage 2
    small_body_vals = [False, True]
    wick_bias_base = bool(seed.get("entry_requires_wick_bias", False))
    wick_bias_vals = sorted({wick_bias_base, not wick_bias_base})
    try:
        seed_pullback = float(seed.get("entry_min_pullback_retrace_pct", 0.0) or 0.0)
    except Exception:
        seed_pullback = 0.0
    pullback_vals = {0.0, float(seed_pullback), 0.382}
    if exhaustive:
        pullback_vals |= {0.25, 0.5}
    # Remove negatives and sanitize duplicates
    pullback_vals = sorted({max(0.0, round(v, 6)) for v in pullback_vals})
    first_swing_opts = first_swing_profiles(seed, exhaustive=exhaustive)
    prev_bar_opts = _prev_bar_opposite_options(seed, sweep=sweep_prev_bar_opposite)

    for regime_profile in regime_profiles:
        for htf_profile in htf_profiles:
            for tdelay in trail_delay_vals:
                for upd_full in upd_full_vals:
                    for anchor in anchor_vals:
                        for req_same in req_same_vals:
                            for vdelay in vol_delay_vals:
                                for evm in entry_vol_modes:
                                    evmult_list = (
                                        entry_vol_mults if evm != "none" else [1.0]
                                    )
                                    for evmult in evmult_list:
                                        for atrm in stop_atr_mults:
                                            for exit_col in exit_color_vals:
                                                for req_pos in req_pos_vals:
                                                    for small_body in small_body_vals:
                                                        for wick_bias in wick_bias_vals:
                                                            for (
                                                                pb_retrace
                                                            ) in pullback_vals:
                                                                for (
                                                                    first_swing_profile
                                                                ) in first_swing_opts:
                                                                    for prev_bar_opposite in (prev_bar_opts):
                                                                        p = _merge_regime_profile(
                                                                            seed,
                                                                            regime_profile,
                                                                        )
                                                                        p.update(
                                                                            htf_profile
                                                                        )
                                                                        p.update(
                                                                            {
                                                                                "trailing_start_delay_bars": int(
                                                                                    tdelay
                                                                                ),
                                                                                "trailing_update_requires_full_body_and_entry_color": bool(
                                                                                    upd_full
                                                                                ),
                                                                                "trailing_update_anchor_body": bool(
                                                                                    anchor
                                                                                ),
                                                                                "require_exit_same_color": bool(
                                                                                    req_same
                                                                                ),
                                                                                "vol_exit_delay_days": int(
                                                                                    vdelay
                                                                                ),
                                                                                "entry_volume_filter_mode": evm,
                                                                                "entry_volume_multiplier": float(
                                                                                    evmult
                                                                                ),
                                                                                "stop_atr_mult": float(
                                                                                    atrm
                                                                                ),
                                                                                "exit_on_color_reversal": bool(
                                                                                    exit_col
                                                                                ),
                                                                                "require_positive_for_exits": bool(
                                                                                    req_pos
                                                                                ),
                                                                                "entry_requires_small_body": bool(
                                                                                    small_body
                                                                                ),
                                                                                "entry_small_body_lookback": 20,
                                                                                "entry_small_body_frac_of_avg_range": 0.35,
                                                                                "entry_requires_wick_bias": bool(
                                                                                    wick_bias
                                                                                ),
                                                                                "entry_min_pullback_retrace_pct": float(
                                                                                    pb_retrace
                                                                                ),
                                                                                "signal_block_prev_bar_opposite": bool(
                                                                                    prev_bar_opposite
                                                                                ),
                                                                            }
                                                                        )
                                                                        p.update(
                                                                            first_swing_profile
                                                                        )
                                                                        yield apply_vse_filter_defaults(
                                                                            p,
                                                                            strip_unused=True,
                                                                        )


def _values_equal(a: Any, b: Any) -> bool:
    if a is None and b is None:
        return True
    if isinstance(a, str) or isinstance(b, str):
        return str(a) == str(b)
    try:
        return float(a) == float(b)
    except Exception:
        return a == b


def _stage2_refine_local_iter(
    seed: Dict[str, Any],
    exhaustive: bool = False,
    *,
    sweep_prev_bar_opposite: bool = False,
) -> Iterable[Dict[str, Any]]:
    seed = apply_vse_filter_defaults(dict(seed), strip_unused=True)
    seed["trailing_update_requires_full_body_and_entry_color"] = True
    seed["trailing_update_anchor_body"] = True
    seed["entry_requires_wick_bias"] = bool(seed.get("entry_requires_wick_bias", False))
    seen: set[tuple] = set()
    # Local mode is intentionally capped even in exhaustive search.
    # The broader search happens in Stage 1; Stage 2 should remain a bounded
    # neighborhood around the Stage-1 winner so the optimizer can run on small
    # machines without exploding to the full cross-product.
    limit = 80000 if exhaustive else 20000

    def _key(d: Dict[str, Any]) -> tuple:
        return tuple(sorted((k, repr(v)) for k, v in d.items()))

    def emit(update: Dict[str, Any], *, allow_no_change: bool = False):
        cand = dict(seed)
        changed = False
        for k, v in update.items():
            if _values_equal(cand.get(k), v):
                continue
            cand[k] = v
            changed = True
        key = _key(cand)
        if key in seen:
            return None
        if not changed and not allow_no_change:
            seen.add(key)
            return None
        seen.add(key)
        return cand

    base = emit({}, allow_no_change=True)
    if base is not None:
        yield base
        yielded = 1
        if yielded >= limit:
            return
    else:
        yielded = 0

    def _build_option_dicts(
        base_dict: Dict[str, Any], variants: list[Dict[str, Any]]
    ) -> list[Dict[str, Any]]:
        opts: list[Dict[str, Any]] = []
        seen_local: set[tuple] = set()
        all_variants = ([base_dict] if base_dict else []) + variants
        for item in all_variants:
            if not item:
                continue
            key = tuple(sorted((k, repr(v)) for k, v in item.items()))
            if key in seen_local:
                continue
            seen_local.add(key)
            opts.append(dict(item))
        return opts

    def _build_value_options(base_val: Any, extra_vals: list[Any]) -> list[Any]:
        opts: list[Any] = []
        seen_vals: set[str] = set()

        def _add(val: Any):
            key = repr(val)
            if key in seen_vals:
                return
            seen_vals.add(key)
            opts.append(val)

        if base_val is not None:
            _add(base_val)
        for val in extra_vals:
            _add(val)
        return opts

    w_seed = int(seed.get("wma_period", 60) or 60)
    w_deltas = [-10, -5, 0, 5, 10] if exhaustive else [-5, 0, 5]
    wma_opts: list[Dict[str, Any]] = []
    seen_w: set[int] = set()
    for d in w_deltas:
        val = max(5, w_seed + d)
        if val in seen_w:
            continue
        seen_w.add(val)
        wma_opts.append({"wma_period": val})

    trail_base = {
        "trailing_stop_extreme": bool(seed.get("trailing_stop_extreme", False)),
        "trailing_start_delay_bars": int(seed.get("trailing_start_delay_bars", 0) or 0),
        "trailing_update_requires_full_body_and_entry_color": True,
        "trailing_update_anchor_body": True,
    }
    trail_profiles = _build_option_dicts(
        trail_base,
        [
            {
                "trailing_stop_extreme": True,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": True,
                "trailing_update_anchor_body": True,
            },
            {
                "trailing_stop_extreme": True,
                "trailing_start_delay_bars": 1,
                "trailing_update_requires_full_body_and_entry_color": True,
                "trailing_update_anchor_body": True,
            },
            {
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": True,
                "trailing_update_anchor_body": True,
            },
        ],
    )

    vol_base = {
        "vol_exit_mode": str(seed.get("vol_exit_mode", "entry")),
        "vol_exit_factor": float(seed.get("vol_exit_factor", 1.0) or 1.0),
        "vol_exit_delay_days": int(seed.get("vol_exit_delay_days", 0) or 0),
        "require_exit_same_color": True,
    }
    vol_profiles = _build_option_dicts(
        vol_base,
        [
            {
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.2,
                "vol_exit_delay_days": 1,
                "require_exit_same_color": True,
            },
            {
                "vol_exit_mode": "avg20",
                "vol_exit_factor": 1.1,
                "vol_exit_delay_days": 0,
                "require_exit_same_color": True,
            },
            {
                "vol_exit_mode": "none",
                "vol_exit_factor": 1.0,
                "vol_exit_delay_days": 0,
                "require_exit_same_color": True,
            },
        ],
    )
    if exhaustive:
        vol_profiles.append(
            {
                "vol_exit_mode": "avg20",
                "vol_exit_factor": 1.5,
                "vol_exit_delay_days": 1,
                "require_exit_same_color": True,
            }
        )

    stop_atr_base = float(seed.get("stop_atr_mult", 0.0) or 0.0)
    stop_atr_opts = _build_value_options(stop_atr_base, [0.0, 0.5, 1.0])
    stop_atr_dicts = [{"stop_atr_mult": float(v)} for v in stop_atr_opts]

    pullback_base = float(seed.get("entry_min_pullback_retrace_pct", 0.0) or 0.0)
    pullback_vals = _build_value_options(pullback_base, [0.0, 0.25, 0.382, 0.5])
    pullback_dicts = [
        {"entry_min_pullback_retrace_pct": float(v)} for v in pullback_vals
    ]
    first_swing_dicts = first_swing_profiles(seed, exhaustive=exhaustive)

    vol_filter_base = {
        "entry_volume_filter_mode": str(seed.get("entry_volume_filter_mode", "none")),
        "entry_volume_multiplier": float(
            seed.get("entry_volume_multiplier", 1.0) or 1.0
        ),
    }
    vol_filter_profiles = _build_option_dicts(
        vol_filter_base,
        [
            {"entry_volume_filter_mode": "high_vs_avg", "entry_volume_multiplier": 1.1},
            {"entry_volume_filter_mode": "low_vs_avg", "entry_volume_multiplier": 1.1},
            {"entry_volume_filter_mode": "none", "entry_volume_multiplier": 1.0},
        ],
    )
    regime_profiles = _build_option_dicts(
        apply_vse_filter_defaults(seed, strip_unused=True),
        _regime_profile_shortlist(),
    )

    entry_small_base = bool(seed.get("entry_requires_small_body", False))
    entry_small_opts = [entry_small_base, not entry_small_base]
    wick_bias_base = bool(seed.get("entry_requires_wick_bias", False))
    wick_bias_opts = sorted({wick_bias_base, not wick_bias_base})

    require_pos_opts = [True]
    prev_bar_profiles = [
        {"signal_block_prev_bar_opposite": bool(v)}
        for v in _prev_bar_opposite_options(seed, sweep=sweep_prev_bar_opposite)
    ]

    for w in wma_opts:
        htf_profiles = _htf_mode_shortlist_for_wma(
            w.get("wma_period", seed.get("wma_period"))
        )
        for trail in trail_profiles:
            for vol in vol_profiles:
                for stop in stop_atr_dicts:
                    for pb in pullback_dicts:
                        for vf in vol_filter_profiles:
                            for htf_profile in htf_profiles:
                                for prev_bar_profile in prev_bar_profiles:
                                    base_update: Dict[str, Any] = {}
                                    for part in (
                                        w,
                                        htf_profile,
                                        trail,
                                        vol,
                                        stop,
                                        pb,
                                        vf,
                                        prev_bar_profile,
                                    ):
                                        base_update.update(part)
                                    cand = emit(base_update)
                                    if cand is not None:
                                        yield apply_vse_filter_defaults(
                                            cand, strip_unused=True
                                        )
                                        yielded += 1
                                        if yielded >= limit:
                                            return
                                    for regime in regime_profiles:
                                        for small in entry_small_opts:
                                            for wick_bias in wick_bias_opts:
                                                for req_pos in require_pos_opts:
                                                    for (
                                                        first_swing_update
                                                    ) in first_swing_dicts:
                                                        update = dict(base_update)
                                                        update.update(regime)
                                                        update.update(
                                                            first_swing_update
                                                        )
                                                        update[
                                                            "entry_requires_small_body"
                                                        ] = bool(small)
                                                        update[
                                                            "entry_requires_wick_bias"
                                                        ] = bool(wick_bias)
                                                        update[
                                                            "require_positive_for_exits"
                                                        ] = bool(req_pos)
                                                        cand2 = emit(update)
                                                        if cand2 is not None:
                                                            yield apply_vse_filter_defaults(
                                                                cand2, strip_unused=True
                                                            )
                                                            yielded += 1
                                                            if yielded >= limit:
                                                                return


def _run_search(
    epic: str,
    capital: float,
    risk: float,
    exhaustive: bool = True,
    days: int | None = None,
    out_path: str | None = None,
    *,
    min_trades: int = 0,
    min_winrate: float = 0.0,
    max_wma: int | None = None,
    stage2_mode: str = "local",
    signal_block: bool = False,
    entry_on_touch: bool = False,
    entry_on_touch_hourly: bool = False,
    trade_side: str | None = None,
    objective: str = "robust",
    holdout_days: int | None = None,
    embargo_days: int | None = None,
):
    objective_norm = normalize_objective(objective)
    df = _load_df(epic)
    if df is None or df.empty:
        print(f"[ERR] No cached candles for {epic}.")
        return 2
    # If days is specified, trim to newest N candles
    try:
        if days is not None and int(days) > 0 and len(df) > int(days):
            df = df.tail(int(days)).copy()
    except Exception:
        pass
    split_meta = build_optimizer_split(
        df,
        epic=epic,
        holdout_days=holdout_days,
        embargo_days=embargo_days,
    )
    train_df = split_meta.get("train_df")
    if isinstance(train_df, pd.DataFrame) and not train_df.empty:
        df = train_df
    touch_hourly_confirm_df = None
    if entry_on_touch_hourly:
        touch_hourly_confirm_df = load_vse_touch_confirm_hourly_runtime(epic, day_df=df)
        if touch_hourly_confirm_df is None:
            print(
                f"[ERR] No cached hourly candles for {epic}; cannot run --entry-on-touch-hourly."
            )
            return 2

    base = _strip_gslo_min_stop(
        _strategy_param_overrides("Volume Second Entry", epic=epic, symbol=None) or {}
    )
    base = _merge_regime_profile(base, _stage1_seed_regime_profile(base))
    base = apply_vse_filter_defaults(base, strip_unused=True)
    base["require_positive_for_exits"] = True
    if entry_on_touch or entry_on_touch_hourly:
        base["entry_on_touch"] = True
    if entry_on_touch_hourly:
        base["entry_next_day_hourly"] = True
    try:
        side_norm = (trade_side or "").strip().lower()
    except Exception:
        side_norm = ""
    if side_norm in ("long", "short"):
        base["trade_side"] = side_norm
    elif trade_side is not None:
        base.pop("trade_side", None)
    # If skip_weekends not specified in overrides, set epic-aware default:
    #   - Non-crypto: True (drop weekend stubs)
    #   - Crypto: False (keep 7-day series)
    if "skip_weekends" not in base:
        base["skip_weekends"] = bool(epic not in _crypto_epics())
    base = _apply_signal_block_params(base, signal_block=bool(signal_block))

    # helpers for progress display
    def _fmt_eta(seconds: float) -> str:
        try:
            seconds = max(0, int(seconds))
            h, rem = divmod(seconds, 3600)
            m, s = divmod(rem, 60)
            if h:
                return f"{h:02d}:{m:02d}:{s:02d}"
            else:
                return f"{m:02d}:{s:02d}"
        except Exception:
            return "--:--"

    def _print_progress(
        stage: str, i: int, total: int, start_ts: float, *, last_perc: float
    ) -> float:
        import sys, time

        if total <= 0:
            return last_perc
        perc = (i / total) * 100.0
        stream = sys.stdout
        is_tty = False
        try:
            is_tty = bool(stream.isatty())
        except Exception:
            is_tty = False
        step = 0.5 if is_tty else 5.0
        if perc - last_perc < step and i < total:
            return last_perc
        elapsed = time.time() - start_ts
        eta = (elapsed * (total - i) / i) if i > 0 else 0.0
        bar_w = 28
        filled = int(bar_w * min(1.0, i / total))
        bar = "#" * filled + "-" * (bar_w - filled)
        line = f"{stage} [{bar}] {perc:6.2f}%  {i}/{total}  ETA { _fmt_eta(eta) }"
        if is_tty:
            stream.write(f"\r{line}")
            if i >= total:
                stream.write("\n")
        else:
            stream.write(f"{line}\n")
        stream.flush()
        return perc

    robust_context = (
        _build_robust_context(
            epic,
            df,
            base,
            capital=float(capital),
            risk=float(risk),
            skip_weekends=bool(epic not in _crypto_epics()),
            signal_block=bool(signal_block),
            touch_hourly_confirm_df=touch_hourly_confirm_df,
        )
        if objective_norm == "robust"
        else {}
    )
    shortlist_cap = _shortlist_limit(exhaustive=bool(exhaustive))

    # Stage 1 search
    best1 = None
    best1_params: Dict[str, Any] | None = None
    best1_res: Dict[str, Any] | None = None
    best1_summary: Dict[str, Any] | None = None
    # Track global best regardless of min_trades to seed Stage 2 if needed
    best1_any = None
    best1_any_params: Dict[str, Any] | None = None
    best1_any_res: Dict[str, Any] | None = None
    best1_any_summary: Dict[str, Any] | None = None
    stage1_shortlist: list[dict[str, Any]] = []
    stage1_any_shortlist: list[dict[str, Any]] = []
    # Count total for progress
    import time

    stage1_total = 0
    for _ in _stage1_param_iter(
        base,
        exhaustive=exhaustive,
        max_wma=max_wma,
        sweep_prev_bar_opposite=bool(signal_block),
    ):
        stage1_total += 1
    if stage1_total == 0:
        print("[ERR] No WMA candidates remain after applying --max-wma constraint.")
        return 3
    stage1_start = time.time()
    stage1_seen = 0
    last_perc = -1.0
    # Align weekend handling with live behavior
    skip_wknds = epic not in _crypto_epics()
    for params in _stage1_param_iter(
        base,
        exhaustive=exhaustive,
        max_wma=max_wma,
        sweep_prev_bar_opposite=bool(signal_block),
    ):
        res = _run_vse_eval(
            epic,
            df,
            params,
            capital=float(capital),
            risk=float(risk),
            skip_weekends=bool(skip_wknds),
            signal_block=bool(signal_block),
            touch_hourly_confirm_df=touch_hourly_confirm_df,
            debug=False,
        )
        sc = _score(res, params=params, epic=epic)
        tr = int(res.get("trades", 0) or 0)
        wr_ratio = float(res.get("win_ratio", 0.0) or 0.0)
        meets_filters = (tr >= int(min_trades)) and (wr_ratio >= float(min_winrate))
        aligned_params = apply_vse_filter_defaults(dict(params), strip_unused=True)
        aligned_params["skip_weekends"] = bool(skip_wknds)
        aligned_params = _apply_signal_block_params(
            aligned_params, signal_block=bool(signal_block)
        )
        _append_shortlist(
            stage1_any_shortlist,
            params=aligned_params,
            res=res,
            score=sc,
            limit=shortlist_cap,
        )
        if meets_filters:
            _append_shortlist(
                stage1_shortlist,
                params=aligned_params,
                res=res,
                score=sc,
                limit=shortlist_cap,
            )
        # Track global best (ignoring min_trades)
        if (
            best1_any is None
            or sc > best1_any
            or (sc == best1_any and _prefer_impulse_on_equal(best1_any_params, params))
        ):
            best1_any = sc
            best1_any_params = dict(aligned_params)
            best1_any_res = dict(res)
        # Track best meeting filters (if requested)
        if meets_filters:
            if (
                best1 is None
                or sc > best1
                or (sc == best1 and _prefer_impulse_on_equal(best1_params, params))
            ):
                best1 = sc
                best1_params = dict(aligned_params)
                best1_res = dict(res)
        stage1_seen += 1
        last_perc = _print_progress(
            "Stage 1", stage1_seen, stage1_total, stage1_start, last_perc=last_perc
        )

    if objective_norm == "robust":
        robust_stage1_params, robust_stage1_res, robust_stage1_summary = (
            _select_robust_shortlist(
                stage1_shortlist,
                epic=epic,
                context=robust_context,
                objective=objective_norm,
            )
        )
        if robust_stage1_params is not None and robust_stage1_res is not None:
            best1_params = robust_stage1_params
            best1_res = robust_stage1_res
            best1_summary = robust_stage1_summary
        robust_stage1_any_params, robust_stage1_any_res, robust_stage1_any_summary = (
            _select_robust_shortlist(
                stage1_any_shortlist,
                epic=epic,
                context=robust_context,
                objective=objective_norm,
            )
        )
        if robust_stage1_any_params is not None and robust_stage1_any_res is not None:
            best1_any_params = robust_stage1_any_params
            best1_any_res = robust_stage1_any_res
            best1_any_summary = robust_stage1_any_summary

    if best1_params is None or best1_res is None:
        if best1_any_params is None or best1_any_res is None:
            print("[ERR] Stage 1 failed to evaluate any combo.")
            return 3
        # Fall back to global best if no candidate met min_trades
        best1_params = best1_any_params
        best1_res = best1_any_res
        best1_summary = best1_any_summary

    # Stage 2 refine
    best = None
    best_params: Dict[str, Any] | None = None
    best_res: Dict[str, Any] | None = None
    best_summary: Dict[str, Any] | None = None
    # Also track best regardless of min_trades to report if no candidate meets threshold
    best_any = None
    best_any_params: Dict[str, Any] | None = None
    best_any_res: Dict[str, Any] | None = None
    best_any_summary: Dict[str, Any] | None = None
    stage2_shortlist: list[dict[str, Any]] = []
    stage2_any_shortlist: list[dict[str, Any]] = []
    stage2_mode_norm = (stage2_mode or "local").strip().lower()
    if stage2_mode_norm != "grid":
        stage2_total = 0
        for _ in _stage2_refine_iter(
            best1_params,
            exhaustive=exhaustive,
            max_wma=max_wma,
            mode=stage2_mode_norm,
            sweep_prev_bar_opposite=bool(signal_block),
        ):
            stage2_total += 1
        stage2_iter_eval = _stage2_refine_iter(
            best1_params,
            exhaustive=exhaustive,
            max_wma=max_wma,
            mode=stage2_mode_norm,
            sweep_prev_bar_opposite=bool(signal_block),
        )
    else:
        stage2_total = 0
        for _ in _stage2_refine_iter(
            best1_params,
            exhaustive=exhaustive,
            max_wma=max_wma,
            mode=stage2_mode_norm,
            sweep_prev_bar_opposite=bool(signal_block),
        ):
            stage2_total += 1
        stage2_iter_eval = _stage2_refine_iter(
            best1_params,
            exhaustive=exhaustive,
            max_wma=max_wma,
            mode=stage2_mode_norm,
            sweep_prev_bar_opposite=bool(signal_block),
        )
    stage2_start = time.time()
    stage2_seen = 0
    last_perc2 = -1.0
    for params in stage2_iter_eval:
        res = _run_vse_eval(
            epic,
            df,
            params,
            capital=float(capital),
            risk=float(risk),
            skip_weekends=bool(skip_wknds),
            signal_block=bool(signal_block),
            touch_hourly_confirm_df=touch_hourly_confirm_df,
            debug=False,
        )
        sc = _score(res, params=params, epic=epic)
        tr = int(res.get("trades", 0) or 0)
        wr_ratio = float(res.get("win_ratio", 0.0) or 0.0)
        meets_filters = (tr >= int(min_trades)) and (wr_ratio >= float(min_winrate))
        aligned_params = apply_vse_filter_defaults(dict(params), strip_unused=True)
        aligned_params["skip_weekends"] = bool(skip_wknds)
        aligned_params = _apply_signal_block_params(
            aligned_params, signal_block=bool(signal_block)
        )
        _append_shortlist(
            stage2_any_shortlist,
            params=aligned_params,
            res=res,
            score=sc,
            limit=shortlist_cap,
        )
        if meets_filters:
            _append_shortlist(
                stage2_shortlist,
                params=aligned_params,
                res=res,
                score=sc,
                limit=shortlist_cap,
            )
        # Track best overall
        if (
            best_any is None
            or sc > best_any
            or (sc == best_any and _prefer_impulse_on_equal(best_any_params, params))
        ):
            best_any = sc
            best_any_params = dict(aligned_params)
            best_any_res = dict(res)
        # Track best meeting filters if requested
        if meets_filters:
            if (
                best is None
                or sc > best
                or (sc == best and _prefer_impulse_on_equal(best_params, params))
            ):
                best = sc
                best_params = dict(aligned_params)
                best_res = dict(res)
        stage2_seen += 1
        last_perc2 = _print_progress(
            "Stage 2", stage2_seen, stage2_total, stage2_start, last_perc=last_perc2
        )

    if objective_norm == "robust":
        robust_stage2_params, robust_stage2_res, robust_stage2_summary = (
            _select_robust_shortlist(
                stage2_shortlist,
                epic=epic,
                context=robust_context,
                objective=objective_norm,
            )
        )
        if robust_stage2_params is not None and robust_stage2_res is not None:
            best_params = robust_stage2_params
            best_res = robust_stage2_res
            best_summary = robust_stage2_summary
        robust_stage2_any_params, robust_stage2_any_res, robust_stage2_any_summary = (
            _select_robust_shortlist(
                stage2_any_shortlist,
                epic=epic,
                context=robust_context,
                objective=objective_norm,
            )
        )
        if robust_stage2_any_params is not None and robust_stage2_any_res is not None:
            best_any_params = robust_stage2_any_params
            best_any_res = robust_stage2_any_res
            best_any_summary = robust_stage2_any_summary

    # Prefer best that meets min_trades; otherwise fall back to overall best
    params = (
        (best_params or best1_params)
        if (best_params or best1_params)
        else (best_any_params or best1_any_params)
    )
    res = (
        (best_res or best1_res)
        if (best_res or best1_res)
        else (best_any_res or best1_any_res)
    )
    robust_summary = (
        (best_summary or best1_summary)
        if (best_summary or best1_summary)
        else (best_any_summary or best1_any_summary)
    )
    shortlist_pool = (
        stage2_shortlist
        or stage2_any_shortlist
        or stage1_shortlist
        or stage1_any_shortlist
    )
    top_candidates = _rank_shortlist_candidates(
        shortlist_pool,
        epic=epic,
        context=robust_context,
        objective=objective_norm,
        top_n=3,
    )

    # Post-sweep max-ATR% check: evaluate a small candidate set separately.
    def _max_atr_candidates(seed_params: Dict[str, Any]) -> list[float]:
        try:
            base = float(seed_params.get("max_atr_pct", 0.0) or 0.0)
        except Exception:
            base = 0.0
        if exhaustive:
            vals = [0.0, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0, 12.0]
        else:
            vals = [0.0, 6.0, 8.0, 10.0]
        # Ensure base is included
        if base not in vals:
            vals.insert(0, base)
        # De-dup while preserving order
        out = []
        seen = set()
        for v in vals:
            try:
                fv = float(v)
            except Exception:
                continue
            if fv in seen:
                continue
            seen.add(fv)
            out.append(fv)
        return out

    # Post-sweep impulse check: evaluate impulse variants separately.
    def _eval_params(p: Dict[str, Any]) -> Dict[str, Any]:
        return _run_vse_eval(
            epic,
            df,
            p,
            capital=float(capital),
            risk=float(risk),
            skip_weekends=bool(skip_wknds),
            signal_block=bool(signal_block),
            touch_hourly_confirm_df=touch_hourly_confirm_df,
            debug=False,
        )

    if isinstance(params, dict) and isinstance(res, dict):
        base_summary = (
            _summarize_candidate_for_ranking(epic, params, robust_context)
            if objective_norm == "robust"
            else None
        )
        base_sc = _rank_result(
            base_summary, res, params=params, epic=epic, objective=objective_norm
        )
        best_regime_params = apply_vse_filter_defaults(dict(params), strip_unused=True)
        best_regime_res = dict(res)
        best_regime_summary = (
            dict(base_summary) if isinstance(base_summary, dict) else None
        )
        best_regime_sc = base_sc
        for cand_params in _regime_family_refine_profiles(best_regime_params):
            if params_cache_key(cand_params) == params_cache_key(best_regime_params):
                continue
            cand_res = _eval_params(cand_params)
            cand_summary = (
                _summarize_candidate_for_ranking(epic, cand_params, robust_context)
                if objective_norm == "robust"
                else None
            )
            cand_sc = _rank_result(
                cand_summary,
                cand_res,
                params=cand_params,
                epic=epic,
                objective=objective_norm,
            )
            if cand_sc > best_regime_sc:
                best_regime_sc = cand_sc
                best_regime_params = apply_vse_filter_defaults(
                    dict(cand_params), strip_unused=True
                )
                best_regime_res = dict(cand_res)
                best_regime_summary = (
                    dict(cand_summary) if isinstance(cand_summary, dict) else None
                )
        params = best_regime_params
        res = best_regime_res
        robust_summary = best_regime_summary

    if isinstance(params, dict) and isinstance(res, dict):
        htf_candidates: list[Dict[str, Any]] = []
        for htf_profile in _htf_mode_shortlist_for_wma(params.get("wma_period")):
            cand_params = apply_vse_filter_defaults(dict(params), strip_unused=True)
            cand_params.update(htf_profile)
            cand_params = apply_vse_filter_defaults(cand_params, strip_unused=True)
            cand_res = _eval_params(cand_params)
            cand_summary = (
                _summarize_candidate_for_ranking(epic, cand_params, robust_context)
                if objective_norm == "robust"
                else None
            )
            cand_sc = _rank_result(
                cand_summary,
                cand_res,
                params=cand_params,
                epic=epic,
                objective=objective_norm,
            )
            htf_candidates.append(
                {
                    "params": dict(cand_params),
                    "res": dict(cand_res),
                    "summary": (
                        dict(cand_summary) if isinstance(cand_summary, dict) else None
                    ),
                    "score": cand_sc,
                    "mode": resolve_htf_filter_mode(cand_params),
                }
            )
        if htf_candidates:
            best_htf = max(htf_candidates, key=lambda item: item["score"])

            def _ensure_robust_summary(candidate: Dict[str, Any]) -> Dict[str, Any]:
                nonlocal robust_context
                summary = candidate.get("summary")
                if isinstance(summary, dict):
                    return summary
                if not robust_context:
                    robust_context = _build_robust_context(
                        epic,
                        df,
                        base,
                        capital=float(capital),
                        risk=float(risk),
                        skip_weekends=bool(skip_wknds),
                        signal_block=bool(signal_block),
                    )
                summary = _summarize_candidate_for_ranking(
                    epic, candidate["params"], robust_context
                )
                candidate["summary"] = dict(summary)
                return candidate["summary"]

            if best_htf.get("mode") == "off":
                try:
                    strategy_wma = int(
                        best_htf.get("params", {}).get("wma_period") or 0
                    )
                except Exception:
                    strategy_wma = 0
                if strategy_wma <= 20:
                    filtered_candidates = [
                        item for item in htf_candidates if item.get("mode") != "off"
                    ]
                    guard_details: Dict[str, Any]
                    if filtered_candidates:
                        off_summary = _ensure_robust_summary(best_htf)
                        robust_candidates = []
                        for item in htf_candidates:
                            robust_summary_item = _ensure_robust_summary(item)
                            robust_candidates.append(
                                (
                                    _rank_result(
                                        robust_summary_item,
                                        item["res"],
                                        params=item["params"],
                                        epic=epic,
                                        objective="robust",
                                    ),
                                    item,
                                )
                            )
                        robust_candidates.sort(key=lambda it: it[0], reverse=True)
                        robust_best = robust_candidates[0][1]
                        filtered_ranked = [
                            it for it in robust_candidates if it[1].get("mode") != "off"
                        ]
                        filtered_best = (
                            filtered_ranked[0][1] if filtered_ranked else None
                        )
                        if filtered_best is None:
                            guard_details = {
                                "applied": False,
                                "passed": True,
                                "reason": "no_filtered_alternative",
                                "strategy_wma": strategy_wma,
                            }
                            off_summary["htf_off_small_wma_guard"] = dict(guard_details)
                        elif robust_best.get("mode") != "off":
                            guard_details = {
                                "applied": True,
                                "passed": False,
                                "reason": "off_not_robust_winner",
                                "strategy_wma": strategy_wma,
                                "filtered_mode": str(filtered_best.get("mode") or ""),
                                "robust_winner_mode": str(
                                    robust_best.get("mode") or ""
                                ),
                            }
                            filtered_summary = _ensure_robust_summary(filtered_best)
                            filtered_summary["htf_off_small_wma_guard"] = dict(
                                guard_details
                            )
                            best_htf = filtered_best
                        else:
                            filtered_summary = _ensure_robust_summary(filtered_best)
                            guard_allowed, guard_details = _htf_off_small_wma_guard(
                                strategy_wma=strategy_wma,
                                off_summary=off_summary,
                                filtered_summary=filtered_summary,
                                filtered_mode=str(filtered_best.get("mode") or ""),
                            )
                            guard_details["robust_winner_mode"] = "off"
                            if guard_allowed:
                                off_summary["htf_off_small_wma_guard"] = dict(
                                    guard_details
                                )
                            else:
                                filtered_summary["htf_off_small_wma_guard"] = dict(
                                    guard_details
                                )
                                best_htf = filtered_best
                    else:
                        summary = _ensure_robust_summary(best_htf)
                        summary["htf_off_small_wma_guard"] = {
                            "applied": False,
                            "passed": True,
                            "reason": "no_filtered_alternative",
                            "strategy_wma": strategy_wma,
                        }
            params = dict(best_htf["params"])
            res = dict(best_htf["res"])
            robust_summary = (
                dict(best_htf["summary"])
                if isinstance(best_htf.get("summary"), dict)
                else None
            )

    if isinstance(params, dict) and isinstance(res, dict):
        base_summary = (
            _summarize_candidate_for_ranking(epic, params, robust_context)
            if objective_norm == "robust"
            else None
        )
        base_sc = _rank_result(
            base_summary, res, params=params, epic=epic, objective=objective_norm
        )
        best_atr_params = dict(params)
        best_atr_res = dict(res)
        best_atr_summary = (
            dict(base_summary) if isinstance(base_summary, dict) else None
        )
        best_atr_sc = base_sc
        base_params = dict(params)
        for atr_pct in _max_atr_candidates(base_params):
            try:
                cur_val = float(base_params.get("max_atr_pct", 0.0) or 0.0)
            except Exception:
                cur_val = 0.0
            if float(atr_pct) == cur_val:
                continue
            cand_params = dict(base_params)
            cand_params["max_atr_pct"] = float(atr_pct)
            cand_res = _eval_params(cand_params)
            cand_summary = (
                _summarize_candidate_for_ranking(epic, cand_params, robust_context)
                if objective_norm == "robust"
                else None
            )
            cand_sc = _rank_result(
                cand_summary,
                cand_res,
                params=cand_params,
                epic=epic,
                objective=objective_norm,
            )
            if cand_sc > best_atr_sc:
                best_atr_sc = cand_sc
                best_atr_params = dict(cand_params)
                best_atr_res = dict(cand_res)
                best_atr_summary = (
                    dict(cand_summary) if isinstance(cand_summary, dict) else None
                )
        params = best_atr_params
        res = best_atr_res
        robust_summary = best_atr_summary

    def _impulse_candidates(seed_params: Dict[str, Any]) -> list[Dict[str, Any]]:
        base_atr, base_tail, base_cd = _impulse_tuple(seed_params)
        if exhaustive:
            atr_vals = [0.0, 2.0, 2.5, 3.0]
            cd_vals = [1, 2]
        else:
            atr_vals = [0.0, 2.0]
            cd_vals = [1]
        if signal_block:
            atr_vals = [v for v in atr_vals if float(v) > 0.0]
        tail_vals = [0.2, 0.25, 0.3]
        out: list[Dict[str, Any]] = []
        seen: set[Tuple[float, float, int]] = set()
        for atr in atr_vals:
            if atr <= 0.0:
                tup = (0.0, float(base_tail), int(base_cd))
                if tup not in seen:
                    seen.add(tup)
                    out.append(
                        {
                            "impulse_atr_mult": 0.0,
                            "impulse_tail_frac": float(base_tail),
                            "impulse_cooldown_bars": int(base_cd),
                        }
                    )
                continue
            for tail in tail_vals:
                for cd in cd_vals:
                    tup = (float(atr), float(tail), int(cd))
                    if tup in seen:
                        continue
                    seen.add(tup)
                    out.append(
                        {
                            "impulse_atr_mult": float(atr),
                            "impulse_tail_frac": float(tail),
                            "impulse_cooldown_bars": int(cd),
                        }
                    )
        # Ensure base and preferred tuples are included
        for tup in (_impulse_tuple(seed_params), _PREFERRED_IMPULSE):
            if tup in seen:
                continue
            seen.add(tup)
            out.append(
                {
                    "impulse_atr_mult": float(tup[0]),
                    "impulse_tail_frac": float(tup[1]),
                    "impulse_cooldown_bars": int(tup[2]),
                }
            )
        return out

    if isinstance(params, dict) and isinstance(res, dict):
        base_summary = (
            _summarize_candidate_for_ranking(epic, params, robust_context)
            if objective_norm == "robust"
            else None
        )
        base_sc = _rank_result(
            base_summary, res, params=params, epic=epic, objective=objective_norm
        )
        best_imp_params = dict(params)
        best_imp_res = dict(res)
        best_imp_summary = (
            dict(base_summary) if isinstance(base_summary, dict) else None
        )
        best_imp_sc = base_sc
        for imp in _impulse_candidates(best_imp_params):
            cand_params = dict(best_imp_params)
            cand_params.update(imp)
            if _impulse_tuple(cand_params) == _impulse_tuple(best_imp_params):
                continue
            cand_res = _eval_params(cand_params)
            cand_summary = (
                _summarize_candidate_for_ranking(epic, cand_params, robust_context)
                if objective_norm == "robust"
                else None
            )
            cand_sc = _rank_result(
                cand_summary,
                cand_res,
                params=cand_params,
                epic=epic,
                objective=objective_norm,
            )
            if cand_sc > best_imp_sc or (
                cand_sc == best_imp_sc
                and _prefer_impulse_on_equal(best_imp_params, cand_params)
            ):
                best_imp_sc = cand_sc
                best_imp_params = dict(cand_params)
                best_imp_res = dict(cand_res)
                best_imp_summary = (
                    dict(cand_summary) if isinstance(cand_summary, dict) else None
                )
        params = best_imp_params
        res = best_imp_res
        robust_summary = best_imp_summary

    # Compute metrics
    trades = int(res.get("trades", 0))
    wr = float(res.get("win_ratio", 0.0)) * 100.0
    sharpe = float(res.get("sharpe", 0.0))
    mdd = float(res.get("max_drawdown_pct", 0.0))
    ann = _annual_from_result(res)
    if not isinstance(robust_summary, dict) or not robust_summary:
        if not robust_context:
            robust_context = _build_robust_context(
                epic,
                df,
                base,
                capital=float(capital),
                risk=float(risk),
                skip_weekends=bool(skip_wknds),
                signal_block=bool(signal_block),
            )
        robust_summary = _summarize_candidate_for_ranking(epic, params, robust_context)
    penalty_total, penalty_info = _selection_penalty(params, robust_summary, epic)
    touch_penalty = float(penalty_info.get("touch_fragility_penalty", 0.0) or 0.0)
    recent_penalty = float(penalty_info.get("recent_behavior_penalty", 0.0) or 0.0)
    touch_penalty_components = (
        penalty_info.get("touch_fragility_penalty_components") or {}
    )
    recent_penalty_components = (
        penalty_info.get("recent_behavior_penalty_components") or {}
    )
    sharpe_adjusted = float(sharpe) - float(penalty_total)
    selection_reason = build_selection_reason(
        robust_summary,
        {
            "trades": trades,
            "winrate_pct": wr,
            "sharpe": sharpe,
            "sharpe_adjusted": sharpe_adjusted,
            "max_drawdown_pct": mdd,
            "annual_return_pct": ann,
        },
        epic=epic,
        penalty=penalty_total,
        objective=objective_norm,
        touch_penalty=touch_penalty,
        recent_penalty=recent_penalty,
    )
    mc_summary = monte_carlo_trade_summary(res)
    if mc_summary:
        selection_reason.update(mc_summary)
    guard_info = (
        robust_summary.get("htf_off_small_wma_guard")
        if isinstance(robust_summary, dict)
        else None
    )
    if isinstance(guard_info, dict) and guard_info:
        selection_reason["htf_off_small_wma_guard"] = dict(guard_info)
    selection_reason["touch_fragility_penalty_components"] = dict(
        touch_penalty_components
    )
    selection_reason["recent_behavior_penalty_components"] = dict(
        recent_penalty_components
    )

    # Extract newest 5 trades by parsing debug lines
    runner_dbg = _runner_for_vse(params)
    buf = io.StringIO()
    with redirect_stdout(buf):
        try:
            kwd = apply_vse_filter_defaults(dict(params), strip_unused=True)
            kwd["risk_pct"] = float(risk)
            kwd["debug"] = True
            kwd["skip_weekends"] = bool(skip_wknds)
            if touch_hourly_confirm_df is not None and bool(kwd.get("entry_on_touch")):
                kwd = apply_vse_touch_confirm_hourly_runtime(
                    kwd, touch_hourly_confirm_df
                )
            kwd = _apply_signal_block_params(kwd, signal_block=bool(signal_block))
            runner_dbg(df=df, initial_capital=float(capital), **kwd)
        except TypeError:
            runner_dbg(df, float(capital))
    # Match debug trade lines emitted by the strategy runner
    # Example:
    #   [DBG] Trade 12: LONG 2024-03-01 -> 2024-03-05 | entry_mid=..., exit_mid=..., qty=..., entry_fill=..., exit_fill=..., pnl=...
    pat = re.compile(
        r"^\[DBG\] Trade (\d+):\s+(LONG|SHORT)\s+(\d{4}-\d{2}-\d{2})\s+->\s+(\d{4}-\d{2}-\d{2}).*?"
        r"entry_fill=([0-9.]+)(?:,\s*entry_ts=[^,]+)?(?:,\s*premium=[-0-9.]+)?"
        r",\s*exit_fill=([0-9.]+),\s*pnl=([-0-9.]+)"
    )
    trs: list[dict] = []
    for ln in buf.getvalue().splitlines():
        m = pat.search(ln)
        if m:
            trs.append(
                {
                    "entry_date": m.group(3),
                    "exit_date": m.group(4),
                    "side": m.group(2),
                    "entry_fill": float(m.group(5)),
                    "exit_fill": float(m.group(6)),
                    "pnl": float(m.group(7)),
                }
            )
    trs.sort(key=lambda r: r["exit_date"], reverse=True)
    trs = trs[:5]

    # Print results in the same format as interactive output
    print("BEST PARAMS:")
    for k in sorted(params.keys()):
        print(f"  {k} = {params[k]}")

    print("MAXH TRADES  WINRATE % SHARPE  MAX DD %  ANNUAL %  ")
    print("---------------------------------------------------")
    print(
        f"{params.get('max_hold_days'):>5}{trades:>8}{wr:>10.2f}{sharpe:>8.3f}{mdd:>10.2f}{ann:>10.2f}"
    )
    if penalty_total > 0.0:
        print(
            f"selection_penalty={penalty_total:.3f} "
            f"adjusted_sharpe={sharpe_adjusted:.3f} "
            f"(volume_none={touch_penalty_components.get('volume_none', 0.0):.3f}, "
            f"adx_soft={touch_penalty_components.get('adx_soft', 0.0):.3f}, "
            f"slope_soft={touch_penalty_components.get('slope_soft', 0.0):.3f}, "
            f"impulse_off={touch_penalty_components.get('impulse_off', 0.0):.3f}, "
            f"first_swing_disabled={touch_penalty_components.get('first_swing_disabled', 0.0):.3f}; "
            f"recent_trade_density={recent_penalty_components.get('recent_trade_density', 0.0):.3f}, "
            f"recent_trade_clusters={recent_penalty_components.get('recent_trade_clusters', 0.0):.3f}, "
            f"recent_loss_rate={recent_penalty_components.get('recent_loss_rate', 0.0):.3f}, "
            f"medium_trade_density={recent_penalty_components.get('medium_trade_density', 0.0):.3f})"
        )
    print(f"selection_reason: {_format_selection_reason(selection_reason)}")

    print("\nNewest 5 trades")
    print("ENTRY DATE  EXIT DATE   SIDE   ENTRY     EXIT      PNL       ")
    print("-------------------------------------------------------------")
    for t in trs:
        print(
            f"{t['entry_date']:>12}{t['exit_date']:>12}{t['side']:>7}{t['entry_fill']:>10.3f}{t['exit_fill']:>10.3f}{t['pnl']:>10.2f}"
        )

    # Persist results to JSON
    # Determine effective and requested days for output metadata
    days_requested = int(days) if days is not None else None
    effective_days = len(df)

    try:
        record = {
            "run_ts": datetime.now(timezone.utc).isoformat(),
            "epic": epic,
            "capital": float(capital),
            "risk_pct": float(risk),
            "exhaustive": bool(exhaustive),
            "objective": objective_norm,
            # Preserve the CLI argument value and always include effective days used
            "days": days_requested,
            "days_used": int(effective_days),
            "holdout": {
                k: v
                for k, v in split_meta.items()
                if k not in {"train_df", "holdout_df"}
            },
            "best_params": {
                k: v
                for k, v in dict(params or {}).items()
                if k != "entry_next_day_hourly"
            },
            "summary": robust_summary,
            "selection_reason": selection_reason,
            "metrics": {
                "trades": trades,
                "winrate_pct": wr,
                "sharpe": sharpe,
                "sharpe_adjusted": sharpe_adjusted,
                "selection_penalty_total": penalty_total,
                "touch_fragility_penalty": touch_penalty,
                "touch_fragility_penalty_components": touch_penalty_components,
                "recent_behavior_penalty": recent_penalty,
                "recent_behavior_penalty_components": recent_penalty_components,
                "max_drawdown_pct": mdd,
                "annual_return_pct": ann,
                **(
                    {k: v for k, v in mc_summary.items()}
                    if isinstance(mc_summary, dict)
                    else {}
                ),
            },
            "top_candidates": [
                {
                    "params": {
                        k: v
                        for k, v in dict(entry.get("params") or {}).items()
                        if k != "entry_next_day_hourly"
                    },
                    "summary": entry.get("summary"),
                    "metrics": entry.get("metrics"),
                    "selection_reason": entry.get("selection_reason"),
                    "rank": list(entry.get("rank") or []),
                }
                for entry in top_candidates
                if isinstance(entry, dict)
            ],
            "newest_trades": trs,
        }
        # Default output path
        if not out_path:
            out_path = os.path.join(ROOT, "data", "vse_best_runs.json")
        out_path = data_file(out_path)
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        # Append to array in file
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            try:
                with open(out_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                if not isinstance(existing, list):
                    existing = []
            except Exception:
                existing = []
        else:
            existing = []
        existing.append(record)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(existing, f, indent=2)
        print(f"\nSaved results to {out_path}")
    except Exception as e:
        print(f"[WARN] Could not save JSON results: {e}")

    return 0


def main() -> int:
    _enable_line_buffered_stdio()
    ap = argparse.ArgumentParser(
        description="Find best VSE params by Sharpe for a given epic"
    )
    ap.add_argument(
        "--epic", required=True, help="Instrument epic, e.g., SILVER, GOLD, US500"
    )
    ap.add_argument("--capital", type=float, default=10_000.0)
    ap.add_argument(
        "--risk",
        type=float,
        default=0.01,
        help="Risk per trade fraction (default 0.01)",
    )
    ap.add_argument(
        "--fast",
        action="store_true",
        help="Use faster, narrower grids instead of exhaustive search",
    )
    ap.add_argument(
        "--stage2-mode",
        choices=["local", "grid"],
        default="local",
        help="Stage 2 refinement style: 'local' toggles around the Stage-1 winner (fast, default) or 'grid' for the full combinational sweep (slow).",
    )
    ap.add_argument(
        "--max-wma",
        type=int,
        default=None,
        help="Optional cap on the WMA period considered during the sweep (e.g., 60).",
    )
    ap.add_argument(
        "--days", type=int, default=None, help="Limit to newest N candles (e.g., 250)"
    )
    ap.add_argument(
        "--holdout-days",
        type=int,
        default=None,
        help="Reserve newest N calendar days as untouched holdout.",
    )
    ap.add_argument(
        "--embargo-days",
        type=int,
        default=None,
        help="Embargo N calendar days before the holdout.",
    )
    ap.add_argument(
        "--out",
        default=None,
        help="Output JSON path (default: data/vse_best_runs.json)",
    )
    ap.add_argument(
        "--min-trades",
        type=int,
        default=0,
        help="Minimum trades required in the window (filters selection)",
    )
    ap.add_argument(
        "--objective",
        choices=["robust", "raw"],
        default="robust",
        help="Candidate selection objective (default: robust).",
    )
    ap.add_argument(
        "--min-winrate",
        type=float,
        default=0.0,
        help="Minimum win rate percentage required when selecting params (0-100).",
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
    ap.add_argument(
        "--trade-side",
        choices=["both", "long", "short"],
        default=None,
        help="Optional side filter for VSE: long-only, short-only, or both (default).",
    )
    signal_group = ap.add_mutually_exclusive_group()
    signal_group.add_argument(
        "--signal-block",
        dest="signal_block",
        action="store_true",
        help="Apply setup-of-the-day block defaults for VSE; previous-bar opposite remains sweepable (default).",
    )
    signal_group.add_argument(
        "--no-signal-block",
        dest="signal_block",
        action="store_false",
        help="Disable setup-of-the-day blocks (previous-bar opposite and impulse block) for VSE.",
    )
    ap.set_defaults(signal_block=True)
    ap.add_argument(
        "--refresh-gslo",
        action="store_true",
        help="Refresh GSLO min stop distance from Capital.com before the sweep.",
    )
    args = ap.parse_args()
    if args.refresh_gslo:
        _refresh_gslo_min_stop(args.epic.strip().upper())
    return _run_search(
        args.epic.strip().upper(),
        float(args.capital),
        float(args.risk),
        exhaustive=(not args.fast),
        days=(int(args.days) if args.days else None),
        out_path=args.out,
        min_trades=int(args.min_trades),
        min_winrate=float(args.min_winrate),
        max_wma=(int(args.max_wma) if args.max_wma else None),
        stage2_mode=args.stage2_mode,
        signal_block=bool(args.signal_block),
        entry_on_touch=bool(args.entry_on_touch or args.entry_on_touch_hourly),
        entry_on_touch_hourly=bool(args.entry_on_touch_hourly),
        trade_side=(
            args.trade_side.strip().lower()
            if isinstance(args.trade_side, str)
            else None
        ),
        objective=str(args.objective),
        holdout_days=(int(args.holdout_days) if args.holdout_days else None),
        embargo_days=(int(args.embargo_days) if args.embargo_days else None),
    )


if __name__ == "__main__":
    sys.exit(main())
