#!/usr/bin/env python3
"""
Refine a best-by-Sharpe candidate around a small neighborhood to reduce
worst drawdown across multi-window evaluation while preserving Sharpe.

Example:
  python tools/vse_refine_params.py --epic UNIUSD --days 500 \
    --target-dd 14.7 --top 5

Notes:
  - Loads candidate params from data/vse_best_runs.json for the given epic
    (preferring the record with matching --days if provided; otherwise newest).
  - Evaluates across the same default windows as vse_stability_check:
      anchored: last 252, 504, 756 bars
      rolling: 252 bars, step 63 bars, over last 3 years
  - Aligns weekend handling with live: crypto epics keep weekends.
  - Prints the best variants that satisfy:
      • median_trades >= 10
      • pos_sharpe_frac >= 0.7
      • median_sharpe >= 0.5
      • abs(worst_dd) <= target_dd (from --target-dd)
      • winrate_pct >= --min-winrate (if provided)
    Compares each variant to the current baseline overrides and ranks by
    walk-forward robustness first (median OOS Sharpe, beat-rate, worst-window
    behavior), then by full-run metrics. Outputs are de-duplicated by
    performance across windows.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import sys
from contextlib import redirect_stdout
from typing import Any, Dict, List, Tuple

# Ensure repo root on sys.path
HERE = os.path.abspath(os.path.dirname(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.input_validation import data_file
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd

from core.management.commands.setup_of_the_day import (
    _load_candles_cache,
    _strategy_param_overrides,
)  # type: ignore
from core.strategies import get_registry  # type: ignore
from core.strategies.vse_deterministic_filters import (
    apply_vse_filter_defaults,
    htf_filter_is_compatible,
    resolve_htf_filter_mode,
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
        for win in sorted({5, 7, 10, 14, max(2, base_window)}):
            for min_val in sorted(
                {
                    0.15,
                    0.20,
                    0.25,
                    max(0.05, round(base_min - 0.05, 4)),
                    round(base_min, 4),
                    min(0.95, round(base_min + 0.05, 4)),
                }
            ):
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
        for lb in sorted({3, 5, 7, max(1, base_lb)}):
            for thr in sorted(
                {
                    2.5,
                    5.0,
                    max(0.25, round(base_thr - 2.5, 4)),
                    round(base_thr, 4),
                    round(base_thr + 2.5, 4),
                }
            ):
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


def _htf_mode_shortlist_for_wma(strategy_wma: Any) -> list[Dict[str, Any]]:
    out: list[Dict[str, Any]] = []
    for mode in ("off", "wma100", "wma200"):
        if not htf_filter_is_compatible(strategy_wma, mode, for_search=True):
            continue
        out.append({"htf_filter_mode": mode})
    return out or [{"htf_filter_mode": "off"}]


def _selection_penalty(
    params: Dict[str, Any] | None,
    summary: Dict[str, Any] | None,
    epic: str,
) -> Tuple[float, Dict[str, Any]]:
    return selection_penalty(params, summary, epic=epic)


def _robust_rank(
    params_obj: dict,
    sumobj: dict,
    metrics_obj: dict,
    epic: str,
    *,
    objective: str = "robust",
) -> tuple:
    pen, _ = _selection_penalty(params_obj, sumobj, epic)
    return rank_candidate(
        sumobj, metrics_obj, epic=epic, penalty=pen, objective=objective
    )


def _legacy_refine_score(params_obj: dict, sumobj: dict, epic: str) -> float:
    med_sh = float(sumobj.get("median_sharpe") or 0.0)
    beat = sumobj.get("beat_frac")
    beat = float(beat) if beat is not None else 0.5
    pen, _ = _selection_penalty(params_obj, sumobj, epic)
    adj_sh = med_sh - float(pen)
    sh_n = max(0.0, min(1.0, adj_sh / 3.0))
    return 0.65 * beat + 0.35 * sh_n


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


def _htf_guard_group_key(params: Dict[str, Any]) -> tuple:
    normalized = apply_vse_filter_defaults(dict(params or {}), strip_unused=True)
    normalized.pop("htf_filter_mode", None)
    normalized.pop("htf_trend_wma_period", None)
    return params_cache_key(normalized)


def _apply_small_wma_htf_off_guard(
    variants: List[tuple[dict, dict, dict]],
    *,
    epic: str,
) -> List[tuple[dict, dict, dict]]:
    grouped: Dict[tuple, List[tuple[dict, dict, dict]]] = {}
    for item in variants:
        params_obj = item[0] if isinstance(item, tuple) and len(item) > 0 else {}
        if not isinstance(params_obj, dict):
            continue
        grouped.setdefault(_htf_guard_group_key(params_obj), []).append(item)

    out: List[tuple[dict, dict, dict]] = []
    for group in grouped.values():
        if not group:
            continue
        try:
            strategy_wma = int((group[0][0] or {}).get("wma_period") or 0)
        except Exception:
            strategy_wma = 0
        if strategy_wma > 20:
            out.extend(group)
            continue
        off_group = [
            item for item in group if resolve_htf_filter_mode(item[0]) == "off"
        ]
        filtered_group = [
            item for item in group if resolve_htf_filter_mode(item[0]) != "off"
        ]
        if not off_group or not filtered_group:
            if off_group:
                for _, summary_obj, _ in off_group:
                    if isinstance(summary_obj, dict):
                        summary_obj["htf_off_small_wma_guard"] = {
                            "applied": False,
                            "passed": True,
                            "reason": "no_filtered_alternative",
                            "strategy_wma": strategy_wma,
                        }
            out.extend(group)
            continue
        robust_ranked = sorted(
            group,
            key=lambda item: _robust_rank(
                item[0], item[1], item[2], epic, objective="robust"
            ),
            reverse=True,
        )
        robust_best = robust_ranked[0]
        robust_best_mode = resolve_htf_filter_mode(robust_best[0])
        filtered_best = next(
            (
                item
                for item in robust_ranked
                if resolve_htf_filter_mode(item[0]) != "off"
            ),
            None,
        )
        if filtered_best is None:
            out.extend(group)
            continue
        if robust_best_mode != "off":
            if isinstance(filtered_best[1], dict):
                filtered_best[1]["htf_off_small_wma_guard"] = {
                    "applied": True,
                    "passed": False,
                    "reason": "off_not_robust_winner",
                    "strategy_wma": strategy_wma,
                    "filtered_mode": resolve_htf_filter_mode(filtered_best[0]),
                    "robust_winner_mode": robust_best_mode,
                }
            out.extend(filtered_group)
            continue
        guard_allowed, guard_details = _htf_off_small_wma_guard(
            strategy_wma=strategy_wma,
            off_summary=robust_best[1],
            filtered_summary=filtered_best[1],
            filtered_mode=resolve_htf_filter_mode(filtered_best[0]),
        )
        guard_details["robust_winner_mode"] = "off"
        if guard_allowed:
            if isinstance(robust_best[1], dict):
                robust_best[1]["htf_off_small_wma_guard"] = dict(guard_details)
            out.extend(group)
        else:
            if isinstance(filtered_best[1], dict):
                filtered_best[1]["htf_off_small_wma_guard"] = dict(guard_details)
            out.extend(filtered_group)
    return out


def _load_best_record(path: str, epic: str, days: int | None) -> dict | None:
    try:
        path = data_file(path)
        with open(path, "r", encoding="utf-8") as f:
            arr = json.load(f)
        if not isinstance(arr, list):
            return None
    except Exception:
        return None
    ep = (epic or "").strip().upper()
    rows = [
        r
        for r in arr
        if isinstance(r, dict) and (str(r.get("epic") or "").upper() == ep)
    ]
    if not rows:
        return None
    if days is not None:
        d = int(days)
        by_used = [r for r in rows if int(r.get("days_used") or -1) == d]
        by_arg = [r for r in rows if int(r.get("days") or -1) == d]
        rows = by_used or by_arg or rows
    rows.sort(key=lambda r: str(r.get("run_ts") or ""), reverse=True)
    return rows[0]


def _build_windows(df: pd.DataFrame) -> list[tuple[str, pd.DataFrame]]:
    n = len(df)
    wins: list[tuple[str, pd.DataFrame]] = []
    for L in (252, 504, 756):
        if n >= L:
            wins.append((f"last_{L}", df.iloc[-L:].copy()))
    roll_len, roll_step, roll_years = 252, 63, 3
    total = roll_len * max(1, roll_years)
    if n >= total:
        start = n - total
        i = start + roll_len
        while i <= n:
            wins.append((f"roll_{i-roll_len}_{i}", df.iloc[i - roll_len : i].copy()))
            i += roll_step
    return wins


def _runner_for_vse(params: Dict[str, Any]):
    reg = get_registry()
    entry = reg.get("Volume Second Entry")
    if entry is None:
        raise RuntimeError("Volume Second Entry not in registry")
    try:
        return entry(**params)
    except TypeError:
        return entry


def _ann_from_equity(index: list[Any] | None, equity: list[float] | None) -> float:
    if not index or not equity or len(index) != len(equity):
        return 0.0
    try:
        idx = pd.DatetimeIndex([pd.Timestamp(x) for x in index])
    except Exception:
        idx = pd.Index(range(len(equity)))
    series = pd.Series([float(v) for v in equity], index=idx)
    returns = series.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    if len(returns) < 2:
        return 0.0
    total = float((1.0 + returns).prod())
    annual = (total ** (252.0 / len(returns)) - 1.0) * 100.0
    return float(annual)


def _extract_latest_trades(
    epic: str,
    df: pd.DataFrame,
    params: Dict[str, Any],
    capital: float,
    risk: float,
    *,
    touch_hourly_confirm_df: Any = None,
) -> List[Dict[str, Any]]:
    buf = io.StringIO()
    kw = apply_vse_filter_defaults(dict(params), strip_unused=True)
    kw["risk_pct"] = float(risk)
    kw["debug"] = True
    kw.setdefault("collect_equity_metrics", True)
    kw["skip_weekends"] = epic not in _crypto_epics()
    kw["epic"] = epic
    if touch_hourly_confirm_df is not None and bool(kw.get("entry_on_touch")):
        kw = apply_vse_touch_confirm_hourly_runtime(kw, touch_hourly_confirm_df)
    runner = _runner_for_vse(kw)
    with redirect_stdout(buf):
        try:
            runner(df=df, initial_capital=float(capital), **kw)
        except TypeError:
            runner(df, float(capital))
    pat = re.compile(
        r"^\[DBG\] Trade (\d+):\s+(LONG|SHORT)\s+(\d{4}-\d{2}-\d{2})\s+->\s+(\d{4}-\d{2}-\d{2}).*?"
        r"entry_fill=([0-9.]+)(?:,\s*entry_ts=[^,]+)?(?:,\s*premium=[-0-9.]+)?"
        r",\s*exit_fill=([0-9.]+),\s*pnl=([-0-9.]+)"
    )
    trades: List[Dict[str, Any]] = []
    for line in buf.getvalue().splitlines():
        m = pat.search(line)
        if m:
            trades.append(
                {
                    "entry_date": m.group(3),
                    "exit_date": m.group(4),
                    "side": m.group(2),
                    "entry_fill": float(m.group(5)),
                    "exit_fill": float(m.group(6)),
                    "pnl": float(m.group(7)),
                }
            )
    trades.sort(key=lambda r: r["exit_date"], reverse=True)
    return trades[:5]


def _full_run_metrics(
    epic: str,
    df: pd.DataFrame,
    params: Dict[str, Any],
    capital: float,
    risk: float,
    *,
    touch_hourly_confirm_df: Any = None,
) -> Dict[str, Any]:
    metrics = _run_frame_metrics(
        epic,
        df,
        params,
        capital=capital,
        risk=risk,
        touch_hourly_confirm_df=touch_hourly_confirm_df,
    )
    metrics["latest_trades"] = _extract_latest_trades(
        epic,
        df,
        params,
        capital,
        risk,
        touch_hourly_confirm_df=touch_hourly_confirm_df,
    )
    return metrics


def _run_frame_metrics(
    epic: str,
    df: pd.DataFrame,
    params: Dict[str, Any],
    capital: float,
    risk: float,
    *,
    touch_hourly_confirm_df: Any = None,
) -> Dict[str, Any]:
    kw = apply_vse_filter_defaults(dict(params), strip_unused=True)
    kw["risk_pct"] = float(risk)
    kw["debug"] = False
    kw["collect_equity_metrics"] = True
    kw["skip_weekends"] = epic not in _crypto_epics()
    kw["epic"] = epic
    if touch_hourly_confirm_df is not None and bool(kw.get("entry_on_touch")):
        kw = apply_vse_touch_confirm_hourly_runtime(kw, touch_hourly_confirm_df)
    runner = _runner_for_vse(kw)
    try:
        out = runner(df=df, initial_capital=float(capital), **kw)
    except TypeError:
        out = runner(df, float(capital))
    trades = int(out.get("trades", 0) or 0)
    winrate = float(out.get("win_ratio", 0.0) or 0.0) * 100.0
    sharpe = float(out.get("sharpe", 0.0) or 0.0)
    mdd = float(out.get("max_drawdown_pct", 0.0) or 0.0)
    ann = _ann_from_equity(out.get("equity_index"), out.get("equity_curve"))
    return {
        "trades": trades,
        "wins": int(out.get("wins", 0) or 0),
        "win_ratio": float(out.get("win_ratio", 0.0) or 0.0),
        "winrate_pct": winrate,
        "sharpe": sharpe,
        "max_dd_pct": mdd,
        "max_drawdown_pct": mdd,
        "annual_return_pct": ann,
        "annual_pct": ann,
        "ann_return": ann,
        "trade_entry_times": list(out.get("trade_entry_times") or []),
        "trade_pnls": [float(v) for v in (out.get("trade_pnls") or [])],
        "trade_return_pcts": [float(v) for v in (out.get("trade_return_pcts") or [])],
        "trade_r_multiples": [float(v) for v in (out.get("trade_r_multiples") or [])],
    }


def _build_recent_summary(
    epic: str,
    df: pd.DataFrame,
    params: Dict[str, Any],
    *,
    capital: float,
    risk: float,
    touch_hourly_confirm_df: Any = None,
    eval_cache: Dict[tuple[str, str], Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    param_key = params_cache_key(
        apply_vse_filter_defaults(dict(params), strip_unused=True)
    )
    cache = eval_cache if isinstance(eval_cache, dict) else {}

    def _eval_window(label: str, wdf: pd.DataFrame) -> Dict[str, Any]:
        bounds = (
            pd.Timestamp(wdf.index.min()).isoformat(),
            pd.Timestamp(wdf.index.max()).isoformat(),
        )
        cache_key = (f"recent:{label}:{bounds[0]}:{bounds[1]}", param_key)
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return dict(cached)
        window_touch_runtime = None
        if touch_hourly_confirm_df is not None:
            window_touch_runtime = slice_vse_touch_confirm_hourly_runtime(
                touch_hourly_confirm_df,
                day_df=wdf,
            )
        out = _run_frame_metrics(
            epic,
            wdf,
            params,
            capital=capital,
            risk=risk,
            touch_hourly_confirm_df=window_touch_runtime,
        )
        cache[cache_key] = dict(out)
        return dict(out)

    return build_recent_overlay_summary(df, epic, _eval_window)


def _print_best_block(params: Dict[str, Any], metrics: Dict[str, Any]) -> None:
    print("BEST PARAMS:")
    for k in sorted(params.keys()):
        print(f"  {k} = {params[k]}")

    trades = int(metrics.get("trades", 0))
    winrate = float(metrics.get("winrate_pct", 0.0))
    sharpe = float(metrics.get("sharpe", 0.0))
    mdd = float(metrics.get("max_dd_pct", 0.0))
    annual = float(metrics.get("annual_pct", 0.0))

    print("MAXH TRADES  WINRATE % SHARPE  MAX DD %  ANNUAL %  ")
    print("---------------------------------------------------")
    print(
        f"{params.get('max_hold_days'):>5}{trades:>8}{winrate:>10.2f}{sharpe:>8.3f}{mdd:>10.2f}{annual:>10.2f}"
    )

    print("\nNewest 5 trades")
    print("ENTRY DATE  EXIT DATE   SIDE   ENTRY     EXIT      PNL       ")
    print("-------------------------------------------------------------")
    for t in metrics.get("latest_trades", []) or []:
        print(
            f"{t['entry_date']:>12}{t['exit_date']:>12}{t['side']:>7}"
            f"{t['entry_fill']:>10.3f}{t['exit_fill']:>10.3f}{t['pnl']:>10.2f}"
        )


def _eval_on_windows(
    epic: str,
    df: pd.DataFrame,
    params: Dict[str, Any],
    *,
    capital: float,
    risk: float,
    signal_block: bool = False,
    entry_on_touch: bool = False,
    touch_hourly_confirm_df: Any = None,
    eval_cache: Dict[tuple[str, str], Dict[str, Any]] | None = None,
) -> dict:
    """Evaluate a param set across windows and vs baseline.

    Returns summary with per-window candidate metrics and adds beat-rate vs
    baseline if baseline exists for the epic.
    """
    # Candidate kwargs
    kw = _strip_gslo_min_stop(params or {})
    kw = apply_vse_filter_defaults(kw, strip_unused=True)
    kw["require_positive_for_exits"] = True
    kw.setdefault("risk_pct", float(risk))
    kw.setdefault("collect_equity_metrics", True)
    kw.setdefault("debug", False)
    # Align weekend behavior with live
    kw["skip_weekends"] = epic not in _crypto_epics()
    if entry_on_touch:
        kw["entry_on_touch"] = True
    kw = _apply_signal_block_params(kw, signal_block=bool(signal_block))

    # Baseline (current overrides)
    baseline = _strip_gslo_min_stop(
        _strategy_param_overrides("Volume Second Entry", epic=epic, symbol=None) or {}
    )
    base_kw = apply_vse_filter_defaults(dict(baseline), strip_unused=True)
    base_kw["require_positive_for_exits"] = True
    base_kw.setdefault("risk_pct", float(risk))
    base_kw.setdefault("collect_equity_metrics", True)
    base_kw.setdefault("debug", False)
    base_kw["skip_weekends"] = epic not in _crypto_epics()
    if entry_on_touch:
        base_kw["entry_on_touch"] = True
    base_kw = _apply_signal_block_params(base_kw, signal_block=bool(signal_block))

    wins = _build_windows(df)
    window_touch_runtime_map: dict[str, Any] = {}
    if touch_hourly_confirm_df is not None:
        for name, wdf in wins:
            window_touch_runtime_map[str(name)] = (
                slice_vse_touch_confirm_hourly_runtime(
                    touch_hourly_confirm_df,
                    day_df=wdf,
                )
            )
    per_rows: list[
        tuple[str, float, float, int, float | None, float | None, int | None]
    ] = []
    base_sh_list: list[float] = []
    base_dd_list: list[float] = []
    base_tr_list: list[int] = []

    if eval_cache is None:
        eval_cache = {}

    for name, wdf in wins:
        window_touch_runtime = window_touch_runtime_map.get(str(name))
        # Candidate
        cand_key = (f"cand:{name}", params_cache_key(kw))
        if cand_key in eval_cache:
            out = eval_cache[cand_key]
        else:
            out = _run_frame_metrics(
                epic,
                wdf,
                kw,
                capital=capital,
                risk=risk,
                touch_hourly_confirm_df=window_touch_runtime,
            )
            eval_cache[cand_key] = dict(out)
        sh = float(out.get("sharpe", 0.0) or 0.0)
        dd = float(out.get("max_drawdown_pct", out.get("max_dd_pct", 0.0)) or 0.0)
        tr = int(out.get("trades", 0) or 0)
        # Baseline metrics for beat-rate/summary
        bsh: float | None = None
        bdd: float | None = None
        btr: int | None = None
        if baseline:
            base_key = (f"base:{name}", params_cache_key(base_kw))
            if base_key in eval_cache:
                bout = eval_cache[base_key]
            else:
                bout = _run_frame_metrics(
                    epic,
                    wdf,
                    base_kw,
                    capital=capital,
                    risk=risk,
                    touch_hourly_confirm_df=window_touch_runtime,
                )
                eval_cache[base_key] = dict(bout)
            bsh = float(bout.get("sharpe", 0.0) or 0.0)
            bdd = float(
                bout.get("max_drawdown_pct", bout.get("max_dd_pct", 0.0)) or 0.0
            )
            btr = int(bout.get("trades", 0) or 0)
            base_sh_list.append(bsh)
            base_dd_list.append(bdd)
            base_tr_list.append(btr)
        per_rows.append((name, sh, dd, tr, bsh, bdd, btr))

    if not per_rows:
        return {"windows": 0}

    shs = [x[1] for x in per_rows]
    dds = [x[2] for x in per_rows]
    trs = [x[3] for x in per_rows]
    weights = robust_window_recency_weights([row[0] for row in per_rows], len(df))
    pos_frac = (
        weighted_mean([1.0 if s > 0 else 0.0 for s in shs], weights)
        if per_rows
        else 0.0
    )
    med_sh = weighted_mean(shs, weights)
    med_tr = weighted_mean(trs, weights)
    worst_dd = float(min(dds))  # most negative

    # Beat-rate vs baseline (if baseline exists and has any signal)
    beat_frac = None
    beat_count = None
    if baseline and any(abs(x) > 1e-12 for x in base_sh_list):
        beat = sum(1 for cs, bs in zip(shs, base_sh_list) if cs >= bs)
        beat_frac = weighted_mean(
            [1.0 if cs >= bs else 0.0 for cs, bs in zip(shs, base_sh_list)],
            weights[: len(base_sh_list)],
        )
        beat_count = beat

    base_median_sh = (
        weighted_mean(base_sh_list, weights[: len(base_sh_list)])
        if base_sh_list
        else None
    )
    base_median_tr = (
        weighted_mean(base_tr_list, weights[: len(base_tr_list)])
        if base_tr_list
        else None
    )
    base_worst_dd = float(min(base_dd_list)) if base_dd_list else None

    summary = {
        "windows": len(per_rows),
        "median_sharpe": med_sh,
        "median_sharpe_unweighted": float(np.median(shs)),
        "pos_sharpe_frac": pos_frac,
        "median_trades": med_tr,
        "median_trades_unweighted": float(np.median(trs)),
        "worst_dd": worst_dd,
        "beat_frac": beat_frac,
        "beat_frac_unweighted": (
            (float(beat_count) / float(len(shs))) if beat_count is not None else None
        ),
        "beat_count": beat_count,
        "base_median_sharpe": base_median_sh,
        "base_median_sharpe_unweighted": (
            float(np.median(base_sh_list)) if base_sh_list else None
        ),
        "base_median_trades": base_median_tr,
        "base_median_trades_unweighted": (
            float(np.median(base_tr_list)) if base_tr_list else None
        ),
        "base_worst_dd": base_worst_dd,
        "window_weights": [
            (str(label), float(weight))
            for (label, *_), weight in zip(per_rows, weights)
        ],
        "per": per_rows,
    }
    recent_summary = _build_recent_summary(
        epic,
        df,
        kw,
        capital=capital,
        risk=risk,
        touch_hourly_confirm_df=touch_hourly_confirm_df,
        eval_cache=eval_cache,
    )
    if recent_summary:
        summary.update(recent_summary)
    return summary


def main() -> int:
    _enable_line_buffered_stdio()
    ap = argparse.ArgumentParser(
        description="Refine params to reduce worst DD across windows while keeping Sharpe"
    )
    ap.add_argument("--epic", required=True)
    ap.add_argument(
        "--days",
        type=int,
        default=None,
        help="Pick candidate by days_used/days from data/vse_best_runs.json",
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
        "--best-json", default=os.path.join(ROOT, "data", "vse_best_runs.json")
    )
    ap.add_argument(
        "--objective",
        choices=["robust", "raw"],
        default="robust",
        help="Candidate selection objective (default: robust).",
    )
    ap.add_argument(
        "--target-dd",
        type=float,
        default=14.7,
        help="Max allowed absolute worst DD across windows (percent)",
    )
    ap.add_argument("--top", type=int, default=5, help="How many top variants to print")
    ap.add_argument(
        "--min-winrate",
        type=float,
        default=0.0,
        help="Minimum overall win rate percentage required (0-100)",
    )
    ap.add_argument(
        "--max-wma",
        type=int,
        default=None,
        help="Optional cap on WMA period considered during refinement",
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
    args = ap.parse_args()
    objective_norm = normalize_objective(args.objective)

    epic = args.epic.strip().upper()
    rec = _load_best_record(args.best_json, epic, args.days)
    if not rec or not isinstance(rec.get("best_params"), dict):
        print(
            f"[ERR] No best_params found for {epic} in {args.best_json} (days={args.days})"
        )
        return 2
    base = _strip_gslo_min_stop(dict(rec["best_params"]))  # type: ignore[index]
    base = apply_vse_filter_defaults(base, strip_unused=True)
    base["require_positive_for_exits"] = True
    if args.entry_on_touch or args.entry_on_touch_hourly:
        base["entry_on_touch"] = True
    if args.entry_on_touch_hourly:
        base["entry_next_day_hourly"] = True
    try:
        side_norm = (args.trade_side or "").strip().lower()
    except Exception:
        side_norm = ""
    if side_norm in ("long", "short"):
        base["trade_side"] = side_norm
    elif args.trade_side is not None:
        base.pop("trade_side", None)
    base = _apply_signal_block_params(base, signal_block=bool(args.signal_block))
    capital = float(rec.get("capital") or 10_000.0)
    risk = float(rec.get("risk_pct") or 0.01)

    # Load data
    df = _load_candles_cache(epic, "DAY")
    if df is None or df.empty:
        print(f"[ERR] No cached candles for {epic}.")
        return 3
    # For non-crypto, drop weekends
    try:
        if epic not in _crypto_epics() and isinstance(df.index, pd.DatetimeIndex):
            df = df.loc[df.index.weekday < 5].copy()
    except Exception:
        pass
    try:
        if args.days is not None and int(args.days) > 0 and len(df) > int(args.days):
            df = df.tail(int(args.days)).copy()
    except Exception:
        pass
    split_meta = build_optimizer_split(
        df,
        epic=epic,
        holdout_days=(int(args.holdout_days) if args.holdout_days else None),
        embargo_days=(int(args.embargo_days) if args.embargo_days else None),
    )
    train_df = split_meta.get("train_df")
    if isinstance(train_df, pd.DataFrame) and not train_df.empty:
        df = train_df
    touch_hourly_confirm_df = None
    if args.entry_on_touch_hourly:
        touch_hourly_confirm_df = load_vse_touch_confirm_hourly_runtime(epic, day_df=df)
        if touch_hourly_confirm_df is None:
            print(
                f"[ERR] No cached hourly candles for {epic}; cannot run --entry-on-touch-hourly."
            )
            return 3

    # Define expanded neighborhood around base
    wma0 = int(base.get("wma_period", 60))
    stop_atr0 = float(base.get("stop_atr_mult", 0.5))
    ve_fac0 = float(base.get("vol_exit_factor", 1.2))
    entry_pb0 = float(base.get("entry_min_pullback_retrace_pct", 0.0) or 0.0)

    max_wma = int(args.max_wma) if args.max_wma else None

    # WMA search now covers a band 15..45 step 5 plus base±5
    wma_band = set(range(15, 46, 5)) | {max(5, wma0 - 5), wma0, wma0 + 5}
    if isinstance(max_wma, int) and max_wma >= 5:
        wma_band = {w for w in wma_band if w <= max_wma}
    if not wma_band:
        print(
            "[ERR] No WMA candidates remain after applying --max-wma constraint in refine stage."
        )
        return 2
    # ATR widening: explicitly include 0.0 and 1.0 alongside whatever base has
    stop_atr_choices = {0.0, 1.0, float(stop_atr0)}
    regime_profiles = _regime_family_refine_profiles(base)
    ve_fac_choices = {float(ve_fac0), 1.0}
    pullback_choices = {0.0, float(entry_pb0), 0.382}
    pullback_choices = {max(0.0, round(v, 6)) for v in pullback_choices}
    prev_bar_choices = _prev_bar_opposite_options(base, sweep=bool(args.signal_block))

    grid: list[Dict[str, Any]] = []
    for wma in sorted(wma_band):
        htf_profiles = _htf_mode_shortlist_for_wma(wma)
        for stop_atr in stop_atr_choices:
            for trail in {bool(base.get("trailing_stop_extreme", False)), True}:
                for req_pos in {True}:
                    for ve_fac in ve_fac_choices:
                        for regime_profile in regime_profiles:
                            for htf_profile in htf_profiles:
                                for pb_retrace in pullback_choices:
                                    for prev_bar_opposite in prev_bar_choices:
                                        p = _merge_regime_profile(base, regime_profile)
                                        p.update(htf_profile)
                                        p.update(
                                            {
                                                "wma_period": int(wma),
                                                "stop_atr_mult": float(stop_atr),
                                                "trailing_stop_extreme": bool(trail),
                                                "require_positive_for_exits": bool(
                                                    req_pos
                                                ),
                                                "vol_exit_factor": float(ve_fac),
                                                "entry_min_pullback_retrace_pct": float(
                                                    pb_retrace
                                                ),
                                                "signal_block_prev_bar_opposite": bool(
                                                    prev_bar_opposite
                                                ),
                                            }
                                        )
                                        grid.append(
                                            apply_vse_filter_defaults(
                                                p, strip_unused=True
                                            )
                                        )

    # Evaluate
    target_dd = float(args.target_dd)
    winrate_min_pct = max(0.0, min(100.0, float(args.min_winrate or 0.0)))
    variants: list[tuple[dict, dict, dict]] = []
    eval_cache: Dict[tuple[str, str], Dict[str, Any]] = {}
    for p in grid:
        summ = _eval_on_windows(
            epic,
            df,
            p,
            capital=capital,
            risk=risk,
            signal_block=bool(args.signal_block),
            entry_on_touch=bool(args.entry_on_touch or args.entry_on_touch_hourly),
            touch_hourly_confirm_df=touch_hourly_confirm_df,
            eval_cache=eval_cache,
        )
        if not summ or not summ.get("windows"):
            continue
        if summ["median_trades"] < 10:
            continue
        if summ["pos_sharpe_frac"] < 0.7:
            continue
        if summ["median_sharpe"] < 0.5:
            continue
        if abs(float(summ["worst_dd"])) > target_dd:
            continue
        metrics = _full_run_metrics(
            epic,
            df,
            p,
            capital,
            risk,
            touch_hourly_confirm_df=touch_hourly_confirm_df,
        )
        if winrate_min_pct and float(metrics.get("winrate_pct", 0.0)) < winrate_min_pct:
            continue
        variants.append((p, summ, metrics))

    if not variants:
        print(
            "[INFO] No variants satisfied the target constraints. Consider raising --target-dd slightly or expanding the grid."
        )
        # Still show the base
        base_summ = _eval_on_windows(
            epic, df, base, capital=capital, risk=risk, eval_cache=eval_cache
        )
        if base_summ.get("windows"):
            print(json.dumps({"base": base, "summary": base_summ}, indent=2))
        return 0

    # Deduplicate variants by performance fingerprint (same per-window candidate metrics)
    seen_fp: set = set()
    unique_variants: list[tuple[dict, dict, dict]] = []
    for p, s, metrics in variants:
        per = s.get("per") or []
        fp = tuple(
            (name, round(sh, 10), round(dd, 10), int(tr))
            for name, sh, dd, tr, *_ in per
        )
        if fp in seen_fp:
            continue
        seen_fp.add(fp)
        unique_variants.append((p, s, metrics))

    unique_variants = _apply_small_wma_htf_off_guard(unique_variants, epic=epic)

    unique_variants.sort(
        key=lambda it: (
            (
                _robust_rank(it[0], it[1], it[2], epic, objective=objective_norm)
                if objective_norm == "robust"
                else (
                    _legacy_refine_score(it[0], it[1], epic),
                    float(it[1]["median_sharpe"]),
                    -abs(float(it[1]["worst_dd"])),
                )
            ),
        ),
        reverse=True,
    )

    top = unique_variants[: max(1, int(args.top))]

    # Console-friendly output mirroring find_best_by_sharpe style
    print(f"REFINE RESULTS FOR {epic} (target_dd={target_dd:.2f})")
    for idx, (p, s, metrics) in enumerate(top, start=1):
        mc_summary = monte_carlo_trade_summary(metrics)
        pen, pen_info = _selection_penalty(p, s, epic)
        touch_pen = float(pen_info.get("touch_fragility_penalty", 0.0) or 0.0)
        recent_pen = float(pen_info.get("recent_behavior_penalty", 0.0) or 0.0)
        touch_pen_comps = pen_info.get("touch_fragility_penalty_components") or {}
        recent_pen_comps = pen_info.get("recent_behavior_penalty_components") or {}
        rank = _robust_rank(p, s, metrics, epic, objective=objective_norm)
        score = round(
            float(
                rank[1]
                if objective_norm == "robust"
                else _legacy_refine_score(p, s, epic)
            ),
            6,
        )
        med_sh = float(s.get("median_sharpe") or 0.0)
        med_tr = float(s.get("median_trades") or 0.0)
        pos_frac = float(s.get("pos_sharpe_frac") or 0.0)
        worst_dd = float(s.get("worst_dd") or 0.0)
        beat_frac = s.get("beat_frac")
        beat_count = s.get("beat_count")
        windows = int(s.get("windows") or 0)
        base_med_sh = s.get("base_median_sharpe")
        base_med_tr = s.get("base_median_trades")
        base_worst_dd = s.get("base_worst_dd")
        selection_reason = build_selection_reason(
            s,
            ({**metrics, **mc_summary} if mc_summary else metrics),
            epic=epic,
            penalty=pen,
            objective=objective_norm,
            touch_penalty=touch_pen,
            recent_penalty=recent_pen,
        )
        if mc_summary:
            selection_reason.update(mc_summary)
        guard_info = s.get("htf_off_small_wma_guard") if isinstance(s, dict) else None
        if isinstance(guard_info, dict) and guard_info:
            selection_reason["htf_off_small_wma_guard"] = dict(guard_info)
        selection_reason["touch_fragility_penalty_components"] = dict(touch_pen_comps)
        selection_reason["recent_behavior_penalty_components"] = dict(recent_pen_comps)

        print(
            f"\nTOP {idx} | objective={objective_norm} | score={score:.6f} | windows={windows}"
        )
        if pen > 0.0:
            print(
                f"selection_penalty={pen:.3f} "
                f"(touch={touch_pen:.3f}, recent={recent_pen:.3f})"
            )
        if any(float(v or 0.0) for v in touch_pen_comps.values()):
            print(
                "  touch components: "
                f"volume_none={touch_pen_comps.get('volume_none', 0.0):.3f}, "
                f"adx_soft={touch_pen_comps.get('adx_soft', 0.0):.3f}, "
                f"slope_soft={touch_pen_comps.get('slope_soft', 0.0):.3f}, "
                f"impulse_off={touch_pen_comps.get('impulse_off', 0.0):.3f}, "
                f"first_swing_disabled={touch_pen_comps.get('first_swing_disabled', 0.0):.3f}"
            )
        if any(float(v or 0.0) for v in recent_pen_comps.values()):
            print(
                "  recent components: "
                f"trade_density={recent_pen_comps.get('recent_trade_density', 0.0):.3f}, "
                f"clusters={recent_pen_comps.get('recent_trade_clusters', 0.0):.3f}, "
                f"loss_rate={recent_pen_comps.get('recent_loss_rate', 0.0):.3f}, "
                f"medium_density={recent_pen_comps.get('medium_trade_density', 0.0):.3f}"
            )
        print(f"selection_reason: {_format_selection_reason(selection_reason)}")

        _print_best_block(p, metrics)

        print("\nMulti-window summary")
        print(
            "WINDOWS  MED TR  POS%   BEAT%  BEAT W  MED SH  WORST DD  BASE MED SH  BASE MED TR  BASE WORST DD"
        )
        print(
            "----------------------------------------------------------------------------------------------------"
        )
        beat_pct = (
            f"{beat_frac * 100.0:7.2f}" if isinstance(beat_frac, float) else "   N/A "
        )
        beat_win = (
            f"{beat_count}/{windows}"
            if isinstance(beat_count, int) and windows
            else "-"
        )
        base_med_sh_txt = (
            f"{base_med_sh:>11.3f}"
            if isinstance(base_med_sh, float)
            else "     N/A".rjust(11)
        )
        base_med_tr_txt = (
            f"{base_med_tr:>12.2f}"
            if isinstance(base_med_tr, float)
            else "      N/A".rjust(12)
        )
        base_worst_dd_txt = (
            f"{base_worst_dd:>13.3f}"
            if isinstance(base_worst_dd, float)
            else "        N/A".rjust(13)
        )
        print(
            f"{windows:>7}{med_tr:>8.2f}{pos_frac * 100.0:>7.2f}"
            f"{beat_pct}{beat_win:>8}{med_sh:>9.3f}{worst_dd:>11.3f}"
            f"{base_med_sh_txt}{base_med_tr_txt}{base_worst_dd_txt}"
        )

        per = s.get("per") or []
        if per:
            has_base = any(len(row) > 4 and row[4] is not None for row in per)
            if has_base:
                print(
                    "\nWINDOW            C_SHARPE  C_DD%  C_TRD  B_SHARPE  B_DD%  B_TRD"
                )
                print(
                    "------------------------------------------------------------------"
                )
                for row in per:
                    name, sh, dd, tr = row[:4]
                    bsh = row[4] if len(row) > 4 else None
                    bdd = row[5] if len(row) > 5 else None
                    btr = row[6] if len(row) > 6 else None
                    bsh_txt = (
                        f"{bsh:>10.3f}" if bsh is not None else "     N/A".rjust(10)
                    )
                    bdd_txt = f"{bdd:>7.3f}" if bdd is not None else "   N/A".rjust(7)
                    btr_txt = (
                        f"{btr:>7d}" if isinstance(btr, int) else "   N/A".rjust(7)
                    )
                    print(
                        f"{name:>16}"
                        f"{sh:>10.3f}{dd:>7.3f}{tr:>7d}"
                        f"{bsh_txt}{bdd_txt}{btr_txt}"
                    )
            else:
                print("\nWINDOW            SHARPE  MAX DD %  TRADES")
                print("-------------------------------------------")
                for row in per:
                    name, sh, dd, tr = row[:4]
                    print(f"{name:>16}{sh:>9.3f}{dd:>10.3f}{tr:>8d}")

    out = []
    for p, s, metrics in top:
        mc_summary = monte_carlo_trade_summary(metrics)
        pen, pen_info = _selection_penalty(p, s, epic)
        touch_pen = float(pen_info.get("touch_fragility_penalty", 0.0) or 0.0)
        recent_pen = float(pen_info.get("recent_behavior_penalty", 0.0) or 0.0)
        touch_pen_comps = pen_info.get("touch_fragility_penalty_components") or {}
        recent_pen_comps = pen_info.get("recent_behavior_penalty_components") or {}
        rank = _robust_rank(p, s, metrics, epic, objective=objective_norm)
        selection_reason = build_selection_reason(
            s,
            ({**metrics, **mc_summary} if mc_summary else metrics),
            epic=epic,
            penalty=pen,
            objective=objective_norm,
            touch_penalty=touch_pen,
            recent_penalty=recent_pen,
        )
        if mc_summary:
            selection_reason.update(mc_summary)
        guard_info = s.get("htf_off_small_wma_guard") if isinstance(s, dict) else None
        if isinstance(guard_info, dict) and guard_info:
            selection_reason["htf_off_small_wma_guard"] = dict(guard_info)
        selection_reason["touch_fragility_penalty_components"] = dict(touch_pen_comps)
        selection_reason["recent_behavior_penalty_components"] = dict(recent_pen_comps)
        out.append(
            {
                "params": {
                    k: v
                    for k, v in dict(p or {}).items()
                    if k != "entry_next_day_hourly"
                },
                "summary": s,
                "metrics": ({**metrics, **mc_summary} if mc_summary else metrics),
                "objective": objective_norm,
                "score": round(
                    float(
                        rank[1]
                        if objective_norm == "robust"
                        else _legacy_refine_score(p, s, epic)
                    ),
                    6,
                ),
                "rank": list(rank),
                "selection_reason": selection_reason,
                "selection_penalty_total": float(pen),
                "touch_fragility_penalty": touch_pen,
                "touch_fragility_penalty_components": touch_pen_comps,
                "recent_behavior_penalty": recent_pen,
                "recent_behavior_penalty_components": recent_pen_comps,
            }
        )
    print(
        "\n"
        + json.dumps(
            {
                "epic": epic,
                "target_dd": target_dd,
                "objective": objective_norm,
                "top": out,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
