#!/usr/bin/env python3
"""
Portfolio variants comparison over a forward window using cached candles and the
strategy registry:

- Take-all signals with total risk cap (e.g., 10%)
- Top-1 only (best instrument by back total return)
- Equal-weight across selected instruments
- Buy & Hold benchmark for the top instrument (by backtest ranking)
  and for every instrument in the filtered universe (via --universe)
 - Optional: No-resize-skip capacity model (risk-cap admissions without resizing)
 - Optional: Cash mode (reserve fixed cash per trade; reject if insufficient)

Assumptions and notes:
- Uses winners from data/best_strategies.json by default. If missing/empty,
  falls back to all instruments in data/manual_instruments.json with
  'Volume Second Entry'.
- Runs forward by replaying the last `back + forward` candles and starting
  trading at the first bar of the forward segment, mirroring backtest_all.py.
- For VSE, passes instrument-specific parameter overrides and uses
  `risk_pct=base_risk` with `collect_equity_metrics=True` to obtain a daily
  equity curve; daily returns are derived from it.
- “Active position” on a day is approximated as a non-zero daily return. The
  entry day often has 0 return; this slightly undercounts concurrency.
- Take-all risk cap: if M instruments are active on a day and each is run at
  `base_risk` (e.g., 1%), we scale that day’s summed returns by
  `min(1, risk_cap / (M * base_risk))`.

CLI example:
  python tools/portfolio_compare.py --back 300 --forward 150 --risk-cap 0.10 \
    --base-risk 0.01 --universe "cocoa|coffee|de40|us500" --no-resize-skip --debug
"""

from __future__ import annotations

import argparse
import json
import math
from typing import Any, Dict, List, Optional, Tuple, Set, Iterable

# Ensure repo root on sys.path for local imports
import os, sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from core.input_validation import data_file, portfolio_universe
from core.broker_url import broker_url
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd

from core.strategies import get_registry
from core.management.commands.setup_of_the_day import (
    build_instrument_universe,
    _load_candles_cache,
    _merge_with_cache,
    _save_candles_cache,
    _parse_prices_to_df,
    _required_history_for_strategy,
    _strategy_param_overrides,
    _load_instrument_gate,
    _is_crypto_epic,
)
from core.capital_auth import get_token_headers_with_retry, CAPITAL_BASE
from core.strategies.vse_deterministic_filters import apply_vse_filter_defaults
from decouple import config as _dc
import requests


def _dbg(msg: str, debug: bool):
    if debug:
        print(msg)


def _clear_vse_caches() -> None:
    """Avoid cross-instrument reuse of indicator caches in VSE."""
    try:
        from core.strategies import volume_second_entry as _vse
    except Exception:
        return
    for name in ("_WMA_CACHE", "_ADX_CACHE", "_ATR_CACHE", "_VOL_MA_CACHE"):
        cache = getattr(_vse, name, None)
        if isinstance(cache, dict):
            cache.clear()


def _ensure_impulse_block_params(kw: Dict[str, Any]) -> None:
    try:
        val = float(kw.get("impulse_atr_mult", 0.0) or 0.0)
        if not math.isfinite(val) or val <= 0.0:
            kw["impulse_atr_mult"] = 2.0
    except Exception:
        kw["impulse_atr_mult"] = 2.0
    try:
        tail = float(kw.get("impulse_tail_frac", 0.2) or 0.2)
        if (not math.isfinite(tail)) or tail <= 0.0 or tail >= 1.0:
            kw["impulse_tail_frac"] = 0.2
    except Exception:
        kw["impulse_tail_frac"] = 0.2
    try:
        cd = int(kw.get("impulse_cooldown_bars", 0) or 0)
        if cd <= 0:
            kw["impulse_cooldown_bars"] = 1
    except Exception:
        kw["impulse_cooldown_bars"] = 1


def _apply_signal_block_params(kw: Dict[str, Any]) -> None:
    kw.setdefault("signal_block_prev_bar_opposite", True)
    _ensure_impulse_block_params(kw)


def _build_slice(
    df: pd.DataFrame, back: int, fwd: int
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    total = back + (fwd if fwd > 0 else 0)
    if len(df) < total:
        return pd.DataFrame(), pd.DataFrame(), df.copy()
    tail = df.iloc[-total:].copy()
    if fwd > 0:
        return tail.iloc[:back].copy(), tail.iloc[back:].copy(), tail
    else:
        return tail, pd.DataFrame(), tail


def _daily_returns_from_equity(index: List[Any], equity: List[float]) -> pd.Series:
    if not index or not equity or len(index) != len(equity):
        return pd.Series(dtype=float)
    try:
        idx = pd.DatetimeIndex([pd.Timestamp(x) for x in index], name="date")
    except Exception:
        idx = pd.Index(range(len(index)), name="k")
    eq = pd.Series([float(v) for v in equity], index=idx, dtype=float)
    if len(eq) < 2:
        return pd.Series(dtype=float)
    rets = eq.pct_change().fillna(0.0)
    return rets


def _metrics_from_returns(rets: pd.Series) -> dict:
    """Compute metrics using calendar-time annualization.

    - Annual return: based on elapsed years between first and last index date.
      ann = growth ** (1/years) - 1, where years = (last - first)/365.25.
      If the index is not datetime-like or years <= 0, fall back to using
      trading-day approximation with 252.
    - Sharpe: scale by sqrt(periods_per_year), where periods_per_year is
      len(rets)/years when years > 0, otherwise 252.
    """
    rets = rets.dropna().astype(float)
    if rets.empty:
        return {"ann_return": 0.0, "sharpe": 0.0, "max_dd": 0.0, "total_return": 0.0}

    # Ensure chronological order
    try:
        rets = rets.sort_index()
    except Exception:
        pass

    # Moments
    mu = float(rets.mean())
    sd = float(rets.std(ddof=1)) if len(rets) > 1 else float(rets.std())

    # Geometric growth
    growth = float((1.0 + rets).prod())

    # Calendar-time elapsed years
    years = None
    if isinstance(rets.index, pd.DatetimeIndex) and len(rets.index) >= 2:
        dt0 = pd.Timestamp(rets.index[0])
        dt1 = pd.Timestamp(rets.index[-1])
        days = (dt1 - dt0).days
        years = float(days) / 365.25 if days > 0 else 0.0

    # Annualization factors
    if years and years > 0:
        ann = growth ** (1.0 / years) - 1.0
        periods_per_year = float(len(rets)) / years
    else:
        # Fallback to trading-day approximation
        ann = growth ** (252.0 / max(len(rets), 1)) - 1.0
        periods_per_year = 252.0

    sharpe = (
        (mu / sd) * np.sqrt(periods_per_year)
        if sd and np.isfinite(sd) and sd > 0
        else 0.0
    )

    # Max drawdown
    eq = (1.0 + rets).cumprod()
    peak = eq.cummax()
    dd = (eq / peak - 1.0).min() if len(eq) else 0.0

    return {
        "total_return": growth - 1.0,
        "ann_return": float(ann),
        "sharpe": float(sharpe),
        "max_dd": float(abs(dd)),
        "max_day": float(rets.max() if len(rets) else 0.0),
        "min_day": float(rets.min() if len(rets) else 0.0),
    }


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Compare portfolio variants on forward window."
    )
    p.add_argument("--winners", default="data/best_strategies.json")
    p.add_argument("--back", type=int, default=300)
    p.add_argument("--forward", type=int, default=100)
    p.add_argument(
        "--risk-cap",
        type=float,
        default=0.10,
        help="Total risk cap per day (e.g., 0.10 equals 10 percent).",
    )
    p.add_argument(
        "--base-risk",
        type=float,
        default=0.01,
        help="Base per-trade risk used in strategy runs (e.g., 0.01 equals 1 percent).",
    )
    source = p.add_mutually_exclusive_group()
    source.add_argument(
        "--universe-stdin",
        action="store_true",
        help="Read the filter from standard input.",
    )
    source.add_argument(
        "--universe",
        type=str,
        default="",
        help="Filter by symbol/name/epic (comma or '|' separated).",
    )
    p.add_argument(
        "--instrument-gate",
        type=str,
        default=None,
        help="Optional instrument gate JSON file (filters instruments).",
    )
    p.add_argument(
        "--use-instrument-gate",
        action="store_true",
        help="Use default instrument gate file (data/instrument_gate.json).",
    )
    p.add_argument(
        "--only-vse",
        action="store_true",
        help="Restrict to Volume Second Entry winners only.",
    )
    p.add_argument(
        "--no-resize-skip",
        action="store_true",
        help="Do not resize existing trades; if adding a new trade exceeds the risk cap, skip it until it becomes inactive again.",
    )
    p.add_argument(
        "--cash-mode",
        action="store_true",
        help="Reserve fixed cash per trade; reject new trades if free cash is insufficient (no resizing).",
    )
    p.add_argument(
        "--cash-per-trade",
        type=float,
        default=0.20,
        help="Cash reserved per trade as a fraction of capital (default: 0.20 = 20 percent).",
    )
    p.add_argument(
        "--max-concurrent-trades",
        type=int,
        default=4,
        help=(
            "Maximum simultaneous trades in cash mode (default: 4, matching "
            "production; 0 disables this additional cap)."
        ),
    )
    p.add_argument(
        "--max-concurrent-crypto-trades",
        type=int,
        default=2,
        help=(
            "Maximum simultaneous crypto trades in cash mode (default: 2, "
            "matching production; 0 disables this additional cap)."
        ),
    )
    p.add_argument(
        "--historical-strategies",
        action="store_true",
        help=(
            "Use the VSE parameter set that was active on each historical daily "
            "signal date instead of applying the current override to the full window."
        ),
    )
    p.add_argument(
        "--strategy-history",
        default="data/strategy_history.json",
        help="Parameter activation history used by --historical-strategies.",
    )
    p.add_argument(
        "--emit-series",
        action="store_true",
        help="Include daily return series for portfolio variants in the JSON output.",
    )
    p.add_argument(
        "--flat-weekends",
        action="store_true",
        help="Skip entries whose max-hold would carry a skip-weekend instrument past Friday.",
    )
    p.add_argument(
        "--gslo",
        action="store_true",
        help="Apply Capital.com minimum GSLO distances when available.",
    )
    p.add_argument(
        "--reset-blocked-signals",
        action="store_true",
        help="When capacity is full, treat new signals as resetting the running VSE trade (max-hold counter, entry volume, etc.).",
    )
    p.add_argument(
        "--signal-block",
        action="store_true",
        help="Apply setup-of-the-day blocks (prev-bar opposite, impulse block) for VSE.",
    )
    # Optional override: force a specific pullback retrace requirement for VSE across instruments
    p.add_argument(
        "--force-pullback-retrace",
        type=float,
        default=None,
        help="Override VSE entry_min_pullback_retrace_pct for all instruments (e.g., 0.0, 0.25, 0.382, 0.5).",
    )
    p.add_argument(
        "--vse-max-atr-pct",
        type=float,
        default=None,
        help="Override VSE max_atr_pct (0 disables).",
    )
    p.add_argument(
        "--vse-max-wma-dist-bps",
        type=float,
        default=None,
        help="Override VSE max_wma_dist_bps (0 disables).",
    )
    p.add_argument(
        "--htf-mode",
        choices=["off", "wma100", "wma200"],
        default=None,
        help="Optional override for VSE higher-timeframe filter mode.",
    )
    p.add_argument(
        "--vse-entry-volume-mode",
        choices=["none", "low_vs_avg", "high_vs_avg"],
        default=None,
        help="Override VSE entry_volume_filter_mode.",
    )
    p.add_argument(
        "--vse-entry-volume-multiplier",
        type=float,
        default=None,
        help="Override VSE entry_volume_multiplier.",
    )
    p.add_argument(
        "--vse-entry-volume-lookback",
        type=int,
        default=None,
        help="Override VSE entry_volume_lookback.",
    )
    p.add_argument(
        "--vse-stoch-side-direction-mode",
        choices=["neutral", "previous", "reversed"],
        default=None,
        help="Override VSE stoch_side_direction_mode.",
    )
    p.add_argument(
        "--vse-stoch-calc-style",
        choices=["current", "tv"],
        default=None,
        help="Override VSE stoch_side_calc_style.",
    )
    p.add_argument(
        "--vse-entry-on-touch",
        action="store_true",
        help="For VSE, enter when price touches the signal trigger intrabar instead of waiting for close.",
    )
    p.add_argument(
        "--vse-entry-on-touch-hourly",
        action="store_true",
        help="For VSE, freeze each completed daily signal and confirm it on the next trading day with closed 1h candles. Implies --vse-entry-on-touch.",
    )
    p.add_argument(
        "--cached-intraday-only",
        action="store_true",
        help="Do not authenticate to refresh intraday candles; use cached hourly/intraday data only.",
    )
    p.add_argument(
        "--vse-trailing-full-body-entry-color",
        action="store_true",
        help="Force VSE trailing_update_requires_full_body_and_entry_color=True for all instruments.",
    )
    p.add_argument(
        "--vse-force-exit-same-color-all",
        action="store_true",
        help="Force VSE to require exit candle color to match entry direction for all non-stop exits.",
    )
    p.add_argument(
        "--vse-entry-wick-bias",
        action="store_true",
        help=(
            "Require entry candle wick bias for VSE: long needs lower wick > upper wick; "
            "short needs upper wick > lower wick."
        ),
    )
    p.add_argument(
        "--vse-prev-bar-doji-max-body-frac",
        type=float,
        default=None,
        help=(
            "Optional VSE block: reject entries when the previous bar body/range is <= this fraction "
            "(e.g. 0.10 for <=10 percent)."
        ),
    )
    p.add_argument(
        "--vse-end-leg-exit",
        action="store_true",
        help=(
            "Enable VSE intraday end-leg confirmation on/after max-hold day. "
            "If enabled, daily max-hold exits require intraday confirmation."
        ),
    )
    p.add_argument(
        "--vse-end-leg-tf",
        choices=["MINUTE_15", "MINUTE_30", "HOUR", "HOUR_4"],
        default="HOUR",
        help="Intraday timeframe used for --vse-end-leg-exit confirmation (default: HOUR).",
    )
    p.add_argument(
        "--vse-end-leg-mode",
        choices=["color", "break", "break_touch"],
        default="color",
        help=(
            "End-leg confirmation mode for --vse-end-leg-exit: "
            "'color' exits on first opposite-color intraday bar; "
            "'break' waits for close break beyond that bar's extreme; "
            "'break_touch' exits when intraday high/low touches beyond that extreme."
        ),
    )
    p.add_argument(
        "--trim-forward-to-hourly",
        action="store_true",
        help="Trim the forward window to the last day covered by hourly cache across the universe.",
    )
    # Admission ordering for capacity-limited variant: default to 'live' (Sharpe-first)
    p.add_argument(
        "--admit-order",
        choices=["winners", "live"],
        default="live",
        help=(
            "Order for admitting new entries when capacity is full. "
            "'live' mirrors setup_of_the_day (Sharpe first, then win_rate, then ann_return, then end_capital). "
            "'winners' preserves the input order."
        ),
    )
    p.add_argument("--debug", action="store_true")
    args = p.parse_args()
    if args.universe_stdin:
        args.universe = portfolio_universe(sys.stdin.read(4097))
    return args


def _filter_instruments(rows: List[dict], universe: str) -> List[dict]:
    raw = (universe or "").strip()
    if not raw:
        return rows
    terms = [
        t.strip().lower()
        for chunk in raw.split("|")
        for t in chunk.split(",")
        if t.strip()
    ]

    def _match(r: dict) -> bool:
        sym = (r.get("symbol") or r.get("instrument_symbol") or "").lower()
        nm = (r.get("instrument_name") or r.get("name") or "").lower()
        ep = (r.get("epic") or r.get("instrument_epic") or "").lower()
        return any((tok in sym) or (tok in nm) or (tok in ep) for tok in terms)

    return [r for r in rows if _match(r)]


def _filter_by_instrument_gate(
    rows: List[dict], gate_path: Optional[str], debug: bool
) -> List[dict]:
    if not gate_path:
        return rows
    out: List[dict] = []
    gate_cache: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        strat_nm = r.get("strategy") or r.get("strategy_name")
        strat_key = (strat_nm or "").strip().lower()
        if strat_key not in gate_cache:
            gate_cache[strat_key] = (
                _load_instrument_gate(gate_path, strat_nm=strat_nm) or {}
            )
        gate = gate_cache.get(strat_key) or {}
        if not gate:
            out.append(r)
            continue
        epic = r.get("epic") or r.get("instrument_epic")
        if not epic:
            out.append(r)
            continue
        gate_entry = gate.get(str(epic).upper())
        if gate_entry is None:
            out.append(r)
            continue
        enabled = (
            bool(gate_entry.get("enabled", True))
            if isinstance(gate_entry, dict)
            else bool(gate_entry)
        )
        if enabled:
            out.append(r)
        elif debug:
            _dbg(f"[gate] skip {epic}", debug)
    return out


def _load_winners(path: str, only_vse: bool, universe: str, debug: bool) -> List[dict]:
    try:
        path = data_file(path)
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f)
        if not isinstance(rows, list):
            rows = []
    except Exception:
        rows = []
    if not rows:
        # fallback: all manual instruments, VSE
        instrs = build_instrument_universe("data/manual_instruments.json")
        rows = [
            {
                "instrument_name": it.get("name"),
                "instrument_symbol": it.get("symbol"),
                "instrument_epic": it.get("epic"),
                "symbol": it.get("symbol"),
                "epic": it.get("epic"),
                "strategy_name": "Volume Second Entry",
                "strategy": "Volume Second Entry",
                "total_return": 0.0,
            }
            for it in instrs
        ]
        _dbg(f"[INFO] Fallback to manual_instruments.json ({len(rows)})", debug)
    rows = _filter_instruments(rows, universe)
    if only_vse:
        out = []
        for r in rows:
            s = (r.get("strategy") or r.get("strategy_name") or "").strip().lower()
            if s.startswith("volume second entry"):
                out.append(r)
        rows = out
    return rows


def _run_forward_series(
    reg: dict,
    row: dict,
    back: int,
    fwd: int,
    base_risk: float,
    debug: bool,
    flat_weekends: bool = False,
    gslo_map: Optional[Dict[str, float]] = None,
    force_pullback_retrace: Optional[float] = None,
    vse_extra_params: Optional[Dict[str, Any]] = None,
    reset_blocked_signals: bool = False,
    signal_block: bool = False,
    intraday_headers: Optional[Dict[str, str]] = None,
    hourly_exact: bool = False,
    intraday_cache: Optional[Dict[str, pd.DataFrame]] = None,
    forward_end_dt: Optional[pd.Timestamp] = None,
    strategy_params_override: Optional[Dict[str, Any]] = None,
    strategy_start_date_override: Optional[pd.Timestamp] = None,
) -> Tuple[pd.Series, pd.Series, Dict[str, Any]]:
    """Return (daily_returns_series, active_mask_series) for the forward window.

    active_mask_series approximates trading days using non-zero returns.
    """
    epic = row.get("epic") or row.get("instrument_epic")
    sym = row.get("symbol") or row.get("instrument_symbol")
    name = row.get("instrument_name") or row.get("name") or sym or epic
    strat_nm = row.get("strategy") or row.get("strategy_name")
    if not (epic and strat_nm and strat_nm in reg):
        return pd.Series(dtype=float), pd.Series(dtype=bool), {}

    # Load cached candles only
    df = _load_candles_cache(epic, "DAY")
    if df is None or df.empty:
        _dbg(f"{name:<16} skip: no cached candles", debug)
        return pd.Series(dtype=float), pd.Series(dtype=bool), {}
    # Align with live: drop weekend stubs for non-crypto (DOGEUSD, ETHUSD treated as crypto)
    try:
        if epic not in {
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
        } and isinstance(df.index, pd.DatetimeIndex):
            df = df.loc[df.index.weekday < 5].copy()
    except Exception:
        pass

    # Ensure enough history for indicators + slice
    need = back + fwd
    try:
        need = max(need, _required_history_for_strategy(strat_nm))
    except Exception:
        pass
    if len(df) < need:
        _dbg(
            f"{name:<16} skip: insufficient candles (have={len(df)}, need>={need})",
            debug,
        )
        return pd.Series(dtype=float), pd.Series(dtype=bool), {}

    back_df, fwd_df, all_df = _build_slice(df, back, fwd)
    if forward_end_dt is not None and fwd_df is not None and not fwd_df.empty:
        try:
            fwd_df = fwd_df.loc[fwd_df.index <= forward_end_dt].copy()
        except Exception:
            pass
        if fwd_df is not None and not fwd_df.empty:
            all_df = pd.concat([back_df, fwd_df]).copy()
    if fwd <= 0 or fwd_df is None or fwd_df.empty:
        _dbg(f"{name:<16} skip: forward window empty", debug)
        return pd.Series(dtype=float), pd.Series(dtype=bool), {}

    per_vse_params: Dict[str, Any] = dict(vse_extra_params or {})
    use_touch = bool(per_vse_params.get("entry_on_touch"))
    use_end_leg_exit = bool(per_vse_params.get("end_leg_exit_on_max_hold_day"))
    end_leg_resolution = str(
        per_vse_params.get("end_leg_exit_resolution", "HOUR") or "HOUR"
    ).upper()
    hourly_df = None
    end_leg_df = None
    if hourly_exact and use_touch:
        if intraday_headers is None and debug:
            print(
                f"[DBG] {name:<16} note: no Capital headers, using cached hourly only."
            )
        start_dt, end_dt = _intraday_window_from_forward(fwd_df, resolution="HOUR")
        try:
            hourly_df = _ensure_hourly_candles(
                epic, start_dt, end_dt, intraday_headers, debug, cache=intraday_cache
            )
            if hourly_df is not None and not hourly_df.empty:
                hourly_df = hourly_df.loc[
                    (hourly_df.index >= start_dt) & (hourly_df.index <= end_dt)
                ].copy()
            else:
                _dbg(
                    f"{name:<16} warn: no hourly candles available for exact entry/stop.",
                    debug,
                )
        except Exception as e:
            _dbg(f"{name:<16} skip: hourly fetch failed ({e}).", debug)
            hourly_df = None
        if hourly_df is None:
            # Exact hourly mode must never silently change execution semantics.
            return (
                pd.Series(dtype=float),
                pd.Series(dtype=bool),
                {"error": "hourly_touch_confirm_missing"},
            )
    if use_end_leg_exit:
        start_dt, end_dt = _intraday_window_from_forward(
            fwd_df, resolution=end_leg_resolution
        )
        try:
            end_leg_df = _ensure_intraday_candles(
                epic,
                start_dt,
                end_dt,
                intraday_headers,
                resolution=end_leg_resolution,
                debug=debug,
                cache=intraday_cache,
            )
            if end_leg_df is not None and not end_leg_df.empty:
                end_leg_df = end_leg_df.loc[
                    (end_leg_df.index >= start_dt) & (end_leg_df.index <= end_dt)
                ].copy()
            else:
                _dbg(
                    f"{name:<16} warn: no {end_leg_resolution} candles for end-leg exit; using baseline max-hold exits.",
                    debug,
                )
                end_leg_df = None
        except Exception as e:
            _dbg(
                f"{name:<16} warn: end-leg intraday fetch failed ({e}); using baseline max-hold exits.",
                debug,
            )
            end_leg_df = None

    # Build kwargs
    kw: Dict[str, Any] = {}
    s = strat_nm.strip().lower()
    if s.startswith("volume second entry"):
        kw.update(
            {
                "risk_pct": float(base_risk),
                "collect_equity_metrics": True,
            }
        )
        if strategy_params_override is not None:
            kw.update(dict(strategy_params_override))
        else:
            try:
                ov = _strategy_param_overrides(strat_nm, epic=epic, symbol=sym)
                if isinstance(ov, dict):
                    kw.update(ov)
            except Exception:
                pass
        kw = apply_vse_filter_defaults(kw, strip_unused=True)
        # Optional override of pullback retrace gate (0 disables)
        if force_pullback_retrace is not None:
            try:
                kw["entry_min_pullback_retrace_pct"] = float(force_pullback_retrace)
            except Exception:
                kw["entry_min_pullback_retrace_pct"] = 0.0
        if per_vse_params:
            kw.update(per_vse_params)
        kw = apply_vse_filter_defaults(kw, strip_unused=True)
        if hourly_df is not None and use_touch:
            kw["entry_touch_confirm_resolution"] = "HOUR"
            kw["entry_next_day_hourly"] = True
            kw["intraday_df"] = hourly_df
        elif use_touch:
            kw.pop("entry_touch_confirm_resolution", None)
        if end_leg_df is not None and use_end_leg_exit:
            kw["end_leg_intraday_df"] = end_leg_df
        elif use_end_leg_exit:
            kw["end_leg_exit_on_max_hold_day"] = False
    # Ensure weekend skip flag for strategy
    kw["skip_weekends"] = epic not in {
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
    kw["epic"] = epic
    kw["symbol"] = sym
    if flat_weekends and kw.get("skip_weekends"):
        kw["flat_on_friday"] = True
    if gslo_map and epic in gslo_map:
        try:
            kw["gslo_min_stop_pct"] = float(gslo_map[epic])
        except Exception:
            pass
    if reset_blocked_signals:
        kw["reset_blocked_signals"] = True
    if signal_block:
        _apply_signal_block_params(kw)
    # Start at first fwd bar
    try:
        start_date = _as_naive_timestamp(fwd_df.index[0])
        requested_start = _as_naive_timestamp(strategy_start_date_override)
        if start_date is not None and requested_start is not None:
            start_date = max(start_date, requested_start)
        kw["start_date"] = start_date if start_date is not None else fwd_df.index[0]
    except Exception:
        pass

    # Resolve runner (factory → runner)
    entry = reg[strat_nm]
    try:
        runner = entry(**kw)
    except TypeError:
        runner = entry

    # Call runner with flexible signature
    call_kw = dict(kw)
    call_kw["debug"] = debug
    call_kw["instrument"] = {"name": name, "symbol": sym, "epic": epic}
    try:
        res = runner(df=all_df, initial_capital=10_000.0, **call_kw)
    except TypeError:
        # Retry without instrument if the runner rejects it
        call_kw2 = dict(call_kw)
        call_kw2.pop("instrument", None)
        try:
            res = runner(df=all_df, initial_capital=10_000.0, **call_kw2)
        except TypeError:
            res = runner(all_df, 10_000.0)

    meta: Dict[str, Any] = {
        "signal_block_prev_bar_opposite": bool(
            kw.get("signal_block_prev_bar_opposite", True)
        ),
    }
    if isinstance(res, dict):
        if "signal_block_prev_bar_opposite" in res:
            meta["signal_block_prev_bar_opposite"] = bool(
                res.get("signal_block_prev_bar_opposite")
            )
        if "gslo_min_stop_pct" in res:
            try:
                meta["gslo_min_stop_pct"] = float(res["gslo_min_stop_pct"])
            except Exception:
                pass
        if "gslo_premium_paid" in res:
            try:
                meta["gslo_premium_paid"] = float(res["gslo_premium_paid"])
            except Exception:
                pass
        if "gslo_premium_trades" in res:
            try:
                meta["gslo_premium_trades"] = int(res["gslo_premium_trades"])
            except Exception:
                pass
        if "blocked_signal_resets" in res:
            try:
                meta["blocked_signal_resets"] = int(res["blocked_signal_resets"])
            except Exception:
                pass

    # Capture trade-level metadata when available for live-like ranking
    if isinstance(res, dict):
        try:
            if "trades" in res and isinstance(res.get("trades"), int):
                meta["trades"] = int(res.get("trades") or 0)
        except Exception:
            pass
        for key in (
            "trade_entry_times",
            "trade_exit_times",
            "trade_return_pcts",
            "trade_r_multiples",
            "trade_sides",
        ):
            value = res.get(key)
            if isinstance(value, list):
                meta[key] = list(value)
        try:
            wr = res.get("win_ratio")
            if isinstance(wr, (int, float)):
                meta["win_ratio"] = float(wr)
            elif (
                isinstance(res.get("wins"), int)
                and isinstance(res.get("trades"), int)
                and int(res.get("trades") or 0) > 0
            ):
                meta["win_ratio"] = float(res.get("wins")) / float(
                    max(1, int(res.get("trades") or 0))
                )
        except Exception:
            pass
        try:
            if "end_capital" in res and isinstance(
                res.get("end_capital"), (int, float)
            ):
                meta["end_capital"] = float(res.get("end_capital") or 0.0)
        except Exception:
            pass

    # Prefer explicit equity arrays (VSE)
    eq_idx = res.get("equity_index")
    eq_vals = res.get("equity_curve")
    if (
        isinstance(eq_idx, list)
        and isinstance(eq_vals, list)
        and len(eq_idx) == len(eq_vals)
        and len(eq_vals) >= 2
    ):
        rets = _daily_returns_from_equity(eq_idx, eq_vals)
    else:
        # Fallback: build naive hold-1-day returns over the forward slice only
        cl = all_df["close"].astype(float)
        # start at fwd start
        try:
            pos = cl.index.get_loc(fwd_df.index[0])
            cl = cl.iloc[pos - 1 :]
        except Exception:
            cl = cl.iloc[-(fwd + 1) :]
        rets = cl.pct_change().fillna(0.0)

    # Restrict to forward window
    rets = rets.loc[rets.index >= fwd_df.index[0]]
    # Active mask approximation
    active = rets != 0.0
    return rets, active, meta


def _as_naive_timestamp(value: Any) -> Optional[pd.Timestamp]:
    try:
        ts = pd.Timestamp(value)
    except Exception:
        return None
    if pd.isna(ts):
        return None
    try:
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
    except Exception:
        try:
            ts = ts.tz_localize(None)
        except Exception:
            return None
    return ts


def _load_historical_strategy_epochs(path: str) -> Dict[str, List[Dict[str, Any]]]:
    history_path = path if os.path.isabs(path) else os.path.join(REPO_ROOT, path)
    try:
        history_path = data_file(history_path, ".json", ".jsonl")
        with open(history_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return {}
    if not isinstance(payload, list):
        return {}

    out: Dict[str, List[Dict[str, Any]]] = {}
    for order, raw in enumerate(payload):
        if not isinstance(raw, dict):
            continue
        strategy = str(raw.get("strategy") or "").strip().lower()
        if not strategy.startswith("volume second entry"):
            continue
        epic = str(raw.get("epic") or "").strip().upper()
        params = raw.get("params")
        activation_ts = _as_naive_timestamp(raw.get("ts"))
        if not epic or not isinstance(params, dict) or activation_ts is None:
            continue
        rec = dict(raw)
        rec["params"] = dict(params)
        rec["_activation_ts"] = activation_ts
        rec["_history_order"] = int(order)
        rec["_params_key"] = json.dumps(params, sort_keys=True, default=str)
        out.setdefault(epic, []).append(rec)

    for records in out.values():
        records.sort(
            key=lambda rec: (
                rec.get("_activation_ts"),
                int(rec.get("_history_order", 0)),
            )
        )
    return out


def _active_historical_epoch(
    records: List[Dict[str, Any]], signal_day: Any
) -> Optional[Dict[str, Any]]:
    signal_ts = _as_naive_timestamp(signal_day)
    if signal_ts is None:
        return None
    # Optimizer changes made during D are available when D closes. Treat the
    # end of the signal day as the activation cutoff, rather than midnight at
    # the beginning of D.
    cutoff = signal_ts.normalize() + pd.Timedelta(days=1)
    active = None
    for rec in records:
        activation_ts = rec.get("_activation_ts")
        if not isinstance(activation_ts, pd.Timestamp):
            continue
        if activation_ts < cutoff:
            active = rec
        else:
            break
    return active


def _historical_forward_index(
    epic: str,
    strategy_name: str,
    back: int,
    fwd: int,
    forward_end_dt: Optional[pd.Timestamp],
) -> pd.DatetimeIndex:
    df = _load_candles_cache(epic, "DAY")
    if df is None or df.empty:
        return pd.DatetimeIndex([])
    if epic not in {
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
    } and isinstance(df.index, pd.DatetimeIndex):
        df = df.loc[df.index.weekday < 5].copy()
    need = back + fwd
    try:
        need = max(need, _required_history_for_strategy(strategy_name))
    except Exception:
        pass
    if len(df) < need:
        return pd.DatetimeIndex([])
    _back_df, fwd_df, _all_df = _build_slice(df, back, fwd)
    if forward_end_dt is not None and not fwd_df.empty:
        fwd_df = fwd_df.loc[fwd_df.index <= forward_end_dt].copy()
    return pd.DatetimeIndex(fwd_df.index)


def _signal_day_before_entry(
    entry_time: Any,
    daily_index: pd.DatetimeIndex,
    *,
    skip_weekends: bool = False,
) -> Optional[pd.Timestamp]:
    entry_ts = _as_naive_timestamp(entry_time)
    if entry_ts is None or daily_index.empty:
        return None
    entry_day = entry_ts.normalize()
    days: List[pd.Timestamp] = []
    for raw in daily_index:
        ts = _as_naive_timestamp(raw)
        if ts is not None:
            days.append(ts.normalize())
    prior = [day for day in days if day < entry_day]
    if prior:
        return max(prior)
    # The first forward execution can legitimately originate from the final
    # signal in the back window, which is not present in daily_index here.
    signal_day = entry_day - pd.Timedelta(days=1)
    if skip_weekends:
        while signal_day.weekday() >= 5:
            signal_day -= pd.Timedelta(days=1)
    return signal_day


def _run_forward_series_historical(
    reg: dict,
    row: dict,
    back: int,
    fwd: int,
    base_risk: float,
    debug: bool,
    history_records: List[Dict[str, Any]],
    flat_weekends: bool = False,
    gslo_map: Optional[Dict[str, float]] = None,
    force_pullback_retrace: Optional[float] = None,
    vse_extra_params: Optional[Dict[str, Any]] = None,
    reset_blocked_signals: bool = False,
    signal_block: bool = False,
    intraday_headers: Optional[Dict[str, str]] = None,
    hourly_exact: bool = False,
    intraday_cache: Optional[Dict[str, pd.DataFrame]] = None,
    forward_end_dt: Optional[pd.Timestamp] = None,
) -> Tuple[pd.Series, pd.Series, Dict[str, Any]]:
    epic = str(row.get("epic") or row.get("instrument_epic") or "").upper()
    strategy_name = str(row.get("strategy") or row.get("strategy_name") or "")
    forward_index = _historical_forward_index(
        epic, strategy_name, back, fwd, forward_end_dt
    )
    if forward_index.empty:
        return (
            pd.Series(dtype=float),
            pd.Series(dtype=bool),
            {"error": "historical_forward_window_missing"},
        )
    if not history_records:
        return (
            pd.Series(dtype=float),
            pd.Series(dtype=bool),
            {"error": "strategy_history_missing"},
        )

    first_day = _as_naive_timestamp(forward_index[0])
    last_day = _as_naive_timestamp(forward_index[-1])
    if first_day is None or last_day is None:
        return (
            pd.Series(dtype=float),
            pd.Series(dtype=bool),
            {"error": "historical_forward_window_invalid"},
        )

    skip_weekends = epic not in {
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
    if hourly_exact:
        first_signal_day = _signal_day_before_entry(
            first_day, forward_index, skip_weekends=skip_weekends
        )
        last_signal_day = _signal_day_before_entry(
            last_day, forward_index, skip_weekends=skip_weekends
        )
    else:
        first_signal_day = first_day.normalize()
        last_signal_day = last_day.normalize()
    if first_signal_day is None or last_signal_day is None:
        return (
            pd.Series(dtype=float),
            pd.Series(dtype=bool),
            {"error": "historical_signal_window_invalid"},
        )

    end_cutoff = last_signal_day.normalize() + pd.Timedelta(days=1)
    active_at_start = _active_historical_epoch(history_records, first_signal_day)
    first_epoch_key = None
    if active_at_start is not None:
        first_epoch_key = (
            active_at_start["_activation_ts"],
            int(active_at_start.get("_history_order", 0)),
        )
    eligible_records = [
        rec
        for rec in history_records
        if isinstance(rec.get("_activation_ts"), pd.Timestamp)
        and rec["_activation_ts"] < end_cutoff
        and (
            first_epoch_key is None
            or (
                rec["_activation_ts"],
                int(rec.get("_history_order", 0)),
            )
            >= first_epoch_key
        )
    ]
    if not eligible_records:
        zeros = pd.Series(0.0, index=forward_index, dtype=float)
        return (
            zeros,
            zeros.astype(bool),
            {
                "trades": 0,
                "win_ratio": 0.0,
                "end_capital": 10_000.0,
                "historical_parameter_epochs": 0,
                "historical_parameter_epochs_used": 0,
            },
        )

    records_by_params: Dict[str, Dict[str, Any]] = {}
    for rec in eligible_records:
        records_by_params.setdefault(str(rec.get("_params_key")), rec)

    candidates: List[Dict[str, Any]] = []
    seen_candidates: Set[Tuple[str, str, str]] = set()
    for rec in eligible_records:
        epoch_order = int(rec.get("_history_order", 0))
        activation_ts = rec.get("_activation_ts")
        if not isinstance(activation_ts, pd.Timestamp):
            continue
        # In causal D+1 mode, an activation during D can first affect the
        # execution generated from D's frozen signal on D+1. Starting that
        # parameter run on D+1 also prevents a rejected D-1 signal from
        # occupying the strategy before the epoch is actually active.
        strategy_start = activation_ts.normalize()
        if hourly_exact:
            strategy_start += pd.Timedelta(days=1)
        _clear_vse_caches()
        rets, _active, meta = _run_forward_series(
            reg,
            row,
            back,
            fwd,
            base_risk,
            debug,
            flat_weekends=flat_weekends,
            gslo_map=gslo_map,
            force_pullback_retrace=force_pullback_retrace,
            vse_extra_params=vse_extra_params,
            reset_blocked_signals=reset_blocked_signals,
            signal_block=signal_block,
            intraday_headers=intraday_headers,
            hourly_exact=hourly_exact,
            intraday_cache=intraday_cache,
            forward_end_dt=forward_end_dt,
            strategy_params_override=rec.get("params") or {},
            strategy_start_date_override=strategy_start,
        )
        if rets.empty:
            return rets, _active, meta

        entries = meta.get("trade_entry_times") or []
        exits = meta.get("trade_exit_times") or []
        returns_pct = meta.get("trade_return_pcts") or []
        sides = meta.get("trade_sides") or []
        sample_count = min(len(entries), len(exits), len(returns_pct))
        for idx in range(sample_count):
            entry_ts = _as_naive_timestamp(entries[idx])
            exit_ts = _as_naive_timestamp(exits[idx])
            if entry_ts is None or exit_ts is None:
                continue
            signal_day = (
                _signal_day_before_entry(
                    entry_ts,
                    forward_index,
                    skip_weekends=skip_weekends,
                )
                if hourly_exact
                else entry_ts.normalize()
            )
            if signal_day is None or signal_day < first_signal_day.normalize():
                continue
            active_epoch = _active_historical_epoch(history_records, signal_day)
            if (
                active_epoch is None
                or int(active_epoch.get("_history_order", -1)) != epoch_order
            ):
                continue
            identity = (
                signal_day.isoformat(),
                entry_ts.isoformat(),
                exit_ts.isoformat(),
            )
            if identity in seen_candidates:
                continue
            seen_candidates.add(identity)
            candidates.append(
                {
                    "signal_day": signal_day,
                    "entry_time": entry_ts,
                    "exit_time": max(exit_ts, entry_ts),
                    "return_pct": float(returns_pct[idx] or 0.0),
                    "side": sides[idx] if idx < len(sides) else None,
                    "returns": rets,
                    "epoch_order": epoch_order,
                }
            )

    out_rets = pd.Series(0.0, index=forward_index, dtype=float)
    out_active = pd.Series(False, index=forward_index, dtype=bool)
    output_day_values: List[pd.Timestamp] = []
    for raw_ts in forward_index:
        normalized_ts = _as_naive_timestamp(raw_ts)
        if normalized_ts is None:
            return (
                pd.Series(dtype=float),
                pd.Series(dtype=bool),
                {"error": "historical_forward_index_invalid"},
            )
        output_day_values.append(normalized_ts.normalize())
    output_days = pd.DatetimeIndex(output_day_values)
    selected: List[Dict[str, Any]] = []
    last_exit: Optional[pd.Timestamp] = None
    for candidate in sorted(
        candidates,
        key=lambda item: (item["entry_time"], item["exit_time"], item["epoch_order"]),
    ):
        entry_ts = candidate["entry_time"]
        exit_ts = candidate["exit_time"]
        if last_exit is not None and entry_ts.normalize() <= last_exit.normalize():
            continue
        mask = (output_days >= entry_ts.normalize()) & (
            output_days <= exit_ts.normalize()
        )
        if not bool(mask.any()):
            continue
        source = candidate["returns"].reindex(forward_index).fillna(0.0).astype(float)
        out_rets.loc[mask] = source.loc[mask]
        out_active.loc[mask] = True
        selected.append(candidate)
        last_exit = exit_ts

    wins = sum(1 for item in selected if float(item.get("return_pct", 0.0)) > 0.0)
    epochs_used = {int(item["epoch_order"]) for item in selected}
    meta = {
        "trades": len(selected),
        "win_ratio": (float(wins) / float(len(selected))) if selected else 0.0,
        "end_capital": float(10_000.0 * (1.0 + out_rets).prod()),
        "trade_entry_times": [item["entry_time"].isoformat() for item in selected],
        "trade_exit_times": [item["exit_time"].isoformat() for item in selected],
        "trade_return_pcts": [float(item["return_pct"]) for item in selected],
        "trade_sides": [item.get("side") for item in selected],
        "historical_parameter_epochs": len(eligible_records),
        "historical_parameter_sets": len(records_by_params),
        "historical_parameter_epochs_used": len(epochs_used),
        "history_first_activation": eligible_records[0]["_activation_ts"].isoformat(),
        "history_last_activation": eligible_records[-1]["_activation_ts"].isoformat(),
    }
    # Preserve portfolio_compare's existing admission model: an instrument is
    # considered active on days with a non-zero marked return. This keeps
    # current-parameter and historical-epoch portfolio comparisons equivalent.
    out_active = out_rets.ne(0.0)
    return out_rets, out_active, meta


def _fetch_gslo_map(epics: Set[str], debug: bool) -> Dict[str, float]:
    """Fetch Capital.com min GSLO distance (percent) for provided epics."""
    if not epics:
        return {}
    try:
        headers = get_token_headers_with_retry(debug=debug)
    except Exception as e:
        print(f"[WARN] Capital.com auth failed: {e}")
        return {}
    try:
        api_key = _dc("CAPITAL_API_KEY", default=None)
        if api_key:
            headers["X-CAP-API-KEY"] = api_key
    except Exception:
        pass

    out: Dict[str, float] = {}
    for epic in sorted(epics):
        url = broker_url(CAPITAL_BASE, "markets", epic)
        try:
            resp = requests.get(url, headers=headers, allow_redirects=False, timeout=20)
        except Exception as e:
            if debug:
                print(f"[WARN] GSLO fetch error for {epic}: {e}")
            continue
        if not resp.ok:
            if debug:
                print(
                    f"[WARN] GSLO fetch HTTP {resp.status_code} for {epic}: {resp.text[:120]}"
                )
            continue
        try:
            payload = resp.json() or {}
        except ValueError:
            if debug:
                print(f"[WARN] GSLO parse error for {epic}")
            continue
        rules = payload.get("dealingRules") or {}
        mg = rules.get("minGuaranteedStopDistance") or {}
        unit = (mg.get("unit") or "").upper()
        val = mg.get("value")
        try:
            val_f = float(val)
        except Exception:
            val_f = None
        if unit == "PERCENTAGE" and val_f is not None:
            out[epic] = float(val_f)
            if debug:
                print(f"[DBG] GSLO {epic}: {val_f}%")
        elif debug:
            print(f"[WARN] No PERCENTAGE GSLO for {epic}")
    return out


def _fmt_ts(ts: pd.Timestamp) -> str:
    t = pd.Timestamp(ts)
    if t.tzinfo is not None:
        t = t.tz_convert("UTC").tz_localize(None)
    return t.strftime("%Y-%m-%dT%H:%M:%S")


def _resolution_bar_delta(resolution: str) -> pd.Timedelta:
    r = str(resolution or "HOUR").strip().upper()
    if r == "MINUTE_15":
        return pd.Timedelta(minutes=15)
    if r == "MINUTE_30":
        return pd.Timedelta(minutes=30)
    if r == "HOUR_4":
        return pd.Timedelta(hours=4)
    return pd.Timedelta(hours=1)


def _intraday_window_from_forward(
    fwd_df: pd.DataFrame,
    *,
    resolution: str,
) -> Tuple[pd.Timestamp, pd.Timestamp]:
    bar_delta = _resolution_bar_delta(resolution)
    try:
        first = pd.Timestamp(fwd_df.index[0]).tz_localize(None)
    except Exception:
        first = pd.Timestamp(fwd_df.index[0])
    try:
        last = pd.Timestamp(fwd_df.index[-1]).tz_localize(None)
    except Exception:
        last = pd.Timestamp(fwd_df.index[-1])
    start_dt = first.normalize()
    end_dt = last.normalize() + pd.Timedelta(days=1) - bar_delta
    return start_dt, end_dt


def _fetch_intraday_history(
    epic: str,
    headers: Dict[str, str],
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
    *,
    resolution: str = "HOUR",
    max_per: int = 500,
    debug: bool = False,
) -> pd.DataFrame:
    url = broker_url(CAPITAL_BASE, "prices", epic)
    out: List[pd.DataFrame] = []
    bar_delta = _resolution_bar_delta(resolution)
    start_dt = pd.Timestamp(start_dt).tz_localize(None)
    end_dt = pd.Timestamp(end_dt).tz_localize(None)
    # Prefer explicit from/to windowing; fall back to backwards paging if empty.
    step = bar_delta * max(1, int(max_per) - 1)
    cur_start = start_dt
    while cur_start < end_dt:
        cur_end = min(end_dt, cur_start + step)
        if cur_end <= cur_start:
            break
        params = {
            "resolution": resolution,
            "from": _fmt_ts(cur_start),
            "to": _fmt_ts(cur_end),
        }
        if debug:
            print(
                f"[DBG] GET {url}?resolution={resolution}&from={params['from']}&to={params['to']}"
            )
        r = requests.get(
            url, headers=headers, params=params, allow_redirects=False, timeout=30
        )
        if debug:
            print(f"[DBG] → status={r.status_code}, bytes={len(r.content)}")
        if r.status_code == 404:
            if debug:
                print(
                    f"[DBG] → no intraday data for {epic} ({params['from']}..{params['to']}), stopping"
                )
            break
        try:
            r.raise_for_status()
        except requests.HTTPError as e:
            if debug:
                print(f"[DBG] → intraday fetch failed for {epic}: {e}, stopping")
            break
        data = r.json()
        prices = data.get("prices") or []
        df = _parse_prices_to_df(prices)
        if df is not None and not df.empty:
            out.append(df)
        cur_start = cur_end + bar_delta

    if not out:
        cur_end = pd.Timestamp(end_dt)
        seen_earliest = None
        # Best-effort paging backwards using the "to" parameter.
        max_iters = 200
        for _ in range(max_iters):
            params = {
                "resolution": resolution,
                "max": int(max_per),
                "to": _fmt_ts(cur_end),
            }
            if debug:
                print(
                    f"[DBG] GET {url}?resolution={resolution}&max={max_per}&to={params['to']}"
                )
            r = requests.get(
                url, headers=headers, params=params, allow_redirects=False, timeout=30
            )
            if debug:
                print(f"[DBG] → status={r.status_code}, bytes={len(r.content)}")
            r.raise_for_status()
            data = r.json()
            prices = data.get("prices") or []
            df = _parse_prices_to_df(prices)
            if df is None or df.empty:
                break
            out.append(df)
            earliest = df.index[0]
            if seen_earliest is not None and earliest >= seen_earliest:
                # No backward progress; stop to avoid looping.
                break
            seen_earliest = earliest
            if earliest <= start_dt:
                break
            cur_end = pd.Timestamp(earliest) - bar_delta
    if not out:
        return pd.DataFrame()
    merged = pd.concat(out).sort_index()
    merged = merged[~merged.index.duplicated(keep="last")]
    idx = pd.to_datetime(merged.index, utc=True, errors="coerce")
    if isinstance(idx, pd.DatetimeIndex):
        try:
            idx = idx.tz_convert(None)
        except Exception:
            pass
    merged.index = idx
    return merged.copy()


def _ensure_hourly_candles(
    epic: str,
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
    headers: Optional[Dict[str, str]],
    debug: bool,
    cache: Optional[Dict[str, pd.DataFrame]] = None,
) -> pd.DataFrame:
    return _ensure_intraday_candles(
        epic,
        start_dt,
        end_dt,
        headers,
        resolution="HOUR",
        debug=debug,
        cache=cache,
    )


def _ensure_intraday_candles(
    epic: str,
    start_dt: pd.Timestamp,
    end_dt: pd.Timestamp,
    headers: Optional[Dict[str, str]],
    *,
    resolution: str,
    debug: bool,
    cache: Optional[Dict[str, pd.DataFrame]] = None,
) -> pd.DataFrame:
    bar_delta = _resolution_bar_delta(resolution)
    cache_key = f"{str(epic).upper()}|{str(resolution).upper()}"
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    df = _load_candles_cache(epic, resolution)
    if df is None:
        df = pd.DataFrame()
    min_ts = None
    max_ts = None
    if not df.empty:
        try:
            min_ts = df.index.min()
            max_ts = df.index.max()
            if min_ts <= start_dt and max_ts >= end_dt:
                if cache is not None:
                    cache[cache_key] = df
                return df
        except Exception:
            min_ts = None
            max_ts = None

    ranges: List[Tuple[pd.Timestamp, pd.Timestamp]] = []
    if df is None or df.empty or min_ts is None or max_ts is None:
        ranges.append((start_dt, end_dt))
    else:
        try:
            if min_ts > start_dt:
                ranges.append((start_dt, min_ts - bar_delta))
        except Exception:
            ranges.append((start_dt, end_dt))
        try:
            if max_ts < end_dt:
                ranges.append((max_ts + bar_delta, end_dt))
        except Exception:
            ranges.append((start_dt, end_dt))

    parts: List[pd.DataFrame] = []
    if headers is None:
        if debug:
            print(
                f"[DBG] {epic}: no Capital headers available; skip {resolution} fetch and use cache only."
            )
    else:
        for r_start, r_end in ranges:
            if r_end <= r_start:
                continue
            df_part = _fetch_intraday_history(
                epic, headers, r_start, r_end, resolution=resolution, debug=debug
            )
            if df_part is not None and not df_part.empty:
                parts.append(df_part)

    if not parts:
        if cache is not None:
            cache[cache_key] = df
        return df

    df_new = pd.concat(parts).sort_index()
    df_new = df_new[~df_new.index.duplicated(keep="last")]
    df_merged = _merge_with_cache(epic, df_new, resolution=resolution)
    try:
        _save_candles_cache(epic, df_merged, resolution=resolution, debug=debug)
    except Exception:
        pass
    if debug and df_merged is not None and not df_merged.empty:
        try:
            min_ts = df_merged.index.min()
            max_ts = df_merged.index.max()
            if min_ts is not None and max_ts is not None:
                if min_ts > start_dt or max_ts < end_dt:
                    print(
                        f"[DBG] {resolution} cache incomplete for {epic}: {min_ts} .. {max_ts}"
                    )
        except Exception:
            pass
    if cache is not None:
        cache[cache_key] = df_merged
    return df_merged


def _compute_hourly_forward_end(
    epics: Iterable[str], debug: bool
) -> Optional[pd.Timestamp]:
    """Return the earliest hourly cache end date across epics (normalized to date)."""
    ends: List[pd.Timestamp] = []
    missing: List[str] = []
    for epic in epics:
        if not epic:
            continue
        df = _load_candles_cache(epic, "HOUR")
        if df is None or df.empty:
            missing.append(epic)
            continue
        try:
            end_ts = df.index.max()
            if isinstance(end_ts, pd.Timestamp):
                end_ts = end_ts.tz_localize(None)
            end_ts = pd.Timestamp(end_ts).normalize()
            ends.append(end_ts)
        except Exception:
            missing.append(epic)
    if missing and debug:
        _dbg(f"hourly coverage missing for: {', '.join(sorted(set(missing)))}", debug)
    if not ends:
        return None
    return min(ends)


def _buy_and_hold_forward(
    epic: str,
    back: int,
    fwd: int,
    debug: bool,
    forward_end_dt: Optional[pd.Timestamp] = None,
) -> pd.Series:
    """Compute simple buy & hold daily returns for the forward window.

    Uses cached daily candles, takes the forward slice only, and returns
    close-to-close percentage changes, with the first day filled as 0.
    """
    if not epic or fwd <= 0:
        return pd.Series(dtype=float)
    df = _load_candles_cache(epic, "DAY")
    if df is None or df.empty:
        return pd.Series(dtype=float)
    try:
        if epic not in {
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
        } and isinstance(df.index, pd.DatetimeIndex):
            df = df.loc[df.index.weekday < 5].copy()
    except Exception:
        pass
    back_df, fwd_df, _ = _build_slice(df, back, fwd)
    if forward_end_dt is not None and fwd_df is not None and not fwd_df.empty:
        try:
            fwd_df = fwd_df.loc[fwd_df.index <= forward_end_dt].copy()
        except Exception:
            pass
    if fwd_df is None or fwd_df.empty:
        return pd.Series(dtype=float)
    cl = fwd_df["close"].astype(float)
    rets = cl.pct_change().fillna(0.0)
    return rets


def _cash_mode_portfolio(
    returns_matrix: np.ndarray,
    active_matrix: np.ndarray,
    index: pd.DatetimeIndex,
    *,
    cash_per_trade: float,
    ranked_indices: Iterable[int],
    epics: List[str],
    max_concurrent_trades: Optional[int],
    max_concurrent_crypto_trades: Optional[int],
) -> Tuple[pd.Series, Dict[str, Any]]:
    """Apply production-like cash, total-position, and crypto admissions."""
    n_instruments, n_periods = returns_matrix.shape
    cpt = float(cash_per_trade)
    if not np.isfinite(cpt) or cpt <= 0.0:
        cpt = 0.20

    cash_capacity = int(np.floor(1.0 / cpt)) if cpt > 0.0 else 0
    total_cap = None
    if max_concurrent_trades is not None:
        try:
            configured_total = int(max_concurrent_trades)
            if configured_total > 0:
                total_cap = configured_total
        except (TypeError, ValueError):
            total_cap = None
    effective_total_cap = (
        min(cash_capacity, total_cap) if total_cap is not None else cash_capacity
    )

    crypto_cap = None
    if max_concurrent_crypto_trades is not None:
        try:
            configured_crypto = int(max_concurrent_crypto_trades)
            if configured_crypto > 0:
                crypto_cap = configured_crypto
        except (TypeError, ValueError):
            crypto_cap = None

    crypto_mask = np.asarray(
        [
            bool(_is_crypto_epic(epics[i] if i < len(epics) else "", None))
            for i in range(n_instruments)
        ],
        dtype=bool,
    )
    priority_rank = {
        int(instrument_idx): rank for rank, instrument_idx in enumerate(ranked_indices)
    }
    allowed = np.zeros(n_instruments, dtype=bool)
    prev_active = np.zeros(n_instruments, dtype=bool)
    return_values = np.zeros(n_periods, dtype=float)
    max_concurrent = 0
    max_concurrent_crypto = 0
    days_full_cash = 0
    days_at_capacity = 0
    days_at_crypto_capacity = 0
    skipped_entries = 0
    skipped_total_capacity = 0
    skipped_crypto_capacity = 0

    for period_idx in range(n_periods):
        active_now = active_matrix[:, period_idx]
        allowed = np.logical_and(allowed, active_now)
        new_entries = np.where(np.logical_and(active_now, np.logical_not(prev_active)))[
            0
        ]
        if len(new_entries) > 1:
            new_entries = np.asarray(
                sorted(
                    (int(i) for i in new_entries),
                    key=lambda i: priority_rank.get(i, 1_000_000),
                ),
                dtype=int,
            )

        for instrument_idx in new_entries:
            if int(allowed.sum()) >= effective_total_cap:
                skipped_entries += 1
                skipped_total_capacity += 1
                continue
            if (
                crypto_cap is not None
                and bool(crypto_mask[instrument_idx])
                and int(np.logical_and(allowed, crypto_mask).sum()) >= crypto_cap
            ):
                skipped_entries += 1
                skipped_crypto_capacity += 1
                continue
            allowed[instrument_idx] = True

        if allowed.any():
            return_values[period_idx] = float(returns_matrix[allowed, period_idx].sum())

        concurrent = int(allowed.sum())
        concurrent_crypto = int(np.logical_and(allowed, crypto_mask).sum())
        max_concurrent = max(max_concurrent, concurrent)
        max_concurrent_crypto = max(max_concurrent_crypto, concurrent_crypto)
        if float(concurrent) * cpt >= (1.0 - 1e-12):
            days_full_cash += 1
        if effective_total_cap > 0 and concurrent >= effective_total_cap:
            days_at_capacity += 1
        if crypto_cap is not None and concurrent_crypto >= crypto_cap:
            days_at_crypto_capacity += 1
        prev_active = active_now.copy()

    returns = pd.Series(return_values, index=index, name="take_all_cash_skip")
    metadata = {
        "cash_per_trade_pct": round(100.0 * cpt, 2),
        "cash_capacity_from_fraction": int(cash_capacity),
        "max_concurrent_limit": int(effective_total_cap),
        "max_concurrent_crypto_limit": (
            int(crypto_cap) if crypto_cap is not None else None
        ),
        "max_concurrent": int(max_concurrent),
        "max_concurrent_crypto": int(max_concurrent_crypto),
        "pct_days_full_cash": round(
            100.0 * (days_full_cash / float(n_periods)) if n_periods > 0 else 0.0,
            2,
        ),
        "pct_days_at_capacity": round(
            100.0 * (days_at_capacity / float(n_periods)) if n_periods > 0 else 0.0,
            2,
        ),
        "pct_days_at_crypto_capacity": round(
            (
                100.0 * (days_at_crypto_capacity / float(n_periods))
                if n_periods > 0
                else 0.0
            ),
            2,
        ),
        "skipped_entries": int(skipped_entries),
        "skipped_total_capacity": int(skipped_total_capacity),
        "skipped_crypto_capacity": int(skipped_crypto_capacity),
    }
    return returns, metadata


def main():
    args = parse_args()
    if args.use_instrument_gate and not args.instrument_gate:
        args.instrument_gate = "data/instrument_gate.json"
    reg = get_registry(debug=args.debug)

    winners = _load_winners(
        args.winners, only_vse=args.only_vse, universe=args.universe, debug=args.debug
    )
    winners = _filter_by_instrument_gate(winners, args.instrument_gate, args.debug)
    if not winners:
        print("[INFO] No winners/instruments to evaluate.")
        return

    historical_epochs: Dict[str, List[Dict[str, Any]]] = {}
    if args.historical_strategies:
        historical_epochs = _load_historical_strategy_epochs(args.strategy_history)
        if not historical_epochs:
            print(
                f"[ERR] No usable strategy history found in {args.strategy_history}.",
                file=sys.stderr,
            )
            raise SystemExit(2)

    gslo_map: Dict[str, float] = {}
    if args.gslo:
        requested_epics: Set[str] = set()
        for w in winners:
            ep = w.get("epic") or w.get("instrument_epic")
            if ep:
                requested_epics.add(str(ep).upper())
        gslo_map = _fetch_gslo_map(requested_epics, args.debug)
        if args.debug and gslo_map:
            print(f"[DBG] GSLO map: {gslo_map}")

    hourly_exact = bool(getattr(args, "vse_entry_on_touch_hourly", False))
    if hourly_exact:
        args.vse_entry_on_touch = True
    need_intraday_data = bool(hourly_exact or getattr(args, "vse_end_leg_exit", False))
    if need_intraday_data:
        if args.cached_intraday_only:
            intraday_headers = None
        else:
            try:
                intraday_headers = get_token_headers_with_retry(debug=args.debug)
            except Exception as e:
                intraday_headers = None
                print(
                    f"[WARN] Intraday mode: Capital.com auth failed ({e}); using cached intraday data only.",
                    file=sys.stderr,
                )
        intraday_cache: Optional[Dict[str, pd.DataFrame]] = {}
    else:
        intraday_headers = None
        intraday_cache = None

    vse_extra_params: Dict[str, Any] = {}
    if args.vse_max_atr_pct is not None:
        vse_extra_params["max_atr_pct"] = float(args.vse_max_atr_pct)
    if args.vse_max_wma_dist_bps is not None:
        vse_extra_params["max_wma_dist_bps"] = float(args.vse_max_wma_dist_bps)
    if args.vse_entry_volume_mode is not None:
        vse_extra_params["entry_volume_filter_mode"] = str(args.vse_entry_volume_mode)
    if args.vse_entry_volume_multiplier is not None:
        vse_extra_params["entry_volume_multiplier"] = float(
            args.vse_entry_volume_multiplier
        )
    if args.vse_entry_volume_lookback is not None:
        vse_extra_params["entry_volume_lookback"] = int(args.vse_entry_volume_lookback)
    if args.vse_stoch_side_direction_mode is not None:
        vse_extra_params["stoch_side_direction_mode"] = str(
            args.vse_stoch_side_direction_mode
        )
    if args.vse_stoch_calc_style is not None:
        vse_extra_params["stoch_side_calc_style"] = str(args.vse_stoch_calc_style)
    if args.htf_mode is not None:
        vse_extra_params["htf_filter_mode"] = str(args.htf_mode)
    if args.vse_entry_on_touch:
        vse_extra_params["entry_on_touch"] = True
    if args.vse_trailing_full_body_entry_color:
        vse_extra_params["trailing_update_requires_full_body_and_entry_color"] = True
    if args.vse_force_exit_same_color_all:
        vse_extra_params["force_exit_same_color_all"] = True
    if args.vse_entry_wick_bias:
        vse_extra_params["entry_requires_wick_bias"] = True
    if args.vse_prev_bar_doji_max_body_frac is not None:
        vse_extra_params["prev_bar_doji_max_body_frac"] = float(
            args.vse_prev_bar_doji_max_body_frac
        )
    if args.vse_end_leg_exit:
        vse_extra_params["end_leg_exit_on_max_hold_day"] = True
        vse_extra_params["end_leg_exit_mode"] = str(args.vse_end_leg_mode)
        vse_extra_params["end_leg_exit_resolution"] = str(args.vse_end_leg_tf).upper()
    if not vse_extra_params:
        vse_extra_params = {}

    forward_end_dt: Optional[pd.Timestamp] = None
    if args.trim_forward_to_hourly:
        epics: List[str] = []
        for w in winners:
            ep = (w.get("epic") or w.get("instrument_epic") or "").upper()
            if ep:
                epics.append(ep)
        forward_end_dt = _compute_hourly_forward_end(epics, args.debug)
        if forward_end_dt is None:
            print(
                "[WARN] Forward trim requested but hourly coverage is missing; skip trimming.",
                file=sys.stderr,
            )
        else:
            print(
                f"[INFO] Trim forward window to hourly cache end: {forward_end_dt.date()}",
                file=sys.stderr,
            )

    def _ann_val(row: dict) -> float:
        try:
            return float(row.get("ann_return", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    def _total_val(row: dict) -> float:
        try:
            return float(row.get("total_return", 0.0) or 0.0)
        except (TypeError, ValueError):
            return 0.0

    # Sort by back ann_return when we have meaningful values for more than one instrument.
    winners_sorted = sorted(winners, key=_ann_val, reverse=True)
    ann_positive = [v for v in (_ann_val(r) for r in winners_sorted) if v > 1e-6]
    if not winners_sorted or len(ann_positive) < 2:
        winners_sorted = sorted(winners, key=_total_val, reverse=True)
    top1 = winners_sorted[0]

    series: List[Tuple[str, pd.Series, pd.Series, Dict[str, Any]]] = (
        []
    )  # (label, daily_returns, active_mask, meta)
    label_to_epic: Dict[str, str] = {}
    meta_map: Dict[str, Dict[str, Any]] = {}
    for r in winners_sorted:
        label = (
            r.get("instrument_symbol")
            or r.get("symbol")
            or r.get("instrument_name")
            or r.get("name")
            or r.get("epic")
            or "?"
        )
        epic_here = (r.get("epic") or r.get("instrument_epic") or "").upper()
        label_to_epic[label] = epic_here
        strat_nm = (r.get("strategy") or r.get("strategy_name") or "").strip().lower()
        if strat_nm.startswith("volume second entry"):
            _clear_vse_caches()
        run_kwargs = {
            "flat_weekends": args.flat_weekends,
            "gslo_map": gslo_map if gslo_map else None,
            "force_pullback_retrace": (
                args.force_pullback_retrace
                if hasattr(args, "force_pullback_retrace")
                else None
            ),
            "vse_extra_params": vse_extra_params if vse_extra_params else None,
            "reset_blocked_signals": args.reset_blocked_signals,
            "signal_block": args.signal_block,
            "intraday_headers": intraday_headers,
            "hourly_exact": hourly_exact,
            "intraday_cache": intraday_cache,
            "forward_end_dt": forward_end_dt,
        }
        if args.historical_strategies and strat_nm.startswith("volume second entry"):
            rets, active, meta = _run_forward_series_historical(
                reg,
                r,
                args.back,
                args.forward,
                args.base_risk,
                args.debug,
                historical_epochs.get(epic_here, []),
                **run_kwargs,
            )
        else:
            rets, active, meta = _run_forward_series(
                reg,
                r,
                args.back,
                args.forward,
                args.base_risk,
                args.debug,
                **run_kwargs,
            )
        if not rets.empty:
            series.append((label, rets, active, meta))
            meta_map[label] = dict(meta)
        elif args.historical_strategies:
            reason = meta.get("error") if isinstance(meta, dict) else None
            print(
                f"[WARN] Historical strategy series skipped for {epic_here}: "
                f"{reason or 'no_returns'}",
                file=sys.stderr,
            )

    if not series:
        print("[INFO] No forward series produced (likely insufficient cached candles).")
        return

    # Align on union of dates
    all_idx = pd.DatetimeIndex(sorted(set().union(*[s.index for _, s, _, _ in series])))
    mats = []
    actives = []
    labels = []
    for lbl, s, a, _meta in series:
        mats.append(s.reindex(all_idx).fillna(0.0).astype(float))
        # Use fill_value in reindex to avoid FutureWarning from .fillna on object dtype
        actives.append(a.reindex(all_idx, fill_value=False).astype(bool))
        labels.append(lbl)
    M = np.vstack([v.values for v in mats])  # shape: (N_instruments, T)
    A = np.vstack([v.values for v in actives])  # bool active mask

    # Live-like admission priority: (Sharpe, win_rate, ann_return, end_capital)
    metrics_list: List[Dict[str, Any]] = []
    priority_scores: Dict[int, Tuple[float, float, float, float]] = {}
    for i, lbl in enumerate(labels):
        met = _metrics_from_returns(mats[i])
        metrics_list.append(met)
        sh = float(met.get("sharpe", 0.0) or 0.0)
        ann = float(met.get("ann_return", 0.0) or 0.0)
        mm = meta_map.get(lbl, {}) or {}
        wr = float(mm.get("win_ratio", 0.0) or 0.0)
        ec = float(mm.get("end_capital", 0.0) or 0.0)
        priority_scores[i] = (sh, wr, ann, ec)
    if args.admit_order == "live":
        ranked_indices = sorted(
            range(len(labels)),
            key=lambda k: priority_scores.get(k, (0.0, 0.0, 0.0, 0.0)),
            reverse=True,
        )
    else:
        ranked_indices = list(range(len(labels)))
    # Top-1 only: pick the instrument with the highest annual return
    if metrics_list:

        def _ann_score(i: int) -> Tuple[float, float]:
            met = metrics_list[i] if i < len(metrics_list) else {}
            ann = float(met.get("ann_return", 0.0) or 0.0)
            total = float(met.get("total_return", 0.0) or 0.0)
            return (ann, total)

        i_top = max(range(len(labels)), key=_ann_score)
    else:
        i_top = 0
    top_label = labels[i_top]
    ret_top1 = pd.Series(M[i_top, :], index=all_idx, name=f"top1:{top_label}")

    # Equal-weight (across all instruments; inactive yields 0 return)
    if M.shape[0] == 1:
        ret_eq = pd.Series(M[0, :], index=all_idx, name="equal_weight")
    else:
        ret_eq = pd.Series(M.mean(axis=0), index=all_idx, name="equal_weight")

    # Take-all with risk cap
    base = float(args.base_risk)
    cap = float(args.risk_cap)
    active_counts = A.sum(axis=0).astype(float)  # per day
    with np.errstate(divide="ignore", invalid="ignore"):
        scale = np.minimum(
            1.0, np.where(active_counts > 0, cap / (active_counts * base), 0.0)
        )
        scale = np.nan_to_num(scale, nan=0.0, posinf=1.0, neginf=0.0)
    ret_takeall = pd.Series(M.sum(axis=0) * scale, index=all_idx, name="take_all_cap")

    # Take-all with no-resize-skip (capacity-limited admissions, no proportional scaling)
    ret_nors = None
    nors_meta = None
    if args.no_resize_skip:
        N, T = M.shape
        # Max concurrent trades permitted by cap at base risk
        k_max = int(np.floor(cap / base)) if base > 0 else 0
        allowed = np.zeros(N, dtype=bool)
        prev_active = np.zeros(N, dtype=bool)
        ret_vals = np.zeros(T, dtype=float)
        max_conc = 0
        days_at_cap = 0
        skipped_entries = 0
        # Precompute priority rank (lower is higher priority)
        priority_rank: Dict[int, int] = {
            idx: rank for rank, idx in enumerate(ranked_indices)
        }
        for t in range(T):
            active_t = A[:, t]
            # Keep only those still active
            allowed = np.logical_and(allowed, active_t)
            # New entrants today = now active but were inactive yesterday
            new_ents = np.where(np.logical_and(active_t, np.logical_not(prev_active)))[
                0
            ]
            # Sort by live-like priority when requested
            if len(new_ents) > 1 and args.admit_order == "live":
                new_ents = sorted(
                    list(new_ents), key=lambda i: priority_rank.get(i, 1_000_000)
                )
            # Admit up to capacity
            capacity_left = max(k_max - int(allowed.sum()), 0)
            if capacity_left > 0 and len(new_ents) > 0:
                # deterministic order: by original index (ranked by winners order)
                to_admit = new_ents[:capacity_left]
                allowed[to_admit] = True
                skipped = max(len(new_ents) - capacity_left, 0)
                skipped_entries += skipped
            else:
                # No capacity left; all new entrants skipped today
                skipped_entries += len(new_ents)
            # Portfolio return is sum of allowed constituents (no resizing)
            if allowed.any():
                ret_vals[t] = float(M[allowed, t].sum())
            # Bookkeeping
            conc = int(allowed.sum())
            max_conc = max(max_conc, conc)
            if conc >= k_max and k_max > 0:
                days_at_cap += 1
            # roll prev_active
            prev_active = active_t.copy()

        ret_nors = pd.Series(ret_vals, index=all_idx, name="take_all_no_resize_skip")
        nors_meta = {
            "k_max": int(k_max),
            "max_concurrent": int(max_conc),
            "pct_days_at_capacity": round(
                100.0 * (days_at_cap / float(T)) if T > 0 else 0.0, 2
            ),
            "skipped_entries": int(skipped_entries),
        }

    # Take-all with cash mode (reserve fixed cash per trade; reject if insufficient)
    ret_cash = None
    cash_meta = None
    if args.cash_mode:
        ret_cash, cash_meta = _cash_mode_portfolio(
            M,
            A,
            all_idx,
            cash_per_trade=float(args.cash_per_trade),
            ranked_indices=ranked_indices,
            epics=[label_to_epic.get(label, "") for label in labels],
            max_concurrent_trades=args.max_concurrent_trades,
            max_concurrent_crypto_trades=args.max_concurrent_crypto_trades,
        )

    # Metrics
    m_top1 = _metrics_from_returns(ret_top1)
    m_eq = _metrics_from_returns(ret_eq)
    m_all = _metrics_from_returns(ret_takeall)
    m_nors = _metrics_from_returns(ret_nors) if ret_nors is not None else None
    m_cash = _metrics_from_returns(ret_cash) if ret_cash is not None else None

    # Buy & Hold benchmark for the same top instrument (forward window only)
    top_epic = (
        label_to_epic.get(top_label) or top1.get("epic") or top1.get("instrument_epic")
    )
    bh_rets = _buy_and_hold_forward(
        top_epic, args.back, args.forward, args.debug, forward_end_dt=forward_end_dt
    )
    m_bh = _metrics_from_returns(bh_rets)

    # Buy & Hold for all instruments in the filtered universe (unique by epic)
    bh_universe: List[Dict[str, Any]] = []
    seen_epics = set()
    for r in winners_sorted:
        epic_i = r.get("epic") or r.get("instrument_epic")
        if not epic_i or epic_i in seen_epics:
            continue
        seen_epics.add(epic_i)
        label_i = (
            r.get("instrument_symbol")
            or r.get("symbol")
            or r.get("instrument_name")
            or r.get("name")
            or r.get("epic")
            or "?"
        )
        bh_i = _buy_and_hold_forward(
            epic_i, args.back, args.forward, args.debug, forward_end_dt=forward_end_dt
        )
        if bh_i is None or bh_i.empty:
            continue
        m_i = _metrics_from_returns(bh_i)
        bh_universe.append(
            {
                "instrument": label_i,
                "epic": epic_i,
                "ann_return_pct": round(100.0 * m_i.get("ann_return", 0.0), 2),
                "sharpe": round(m_i.get("sharpe", 0.0), 3),
                "max_dd_pct": round(100.0 * m_i.get("max_dd", 0.0), 2),
                "total_return_pct": round(100.0 * m_i.get("total_return", 0.0), 2),
                "best_day_pct": round(100.0 * m_i.get("max_day", 0.0), 2),
                "worst_day_pct": round(100.0 * m_i.get("min_day", 0.0), 2),
            }
        )

    def _fmt(m: dict) -> dict:
        return {
            "ann_return_pct": round(100.0 * m.get("ann_return", 0.0), 2),
            "sharpe": round(m.get("sharpe", 0.0), 3),
            "max_dd_pct": round(100.0 * m.get("max_dd", 0.0), 2),
            "total_return_pct": round(100.0 * m.get("total_return", 0.0), 2),
            "best_day_pct": round(100.0 * m.get("max_day", 0.0), 2),
            "worst_day_pct": round(100.0 * m.get("min_day", 0.0), 2),
        }

    vse_rows: List[Dict[str, Any]] = []
    for lbl, sr, _active, _meta in series:
        row = {
            "instrument": lbl,
            "epic": label_to_epic.get(lbl),
        }
        row.update(_fmt(_metrics_from_returns(sr)))
        meta_vals = meta_map.get(lbl, {}) or {}
        if "gslo_min_stop_pct" in meta_vals:
            try:
                row["gslo_min_stop_pct"] = float(meta_vals["gslo_min_stop_pct"])
            except Exception:
                pass
        elif gslo_map:
            val = gslo_map.get(label_to_epic.get(lbl))
            if val is not None:
                try:
                    row["gslo_min_stop_pct"] = float(val)
                except Exception:
                    pass
        if "gslo_premium_paid" in meta_vals:
            try:
                row["gslo_premium_paid"] = float(meta_vals["gslo_premium_paid"])
            except Exception:
                pass
        if "gslo_premium_trades" in meta_vals:
            try:
                row["gslo_premium_trades"] = int(meta_vals["gslo_premium_trades"])
            except Exception:
                pass
        # Surface basic trade stats when available
        if "trades" in meta_vals:
            try:
                row["trades"] = int(meta_vals["trades"])
            except Exception:
                pass
        if "win_ratio" in meta_vals:
            try:
                row["win_ratio"] = float(meta_vals["win_ratio"])
            except Exception:
                pass
        if "blocked_signal_resets" in meta_vals:
            try:
                row["blocked_signal_resets"] = int(meta_vals["blocked_signal_resets"])
            except Exception:
                pass
        if "signal_block_prev_bar_opposite" in meta_vals:
            row["signal_block_prev_bar_opposite"] = bool(
                meta_vals["signal_block_prev_bar_opposite"]
            )
        for key in (
            "historical_parameter_epochs",
            "historical_parameter_sets",
            "historical_parameter_epochs_used",
            "history_first_activation",
            "history_last_activation",
        ):
            if key in meta_vals:
                row[key] = meta_vals[key]
        vse_rows.append(row)

    out = {
        "config": {
            "back": args.back,
            "forward": args.forward,
            "risk_cap": args.risk_cap,
            "base_risk": args.base_risk,
            "n_instruments": int(M.shape[0]),
            "cash_per_trade": float(args.cash_per_trade),
            "max_concurrent_trades": int(args.max_concurrent_trades),
            "max_concurrent_crypto_trades": int(args.max_concurrent_crypto_trades),
            "reset_blocked_signals": bool(args.reset_blocked_signals),
            "signal_block_prev_bar_opposite": bool(args.signal_block),
            "instrument_gate": args.instrument_gate,
            "historical_strategies": bool(args.historical_strategies),
            "strategy_history": (
                args.strategy_history if args.historical_strategies else None
            ),
            "vse_end_leg_exit": bool(args.vse_end_leg_exit),
            "vse_end_leg_tf": str(args.vse_end_leg_tf),
            "vse_end_leg_mode": str(args.vse_end_leg_mode),
        },
        # Per-instrument VSE stats over the forward window (no portfolio mixing)
        "vse_universe": vse_rows,
        "top1_only": {
            "instrument": top_label,
            **_fmt(m_top1),
        },
        "equal_weight": _fmt(m_eq),
        "take_all_risk_cap": _fmt(m_all),
        **(
            {"take_all_no_resize_skip": {**_fmt(m_nors), **(nors_meta or {})}}
            if m_nors is not None
            else {}
        ),
        **(
            {"take_all_cash_skip": {**_fmt(m_cash), **(cash_meta or {})}}
            if m_cash is not None
            else {}
        ),
        "buy_and_hold_top1": {
            "instrument": top_label,
            **_fmt(m_bh),
        },
        "buy_and_hold_universe": bh_universe,
    }
    if args.emit_series and ret_cash is not None:
        try:
            out["take_all_cash_skip"]["daily_return_index"] = [
                str(pd.Timestamp(ts).isoformat()) for ts in ret_cash.index
            ]
            out["take_all_cash_skip"]["daily_returns"] = [
                float(v) for v in ret_cash.astype(float).tolist()
            ]
        except Exception:
            pass

    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
