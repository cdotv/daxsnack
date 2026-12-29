# core/management/commands/setup_of_the_day.py
# ---------------------------------------------------------------------
# Django management command + shared helpers used by backtest_all.py
#
# Provides:
#   - build_instrument_universe()        -> List[dict]
#   - fetch_last_n_day_candles()         -> pd.DataFrame with OHLCV
#   - Command: finds the “Setup of the Day” using data/best_strategies.json
#
# Notes:
#   • Uses capital.com REST:
#       GET /api/v1/prices/{epic}?resolution=DAY&max=N
#     with headers from core.capital_auth.get_token_headers()
#   • OHLC is mid of bid/ask. Volume = lastTradedVolume
#   • “Trading days” == consecutive candles returned by API (markets handle closures)
#
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone, timedelta

try:  # Python 3.9+
    from zoneinfo import ZoneInfo  # type: ignore
except Exception:  # pragma: no cover
    ZoneInfo = None  # type: ignore
from typing import List, Dict, Any, Optional, Tuple

import pandas as pd
from core.input_validation import data_file, candle_root, instrument_code
from core.broker_url import broker_url
import requests

try:
    # Django command boilerplate is optional; file also serves as helper lib
    from django.core.management.base import BaseCommand  # type: ignore
    from django.core.mail import EmailMultiAlternatives  # type: ignore
    from django.conf import settings as dj_settings  # type: ignore
except Exception:
    BaseCommand = object  # type: ignore
    dj_settings = None  # type: ignore

from core.capital_auth import (
    get_token_headers,
    get_token_headers_with_retry,
    CAPITAL_BASE,
)
from core.mail_delivery import build_subscriber_message
from core.strategies import get_registry
from core.subscription_tokens import build_unsubscribe_link
from core.strategies.vse_deterministic_filters import (
    apply_vse_filter_defaults,
    htf_trend_allows,
    regime_filter_allows,
)
from tools.vse_policy_support import (
    apply_vse_touch_hourly_runtime_if_available,
    build_vse_scored_frame,
    score_setup_candidate,
    vse_setup_score_bars,
)

CAPITAL_API_BASE = CAPITAL_BASE
MIN_SETUP_SHARPE = 1.0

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


def _is_crypto_epic(epic: Optional[str], symbol: Optional[str] = None) -> bool:
    ep = (str(epic or "")).upper()
    if ep in CRYPTO_EPICS:
        return True
    sym = (symbol or "").strip().lower()
    return sym.startswith(("btc/", "eth/", "doge/", "uni/", "dot/", "sol/", "xrp/"))


# ---------------------------------------------------------------------
# helpers (shared with backtest_all)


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


def build_instrument_universe(
    path: str = "data/manual_instruments.json",
) -> List[Dict[str, Any]]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    # normalize
    out: List[Dict[str, Any]] = []
    for row in data:
        sym = row.get("symbol")
        epic = row.get("epic")
        name = row.get("name", sym)
        if not sym or not epic:
            continue
        tv_symbol = row.get("tv_symbol") or row.get("tvSymbol") or row.get("tv")
        item = {"symbol": sym, "name": name, "epic": epic}
        if tv_symbol:
            item["tv_symbol"] = tv_symbol
        out.append(item)
    return out


def _mid(px: Optional[dict]) -> Optional[float]:
    if not isinstance(px, dict):
        return None
    b = px.get("bid")
    a = px.get("ask")
    if b is None and a is None:
        return None
    if b is None:
        return float(a)
    if a is None:
        return float(b)
    return (float(a) + float(b)) / 2.0


def _parse_prices_to_df(prices: List[Dict[str, Any]]) -> pd.DataFrame:
    rows = []
    for p in prices:
        ts = p.get("snapshotTimeUTC") or p.get("snapshotTime")
        if not ts:
            # Capital may also have snapshotTime in local; prefer UTC when present
            continue
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            # fallback naive UTC
            dt = datetime.strptime(ts.split(".")[0], "%Y-%m-%dT%H:%M:%S").replace(
                tzinfo=timezone.utc
            )

        # Extract mid plus bid/ask extremes for side-aware logic
        op = p.get("openPrice") or {}
        hp = p.get("highPrice") or {}
        lp = p.get("lowPrice") or {}
        cp = p.get("closePrice") or {}

        def _num(x):
            try:
                return float(x)
            except Exception:
                return None

        row = {
            "open": _mid(op),
            "high": _mid(hp),
            "low": _mid(lp),
            "close": _mid(cp),
            "volume": float(p.get("lastTradedVolume") or 0.0),
            # Optional side-aware columns (persisted when present)
            "open_bid": _num((op or {}).get("bid")),
            "open_ask": _num((op or {}).get("ask")),
            "high_bid": _num((hp or {}).get("bid")),
            "high_ask": _num((hp or {}).get("ask")),
            "low_bid": _num((lp or {}).get("bid")),
            "low_ask": _num((lp or {}).get("ask")),
            "close_bid": _num((cp or {}).get("bid")),
            "close_ask": _num((cp or {}).get("ask")),
        }
        # ensure none missing for OHLC
        if any(v is None for v in (row["open"], row["high"], row["low"], row["close"])):
            continue
        rows.append((dt, row))

    if not rows:
        return pd.DataFrame()

    rows.sort(key=lambda x: x[0])
    idx = [dt for dt, _ in rows]
    data = [r for _, r in rows]
    df = pd.DataFrame(data, index=pd.DatetimeIndex(idx, name="date"))
    # drop duplicates by index (just in case)
    df = df[~df.index.duplicated(keep="last")]
    return df


def _repo_root() -> str:
    """Return absolute path to repository root (based on this file location)."""
    here = os.path.abspath(os.path.dirname(__file__))
    # core/management/commands -> repo root
    root = os.path.abspath(os.path.join(here, os.pardir, os.pardir, os.pardir))
    return root


_GSLO_MIN_STOP_PATH = os.path.join(_repo_root(), "data", "gslo_min_stop.json")
_GSLO_MIN_STOP_CACHE: Optional[Dict[str, float]] = None


def _load_gslo_min_stop_map() -> Dict[str, float]:
    """Load cached GSLO minimum stop distances (percentage) per epic."""
    global _GSLO_MIN_STOP_CACHE
    if _GSLO_MIN_STOP_CACHE is not None:
        return dict(_GSLO_MIN_STOP_CACHE)
    data: Dict[str, float] = {}
    try:
        path = _GSLO_MIN_STOP_PATH
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    try:
                        val = float(v)
                        if math.isfinite(val) and val > 0:
                            data[str(k).upper()] = val
                    except Exception:
                        continue
    except Exception:
        data = {}
    _GSLO_MIN_STOP_CACHE = dict(data)
    return dict(data)


def _get_gslo_min_stop_pct(epic: Optional[str]) -> Optional[float]:
    if not epic:
        return None
    ep = str(epic).upper()
    return _load_gslo_min_stop_map().get(ep)


def _persist_gslo_min_stop_pct(epic: Optional[str], pct: Optional[float]) -> None:
    """Persist broker-reported GSLO min stop distance (percentage) for an epic."""
    global _GSLO_MIN_STOP_CACHE
    if not epic or pct is None:
        return
    try:
        val = float(pct)
        if not math.isfinite(val) or val <= 0:
            return
    except Exception:
        return
    ep = str(epic).upper()
    current = _load_gslo_min_stop_map()
    if abs(current.get(ep, 0.0) - val) < 1e-12:
        return
    current[ep] = val
    tmp_path = _GSLO_MIN_STOP_PATH + ".tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(current, f, indent=2, sort_keys=True)
        os.replace(tmp_path, _GSLO_MIN_STOP_PATH)
        _GSLO_MIN_STOP_CACHE = dict(current)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass


def _with_gslo_min_stop(epic: Optional[str], params: Dict[str, Any]) -> Dict[str, Any]:
    # Keep the resolved regime filter explicit. ER is the migration fallback
    # until each epic is re-optimized into a concrete regime family.
    out = apply_vse_filter_defaults(params or {})

    pct = _get_gslo_min_stop_pct(epic)
    if pct is not None:
        out["gslo_min_stop_pct"] = float(pct)
    return out


def _remove_unsubscribe_paragraphs(html: str) -> str:
    """Visit each plain-text paragraph once, including malformed input."""

    def keep(match):
        text = match.group(1).casefold()
        return "" if "unsubscribe" in text or "abmelden" in text else match.group(0)

    return re.sub(r"<p\b[^<>]*>([^<]*)</p>", keep, html, flags=re.IGNORECASE)


def _candles_cache_path(epic: str, resolution: str = "DAY") -> str:
    """Build path for cached daily candles CSV (data/candles/<epic>_<res>.csv)."""
    base = os.path.join(_repo_root(), "data", "candles")
    fname = f"{instrument_code(epic)}_{instrument_code(resolution)}.csv"
    return os.path.join(base, fname)


def _candles_cache_repo_roots() -> list[str]:
    """Return candidate repo roots that may contain candle caches.

    The work repo and live repo can diverge in cache depth. Prefer the current
    repo for overlapping rows, but allow sibling repos to fill historical gaps
    so gate/setup runs do not fail just because one checkout has a shallower
    local cache.
    """
    roots: list[str] = []
    seen: set[str] = set()

    def _add_root(path: Optional[str]) -> None:
        if not path:
            return
        try:
            norm = candle_root(path)
        except Exception:
            return
        if norm in seen:
            return
        seen.add(norm)
        roots.append(norm)

    _add_root(_repo_root())

    extra_roots = os.environ.get("DAXSNACK_EXTRA_CANDLE_REPO_ROOTS", "")
    for raw in (extra_roots or "").split(os.pathsep):
        raw = raw.strip()
        if raw:
            _add_root(raw)
    return roots


def _read_candles_cache_file(path: str, *, roots=()) -> pd.DataFrame:
    try:
        path = data_file(path, ".csv", candle_roots=roots)
        if not os.path.exists(path):
            return pd.DataFrame()
        df = pd.read_csv(path, parse_dates=["date"])  # type: ignore
        df["date"] = pd.to_datetime(
            df["date"], utc=True, errors="coerce"
        ).dt.tz_convert(None)
        df = df.set_index("date")
        base_cols = ["open", "high", "low", "close", "volume"]
        for c in base_cols:
            if c not in df.columns:
                return pd.DataFrame()
        df = _clean_candles_cache_frame(df, base_cols=base_cols)
        df = df[~df.index.duplicated(keep="last")]
        return df.sort_index()
    except Exception:
        return pd.DataFrame()


def _clean_candles_cache_frame(
    df: pd.DataFrame, *, base_cols: List[str]
) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if not isinstance(out.index, pd.DatetimeIndex):
        if "date" not in out.columns:
            return pd.DataFrame()
        out["date"] = pd.to_datetime(
            out["date"], utc=True, errors="coerce"
        ).dt.tz_convert(None)
        out = out.set_index("date")
    out.index = pd.to_datetime(out.index, utc=True, errors="coerce")
    try:
        out.index = out.index.tz_convert(None)
    except Exception:
        pass
    out = out[~out.index.isna()].copy()
    missing = [c for c in base_cols if c not in out.columns]
    if missing:
        return pd.DataFrame()
    for col in base_cols:
        out[col] = pd.to_numeric(out[col], errors="coerce")
    out = out.dropna(subset=base_cols)
    if out.empty:
        return pd.DataFrame()
    out.index = pd.DatetimeIndex(out.index, name="date")
    return out


def _load_candles_cache(epic: str, resolution: str = "DAY") -> pd.DataFrame:
    """Load cached candles if available.

    Returns a DataFrame with DatetimeIndex named 'date'.
    Must contain base columns [open, high, low, close, volume].
    May also include optional bid/ask columns: open_bid/open_ask, high_bid/high_ask,
    low_bid/low_ask, close_bid/close_ask.
    Empty DataFrame if no cache.
    """
    combined: Optional[pd.DataFrame] = None
    try:
        roots = _candles_cache_repo_roots()
        for repo_root in roots:
            path = os.path.join(
                repo_root,
                "data",
                "candles",
                f"{instrument_code(epic)}_{instrument_code(resolution)}.csv",
            )
            df = _read_candles_cache_file(path, roots=roots)
            if df is None or df.empty:
                continue
            if combined is None or combined.empty:
                combined = df.copy()
            else:
                # Keep the current repo's overlapping rows authoritative, but
                # fill missing dates/columns from alternate local caches.
                combined = combined.combine_first(df)
        if combined is None or combined.empty:
            return pd.DataFrame()
        combined = combined[~combined.index.duplicated(keep="last")]
        return combined.sort_index()
    except Exception:
        return pd.DataFrame()


def _merge_with_cache(
    epic: str, df_new: pd.DataFrame, resolution: str = "DAY"
) -> pd.DataFrame:
    """Merge newly fetched candles with any cached candles, returning a union.

    De-duplicates by timestamp and sorts ascending.
    """
    try:
        old = _load_candles_cache(epic, resolution)
        if old is None or old.empty:
            out = df_new.copy() if df_new is not None else pd.DataFrame()
        else:
            if df_new is None or df_new.empty:
                out = old
            else:
                out = pd.concat([old, df_new])
        if out is None or out.empty:
            return pd.DataFrame()
        if not isinstance(out.index, pd.DatetimeIndex):
            # try to recover if a 'date' column exists
            if "date" in out.columns:
                out["date"] = pd.to_datetime(
                    out["date"], utc=True, errors="coerce"
                ).dt.tz_convert(None)
                out = out.set_index("date")
            else:
                return pd.DataFrame()
        out.index = pd.DatetimeIndex(out.index, name="date")
        out = out[~out.index.duplicated(keep="last")]
        return out.sort_index()
    except Exception:
        return df_new if df_new is not None else pd.DataFrame()


def _required_history_for_strategy(strat_nm: str) -> int:
    """Return the minimum bars required for a strategy to evaluate reliably.

    Volume Second Entry uses WMA(200) and swing detection. Provide a cushion above 200
    so the moving average is fully formed and recent swings are visible.
    """
    name = (strat_nm or "").strip().lower()
    if name == "volume second entry":
        return 260
    # default recent-history window for simpler strategies
    return 60


def _strategy_param_overrides(
    strat_nm: str, *, epic: Optional[str] = None, symbol: Optional[str] = None
) -> Dict[str, Any]:
    """
    Return per-strategy, per-instrument parameter overrides for forward evaluation.

    This allows us to bake in best-performing parameters discovered offline.
    """
    s = (strat_nm or "").strip().lower()
    ep = (epic or "").strip().upper() if epic else None
    sym = (symbol or "").strip().lower() if symbol else None

    # Optional JSON overlay to allow automated updates without code edits.
    # File format example (keys are case-insensitive for strategy name, epics uppercase):
    # {
    #   "volume second entry": {
    #     "BTCUSD": { ... params ... },
    #     "SILVER": { ... }
    #   }
    # }
    try:
        overlay_path = os.path.join(_repo_root(), "data", "overrides_custom.json")
        if os.path.exists(overlay_path) and os.path.getsize(overlay_path) > 0:
            with open(overlay_path, "r", encoding="utf-8") as f:
                overlay = json.load(f)
            if isinstance(overlay, dict):
                # Support a couple of common casings of the strategy key
                cand = (
                    overlay.get(s)
                    or overlay.get((strat_nm or "").strip())
                    or overlay.get((strat_nm or "").strip().lower())
                )
                if isinstance(cand, dict) and ep and isinstance(cand.get(ep), dict):
                    return _with_gslo_min_stop(ep, dict(cand[ep]))  # type: ignore[index]
    except Exception:
        pass

    # Volume Second Entry: tuned params per-instrument (from back/forward sweep)
    if s == "volume second entry":
        # NOTE: Risk is not overridden here; default risk_pct=0.01 in strategy will be used.
        # Winners for breakout=True and require_positive_for_exits=True (ranked by forward return)
        # US Cocoa
        if ep == "USCOCOA" or (sym and "cocoa" in sym):
            # Updated (exhaustive sweep winner for USCOCOA)
            params = {
                "wma_period": 32,
                "vol_exit_mode": "avg20",
                "vol_exit_factor": 1.1,
                "max_hold_days": 4,
                "require_positive_for_exits": False,
                "require_break_pullback_extreme": True,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "enforce_color_swings": False,
                "disable_min_first_swing": True,
                "exit_on_color_reversal": False,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": True,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 15.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.1,
            }
            return _with_gslo_min_stop(ep, params)
        # US Cotton — overrides from find_best_by_sharpe (validated)
        if ep == "USCOTTON" or (sym and "cotton" in sym):
            params = {
                "collect_equity_metrics": True,
                "skip_weekends": True,
                "enforce_color_swings": True,
                "wma_period": 60,
                "max_hold_days": 4,
                "vol_exit_mode": "avg20",
                "vol_exit_factor": 1.1,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": False,
                "require_positive_for_exits": False,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "exit_on_color_reversal": False,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 0.0,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }
            return _with_gslo_min_stop(ep, params)
        # Coffee Arabica — updated to latest validated parameters
        if ep == "COFFEEARABICA" or (sym and "coffee" in sym):
            params = {
                "collect_equity_metrics": True,
                "skip_weekends": True,
                "enforce_color_swings": True,
                "wma_period": 20,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.5,
                "max_hold_days": 5,
                "require_positive_for_exits": True,
                "require_break_pullback_extreme": True,
                "trailing_stop_extreme": True,
                "trailing_start_delay_bars": 0,
                "disable_min_first_swing": False,
                "exit_on_color_reversal": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.25,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
            }
            return _with_gslo_min_stop(ep, params)

        # Silver
        if ep == "SILVER" or (sym and "silver" in sym):
            # Updated (exhaustive sweep winner):
            #  - WMA=45, Hold=1, exit vs entry-volume, factor=1.0
            #  - Require pullback breakout, enforce color swings
            #  - No trailing stop; ATR widening off; entry-volume filter high_vs_avg
            params = {
                "wma_period": 45,
                "max_hold_days": 1,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.0,
                "require_positive_for_exits": True,
                "require_break_pullback_extreme": True,
                "enforce_color_swings": True,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                # Entry-day volume filter: prefer high vs trailing average
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
                # Gates/ATR (explicit for clarity)
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 0.0,
                # Exit nuances
                "exit_on_color_reversal": False,
                "require_exit_same_color": False,
            }
            return _with_gslo_min_stop(ep, params)
        # Copper — override from latest find_best_by_sharpe (validated)
        if ep == "COPPER" or (sym and "copper" in sym):
            return {
                "adx_period": 14,
                "collect_equity_metrics": True,
                "disable_min_first_swing": False,
                "enforce_color_swings": False,
                "entry_requires_small_body": False,
                "entry_small_body_frac_of_avg_range": 0.35,
                "entry_small_body_lookback": 20,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
                "exit_on_color_reversal": False,
                "max_hold_days": 1,
                "min_adx": 15.0,
                "min_wma_slope_bps_per_bar": 0.0,
                "require_break_pullback_extreme": True,
                "require_exit_same_color": False,
                "require_positive_for_exits": True,
                "skip_weekends": True,
                "stop_atr_mult": 0.0,
                "stop_atr_period": 14,
                "trailing_start_delay_bars": 0,
                "trailing_stop_extreme": False,
                "trailing_update_anchor_body": False,
                "trailing_update_requires_full_body_and_entry_color": False,
                "vol_exit_delay_days": 0,
                "vol_exit_factor": 1.0,
                "vol_exit_mode": "entry",
                "wma_period": 200,
                "wma_slope_lookback": 0,
            }
        # Oil Crude (WTI) — updated to latest best-by-Sharpe params
        if ep == "OIL_CRUDE" or (sym and "oil - crude" in sym.lower()):
            return {
                "wma_period": 100,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.0,
                "max_hold_days": 1,
                "require_positive_for_exits": True,
                "require_break_pullback_extreme": True,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "enforce_color_swings": False,
                # Additional gates/exits per latest search
                "collect_equity_metrics": True,
                "skip_weekends": True,
                "disable_min_first_swing": True,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 10,
                "min_wma_slope_bps_per_bar": 0.25,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }
        # VIX (Volatility Index) — updated to latest best-by-Sharpe (exhaustive) run
        if ep == "VIX" or (sym and sym.lower() == "vix"):
            return {
                "collect_equity_metrics": True,
                "skip_weekends": True,
                "enforce_color_swings": True,
                "wma_period": 80,
                "max_hold_days": 4,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.2,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": True,
                "require_positive_for_exits": True,
                "trailing_stop_extreme": False,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 1,
                "adx_period": 14,
                "min_adx": 25.0,
                "wma_slope_lookback": 20,
                "min_wma_slope_bps_per_bar": 1.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.1,
            }

        # Gold — updated to latest validated parameters from vse_find_best_by_sharpe
        if ep == "GOLD" or (sym and "gold" in sym):
            return {
                "wma_period": 40,
                "max_hold_days": 5,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": False,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.1,
                "vol_exit_delay_days": 0,
                "require_positive_for_exits": True,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "enforce_color_swings": True,
                # Gates off
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                # ATR widening off
                "stop_atr_mult": 0.0,
                "stop_atr_period": 14,
                # Entry volume filter disabled per best run
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
                # Exit nuances
                "exit_on_color_reversal": False,
                "require_exit_same_color": False,
            }

        # Palladium — updated to latest vse_find_best_by_sharpe (exhaustive, days ~1000)
        if ep == "PALLADIUM" or (sym and "palladium" in sym):
            return {
                "skip_weekends": True,
                "collect_equity_metrics": True,
                "enforce_color_swings": True,
                "wma_period": 20,
                "max_hold_days": 3,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.1,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": True,
                "require_positive_for_exits": True,
                "trailing_stop_extreme": False,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": True,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 0.0,
                "entry_volume_filter_mode": "low_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # Platinum — updated to latest vse_find_best_by_sharpe (exhaustive, days ~1000)
        if ep == "PLATINUM" or (sym and "platinum" in sym):
            return {
                "skip_weekends": True,
                "collect_equity_metrics": True,
                "enforce_color_swings": False,
                "wma_period": 20,
                "max_hold_days": 2,
                "vol_exit_mode": "none",
                "vol_exit_factor": 1.0,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": False,
                "require_positive_for_exits": True,
                "trailing_stop_extreme": True,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 2,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 20,
                "min_wma_slope_bps_per_bar": 0.5,
                "stop_atr_period": 14,
                "stop_atr_mult": 0.0,
                "entry_volume_filter_mode": "low_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # Aluminum — updated to latest vse_find_best_by_sharpe (exhaustive, days ~1000)
        if ep == "ALUMINUM" or (sym and ("aluminum" in sym or "aluminium" in sym)):
            return {
                "skip_weekends": True,
                "collect_equity_metrics": True,
                "enforce_color_swings": True,
                "wma_period": 20,
                "max_hold_days": 3,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.1,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": False,
                "require_positive_for_exits": True,
                "trailing_stop_extreme": False,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": True,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 1,
                "adx_period": 14,
                "min_adx": 25.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # Uniswap (UNI) — updated to latest best-by-Sharpe run (days ~500)
        if ep == "UNIUSD" or (sym and ("uniusd" in sym or "uniswap" in sym)):
            return {
                "wma_period": 60,
                "vol_exit_mode": "avg20",
                "vol_exit_factor": 1.2,
                "max_hold_days": 5,
                "require_positive_for_exits": False,
                "require_break_pullback_extreme": False,
                "enforce_color_swings": False,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "disable_min_first_swing": False,
                "exit_on_color_reversal": False,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": True,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 10,
                "min_wma_slope_bps_per_bar": 0.25,
                "stop_atr_period": 14,
                "stop_atr_mult": 0.5,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # US Tech 100 (US100) — updated to latest best-by-Sharpe run (days ~1000)
        if ep == "US100" or (sym and sym.lower() == "us100"):
            return {
                "wma_period": 120,
                "max_hold_days": 5,
                "vol_exit_mode": "avg20",
                "vol_exit_factor": 1.0,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": True,
                "require_positive_for_exits": True,
                "enforce_color_swings": False,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "exit_on_color_reversal": True,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 1,
                "adx_period": 14,
                "min_adx": 15.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # Switzerland 20 (SW20) — overrides from latest find_best_by_sharpe (validated)
        if ep == "SW20" or (sym and ("sw20" in sym or "switzerland" in sym)):
            return {
                "collect_equity_metrics": True,
                "skip_weekends": True,
                "enforce_color_swings": False,
                "wma_period": 150,
                "max_hold_days": 5,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.0,
                "disable_min_first_swing": False,
                "require_break_pullback_extreme": True,
                "require_positive_for_exits": False,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # US Dollar Index (DXY) — updated to latest vse_find_best_by_sharpe (exhaustive, days ~1000)
        if ep == "DXY" or (sym and sym.lower() == "dxy"):
            return {
                "skip_weekends": True,
                "collect_equity_metrics": True,
                "enforce_color_swings": True,
                "wma_period": 30,
                "max_hold_days": 2,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.5,
                "disable_min_first_swing": False,
                "require_break_pullback_extreme": False,
                "require_positive_for_exits": False,
                "trailing_stop_extreme": True,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 0.0,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # Russell 2000 (RTY) — refined overrides (vse_refine_RTY_d1000.json)
        if ep == "RTY" or (sym and "russell" in sym):
            params = {
                "skip_weekends": True,
                "collect_equity_metrics": True,
                "enforce_color_swings": True,
                "wma_period": 29,
                "max_hold_days": 1,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.0,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": False,
                "require_positive_for_exits": False,
                "trailing_stop_extreme": True,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "high_vs_avg",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.1,
            }
            return _with_gslo_min_stop(ep, params)

        # Japan 225 (J225) — updated to latest vse_find_best_by_sharpe (exhaustive, days ~1000)
        if ep == "J225":
            return {
                "skip_weekends": True,
                "collect_equity_metrics": True,
                "enforce_color_swings": False,
                "wma_period": 100,
                "max_hold_days": 4,
                "vol_exit_mode": "avg20",
                "vol_exit_factor": 1.5,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": True,
                "require_positive_for_exits": True,
                "trailing_stop_extreme": False,
                "exit_on_color_reversal": False,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 15.0,
                "wma_slope_lookback": 20,
                "min_wma_slope_bps_per_bar": 0.25,
                "stop_atr_period": 14,
                "stop_atr_mult": 0.0,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # Bitcoin (BTC) — updated to latest best-by-Sharpe run (days ~500)
        if (ep in {"BTCUSD", "BTCGBP", "BTCEUR"}) or (
            sym and sym.lower().startswith("btc/")
        ):
            return {
                "wma_period": 40,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.5,
                "max_hold_days": 5,
                "require_positive_for_exits": True,
                "require_break_pullback_extreme": True,
                "enforce_color_swings": False,
                "trailing_stop_extreme": False,
                "trailing_start_delay_bars": 0,
                "disable_min_first_swing": False,
                "exit_on_color_reversal": True,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 0,
                "min_wma_slope_bps_per_bar": 0.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

        # Dogecoin (DOGE) — overrides from latest vse_find_best_by_sharpe (exhaustive, days ~500)
        if ep == "DOGEUSD" or (sym and ("doge" in sym or "dogeusd" in sym)):
            return {
                "collect_equity_metrics": True,
                # Crypto: keep weekends
                "skip_weekends": False,
                "enforce_color_swings": False,
                "wma_period": 20,
                "max_hold_days": 4,
                "vol_exit_mode": "entry",
                "vol_exit_factor": 1.5,
                "disable_min_first_swing": True,
                "require_break_pullback_extreme": False,
                "require_positive_for_exits": True,
                "trailing_stop_extreme": True,
                "exit_on_color_reversal": True,
                "entry_requires_small_body": False,
                "entry_small_body_lookback": 20,
                "entry_small_body_frac_of_avg_range": 0.35,
                "trailing_start_delay_bars": 0,
                "trailing_update_requires_full_body_and_entry_color": False,
                "trailing_update_anchor_body": False,
                "require_exit_same_color": False,
                "vol_exit_delay_days": 0,
                "adx_period": 14,
                "min_adx": 0.0,
                "wma_slope_lookback": 10,
                "min_wma_slope_bps_per_bar": 1.0,
                "stop_atr_period": 14,
                "stop_atr_mult": 1.0,
                "entry_volume_filter_mode": "none",
                "entry_volume_lookback": 20,
                "entry_volume_multiplier": 1.0,
            }

    return _with_gslo_min_stop(ep, {})


def _save_candles_cache(
    epic: str, df: pd.DataFrame, resolution: str = "DAY", debug: bool = False
) -> None:
    """Append/merge fetched candles into a CSV cache for later reuse.

    The cache keeps a union of existing + new rows by timestamp index, sorted and de-duplicated.
    """
    try:
        if df is None or df.empty:
            return
        path = data_file(_candles_cache_path(epic, resolution), ".csv")
        os.makedirs(os.path.dirname(path), exist_ok=True)

        # Prepare new data (ensure schema). Preserve optional bid/ask extras if present.
        x = df.copy()
        base_cols = ["open", "high", "low", "close", "volume"]
        for col in base_cols:
            if col not in x.columns:
                raise ValueError(f"cache save missing required column: {col}")
        extras = [c for c in x.columns if c not in base_cols]
        # Ensure stable order: base first, then extras (if any)
        x = x[base_cols + extras]
        if not isinstance(x.index, pd.DatetimeIndex):
            # best effort
            if "date" in x.columns:
                x["date"] = pd.to_datetime(
                    x["date"], utc=True, errors="coerce"
                ).dt.tz_convert(None)
                x = x.set_index("date")
            else:
                return
        x.index = pd.to_datetime(x.index, utc=True, errors="coerce")
        try:
            x.index = x.index.tz_convert(None)
        except Exception:
            pass
        x = _clean_candles_cache_frame(x, base_cols=base_cols)
        if x.empty:
            return

        if os.path.exists(path):
            try:
                old = pd.read_csv(path, parse_dates=["date"])  # type: ignore
                old["date"] = pd.to_datetime(
                    old["date"], utc=True, errors="coerce"
                ).dt.tz_convert(None)
                old = old.set_index("date")
                old = _clean_candles_cache_frame(old, base_cols=base_cols)
                # Keep whatever columns exist; concat with new (union of columns)
            except Exception:
                old = pd.DataFrame(
                    columns=base_cols, index=pd.DatetimeIndex([], name="date")
                )
        else:
            old = pd.DataFrame(
                columns=base_cols, index=pd.DatetimeIndex([], name="date")
            )

        # Concatenate existing + new rows; skip empty frames to avoid pandas FutureWarning
        if old is None or old.empty:
            out = x
        elif x is None or x.empty:
            out = old
        else:
            out = pd.concat([old, x])
        out = _clean_candles_cache_frame(out, base_cols=base_cols)
        if out.empty:
            return
        out = out[~out.index.duplicated(keep="last")]
        out = out.sort_index()
        out.to_csv(path, index_label="date")
        if debug:
            try:
                first = out.index[0].isoformat()
                last = out.index[-1].isoformat()
                print(
                    f"[DBG] cached candles -> {path} (rows={len(out)}, first={first}, last={last})"
                )
            except Exception:
                print(f"[DBG] cached candles -> {path} (rows={len(out)})")
    except Exception as e:
        if debug:
            print(f"[DBG] cache save failed for {epic}: {e}")
        # do not raise; caching is best-effort


def fetch_last_n_day_candles(
    epic: str, token_headers: Dict[str, str], max_n: int = 450, debug: bool = False
) -> pd.DataFrame:
    """
    Pull last N daily candles from Capital prices endpoint (trading days).
    """
    url = broker_url(CAPITAL_API_BASE, "prices", epic)
    params = {"resolution": "DAY", "max": int(max_n)}
    if debug:
        print(f"[DBG] GET {url}?resolution=DAY&max={max_n}")

    r = requests.get(
        url, headers=token_headers, params=params, allow_redirects=False, timeout=30
    )
    if debug:
        print(f"[DBG] → status={r.status_code}, bytes={len(r.content)}")

    r.raise_for_status()
    data = r.json()
    prices = data.get("prices") or []
    if debug:
        print(f"[DBG] → prices returned: {len(prices)}")

    df = _parse_prices_to_df(prices)
    if debug and not df.empty:
        first = df.index[0].isoformat()
        last = df.index[-1].isoformat()
        print(f"[DBG] → parsed candles: {len(df)} (first={first}, last={last})")
    # Best-effort cache write for reuse by other commands/tools
    try:
        _save_candles_cache(epic, df, resolution="DAY", debug=debug)
    except Exception:
        pass
    return df


def _fetch_intraday_candles(
    epic: str,
    token_headers: Dict[str, str],
    resolution: str = "HOUR",
    max_n: int = 96,
    debug: bool = False,
) -> pd.DataFrame:
    """
    Fetch recent intraday candles to synthesize a partial daily bar (e.g., at 18:00 Berlin).
    Resolution examples: HOUR, MINUTE_15.
    """
    url = broker_url(CAPITAL_API_BASE, "prices", epic)
    params = {"resolution": resolution, "max": int(max_n)}
    if debug:
        print(f"[DBG] GET {url}?resolution={resolution}&max={max_n}")
    r = requests.get(
        url, headers=token_headers, params=params, allow_redirects=False, timeout=30
    )
    if debug:
        print(f"[DBG] → status={r.status_code}, bytes={len(r.content)}")
    r.raise_for_status()
    data = r.json()
    prices = data.get("prices") or []
    if debug:
        print(f"[DBG] → intraday prices returned: {len(prices)}")
    return _parse_prices_to_df(prices)


def _maybe_merge_partial_today(
    df_daily: pd.DataFrame,
    epic: str,
    headers: Dict[str, str],
    *,
    tz_name: str = "Europe/Berlin",
    intraday_resolution: str = "HOUR",
    debug: bool = False,
) -> pd.DataFrame:
    """
    If the last DAILY candle is older than 'today' in Europe/Berlin, fetch intraday bars
    for today and aggregate them into a partial daily bar appended as the latest row.
    """
    if df_daily is None or df_daily.empty:
        return df_daily

    try:
        tz = ZoneInfo(tz_name) if ZoneInfo else None
    except Exception:
        tz = None

    try:
        idx = df_daily.index
        if idx.tz is None:
            # Assume UTC if tz-naive
            df_daily.index = idx.tz_localize(timezone.utc)
            idx = df_daily.index
        last_local_date = idx.tz_convert(tz_name if tz else "UTC")[-1].date()
        today_local_date = (
            (datetime.now(tz or timezone.utc)).astimezone(tz or timezone.utc).date()
        )
    except Exception:
        # On any issue, bail out safely
        return df_daily

    if last_local_date >= today_local_date:
        return df_daily

    # Need to synthesize a partial daily bar for today using intraday
    try:
        intra = _fetch_intraday_candles(
            epic, headers, resolution=intraday_resolution, max_n=96, debug=debug
        )
    except Exception as e:
        if debug:
            print(f"[DBG] intraday fetch failed for {epic}: {e}")
        return df_daily

    if intra is None or intra.empty:
        return df_daily

    # Filter intraday rows to today (Europe/Berlin) and aggregate
    try:
        intra_idx_local = intra.index.tz_convert(tz_name if tz else "UTC")
        mask_today = pd.Series(
            [d.date() == today_local_date for d in intra_idx_local], index=intra.index
        )
        today_intra = intra[mask_today]
    except Exception:
        today_intra = intra.iloc[0:0]

    if today_intra.empty:
        return df_daily

    o = float(today_intra["open"].iloc[0])
    h = float(today_intra["high"].max())
    l = float(today_intra["low"].min())
    c = float(today_intra["close"].iloc[-1])
    v = float(today_intra["volume"].sum())
    dt_last = today_intra.index[-1]  # keep UTC ts so ordering is preserved

    # Optional side-aware aggregates for partial day (bid/ask extremes)
    def _agg_col(df, name, fn):
        try:
            if name in df.columns:
                s = df[name]
                if s is not None and len(s) > 0:
                    val = fn(s)
                    return float(val)
        except Exception:
            pass
        return None

    open_bid = _agg_col(today_intra, "open_bid", lambda s: s.iloc[0])
    open_ask = _agg_col(today_intra, "open_ask", lambda s: s.iloc[0])
    high_bid = _agg_col(today_intra, "high_bid", lambda s: s.max())
    high_ask = _agg_col(today_intra, "high_ask", lambda s: s.max())
    low_bid = _agg_col(today_intra, "low_bid", lambda s: s.min())
    low_ask = _agg_col(today_intra, "low_ask", lambda s: s.min())
    close_bid = _agg_col(today_intra, "close_bid", lambda s: s.iloc[-1])
    close_ask = _agg_col(today_intra, "close_ask", lambda s: s.iloc[-1])

    row = {"open": o, "high": h, "low": l, "close": c, "volume": v}
    if open_bid is not None:
        row["open_bid"] = open_bid
    if open_ask is not None:
        row["open_ask"] = open_ask
    if high_bid is not None:
        row["high_bid"] = high_bid
    if high_ask is not None:
        row["high_ask"] = high_ask
    if low_bid is not None:
        row["low_bid"] = low_bid
    if low_ask is not None:
        row["low_ask"] = low_ask
    if close_bid is not None:
        row["close_bid"] = close_bid
    if close_ask is not None:
        row["close_ask"] = close_ask

    partial = pd.DataFrame([row], index=pd.DatetimeIndex([dt_last], name="date"))

    # Append and drop possible duplicate index just in case
    out = pd.concat([df_daily, partial])
    out = out[~out.index.duplicated(keep="last")]
    if debug:
        try:
            first = out.index[0].isoformat()
            last = out.index[-1].isoformat()
            print(
                f"[DBG] +partial today merged: len={len(out)} (first={first}, last={last})"
            )
        except Exception:
            pass
    return out


# --- NEW: universe filtering --------------------------------------------------


def _parse_universe_terms(s: Optional[str]) -> List[str]:
    s = (s or "").strip()
    if not s:
        return []
    parts = re.split(r"[|,]", s)
    return [p.strip() for p in parts if p.strip()]


def _matches_universe(
    symbol: Optional[str], name: Optional[str], epic: Optional[str], terms: List[str]
) -> bool:
    if not terms:
        return True
    pool = []
    if symbol:
        pool.append(str(symbol))
    if name:
        pool.append(str(name))
    if epic:
        pool.append(str(epic))
    low = [p.lower() for p in pool]
    for t in terms:
        tl = t.lower()
        if any(tl in f for f in low):
            return True
    return False


def _load_instrument_gate(path: str, strat_nm: Optional[str] = None) -> Dict[str, Any]:
    """
    Load an optional instrument gate file.

    Expected format (single strategy):
      {
        "strategy": "volume second entry",
        "instruments": {"GOLD": {"enabled": true, ...}, ...}
      }
    Also supports a per-strategy mapping:
      {"volume second entry": {"instruments": {...}}}
    """
    if not path:
        return {}
    path = data_file(path)
    try:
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
        try:
            s = str(data.get("strategy") or "").strip().lower()
        except Exception:
            s = ""
        if strat_key and s and s != strat_key:
            return {}
    if isinstance(data.get("instruments"), dict):
        return data.get("instruments") or {}
    if strat_key and strat_key in data and isinstance(data[strat_key], dict):
        cand = data[strat_key]
        if isinstance(cand.get("instruments"), dict):
            return cand.get("instruments") or {}
        return cand
    return data


# ---------------------------------------------------------------------
# Django management command: “setup of the day”
#
# Uses data/best_strategies.json and re-evaluates each winner on the latest
# forward=1 window to pick the single best setup for the day.
#
def _normalize_scores(stats: Dict[str, Any]) -> Dict[str, Optional[float]]:
    win = stats.get("win_rate")
    if win is None:
        win = stats.get("win_ratio")
    if win is None:
        try:
            wins = stats.get("wins")
            trades = stats.get("trades")
            if isinstance(wins, int) and isinstance(trades, int) and trades > 0:
                win = float(wins) / float(trades)
        except Exception:
            pass
    ann = stats.get("ann_return")
    if ann is None:
        ann = stats.get("ann_return_pct")
    # Window scoring includes the first day's return against initial capital.
    # A true zero annual return must survive the legacy equity-curve fallback.
    if "equity_initial_capital" not in stats or ann is None:
        derived_ann = _annual_return_from_equity_stats(stats)
        if derived_ann is not None:
            try:
                ann_f = float(ann)
                if (not math.isfinite(ann_f)) or abs(ann_f) < 1e-12:
                    ann = derived_ann
            except (TypeError, ValueError):
                ann = derived_ann
    tpm = stats.get("tpm")
    # Sharpe may be present when collect_equity_metrics=True
    sharpe = stats.get("sharpe")
    return {
        "win_rate": float(win) if isinstance(win, (int, float)) else None,
        "ann_return": float(ann) if isinstance(ann, (int, float)) else None,
        "tpm": float(tpm) if isinstance(tpm, (int, float)) else None,
        "sharpe": float(sharpe) if isinstance(sharpe, (int, float)) else None,
    }


def _annual_return_from_equity_stats(stats: Dict[str, Any]) -> Optional[float]:
    index = stats.get("equity_index")
    equity = stats.get("equity_curve")
    if not index or not equity or len(index) != len(equity):
        return None
    try:
        idx = pd.DatetimeIndex([pd.Timestamp(x) for x in index])
    except Exception:
        idx = pd.Index(range(len(equity)))
    try:
        series = pd.Series([float(v) for v in equity], index=idx)
    except Exception:
        return None
    returns = (
        series.pct_change()
        .replace([float("inf"), float("-inf")], float("nan"))
        .dropna()
    )
    if len(returns) < 2:
        return None
    try:
        total = float((1.0 + returns).prod())
        annual = (total ** (252.0 / len(returns)) - 1.0) * 100.0
    except Exception:
        return None
    return float(annual)


def _apply_vse_touch_confirm_hourly_setup_runtime(
    epic: str,
    day_df: pd.DataFrame,
    run_kwargs: Dict[str, Any],
) -> Tuple[Dict[str, Any], bool, Optional[str]]:
    out, applied = apply_vse_touch_hourly_runtime_if_available(epic, day_df, run_kwargs)
    if applied:
        return out, True, None
    return out, False, "hourly_touch_confirm_missing"


def _align_vse_daily_frame_to_touch_hourly_coverage(
    epic: str,
    day_df: pd.DataFrame,
) -> Tuple[pd.DataFrame, int, Optional[pd.Timestamp]]:
    try:
        from tools.vse_touch_confirm_support import (
            trim_daily_df_to_touch_hourly_coverage,
        )
    except Exception:
        return day_df, 0, None
    try:
        return trim_daily_df_to_touch_hourly_coverage(epic, day_df)
    except Exception:
        return day_df, 0, None


def _build_vse_recent_overlay_setup_summary(
    epic: str,
    df: pd.DataFrame,
    *,
    runner: Any,
    strat_nm: str,
    capital: float,
    run_kwargs: Dict[str, Any],
) -> Dict[str, Any]:
    from tools.vse_selection_support import build_recent_overlay_summary
    from tools.vse_stats_support import score_vse_from_start
    from tools.vse_touch_confirm_support import (
        apply_vse_touch_confirm_hourly_runtime,
        slice_vse_touch_confirm_hourly_runtime,
    )

    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}

    source_df = df.copy()

    def _eval_window(_label: str, wdf: pd.DataFrame) -> Dict[str, Any]:
        kw = dict(run_kwargs or {})
        kw["collect_equity_metrics"] = True
        kw["debug"] = False
        kw["start_date"] = pd.Timestamp(wdf.index[0])
        touch_source = kw.get("intraday_runtime")
        if touch_source is None:
            touch_source = kw.get("intraday_df")
        kw.pop("intraday_df", None)
        kw.pop("intraday_runtime", None)
        if touch_source is not None:
            window_touch = slice_vse_touch_confirm_hourly_runtime(
                touch_source, day_df=source_df
            )
            if window_touch is not None:
                kw = apply_vse_touch_confirm_hourly_runtime(kw, window_touch)
        stats = runner(source_df, capital, name=strat_nm, **kw)
        return score_vse_from_start(
            stats,
            source_df,
            capital=capital,
            start_date=kw["start_date"],
            skip_weekends=bool(kw.get("skip_weekends")),
        )

    # Invalid equity must skip this candidate, not count as a quiet window.
    return build_recent_overlay_summary(df, epic, _eval_window)


def _make_candidate(
    symbol: str,
    epic: str,
    name: Optional[str],
    last_dt: Optional[datetime],
    strat_nm: str,
    stats: Dict[str, Any],
) -> Dict[str, Any]:
    cand: Dict[str, Any] = {
        "date": (last_dt.isoformat().split("T")[0] if last_dt else None),
        "instrument": {
            "symbol": symbol,
            "name": name or symbol,
            "epic": epic,
            "tv_symbol": _tv_symbol_for(symbol, name, epic),
        },
        "strategy": strat_nm,
        # side/entry/stop not available in current stats; leave null for UI fallback
        "side": stats.get("side"),
        "entry": stats.get("entry"),
        "stop": stats.get("stop"),
        "scores": _normalize_scores(stats),
        # raw for debugging
        "raw": stats,
    }
    return cand


def _explain_candidate(
    strat_nm: str, df: pd.DataFrame, stats: Dict[str, Any]
) -> Optional[Dict[str, str]]:
    """
    Build a concise technical explanation for why the latest bar met the strategy rules.
    Focused for 'Volume Second Entry'; generic fallback for others.
    """
    try:
        strat = (strat_nm or "").strip()
        side = (stats.get("side") or "").strip().upper()
        entry = stats.get("entry")
        stop = stats.get("stop")
        if strat == "Volume Second Entry" and len(df) >= 4:
            cl = df["close"]
            op = df["open"] if "open" in df.columns else cl
            hi = df["high"] if "high" in df.columns else cl
            lo = df["low"] if "low" in df.columns else cl

            # Use the actual WMA period used by the strategy (fallback to 200)
            try:
                wma_period = (
                    int(stats.get("wma_period"))
                    if stats.get("wma_period") is not None
                    else 200
                )
            except Exception:
                wma_period = 200
            if wma_period <= 1:
                wma_period = 200

            # WMA(period) on close (linear weights 1..period)
            try:
                weights = list(range(1, int(wma_period) + 1))
                wsum = float(sum(weights))
                wmaX = cl.rolling(int(wma_period)).apply(
                    lambda x: sum(a * b for a, b in zip(x, weights)) / wsum,
                    raw=False,
                )
            except Exception:
                # Fallback to simple moving average if rolling-apply fails
                wmaX = cl.rolling(int(wma_period)).mean()

            i = len(df) - 1  # confirmation candle index
            try:
                above = float(cl.iloc[i]) > float(wmaX.iloc[i])
                below = float(cl.iloc[i]) < float(wmaX.iloc[i])
            except Exception:
                above = below = False

            # 4-candle second-entry patterns
            c1 = df.iloc[i - 3]
            c2 = df.iloc[i - 2]
            c3 = df.iloc[i - 1]
            c4 = df.iloc[i]
            long_pat = (
                (c1["close"] < c1["open"])
                and (c2["close"] > c2["open"])
                and (c2["high"] > c1["high"])
                and (c3["close"] < c3["open"])
                and (c3["low"] < c2["low"])
                and (c4["close"] > c4["open"])
            )
            short_pat = (
                (c1["close"] > c1["open"])
                and (c2["close"] < c2["open"])
                and (c2["low"] < c1["low"])
                and (c3["close"] > c3["open"])
                and (c3["high"] > c2["high"])
                and (c4["close"] < c4["open"])
            )

            entry_vol = float(df["volume"].iloc[i]) if "volume" in df.columns else None
            if side == "LONG":
                en = []
                (
                    en.append(f"Trend up filter: close above WMA({wma_period}).")
                    if above
                    else en.append("Trend up bias.")
                )
                (
                    en.append(
                        "Second-entry long: c1 red, c2 green with higher high over c1, c3 red with lower low under c2, c4 green (confirmation)."
                    )
                    if long_pat
                    else None
                )
                en.append(f"Entry at {_fmt_px(entry)} with stop at {_fmt_px(stop)}.")
                if entry_vol is not None:
                    en.append(
                        f"Exit plan: next day volume ≥ entry volume (~{entry_vol:.0f}) and PnL positive, or positive by day 3."
                    )
                else:
                    en.append(
                        "Exit plan: next day volume ≥ entry volume with PnL positive, or positive by day 3."
                    )

                de = []
                (
                    de.append(
                        f"Aufwärtstrend-Filter: Schlusskurs über WMA({wma_period})."
                    )
                    if above
                    else de.append("Aufwärts-Bias.")
                )
                (
                    de.append(
                        "Second-Entry Long: c1 rot, c2 grün mit höherem Hoch über c1, c3 rot mit tieferem Tief unter c2, c4 grün (Bestätigung)."
                    )
                    if long_pat
                    else None
                )
                de.append(
                    f"Einstieg bei {_fmt_px(entry)} mit Stopp bei {_fmt_px(stop)}."
                )
                if entry_vol is not None:
                    de.append(
                        f"Ausstieg: Folgetages-Volumen ≥ Einstiegsvolumen (~{entry_vol:.0f}) bei positivem PnL oder positiv bis Tag 3."
                    )
                else:
                    de.append(
                        "Ausstieg: Folgetages-Volumen ≥ Einstiegsvolumen bei positivem PnL oder positiv bis Tag 3."
                    )
                return {
                    "en": " ".join([p for p in en if p]),
                    "de": " ".join([p for p in de if p]),
                }
            if side == "SHORT":
                en = []
                (
                    en.append(f"Trend down filter: close below WMA({wma_period}).")
                    if below
                    else en.append("Downtrend bias.")
                )
                (
                    en.append(
                        "Second-entry short: c1 green, c2 red with lower low under c1, c3 green with higher high over c2, c4 red (confirmation)."
                    )
                    if short_pat
                    else None
                )
                en.append(f"Entry at {_fmt_px(entry)} with stop at {_fmt_px(stop)}.")
                if entry_vol is not None:
                    en.append(
                        f"Exit plan: next day volume ≥ entry volume (~{entry_vol:.0f}) and PnL positive, or positive by day 3."
                    )
                else:
                    en.append(
                        "Exit plan: next day volume ≥ entry volume with PnL positive, or positive by day 3."
                    )

                de = []
                (
                    de.append(
                        f"Abwärtstrend-Filter: Schlusskurs unter WMA({wma_period})."
                    )
                    if below
                    else de.append("Abwärts-Bias.")
                )
                (
                    de.append(
                        "Second-Entry Short: c1 grün, c2 rot mit tieferem Tief unter c1, c3 grün mit höherem Hoch über c2, c4 rot (Bestätigung)."
                    )
                    if short_pat
                    else None
                )
                de.append(
                    f"Einstieg bei {_fmt_px(entry)} mit Stopp bei {_fmt_px(stop)}."
                )
                if entry_vol is not None:
                    de.append(
                        f"Ausstieg: Folgetages-Volumen ≥ Einstiegsvolumen (~{entry_vol:.0f}) bei positivem PnL oder positiv bis Tag 3."
                    )
                else:
                    de.append(
                        "Ausstieg: Folgetages-Volumen ≥ Einstiegsvolumen bei positivem PnL oder positiv bis Tag 3."
                    )
                return {
                    "en": " ".join([p for p in en if p]),
                    "de": " ".join([p for p in de if p]),
                }

        # Generic fallback
        if entry is not None and stop is not None:
            return {
                "en": f"Signal on latest bar per '{strat_nm}' rules. Entry {_fmt_px(entry)}, stop {_fmt_px(stop)}.",
                "de": f"Signal auf der jüngsten Kerze nach Regeln von '{strat_nm}'. Einstieg {_fmt_px(entry)}, Stopp {_fmt_px(stop)}.",
            }
        return {
            "en": f"Signal on latest bar per '{strat_nm}' rules.",
            "de": f"Signal auf der jüngsten Kerze nach Regeln von '{strat_nm}'.",
        }
    except Exception:
        return None


def _tv_symbol_for(
    symbol: Optional[str], name: Optional[str], epic: Optional[str]
) -> Optional[str]:
    """
    Best-effort mapping to TradingView symbols. Extend as needed or move to config.
    """
    sym = (symbol or "").strip().lower()
    nm = (name or "").strip().lower()
    ep = (epic or "").strip().upper()
    # cocoa futures (ICE US)
    if "cocoa" in sym or "cocoa" in nm or ep == "USCOCOA":
        return "ICEUS:CC1!"
    # add other mappings here as you grow universe
    return None


class Command(BaseCommand):  # type: ignore
    help = "Compute and publish the Setup of the Day using best strategies."

    def add_arguments(self, parser):
        parser.add_argument("--best_path", default="data/best_strategies.json")
        parser.add_argument("--fetch_max", type=int, default=150)
        parser.add_argument("--capital", type=float, default=10000.0)
        parser.add_argument("--debug", action="store_true")
        parser.add_argument(
            "--preview-only",
            action="store_true",
            help=(
                "Preview-only mode: compute Setup of the Day without writing files or sending emails; "
                "prints the selected setup to stdout (used by daily_trade --dry-run)."
            ),
        )
        parser.add_argument(
            "--emails-only",
            action="store_true",
            help=(
                "Send subscriber emails using existing data/setup_of_the_day.json and day_setups.json without recomputing."
            ),
        )
        parser.add_argument(
            "--next-day-touch",
            action="store_true",
            help=(
                "Freeze completed VSE signals, triggers, stops, and ATR values, then watch only "
                "the next trading day for one-hour touch/correction/break confirmation."
            ),
        )
        parser.add_argument(
            "--universe",
            type=str,
            default="",
            help=(
                "Filter instruments by substring of symbol, name, or epic. "
                "Supports multiple terms via comma or '|' (e.g. 'US Cocoa,EURUSD|BTC')."
            ),
        )
        parser.add_argument(
            "--use-instrument-gate",
            action="store_true",
            help="Apply an optional instrument gate (e.g., rolling Sharpe/ann_return).",
        )
        parser.add_argument(
            "--instrument-gate-path",
            default="data/instrument_gate.json",
            help="Path to the instrument gate JSON file.",
        )
        parser.add_argument(
            "--send-email",
            action="store_true",
            help=(
                "Owner-only debug send: email the setup to the owner/--notify only and do not mail subscribers. "
                "Without this flag, subscribers are mailed (owner not notified)."
            ),
        )
        parser.add_argument(
            "--notify",
            default=None,
            help="Override recipient email (defaults to settings.NOTIFY_EMAIL)",
        )

    def handle(self, *args, **opts):
        best_path = opts["best_path"]
        fetch_max = opts["fetch_max"]
        capital = opts["capital"]
        debug = opts["debug"]
        preview_only = bool(opts.get("preview_only"))
        next_day_touch = bool(opts.get("next_day_touch"))
        use_instrument_gate = bool(opts.get("use_instrument_gate"))
        instrument_gate_path = (
            opts.get("instrument_gate_path") or "data/instrument_gate.json"
        )
        # Fast path: emails-only (no recompute)
        if bool(opts.get("emails_only")):
            if next_day_touch:
                self.stdout.write(
                    self.style.WARNING(
                        "next-day-touch active; subscriber emails are sent on execution."
                    )
                )
                return
            try:
                base_dir = (
                    getattr(dj_settings, "BASE_DIR", None) if dj_settings else None
                )
                if not base_dir:
                    base_dir = os.getcwd()
                out_path = os.path.join(str(base_dir), "data", "setup_of_the_day.json")
                if not os.path.exists(out_path):
                    self.stdout.write(
                        self.style.WARNING(
                            "setup_of_the_day.json missing; nothing to email."
                        )
                    )
                    return
                with open(out_path, "r", encoding="utf-8") as f:
                    payload = json.load(f) or {}
                best_today = payload.get("best") if isinstance(payload, dict) else None
                if not isinstance(best_today, dict) or not best_today:
                    self.stdout.write(
                        self.style.WARNING("No best setup available; nothing to email.")
                    )
                    return
                # Respect suppress flag
                suppress = False
                try:
                    val = os.environ.get("SETUP_NO_EMAILS", "")
                    suppress = str(val).strip().lower() in ("1", "true", "yes", "on")
                except Exception:
                    suppress = False
                non_fallback = best_today and not (
                    (best_today.get("raw") or {}).get("_fallback")
                )
                if non_fallback and not suppress:
                    try:
                        # We don't pass candidates; _send_to_subscribers will prefer aggregator for multi
                        self._send_to_subscribers(best_today, None)
                        self.stdout.write(
                            self.style.SUCCESS("Subscriber emails sent (emails-only).")
                        )
                    except Exception as e:
                        self.stdout.write(
                            self.style.WARNING(f"Subscriber email send failed: {e}")
                        )
                return
            except Exception as e:
                self.stdout.write(self.style.WARNING(f"emails-only path failed: {e}"))
                return
        universe_terms = _parse_universe_terms(opts.get("universe"))

        best = []
        if not os.path.exists(best_path):
            # Backward-compatibility: try legacy location under core/
            legacy_path = os.path.join("core", "best_strategies.json")
            if os.path.exists(legacy_path):
                self.stdout.write(
                    self.style.WARNING(
                        f"{best_path} missing; using legacy path {legacy_path}. Consider moving to data/best_strategies.json."
                    )
                )
                best_path = legacy_path
            else:
                self.stdout.write(
                    self.style.WARNING(
                        f"{best_path} missing. Proceeding with fallback only."
                    )
                )
        else:
            try:
                with open(best_path, "r", encoding="utf-8") as f:
                    best = json.load(f)
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(
                        f"Failed to load {best_path}: {e}. Proceeding with fallback only."
                    )
                )
            if not isinstance(best, list) or not best:
                self.stdout.write(
                    self.style.WARNING(
                        f"{best_path} is empty or invalid. Proceeding with fallback only."
                    )
                )
                best = []

        registry = get_registry(debug=debug)
        # Try to obtain Capital.com token headers; continue without if unavailable
        try:
            headers = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception:
            try:
                headers = get_token_headers()
            except Exception as e:
                headers = {}
                if debug:
                    self.stdout.write(
                        self.style.WARNING(
                            f"Capital token unavailable: {e}. Will skip live candle fetches."
                        )
                    )

        # Map symbols/epics to full instrument rows (includes tv_symbol if present)
        inst_list = build_instrument_universe("data/manual_instruments.json")
        inst_by = {}
        for it in inst_list:
            sym = it.get("symbol")
            ep = it.get("epic")
            if sym:
                inst_by[(sym, None)] = it
            if ep:
                inst_by[(None, ep)] = it
        run_epics: set[str] = set()
        for it in inst_list:
            sym = it.get("symbol")
            ep = it.get("epic")
            nm = it.get("name")
            if universe_terms and not _matches_universe(sym, nm, ep, universe_terms):
                continue
            if ep:
                run_epics.add(str(ep).strip().upper())

        def _coerce_ts(val: Any) -> Optional[pd.Timestamp]:
            try:
                ts = pd.to_datetime(val, utc=True)
                if pd.isna(ts):
                    return None
                return ts
            except Exception:
                return None

        def _align_ts(
            ts: Optional[pd.Timestamp], idx: pd.DatetimeIndex
        ) -> Optional[pd.Timestamp]:
            if ts is None:
                return None
            try:
                if idx.tz is None:
                    return ts.tz_convert(None)
                if ts.tzinfo is None:
                    return ts.tz_localize(idx.tz)
            except Exception:
                return ts
            return ts

        def _apply_weekend_filter(
            df: pd.DataFrame, skip_weekends_flag: bool
        ) -> pd.DataFrame:
            if (
                not skip_weekends_flag
                or not isinstance(df.index, pd.DatetimeIndex)
                or df.empty
            ):
                return df
            try:
                mask = pd.DatetimeIndex(df.index).weekday < 5
                return df.loc[mask].copy()
            except Exception:
                return df

        def _as_bool(val: Any) -> bool:
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                return val.strip().lower() in ("1", "true", "yes", "on")
            return False

        def _prev_bar_opposite_color(
            df: pd.DataFrame, entry_ts: Optional[pd.Timestamp]
        ) -> bool:
            if df is None or df.empty or entry_ts is None:
                return False
            if not isinstance(df.index, pd.DatetimeIndex):
                return False
            ts_cmp = _align_ts(entry_ts, df.index)
            if ts_cmp is None:
                return False
            try:
                pos = int(df.index.get_indexer([ts_cmp])[0])
            except Exception:
                return False
            if pos <= 0:
                return False
            try:
                sig_o = float(df["open"].iloc[pos])
                sig_c = float(df["close"].iloc[pos])
                prev_o = float(df["open"].iloc[pos - 1])
                prev_c = float(df["close"].iloc[pos - 1])
            except Exception:
                return False
            if not (
                math.isfinite(sig_o)
                and math.isfinite(sig_c)
                and math.isfinite(prev_o)
                and math.isfinite(prev_c)
            ):
                return False
            sig_dir = 1 if sig_c > sig_o else (-1 if sig_c < sig_o else 0)
            prev_dir = 1 if prev_c > prev_o else (-1 if prev_c < prev_o else 0)
            return sig_dir != 0 and prev_dir != 0 and (prev_dir == -sig_dir)

        def _next_trading_date(d: datetime.date, is_crypto: bool) -> datetime.date:
            if is_crypto:
                return d + timedelta(days=1)
            wd = d.weekday()  # Mon=0 .. Sun=6
            if wd == 4:
                return d + timedelta(days=3)
            if wd == 5:
                return d + timedelta(days=2)
            if wd == 6:
                return d + timedelta(days=1)
            return d + timedelta(days=1)

        def _preview_wma_series(cl: pd.Series, period: int) -> pd.Series:
            try:
                p = int(period)
            except Exception:
                p = 0
            if p <= 1:
                return cl
            try:
                weights = list(range(1, p + 1))
                wsum = float(sum(weights))
                return cl.rolling(p).apply(
                    lambda x: sum(a * b for a, b in zip(x, weights)) / wsum,
                    raw=False,
                )
            except Exception:
                return cl.rolling(p).mean()

        def _preview_atr_last(df: pd.DataFrame, period: int) -> Optional[float]:
            try:
                per = int(period)
            except Exception:
                per = 0
            if per <= 1:
                return None
            try:
                hi = df["high"].astype(float)
                lo = df["low"].astype(float)
                cl = df["close"].astype(float)
            except Exception:
                return None
            try:
                prev = cl.shift(1)
                tr1 = (hi - lo).abs()
                tr2 = (hi - prev).abs()
                tr3 = (lo - prev).abs()
                tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
                atr = tr.rolling(per).mean()
                val = float(atr.iloc[-1])
                if not math.isfinite(val):
                    return None
                return val
            except Exception:
                return None

        def _preview_pending_vse_info(
            df: pd.DataFrame,
            *,
            disable_min_first_swing: bool,
            min_first_swing: int,
            entry_min_pullback_retrace_pct: float,
            enforce_color_swings: bool,
        ) -> Optional[Dict[str, Any]]:
            if df is None or df.empty or len(df) < 5:
                return None
            try:
                cl = df["close"].astype(float)
                op = df["open"].astype(float)
                hi = df["high"].astype(float)
                lo = df["low"].astype(float)
            except Exception:
                return None

            try:
                dser = cl.diff().fillna(0.0)
            except Exception:
                return None
            dirs: List[int] = []
            prev = 0
            for v in dser.tolist():
                try:
                    di = 1 if v > 0 else (-1 if v < 0 else 0)
                except Exception:
                    di = 0
                if di == 0:
                    di = prev
                prev = di
                dirs.append(di)

            runs: List[Tuple[int, int, int]] = []
            cur_dir = 0
            run_start = 0
            n = len(dirs)
            for i in range(n):
                di = int(dirs[i])
                if enforce_color_swings and cur_dir != 0:
                    try:
                        ccol = (
                            1
                            if float(cl.iloc[i]) > float(op.iloc[i])
                            else (-1 if float(cl.iloc[i]) < float(op.iloc[i]) else 0)
                        )
                    except Exception:
                        ccol = 0
                    if cur_dir > 0 and ccol < 0:
                        di = -1
                    elif cur_dir < 0 and ccol > 0:
                        di = 1
                if cur_dir == 0 and di != 0:
                    cur_dir = di
                    run_start = i
                elif di != 0 and di != cur_dir:
                    runs.append((run_start, i - 1, cur_dir))
                    cur_dir = di
                    run_start = i
            if cur_dir != 0:
                runs.append((run_start, n - 1, cur_dir))

            if len(runs) < 2:
                return None
            s1, e1, d1 = runs[-2]
            s2, e2, d2 = runs[-1]
            if d1 == 0 or d2 == 0 or d1 == d2:
                return None

            if disable_min_first_swing:
                min_len = 1
            else:
                try:
                    min_len = int(min_first_swing)
                except Exception:
                    min_len = 2
                if min_len <= 0:
                    min_len = 2
            if (e1 - s1 + 1) < min_len:
                return None

            try:
                min_retrace = float(entry_min_pullback_retrace_pct)
                if not math.isfinite(min_retrace) or min_retrace <= 0:
                    min_retrace = 0.0
            except Exception:
                min_retrace = 0.0
            if min_retrace > 0.0:
                try:
                    first_hi = float(hi.iloc[s1 : e1 + 1].max())
                    first_lo = float(lo.iloc[s1 : e1 + 1].min())
                    base = first_hi - first_lo
                    if not math.isfinite(base) or base <= 1e-9:
                        return None
                    if d1 > 0:
                        pull_ext = float(lo.iloc[s2 : e2 + 1].min())
                        depth = first_hi - pull_ext
                    else:
                        pull_ext = float(hi.iloc[s2 : e2 + 1].max())
                        depth = pull_ext - first_lo
                    ratio = depth / base
                    if not math.isfinite(ratio) or ratio < min_retrace:
                        return None
                except Exception:
                    return None

            try:
                pull_high = float(hi.iloc[s2 : e2 + 1].max())
                pull_low = float(lo.iloc[s2 : e2 + 1].min())
            except Exception:
                return None
            if not (math.isfinite(pull_high) and math.isfinite(pull_low)):
                return None
            side = "long" if d1 > 0 else "short"
            return {
                "side": side,
                "s1": s1,
                "e1": e1,
                "s2": s2,
                "e2": e2,
                "d1": d1,
                "d2": d2,
                "pull_high": pull_high,
                "pull_low": pull_low,
            }

        def _preview_recompute_entry_stop(
            sig: Dict[str, Any],
        ) -> Tuple[Optional[float], Optional[float], Optional[str]]:
            try:
                inst = (sig.get("instrument") or {}) if isinstance(sig, dict) else {}
                epic = inst.get("epic") or sig.get("epic")
                if not epic:
                    return None, None, "missing epic"
                epic_key = str(epic).strip().upper()
                side_expected = (sig.get("side") or "").strip().lower()

                df_daily = _load_candles_cache(epic_key, resolution="DAY")
                if df_daily is None or df_daily.empty:
                    return None, None, "no daily cache"

                overrides = _strategy_param_overrides(
                    "Volume Second Entry", epic=epic_key, symbol=inst.get("symbol")
                )
                try:
                    overrides = dict(overrides or {})
                except Exception:
                    overrides = {}
                overrides.pop("gslo_min_stop_pct", None)
                overrides.setdefault("epic", epic_key)
                if inst.get("symbol"):
                    overrides.setdefault("symbol", inst.get("symbol"))
                if "skip_weekends" not in overrides:
                    try:
                        overrides["skip_weekends"] = not _is_crypto_epic(
                            epic_key, inst.get("symbol")
                        )
                    except Exception:
                        overrides["skip_weekends"] = False

                df_chk = _apply_weekend_filter(
                    df_daily.copy(), bool(overrides.get("skip_weekends", False))
                )
                if df_chk is None or df_chk.empty:
                    return None, None, "no daily data"

                min_hist = _required_history_for_strategy("Volume Second Entry")
                try:
                    wma_p = int(overrides.get("wma_period"))
                except Exception:
                    wma_p = None
                if wma_p and wma_p > 0:
                    min_hist = max(min_hist, int(wma_p) + 60)
                if len(df_chk) < min_hist:
                    return None, None, "insufficient history"

                window = max(60, min_hist)
                fwd_df = df_chk.iloc[-window:].copy()

                try:
                    min_swing = int(overrides.get("min_first_swing", 2))
                except Exception:
                    min_swing = 2
                try:
                    retrace_pct = float(
                        overrides.get("entry_min_pullback_retrace_pct", 0.0)
                    )
                except Exception:
                    retrace_pct = 0.0
                info = _preview_pending_vse_info(
                    fwd_df,
                    disable_min_first_swing=_as_bool(
                        overrides.get("disable_min_first_swing")
                    ),
                    min_first_swing=min_swing,
                    entry_min_pullback_retrace_pct=retrace_pct,
                    enforce_color_swings=_as_bool(
                        overrides.get("enforce_color_swings")
                    ),
                )
                if info is None:
                    return None, None, "no pending VSE pattern"

                side = info.get("side")
                if side_expected and side != side_expected:
                    return None, None, "side mismatch"

                overrides = apply_vse_filter_defaults(overrides)
                regime_ok, _regime_info = regime_filter_allows(
                    fwd_df,
                    side,
                    asof_ts=fwd_df.index[-1],
                    mode=overrides.get("regime_filter_mode"),
                    regime_er_window=overrides.get("regime_er_window", 7),
                    regime_er_min=overrides.get("regime_er_min", 0.25),
                    adx_period=overrides.get("adx_period", 14),
                    min_adx=overrides.get("min_adx", 10.0),
                    wma_period=overrides.get("wma_period", 60),
                    wma_slope_lookback=overrides.get("wma_slope_lookback", 3),
                    min_wma_slope_bps_per_bar=overrides.get(
                        "min_wma_slope_bps_per_bar", 2.5
                    ),
                    allow_when_unknown=bool(
                        overrides.get("stoch_side_allow_unknown", False)
                    ),
                    stoch_side_mode=overrides.get("stoch_side_mode", "w7"),
                    stoch_side_upper=overrides.get("stoch_side_upper", 80.0),
                    stoch_side_lower=overrides.get("stoch_side_lower", 20.0),
                    stoch_side_direction_mode=overrides.get(
                        "stoch_side_direction_mode", "previous"
                    ),
                    stoch_side_calc_style=overrides.get(
                        "stoch_side_calc_style", "current"
                    ),
                )
                if not regime_ok:
                    return (
                        None,
                        None,
                        f"regime_filter_{overrides.get('regime_filter_mode', 'er')}",
                    )
                htf_ok, htf_info = htf_trend_allows(
                    fwd_df,
                    side,
                    mode=overrides.get("htf_filter_mode"),
                    period=overrides.get("htf_trend_wma_period"),
                    asof_ts=fwd_df.index[-1],
                    allow_when_unknown=True,
                )
                if not htf_ok:
                    return (
                        None,
                        None,
                        f"htf_filter_{(htf_info or {}).get('htf_filter_mode', 'wma200')}",
                    )

                try:
                    wma_period = int(overrides.get("wma_period", 200))
                except Exception:
                    wma_period = 200
                if wma_period <= 1:
                    wma_period = 200
                wma_series = _preview_wma_series(
                    fwd_df["close"].astype(float), wma_period
                )
                if wma_series is None or wma_series.empty:
                    return None, None, "wma unavailable"
                try:
                    wma_last = float(wma_series.iloc[-1])
                except Exception:
                    return None, None, "wma unavailable"
                if not math.isfinite(wma_last):
                    return None, None, "wma unavailable"

                pull_high = info.get("pull_high")
                pull_low = info.get("pull_low")
                if not (
                    isinstance(pull_high, (int, float))
                    and isinstance(pull_low, (int, float))
                ):
                    return None, None, "pullback extremes missing"
                if not (math.isfinite(pull_high) and math.isfinite(pull_low)):
                    return None, None, "pullback extremes missing"

                require_break = _as_bool(
                    overrides.get("require_break_pullback_extreme")
                )
                if side == "long":
                    entry_trigger = (
                        max(float(pull_high), float(wma_last))
                        if require_break
                        else float(wma_last)
                    )
                    stop_val = float(pull_low)
                elif side == "short":
                    entry_trigger = (
                        min(float(pull_low), float(wma_last))
                        if require_break
                        else float(wma_last)
                    )
                    stop_val = float(pull_high)
                else:
                    return None, None, "invalid side"

                if not (math.isfinite(entry_trigger) and math.isfinite(stop_val)):
                    return None, None, "invalid estimate"

                try:
                    stop_atr_mult = float(overrides.get("stop_atr_mult", 0.0))
                except Exception:
                    stop_atr_mult = 0.0
                if stop_atr_mult and stop_atr_mult > 0:
                    try:
                        stop_atr_period = int(overrides.get("stop_atr_period", 14))
                    except Exception:
                        stop_atr_period = 14
                    atr_val = _preview_atr_last(fwd_df, stop_atr_period)
                    if atr_val is not None and math.isfinite(atr_val):
                        if side == "long":
                            stop_val = min(
                                stop_val, entry_trigger - (atr_val * stop_atr_mult)
                            )
                        else:
                            stop_val = max(
                                stop_val, entry_trigger + (atr_val * stop_atr_mult)
                            )

                return entry_trigger, stop_val, None
            except Exception as e:
                return None, None, f"estimate failed: {e}"

        gate_cache: Dict[str, Dict[str, Any]] = {}

        # Evaluate each winner on the most recent candle (forward=1)
        candidates: List[Dict[str, Any]] = []
        for row in best:
            symbol = row.get("symbol") or row.get("instrument_symbol")
            epic = row.get("epic") or row.get("instrument_epic")
            strat_nm = row.get("strategy") or row.get("strategy_name")
            if not (symbol and epic and strat_nm and strat_nm in registry):
                continue
            gate_entry = None

            # Universe filter (match on symbol/name/epic)
            inst_row_for_name = (
                inst_by.get((symbol, None)) or inst_by.get((None, epic)) or {}
            )
            name_for_match = inst_row_for_name.get("name")
            if universe_terms and not _matches_universe(
                symbol, name_for_match, epic, universe_terms
            ):
                continue

            # Optional instrument gate (opt-in)
            if use_instrument_gate:
                strat_key = (strat_nm or "").strip().lower()
                gate = gate_cache.get(strat_key)
                if gate is None:
                    gate = (
                        _load_instrument_gate(instrument_gate_path, strat_nm=strat_nm)
                        or {}
                    )
                    gate_cache[strat_key] = gate
                if gate:
                    gate_entry = gate.get(str(epic).upper())
                    is_vse = str(strat_nm or "").strip() == "Volume Second Entry"
                    if gate_entry is None and is_vse:
                        if debug:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"[gate] skip {epic} ({symbol}): missing gate entry"
                                )
                            )
                        continue
                    if gate_entry is not None:
                        if isinstance(gate_entry, dict):
                            enabled = bool(gate_entry.get("enabled", True))
                        else:
                            enabled = bool(gate_entry)
                        if not enabled:
                            if debug:
                                self.stdout.write(
                                    self.style.WARNING(f"[gate] skip {epic} ({symbol})")
                                )
                            continue

            # Strategy-aware history requirements (e.g., VSE needs >=200 bars for WMA)
            # Include per-instrument overrides where applicable.
            overrides = _strategy_param_overrides(strat_nm, epic=epic, symbol=symbol)
            min_hist = _required_history_for_strategy(strat_nm)
            # If an override increases WMA, ensure enough context to fully form it
            try:
                wma_p = int(overrides.get("wma_period")) if overrides else None
            except Exception:
                wma_p = None
            if wma_p and wma_p > 0:
                min_hist = max(min_hist, int(wma_p) + 60)  # cushion beyond WMA length
            if str(strat_nm or "").strip() == "Volume Second Entry":
                try:
                    from tools.vse_stats_support import get_model_acceptance_record
                except Exception:
                    get_model_acceptance_record = None  # type: ignore
                model_acceptance = None
                if callable(get_model_acceptance_record):
                    try:
                        model_acceptance = get_model_acceptance_record(epic, overrides)
                    except Exception:
                        model_acceptance = None
                if not isinstance(model_acceptance, dict) and isinstance(
                    gate_entry, dict
                ):
                    maybe_accept = gate_entry.get("statistical_acceptance")
                    if isinstance(maybe_accept, dict):
                        model_acceptance = maybe_accept
                if not isinstance(model_acceptance, dict) or not bool(
                    model_acceptance.get("passed")
                ):
                    if debug:
                        reason_bits = []
                        if isinstance(model_acceptance, dict):
                            for bit in model_acceptance.get("reasons") or []:
                                if bit:
                                    reason_bits.append(str(bit))
                        reason_txt = (
                            "; ".join(reason_bits)
                            if reason_bits
                            else "missing_or_failed"
                        )
                        self.stdout.write(
                            self.style.WARNING(
                                f"[stat-accept] skip {epic} ({symbol}): {reason_txt}"
                            )
                        )
                    continue
            dyn_fetch = max(fetch_max, min_hist)

            try:
                # Fetch recent bars (at least dyn_fetch)
                df_live = fetch_last_n_day_candles(
                    epic, headers, max_n=dyn_fetch, debug=debug
                )
            except Exception as e:
                self.stdout.write(self.style.WARNING(f"{symbol:<14} fetch error: {e}"))
                df_live = pd.DataFrame()

            # Merge with cache so long indicators (WMA200) can form
            df_all = _merge_with_cache(epic, df_live, resolution="DAY")

            if next_day_touch:
                # Hourly cache refreshes may contain a synthetic current-day
                # candle. Bound the merged history by the broker DAY endpoint,
                # whose trailing row is the authoritative completed candle.
                if df_live is None or df_live.empty:
                    if debug:
                        self.stdout.write(
                            self.style.WARNING(
                                f"[next-day-touch] skip {epic}: fresh completed DAY candle unavailable"
                            )
                        )
                    continue
                try:
                    completed_through = pd.Timestamp(df_live.index.max())
                    df_all = df_all.loc[df_all.index <= completed_through].copy()
                except Exception:
                    if debug:
                        self.stdout.write(
                            self.style.WARNING(
                                f"[next-day-touch] skip {epic}: cannot establish completed DAY boundary"
                            )
                        )
                    continue

            # If still short on history, try a larger pull once more
            if (df_all is None or len(df_all) < min_hist) and headers:
                try:
                    df_more = fetch_last_n_day_candles(
                        epic, headers, max_n=max(dyn_fetch, min_hist + 100), debug=debug
                    )
                    df_all = _merge_with_cache(epic, df_more, resolution="DAY")
                    if next_day_touch:
                        if df_more is None or df_more.empty:
                            continue
                        completed_through = pd.Timestamp(df_more.index.max())
                        df_all = df_all.loc[df_all.index <= completed_through].copy()
                except Exception:
                    pass

            # A next-day setup must come from the broker's completed daily feed.
            # Never synthesize a changing partial D candle for this execution mode.
            if not next_day_touch:
                try:
                    df_all = _maybe_merge_partial_today(
                        df_all,
                        epic,
                        headers,
                        tz_name="UTC",  # align partial-day synthesis to UTC
                        intraday_resolution="HOUR",
                        debug=debug,
                    )
                except Exception:
                    pass

            if df_all is None or df_all.empty or len(df_all) < 5:
                continue

            is_vse = str(strat_nm or "").strip() == "Volume Second Entry"
            if is_vse:
                aligned_df, dropped_daily_bars, last_hourly_day = (
                    _align_vse_daily_frame_to_touch_hourly_coverage(
                        epic,
                        df_all,
                    )
                )
                if dropped_daily_bars > 0:
                    df_all = aligned_df
                    if debug:
                        last_hourly_txt = (
                            last_hourly_day.strftime("%Y-%m-%d")
                            if isinstance(last_hourly_day, pd.Timestamp)
                            else "unknown"
                        )
                        self.stdout.write(
                            self.style.WARNING(
                                f"[touch-hourly] {epic}: trimmed {dropped_daily_bars} trailing daily bar(s) "
                                f"newer than hourly coverage ending {last_hourly_txt}"
                            )
                        )
                    if df_all is None or df_all.empty or len(df_all) < 5:
                        continue
            # Score VSE on a fresher window than the gate while still keeping enough
            # warmup bars for indicators and pattern state to form correctly.
            score_window = max(60, min_hist)
            score_start_date = None
            if is_vse:
                score_window = vse_setup_score_bars(epic)
                fwd_df, score_start_date = build_vse_scored_frame(
                    df_all,
                    score_bars=score_window,
                    warmup_bars=min_hist,
                )
            else:
                fwd_df = df_all.iloc[-score_window:].copy()
            if fwd_df is None or fwd_df.empty:
                continue

            # Prepare kwargs for strategy run (apply overrides for this instrument/strategy)
            run_kwargs: Dict[str, Any] = {}
            run_kwargs.update(overrides)
            if next_day_touch and (
                str(strat_nm or "").strip() == "Volume Second Entry"
            ):
                # Keep the VSE runner in touch-trigger mode for quality scoring parity.
                run_kwargs["record_entry_trigger"] = True
            # Ensure equity metrics (Sharpe, drawdown) are available for selection
            run_kwargs.setdefault("collect_equity_metrics", True)
            run_kwargs.setdefault("epic", epic)
            run_kwargs.setdefault("symbol", symbol)
            if score_start_date is not None:
                run_kwargs["start_date"] = score_start_date
            # Weekend handling: ignore Sat/Sun bars for non-crypto instruments
            try:
                is_crypto = _is_crypto_epic(epic, symbol)
            except Exception:
                is_crypto = False
            # Respect explicit per-instrument overrides; default based on crypto classification
            run_kwargs.setdefault("skip_weekends", (not is_crypto))
            if is_vse:
                run_kwargs, touch_hourly_applied, touch_hourly_reason = (
                    _apply_vse_touch_confirm_hourly_setup_runtime(
                        epic,
                        fwd_df,
                        run_kwargs,
                    )
                )
                if not touch_hourly_applied:
                    self.stdout.write(
                        self.style.WARNING(
                            f"[touch-hourly] skip {epic} ({symbol}): {touch_hourly_reason or 'hourly_touch_confirm_missing'}"
                        )
                    )
                    continue
                # The helper is also used by research callers. Make the setup
                # execution lag explicit here so non-watchlist setup modes keep
                # their prior behavior.
                run_kwargs["entry_next_day_hourly"] = bool(next_day_touch)
            if next_day_touch:
                if not is_vse:
                    if debug:
                        self.stdout.write(
                            self.style.WARNING(
                                f"[next-day-touch] skip {epic} ({symbol}): not VSE"
                            )
                        )
                    continue
            runner = registry[strat_nm]
            try:
                # resolve factory/runner
                try:
                    runner = runner()
                except TypeError:
                    pass
                call_kwargs = dict(run_kwargs)
                call_kwargs["debug"] = debug
                stats = runner(fwd_df, capital, name=strat_nm, **call_kwargs)
                if isinstance(stats, dict):
                    # Only take setups that actually triggered on the latest bar
                    if not bool(stats.get("signal_on_last_bar")):
                        continue
                    if next_day_touch and not bool(stats.get("signal_frozen")):
                        continue
                    if is_vse and score_start_date is not None:
                        from tools.vse_stats_support import score_vse_from_start

                        stats = score_vse_from_start(
                            stats,
                            fwd_df,
                            capital=capital,
                            start_date=score_start_date,
                            skip_weekends=bool(run_kwargs.get("skip_weekends")),
                        )
                    # Weekend policy: if today is Sat/Sun (UTC) and this
                    # instrument is evaluated with skip_weekends=True (i.e., non-crypto),
                    # then do not select it for Setup of the Day. This prevents picking
                    # Friday signals on weekends for markets that do not trade on weekends.
                    try:
                        # Determine UTC weekday (0=Mon..6=Sun)
                        today_wd = datetime.now(timezone.utc).weekday()
                        is_weekend_today = today_wd >= 5
                    except Exception:
                        is_weekend_today = False
                    try:
                        if is_weekend_today and bool(
                            run_kwargs.get("skip_weekends", False)
                        ):
                            # Skip non-crypto instruments on weekends
                            continue
                    except Exception:
                        pass
                    last_dt = (
                        fwd_df.index[-1].to_pydatetime()
                        if hasattr(fwd_df.index[-1], "to_pydatetime")
                        else None
                    )
                    inst_row = (
                        inst_by.get((symbol, None))
                        or inst_by.get((None, epic))
                        or {"symbol": symbol, "name": symbol, "epic": epic}
                    )
                    nm = inst_row.get("name") or symbol
                    # pick tv_symbol from instrument row if present; fallback mapper otherwise
                    tvsym = inst_row.get("tv_symbol") or _tv_symbol_for(
                        symbol, nm, epic
                    )
                    explanation = _explain_candidate(strat_nm, fwd_df, stats)
                    recent_summary: Dict[str, Any] = {}
                    recent_decision: Dict[str, Any] = {
                        "applied": False,
                        "passed": True,
                        "reason": "not_vse",
                    }
                    if is_vse:
                        recent_summary = _build_vse_recent_overlay_setup_summary(
                            epic,
                            fwd_df,
                            runner=runner,
                            strat_nm=strat_nm,
                            capital=capital,
                            run_kwargs=run_kwargs,
                        )
                        try:
                            from tools.vse_selection_support import (
                                recent_overlay_setup_adjusted_sharpe,
                                recent_overlay_setup_decision,
                            )
                        except Exception:
                            recent_overlay_setup_adjusted_sharpe = None
                            recent_overlay_setup_decision = None
                        if recent_overlay_setup_decision is not None:
                            recent_passed, recent_decision = (
                                recent_overlay_setup_decision(recent_summary, epic)
                            )
                            if not recent_passed:
                                if debug:
                                    self.stdout.write(
                                        self.style.WARNING(
                                            f"[recent-overlay] skip {epic} ({symbol}): {recent_decision.get('reason')}"
                                        )
                                    )
                                continue
                        if recent_overlay_setup_adjusted_sharpe is not None:
                            shp = _normalize_scores(stats).get("sharpe")
                            recent_adj_sh = recent_overlay_setup_adjusted_sharpe(
                                shp, recent_summary, epic
                            )
                        else:
                            recent_adj_sh = _normalize_scores(stats).get("sharpe")
                    else:
                        recent_adj_sh = _normalize_scores(stats).get("sharpe")
                    epic_key = str(epic).strip().upper()
                    prev_bar_opposite_required = True
                    if "signal_block_prev_bar_opposite" in run_kwargs:
                        prev_bar_opposite_required = _as_bool(
                            run_kwargs.get("signal_block_prev_bar_opposite")
                        )
                    if not next_day_touch and prev_bar_opposite_required:
                        # Mirror the strategy flag so optimizer-selected false values are honored.
                        try:
                            entry_ts = _coerce_ts(stats.get("entry_time"))
                            df_chk = _apply_weekend_filter(
                                fwd_df, bool(run_kwargs.get("skip_weekends", False))
                            )
                            if not _prev_bar_opposite_color(df_chk, entry_ts):
                                if debug:
                                    self.stdout.write(
                                        self.style.WARNING(
                                            f"[prev-bar-block] skip {epic_key or epic}: previous bar not opposite color"
                                        )
                                    )
                                continue
                        except Exception:
                            if debug:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"[prev-bar-block] skip {epic_key or epic}: unable to evaluate previous bar"
                                    )
                                )
                            continue
                    cand = {
                        "date": (
                            last_dt.isoformat().split("T")[0] if last_dt else None
                        ),
                        "instrument": {
                            "symbol": symbol,
                            "name": nm,
                            "epic": epic,
                            "tv_symbol": tvsym,
                        },
                        "strategy": strat_nm,
                        "side": stats.get("side"),
                        "entry": stats.get("entry"),
                        "entry_trigger": stats.get("entry_trigger")
                        or stats.get("entry"),
                        "stop": stats.get("stop"),
                        "explanation": explanation,
                        "scores": _normalize_scores(stats),
                        "raw": stats,
                        "recent_overlay": recent_summary,
                        "recent_overlay_decision": recent_decision,
                    }
                    cand["scores"]["sharpe_recent_adjusted"] = (
                        float(recent_adj_sh)
                        if isinstance(recent_adj_sh, (int, float))
                        else None
                    )
                    if isinstance(recent_summary, dict):
                        cand["scores"]["recent_overlay_score"] = (
                            float(recent_summary.get("recent_overlay_score") or 0.0)
                            if recent_summary.get("recent_overlay_score") is not None
                            else None
                        )
                    setup_policy = score_setup_candidate(cand)
                    cand["scores"]["setup_policy_score"] = float(
                        setup_policy.get("score") or 0.0
                    )
                    cand["scores"]["setup_policy_components"] = dict(
                        setup_policy.get("components") or {}
                    )
                    cand["scores"]["setup_policy_version"] = setup_policy.get(
                        "policy_version"
                    )
                    if next_day_touch:
                        signal_date = None
                        try:
                            signal_date = pd.Timestamp(
                                stats.get("signal_date")
                                or stats.get("entry_time")
                                or last_dt
                            ).date()
                        except Exception:
                            signal_date = last_dt.date() if last_dt else None
                        if signal_date:
                            cand["signal_date"] = signal_date.isoformat()
                            valid_date = _next_trading_date(signal_date, is_crypto)
                            cand["valid_date"] = valid_date.isoformat()
                            try:
                                cand["valid_from_utc"] = datetime.combine(
                                    valid_date, datetime.min.time(), tzinfo=timezone.utc
                                ).isoformat()
                                cand["valid_to_utc"] = datetime.combine(
                                    valid_date,
                                    datetime.max.time().replace(microsecond=0),
                                    tzinfo=timezone.utc,
                                ).isoformat()
                            except Exception:
                                pass
                        cand["execution_mode"] = "vse_live_watchlist"
                        cand["watchlist"] = True
                        cand["next_day_touch"] = True
                        cand["frozen_daily_signal"] = True
                        cand["structural_stop"] = stats.get("structural_stop")
                        cand["signal_atr"] = stats.get("signal_atr")
                        cand["signal_atr_period"] = stats.get("signal_atr_period")
                        cand["signal_atr_mult"] = stats.get("signal_atr_mult")
                        watch_date = (
                            cand.get("valid_date")
                            or cand.get("signal_date")
                            or cand.get("date")
                            or ""
                        )
                        cand["watch_id"] = f"{epic_key}:watch:{watch_date}"
                        cand["signal_id"] = cand["watch_id"]
                    candidates.append(cand)
            except Exception as e:
                self.stdout.write(
                    self.style.WARNING(f"{symbol:<14} {strat_nm}: error on FWD1: {e}")
                )

        min_setup_sharpe = MIN_SETUP_SHARPE
        # Drop candidates whose recent-adjusted setup Sharpe is below the configured floor before ranking/persistence.
        try:
            before_ct = len(candidates)
            filtered: List[Dict[str, Any]] = []
            skipped_filter_details: List[str] = []

            def _fmt_filter_num(val: Any) -> str:
                try:
                    num = float(val)
                    if math.isfinite(num):
                        return f"{num:.3f}"
                except Exception:
                    pass
                return "None"

            for cand in candidates:
                sc = cand.get("scores") or {}
                shp = sc.get("sharpe_recent_adjusted")
                if shp is None:
                    shp = sc.get("sharpe")
                if isinstance(shp, (int, float)) and float(shp) >= min_setup_sharpe:
                    filtered.append(cand)
                    continue
                if debug:
                    inst = cand.get("instrument") or {}
                    epic_dbg = (
                        str(inst.get("epic") or cand.get("epic") or "").strip().upper()
                    )
                    symbol_dbg = str(
                        inst.get("symbol") or inst.get("name") or epic_dbg or "?"
                    ).strip()
                    recent_dec = cand.get("recent_overlay_decision") or {}
                    if not isinstance(recent_dec, dict):
                        recent_dec = {}
                    skipped_filter_details.append(
                        "[sharpe-filter] skip "
                        f"{epic_dbg or symbol_dbg}: adjusted_setup_sharpe={_fmt_filter_num(shp)} < {min_setup_sharpe:.3f} "
                        f"base_sharpe={_fmt_filter_num(sc.get('sharpe'))} "
                        f"recent_reason={recent_dec.get('reason') or 'unknown'} "
                        f"recent_best_sharpe={_fmt_filter_num(recent_dec.get('recent_best_sharpe'))}"
                    )
            candidates = filtered
            if debug and before_ct != len(candidates):
                for msg in skipped_filter_details:
                    self.stdout.write(self.style.WARNING(msg))
                self.stdout.write(
                    self.style.WARNING(
                        f"[sharpe-filter] candidates filtered: {before_ct} -> {len(candidates)} "
                        f"(min adjusted setup Sharpe {min_setup_sharpe:.1f})"
                    )
                )
        except Exception:
            pass

        if not candidates:
            # If a universe filter is enforced, do NOT fallback outside that filter.
            if universe_terms:
                candidates_sorted = []
                top_k = 0
                best_today = None
            else:
                # Fallback: show USCOCOA by default so the frontend has a chart
                fallback_epic = "USCOCOA"
                inst_row = None
                for it in inst_list:
                    if (it.get("epic") or "").upper() == fallback_epic:
                        inst_row = it
                        break
                if inst_row is None:
                    inst_row = {
                        "symbol": "US Cocoa",
                        "name": "Cocoa US",
                        "epic": fallback_epic,
                    }

                # Try to fetch last candle to set date (UTC day boundary)
                fallback_date = None
                try:
                    df_fb = fetch_last_n_day_candles(
                        inst_row["epic"], headers, max_n=1, debug=debug
                    )
                    df_fb = _maybe_merge_partial_today(
                        df_fb,
                        inst_row["epic"],
                        headers,
                        tz_name="UTC",  # align to UTC
                        intraday_resolution="HOUR",
                        debug=debug,
                    )
                    if not df_fb.empty:
                        last_dt = (
                            df_fb.index[-1].to_pydatetime()
                            if hasattr(df_fb.index[-1], "to_pydatetime")
                            else None
                        )
                        fallback_date = (
                            last_dt.isoformat().split("T")[0] if last_dt else None
                        )
                except Exception:
                    pass

                fallback_best = {
                    "date": fallback_date,
                    "instrument": {
                        "symbol": inst_row.get("symbol"),
                        "name": inst_row.get("name"),
                        "epic": inst_row.get("epic"),
                    },
                    "strategy": "—",
                    "side": None,
                    "entry": None,
                    "stop": None,
                    "scores": {"win_rate": None, "ann_return": None, "tpm": None},
                    "raw": {"_fallback": True},
                }
                candidates_sorted = []
                top_k = 0
                best_today = fallback_best

        # Pick top by blended setup policy score, then fall back to recent-adjusted Sharpe.
        def _score(
            cand: Dict[str, Any],
        ) -> Tuple[float, float, float, float, float, float]:
            sc = cand.get("scores") or {}
            policy_score = sc.get("setup_policy_score")
            shp = sc.get("sharpe_recent_adjusted")
            if shp is None:
                shp = sc.get("sharpe")
            recent = sc.get("recent_overlay_score")
            wr = sc.get("win_rate")
            ann = sc.get("ann_return")
            ec = cand.get("raw", {}).get("end_capital")
            return (
                float(policy_score) if isinstance(policy_score, (int, float)) else -1.0,
                float(shp) if isinstance(shp, (int, float)) else -1.0,
                float(recent) if isinstance(recent, (int, float)) else -1.0,
                float(wr) if isinstance(wr, (int, float)) else -1.0,
                float(ann) if isinstance(ann, (int, float)) else -1.0,
                float(ec) if isinstance(ec, (int, float)) else -1.0,
            )

        if candidates:
            candidates_sorted = sorted(candidates, key=_score, reverse=True)
            top_k = len(candidates_sorted)
            best_today = candidates_sorted[0]

        # If this run found nothing (e.g., due to a restrictive --universe), try to preserve
        # a previously found setup from earlier the same day so the UI doesn't regress to
        # a fallback/empty state.
        if not next_day_touch:
            try:
                if (not candidates) and (not best_today):
                    # Resolve base_dir to read current files
                    _bd = None
                    try:
                        _bd = getattr(dj_settings, "BASE_DIR", None)
                    except Exception:
                        _bd = None
                    if not _bd:
                        _bd = os.getcwd()
                    # Use UTC day to match frontend logic
                    _today_str = datetime.utcnow().strftime("%Y-%m-%d")
                    # Try aggregator first, but only if it is for today
                    agg_path = os.path.join(str(_bd), "data", "day_setups.json")
                    chosen = None
                    if os.path.exists(agg_path):
                        try:
                            with open(agg_path, "r", encoding="utf-8") as af:
                                agg_cur = json.load(af) or {}
                            agg_date = (agg_cur or {}).get("date")
                            if isinstance(agg_date, str) and agg_date == _today_str:
                                items = (agg_cur or {}).get("items") or []

                                # pick latest by generated_at_utc
                                def _ts(x):
                                    try:
                                        return datetime.fromisoformat(
                                            (x.get("generated_at_utc") or "").replace(
                                                "Z", "+00:00"
                                            )
                                        )
                                    except Exception:
                                        return datetime.min

                                if isinstance(items, list) and items:
                                    items.sort(key=_ts, reverse=True)
                                    chosen = items[0]
                        except Exception:
                            chosen = None
                    # Fallback to previous setup_of_the_day.json only if it belongs to today
                    if chosen is None:
                        sop = os.path.join(str(_bd), "data", "setup_of_the_day.json")
                        if os.path.exists(sop):
                            try:
                                with open(sop, "r", encoding="utf-8") as sf:
                                    prev = json.load(sf) or {}
                                b = prev.get("best") if isinstance(prev, dict) else None
                                # Avoid using explicit fallback entries (strategy "—") and require same-day
                                b_date = (
                                    (b or {}).get("date")
                                    if isinstance(b, dict)
                                    else None
                                )
                                if (
                                    isinstance(b, dict)
                                    and (b.get("strategy") or "-") != "—"
                                    and b.get("side") is not None
                                    and isinstance(b_date, str)
                                    and b_date == _today_str
                                ):
                                    chosen = b
                            except Exception:
                                chosen = None
                    if isinstance(chosen, dict):
                        best_today = chosen
                        candidates_sorted = []
                        top_k = 0
            except Exception:
                pass

        # Final weekend guard: if today is Sat/Sun (UTC) and the selected
        # best setup is for a non-crypto instrument (i.e., those that skip weekends),
        # suppress it and fall back to the neutral placeholder so no weekend email is sent.
        try:

            def _is_weekend_local() -> bool:
                try:
                    wd = datetime.now(timezone.utc).weekday()
                    return wd >= 5
                except Exception:
                    return False

            if (
                isinstance(best_today, dict)
                and best_today
                and (best_today.get("strategy") or "-") != "—"
                and best_today.get("side") is not None
            ):
                inst0 = best_today.get("instrument") or {}
                ep0 = inst0.get("epic")
                if _is_weekend_local() and (not _is_crypto_epic(ep0)):
                    # Build the same neutral fallback used above
                    fallback_epic = "USCOCOA"
                    inst_row = None
                    for it in inst_list:
                        if (it.get("epic") or "").upper() == fallback_epic:
                            inst_row = it
                            break
                    if inst_row is None:
                        inst_row = {
                            "symbol": "US Cocoa",
                            "name": "Cocoa US",
                            "epic": fallback_epic,
                        }

                    fallback_date = None
                    try:
                        df_fb = fetch_last_n_day_candles(
                            inst_row["epic"], headers, max_n=1, debug=debug
                        )
                        df_fb = _maybe_merge_partial_today(
                            df_fb,
                            inst_row["epic"],
                            headers,
                            tz_name="UTC",  # align to UTC
                            intraday_resolution="HOUR",
                            debug=debug,
                        )
                        if not df_fb.empty:
                            last_dt = (
                                df_fb.index[-1].to_pydatetime()
                                if hasattr(df_fb.index[-1], "to_pydatetime")
                                else None
                            )
                            fallback_date = (
                                last_dt.isoformat().split("T")[0] if last_dt else None
                            )
                    except Exception:
                        pass

                    best_today = {
                        "date": fallback_date,
                        "instrument": {
                            "symbol": inst_row.get("symbol"),
                            "name": inst_row.get("name"),
                            "epic": inst_row.get("epic"),
                        },
                        "strategy": "—",
                        "side": None,
                        "entry": None,
                        "stop": None,
                        "scores": {"win_rate": None, "ann_return": None, "tpm": None},
                        "raw": {"_fallback": True},
                    }
                    candidates_sorted = []
                    top_k = 0
        except Exception:
            pass

        # If the selected best is already an open VSE trade, skip it and allow next-best picks.
        try:
            if (
                (not next_day_touch)
                and isinstance(best_today, dict)
                and (best_today.get("strategy") or "-") != "—"
                and best_today.get("side") is not None
            ):
                inst_bt = best_today.get("instrument") or {}
                bt_epic = (inst_bt.get("epic") or "").upper()
                base_dir_flag = (
                    getattr(dj_settings, "BASE_DIR", None) if dj_settings else None
                )
                if not base_dir_flag:
                    base_dir_flag = os.getcwd()
                ot_path = os.path.join(str(base_dir_flag), "data", "open_trades.json")
                already_open = False
                open_today = False
                try:
                    today_utc = datetime.now(timezone.utc).date().isoformat()
                except Exception:
                    today_utc = None
                if os.path.exists(ot_path):
                    try:
                        with open(ot_path, "r", encoding="utf-8") as f:
                            open_trades = json.load(f) or []
                        if isinstance(open_trades, list):
                            for rec in open_trades:
                                try:
                                    ep = (rec.get("epic") or "").upper()
                                    # Treat any open position in the same epic as a conflict (ignore side)
                                    if ep == bt_epic:
                                        already_open = True
                                        try:
                                            ent = rec.get("entry_time_utc")
                                            if isinstance(ent, str) and ent:
                                                ent_date = ent.split("T")[0]
                                                if today_utc and ent_date == today_utc:
                                                    open_today = True
                                        except Exception:
                                            pass
                                        break
                                except Exception:
                                    continue
                    except Exception:
                        already_open = False
                if already_open:
                    # Notify owner about skipped setup due to an already open epic (unless preview-only).
                    if not preview_only:
                        try:
                            try:
                                chosen = (
                                    best_today  # capture candidate before re-ranking
                                )
                            except Exception:
                                chosen = None
                            if not open_today:
                                self._notify_owner_skip(
                                    "epic_already_open", chosen, None
                                )
                            elif debug:
                                self.stdout.write(
                                    self.style.WARNING(
                                        f"[skip-email] epic already open and executed today ({bt_epic}); suppressing owner skip email"
                                    )
                                )
                        except Exception:
                            pass
        except Exception:
            pass

        # If max concurrent trades (4) are already open, suppress today's setup
        # by flipping to a neutral fallback so no subscriber email is sent and
        # the UI shows a clear "no setup found" for today.
        try:
            if (
                (not next_day_touch)
                and isinstance(best_today, dict)
                and (best_today.get("strategy") or "-") != "—"
                and best_today.get("side") is not None
            ):
                base_dir_flag = (
                    getattr(dj_settings, "BASE_DIR", None) if dj_settings else None
                )
                if not base_dir_flag:
                    base_dir_flag = os.getcwd()
                ot_path = os.path.join(str(base_dir_flag), "data", "open_trades.json")
                current_trades = 0
                if os.path.exists(ot_path):
                    try:
                        with open(ot_path, "r", encoding="utf-8") as f:
                            open_trades = json.load(f) or []
                        if isinstance(open_trades, list):
                            for rec in open_trades:
                                try:
                                    if not isinstance(rec, dict):
                                        continue
                                    # Skip dry-run/preview records
                                    if bool(rec.get("dry_run")):
                                        continue
                                    current_trades += 1
                                except Exception:
                                    current_trades += 1
                    except Exception:
                        current_trades = 0
                if current_trades >= 4:
                    # Notify owner about skipped setup due to capacity full (unless preview-only).
                    if not preview_only:
                        try:
                            try:
                                chosen = best_today  # capture candidate before fallback
                            except Exception:
                                chosen = None
                            self._notify_owner_skip(
                                "capacity_full", chosen, current_trades
                            )
                        except Exception:
                            pass
                    # Build a neutral fallback to signal "no setup today" to the frontend and to suppress emails
                    fallback_epic = "USCOCOA"
                    inst_row = None
                    try:
                        # Try to resolve Cocoa in instrument universe for nicer name
                        for it in build_instrument_universe(
                            "data/manual_instruments.json"
                        ):
                            if (it.get("epic") or "").upper() == fallback_epic:
                                inst_row = it
                                break
                    except Exception:
                        inst_row = None
                    if inst_row is None:
                        inst_row = {
                            "symbol": "US Cocoa",
                            "name": "Cocoa US",
                            "epic": fallback_epic,
                        }
                    # Try to fetch last candle date for fallback date context (UTC day boundary)
                    fb_date = None
                    try:
                        headers2 = {}
                        try:
                            headers2 = get_token_headers_with_retry(
                                debug=debug, retries=1, base_delay=0.5
                            )
                        except Exception:
                            headers2 = get_token_headers()
                        df_fb2 = fetch_last_n_day_candles(
                            inst_row["epic"], headers2, max_n=1, debug=debug
                        )
                        df_fb2 = _maybe_merge_partial_today(
                            df_fb2,
                            inst_row["epic"],
                            headers2,
                            tz_name="UTC",  # align to UTC
                            intraday_resolution="HOUR",
                            debug=debug,
                        )
                        if df_fb2 is not None and not df_fb2.empty:
                            _ldt = df_fb2.index[-1]
                            try:
                                _ldt = _ldt.to_pydatetime()
                            except Exception:
                                pass
                            fb_date = str(_ldt.isoformat()).split("T")[0]
                    except Exception:
                        fb_date = None
                    best_today = {
                        "date": fb_date,
                        "instrument": {
                            "symbol": inst_row.get("symbol"),
                            "name": inst_row.get("name"),
                            "epic": inst_row.get("epic"),
                        },
                        "strategy": "—",
                        "side": None,
                        "entry": None,
                        "stop": None,
                        "scores": {"win_rate": None, "ann_return": None, "tpm": None},
                        "raw": {"_fallback": True},
                    }
                    candidates_sorted = []
                    top_k = 0
        except Exception:
            pass

        # Drop any candidates whose epic is already open (ignore side).
        # If the best candidate was open, promote the next-best.
        try:
            if not next_day_touch:
                base_dir_flag = (
                    getattr(dj_settings, "BASE_DIR", None) if dj_settings else None
                )
                if not base_dir_flag:
                    base_dir_flag = os.getcwd()
                ot_path2 = os.path.join(str(base_dir_flag), "data", "open_trades.json")
                open_epics: set[str] = set()
                if os.path.exists(ot_path2):
                    try:
                        with open(ot_path2, "r", encoding="utf-8") as f:
                            open_trades2 = json.load(f) or []
                        if isinstance(open_trades2, list):
                            for rec in open_trades2:
                                try:
                                    ep = (
                                        (rec.get("instrument") or {}).get("epic")
                                        or rec.get("epic")
                                        or ""
                                    )
                                    ep = str(ep).strip().upper()
                                    if ep:
                                        open_epics.add(ep)
                                except Exception:
                                    continue
                    except Exception:
                        open_epics = set()
                if (
                    open_epics
                    and isinstance(candidates_sorted, list)
                    and candidates_sorted
                ):

                    def _ep(x):
                        try:
                            return (
                                str(
                                    ((x or {}).get("instrument") or {}).get("epic")
                                    or ""
                                )
                                .strip()
                                .upper()
                            )
                        except Exception:
                            return ""

                    filtered = [
                        c for c in candidates_sorted if _ep(c) not in open_epics
                    ]
                    if len(filtered) != len(candidates_sorted):
                        candidates_sorted = filtered
                        top_k = len(filtered)
                    if candidates_sorted:
                        best_today = candidates_sorted[0]
                    else:
                        best_today = None
        except Exception:
            pass

        # Persist for frontend consumption (two locations for convenience)
        payload = {
            "generated_at_utc": datetime.utcnow()
            .replace(tzinfo=timezone.utc)
            .isoformat(),
            "best": best_today,
            "candidates": candidates_sorted[:top_k] if candidates else [],
            "count": len(candidates_sorted) if candidates else 0,
            "top_k": top_k if candidates else 0,
            "next_day_touch": bool(next_day_touch),
        }

        # Preview-only mode: do not write any files or send emails; just print
        # which setup would be selected as Setup of the Day.
        if preview_only:
            bt = best_today or {}
            inst = (bt.get("instrument") or {}) if isinstance(bt, dict) else {}

            def _print_candidate(cand: Dict[str, Any], label: str) -> None:
                inst2 = (cand.get("instrument") or {}) if isinstance(cand, dict) else {}
                sym = inst2.get("symbol") or "—"
                name = inst2.get("name") or sym
                epic = inst2.get("epic") or "—"
                side = cand.get("side") or "—"
                entry = cand.get("entry")
                stop = cand.get("stop")
                scores = cand.get("scores") or {}
                sharpe = scores.get("sharpe")
                win_rate = scores.get("win_rate")
                ann_ret = scores.get("ann_return")
                self.stdout.write(self.style.SUCCESS(label))
                self.stdout.write(f"  Date: {cand.get('date')}")
                self.stdout.write(f"  Instrument: {name} ({sym}, epic={epic})")
                self.stdout.write(f"  Strategy: {cand.get('strategy')}")
                self.stdout.write(f"  Side: {side}")
                self.stdout.write(f"  Entry: {entry}  Stop: {stop}")
                if next_day_touch:
                    valid_date = cand.get("valid_date") or "—"
                    watch_id = cand.get("watch_id") or cand.get("signal_id") or "—"
                    self.stdout.write(
                        f"  Execution mode: live VSE watchlist for {valid_date}"
                    )
                    self.stdout.write(f"  Watch ID: {watch_id}")
                    self.stdout.write(
                        f"  Frozen D entry_trigger: {_fmt_px(cand.get('entry_trigger') or cand.get('entry'))}  "
                        f"stop: {_fmt_px(cand.get('stop'))}"
                    )
                self.stdout.write(
                    f"  Sharpe: {sharpe}  Win rate: {win_rate}  Ann. return: {ann_ret}"
                )
                explanation = cand.get("explanation")
                if explanation:
                    self.stdout.write("  Explanation:")
                    self.stdout.write(f"    {explanation}")

            if not bt:
                self.stdout.write(
                    self.style.WARNING(
                        "Dry-run preview: no setup would be selected today."
                    )
                )
            elif (bt.get("raw") or {}).get("_fallback"):
                name = inst.get("name") or inst.get("symbol") or "—"
                epic = inst.get("epic") or "—"
                self.stdout.write(
                    self.style.WARNING(
                        f"Dry-run preview: no strategy-based setup found; fallback instrument would be {name} (epic={epic})."
                    )
                )
            else:
                cand_list = (
                    candidates_sorted if isinstance(candidates_sorted, list) else []
                )
                if not cand_list:
                    cand_list = [bt]

                def _c_epic(c: Dict[str, Any]) -> str:
                    try:
                        return (
                            str(((c.get("instrument") or {}).get("epic") or ""))
                            .strip()
                            .upper()
                        )
                    except Exception:
                        return ""

                def _c_strategy(c: Dict[str, Any]) -> str:
                    try:
                        return str(c.get("strategy") or "").strip().lower()
                    except Exception:
                        return ""

                def _c_side(c: Dict[str, Any]) -> str:
                    try:
                        return str(c.get("side") or "").strip().lower()
                    except Exception:
                        return ""

                best_key = (_c_epic(bt), _c_strategy(bt), _c_side(bt))
                cand_list = [
                    c
                    for c in cand_list
                    if (_c_epic(c), _c_strategy(c), _c_side(c)) != best_key
                ]
                total = 1 + len(cand_list)
                _print_candidate(bt, "Dry-run preview: Setup of the Day candidate")
                for idx, cand in enumerate(cand_list, start=2):
                    _print_candidate(
                        cand, f"Dry-run preview: Candidate {idx} of {total}"
                    )
            if debug:
                try:
                    self.stdout.write(json.dumps(payload, indent=2))
                except Exception:
                    pass
            return

        # Resolve absolute output path under the Django BASE_DIR when available
        base_dir = None
        try:
            base_dir = getattr(dj_settings, "BASE_DIR", None)
        except Exception:
            base_dir = None
        if not base_dir:
            base_dir = os.getcwd()
        out_path = os.path.join(str(base_dir), "data", "setup_of_the_day.json")
        os.makedirs(os.path.dirname(out_path), exist_ok=True)

        if next_day_touch:
            try:

                def _sig_epic(sig: Dict[str, Any]) -> str:
                    inst = sig.get("instrument") or {}
                    ep = inst.get("epic") or sig.get("epic") or ""
                    return str(ep).strip().upper()

                def _sig_id(sig: Dict[str, Any]) -> str:
                    sid = sig.get("signal_id")
                    if isinstance(sid, str) and sid.strip():
                        return sid.strip()
                    wid = sig.get("watch_id")
                    if isinstance(wid, str) and wid.strip():
                        return wid.strip()
                    side = str(sig.get("side") or "watch").strip().lower()
                    if side not in {"long", "short"}:
                        side = "watch"
                    sig_date = (
                        sig.get("valid_date")
                        or sig.get("signal_date")
                        or sig.get("date")
                        or ""
                    )
                    return f"{_sig_epic(sig)}:{side}:{sig_date}"

                preserved: List[Dict[str, Any]] = []
                if os.path.exists(out_path):
                    try:
                        with open(out_path, "r", encoding="utf-8") as f:
                            existing = json.load(f) or {}
                        items = []
                        if isinstance(existing, dict):
                            cands = existing.get("candidates")
                            if isinstance(cands, list):
                                items.extend([c for c in cands if isinstance(c, dict)])
                            best = existing.get("best")
                            if isinstance(best, dict):
                                items.append(best)
                        for sig in items:
                            if not sig.get("next_day_touch"):
                                continue
                            ep = _sig_epic(sig)
                            if ep and ep in run_epics:
                                continue
                            preserved.append(sig)
                    except Exception:
                        preserved = []

                new_items: List[Dict[str, Any]] = []
                cands = payload.get("candidates")
                if isinstance(cands, list):
                    new_items.extend([c for c in cands if isinstance(c, dict)])
                bt = payload.get("best")
                if isinstance(bt, dict) and bt.get("next_day_touch"):
                    new_items.append(bt)

                combined = preserved + new_items
                by_id: Dict[str, Dict[str, Any]] = {}
                for sig in combined:
                    if not isinstance(sig, dict):
                        continue
                    sid = _sig_id(sig)
                    if not sid:
                        continue
                    by_id[sid] = sig
                combined_list = list(by_id.values())
                if combined_list:
                    combined_sorted = sorted(combined_list, key=_score, reverse=True)
                    payload["candidates"] = combined_sorted
                    payload["count"] = len(combined_sorted)
                    payload["top_k"] = len(combined_sorted)
                    payload["best"] = combined_sorted[0]
            except Exception:
                pass

        # Guard against server clock drift: do not move generated_at_utc backwards
        try:
            if os.path.exists(out_path):
                with open(out_path, "r", encoding="utf-8") as f:
                    existing = json.load(f)
                old_ts = (existing or {}).get("generated_at_utc")
                if isinstance(old_ts, str) and old_ts:
                    try:
                        new_dt = datetime.fromisoformat(
                            payload["generated_at_utc"].replace("Z", "+00:00")
                        )
                        old_dt = datetime.fromisoformat(old_ts.replace("Z", "+00:00"))
                        if new_dt < old_dt:
                            # Keep the previous generated_at_utc to avoid confusing regressions
                            payload["generated_at_utc"] = old_ts
                    except Exception:
                        pass
        except Exception:
            # Non-fatal; proceed with write
            pass

        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)

        # Removed writing to static/data/setup_of_the_day.json to avoid public exposure
        # If needed in the future, serve the data via a protected endpoint instead.

        # Update lightweight history of recent setups for UI (keep last 14 days)
        try:
            hist_path = os.path.join(str(base_dir), "data", "setup_history.json")
            os.makedirs(os.path.dirname(hist_path), exist_ok=True)
            history = []
            if os.path.exists(hist_path):
                try:
                    with open(hist_path, "r", encoding="utf-8") as hf:
                        history = json.load(hf) or []
                    if not isinstance(history, list):
                        history = []
                except Exception:
                    history = []
            full_hist_path = os.path.join(
                str(base_dir), "data", "setup_history_full.json"
            )
            os.makedirs(os.path.dirname(full_hist_path), exist_ok=True)
            full_history = []
            if os.path.exists(full_hist_path):
                try:
                    with open(full_hist_path, "r", encoding="utf-8") as fhf:
                        full_history = json.load(fhf) or []
                    if not isinstance(full_history, list):
                        full_history = []
                except Exception:
                    full_history = []

            # Normalize and append today's entry
            bt = best_today or {}
            inst = (bt.get("instrument") or {}) if isinstance(bt, dict) else {}
            # Compute risk% and size estimate for history snapshot (best-effort)
            _risk_pct_hist = None
            _size_est_hist = None
            try:
                rp = (
                    ((bt.get("raw") or {}).get("risk_pct"))
                    if isinstance(bt.get("raw"), dict)
                    else None
                )
                _risk_pct_hist = float(rp) if isinstance(rp, (int, float)) else 0.01
            except Exception:
                _risk_pct_hist = 0.01
            try:
                # Load last account equity
                eq = None
                base_dir2 = getattr(dj_settings, "BASE_DIR", None) or os.getcwd()
                snap2 = os.path.join(str(base_dir2), "data", "account_snapshot.json")
                if os.path.exists(snap2):
                    with open(snap2, "r", encoding="utf-8") as sf2:
                        snapj = json.load(sf2) or {}
                    val = snapj.get("equity")
                    if isinstance(val, (int, float)):
                        eq = float(val)
                en = bt.get("entry")
                stp = bt.get("stop")
                if (
                    eq is not None
                    and isinstance(en, (int, float))
                    and isinstance(stp, (int, float))
                    and en != stp
                ):
                    dist = abs(float(en) - float(stp))
                    if dist > 0:
                        _size_est_hist = (float(eq) * float(_risk_pct_hist)) / float(
                            dist
                        )
            except Exception:
                _size_est_hist = None
            entry = {
                "date": bt.get("date"),
                "instrument": {
                    "symbol": inst.get("symbol"),
                    "name": inst.get("name"),
                    "epic": inst.get("epic"),
                    "tv_symbol": inst.get("tv_symbol"),
                },
                "strategy": bt.get("strategy"),
                "side": bt.get("side"),
                "entry": bt.get("entry"),
                "stop": bt.get("stop"),
                "risk_pct": (
                    float(_risk_pct_hist)
                    if isinstance(_risk_pct_hist, (int, float))
                    else None
                ),
                "size_est": (
                    float(_size_est_hist)
                    if isinstance(_size_est_hist, (int, float))
                    else None
                ),
            }

            def _key(d):
                try:
                    return datetime.fromisoformat((d or "").replace("Z", "+00:00"))
                except Exception:
                    return datetime.min

            # De-duplicate by date (replace if exists) for 14-day history
            by_date = {}
            for it in history:
                d = it.get("date") if isinstance(it, dict) else None
                if d:
                    by_date[d] = it
            if entry.get("date"):
                by_date[entry["date"]] = entry
            # Keep last 14 by date (desc)
            new_hist = list(by_date.values())
            new_hist.sort(key=lambda it: _key((it or {}).get("date")), reverse=True)
            new_hist = new_hist[:14]
            with open(hist_path, "w", encoding="utf-8") as hf:
                json.dump(new_hist, hf, indent=2)
            # Append to full history (no trimming)
            full_by_date = {}
            for it in full_history:
                d = it.get("date") if isinstance(it, dict) else None
                if d:
                    full_by_date[d] = it
            if entry.get("date"):
                full_by_date[entry["date"]] = entry
            full_hist = list(full_by_date.values())
            full_hist.sort(key=lambda it: _key((it or {}).get("date")), reverse=True)
            with open(full_hist_path, "w", encoding="utf-8") as fhf:
                json.dump(full_hist, fhf, indent=2)
        except Exception:
            pass

        self.stdout.write(self.style.SUCCESS(f"Setup of the Day saved → {out_path}"))
        if debug:
            self.stdout.write(json.dumps(payload, indent=2))

        # Aggregate multi-run setups per day for frontend (display all same-day setups)
        try:
            today = None
            # Determine aggregation date (prefer best_today date; fallback to generated_at UTC date)
            try:
                bt = best_today or {}
                today = (bt.get("date") or "").strip()
            except Exception:
                today = None
            if not today:
                try:
                    today = (
                        (payload.get("generated_at_utc", "").split("T")[0])
                        if isinstance(payload, dict)
                        else None
                    )
                except Exception:
                    today = None

            base_dir2 = getattr(dj_settings, "BASE_DIR", None) if dj_settings else None
            if not base_dir2:
                base_dir2 = os.getcwd()
            day_path = os.path.join(str(base_dir2), "data", "day_setups.json")
            os.makedirs(os.path.dirname(day_path), exist_ok=True)

            # In next-day-touch mode, the frontend should only show executed setups.
            # Keep the file date fresh (reset only when the day changes), but do not
            # append candidates from the daily run.
            if next_day_touch:
                agg = {
                    "date": today,
                    "items": [],
                    "last_generated_at_utc": payload.get("generated_at_utc"),
                }
                if os.path.exists(day_path):
                    try:
                        with open(day_path, "r", encoding="utf-8") as df:
                            cur = json.load(df) or {}
                        if isinstance(cur, dict):
                            agg = cur
                    except Exception:
                        pass
                # Reset only when the day changes; preserve executed items for the same day.
                if (agg or {}).get("date") != today:
                    agg = {
                        "date": today,
                        "items": [],
                        "last_generated_at_utc": payload.get("generated_at_utc"),
                    }
                else:
                    agg["last_generated_at_utc"] = payload.get("generated_at_utc")
                with open(day_path, "w", encoding="utf-8") as df:
                    json.dump(agg, df, indent=2)
            else:
                # Load current aggregate
                agg = {
                    "date": today,
                    "items": [],
                    "last_generated_at_utc": payload.get("generated_at_utc"),
                }
                if os.path.exists(day_path):
                    try:
                        with open(day_path, "r", encoding="utf-8") as df:
                            cur = json.load(df) or {}
                        if isinstance(cur, dict):
                            agg = cur
                    except Exception:
                        pass

                # Reset if file is for a different day
                if (agg or {}).get("date") != today:
                    agg = {
                        "date": today,
                        "items": [],
                        "last_generated_at_utc": payload.get("generated_at_utc"),
                    }

                # Load last account equity (for size estimate fields)
                acct_equity = None
                try:
                    snap_p = os.path.join(
                        str(base_dir2), "data", "account_snapshot.json"
                    )
                    if os.path.exists(snap_p):
                        with open(snap_p, "r", encoding="utf-8") as sf:
                            snapj = json.load(sf) or {}
                        ev = snapj.get("equity")
                        if isinstance(ev, (int, float)):
                            acct_equity = float(ev)
                except Exception:
                    acct_equity = None

                # Build items from current run: include all real candidates (exclude fallback and null sides)
                run_items = []
                try:
                    cands = candidates_sorted if candidates else []
                    for c in cands:
                        if not isinstance(c, dict):
                            continue
                        if (c.get("strategy") or "-") == "—":
                            continue
                        if c.get("side") is None:
                            continue
                        x = dict(c)
                        x["generated_at_utc"] = payload.get("generated_at_utc")
                        # Attach risk_pct and size estimate for UI convenience
                        try:
                            rp = (
                                ((c.get("raw") or {}).get("risk_pct"))
                                if isinstance(c.get("raw"), dict)
                                else None
                            )
                            rp = float(rp) if isinstance(rp, (int, float)) else 0.01
                        except Exception:
                            rp = 0.01
                        size_est = None
                        try:
                            en = c.get("entry")
                            stp = c.get("stop")
                            if (
                                acct_equity is not None
                                and isinstance(en, (int, float))
                                and isinstance(stp, (int, float))
                                and en != stp
                            ):
                                dist = abs(float(en) - float(stp))
                                if dist > 0:
                                    size_est = (float(acct_equity) * float(rp)) / float(
                                        dist
                                    )
                        except Exception:
                            size_est = None
                        x["risk_pct"] = float(rp)
                        if isinstance(size_est, (int, float)):
                            x["size_est"] = float(size_est)
                        run_items.append(x)
                except Exception:
                    run_items = []

                # If there were no explicit candidates but we have a real best_today, include it
                if (
                    (not run_items)
                    and isinstance(best_today, dict)
                    and best_today
                    and (best_today.get("strategy") or "-") != "—"
                    and best_today.get("side") is not None
                ):
                    x = dict(best_today)
                    x["generated_at_utc"] = payload.get("generated_at_utc")
                    # Attach risk/size estimate for fallback item as well
                    try:
                        rp = (
                            ((x.get("raw") or {}).get("risk_pct"))
                            if isinstance(x.get("raw"), dict)
                            else None
                        )
                        rp = float(rp) if isinstance(rp, (int, float)) else 0.01
                    except Exception:
                        rp = 0.01
                    size_est = None
                    try:
                        en = x.get("entry")
                        stp = x.get("stop")
                        if (
                            acct_equity is not None
                            and isinstance(en, (int, float))
                            and isinstance(stp, (int, float))
                            and en != stp
                        ):
                            dist = abs(float(en) - float(stp))
                            if dist > 0:
                                size_est = (float(acct_equity) * float(rp)) / float(
                                    dist
                                )
                    except Exception:
                        size_est = None
                    x["risk_pct"] = float(rp)
                    if isinstance(size_est, (int, float)):
                        x["size_est"] = float(size_est)
                    run_items = [x]

                # Merge with existing aggregate, de-duplicate by (epic, strategy, side, date)
                existing = (agg.get("items") or []) if isinstance(agg, dict) else []
                merged = []
                seen = set()

                def _key(item: dict):
                    try:
                        inst = item.get("instrument") or {}
                        return (
                            (inst.get("epic") or "").upper(),
                            (item.get("strategy") or "").strip().lower(),
                            (str(item.get("side") or "").strip().lower()),
                            (item.get("date") or today or ""),
                        )
                    except Exception:
                        return None

                for it in existing + run_items:
                    k = _key(it)
                    if not k:
                        continue
                    if k in seen:
                        continue
                    seen.add(k)
                    merged.append(it)

                # Keep a reasonable cap to avoid unbounded file growth
                if len(merged) > 24:
                    merged = merged[:24]

                agg["items"] = merged
                agg["last_generated_at_utc"] = payload.get("generated_at_utc")
                with open(day_path, "w", encoding="utf-8") as df:
                    json.dump(agg, df, indent=2)
        except Exception:
            pass

        # Email delivery policy
        # - Default (no flag): send to subscribers only
        # - Debug (with --send-email): send to owner/--notify only (no subscribers)
        # - Override: set env SETUP_NO_EMAILS=1 to suppress any emails
        suppress = False
        try:
            val = os.environ.get("SETUP_NO_EMAILS", "")
            suppress = str(val).strip().lower() in ("1", "true", "yes", "on")
        except Exception:
            suppress = False

        non_fallback = best_today and not (
            (best_today.get("raw") or {}).get("_fallback")
        )
        if next_day_touch:
            if non_fallback and not suppress and opts.get("send_email"):
                try:
                    self._send_email(best_today, candidates_sorted, opts)
                    self.stdout.write(self.style.SUCCESS("Owner debug email sent."))
                except Exception as e:
                    self.stdout.write(
                        self.style.WARNING(f"Owner email send failed: {e}")
                    )
            elif non_fallback and suppress:
                self.stdout.write(
                    self.style.WARNING("Emails suppressed by SETUP_NO_EMAILS.")
                )
            elif non_fallback:
                self.stdout.write(
                    self.style.WARNING(
                        "next-day-touch active; skipping subscriber emails."
                    )
                )
            return
        if non_fallback and not suppress:
            if opts.get("send_email"):
                try:
                    self._send_email(best_today, candidates_sorted, opts)
                    self.stdout.write(self.style.SUCCESS("Owner debug email sent."))
                except Exception as e:
                    self.stdout.write(
                        self.style.WARNING(f"Owner email send failed: {e}")
                    )
            else:
                try:
                    # For subscribers, prefer aggregator within _send_to_subscribers; pass candidates for fallback only
                    self._send_to_subscribers(best_today, candidates_sorted)
                    self.stdout.write(self.style.SUCCESS("Subscriber emails sent."))
                except Exception as e:
                    self.stdout.write(
                        self.style.WARNING(f"Subscriber email send failed: {e}")
                    )
        elif non_fallback and suppress:
            self.stdout.write(
                self.style.WARNING("Emails suppressed by SETUP_NO_EMAILS.")
            )

    def _notify_owner_skip(self, reason, chosen=None, current_trades=None) -> None:
        """Send a minimal owner-only email when a setup is skipped (default on).

        Respects SETUP_NO_EMAILS to allow global suppression.
        """
        try:
            # Global suppression guard
            suppress = False
            try:
                val = os.environ.get("SETUP_NO_EMAILS", "")
                suppress = str(val).strip().lower() in ("1", "true", "yes", "on")
            except Exception:
                suppress = False
            if suppress:
                self.stdout.write(
                    self.style.WARNING(
                        "Owner skip email suppressed by SETUP_NO_EMAILS."
                    )
                )
                return

            from django.conf import settings as _s  # lazy import for email config

            recipient = getattr(_s, "NOTIFY_EMAIL", None) or getattr(
                _s, "DEFAULT_FROM_EMAIL", None
            )
            if not recipient:
                self.stdout.write(
                    self.style.WARNING(
                        "Owner skip email suppressed: NOTIFY_EMAIL not configured."
                    )
                )
                return

            # Extract minimal details about the skipped candidate
            nm = None
            ep = None
            side = None
            entry = None
            stop = None
            sharpe = None
            win_rate = None
            try:
                inst = (chosen or {}).get("instrument") or {}
                nm = inst.get("name") or inst.get("symbol") or "—"
                ep = inst.get("epic")
                side = (chosen or {}).get("side")
                entry = (chosen or {}).get("entry")
                stop = (chosen or {}).get("stop")
                sc = (chosen or {}).get("scores") or {}
                sharpe = sc.get("sharpe")
                win_rate = sc.get("win_rate")
            except Exception:
                pass

            parts = []
            try:
                parts.append(f"Reason: {str(reason).replace('_',' ')}")
                if isinstance(current_trades, int):
                    parts.append(f"Open trades: {current_trades}")
                if ep:
                    parts.append(f"Epic: {ep}")
                if side:
                    parts.append(f"Side: {side}")
                if isinstance(entry, (int, float)) and isinstance(stop, (int, float)):
                    parts.append(f"Entry: {entry}, Stop: {stop}")
                if isinstance(sharpe, (int, float)) or isinstance(
                    win_rate, (int, float)
                ):
                    parts.append(f"Sharpe: {sharpe}, Win rate: {win_rate}")
            except Exception:
                pass

            subj_reason = (
                "capacity full"
                if str(reason) == "capacity_full"
                else str(reason).replace("_", " ")
            )
            subject = f"Setup skipped ({subj_reason}): {nm or '—'}"
            body = "Setup skipped.\n" + "\n".join(parts)

            try:
                msg = EmailMultiAlternatives(subject, body, None, [recipient])
                msg.send(fail_silently=True)
                self.stdout.write(self.style.SUCCESS("Owner skip email sent."))
            except Exception as e:
                self.stdout.write(self.style.WARNING(f"Owner skip email failed: {e}"))
        except Exception:
            # keep failures non-fatal
            pass

    def _send_email(
        self, best: Dict[str, Any], cands: List[Dict[str, Any]], opts: Dict[str, Any]
    ) -> None:
        from django.conf import settings  # lazy import

        recipient = opts.get("notify") or getattr(settings, "NOTIFY_EMAIL", None)
        if not recipient:
            raise RuntimeError("No NOTIFY_EMAIL configured and --notify not provided")

        inst = best.get("instrument") or {}
        sym = inst.get("symbol") or "—"
        nm = inst.get("name") or sym
        strat = best.get("strategy") or "—"
        side = best.get("side") or "—"
        entry = best.get("entry")
        stop = best.get("stop")
        ep = inst.get("epic")
        tvsym = f"CAPITALCOM:{ep}" if ep else None
        tv_url = (
            f"https://www.tradingview.com/chart/?symbol={tvsym}"
            if tvsym
            else f"https://www.tradingview.com/search/?query={nm}"
        )
        site_url = (
            getattr(settings, "SITE_URL", "https://example.com")
            or "https://example.com"
        ).rstrip("/")

        multi = [c for c in (cands or []) if isinstance(c, dict)]
        subject = (
            f"Setups of the Day ({len(multi)}): {nm} ({side})"
            if len(multi) > 1
            else f"Setup of the Day: {nm} ({side})"
        )
        # GSLO policy: enabled when broker allows (crypto included)
        gslo_enabled = True

        # Compute account equity, risk%, and size estimate for owner email
        acct_equity = None
        try:
            base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
            snap_path = os.path.join(str(base_dir), "data", "account_snapshot.json")
            if os.path.exists(snap_path):
                with open(snap_path, "r", encoding="utf-8") as sf:
                    snap = json.load(sf) or {}
                val = snap.get("equity")
                if isinstance(val, (int, float)):
                    acct_equity = float(val)
        except Exception:
            acct_equity = None
        try:
            rp = (
                ((best.get("raw") or {}).get("risk_pct"))
                if isinstance(best.get("raw"), dict)
                else None
            )
            risk_pct = float(rp) if isinstance(rp, (int, float)) else 0.01
        except Exception:
            risk_pct = 0.01
        size_est = None
        try:
            if (
                acct_equity is not None
                and isinstance(entry, (int, float))
                and isinstance(stop, (int, float))
                and entry != stop
            ):
                dist = abs(float(entry) - float(stop))
                if dist > 0:
                    size_est = (float(acct_equity) * float(risk_pct)) / float(dist)
        except Exception:
            size_est = None

        # Build bilingual text content (EN + DE)
        exp = best.get("explanation")
        exp_en = None
        exp_de = None
        try:
            if isinstance(exp, dict):
                exp_en = exp.get("en")
                exp_de = exp.get("de")
            elif isinstance(exp, str):
                exp_en = exp
                exp_de = exp
        except Exception:
            exp_en = exp_de = None

        text_en = (
            f"Setup of the Day\n\n"
            f"Instrument: {nm} ({sym})\n"
            f"Side:      {side}\n"
            f"Order:     market with stop loss\n"
            f"Entry:     {_fmt_px(entry)}\n"
            f"Stop:      {_fmt_px(stop)}\n"
            + ("GSLO:     enabled (guaranteed stop)\n" if gslo_enabled else "")
            + f"Chart:     {tv_url}\n"
            + f"View:      {site_url}\n"
        )
        # Append risk and size estimate to owner text bodies
        try:
            text_en += f"Risk:      {risk_pct*100:.2f}%\n"
            if isinstance(size_est, (int, float)):
                text_en += f"Size (est): {_fmt_qty(size_est)}\n"
        except Exception:
            pass
        text_de = (
            f"Setup des Tages\n\n"
            f"Instrument: {nm} ({sym})\n"
            f"Richtung:   {side}\n"
            f"Auftrag:    Market mit Stopp Loss\n"
            f"Einstieg:   {_fmt_px(entry)}\n"
            f"Stopp:      {_fmt_px(stop)}\n"
            + ("GSLO:      aktiviert (garantierter Stopp)\n" if gslo_enabled else "")
            + f"Chart:     {tv_url}\n"
            + f"Öffnen:    {site_url}\n"
        )
        try:
            text_de += f"Risiko:    {risk_pct*100:.2f}%\n"
            if isinstance(size_est, (int, float)):
                text_de += f"Größe (Schätzung): {_fmt_qty(size_est)}\n"
        except Exception:
            pass
        exp = best.get("explanation")
        exp_text = None
        try:
            if isinstance(exp, dict):
                exp_text = exp.get("en") or exp.get("de")
            elif isinstance(exp, str):
                exp_text = exp
        except Exception:
            exp_text = None
        # Explanation intentionally omitted from emails
        expl_html = ""
        # Multi-setup text/html blocks
        multi_text = ""
        multi_html = ""
        sections_text_en = []
        sections_text_de = []
        if len(multi) > 0:
            sections = []
            # Identify the primary (best) to avoid duplicating it in sections
            try:
                best_inst = best.get("instrument") or {}
                best_epic = best_inst.get("epic") or None
                best_sym = best_inst.get("symbol") or None
                best_side = (best.get("side") or "").strip().lower()
                best_entry = best.get("entry")
            except Exception:
                best_epic = best_sym = best_side = best_entry = None
            for k, c in enumerate(multi, 1):
                inst2 = c.get("instrument") or {}
                nm2 = inst2.get("name") or inst2.get("symbol") or "—"
                sym2 = inst2.get("symbol") or (inst2.get("epic") or "—")
                sd2 = c.get("side") or "—"
                en2 = c.get("entry")
                st2 = c.get("stop")
                ep2 = inst2.get("epic")
                tv2 = f"CAPITALCOM:{ep2}" if ep2 else None
                url2 = (
                    f"https://www.tradingview.com/chart/?symbol={tv2}"
                    if tv2
                    else f"https://www.tradingview.com/search/?query={nm2}"
                )
                # Skip duplicating the primary setup
                try:
                    if (
                        (ep2 and best_epic and str(ep2) == str(best_epic))
                        and (best_entry == en2)
                        and (str(sd2).strip().lower() == best_side)
                    ):
                        continue
                    if (
                        (not ep2 and best_sym and (inst2.get("symbol") == best_sym))
                        and (best_entry == en2)
                        and (str(sd2).strip().lower() == best_side)
                    ):
                        continue
                except Exception:
                    pass
                # Per-candidate risk and size estimate (for text only)
                try:
                    rp2 = (
                        ((c.get("raw") or {}).get("risk_pct"))
                        if isinstance(c.get("raw"), dict)
                        else None
                    )
                    rp2 = float(rp2) if isinstance(rp2, (int, float)) else 0.01
                except Exception:
                    rp2 = 0.01
                se2 = None
                try:
                    if (
                        acct_equity is not None
                        and isinstance(en2, (int, float))
                        and isinstance(st2, (int, float))
                        and en2 != st2
                    ):
                        d2 = abs(float(en2) - float(st2))
                        if d2 > 0:
                            se2 = (float(acct_equity) * float(rp2)) / float(d2)
                except Exception:
                    se2 = None
                # Build a full section (metadata + links) for each additional setup
                sec = (
                    f'<div style="margin-top:20px;">'
                    f'<p style="margin:0 0 8px 0;"><strong>Instrument:</strong> {nm2} ({sym2})</p>'
                    f'<p style="margin:0 0 8px 0;"><strong>Side:</strong> {sd2}</p>'
                    f'<p style="margin:0 0 8px 0;"><strong>Order:</strong> market with stop loss</p>'
                    f"<p style=\"margin:0 0 8px 0;\"><strong>Entry (pre-close):</strong> {en2 if en2 is not None else '—'} &nbsp; &nbsp; <strong>Stop:</strong> {st2 if st2 is not None else '—'}</p>"
                    f'<p style="margin:12px 0;">\n'
                    f'  <a href="{site_url}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Open Dashboard</a>\n'
                    f"  &nbsp; &nbsp;\n"
                    f'  <a href="{url2}" style="color:#0b5cff;text-decoration:none;">Open TradingView</a>\n'
                    f"</p>"
                    f"</div>"
                )
                sections.append(sec)
                # Plain-text sections in EN and DE
                try:
                    sections_text_en.append(
                        (
                            f"Instrument: {nm2} ({sym2})\n"
                            f"Side:      {sd2}\n"
                            f"Order:     market with stop loss\n"
                            f"Entry:     {en2 if en2 is not None else '—'}\n"
                            f"Stop:      {st2 if st2 is not None else '—'}\n"
                            f"Chart:     {url2}\n"
                            f"View:      {site_url}\n"
                        )
                    )
                    sections_text_de.append(
                        (
                            f"Instrument: {nm2} ({sym2})\n"
                            f"Richtung:   {sd2}\n"
                            f"Auftrag:    Market mit Stopp Loss\n"
                            f"Einstieg:   {en2 if en2 is not None else '—'}\n"
                            f"Stopp:      {st2 if st2 is not None else '—'}\n"
                            f"Chart:      {url2}\n"
                            f"Öffnen:     {site_url}\n"
                        )
                    )
                except Exception:
                    pass
            multi_html = "".join(sections)
        html = f"""
        <div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220">
          <h2 style="margin:0 0 12px 0;">{'Setups of the Day' if len(multi)>1 else 'Setup of the Day'}</h2>
          <p style="margin:0 0 8px 0;"><strong>Instrument:</strong> {nm} ({sym})</p>

          <p style="margin:0 0 8px 0;"><strong>Side:</strong> {side}</p>
          <p style="margin:0 0 8px 0;"><strong>Order:</strong> market with stop loss</p>
          <p style="margin:0 0 8px 0;"><strong>Entry (pre-close):</strong> {_fmt_px(entry)} &nbsp; &nbsp; <strong>Stop:</strong> {_fmt_px(stop)}</p>
          {('<p style="margin:0 0 8px 0;"><strong>GSLO:</strong> enabled (guaranteed stop)</p>' if gslo_enabled else '')}
          {expl_html}
          <p style="margin:12px 0;">
            <a href="{site_url}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Open Dashboard</a>
            &nbsp; &nbsp;
            <a href="{tv_url}" style="color:#0b5cff;text-decoration:none;">Open TradingView</a>
          </p>
          {multi_html}
        </div>
        """
        # Inject risk and size as separate rows below Entry/Stop (EN)
        try:
            risk_parts = []
            try:
                risk_parts.append(f"<strong>Risk:</strong> {risk_pct*100:.2f}%")
            except Exception:
                pass
            try:
                if isinstance(size_est, (int, float)):
                    risk_parts.append(
                        f"<strong>Size (est):</strong> {_fmt_qty(size_est)}"
                    )
            except Exception:
                pass
            if risk_parts:
                entry_block = f'<p style="margin:0 0 8px 0;"><strong>Entry (pre-close):</strong> {_fmt_px(entry)} &nbsp; &nbsp; <strong>Stop:</strong> {_fmt_px(stop)}</p>'
                risk_rows = "".join(
                    [f'<p style="margin:0 0 8px 0;">{part}</p>' for part in risk_parts]
                )
                html = html.replace(
                    entry_block, entry_block + "\n          " + risk_rows
                )
        except Exception:
            pass

        # Mirror the multi-section layout in plain text by appending each additional section
        try:
            extra_en = (
                ("\n\n" + "\n\n".join(sections_text_en)) if sections_text_en else ""
            )
            extra_de = (
                ("\n\n" + "\n\n".join(sections_text_de)) if sections_text_de else ""
            )
        except Exception:
            extra_en = extra_de = ""
        msg = EmailMultiAlternatives(
            subject, text_en + extra_en + "\n\n" + text_de + extra_de, to=[recipient]
        )
        msg.attach_alternative(html, "text/html")
        msg.send(fail_silently=False)

    def _send_to_subscribers(
        self, best: Dict[str, Any], cands: Optional[List[Dict[str, Any]]] = None
    ) -> None:
        try:
            from core.models import Subscription  # lazy import
            from django.conf import settings
            from django.core.mail import EmailMultiAlternatives
        except Exception:
            return

        active = list(
            Subscription.objects.filter(is_active=True, confirmed_at__isnull=False)
        )
        if not active:
            return

        # Helpers for aggregator + signatures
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

        def _today_items() -> List[Dict[str, Any]]:
            try:
                base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
                day_path = os.path.join(str(base_dir), "data", "day_setups.json")
                if not os.path.exists(day_path):
                    return []
                with open(day_path, "r", encoding="utf-8") as f:
                    agg = json.load(f) or {}
                items = agg.get("items") if isinstance(agg, dict) else []
                if not isinstance(items, list):
                    return []
                # Determine if aggregator reflects today (UTC)
                from datetime import datetime, timezone

                today = (
                    datetime.utcnow().replace(tzinfo=timezone.utc).date().isoformat()
                )
                ag_date = str((agg or {}).get("date") or "")
                last_gen = str((agg or {}).get("last_generated_at_utc") or "")
                last_gen_date = None
                try:
                    if last_gen:
                        last_gen_date = (
                            datetime.fromisoformat(last_gen.replace("Z", "+00:00"))
                            .date()
                            .isoformat()
                        )
                except Exception:
                    last_gen_date = None
                use = (ag_date == today) or (last_gen_date == today)
                if not use:
                    # Also accept when any item has generated_at_utc for today
                    for it in items:
                        try:
                            ga = str((it or {}).get("generated_at_utc") or "")
                            if ga:
                                d = (
                                    datetime.fromisoformat(ga.replace("Z", "+00:00"))
                                    .date()
                                    .isoformat()
                                )
                                if d == today:
                                    use = True
                                    break
                        except Exception:
                            continue
                if not use:
                    return []
                # Dedupe by signature
                seen = set()
                out = []
                for it in items:
                    try:
                        k = _sig(it)
                        if k in seen:
                            continue
                        seen.add(k)
                        out.append(it)
                    except Exception:
                        continue
                return out
            except Exception:
                return []

        inst = best.get("instrument") or {}
        sym = inst.get("symbol") or "—"
        nm = inst.get("name") or sym
        strat = best.get("strategy") or "—"
        side = best.get("side") or "—"
        entry = best.get("entry")
        stop = best.get("stop")
        ep = inst.get("epic")
        tvsym = f"CAPITALCOM:{ep}" if ep else None
        tv_url = (
            f"https://www.tradingview.com/chart/?symbol={tvsym}"
            if tvsym
            else f"https://www.tradingview.com/search/?query={nm}"
        )
        site_url = (
            getattr(settings, "SITE_URL", "https://example.com")
            or "https://example.com"
        ).rstrip("/")

        # Precompute primary signature to exclude from the "other setups" list
        primary_sig = _sig(best)

        for sub in active:
            unsub_link = build_unsubscribe_link(sub, site_url)

            # Prefer aggregator items for today; fallback to deduped provided candidates
            items_today = _today_items()
            if items_today:
                multi_all = [c for c in items_today if isinstance(c, dict)]
            else:
                seen_c = set()
                multi_all = []
                for c in (cands or []) or []:
                    if not isinstance(c, dict):
                        continue
                    k = _sig(c)
                    if k in seen_c:
                        continue
                    seen_c.add(k)
                    multi_all.append(c)
            # Exclude primary setup from the additional list
            multi = [c for c in multi_all if _sig(c) != primary_sig]
            # Language preference
            lang = (getattr(sub, "language", "en") or "en").lower()
            # GSLO policy here too
            gslo_enabled = True
            # Localized texts
            if lang == "de":
                subject = f"{'Weitere Setups heute' if len(multi_all)>1 else 'Setup des Tages'}: {nm} ({side})"
                # Primary section (DE)
                text = (
                    f"Instrument: {nm} ({sym})\nRichtung:   {side}\nAuftrag:    Market mit Stopp Loss\nEinstieg:   {_fmt_px(entry)}\nStopp:      {_fmt_px(stop)}\n"
                    + (
                        "GSLO:      aktiviert (garantierter Stopp)\n"
                        if gslo_enabled
                        else ""
                    )
                    + f"Öffnen:    {site_url}\nChart:      {tv_url}\n"
                )
                # Additional sections (DE)
                sections_text = []
                try:
                    best_inst = best.get("instrument") or {}
                    best_epic = best_inst.get("epic") or None
                    best_sym = best_inst.get("symbol") or None
                    best_side = (best.get("side") or "").strip().lower()
                    best_entry = best.get("entry")
                except Exception:
                    best_epic = best_sym = best_side = best_entry = None
                for c in multi or []:
                    try:
                        inst2 = c.get("instrument") or {}
                        ep2 = inst2.get("epic")
                        sd2 = (c.get("side") or "").strip().lower()
                        en2 = c.get("entry")
                        if (
                            ep2
                            and best_epic
                            and str(ep2) == str(best_epic)
                            and en2 == best_entry
                            and sd2 == best_side
                        ) or (
                            (not ep2)
                            and best_sym
                            and inst2.get("symbol") == best_sym
                            and en2 == best_entry
                            and sd2 == best_side
                        ):
                            continue
                        nm2 = inst2.get("name") or inst2.get("symbol") or "—"
                        sym2 = inst2.get("symbol") or (inst2.get("epic") or "—")
                        st2 = c.get("stop")
                        tv2 = f"CAPITALCOM:{ep2}" if ep2 else None
                        url2 = (
                            f"https://www.tradingview.com/chart/?symbol={tv2}"
                            if tv2
                            else f"https://www.tradingview.com/search/?query={nm2}"
                        )
                        gslo2 = False
                        try:
                            gslo2 = True
                        except Exception:
                            gslo2 = False
                        section_de = (
                            f"\nInstrument: {nm2} ({sym2})\nRichtung:   {sd2}\nAuftrag:    Market mit Stopp Loss\nEinstieg:   {_fmt_px(en2)}\nStopp:      {_fmt_px(st2)}\n"
                            + (
                                "GSLO:      aktiviert (garantierter Stopp)\n"
                                if gslo2
                                else ""
                            )
                            + f"Öffnen:     {site_url}\nChart:      {url2}\n"
                        )
                        sections_text.append(section_de)
                    except Exception:
                        continue
                if sections_text:
                    text += "\n".join(sections_text) + "\n"
                # Unsubscribe last
                text += f"\nZum Abmelden: {unsub_link}\n"
            else:
                subject = f"{'Setups of the Day' if len(multi_all)>1 else 'Setup of the Day'}: {nm} ({side})"
                # Primary section (EN)
                text = (
                    f"Instrument: {nm} ({sym})\nSide: {side}\nOrder: market with stop loss\nEntry: {_fmt_px(entry)}\nStop: {_fmt_px(stop)}\n"
                    + ("GSLO: enabled (guaranteed stop)\n" if gslo_enabled else "")
                    + f"Open: {site_url}\nChart: {tv_url}\n"
                )
                # Additional sections (EN)
                sections_text = []
                try:
                    best_inst = best.get("instrument") or {}
                    best_epic = best_inst.get("epic") or None
                    best_sym = best_inst.get("symbol") or None
                    best_side = (best.get("side") or "").strip().lower()
                    best_entry = best.get("entry")
                except Exception:
                    best_epic = best_sym = best_side = best_entry = None
                for c in multi or []:
                    try:
                        inst2 = c.get("instrument") or {}
                        ep2 = inst2.get("epic")
                        sd2 = (c.get("side") or "").strip().lower()
                        en2 = c.get("entry")
                        if (
                            ep2
                            and best_epic
                            and str(ep2) == str(best_epic)
                            and en2 == best_entry
                            and sd2 == best_side
                        ) or (
                            (not ep2)
                            and best_sym
                            and inst2.get("symbol") == best_sym
                            and en2 == best_entry
                            and sd2 == best_side
                        ):
                            continue
                        nm2 = inst2.get("name") or inst2.get("symbol") or "—"
                        sym2 = inst2.get("symbol") or (inst2.get("epic") or "—")
                        st2 = c.get("stop")
                        tv2 = f"CAPITALCOM:{ep2}" if ep2 else None
                        url2 = (
                            f"https://www.tradingview.com/chart/?symbol={tv2}"
                            if tv2
                            else f"https://www.tradingview.com/search/?query={nm2}"
                        )
                        gslo2 = False
                        try:
                            gslo2 = True
                        except Exception:
                            gslo2 = False
                        section_en = (
                            f"\nInstrument: {nm2} ({sym2})\nSide: {sd2}\nOrder: market with stop loss\nEntry: {_fmt_px(en2)}\nStop: {_fmt_px(st2)}\n"
                            + ("GSLO: enabled (guaranteed stop)\n" if gslo2 else "")
                            + f"Open: {site_url}\nChart: {url2}\n"
                        )
                        sections_text.append(section_en)
                    except Exception:
                        continue
                if sections_text:
                    text += "\n".join(sections_text) + "\n"
                # Unsubscribe last
                text += f"\nTo unsubscribe: {unsub_link}\n"
            # Localized explanation for HTML
            exp = best.get("explanation")
            exp_en = None
            exp_de = None
            try:
                if isinstance(exp, dict):
                    exp_en = exp.get("en")
                    exp_de = exp.get("de")
                elif isinstance(exp, str):
                    exp_en = exp
                    exp_de = exp
            except Exception:
                exp_en = exp_de = None
            expl_html_en = ""
            expl_html_de = ""
            multi_text = ""
            multi_html = ""
            if len(multi) > 0:
                lines = ["\nOther setups today:"]
                sections = []
                for k, c in enumerate(multi, 1):
                    inst2 = c.get("instrument") or {}
                    nm2 = inst2.get("name") or inst2.get("symbol") or "—"
                    sd2 = c.get("side") or "—"
                    en2 = c.get("entry")
                    st2 = c.get("stop")
                    ep2 = inst2.get("epic")
                    tv2 = f"CAPITALCOM:{ep2}" if ep2 else None
                    url2 = (
                        f"https://www.tradingview.com/chart/?symbol={tv2}"
                        if tv2
                        else f"https://www.tradingview.com/search/?query={nm2}"
                    )
                    # Per-candidate risk and size estimate
                    try:
                        rp2 = (
                            ((c.get("raw") or {}).get("risk_pct"))
                            if isinstance(c.get("raw"), dict)
                            else None
                        )
                        rp2 = float(rp2) if isinstance(rp2, (int, float)) else 0.01
                    except Exception:
                        rp2 = 0.01
                    se2 = None
                    try:
                        if (
                            acct_equity is not None
                            and isinstance(en2, (int, float))
                            and isinstance(st2, (int, float))
                            and en2 != st2
                        ):
                            d2 = abs(float(en2) - float(st2))
                            if d2 > 0:
                                se2 = (float(acct_equity) * float(rp2)) / float(d2)
                    except Exception:
                        se2 = None
                    rtxt = f" risk={rp2*100:.2f}%" if isinstance(rp2, float) else ""
                    stxt = f" size≈{se2:.4f}" if isinstance(se2, (int, float)) else ""
                    lines.append(
                        f"  {k}. {nm2} — {sd2} | entry={_fmt_px(en2)} stop={_fmt_px(st2)}{rtxt}{(f' size≈{_fmt_qty(se2)}' if isinstance(se2, (int, float)) else '')} | {url2}"
                    )
                    # Localized labels for subscriber HTML
                    if lang == "de":
                        risk_lbl = "Risiko"
                        size_lbl = "Größe (Schätzung)"
                    else:
                        risk_lbl = "risk"
                        size_lbl = "size (est)"
                    # Build per-setup section (metadata + links) instead of list items
                    if lang == "de":
                        sec = (
                            f'<div style="margin-top:20px;">'
                            f"<p style=\"margin:0 0 8px 0;\"><strong>Instrument:</strong> {nm2} ({inst2.get('symbol') or inst2.get('epic') or '—'})</p>"
                            f'<p style="margin:0 0 8px 0;"><strong>Richtung:</strong> {sd2}</p>'
                            f'<p style="margin:0 0 8px 0;"><strong>Auftrag:</strong> Market mit Stopp Loss</p>'
                            f'<p style="margin:0 0 8px 0;"><strong>Einstieg (vor Schluss):</strong> {_fmt_px(en2)} &nbsp; &nbsp; <strong>Stopp:</strong> {_fmt_px(st2)}</p>'
                            f'<p style="margin:12px 0;">\n'
                            f'  <a href="{site_url}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Dashboard öffnen</a>\n'
                            f"  &nbsp; &nbsp;\n"
                            f'  <a href="{url2}" style="color:#0b5cff;text-decoration:none;">TradingView öffnen</a>\n'
                            f"</p>"
                            f"</div>"
                        )
                    else:
                        sec = (
                            f'<div style="margin-top:20px;">'
                            f"<p style=\"margin:0 0 8px 0;\"><strong>Instrument:</strong> {nm2} ({inst2.get('symbol') or inst2.get('epic') or '—'})</p>"
                            f'<p style="margin:0 0 8px 0;"><strong>Side:</strong> {sd2}</p>'
                            f'<p style="margin:0 0 8px 0;"><strong>Order:</strong> market with stop loss</p>'
                            f'<p style="margin:0 0 8px 0;"><strong>Entry (pre-close):</strong> {_fmt_px(en2)} &nbsp; &nbsp; <strong>Stop:</strong> {_fmt_px(st2)}</p>'
                            f'<p style="margin:12px 0;">\n'
                            f'  <a href="{site_url}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Open Dashboard</a>\n'
                            f"  &nbsp; &nbsp;\n"
                            f'  <a href="{url2}" style="color:#0b5cff;text-decoration:none;">Open TradingView</a>\n'
                            f"</p>"
                            f"</div>"
                        )
                    sections.append(sec)
                multi_text = "\n".join(lines) + "\n"
                multi_html = "".join(sections)
            if lang == "de":
                html = f"""
                <div style=\"font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220\">
                  <h2 style=\"margin:0 0 12px 0;\">{'Weitere Setups heute' if len(multi_all)>1 else 'Setup des Tages'}</h2>
                  <p style=\"margin:0 0 8px 0;\"><strong>Instrument:</strong> {nm} ({sym})</p>

                  <p style=\"margin:0 0 8px 0;\"><strong>Richtung:</strong> {side}</p>
                  <p style=\"margin:0 0 8px 0;\"><strong>Auftrag:</strong> Market mit Stopp Loss</p>
                  <p style=\"margin:0 0 8px 0;\"><strong>Einstieg (vor Schluss):</strong> {_fmt_px(entry)} &nbsp; &nbsp; <strong>Stopp:</strong> {_fmt_px(stop)}</p>
                  {expl_html_de}
                  <p style=\"margin:12px 0;\">\n                    <a href=\"{site_url}\" style=\"background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;\">Dashboard öffnen</a>\n                    &nbsp; &nbsp;\n                    <a href=\"{tv_url}\" style=\"color:#0b5cff;text-decoration:none;\">TradingView öffnen</a>\n                  </p>
                  {multi_html}
                </div>
                """
                # Unsubscribe injected below (single standardized footer)
            else:
                html = f"""
                <div style=\"font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220\">
                  <h2 style=\"margin:0 0 12px 0;\">{'Setups of the Day' if len(multi_all)>1 else 'Setup of the Day'}</h2>
                  <p style=\"margin:0 0 8px 0;\"><strong>Instrument:</strong> {nm} ({sym})</p>

                  <p style=\"margin:0 0 8px 0;\"><strong>Side:</strong> {side}</p>
          <p style=\"margin:0 0 8px 0;\"><strong>Order:</strong> market with stop loss</p>
                  <p style=\"margin:0 0 8px 0;\"><strong>Entry (pre-close):</strong> {_fmt_px(entry)} &nbsp; &nbsp; <strong>Stop:</strong> {_fmt_px(stop)}</p>
                  {expl_html_en}
                  <p style=\"margin:12px 0;\">\n                    <a href=\"{site_url}\" style=\"background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;\">Open Dashboard</a>\n                    &nbsp; &nbsp;\n                    <a href=\"{tv_url}\" style=\"color:#0b5cff;text-decoration:none;\">Open TradingView</a>\n                  </p>
                  {multi_html}
                </div>
                """
                # Unsubscribe injected below (single standardized footer)
            # Insert risk and size as separate rows into HTML below Entry/Stop
            try:
                risk_parts = []
                if lang == "de":
                    try:
                        risk_parts.append(
                            f"<strong>Risiko:</strong> {risk_pct*100:.2f}%"
                        )
                    except Exception:
                        pass
                    try:
                        if isinstance(size_est, (int, float)):
                            risk_parts.append(
                                f"<strong>Größe (Schätzung):</strong> {_fmt_qty(size_est)}"
                            )
                    except Exception:
                        pass
                else:
                    try:
                        risk_parts.append(f"<strong>Risk:</strong> {risk_pct*100:.2f}%")
                    except Exception:
                        pass
                    try:
                        if isinstance(size_est, (int, float)):
                            risk_parts.append(
                                f"<strong>Size (est):</strong> {_fmt_qty(size_est)}"
                            )
                    except Exception:
                        pass
                if risk_parts:
                    entry_block_en = f'<p style="margin:0 0 8px 0;"><strong>Entry (pre-close):</strong> {_fmt_px(entry)} &nbsp; &nbsp; <strong>Stop:</strong> {_fmt_px(stop)}</p>'
                    entry_block_de = f'<p style="margin:0 0 8px 0;"><strong>Einstieg (vor Schluss):</strong> {_fmt_px(entry)} &nbsp; &nbsp; <strong>Stopp:</strong> {_fmt_px(stop)}</p>'
                    risk_row = "".join(
                        [
                            f'<p style="margin:0 0 8px 0;">{part}</p>'
                            for part in risk_parts
                        ]
                    )
                    if entry_block_en in html:
                        html = html.replace(
                            entry_block_en,
                            entry_block_en + "\n                  " + risk_row,
                        )
                    elif entry_block_de in html:
                        html = html.replace(
                            entry_block_de,
                            entry_block_de + "\n                  " + risk_row,
                        )
            except Exception:
                pass

            # Ensure only one unsubscribe area at the very end
            try:
                # Remove any prior unsubscribe/abmelden paragraphs (with or without links)
                html = _remove_unsubscribe_paragraphs(html)
                # Append standardized sentence exactly once, before the final closing </div>
                end_tag = "</div>"
                idx = html.rfind(end_tag)
                if idx != -1:
                    prefix = html[:idx]
                    suffix = html[idx:]
                    footer = f'<p style="margin-top:24px;color:#6c757d;font-size:12px;">To unsubscribe, click <a href="{unsub_link}">unsubscribe</a>.</p>'
                    html = prefix + footer + suffix
                else:
                    # Fallback: append at end
                    html = (
                        html
                        + f'\n<p style="margin-top:24px;color:#6c757d;font-size:12px;">To unsubscribe, click <a href="{unsub_link}">unsubscribe</a>.</p>'
                    )
            except Exception:
                pass

            # Use localized text body
            msg = build_subscriber_message(
                subject=subject,
                text=text,
                html=html,
                subscription=sub,
                site_url=site_url,
            )
            try:
                msg.send(fail_silently=False)
            except Exception:
                continue
