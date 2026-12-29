#!/usr/bin/env python3
"""
Build a per-instrument gate for VSE using rolling Sharpe/ann_return windows.

The gate is opt-in and intended for monthly refreshes.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional
from itertools import product

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.input_validation import data_file, instrument_code
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import pandas as pd

from core.strategies import get_registry
from core.management.commands.setup_of_the_day import (
    build_instrument_universe,
    _load_candles_cache,
    _required_history_for_strategy,
    _strategy_param_overrides,
    _parse_universe_terms,
    _matches_universe,
)
from core.strategies.vse_deterministic_filters import apply_vse_filter_defaults
from tools.vse_history_support import append_gate_history_record
from tools.vse_monte_carlo import monte_carlo_daily_return_summary
from tools.vse_policy_support import score_gate_combo
from tools.vse_stats_support import (
    STATS_POLICY_VERSION,
    acceptance_class,
    get_model_acceptance_record,
    score_vse_from_start,
)
from tools.vse_selection_support import (
    build_recent_overlay_summary,
    recent_overlay_gate_decision,
)
from tools.vse_touch_confirm_support import (
    apply_vse_touch_confirm_hourly_runtime,
    load_vse_touch_confirm_hourly_runtime,
    slice_vse_touch_confirm_hourly_runtime,
)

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


def _clear_vse_caches() -> None:
    try:
        from core.strategies import volume_second_entry as _vse
    except Exception:
        return
    for name in ("_WMA_CACHE", "_ADX_CACHE", "_ATR_CACHE", "_VOL_MA_CACHE"):
        cache = getattr(_vse, name, None)
        if isinstance(cache, dict):
            cache.clear()


def _refresh_candles(
    epic: str,
    *,
    daily_max: int = 30,
    include_hourly: bool = False,
    hourly_days: Optional[int] = None,
) -> None:
    """Best-effort refresh so gate runs on recent data."""
    fetch_cmd = [
        sys.executable,
        os.path.join(REPO_ROOT, "manage.py"),
        "fetch_candles",
        "--epic=" + instrument_code(epic),
        "--max",
        str(max(1, int(daily_max))),
        "--merge-today",
    ]
    if include_hourly:
        fetch_cmd.append("--hourly")
        if hourly_days is not None and int(hourly_days) > 0:
            fetch_cmd += ["--hourly-days", str(int(hourly_days))]
    proc = subprocess.run(fetch_cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        out = (proc.stdout or "").strip()
        err = (proc.stderr or "").strip()
        if out:
            sys.stderr.write(out + "\n")
        if err:
            sys.stderr.write(err + "\n")
        print("[WARN] fetch_candles failed; continuing with cached candles")


def _required_daily_bars_for_gate(
    windows: List[int],
    warmup: int,
) -> int:
    return max(30, int(max(windows)) + int(warmup))


def _required_daily_fetch_bars_for_gate(
    epic: Optional[str],
    symbol: Optional[str],
    required_daily_bars: int,
) -> int:
    required_daily_i = max(30, int(required_daily_bars))
    if _is_crypto(epic, symbol):
        return required_daily_i + 3
    return int(math.ceil(float(required_daily_i) * (7.0 / 5.0))) + 30


def _is_crypto(epic: Optional[str], symbol: Optional[str]) -> bool:
    ep = (epic or "").strip().upper()
    if ep in CRYPTO_EPICS:
        return True
    sym = (symbol or "").strip().lower()
    return sym.startswith("btc/") or sym.endswith("usd") and "btc" in sym


def _hourly_backfill_days_for_daily_window(
    epic: Optional[str], symbol: Optional[str], day_candles: int
) -> int:
    day_candles_i = max(1, int(day_candles))
    if _is_crypto(epic, symbol):
        return day_candles_i + 3
    return int(math.ceil(float(day_candles_i) * (7.0 / 5.0))) + 30


def _align_daily_df_to_touch_hourly_coverage(
    epic: str,
    day_df: pd.DataFrame,
) -> tuple[pd.DataFrame, int, Optional[pd.Timestamp]]:
    if (
        not isinstance(day_df, pd.DataFrame)
        or day_df.empty
        or not isinstance(day_df.index, pd.DatetimeIndex)
    ):
        return day_df, 0, None
    try:
        hourly_df = _load_candles_cache(str(epic).strip().upper(), "HOUR")
    except Exception:
        hourly_df = None
    if (
        hourly_df is None
        or hourly_df.empty
        or not isinstance(hourly_df.index, pd.DatetimeIndex)
    ):
        return day_df, 0, None
    try:
        hourly_idx = hourly_df.index
        if hourly_idx.tz is not None:
            hourly_idx = hourly_idx.tz_convert(None)
        last_hourly_day = pd.Timestamp(hourly_idx.max()).normalize()
    except Exception:
        return day_df, 0, None
    try:
        day_idx = day_df.index
        if day_idx.tz is not None:
            day_idx = day_idx.tz_convert(None)
        keep_mask = day_idx.normalize() <= last_hourly_day
    except Exception:
        return day_df, 0, last_hourly_day
    dropped = int(len(day_df) - int(keep_mask.sum()))
    if dropped <= 0:
        return day_df, 0, last_hourly_day
    trimmed = day_df.loc[keep_mask].copy()
    return trimmed, dropped, last_hourly_day


def _load_best_rows(
    best_path: str, universe_terms: List[str], strategy_name: str
) -> List[dict]:
    rows: List[dict] = []
    best_path = data_file(best_path)
    if os.path.exists(best_path):
        try:
            with open(best_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                rows = data
        except Exception:
            rows = []
    if not rows:
        instrs = build_instrument_universe("data/manual_instruments.json")
        rows = [
            {
                "instrument_name": it.get("name"),
                "instrument_symbol": it.get("symbol"),
                "instrument_epic": it.get("epic"),
                "symbol": it.get("symbol"),
                "epic": it.get("epic"),
                "strategy_name": strategy_name,
                "strategy": strategy_name,
            }
            for it in instrs
        ]
    # Universe filter
    if universe_terms:
        out = []
        for r in rows:
            sym = r.get("symbol") or r.get("instrument_symbol")
            ep = r.get("epic") or r.get("instrument_epic")
            nm = r.get("instrument_name") or r.get("name")
            if _matches_universe(sym, nm, ep, universe_terms):
                out.append(r)
        rows = out
    # Strategy filter
    out = []
    for r in rows:
        s = (r.get("strategy") or r.get("strategy_name") or "").strip().lower()
        if s == strategy_name.strip().lower():
            out.append(r)
    return out


def _window_metrics(
    runner,
    df: pd.DataFrame,
    window: int,
    warmup: int,
    base_kwargs: Dict[str, Any],
    *,
    touch_hourly_source: Any = None,
    is_vse: bool = True,
) -> Optional[Dict[str, Any]]:
    total = int(window) + int(warmup)
    if len(df) < total:
        return None
    tail = df.iloc[-total:].copy()
    try:
        start_date = tail.index[-int(window)]
    except Exception:
        return None
    kw = dict(base_kwargs)
    if touch_hourly_source is not None:
        kw.pop("intraday_df", None)
        kw.pop("intraday_runtime", None)
        window_touch_runtime = slice_vse_touch_confirm_hourly_runtime(
            touch_hourly_source, day_df=tail
        )
        if window_touch_runtime is None:
            return None
        kw = apply_vse_touch_confirm_hourly_runtime(kw, window_touch_runtime)
    kw["collect_equity_metrics"] = True
    kw["start_date"] = start_date
    try:
        res = runner(df=tail, initial_capital=10_000.0, **kw)
    except TypeError:
        if is_vse:
            # Retrying without start_date would allow trades during warm-up.
            raise
        res = runner(tail, 10_000.0)
    if not isinstance(res, dict):
        return None
    if is_vse:
        res = score_vse_from_start(
            res,
            tail,
            capital=10_000.0,
            start_date=start_date,
            skip_weekends=bool(kw.get("skip_weekends")),
        )
        ann = res["ann_return"]
    else:
        ann = _ann_from_equity(res.get("equity_index"), res.get("equity_curve"))
    try:
        sharpe = float(res.get("sharpe", 0.0) or 0.0)
    except Exception:
        sharpe = 0.0
    try:
        trades = int(res.get("trades", 0) or 0)
    except Exception:
        trades = 0
    try:
        wins = int(res.get("wins", 0) or 0)
    except Exception:
        wins = 0
    try:
        win_ratio = float(res.get("win_ratio", 0.0) or 0.0)
    except Exception:
        win_ratio = 0.0
    return {
        "ann_return_pct": ann,
        "sharpe": sharpe,
        "trades": trades,
        "wins": wins,
        "win_ratio": win_ratio,
        "winrate_pct": float(win_ratio) * 100.0 if trades > 0 else 0.0,
        "trade_entry_times": list(res.get("trade_entry_times") or []),
    }


def _ann_from_equity(
    index: Optional[List[Any]], equity: Optional[List[float]]
) -> float:
    if not index or not equity or len(index) != len(equity):
        return 0.0
    try:
        idx = pd.DatetimeIndex([pd.Timestamp(x) for x in index])
    except Exception:
        idx = pd.Index(range(len(equity)))
    try:
        series = pd.Series([float(v) for v in equity], index=idx)
    except Exception:
        return 0.0
    returns = (
        series.pct_change()
        .replace([float("inf"), float("-inf")], float("nan"))
        .dropna()
    )
    if len(returns) < 2:
        return 0.0
    total = float((1.0 + returns).prod())
    annual = (total ** (252.0 / len(returns)) - 1.0) * 100.0
    return float(annual)


def _passes_gate(
    metrics_by_window: Dict[str, Any],
    windows: List[int],
    min_sharpe: float,
    min_ann: float,
    mode: str,
    *,
    epic: Optional[str] = None,
    recent_summary: Optional[Dict[str, Any]] = None,
) -> bool:
    flags: List[bool] = []
    for w in windows:
        m = metrics_by_window.get(str(w))
        if not isinstance(m, dict):
            flags.append(False)
            continue
        ok = (float(m.get("sharpe", 0.0) or 0.0) > min_sharpe) and (
            float(m.get("ann_return_pct", 0.0) or 0.0) > min_ann
        )
        flags.append(ok)
    base_passed = any(flags) if mode == "any" else all(flags)
    if not base_passed:
        return False
    recent_passed, _ = recent_overlay_gate_decision(recent_summary, epic)
    return bool(recent_passed)


def _gate_decision(
    metrics_by_window: Dict[str, Any],
    windows: List[int],
    min_sharpe: float,
    min_ann: float,
    mode: str,
    *,
    epic: Optional[str] = None,
    recent_summary: Optional[Dict[str, Any]] = None,
    stat_profile: Optional[Dict[str, Any]] = None,
    gate_error: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    base_window_checks: List[Dict[str, Any]] = []
    window_flags: List[bool] = []
    reasons: List[str] = []
    warnings: List[str] = []
    for w in windows:
        m = metrics_by_window.get(str(w))
        if not isinstance(m, dict):
            base_window_checks.append(
                {
                    "window": int(w),
                    "present": False,
                    "sharpe": None,
                    "ann_return_pct": None,
                    "passed": False,
                    "reason": "missing_metrics",
                }
            )
            window_flags.append(False)
            continue
        sharpe = float(m.get("sharpe", 0.0) or 0.0)
        ann = float(m.get("ann_return_pct", 0.0) or 0.0)
        passed = (sharpe > float(min_sharpe)) and (ann > float(min_ann))
        base_window_checks.append(
            {
                "window": int(w),
                "present": True,
                "sharpe": sharpe,
                "ann_return_pct": ann,
                "passed": bool(passed),
                "reason": "passed" if passed else "window_thresholds_failed",
            }
        )
        window_flags.append(bool(passed))
    base_passed = any(window_flags) if mode == "any" else all(window_flags)
    if not base_passed:
        warnings.append("base_gate_failed")

    recent_passed, recent_info = recent_overlay_gate_decision(recent_summary, epic)
    if not recent_passed:
        warnings.append(
            f"recent_gate:{str((recent_info or {}).get('reason') or 'failed')}"
        )

    stat_prof = stat_profile if isinstance(stat_profile, dict) else {}
    model_passed = bool(stat_prof.get("passed"))
    if not model_passed:
        stat_reasons = stat_prof.get("reasons")
        if isinstance(stat_reasons, list) and stat_reasons:
            reasons.extend([f"stat_accept:{str(x)}" for x in stat_reasons])
        else:
            reasons.append("stat_accept:failed")

    if isinstance(gate_error, dict) and gate_error:
        err_reason = str(gate_error.get("reason") or "gate_error")
        reasons.insert(0, f"gate_error:{err_reason}")

    return {
        "passed": bool(model_passed and not gate_error),
        "base_passed": bool(base_passed),
        "recent_passed": bool(recent_passed),
        "model_passed": bool(model_passed),
        "mode": str(mode),
        "window_checks": base_window_checks,
        "recent_gate": recent_info if isinstance(recent_info, dict) else {},
        "stat_reasons": (
            list(stat_prof.get("reasons") or []) if isinstance(stat_prof, dict) else []
        ),
        "warnings": warnings,
        "reasons": reasons,
    }


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Build VSE instrument gate file.")
    p.add_argument("--best-path", default="data/best_strategies.json")
    p.add_argument("--universe", type=str, default="")
    p.add_argument("--strategy", type=str, default="Volume Second Entry")
    p.add_argument("--windows", type=str, default="180")
    p.add_argument("--min-sharpe", type=float, default=1.0)
    p.add_argument("--min-ann", type=float, default=12.5)
    p.add_argument("--mode", choices=["all", "any"], default="all")
    p.add_argument("--output", type=str, default="data/instrument_gate.json")
    p.add_argument(
        "--merge-existing",
        action="store_true",
        help="Merge with existing output so instruments outside the evaluated universe keep their prior entries.",
    )
    p.add_argument(
        "--grid-search",
        action="store_true",
        help="Search threshold combinations and pick best Sharpe.",
    )
    p.add_argument("--grid-min-sharpe", type=str, default="1.0")
    p.add_argument("--grid-min-ann", type=str, default="12.5")
    p.add_argument("--grid-windows", type=str, default="180")
    p.add_argument("--grid-modes", type=str, default="all")
    p.add_argument("--grid-back", type=int, default=500)
    p.add_argument("--grid-forward", type=int, default=250)
    p.add_argument("--grid-risk-cap", type=float, default=0.04)
    p.add_argument("--grid-base-risk", type=float, default=0.01)
    p.add_argument("--grid-cash-per-trade", type=float, default=0.20)
    p.add_argument("--grid-max-concurrent-trades", type=int, default=4)
    p.add_argument("--grid-max-concurrent-crypto-trades", type=int, default=2)
    p.add_argument(
        "--portfolio-exclude",
        default=os.environ.get("VSE_GATE_PORTFOLIO_EXCLUDE", ""),
        help=(
            "Epic list excluded only from portfolio validation; individual gate "
            "metrics are still evaluated (comma or '|' separated)."
        ),
    )
    p.add_argument(
        "--max-skipped-entries",
        type=int,
        default=200,
        help="Reject combos or the final gate when skipped_entries exceed this value.",
    )
    p.add_argument(
        "--portfolio-mc-p95-max-dd",
        type=float,
        default=10.0,
        help="Reject combos or the final gate when portfolio Monte Carlo P95 max drawdown exceeds this percentage.",
    )
    p.add_argument(
        "--vse-entry-on-touch",
        action="store_true",
        help="Evaluate VSE using entry-on-touch timing (daily candles).",
    )
    p.add_argument(
        "--vse-entry-on-touch-hourly",
        action="store_true",
        help="Evaluate VSE by freezing each completed daily signal and confirming it on the next trading day with cached closed 1h candles (fails closed when missing).",
    )
    p.add_argument("--debug", action="store_true")
    return p.parse_args()


def _load_existing_gate(path: str, strat_nm: str) -> Dict[str, Any]:
    if not path:
        return {}
    try:
        path = data_file(path)
        if not os.path.exists(path) or os.path.getsize(path) <= 0:
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return {}
    if not isinstance(data, dict):
        return {}
    strat_key = (strat_nm or "").strip().lower()
    if "strategy" in data:
        s = str(data.get("strategy") or "").strip().lower()
        if strat_key and s and s != strat_key:
            return {}
        return data
    if strat_key and strat_key in data and isinstance(data[strat_key], dict):
        return data[strat_key]
    return data


def _argv_has_flag(flag: str) -> bool:
    for arg in sys.argv[1:]:
        if arg == flag or arg.startswith(flag + "="):
            return True
    return False


def _parse_float_list(spec: str) -> List[float]:
    out: List[float] = []
    for part in (spec or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(float(part))
        except Exception:
            continue
    return out


def _portfolio_mc_p95_max_dd(
    mc_summary: Optional[Mapping[str, Any]],
) -> Optional[float]:
    if not isinstance(mc_summary, Mapping):
        return None
    try:
        value = float(mc_summary.get("mc_p95_max_dd_pct"))
    except Exception:
        return None
    return value if math.isfinite(value) else None


def _parse_window_sets(spec: str) -> List[List[int]]:
    out: List[List[int]] = []
    for chunk in (spec or "").split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        vals: List[int] = []
        for part in chunk.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                vals.append(int(part))
            except Exception:
                continue
        if vals:
            out.append(vals)
    return out


def _run_portfolio_compare(gate_path: str, args: argparse.Namespace) -> Dict[str, Any]:
    universe = str(args.universe or "")
    if universe and not re.fullmatch(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.,| +:-]{0,4095}", universe
    ):
        raise ValueError("Invalid portfolio universe")
    cmd = [
        sys.executable,
        os.path.join(REPO_ROOT, "tools", "portfolio_compare.py"),
        "--back",
        str(int(args.grid_back)),
        "--forward",
        str(int(args.grid_forward)),
        "--risk-cap",
        str(float(args.grid_risk_cap)),
        "--base-risk",
        str(float(args.grid_base_risk)),
        "--only-vse",
        "--cash-mode",
        "--cash-per-trade",
        str(float(args.grid_cash_per_trade)),
        "--max-concurrent-trades",
        str(int(args.grid_max_concurrent_trades)),
        "--max-concurrent-crypto-trades",
        str(int(args.grid_max_concurrent_crypto_trades)),
        "--universe=" + universe,
        "--instrument-gate=" + data_file(gate_path),
        "--emit-series",
    ]
    if bool(getattr(args, "vse_entry_on_touch_hourly", False)):
        cmd.append("--vse-entry-on-touch-hourly")
    elif bool(getattr(args, "vse_entry_on_touch", False)):
        cmd.append("--vse-entry-on-touch")
    if bool(getattr(args, "vse_entry_on_touch_hourly", False)):
        cmd.append("--cached-intraday-only")
    out = subprocess.check_output(cmd, text=True)
    try:
        return json.loads(out)
    except Exception:
        return {}


def _build_gate_payload(
    strategy_name: str,
    instrument_keys: List[str],
    enabled_lookup: set[str],
) -> Dict[str, Any]:
    return {
        "strategy": strategy_name.strip().lower(),
        "instruments": {
            str(ep).upper(): {"enabled": (str(ep).upper() in enabled_lookup)}
            for ep in instrument_keys
        },
    }


def _parse_epic_exclusions(spec: Any) -> set[str]:
    return {
        part.strip().upper()
        for part in str(spec or "").replace("|", ",").split(",")
        if part.strip()
    }


def _evaluate_gate_portfolio(
    strategy_name: str,
    instrument_keys: List[str],
    enabled_lookup: set[str],
    args: argparse.Namespace,
) -> Dict[str, Any]:
    excluded = _parse_epic_exclusions(getattr(args, "portfolio_exclude", ""))
    scoped_instruments = [str(ep).upper() for ep in instrument_keys]
    scoped_enabled = {
        str(ep).upper() for ep in enabled_lookup if str(ep).upper() not in excluded
    }
    # Keep excluded instruments in the temporary gate as explicitly disabled;
    # portfolio_compare intentionally treats a missing gate entry as fail-open.
    payload = _build_gate_payload(strategy_name, scoped_instruments, scoped_enabled)
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8") as f:
        json.dump(payload, f)
        f.flush()
        result = _run_portfolio_compare(f.name, args)
    if isinstance(result, dict):
        config = result.setdefault("config", {})
        if isinstance(config, dict):
            config["portfolio_excluded_epics"] = sorted(excluded)
    return result


def main() -> None:
    args = parse_args()
    existing_settings: Dict[str, Any] = {}
    if args.merge_existing and not args.grid_search:
        existing_settings = _load_existing_gate(args.output, args.strategy)
        if existing_settings:
            if not _argv_has_flag("--windows"):
                ex_windows = existing_settings.get("windows")
                if isinstance(ex_windows, list) and ex_windows:
                    args.windows = ",".join(
                        str(int(w)) for w in ex_windows if isinstance(w, (int, float))
                    )
            if not _argv_has_flag("--min-sharpe"):
                try:
                    args.min_sharpe = float(
                        existing_settings.get("min_sharpe", args.min_sharpe)
                    )
                except Exception:
                    pass
            if not _argv_has_flag("--min-ann"):
                try:
                    args.min_ann = float(
                        existing_settings.get("min_ann_return", args.min_ann)
                    )
                except Exception:
                    pass
            if not _argv_has_flag("--mode"):
                mode = str(existing_settings.get("mode") or "").strip().lower()
                if mode in ("any", "all"):
                    args.mode = mode
    # Enforce minimum Sharpe threshold in code (avoid legacy gate settings < 1.0)
    try:
        if float(args.min_sharpe) < 1.0:
            args.min_sharpe = 1.0
    except Exception:
        args.min_sharpe = 1.0
    windows = []
    for part in (args.windows or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            windows.append(int(part))
        except Exception:
            continue
    if not windows:
        windows = [180, 360]
    grid_windows_sets = (
        _parse_window_sets(args.grid_windows) if args.grid_search else []
    )
    if args.grid_search and not grid_windows_sets:
        grid_windows_sets = [windows]
    metric_windows = sorted({w for ws in (grid_windows_sets or [windows]) for w in ws})

    universe_terms = _parse_universe_terms(args.universe)
    rows = _load_best_rows(args.best_path, universe_terms, args.strategy)
    if not rows:
        print("[INFO] No instruments found to evaluate.")
        return

    reg = get_registry(debug=args.debug)
    strat_nm = args.strategy
    if strat_nm not in reg:
        print(f"[ERR] Strategy not found: {strat_nm}")
        return
    warmup = _required_history_for_strategy(strat_nm)
    metrics_by_epic: Dict[str, Dict[str, Any]] = {}
    refreshed_epics: set[str] = set()
    required_daily_bars = _required_daily_bars_for_gate(metric_windows, warmup)

    for row in rows:
        epic = row.get("epic") or row.get("instrument_epic")
        symbol = row.get("symbol") or row.get("instrument_symbol")
        name = row.get("instrument_name") or row.get("name")
        if not epic:
            continue
        epic_key = str(epic).upper()
        use_touch_hourly = bool(getattr(args, "vse_entry_on_touch_hourly", False))
        use_touch_daily = bool(getattr(args, "vse_entry_on_touch", False))
        fetch_daily_bars = _required_daily_fetch_bars_for_gate(
            epic, symbol, required_daily_bars
        )
        if epic_key not in refreshed_epics:
            _refresh_candles(epic, daily_max=fetch_daily_bars)
            refreshed_epics.add(epic_key)
        df = _load_candles_cache(epic, "DAY")
        if df is None or df.empty:
            metrics_by_epic[epic_key] = {
                "symbol": symbol,
                "name": name,
                "metrics": {},
                "recent_overlay": {},
                "recent_gate": {
                    "applied": True,
                    "passed": False,
                    "reason": "daily_cache_missing",
                },
                "recent_gate_passed": False,
                "gate_error": {
                    "reason": "daily_cache_missing",
                    "required_daily_bars": int(required_daily_bars),
                    "available_daily_bars": 0,
                },
            }
            continue
        # Align weekend handling with live behavior
        if not _is_crypto(epic, symbol) and isinstance(df.index, pd.DatetimeIndex):
            try:
                df = df.loc[df.index.weekday < 5].copy()
            except Exception:
                pass
        if use_touch_hourly:
            aligned_df, dropped_daily_bars, last_hourly_day = (
                _align_daily_df_to_touch_hourly_coverage(epic, df)
            )
            if dropped_daily_bars > 0:
                df = aligned_df
                if args.debug:
                    last_day_txt = (
                        last_hourly_day.date().isoformat()
                        if isinstance(last_hourly_day, pd.Timestamp)
                        else "unknown"
                    )
                    print(
                        f"[DBG] {epic}: trimmed {dropped_daily_bars} trailing daily bar(s) "
                        f"beyond hourly coverage ending {last_day_txt}"
                    )
        if len(df) < required_daily_bars:
            metrics_by_epic[epic_key] = {
                "symbol": symbol,
                "name": name,
                "metrics": {},
                "recent_overlay": {},
                "recent_gate": {
                    "applied": True,
                    "passed": False,
                    "reason": "insufficient_daily_history",
                },
                "recent_gate_passed": False,
                "gate_error": {
                    "reason": "insufficient_daily_history",
                    "required_daily_bars": int(required_daily_bars),
                    "available_daily_bars": int(len(df)),
                },
            }
            continue

        _clear_vse_caches()
        base_kwargs: Dict[str, Any] = {}
        try:
            overrides = _strategy_param_overrides(strat_nm, epic=epic, symbol=symbol)
            if isinstance(overrides, dict):
                base_kwargs.update(overrides)
        except Exception:
            pass
        base_kwargs = apply_vse_filter_defaults(base_kwargs, strip_unused=True)
        touch_hourly_source = None
        if use_touch_hourly:
            required_touch_candles = min(len(df), required_daily_bars)
            touch_day_df = df.tail(int(required_touch_candles)).copy()
            touch_hourly_source = load_vse_touch_confirm_hourly_runtime(
                epic, day_df=touch_day_df
            )
            if touch_hourly_source is None:
                aligned_df, dropped_daily_bars, last_hourly_day = (
                    _align_daily_df_to_touch_hourly_coverage(epic, df)
                )
                if dropped_daily_bars > 0:
                    df = aligned_df
                    required_touch_candles = min(len(df), required_daily_bars)
                    touch_day_df = df.tail(int(required_touch_candles)).copy()
                    touch_hourly_source = load_vse_touch_confirm_hourly_runtime(
                        epic, day_df=touch_day_df
                    )
                hourly_days = _hourly_backfill_days_for_daily_window(
                    epic, symbol, int(required_touch_candles)
                )
                if touch_hourly_source is None:
                    _refresh_candles(
                        epic,
                        daily_max=fetch_daily_bars,
                        include_hourly=True,
                        hourly_days=hourly_days,
                    )
                    aligned_df, dropped_daily_bars, last_hourly_day = (
                        _align_daily_df_to_touch_hourly_coverage(epic, df)
                    )
                    if dropped_daily_bars > 0:
                        df = aligned_df
                        if args.debug:
                            last_day_txt = (
                                last_hourly_day.date().isoformat()
                                if isinstance(last_hourly_day, pd.Timestamp)
                                else "unknown"
                            )
                            print(
                                f"[DBG] {epic}: trimmed {dropped_daily_bars} trailing daily bar(s) "
                                f"after hourly refresh; hourly coverage ends {last_day_txt}"
                            )
                    required_touch_candles = min(len(df), required_daily_bars)
                    touch_day_df = df.tail(int(required_touch_candles)).copy()
                    touch_hourly_source = load_vse_touch_confirm_hourly_runtime(
                        epic, day_df=touch_day_df
                    )
            if touch_hourly_source is not None:
                base_kwargs = apply_vse_touch_confirm_hourly_runtime(
                    base_kwargs, touch_hourly_source
                )
            else:
                metrics_by_epic[epic_key] = {
                    "symbol": symbol,
                    "name": name,
                    "metrics": {},
                    "recent_overlay": {},
                    "recent_gate": {
                        "applied": True,
                        "passed": False,
                        "reason": "hourly_touch_confirm_missing",
                    },
                    "recent_gate_passed": False,
                    "gate_error": {
                        "reason": "hourly_touch_confirm_missing",
                        "required_daily_bars": int(required_daily_bars),
                        "hourly_days_attempted": int(hourly_days),
                    },
                }
                if args.debug:
                    print(f"[DBG] {epic}: hourly cache missing; failing gate closed")
                continue
        elif use_touch_daily:
            base_kwargs["entry_on_touch"] = True
            base_kwargs.pop("entry_touch_confirm_resolution", None)
            base_kwargs.pop("intraday_df", None)
            base_kwargs.pop("intraday_runtime", None)
        base_kwargs["risk_pct"] = 0.01
        base_kwargs["require_positive_for_exits"] = True
        base_kwargs["skip_weekends"] = not _is_crypto(epic, symbol)
        base_kwargs["epic"] = epic
        base_kwargs["symbol"] = symbol
        saved_acceptance = get_model_acceptance_record(epic_key, base_kwargs)
        saved_search = (
            saved_acceptance.get("search")
            if isinstance(saved_acceptance, dict)
            else None
        )
        saved_has_exact_search = bool(
            isinstance(saved_acceptance, dict)
            and not bool(saved_acceptance.get("proxy_mode"))
            and isinstance(saved_search, dict)
            and saved_search.get("effective_trials") is not None
        )

        entry = reg[strat_nm]
        try:
            runner = entry(**base_kwargs)
        except TypeError:
            runner = entry

        metrics_by_window: Dict[str, Any] = {}
        for w in metric_windows:
            met = _window_metrics(
                runner,
                df,
                w,
                warmup,
                base_kwargs,
                touch_hourly_source=touch_hourly_source,
                is_vse=strat_nm == "Volume Second Entry",
            )
            if met is not None:
                metrics_by_window[str(w)] = met

        def _eval_recent_window(label: str, wdf: pd.DataFrame) -> Dict[str, Any]:
            recent_window_bars = int(len(wdf))
            if recent_window_bars <= 0:
                return {}
            # Recent windows still need indicator warmup; reuse the full cached
            # history and let start_date cut trading stats back to the recent span.
            available_warmup = max(0, int(len(df)) - recent_window_bars)
            recent_warmup = min(int(warmup), int(available_warmup))
            met = _window_metrics(
                runner,
                df,
                recent_window_bars,
                recent_warmup,
                base_kwargs,
                touch_hourly_source=touch_hourly_source,
                is_vse=strat_nm == "Volume Second Entry",
            )
            return dict(met or {})

        recent_summary = build_recent_overlay_summary(df, epic, _eval_recent_window)
        recent_gate_passed, recent_gate_info = recent_overlay_gate_decision(
            recent_summary, epic
        )
        if saved_has_exact_search:
            # Use the exact optimizer acceptance record as the source of truth.
            # Recomputing here on the gate window can incorrectly downgrade a
            # model that already passed optimizer acceptance on its own split.
            stat_profile = dict(saved_acceptance)
        else:
            stat_profile = {
                "stats_policy_version": STATS_POLICY_VERSION,
                "acceptance_class": acceptance_class(epic_key),
                "days_window": None,
                "passed": False,
                "reasons": ["missing_exact_optimizer_acceptance"],
                "train": {},
                "holdout": {},
                "search": {
                    "effective_trials": None,
                    "family_count": 0,
                    "pbo": None,
                    "pbo_combos": 0,
                    "pbo_enforced": False,
                },
                "mc": {},
                "simplicity_score": 0.0,
                "proxy_mode": False,
            }
        gate_decision = _gate_decision(
            metrics_by_window,
            windows,
            float(args.min_sharpe),
            float(args.min_ann),
            args.mode,
            epic=epic,
            recent_summary=recent_summary,
            stat_profile=stat_profile,
            gate_error=None,
        )

        metrics_by_epic[str(epic).upper()] = {
            "symbol": symbol,
            "name": name,
            "metrics": metrics_by_window,
            "recent_overlay": recent_summary,
            "recent_gate": recent_gate_info,
            "recent_gate_passed": bool(recent_gate_passed),
            "statistical_acceptance": dict(stat_profile),
            "statistical_acceptance_source": (
                "optimizer_record"
                if saved_has_exact_search
                else "missing_optimizer_record"
            ),
            "gate_decision": gate_decision,
        }

    if not metrics_by_epic:
        print("[INFO] No instruments with sufficient history.")
        return

    best_combo = {
        "windows": windows,
        "min_sharpe": float(args.min_sharpe),
        "min_ann_return": float(args.min_ann),
        "mode": args.mode,
    }
    grid_summary: Optional[Dict[str, Any]] = None

    if args.grid_search:
        min_sharpes = [v for v in _parse_float_list(args.grid_min_sharpe) if v >= 1.0]
        if not min_sharpes:
            min_sharpes = [1.0, 1.25, 1.5, 1.75, 2.0]
        min_anns = _parse_float_list(args.grid_min_ann)
        modes = [
            m.strip().lower() for m in (args.grid_modes or "").split(",") if m.strip()
        ]
        if not modes:
            modes = ["any", "all"]
        if not grid_windows_sets:
            grid_windows_sets = [windows]

        auto_raised = False
        auto_raise_iters = 0
        best = None
        best_candidates: list[Dict[str, Any]] = []
        combo_by_set: Dict[tuple[str, ...], List[Dict[str, Any]]] = {}
        while True:
            best_candidates.clear()
            combo_by_set.clear()
            # De-dup by enabled set to avoid repeated portfolio runs.
            for min_sharpe, min_ann, win_set, mode in product(
                min_sharpes, min_anns, grid_windows_sets, modes
            ):
                enabled: List[str] = []
                for ep, info in metrics_by_epic.items():
                    metrics = info.get("metrics", {}) if isinstance(info, dict) else {}
                    recent_summary = (
                        info.get("recent_overlay") if isinstance(info, dict) else None
                    )
                    stat_profile = (
                        info.get("statistical_acceptance")
                        if isinstance(info, dict)
                        else None
                    )
                    gate_error = (
                        info.get("gate_error") if isinstance(info, dict) else None
                    )
                    decision = _gate_decision(
                        metrics,
                        win_set,
                        float(min_sharpe),
                        float(min_ann),
                        mode,
                        epic=ep,
                        recent_summary=(
                            recent_summary if isinstance(recent_summary, dict) else None
                        ),
                        stat_profile=(
                            stat_profile if isinstance(stat_profile, dict) else None
                        ),
                        gate_error=gate_error if isinstance(gate_error, dict) else None,
                    )
                    if decision.get("passed"):
                        enabled.append(ep)
                enabled_set = tuple(sorted(enabled))
                if not enabled_set:
                    continue
                combo_by_set.setdefault(enabled_set, []).append(
                    {
                        "windows": list(win_set),
                        "min_sharpe": float(min_sharpe),
                        "min_ann_return": float(min_ann),
                        "mode": mode,
                    }
                )

            best = None
            for enabled_set, combos in combo_by_set.items():
                enabled_lookup = {str(ep).upper() for ep in enabled_set}
                res = _evaluate_gate_portfolio(
                    strat_nm,
                    [str(ep).upper() for ep in metrics_by_epic.keys()],
                    enabled_lookup,
                    args,
                )
                cash = res.get("take_all_cash_skip") or {}
                skipped_entries = int(cash.get("skipped_entries", 0) or 0)
                if (
                    args.max_skipped_entries is not None
                    and skipped_entries > args.max_skipped_entries
                ):
                    continue
                sharpe = float(cash.get("sharpe", 0.0) or 0.0)
                ann = float(cash.get("ann_return_pct", 0.0) or 0.0)
                total = float(cash.get("total_return_pct", 0.0) or 0.0)
                mc_summary = monte_carlo_daily_return_summary(
                    cash.get("daily_returns"),
                    index=cash.get("daily_return_index"),
                )
                mc_p95_dd_val = _portfolio_mc_p95_max_dd(mc_summary)
                if args.portfolio_mc_p95_max_dd is not None:
                    if mc_p95_dd_val is None:
                        continue
                    if mc_p95_dd_val > float(args.portfolio_mc_p95_max_dd):
                        continue
                mc_p05_total = float(
                    mc_summary.get("mc_p05_total_return_pct", 0.0) or 0.0
                )
                mc_p95_dd = float(mc_p95_dd_val or 0.0)
                n_inst = int((res.get("config") or {}).get("n_instruments", 0) or 0)
                combo_policy = score_gate_combo(
                    {
                        "sharpe": sharpe,
                        "ann_return_pct": ann,
                        "total_return_pct": total,
                    },
                    mc_summary=mc_summary,
                    skipped_entries=skipped_entries,
                    skipped_cap=args.max_skipped_entries,
                )
                candidate = {
                    "policy_score": float(combo_policy.get("score") or 0.0),
                    "policy_version": combo_policy.get("policy_version"),
                    "policy_components": dict(combo_policy.get("components") or {}),
                    "sharpe": sharpe,
                    "ann": ann,
                    "total": total,
                    "n_instruments": n_inst,
                    "skipped_entries": skipped_entries,
                    "mc_p05_total_return_pct": mc_p05_total,
                    "mc_p95_max_dd_pct": mc_p95_dd,
                    "enabled_epics": list(enabled_set),
                    "combo": combos[0],
                    "combo_count": len(combos),
                }
                best_candidates.append(candidate)
                if (
                    best is None
                    or candidate["policy_score"]
                    > best.get("policy_score", float("-inf"))
                    or (
                        candidate["policy_score"]
                        == best.get("policy_score", float("-inf"))
                        and sharpe > best["sharpe"]
                    )
                    or (
                        candidate["policy_score"]
                        == best.get("policy_score", float("-inf"))
                        and sharpe == best["sharpe"]
                        and ann > best["ann"]
                    )
                ):
                    best = candidate

            if best is not None:
                break
            if (
                args.max_skipped_entries is None
                and args.portfolio_mc_p95_max_dd is None
            ):
                break
            if not combo_by_set:
                break
            # Auto-raise thresholds until a combo meets the portfolio safety caps.
            auto_raised = True
            auto_raise_iters += 1
            if auto_raise_iters > 20:
                break
            max_sharpe = max(min_sharpes) if min_sharpes else 1.0
            max_ann = max(min_anns) if min_anns else 0.0
            min_sharpes.append(round(max_sharpe + 0.25, 4))
            min_anns.append(round(max_ann + 2.5, 4))
            min_sharpes = sorted(set(min_sharpes))
            min_anns = sorted(set(min_anns))

        if best:
            best_candidates.sort(
                key=lambda item: (
                    float(item.get("policy_score", 0.0)),
                    float(item.get("sharpe", 0.0)),
                    float(item.get("ann", 0.0)),
                    float(item.get("total", 0.0)),
                ),
                reverse=True,
            )
            best_combo = best["combo"]
            grid_summary = {
                "grid_min_sharpe": min_sharpes,
                "grid_min_ann": min_anns,
                "grid_max_skipped_entries": args.max_skipped_entries,
                "grid_portfolio_mc_p95_max_dd": args.portfolio_mc_p95_max_dd,
                "grid_windows": grid_windows_sets,
                "grid_modes": modes,
                "auto_raised": auto_raised,
                "auto_raise_iters": auto_raise_iters,
                "best": best,
                "candidates": best_candidates[:3],
            }

    # Build final output gate using best_combo
    output: Dict[str, Any] = {
        "strategy": strat_nm.strip().lower(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "windows": best_combo["windows"],
        "min_sharpe": float(best_combo["min_sharpe"]),
        "min_ann_return": float(best_combo["min_ann_return"]),
        "mode": best_combo["mode"],
        "grid_search": grid_summary,
        "portfolio_excluded_epics": sorted(
            _parse_epic_exclusions(args.portfolio_exclude)
        ),
        "portfolio_cash_per_trade_pct": round(
            100.0 * float(args.grid_cash_per_trade), 2
        ),
        "portfolio_max_concurrent_trades": int(args.grid_max_concurrent_trades),
        "portfolio_max_concurrent_crypto_trades": int(
            args.grid_max_concurrent_crypto_trades
        ),
        "instruments": {},
    }

    for ep, info in metrics_by_epic.items():
        metrics_by_window = info.get("metrics", {}) if isinstance(info, dict) else {}
        recent_summary = info.get("recent_overlay") if isinstance(info, dict) else None
        recent_gate_info = info.get("recent_gate") if isinstance(info, dict) else None
        stat_profile = (
            info.get("statistical_acceptance") if isinstance(info, dict) else None
        )
        gate_error = info.get("gate_error") if isinstance(info, dict) else None
        gate_decision = _gate_decision(
            metrics_by_window,
            best_combo["windows"],
            float(best_combo["min_sharpe"]),
            float(best_combo["min_ann_return"]),
            best_combo["mode"],
            epic=ep,
            recent_summary=recent_summary if isinstance(recent_summary, dict) else None,
            stat_profile=stat_profile if isinstance(stat_profile, dict) else None,
            gate_error=gate_error if isinstance(gate_error, dict) else None,
        )
        enabled = bool(gate_decision.get("passed"))
        output["instruments"][str(ep).upper()] = {
            "enabled": bool(enabled),
            "symbol": info.get("symbol"),
            "name": info.get("name"),
            "metrics": metrics_by_window,
            "recent_overlay": (
                recent_summary if isinstance(recent_summary, dict) else {}
            ),
            "recent_gate": (
                recent_gate_info if isinstance(recent_gate_info, dict) else {}
            ),
            "statistical_acceptance": (
                stat_profile if isinstance(stat_profile, dict) else {}
            ),
            "statistical_acceptance_source": info.get("statistical_acceptance_source"),
            "model_accepted": bool(
                ((stat_profile or {}) if isinstance(stat_profile, dict) else {}).get(
                    "passed"
                )
            ),
            "gate_decision": gate_decision,
            "gate_error": (
                info.get("gate_error")
                if isinstance(info.get("gate_error"), dict)
                else {}
            ),
        }
        if args.debug:
            print(
                f"{ep}: enabled={enabled} decision={gate_decision.get('reasons')} metrics={metrics_by_window}"
            )

    if args.merge_existing:
        existing = _load_existing_gate(args.output, strat_nm)
        existing_instruments = {}
        if isinstance(existing, dict):
            maybe_instruments = existing.get("instruments")
            if isinstance(maybe_instruments, dict):
                existing_instruments = maybe_instruments
            elif existing and "strategy" not in existing:
                existing_instruments = existing
        for ep, entry in (existing_instruments or {}).items():
            ep_key = str(ep).upper()
            if ep_key not in output["instruments"]:
                output["instruments"][ep_key] = entry
        if output.get("grid_search") is None and isinstance(existing, dict):
            old_grid = existing.get("grid_search")
            if old_grid is not None:
                output["grid_search"] = old_grid

    output["enabled_epics"] = sorted(
        ep
        for ep, info in output["instruments"].items()
        if isinstance(info, dict) and bool(info.get("enabled"))
    )
    output["enabled_count"] = int(len(output["enabled_epics"]))
    portfolio_validation: Optional[Dict[str, Any]] = None
    if (
        args.max_skipped_entries is not None or args.portfolio_mc_p95_max_dd is not None
    ) and output["enabled_epics"]:
        res = _evaluate_gate_portfolio(
            strat_nm,
            [str(ep).upper() for ep in output["instruments"].keys()],
            set(output["enabled_epics"]),
            args,
        )
        cash = res.get("take_all_cash_skip") or {}
        portfolio_validation = {
            "skipped_entries": int(cash.get("skipped_entries", 0) or 0),
            "skipped_total_capacity": int(cash.get("skipped_total_capacity", 0) or 0),
            "skipped_crypto_capacity": int(cash.get("skipped_crypto_capacity", 0) or 0),
            "cash_per_trade_pct": float(cash.get("cash_per_trade_pct", 0.0) or 0.0),
            "max_concurrent_limit": int(cash.get("max_concurrent_limit", 0) or 0),
            "max_concurrent_crypto_limit": int(
                cash.get("max_concurrent_crypto_limit", 0) or 0
            ),
            "max_concurrent": int(cash.get("max_concurrent", 0) or 0),
            "max_concurrent_crypto": int(cash.get("max_concurrent_crypto", 0) or 0),
            "sharpe": float(cash.get("sharpe", 0.0) or 0.0),
            "ann_return_pct": float(cash.get("ann_return_pct", 0.0) or 0.0),
            "total_return_pct": float(cash.get("total_return_pct", 0.0) or 0.0),
        }
        mc_summary = monte_carlo_daily_return_summary(
            cash.get("daily_returns"),
            index=cash.get("daily_return_index"),
        )
        if mc_summary:
            portfolio_validation["monte_carlo"] = mc_summary
        if args.portfolio_mc_p95_max_dd is not None:
            portfolio_validation["portfolio_mc_p95_max_dd_cap"] = float(
                args.portfolio_mc_p95_max_dd
            )
        output["portfolio_validation"] = portfolio_validation
        if args.max_skipped_entries is not None and portfolio_validation[
            "skipped_entries"
        ] > int(args.max_skipped_entries):
            raise SystemExit(
                "Skipped-entry cap exceeded for final gate: "
                f"{portfolio_validation['skipped_entries']} > {int(args.max_skipped_entries)}"
            )
        if args.portfolio_mc_p95_max_dd is not None:
            mc_p95_dd_val = _portfolio_mc_p95_max_dd(mc_summary)
            if mc_p95_dd_val is None:
                raise SystemExit(
                    "Portfolio MC drawdown cap requires monte carlo summary, but none was available"
                )
            if mc_p95_dd_val > float(args.portfolio_mc_p95_max_dd):
                raise SystemExit(
                    "Portfolio MC drawdown cap exceeded for final gate: "
                    f"{mc_p95_dd_val:.2f} > {float(args.portfolio_mc_p95_max_dd):.2f}"
                )

    out_path = data_file(args.output)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, sort_keys=False)
        f.write("\n")
    append_gate_history_record(
        repo_root=REPO_ROOT,
        record={
            "strategy": output.get("strategy"),
            "windows": list(output.get("windows") or []),
            "min_sharpe": output.get("min_sharpe"),
            "min_ann_return": output.get("min_ann_return"),
            "mode": output.get("mode"),
            "enabled_epics": list(output.get("enabled_epics") or []),
            "portfolio_validation": output.get("portfolio_validation"),
            "grid_search": output.get("grid_search"),
        },
    )
    print(f"Saved gate: {out_path}")


if __name__ == "__main__":
    main()
