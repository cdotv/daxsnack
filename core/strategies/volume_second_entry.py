# core/strategies/volume_second_entry.py
# -----------------------------------------------------------------------------
# Strategy: "Volume Second Entry"
#
# Summary
#   Second-entry pattern with a simple trend filter using WMA(200) on close.
#
#   Swing interpretation (redo):
#     - Define swings by consecutive closes moving in the same direction (runs).
#     - A “second entry” is when we see: first swing up, pullback down, second swing up (for LONG);
#       or first swing down, bounce up, second swing down (for SHORT).
#     - Entry is taken on the FIRST BAR of the second swing if the WMA(200) filter agrees:
#         • LONG:  close > WMA(200) on that bar.
#         • SHORT: close < WMA(200) on that bar.
#     - Optional depth gate: require the middle pullback to retrace at least
#       entry_min_pullback_retrace_pct (0-1 range) of the first swing's range.
#
#   Entry price:      close of the first bar of the second swing
#   Stop loss:        breakout bar’s opposite extreme (low for long, high for short)
#   Risk per trade:   1% of current equity (position size = risk € / stop distance)
#   Exit:             first of (a) next candle where volume >= entry volume, or
#                     (b) max holding 3 days, or (c) stop touched intraday
#   Holding:          ideal 1 day, maximum 3 days
#
# Returns dict(stats):
#   {
#     "name": STRATEGY_NAME,
#     "trades": int,
#     "wins": int,
#     "win_ratio": float (0..1),
#     "total_return": float (percent),
#     "ann_return": float (percent),
#     "bh_return": float (percent, buy&hold on tested slice),
#     "end_capital": float,
#   }
#
# This module is registry-ready:
#   - STRATEGY_NAME constant
#   - get_strategy() -> factory (returns runner(df, initial_capital, **kw))
#   - STRATEGIES mapping (optional convenience)
#
# The runner is tolerant to:
#   - DataFrame with DatetimeIndex (preferred) OR a 'date' column
#   - Columns: open, high, low, close, volume
# -----------------------------------------------------------------------------

from __future__ import annotations

from typing import Dict, Any, Optional, Tuple
import math
import hashlib

import pandas as pd
import numpy as np
from collections import OrderedDict
from core.strategies.vse_deterministic_filters import (
    apply_regime_filter_defaults,
    apply_htf_filter_defaults,
    apply_vse_filter_defaults,
    normalize_regime_filter_mode,
    parse_stoch_side_direction_mode,
    regime_filter_regime_series,
)

STRATEGY_NAME = "Volume Second Entry"
DEFAULT_RISK_PCT = 0.01  # 1% of equity per trade by default
DEFAULT_WMA_PERIOD = 200
GSLO_DISTANCE_EPS = 1e-6

# -------------- small internal helpers ------------------------------------------------


def _ensure_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    req = ["open", "high", "low", "close", "volume"]
    for c in req:
        if c not in df.columns:
            raise ValueError(f"missing column '{c}'")
    return df.copy()


def _ensure_datetime_index(df: pd.DataFrame) -> pd.DataFrame:
    """
    Accepts either:
      • DatetimeIndex (any tz or naive)
      • 'date' column convertible to datetime
    Returns a copy with a clean, sorted DatetimeIndex named 'date'.
    """
    out = df.copy()
    if isinstance(out.index, pd.DatetimeIndex):
        idx = out.index
        try:
            # normalize tz handling but preserve order
            if idx.tz is not None:
                idx = idx.tz_convert("UTC").tz_localize(None)
            else:
                idx = idx.tz_localize(None)
        except Exception:
            # already naive
            pass
        out.index = pd.DatetimeIndex(idx, name="date")
    else:
        if "date" not in out.columns:
            # create synthetic integer index -> not ideal; we prefer time-aware
            raise ValueError("DataFrame must have DatetimeIndex or a 'date' column")
        out["date"] = pd.to_datetime(
            out["date"], utc=True, errors="coerce"
        ).dt.tz_convert(None)
        out = out.set_index("date")
        out.index.name = "date"
    # drop duplicates, sort
    out = out[~out.index.duplicated(keep="last")]
    out = out.sort_index()
    return out


def _ema(series: pd.Series, span: int) -> pd.Series:
    return series.ewm(span=span, adjust=False).mean()


def _safe_float(val: Any) -> Optional[float]:
    try:
        out = float(val)
    except Exception:
        return None
    if not math.isfinite(out):
        return None
    return out


def _dir_sign_from_ohlc(open_px: Any, close_px: Any) -> int:
    o = _safe_float(open_px)
    c = _safe_float(close_px)
    if o is None or c is None:
        return 0
    if c > o:
        return 1
    if c < o:
        return -1
    return 0


_WMA_WEIGHTS: Dict[int, np.ndarray] = {}
_WMA_CACHE_MAX = 64
# Keyed by (content-hash, period)
_WMA_CACHE: "OrderedDict[tuple[str, int], np.ndarray]" = OrderedDict()

# ADX and ATR caches (tiny LRU)
_ADX_CACHE_MAX = 64
_ATR_CACHE_MAX = 64
# Keyed by (content-hash(hi,lo,cl), period)
_ADX_CACHE: (
    "OrderedDict[tuple[str, int], tuple[np.ndarray, np.ndarray, np.ndarray]]"
) = OrderedDict()
# Keyed by (content-hash(hi,lo,cl), period)
_ATR_CACHE: "OrderedDict[tuple[str, int], np.ndarray]" = OrderedDict()

# Volume trailing-mean cache for entry filter and exit 'avg20'
_VOL_MA_CACHE_MAX = 64
# Keyed by (content-hash(volume), window, shift1)
_VOL_MA_CACHE: "OrderedDict[tuple[str, int, int], np.ndarray]" = OrderedDict()


def _hash_float_arrays(*arrs: np.ndarray) -> str:
    """
    Stable cache key material from array contents (not memory pointer).
    This prevents stale cache collisions when NumPy reuses freed memory.
    """
    h = hashlib.blake2b(digest_size=16)
    for arr in arrs:
        try:
            a = np.asarray(arr, dtype=np.float64)
        except Exception:
            a = np.asarray([], dtype=np.float64)
        if a.ndim != 1:
            a = a.reshape(-1)
        if not a.flags.c_contiguous:
            a = np.ascontiguousarray(a)
        h.update(np.int64(a.size).tobytes())
        if a.size > 0:
            h.update(a.view(np.uint8))
    return h.hexdigest()


def _vol_trailing_mean_shift1(series: pd.Series, window: int) -> np.ndarray:
    """
    Rolling mean with min_periods=1, shifted by 1 bar.
    Equivalent to: series.rolling(window=window, min_periods=1).mean().shift(1)
    Returned as a NumPy array aligned to the input index. Uses a tiny LRU cache.
    """
    try:
        w = int(window)
    except Exception:
        w = 20
    if w <= 1:
        # shift(1) of the raw series
        arr = series.to_numpy(dtype=float, copy=False)
        out = np.empty_like(arr, dtype=float)
        out[0] = np.nan
        if out.shape[0] > 1:
            out[1:] = arr[:-1]
        return out

    # If NaNs are present, fall back to pandas for correctness
    v = series.to_numpy(dtype=float, copy=False)
    if np.isnan(v).any():
        return (
            series.rolling(window=w, min_periods=1)
            .mean()
            .shift(1)
            .to_numpy(dtype=float, copy=False)
        )

    key = (_hash_float_arrays(v), int(w), 1)
    if key in _VOL_MA_CACHE:
        arr = _VOL_MA_CACHE.pop(key)
        _VOL_MA_CACHE[key] = arr
        return arr

    n = v.shape[0]
    out = np.empty(n, dtype=float)
    out[0] = np.nan
    if n > 1:
        # Prefix sum for fast sliding window over [max(0, i-w) .. i-1]
        ps = np.empty(n + 1, dtype=float)
        ps[0] = 0.0
        ps[1:] = np.cumsum(v)
        # Vectorized computation
        idx = np.arange(1, n + 1)
        left = np.maximum(0, idx - w)
        sums = ps[idx] - ps[left]
        lens = np.minimum(idx, w)
        means = sums / lens
        out[1:] = means[:-1]  # shift by 1

    _VOL_MA_CACHE[key] = out
    if len(_VOL_MA_CACHE) > _VOL_MA_CACHE_MAX:
        _VOL_MA_CACHE.popitem(last=False)
    return out


def _wma(series: pd.Series, period: int) -> pd.Series:
    """
    Weighted moving average with linear weights 1..period (latest gets highest weight).

    Vectorized via NumPy convolution and cached per (content hash, period)
    to avoid recomputation across repeated strategy evaluations. Produces the same
    alignment and NaN behavior as pandas' rolling-apply with min_periods=period.
    """
    try:
        p = int(period)
    except Exception:
        p = 1
    if p <= 1:
        # Keep behavior consistent with original implementation
        return series.astype(float).copy()

    # Get normalized weights for this period
    w = _WMA_WEIGHTS.get(p)
    if w is None:
        w = np.arange(1, p + 1, dtype=float)
        w = w / w.sum()
        _WMA_WEIGHTS[p] = w

    # Access underlying numpy buffer (avoid copies when possible)
    try:
        arr = series.to_numpy(dtype=float, copy=False)
    except Exception:
        arr = np.asarray(series, dtype=float)

    # Cache key: content hash + period
    key = (_hash_float_arrays(arr), p)

    if key in _WMA_CACHE:
        out = _WMA_CACHE.pop(key)  # refresh LRU position
        _WMA_CACHE[key] = out
    else:
        n = arr.shape[0]
        if n < p:
            out = np.full(n, np.nan, dtype=float)
        else:
            valid = np.convolve(arr, w, mode="valid")
            out = np.empty(n, dtype=float)
            out[: p - 1] = np.nan
            out[p - 1 :] = valid
        _WMA_CACHE[key] = out
        if len(_WMA_CACHE) > _WMA_CACHE_MAX:
            _WMA_CACHE.popitem(last=False)

    return pd.Series(_WMA_CACHE[key], index=series.index, dtype="float64")


def _annualized_from_total(
    total_return_frac: float, bars: int, bars_per_year: int = 252
) -> float:
    """
    total_return_frac is e.g. 0.25 for +25%.
    """
    if bars <= 0:
        return 0.0
    growth = 1.0 + total_return_frac
    try:
        ann = growth ** (bars_per_year / float(bars)) - 1.0
    except Exception:
        ann = 0.0
    return float(ann)


# -------------- core logic ------------------------------------------------------------


def _detect_entries(
    df: pd.DataFrame,
    *,
    wma_period: int = DEFAULT_WMA_PERIOD,
    min_first_swing: int = 2,
    disable_min_first_swing: bool = False,
    require_break_pullback_extreme: bool = False,
    enforce_color_swings: bool = False,
    # Optional: only allow entries if the signal candle's real body is small
    # (defined as |close-open| <= 35% of (high-low)). Disabled by default.
    entry_requires_small_body: bool = False,
    # Optional: require wick bias on the signal candle (upper vs lower wick).
    entry_requires_wick_bias: bool = False,
    # Small-body definition relative to instrument's typical candle length
    # Use trailing average of (high-low) over a lookback, prior to the signal bar.
    entry_small_body_lookback: int = 20,
    entry_small_body_frac_of_avg_range: float = 0.35,
    entry_min_pullback_retrace_pct: float = 0.0,
    # New: trend-only gates (off by default)
    adx_period: int = 14,
    min_adx: float = 0.0,
    wma_slope_lookback: int = 0,
    min_wma_slope_bps_per_bar: float = 0.0,
    regime_filter_mode: str = "er",
    regime_er_window: int = 7,
    regime_er_min: float = 0.25,
    stoch_side_mode: str = "w7",
    stoch_side_upper: float = 80.0,
    stoch_side_lower: float = 20.0,
    stoch_side_allow_unknown: bool = False,
    stoch_side_direction_mode: str = "previous",
    stoch_side_calc_style: str = "current",
    # Optional: enter when price touches the signal trigger intrabar
    entry_on_touch: bool = False,
    # Optional: compute entry trigger levels for close-confirmed signals (no intrabar logic)
    compute_entry_level: bool = False,
) -> Tuple[pd.Series, Optional[pd.Series], Dict[str, Any]]:
    """
    Swing-based Second Entry with WMA filter (redo):

    - Build directional runs from close-to-close changes (+1 up, -1 down),
      carrying forward direction over zero-delta days.
    - A valid second entry occurs when we see a new run whose direction
      matches the run two steps back and is opposite the immediately
      preceding run (pattern: up, down, up → LONG; down, up, down → SHORT).
    - Entry bar selection:
        • If require_break_pullback_extreme is False (default): use the FIRST BAR of the
          second run (classic second-entry).
        • If require_break_pullback_extreme is True: use the EARLIEST BAR within the
          second run that breaks a reference pullback extreme and passes the WMA filter.
          The reference extreme is defined as:
            - LONG: the HIGHEST high across all down-swing bars since the most recent
              up-cross of close above WMA(wma_period).
            - SHORT: the LOWEST low across all up-swing bars since the most recent
              down-cross of close below WMA(wma_period).
          If no WMA cross is found in history, fall back to the immediate prior swing
          (classic pullback extreme).
    - Apply WMA(200) filter on the selected entry bar: LONG only if close > WMA200;
      SHORT only if close < WMA200.

    Returns Series with +1 (LONG), -1 (SHORT), 0 otherwise at entry bars.
    """
    sig = pd.Series(0, index=df.index, dtype="int8")
    entry_level = (
        pd.Series(np.nan, index=df.index, dtype="float")
        if (entry_on_touch or compute_entry_level)
        else None
    )
    regime_meta: Dict[str, Any] = {
        "regime_filter_mode": normalize_regime_filter_mode(regime_filter_mode),
        "regime_filter_blocked_entries": 0,
    }
    if df is None or len(df) < 10:
        return sig, entry_level, regime_meta

    cl = df["close"]
    op = df["open"] if "open" in df.columns else df["close"]
    hi = df["high"]
    lo = df["low"]
    # trend filter WMA(period)
    try:
        p = int(wma_period)
        if p <= 0:
            p = DEFAULT_WMA_PERIOD
    except Exception:
        p = DEFAULT_WMA_PERIOD
    wma = _wma(cl, p)
    # Precompute trailing typical candle range and helper
    try:
        _lb = int(entry_small_body_lookback)
        if _lb <= 0:
            _lb = 20
    except Exception:
        _lb = 20
    try:
        _frac = float(entry_small_body_frac_of_avg_range)
        if not math.isfinite(_frac) or _frac <= 0:
            _frac = 0.35
    except Exception:
        _frac = 0.35
    try:
        _rng_ser = (df["high"].astype(float) - df["low"].astype(float)).abs()
        # trailing average of candle range, shifted to avoid look-ahead
        _avg_rng = (
            _rng_ser.rolling(window=_lb, min_periods=max(2, min(_lb, 5)))
            .mean()
            .shift(1)
        )
    except Exception:
        _avg_rng = None
    try:
        _min_pullback_retrace = float(entry_min_pullback_retrace_pct)
        if not math.isfinite(_min_pullback_retrace) or _min_pullback_retrace <= 0:
            _min_pullback_retrace = 0.0
    except Exception:
        _min_pullback_retrace = 0.0

    def _is_small_body(ix: int) -> bool:
        if not entry_requires_small_body:
            return True
        try:
            if _avg_rng is None:
                return False
            ar = float(_avg_rng.iloc[ix])
            if not math.isfinite(ar) or ar <= 0:
                return False
            o = float(op.iloc[ix])
            c = float(cl.iloc[ix])
            body = abs(c - o)
            return body <= (_frac * ar)
        except Exception:
            return False

    def _wick_bias_ok(ix: int, dir_sign: int) -> bool:
        if not entry_requires_wick_bias:
            return True
        try:
            h = float(hi.iloc[ix])
            l = float(lo.iloc[ix])
            o = float(op.iloc[ix])
            c = float(cl.iloc[ix])
            if not (
                math.isfinite(h)
                and math.isfinite(l)
                and math.isfinite(o)
                and math.isfinite(c)
            ):
                return False
            upper = h - max(o, c)
            lower = min(o, c) - l
            if not (math.isfinite(upper) and math.isfinite(lower)):
                return False
            if upper < 0.0 or lower < 0.0:
                return False
            if dir_sign > 0:
                return lower > upper
            return upper > lower
        except Exception:
            return False

    def _pullback_retrace_ratio(
        s1: int, e1: int, s2: int, e2: int, dir_sign: int
    ) -> float:
        """
        Measure how deep the middle swing retraced relative to the first swing's range.
        dir_sign >0 => LONG pattern (pullback down), dir_sign <0 => SHORT pattern (pullback up).
        """
        if _min_pullback_retrace <= 0.0:
            return 1.0
        try:
            first_hi = float(hi.iloc[s1 : e1 + 1].max())
            first_lo = float(lo.iloc[s1 : e1 + 1].min())
        except Exception:
            return 0.0
        base = first_hi - first_lo
        if not math.isfinite(base) or base <= 1e-9:
            return 0.0
        try:
            if dir_sign > 0:
                pull_extreme = float(lo.iloc[s2 : e2 + 1].min())
                depth = first_hi - pull_extreme
            else:
                pull_extreme = float(hi.iloc[s2 : e2 + 1].max())
                depth = pull_extreme - first_lo
        except Exception:
            return 0.0
        if not math.isfinite(depth) or depth <= 0.0:
            return 0.0
        ratio = depth / base
        if not math.isfinite(ratio) or ratio < 0.0:
            return 0.0
        return ratio

    regime_cfg = apply_regime_filter_defaults(
        {
            "regime_filter_mode": regime_filter_mode,
            "regime_er_window": regime_er_window,
            "regime_er_min": regime_er_min,
            "adx_period": adx_period,
            "min_adx": min_adx,
            "wma_slope_lookback": wma_slope_lookback,
            "min_wma_slope_bps_per_bar": min_wma_slope_bps_per_bar,
            "stoch_side_mode": stoch_side_mode,
            "stoch_side_upper": stoch_side_upper,
            "stoch_side_lower": stoch_side_lower,
            "stoch_side_allow_unknown": stoch_side_allow_unknown,
            "stoch_side_direction_mode": stoch_side_direction_mode,
            "stoch_side_calc_style": stoch_side_calc_style,
        }
    )
    mode_norm = normalize_regime_filter_mode(regime_cfg.get("regime_filter_mode"))
    regime_meta["regime_filter_mode"] = mode_norm
    regime_blocked = 0
    stoch_allow_unknown_flag = bool(regime_cfg.get("stoch_side_allow_unknown", False))
    stoch_dir_norm = parse_stoch_side_direction_mode(
        regime_cfg.get("stoch_side_direction_mode", "previous")
    )
    try:
        regime_ser, regime_info = regime_filter_regime_series(
            df,
            mode=mode_norm,
            regime_er_window=regime_cfg.get("regime_er_window", 7),
            regime_er_min=regime_cfg.get("regime_er_min", 0.25),
            adx_period=regime_cfg.get("adx_period", 14),
            min_adx=regime_cfg.get("min_adx", 10.0),
            wma_period=p,
            wma_slope_lookback=regime_cfg.get("wma_slope_lookback", 3),
            min_wma_slope_bps_per_bar=regime_cfg.get("min_wma_slope_bps_per_bar", 2.5),
            stoch_side_mode=regime_cfg.get("stoch_side_mode", "w7"),
            stoch_side_upper=regime_cfg.get("stoch_side_upper", 80.0),
            stoch_side_lower=regime_cfg.get("stoch_side_lower", 20.0),
            stoch_side_calc_style=regime_cfg.get("stoch_side_calc_style", "current"),
        )
    except Exception:
        regime_ser, regime_info = pd.Series(dtype="int8"), {
            "regime_filter_mode": mode_norm
        }
    regime_meta.update(
        {k: v for k, v in dict(regime_info or {}).items() if k != "reason"}
    )
    reg_arr = None
    if regime_ser is not None and not regime_ser.empty:
        try:
            reg_arr = (
                regime_ser.reindex(df.index)
                .fillna(0)
                .astype("int8")
                .to_numpy(dtype=np.int8, copy=False)
            )
        except Exception:
            reg_arr = None

    def _trend_gates_ok(ix: int, dir_sign: int) -> bool:
        nonlocal regime_blocked
        if reg_arr is None:
            regime_blocked += 1
            return False
        try:
            reg = int(reg_arr[ix])
        except Exception:
            regime_blocked += 1
            return False
        if mode_norm == "stoch":
            if reg == 0:
                if not stoch_allow_unknown_flag:
                    regime_blocked += 1
                    return False
                return True
            if stoch_dir_norm == "previous":
                ok = (dir_sign > 0 and reg > 0) or (dir_sign < 0 and reg < 0)
            elif stoch_dir_norm == "reversed":
                ok = (dir_sign > 0 and reg < 0) or (dir_sign < 0 and reg > 0)
            else:
                ok = True
            if not ok:
                regime_blocked += 1
            return bool(ok)
        if reg == 0:
            regime_blocked += 1
            return False
        ok = (dir_sign > 0 and reg > 0) or (dir_sign < 0 and reg < 0)
        if not ok:
            regime_blocked += 1
        return bool(ok)

    n = len(df)

    # Build direction series (+1 up, -1 down, carry over on 0)
    d = np.sign(cl.diff().fillna(0.0)).astype(int).values
    # carry forward previous non-zero direction for zeros to avoid spurious breaks
    prev = 0
    for i in range(n):
        if d[i] == 0:
            d[i] = prev
        prev = d[i]

    # Build runs: list of (start_idx, end_idx, dir)
    runs: list[tuple[int, int, int]] = []
    cur_dir = 0
    run_start = 0
    for i in range(n):
        di = int(d[i])
        # Optional: allow candle color to force a swing break against close-to-close movement
        # If in an up-swing and current bar is red (close<open) → force down;
        # If in a down-swing and current bar is green (close>open) → force up.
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
            # start first run
            cur_dir = di
            run_start = i
        elif di != 0 and di != cur_dir:
            # close previous run at i-1
            runs.append((run_start, i - 1, cur_dir))
            # start new run
            cur_dir = di
            run_start = i
    # close the last run
    if cur_dir != 0:
        runs.append((run_start, n - 1, cur_dir))

    # Minimum bars for the first swing to avoid 1-bar noise
    # If disabled, allow 1-bar first swing (effectively no minimum)
    if disable_min_first_swing:
        MIN_FIRST_SWING = 1
    else:
        try:
            ms = int(min_first_swing)
            MIN_FIRST_SWING = ms if ms > 0 else 2
        except Exception:
            MIN_FIRST_SWING = 2

    # Evaluate second-entry at the first bar of each run (from the 3rd run onward)
    for r in range(2, len(runs)):
        s1, e1, d1 = runs[r - 2]
        s2, e2, d2 = runs[r - 1]
        s3, e3, d3 = runs[r]

        # Must be alternating and come back to the original direction
        if d1 == 0 or d2 == 0 or d3 == 0:
            continue
        if not (d1 == d3 and d2 == -d1):
            continue
        # Require the first swing to have at least MIN_FIRST_SWING bars
        if (e1 - s1 + 1) < MIN_FIRST_SWING:
            continue
        if (_min_pullback_retrace > 0.0) and (
            _pullback_retrace_ratio(s1, e1, s2, e2, d3) < _min_pullback_retrace
        ):
            continue

        # Entry bar selection and validation
        # Case A: relaxed breakout timing within the second swing
        if require_break_pullback_extreme:
            try:
                if d3 > 0:
                    pull_high = float(hi.iloc[s2 : e2 + 1].max())
                    # scan earliest j within second swing that breaks the pullback high
                    chosen = None
                    for j in range(s3, e3 + 1):
                        # WMA must be valid for j
                        try:
                            wv = float(wma.iloc[j])
                            if not math.isfinite(wv):
                                continue
                        except Exception:
                            continue
                        trigger = max(pull_high, wv)
                        if entry_on_touch:
                            hj = float(hi.iloc[j])
                            if hj > trigger and _trend_gates_ok(j, +1):
                                # Optional: small-body gate on the signal bar
                                if not _is_small_body(j):
                                    continue
                                if not _wick_bias_ok(j, +1):
                                    continue
                                chosen = j
                                sig.iloc[chosen] = 1
                                if entry_level is not None:
                                    entry_level.iloc[chosen] = float(trigger)
                                break
                            continue
                        cj = float(cl.iloc[j])
                        if cj > pull_high and cj > wv and _trend_gates_ok(j, +1):
                            # Optional: small-body gate on the signal bar
                            if not _is_small_body(j):
                                continue
                            if not _wick_bias_ok(j, +1):
                                continue
                            chosen = j
                            if entry_level is not None:
                                entry_level.iloc[chosen] = float(trigger)
                            break
                    if chosen is None:
                        continue
                    sig.iloc[chosen] = 1
                else:
                    pull_low = float(lo.iloc[s2 : e2 + 1].min())
                    chosen = None
                    for j in range(s3, e3 + 1):
                        try:
                            wv = float(wma.iloc[j])
                            if not math.isfinite(wv):
                                continue
                        except Exception:
                            continue
                        trigger = min(pull_low, wv)
                        if entry_on_touch:
                            lj = float(lo.iloc[j])
                            if lj < trigger and _trend_gates_ok(j, -1):
                                # Optional: small-body gate on the signal bar
                                if not _is_small_body(j):
                                    continue
                                if not _wick_bias_ok(j, -1):
                                    continue
                                chosen = j
                                sig.iloc[chosen] = -1
                                if entry_level is not None:
                                    entry_level.iloc[chosen] = float(trigger)
                                break
                            continue
                        cj = float(cl.iloc[j])
                        if cj < pull_low and cj < wv and _trend_gates_ok(j, -1):
                            # Optional: small-body gate on the signal bar
                            if not _is_small_body(j):
                                continue
                            if not _wick_bias_ok(j, -1):
                                continue
                            chosen = j
                            if entry_level is not None:
                                entry_level.iloc[chosen] = float(trigger)
                            break
                    if chosen is None:
                        continue
                    sig.iloc[chosen] = -1
            except Exception:
                # If computing extremes or scanning fails, skip this candidate
                continue
        else:
            # Case B: classic timing — entry at first bar of the second swing
            t = s3
            # Trend filter must be defined on t
            try:
                wv = float(wma.iloc[t])
                if not math.isfinite(wv):
                    continue
            except Exception:
                continue
            if entry_on_touch:
                ht = float(hi.iloc[t])
                lt = float(lo.iloc[t])
                pass_trend = (d3 > 0 and ht > wv) or (d3 < 0 and lt < wv)
            else:
                ct = float(cl.iloc[t])
                pass_trend = (d3 > 0 and ct > wv) or (d3 < 0 and ct < wv)
            if not pass_trend:
                continue
            # Additional trend-only gates
            if not _trend_gates_ok(t, +1 if d3 > 0 else -1):
                continue
            # Optional: small-body gate on the signal bar
            if not _is_small_body(t):
                continue
            if not _wick_bias_ok(t, +1 if d3 > 0 else -1):
                continue
            sig.iloc[t] = 1 if d3 > 0 else -1
            if entry_level is not None:
                entry_level.iloc[t] = float(wv)

    regime_meta["regime_filter_blocked_entries"] = int(regime_blocked)
    if not (entry_on_touch or compute_entry_level):
        entry_level = None
    return sig, entry_level, regime_meta


def _apply_prev_bar_opposite_block(
    entries: pd.Series,
    open_: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    close: np.ndarray,
    prev_bar_doji_max_body_frac: Optional[float] = None,
) -> Tuple[pd.Series, int]:
    """
    Require the signal bar color to match entry direction and the previous bar to be opposite color.
    Signal bar and previous bar must both be non-doji.
    """
    if entries is None or entries.empty:
        return entries, 0
    doji_frac: Optional[float] = None
    try:
        if prev_bar_doji_max_body_frac is not None:
            v = float(prev_bar_doji_max_body_frac)
            if math.isfinite(v) and v > 0:
                doji_frac = v
    except Exception:
        doji_frac = None
    ent = entries.to_numpy(copy=True)
    blocked = 0
    for i in range(int(ent.shape[0])):
        if int(ent[i]) == 0:
            continue
        if i <= 0:
            ent[i] = 0
            blocked += 1
            continue
        try:
            sig_c = float(close[i])
            sig_o = float(open_[i])
            prev_c = float(close[i - 1])
            prev_o = float(open_[i - 1])
        except Exception:
            ent[i] = 0
            blocked += 1
            continue
        if not (
            math.isfinite(sig_c)
            and math.isfinite(sig_o)
            and math.isfinite(prev_c)
            and math.isfinite(prev_o)
        ):
            ent[i] = 0
            blocked += 1
            continue
        if doji_frac is not None:
            try:
                prev_h = float(high[i - 1])
                prev_l = float(low[i - 1])
                if not (math.isfinite(prev_h) and math.isfinite(prev_l)):
                    ent[i] = 0
                    blocked += 1
                    continue
                prev_rng = prev_h - prev_l
                if not math.isfinite(prev_rng) or prev_rng <= 0:
                    ent[i] = 0
                    blocked += 1
                    continue
                prev_body = abs(prev_c - prev_o)
                if (prev_body / prev_rng) <= doji_frac:
                    ent[i] = 0
                    blocked += 1
                    continue
            except Exception:
                ent[i] = 0
                blocked += 1
                continue
        sig_dir = 1 if sig_c > sig_o else (-1 if sig_c < sig_o else 0)
        prev_dir = 1 if prev_c > prev_o else (-1 if prev_c < prev_o else 0)
        if sig_dir == 0 or prev_dir == 0:
            ent[i] = 0
            blocked += 1
            continue
        if ent[i] > 0:
            if not (sig_dir == 1 and prev_dir == -1):
                ent[i] = 0
                blocked += 1
                continue
        else:
            if not (sig_dir == -1 and prev_dir == 1):
                ent[i] = 0
                blocked += 1
                continue
        if sig_dir == prev_dir:
            ent[i] = 0
            blocked += 1
    if blocked:
        return pd.Series(ent, index=entries.index, dtype="int8"), blocked
    return entries, 0


def _run_trades(
    df: pd.DataFrame,
    initial_capital: float,
    *,
    trade_side: Optional[str] = None,
    risk_pct: float = DEFAULT_RISK_PCT,
    wma_period: int = DEFAULT_WMA_PERIOD,
    min_first_swing: int = 2,
    # Optional: widen initial stop by ATR multiple at entry (0 disables)
    stop_atr_period: int = 14,
    stop_atr_mult: float = 0.0,
    disable_min_first_swing: bool = False,
    vol_exit_factor: float = 1.0,
    vol_exit_mode: str = "entry",  # 'entry' | 'avg20' | 'none'
    vol_exit_delay_days: int = 0,
    max_hold_days: int = 3,
    require_positive_for_exits: bool = True,
    require_break_pullback_extreme: bool = False,
    enforce_color_swings: bool = False,
    # Optional: only allow entries if the signal candle's real body is small
    # (defined as |close-open| <= 35% of (high-low)). Disabled by default.
    entry_requires_small_body: bool = False,
    # Optional: require wick bias on the signal candle (upper vs lower wick).
    entry_requires_wick_bias: bool = False,
    entry_small_body_lookback: int = 20,
    entry_small_body_frac_of_avg_range: float = 0.35,
    entry_min_pullback_retrace_pct: float = 0.0,
    # New: trend-only gates (off by default)
    adx_period: int = 14,
    min_adx: float = 0.0,
    wma_slope_lookback: int = 0,
    min_wma_slope_bps_per_bar: float = 0.0,
    regime_filter_mode: str = "er",
    regime_er_window: int = 7,
    regime_er_min: float = 0.25,
    trailing_stop_extreme: bool = False,
    trailing_start_delay_bars: int = 0,
    # New: gate trailing updates by candle-body relationship and entry color
    trailing_update_requires_full_body_and_entry_color: bool = False,
    # Optional: require current candle body to be beyond the anchor candle body
    # (the candle that set the current stop). If True, ratchet only when
    # current body is entirely above (long) or below (short) the anchor body.
    trailing_update_anchor_body: bool = False,
    exit_on_color_reversal: bool = False,
    require_exit_same_color: bool = False,
    # Optional: if True, require exit candle color to match entry direction
    # for all non-stop exits (volume, max-hold, color-reversal). This effectively
    # disables color-reversal exits because they require the opposite color.
    force_exit_same_color_all: bool = False,
    # Collect daily equity and risk metrics
    collect_equity_metrics: bool = False,
    # Optional filter: only allow entries on low/high volume days relative to trailing average
    entry_volume_filter_mode: str = "none",  # 'none' | 'low_vs_avg' | 'high_vs_avg'
    entry_volume_lookback: int = 20,
    entry_volume_multiplier: float = 1.0,
    # Optional: filter out entries during very high ATR% or far-from-WMA bars (0 disables)
    max_atr_pct: float = 0.0,
    max_wma_dist_bps: float = 0.0,
    # New: skip entries after a large opposite impulse bar
    impulse_atr_mult: float = 2.0,
    impulse_tail_frac: float = 0.2,
    impulse_cooldown_bars: int = 1,
    gslo_min_stop_pct: Optional[float] = None,
    spread_bps: float = 0.0,
    entries_override: Optional[pd.Series] = None,
    signal_block_prev_bar_opposite: bool = True,
    # Optional: reject entries when previous bar body/range <= threshold (e.g. 0.10).
    prev_bar_doji_max_body_frac: Optional[float] = None,
    start_date: Optional[pd.Timestamp] = None,
    # New: ignore Saturday/Sunday bars (useful for non-crypto daily feeds with weekend stubs)
    skip_weekends: bool = False,
    # Optional: when skip_weekends is True, only take entries whose max-hold stays within the workweek
    flat_on_friday: bool = False,
    debug: bool = False,
    # Optional: enter when price touches the signal trigger intrabar
    entry_on_touch: bool = False,
    # Compute entry trigger levels for close-confirmed signals (no intrabar logic)
    record_entry_trigger: bool = False,
    # Optional: intraday candles (e.g. hourly) for more precise entry/stop timing
    intraday_df: Optional[pd.DataFrame] = None,
    # Optional: precomputed intraday runtime keyed by day for fast touch-confirm checks
    intraday_runtime: Optional[Dict[str, Any]] = None,
    # Optional: live-parity touch confirmation layer (e.g. "HOUR")
    entry_touch_confirm_resolution: str = "OFF",
    # Causal live/backtest parity: freeze a completed daily signal and only
    # evaluate its hourly touch/correction/break sequence on the next daily bar.
    entry_next_day_hourly: bool = False,
    # Optional: intraday end-leg confirmation on/after max-hold day
    end_leg_exit_on_max_hold_day: bool = False,
    end_leg_exit_mode: str = "color",  # "color" | "break" | "break_touch"
    end_leg_intraday_df: Optional[pd.DataFrame] = None,
    # Optional deterministic side regime gate from Stoch RSI
    stoch_side_mode: str = "w7",  # "off" | "wN" (e.g., "w7")
    stoch_side_upper: float = 80.0,
    stoch_side_lower: float = 20.0,
    stoch_side_allow_unknown: bool = False,
    stoch_side_direction_mode: str = "previous",  # "neutral" | "previous" | "reversed"
    stoch_side_calc_style: str = "current",  # "current" | "tv"
    htf_filter_mode: Optional[str] = None,
    # Optional fixed higher-timeframe trend gate for backtest parity with live pre-exec filtering.
    # When set (e.g. 200), long entries require close > WMA(period), short entries require close < WMA(period).
    htf_trend_wma_period: Optional[int] = None,
    # New: allow running up to N concurrent positions
    max_concurrent: int = 1,
    # New: optionally reset exit timers/volume references when a new signal appears while max concurrent positions are already open
    reset_blocked_signals: bool = False,
) -> Dict[str, Any]:
    """
    Executes trades based on detected entries with exit rules and risk sizing.
    """
    # Optionally drop weekend bars (Saturday=5, Sunday=6)
    if skip_weekends and isinstance(df.index, pd.DatetimeIndex) and len(df) > 0:
        try:
            mask = pd.DatetimeIndex(df.index).weekday < 5
            df = df.loc[mask].copy()
        except Exception:
            pass

    skip_weekends_flag = bool(skip_weekends)
    weekend_guard = bool(flat_on_friday) and skip_weekends_flag
    if trailing_update_requires_full_body_and_entry_color:
        trailing_update_anchor_body = True

    cap = float(initial_capital)
    wins = 0
    trades = 0
    gslo_premium_total = 0.0
    gslo_premium_hits = 0

    close = df["close"].values
    # open is needed for candle color/body checks
    open_ = df["open"].values if "open" in df.columns else df["close"].values
    high = df["high"].values
    low = df["low"].values
    # Side-aware extremes when available (broker triggers):
    #  - Long stop checks/trailing: use low_bid
    #  - Short stop checks/trailing: use high_ask
    low_bid = df["low_bid"].values if "low_bid" in df.columns else low
    high_ask = df["high_ask"].values if "high_ask" in df.columns else high
    close_bid = df["close_bid"].values if "close_bid" in df.columns else None
    close_ask = df["close_ask"].values if "close_ask" in df.columns else None
    use_side_close = close_bid is not None and close_ask is not None
    use_side_stop = ("low_bid" in df.columns) and ("high_ask" in df.columns)
    # Use the candle's own bid/ask for fills when available; fall back to mid+spread_bps
    vol = df["volume"].values
    idx = df.index
    # Optional intraday map/runtime for entry-on-touch timing and stop checks
    intraday_map: Optional[Dict[Any, pd.DataFrame]] = None
    intraday_runtime_map: Optional[Dict[Any, Dict[str, Any]]] = None
    use_intraday = False
    use_intraday_side = False
    touch_confirm_mode = str(entry_touch_confirm_resolution or "OFF").strip().upper()
    next_day_hourly = bool(entry_next_day_hourly)
    if bool(entry_on_touch) and isinstance(intraday_runtime, dict):
        runtime_by_day = intraday_runtime.get("by_day")
        if isinstance(runtime_by_day, dict) and runtime_by_day:
            intraday_runtime_map = runtime_by_day
            use_intraday = True
            use_intraday_side = bool(intraday_runtime.get("use_side"))
    if not use_intraday:
        use_intraday = (
            bool(entry_on_touch)
            and isinstance(intraday_df, pd.DataFrame)
            and not intraday_df.empty
        )
    use_touch_confirm_hourly = (
        bool(entry_on_touch) and bool(use_intraday) and touch_confirm_mode == "HOUR"
    )
    if use_intraday and intraday_runtime_map is None:
        try:
            intra = intraday_df.copy()
            intra_idx = pd.to_datetime(intra.index, utc=True, errors="coerce")
            if isinstance(intra_idx, pd.DatetimeIndex):
                try:
                    intra_idx = intra_idx.tz_convert(None)
                except Exception:
                    pass
            intra.index = intra_idx
            intra = intra[~intra.index.duplicated(keep="last")].sort_index()
            required_cols = {"open", "high", "low", "close"}
            if not required_cols.issubset(set(intra.columns)):
                use_intraday = False
            else:
                use_intraday_side = ("low_bid" in intra.columns) and (
                    "high_ask" in intra.columns
                )
                intraday_map = {}
                for d, grp in intra.groupby(intra.index.date):
                    intraday_map[d] = grp
        except Exception:
            use_intraday = False
            intraday_map = None
            use_intraday_side = False
            intraday_runtime_map = None

    end_leg_mode = str(end_leg_exit_mode or "color").strip().lower()
    if end_leg_mode not in {"color", "break", "break_touch"}:
        end_leg_mode = "color"
    end_leg_map: Optional[Dict[Any, pd.DataFrame]] = None
    use_end_leg = (
        bool(end_leg_exit_on_max_hold_day)
        and isinstance(end_leg_intraday_df, pd.DataFrame)
        and not end_leg_intraday_df.empty
    )
    use_end_leg_side = False
    if use_end_leg:
        try:
            intra_end = end_leg_intraday_df.copy()
            intra_end_idx = pd.to_datetime(intra_end.index, utc=True, errors="coerce")
            if isinstance(intra_end_idx, pd.DatetimeIndex):
                try:
                    intra_end_idx = intra_end_idx.tz_convert(None)
                except Exception:
                    pass
            intra_end.index = intra_end_idx
            intra_end = intra_end[~intra_end.index.duplicated(keep="last")].sort_index()
            required_cols = {"open", "high", "low", "close"}
            if not required_cols.issubset(set(intra_end.columns)):
                use_end_leg = False
            else:
                use_end_leg_side = ("close_bid" in intra_end.columns) and (
                    "close_ask" in intra_end.columns
                )
                end_leg_map = {}
                for d, grp in intra_end.groupby(intra_end.index.date):
                    end_leg_map[d] = grp
        except Exception:
            use_end_leg = False
            end_leg_map = None
            use_end_leg_side = False

    def _intraday_for_day(day_idx: int) -> Optional[pd.DataFrame]:
        if not use_intraday:
            return None
        if intraday_runtime_map:
            return None
        if not intraday_map:
            return None
        try:
            day = pd.Timestamp(idx[day_idx]).date()
        except Exception:
            return None
        return intraday_map.get(day)

    def _intraday_runtime_for_day(day_idx: int) -> Optional[Dict[str, Any]]:
        if not use_intraday or not intraday_runtime_map:
            return None
        try:
            day = pd.Timestamp(idx[day_idx]).date()
        except Exception:
            return None
        payload = intraday_runtime_map.get(day)
        return payload if isinstance(payload, dict) else None

    def _intraday_payload_len(payload: Optional[Dict[str, Any]]) -> int:
        if not isinstance(payload, dict):
            return 0
        for key in ("close", "high", "low", "index"):
            try:
                vals = payload.get(key)
                if vals is not None:
                    return int(len(vals))
            except Exception:
                continue
        return 0

    def _end_leg_intraday_for_day(day_idx: int) -> Optional[pd.DataFrame]:
        if not use_end_leg or not end_leg_map:
            return None
        try:
            day = pd.Timestamp(idx[day_idx]).date()
        except Exception:
            return None
        return end_leg_map.get(day)

    # Equity tracking
    n = len(df)
    equity_curve = None
    in_mkt = None
    reset_blocked = bool(reset_blocked_signals)
    blocked_resets = 0
    if collect_equity_metrics:
        equity_curve = np.full(n, np.nan, dtype=float)
        in_mkt = np.zeros(n, dtype=bool)

    entry_levels: Optional[pd.Series] = None
    regime_meta: Dict[str, Any] = {
        "regime_filter_mode": normalize_regime_filter_mode(regime_filter_mode),
        "regime_filter_blocked_entries": 0,
    }
    if entries_override is not None:
        try:
            # Align override to df index; treat non-zero as signal (+1 long / -1 short preserved if provided)
            ov = entries_override.reindex(df.index).fillna(0)
            # coerce to integers in {-1,0,1}
            ov = ov.astype(float).clip(-1, 1).round().astype("int8")
            entries = pd.Series(ov.values, index=df.index, dtype="int8")
        except Exception:
            # Fallback to fresh detection if override malformed
            entries, entry_levels, regime_meta = _detect_entries(
                df,
                wma_period=wma_period,
                min_first_swing=min_first_swing,
                disable_min_first_swing=disable_min_first_swing,
                require_break_pullback_extreme=require_break_pullback_extreme,
                enforce_color_swings=enforce_color_swings,
                entry_requires_small_body=entry_requires_small_body,
                entry_requires_wick_bias=entry_requires_wick_bias,
                entry_small_body_lookback=entry_small_body_lookback,
                entry_small_body_frac_of_avg_range=entry_small_body_frac_of_avg_range,
                entry_min_pullback_retrace_pct=entry_min_pullback_retrace_pct,
                adx_period=adx_period,
                min_adx=min_adx,
                wma_slope_lookback=wma_slope_lookback,
                min_wma_slope_bps_per_bar=min_wma_slope_bps_per_bar,
                regime_filter_mode=regime_filter_mode,
                regime_er_window=regime_er_window,
                regime_er_min=regime_er_min,
                stoch_side_mode=stoch_side_mode,
                stoch_side_upper=stoch_side_upper,
                stoch_side_lower=stoch_side_lower,
                stoch_side_allow_unknown=stoch_side_allow_unknown,
                stoch_side_direction_mode=stoch_side_direction_mode,
                stoch_side_calc_style=stoch_side_calc_style,
                entry_on_touch=entry_on_touch,
                compute_entry_level=(record_entry_trigger or entry_on_touch),
            )
    else:
        entries, entry_levels, regime_meta = _detect_entries(
            df,
            wma_period=wma_period,
            min_first_swing=min_first_swing,
            disable_min_first_swing=disable_min_first_swing,
            require_break_pullback_extreme=require_break_pullback_extreme,
            enforce_color_swings=enforce_color_swings,
            entry_requires_small_body=entry_requires_small_body,
            entry_requires_wick_bias=entry_requires_wick_bias,
            entry_small_body_lookback=entry_small_body_lookback,
            entry_small_body_frac_of_avg_range=entry_small_body_frac_of_avg_range,
            entry_min_pullback_retrace_pct=entry_min_pullback_retrace_pct,
            adx_period=adx_period,
            min_adx=min_adx,
            wma_slope_lookback=wma_slope_lookback,
            min_wma_slope_bps_per_bar=min_wma_slope_bps_per_bar,
            regime_filter_mode=regime_filter_mode,
            regime_er_window=regime_er_window,
            regime_er_min=regime_er_min,
            stoch_side_mode=stoch_side_mode,
            stoch_side_upper=stoch_side_upper,
            stoch_side_lower=stoch_side_lower,
            stoch_side_allow_unknown=stoch_side_allow_unknown,
            stoch_side_direction_mode=stoch_side_direction_mode,
            stoch_side_calc_style=stoch_side_calc_style,
            entry_on_touch=entry_on_touch,
            compute_entry_level=(record_entry_trigger or entry_on_touch),
        )

    def _mask_entry_levels(
        levels: Optional[pd.Series], ents: pd.Series
    ) -> Optional[pd.Series]:
        if levels is None:
            return None
        try:
            return levels.where(ents != 0)
        except Exception:
            try:
                arr = levels.to_numpy(copy=True)
                ent_arr = ents.to_numpy(copy=False)
                arr[ent_arr == 0] = np.nan
                return pd.Series(arr, index=levels.index, dtype="float")
            except Exception:
                return levels

    # Optional side filter (long-only / short-only)
    try:
        ts = (trade_side or "").strip().lower()
    except Exception:
        ts = ""
    if ts in ("long", "short"):
        try:
            ent_arr = entries.to_numpy(copy=True)
            if ts == "long":
                ent_arr[ent_arr < 0] = 0
            else:
                ent_arr[ent_arr > 0] = 0
            entries = pd.Series(ent_arr, index=entries.index, dtype="int8")
            entry_levels = _mask_entry_levels(entry_levels, entries)
        except Exception:
            pass

    regime_mode_norm = str(
        regime_meta.get("regime_filter_mode")
        or normalize_regime_filter_mode(regime_filter_mode)
    )
    regime_filter_blocked = int(
        regime_meta.get("regime_filter_blocked_entries", 0) or 0
    )

    htf_cfg = apply_htf_filter_defaults(
        {
            "htf_filter_mode": htf_filter_mode,
            "htf_trend_wma_period": htf_trend_wma_period,
        }
    )
    htf_mode_norm = str(htf_cfg.get("htf_filter_mode", "wma200"))
    try:
        htf_period = int(htf_cfg.get("htf_trend_wma_period", 0) or 0)
    except Exception:
        htf_period = 0
    htf_trend_blocked = 0
    if htf_period > 1:
        try:
            htf_wma = _wma(df["close"], htf_period)
            ent = entries.to_numpy(copy=True)
            htf_vals = pd.to_numeric(
                htf_wma.reindex(entries.index), errors="coerce"
            ).to_numpy(dtype=float, copy=False)
            close_vals = pd.to_numeric(df["close"], errors="coerce").to_numpy(
                dtype=float, copy=False
            )
            for ii in range(len(ent)):
                e = int(ent[ii])
                if e == 0:
                    continue
                w = float(htf_vals[ii]) if ii < len(htf_vals) else float("nan")
                c = float(close_vals[ii]) if ii < len(close_vals) else float("nan")
                # Match live behavior: missing/insufficient HTF history is pass-through.
                if not (math.isfinite(w) and math.isfinite(c)):
                    continue
                if (e > 0 and not (c > w)) or (e < 0 and not (c < w)):
                    ent[ii] = 0
                    htf_trend_blocked += 1
            entries = pd.Series(ent, index=entries.index, dtype="int8")
            entry_levels = _mask_entry_levels(entry_levels, entries)
        except Exception:
            htf_trend_blocked = 0

    try:
        gslo_min_stop_pct_val = (
            float(gslo_min_stop_pct) if gslo_min_stop_pct is not None else None
        )
        if gslo_min_stop_pct_val is not None:
            if not math.isfinite(gslo_min_stop_pct_val) or gslo_min_stop_pct_val <= 0:
                gslo_min_stop_pct_val = None
    except Exception:
        gslo_min_stop_pct_val = None
    gslo_premium_rate = (
        (float(gslo_min_stop_pct_val) * 0.01)
        if (gslo_min_stop_pct_val is not None)
        else 0.0
    )

    # Apply entry-day volume filter if requested
    try:
        _mode = (entry_volume_filter_mode or "none").strip().lower()
    except Exception:
        _mode = "none"
    if _mode in ("low_vs_avg", "high_vs_avg"):
        try:
            lb = int(entry_volume_lookback)
            if lb <= 0:
                lb = 20
        except Exception:
            lb = 20
        try:
            mult = float(entry_volume_multiplier)
            if not math.isfinite(mult) or mult <= 0:
                mult = 1.0
        except Exception:
            mult = 1.0
        try:
            vser = df["volume"].astype(float)
            trailing_vals = _vol_trailing_mean_shift1(vser, lb)
            trailing = pd.Series(trailing_vals, index=vser.index)
            thresh = trailing * mult
            if _mode == "low_vs_avg":
                cond = vser <= thresh
            else:
                cond = vser >= thresh
            cond = cond & thresh.notna()
            entries = pd.Series(
                np.where(cond.values, entries.values, 0),
                index=entries.index,
                dtype="int8",
            )
            entry_levels = _mask_entry_levels(entry_levels, entries)
        except Exception:
            # If anything goes wrong, keep entries unfiltered
            pass

    # Sanitize max-ATR% and max-WMA-distance filters (0 disables)
    try:
        max_atr_pct_val = float(max_atr_pct)
        if not np.isfinite(max_atr_pct_val) or max_atr_pct_val <= 0.0:
            max_atr_pct_val = 0.0
    except Exception:
        max_atr_pct_val = 0.0
    try:
        max_wma_dist_bps_val = float(max_wma_dist_bps)
        if not np.isfinite(max_wma_dist_bps_val) or max_wma_dist_bps_val <= 0.0:
            max_wma_dist_bps_val = 0.0
    except Exception:
        max_wma_dist_bps_val = 0.0

    # Sanitize impulse filter params (0 disables)
    try:
        impulse_atr_mult_val = float(impulse_atr_mult)
        if not np.isfinite(impulse_atr_mult_val) or impulse_atr_mult_val <= 0.0:
            impulse_atr_mult_val = 0.0
    except Exception:
        impulse_atr_mult_val = 0.0
    try:
        impulse_tail_frac_val = float(impulse_tail_frac)
        if (
            not np.isfinite(impulse_tail_frac_val)
            or impulse_tail_frac_val <= 0.0
            or impulse_tail_frac_val >= 1.0
        ):
            impulse_tail_frac_val = 0.2
    except Exception:
        impulse_tail_frac_val = 0.2
    try:
        impulse_cooldown_bars_val = int(impulse_cooldown_bars)
        if impulse_cooldown_bars_val <= 0:
            impulse_cooldown_bars_val = 1
    except Exception:
        impulse_cooldown_bars_val = 1

    # Track the most recent entry signal within this slice for UI
    last_sig_i: Optional[int] = None
    last_sig_side: Optional[str] = None
    last_sig_entry: Optional[float] = None
    last_sig_stop: Optional[float] = None
    trade_entry_times: list[str] = []
    trade_exit_times: list[str] = []
    trade_pnls: list[float] = []
    trade_return_pcts: list[float] = []
    trade_r_multiples: list[float] = []
    trade_sides: list[str] = []

    def _record_trade_sample(
        entry_i_idx: int,
        exit_i_idx: int,
        direction: int,
        pnl_val: float,
        *,
        entry_ts_obj: Any = None,
        trade_return_pct: Optional[float] = None,
        trade_r_multiple: Optional[float] = None,
    ) -> None:
        try:
            if entry_ts_obj is not None:
                entry_ts_txt = pd.Timestamp(entry_ts_obj).isoformat()
            else:
                entry_ts_txt = pd.Timestamp(idx[entry_i_idx]).isoformat()
        except Exception:
            entry_ts_txt = str(idx[entry_i_idx]) if entry_i_idx < len(idx) else ""
        try:
            exit_ts_txt = pd.Timestamp(idx[exit_i_idx]).isoformat()
        except Exception:
            exit_ts_txt = str(idx[exit_i_idx]) if exit_i_idx < len(idx) else ""
        trade_entry_times.append(entry_ts_txt)
        trade_exit_times.append(exit_ts_txt)
        trade_pnls.append(float(pnl_val))
        trade_return_pcts.append(float(trade_return_pct or 0.0))
        trade_r_multiples.append(float(trade_r_multiple or 0.0))
        trade_sides.append("LONG" if int(direction) > 0 else "SHORT")

    # Sanitize risk fraction once for reporting and sizing
    try:
        rp_sanitized = float(risk_pct)
    except Exception:
        rp_sanitized = DEFAULT_RISK_PCT
    if not (0.0 < rp_sanitized < 1.0):
        rp_sanitized = DEFAULT_RISK_PCT

    # Spread handling in bps (0.0 default = mid fills). Applied as half-spread on each side.
    try:
        s_bps = float(spread_bps)
        if not np.isfinite(s_bps) or s_bps < 0:
            s_bps = 0.0
    except Exception:
        s_bps = 0.0
    s_frac = s_bps * 1e-4
    # If candle bid/ask is present, surface a median spread estimate for stats
    side_spread_bps = None
    if use_side_close:
        try:
            mids = (
                np.array(close_bid, dtype=float) + np.array(close_ask, dtype=float)
            ) / 2.0
            spreads = np.array(close_ask, dtype=float) - np.array(
                close_bid, dtype=float
            )
            mask = np.isfinite(mids) & np.isfinite(spreads) & (mids > 0)
            if mask.any():
                side_spread_bps = float(
                    np.nanmedian((spreads[mask] / mids[mask]) * 1e4)
                )
        except Exception:
            side_spread_bps = None
    spread_bps_used = float(side_spread_bps if side_spread_bps is not None else s_bps)

    # --- helpers for side-aware fills ---------------------------------------
    def _entry_fill_at(k: int, direction: int) -> float:
        if use_side_close:
            return float(close_ask[k]) if direction > 0 else float(close_bid[k])
        px = float(close[k])
        return px * (1.0 + 0.5 * s_frac) if direction > 0 else px * (1.0 - 0.5 * s_frac)

    def _entry_mid_at(k: int) -> float:
        return float(close[k])

    def _entry_fill_touch(k: int, direction: int, level: float) -> Optional[float]:
        try:
            lvl = float(level)
            if not math.isfinite(lvl):
                return None
        except Exception:
            return None
        try:
            op = float(open_[k])
            if not math.isfinite(op):
                op = float(close[k])
        except Exception:
            op = float(close[k])
        if direction > 0:
            lvl_adj = lvl * (1.0 + 0.5 * s_frac)
            op_adj = op * (1.0 + 0.5 * s_frac)
            return max(op_adj, lvl_adj)
        lvl_adj = lvl * (1.0 - 0.5 * s_frac)
        op_adj = op * (1.0 - 0.5 * s_frac)
        return min(op_adj, lvl_adj)

    def _frozen_trigger_fill(direction: int, level: float) -> Optional[float]:
        """Return the trigger-side fill without consulting the execution day."""
        try:
            lvl = float(level)
            if not math.isfinite(lvl):
                return None
        except Exception:
            return None
        if direction > 0:
            return lvl * (1.0 + 0.5 * s_frac)
        return lvl * (1.0 - 0.5 * s_frac)

    def _entry_fill_touch_intraday(
        row: pd.Series, direction: int, level: float
    ) -> Optional[float]:
        try:
            lvl = float(level)
            if not math.isfinite(lvl):
                return None
        except Exception:
            return None
        try:
            op = float(row.get("open"))
            if not math.isfinite(op):
                op = float(row.get("close"))
        except Exception:
            try:
                op = float(row.get("close"))
            except Exception:
                return None
        if direction > 0:
            lvl_adj = lvl * (1.0 + 0.5 * s_frac)
            op_adj = op * (1.0 + 0.5 * s_frac)
            return max(op_adj, lvl_adj)
        lvl_adj = lvl * (1.0 - 0.5 * s_frac)
        op_adj = op * (1.0 - 0.5 * s_frac)
        return min(op_adj, lvl_adj)

    def _entry_fill_touch_intraday_payload(
        payload: Dict[str, Any], pos: int, direction: int, level: float
    ) -> Optional[float]:
        try:
            lvl = float(level)
            if not math.isfinite(lvl):
                return None
        except Exception:
            return None
        try:
            open_vals = payload.get("open")
            close_vals = payload.get("close")
            if open_vals is None or close_vals is None:
                return None
            op = float(open_vals[pos])
            if not math.isfinite(op):
                op = float(close_vals[pos])
        except Exception:
            return None
        if direction > 0:
            lvl_adj = lvl * (1.0 + 0.5 * s_frac)
            op_adj = op * (1.0 + 0.5 * s_frac)
            return max(op_adj, lvl_adj)
        lvl_adj = lvl * (1.0 - 0.5 * s_frac)
        op_adj = op * (1.0 - 0.5 * s_frac)
        return min(op_adj, lvl_adj)

    def _stop_px_at(k: int, direction: int) -> float:
        return float(low_bid[k]) if direction > 0 else float(high_ask[k])

    def _entry_fill_close_intraday(row: pd.Series, direction: int) -> Optional[float]:
        if use_intraday_side:
            try:
                if direction > 0 and "close_ask" in row:
                    px = float(row.get("close_ask"))
                    if math.isfinite(px):
                        return px
                if direction < 0 and "close_bid" in row:
                    px = float(row.get("close_bid"))
                    if math.isfinite(px):
                        return px
            except Exception:
                pass
        try:
            px = float(row.get("close"))
            if not math.isfinite(px):
                return None
        except Exception:
            return None
        return px * (1.0 + 0.5 * s_frac) if direction > 0 else px * (1.0 - 0.5 * s_frac)

    def _entry_fill_close_intraday_payload(
        payload: Dict[str, Any], pos: int, direction: int
    ) -> Optional[float]:
        if use_intraday_side:
            try:
                if direction > 0:
                    close_ask_vals = payload.get("close_ask")
                    if close_ask_vals is not None:
                        px = float(close_ask_vals[pos])
                        if math.isfinite(px):
                            return px
                else:
                    close_bid_vals = payload.get("close_bid")
                    if close_bid_vals is not None:
                        px = float(close_bid_vals[pos])
                        if math.isfinite(px):
                            return px
            except Exception:
                pass
        try:
            close_vals = payload.get("close")
            if close_vals is None:
                return None
            px = float(close_vals[pos])
            if not math.isfinite(px):
                return None
        except Exception:
            return None
        return px * (1.0 + 0.5 * s_frac) if direction > 0 else px * (1.0 - 0.5 * s_frac)

    def _signal_stop_px_from_fill(
        k: int, direction: int, entry_fill_for_stop: float
    ) -> Tuple[Optional[float], Optional[float]]:
        try:
            stop_px = _stop_px_at(k, direction)
        except Exception:
            return None, None
        try:
            if atr_vals is not None and np.isfinite(atr_vals[k]):
                dist_atr = float(atr_vals[k]) * float(stop_atr_mult)
                if direction > 0:
                    stop_px = min(stop_px, float(entry_fill_for_stop) - dist_atr)
                else:
                    stop_px = max(stop_px, float(entry_fill_for_stop) + dist_atr)
        except Exception:
            pass
        gslo_min_abs = None
        if gslo_min_stop_pct_val is not None:
            try:
                gslo_min_abs = float(entry_fill_for_stop) * (
                    gslo_min_stop_pct_val / 100.0
                )
                if gslo_min_abs > 0 and math.isfinite(gslo_min_abs):
                    if direction > 0:
                        limit = (
                            float(entry_fill_for_stop)
                            - gslo_min_abs
                            - GSLO_DISTANCE_EPS
                        )
                        stop_px = min(stop_px, limit)
                    else:
                        limit = (
                            float(entry_fill_for_stop)
                            + gslo_min_abs
                            + GSLO_DISTANCE_EPS
                        )
                        stop_px = max(stop_px, limit)
                else:
                    gslo_min_abs = None
            except Exception:
                gslo_min_abs = None
        return float(stop_px), (
            float(gslo_min_abs) if gslo_min_abs is not None else None
        )

    def _resolve_touch_entry(
        k: int,
        direction: int,
        level: Optional[float],
    ) -> Tuple[
        bool,
        float,
        float,
        Optional[pd.Timestamp],
        Optional[pd.DataFrame],
        Optional[float],
        Optional[float],
    ]:
        entry_px = _entry_mid_at(k)
        entry_fill = _entry_fill_at(k, direction)
        entry_ts: Optional[pd.Timestamp] = None
        entry_intra = None
        stop_px = None
        gslo_min_abs = None
        signal_k = int(entry_signal_source[k]) if next_day_hourly else int(k)
        if signal_k < 0 or signal_k >= n:
            return False, float(entry_px), float(entry_fill), None, None, None, None
        if next_day_hourly and not use_touch_confirm_hourly:
            # Never degrade the causal mode to daily-candle touch logic when
            # the required completed hourly data is absent.
            return False, float(entry_px), float(entry_fill), None, None, None, None
        if not entry_on_touch or level is None or not math.isfinite(float(level)):
            stop_px, gslo_min_abs = _signal_stop_px_from_fill(
                signal_k, direction, float(entry_fill)
            )
            return (
                True,
                float(entry_px),
                float(entry_fill),
                entry_ts,
                entry_intra,
                stop_px,
                gslo_min_abs,
            )

        lvl = float(level)
        frozen_stop_px = None
        frozen_gslo_min_abs = None
        if next_day_hourly:
            frozen_fill = _frozen_trigger_fill(direction, lvl)
            if frozen_fill is None:
                return False, float(entry_px), float(entry_fill), None, None, None, None
            frozen_stop_px, frozen_gslo_min_abs = _signal_stop_px_from_fill(
                signal_k, direction, float(frozen_fill)
            )
            if frozen_stop_px is None or not math.isfinite(float(frozen_stop_px)):
                return False, float(entry_px), float(entry_fill), None, None, None, None
        if use_touch_confirm_hourly:
            intra_payload = _intraday_runtime_for_day(k)
            if intra_payload is not None:
                payload_len = _intraday_payload_len(intra_payload)
                if payload_len <= 0:
                    return (
                        False,
                        float(entry_px),
                        float(entry_fill),
                        None,
                        None,
                        None,
                        None,
                    )
                touch_pos: Optional[int] = None
                touch_fill: Optional[float] = None
                high_vals = intra_payload.get("high")
                low_vals = intra_payload.get("low")
                try:
                    if direction > 0 and high_vals is not None:
                        hits = np.flatnonzero(
                            np.isfinite(high_vals) & (high_vals >= lvl)
                        )
                    elif direction < 0 and low_vals is not None:
                        hits = np.flatnonzero(np.isfinite(low_vals) & (low_vals <= lvl))
                    else:
                        hits = np.empty(0, dtype=int)
                except Exception:
                    hits = np.empty(0, dtype=int)
                if hits.size:
                    touch_pos = int(hits[0])
                    touch_fill = _entry_fill_touch_intraday_payload(
                        intra_payload, touch_pos, direction, lvl
                    )
                    if touch_fill is None:
                        touch_fill = _entry_fill_touch(k, direction, lvl)
                    if touch_fill is None:
                        touch_fill = float(entry_fill)
                if touch_pos is None or touch_fill is None:
                    return (
                        False,
                        float(entry_px),
                        float(entry_fill),
                        None,
                        None,
                        None,
                        None,
                    )
                if next_day_hourly:
                    stop_px, gslo_min_abs = frozen_stop_px, frozen_gslo_min_abs
                else:
                    stop_px, gslo_min_abs = _signal_stop_px_from_fill(
                        k, direction, float(touch_fill)
                    )
                if stop_px is None or not math.isfinite(float(stop_px)):
                    return (
                        False,
                        float(entry_px),
                        float(entry_fill),
                        None,
                        None,
                        None,
                        None,
                    )
                if next_day_hourly:
                    try:
                        stop_extremes = (
                            intra_payload.get("low_bid")
                            if direction > 0
                            and intra_payload.get("low_bid") is not None
                            else (
                                intra_payload.get("high_ask")
                                if direction < 0
                                and intra_payload.get("high_ask") is not None
                                else low_vals if direction > 0 else high_vals
                            )
                        )
                        prior = np.asarray(stop_extremes, dtype=float)[
                            : int(touch_pos) + 1
                        ]
                        invalidated = (
                            np.any(np.isfinite(prior) & (prior <= float(stop_px)))
                            if direction > 0
                            else np.any(np.isfinite(prior) & (prior >= float(stop_px)))
                        )
                        if bool(invalidated):
                            return (
                                False,
                                float(entry_px),
                                float(entry_fill),
                                None,
                                None,
                                None,
                                None,
                            )
                    except Exception:
                        return (
                            False,
                            float(entry_px),
                            float(entry_fill),
                            None,
                            None,
                            None,
                            None,
                        )

                side_sign = 1 if direction > 0 else -1
                corr_n = 0
                corr_high: Optional[float] = None
                corr_low: Optional[float] = None
                dir_vals = intra_payload.get("dir")
                close_vals = intra_payload.get("close")
                ts_vals = intra_payload.get("index")
                for pos in range(int(touch_pos), payload_len):
                    try:
                        bclose = float(close_vals[pos])
                    except Exception:
                        continue
                    if not math.isfinite(bclose):
                        continue
                    try:
                        b_dir = int(dir_vals[pos])
                    except Exception:
                        b_dir = 0
                    bh = None
                    bl = None
                    try:
                        bh_val = float(high_vals[pos])
                        if math.isfinite(bh_val):
                            bh = bh_val
                    except Exception:
                        pass
                    try:
                        bl_val = float(low_vals[pos])
                        if math.isfinite(bl_val):
                            bl = bl_val
                    except Exception:
                        pass
                    if next_day_hourly:
                        try:
                            stop_extremes = (
                                intra_payload.get("low_bid")
                                if direction > 0
                                and intra_payload.get("low_bid") is not None
                                else (
                                    intra_payload.get("high_ask")
                                    if direction < 0
                                    and intra_payload.get("high_ask") is not None
                                    else low_vals if direction > 0 else high_vals
                                )
                            )
                            stop_extreme = float(stop_extremes[pos])
                            invalidated = (
                                direction > 0 and stop_extreme <= float(stop_px)
                            ) or (direction < 0 and stop_extreme >= float(stop_px))
                            if invalidated:
                                return (
                                    False,
                                    float(entry_px),
                                    float(entry_fill),
                                    None,
                                    None,
                                    None,
                                    None,
                                )
                        except Exception:
                            return (
                                False,
                                float(entry_px),
                                float(entry_fill),
                                None,
                                None,
                                None,
                                None,
                            )
                    if b_dir == (-side_sign):
                        corr_n += 1
                        if bh is not None:
                            corr_high = bh if corr_high is None else max(corr_high, bh)
                        if bl is not None:
                            corr_low = bl if corr_low is None else min(corr_low, bl)
                        continue
                    if b_dir != side_sign or corr_n < 1:
                        continue

                    if direction > 0:
                        break_level = corr_high
                        broke = break_level is not None and float(bclose) > float(
                            break_level
                        )
                        invalidation = corr_low
                        stop_ok = invalidation is not None and float(stop_px) <= float(
                            invalidation
                        )
                    else:
                        break_level = corr_low
                        broke = break_level is not None and float(bclose) < float(
                            break_level
                        )
                        invalidation = corr_high
                        stop_ok = invalidation is not None and float(stop_px) >= float(
                            invalidation
                        )
                    if not broke or not stop_ok:
                        if broke and not stop_ok:
                            return (
                                False,
                                float(entry_px),
                                float(entry_fill),
                                None,
                                None,
                                None,
                                None,
                            )
                        continue

                    conf_fill = _entry_fill_close_intraday_payload(
                        intra_payload, pos, direction
                    )
                    if conf_fill is None:
                        return (
                            False,
                            float(entry_px),
                            float(entry_fill),
                            None,
                            None,
                            None,
                            None,
                        )
                    try:
                        ts_val = ts_vals[pos]
                    except Exception:
                        ts_val = None
                    entry_ts = (
                        pd.Timestamp(ts_val) + pd.Timedelta(microseconds=1)
                        if ts_val is not None
                        else None
                    )
                    entry_fill = float(conf_fill)
                    entry_px = float(conf_fill)
                    return (
                        True,
                        float(entry_px),
                        float(entry_fill),
                        entry_ts,
                        None,
                        float(stop_px),
                        gslo_min_abs,
                    )
                return False, float(entry_px), float(entry_fill), None, None, None, None

            entry_intra = _intraday_for_day(k)
            if entry_intra is None or entry_intra.empty:
                return False, float(entry_px), float(entry_fill), None, None, None, None
            touch_pos = None
            touch_fill = None
            for pos, (_, row) in enumerate(entry_intra.iterrows()):
                try:
                    hi = float(row.get("high"))
                    lo = float(row.get("low"))
                except Exception:
                    continue
                if direction > 0 and math.isfinite(hi) and hi >= lvl:
                    touch_pos = pos
                elif direction < 0 and math.isfinite(lo) and lo <= lvl:
                    touch_pos = pos
                if touch_pos is None:
                    continue
                touch_fill = _entry_fill_touch_intraday(row, direction, lvl)
                if touch_fill is None:
                    touch_fill = _entry_fill_touch(k, direction, lvl)
                if touch_fill is None:
                    touch_fill = float(entry_fill)
                break
            if touch_pos is None or touch_fill is None:
                return (
                    False,
                    float(entry_px),
                    float(entry_fill),
                    None,
                    entry_intra,
                    None,
                    None,
                )
            if next_day_hourly:
                stop_px, gslo_min_abs = frozen_stop_px, frozen_gslo_min_abs
            else:
                stop_px, gslo_min_abs = _signal_stop_px_from_fill(
                    k, direction, float(touch_fill)
                )
            if stop_px is None or not math.isfinite(float(stop_px)):
                return (
                    False,
                    float(entry_px),
                    float(entry_fill),
                    None,
                    entry_intra,
                    None,
                    None,
                )
            if next_day_hourly:
                try:
                    stop_col = (
                        "low_bid"
                        if direction > 0 and "low_bid" in entry_intra.columns
                        else (
                            "high_ask"
                            if direction < 0 and "high_ask" in entry_intra.columns
                            else "low" if direction > 0 else "high"
                        )
                    )
                    prior = pd.to_numeric(
                        entry_intra.iloc[: int(touch_pos) + 1][stop_col],
                        errors="coerce",
                    )
                    invalidated = (
                        bool((prior <= float(stop_px)).any())
                        if direction > 0
                        else bool((prior >= float(stop_px)).any())
                    )
                    if invalidated:
                        return (
                            False,
                            float(entry_px),
                            float(entry_fill),
                            None,
                            entry_intra,
                            None,
                            None,
                        )
                except Exception:
                    return (
                        False,
                        float(entry_px),
                        float(entry_fill),
                        None,
                        entry_intra,
                        None,
                        None,
                    )

            side_sign = 1 if direction > 0 else -1
            corr_n = 0
            corr_high = None
            corr_low = None
            for ts, row in entry_intra.iloc[touch_pos:].iterrows():
                b_dir = _dir_sign_from_ohlc(row.get("open"), row.get("close"))
                bh = _safe_float(row.get("high"))
                bl = _safe_float(row.get("low"))
                bclose = _safe_float(row.get("close"))
                if bclose is None:
                    continue
                if next_day_hourly:
                    stop_extreme = _safe_float(
                        row.get("low_bid" if direction > 0 else "high_ask")
                    )
                    if stop_extreme is None:
                        stop_extreme = bl if direction > 0 else bh
                    if stop_extreme is None:
                        return (
                            False,
                            float(entry_px),
                            float(entry_fill),
                            None,
                            entry_intra,
                            None,
                            None,
                        )
                    if (direction > 0 and stop_extreme <= float(stop_px)) or (
                        direction < 0 and stop_extreme >= float(stop_px)
                    ):
                        return (
                            False,
                            float(entry_px),
                            float(entry_fill),
                            None,
                            entry_intra,
                            None,
                            None,
                        )
                if b_dir == (-side_sign):
                    corr_n += 1
                    if bh is not None:
                        corr_high = bh if corr_high is None else max(corr_high, bh)
                    if bl is not None:
                        corr_low = bl if corr_low is None else min(corr_low, bl)
                    continue
                if b_dir != side_sign or corr_n < 1:
                    continue

                if direction > 0:
                    break_level = corr_high
                    broke = break_level is not None and float(bclose) > float(
                        break_level
                    )
                    invalidation = corr_low
                    stop_ok = invalidation is not None and float(stop_px) <= float(
                        invalidation
                    )
                else:
                    break_level = corr_low
                    broke = break_level is not None and float(bclose) < float(
                        break_level
                    )
                    invalidation = corr_high
                    stop_ok = invalidation is not None and float(stop_px) >= float(
                        invalidation
                    )
                if not broke or not stop_ok:
                    if broke and not stop_ok:
                        return (
                            False,
                            float(entry_px),
                            float(entry_fill),
                            None,
                            entry_intra,
                            None,
                            None,
                        )
                    continue

                conf_fill = _entry_fill_close_intraday(row, direction)
                if conf_fill is None:
                    return (
                        False,
                        float(entry_px),
                        float(entry_fill),
                        None,
                        entry_intra,
                        None,
                        None,
                    )
                entry_ts = pd.Timestamp(ts) + pd.Timedelta(microseconds=1)
                entry_fill = float(conf_fill)
                entry_px = float(conf_fill)
                return (
                    True,
                    float(entry_px),
                    float(entry_fill),
                    entry_ts,
                    entry_intra,
                    float(stop_px),
                    gslo_min_abs,
                )
            return (
                False,
                float(entry_px),
                float(entry_fill),
                None,
                entry_intra,
                None,
                None,
            )

        if use_intraday:
            entry_intra = _intraday_for_day(k)
            if entry_intra is not None and not entry_intra.empty:
                for ts, row in entry_intra.iterrows():
                    try:
                        hi = float(row.get("high"))
                        lo = float(row.get("low"))
                    except Exception:
                        continue
                    if direction > 0 and math.isfinite(hi) and hi >= lvl:
                        entry_ts = pd.Timestamp(ts)
                        alt_fill = _entry_fill_touch_intraday(row, direction, lvl)
                        if alt_fill is not None:
                            entry_fill = float(alt_fill)
                            entry_px = float(entry_fill)
                        break
                    if direction < 0 and math.isfinite(lo) and lo <= lvl:
                        entry_ts = pd.Timestamp(ts)
                        alt_fill = _entry_fill_touch_intraday(row, direction, lvl)
                        if alt_fill is not None:
                            entry_fill = float(alt_fill)
                            entry_px = float(entry_fill)
                        break
                if entry_ts is None:
                    return (
                        False,
                        float(entry_px),
                        float(entry_fill),
                        None,
                        entry_intra,
                        None,
                        None,
                    )
            else:
                alt_fill = _entry_fill_touch(k, direction, lvl)
                if alt_fill is not None:
                    entry_fill = float(alt_fill)
                    entry_px = float(entry_fill)
        else:
            alt_fill = _entry_fill_touch(k, direction, lvl)
            if alt_fill is not None:
                entry_fill = float(alt_fill)
                entry_px = float(entry_fill)

        if next_day_hourly:
            stop_px, gslo_min_abs = frozen_stop_px, frozen_gslo_min_abs
        else:
            stop_px, gslo_min_abs = _signal_stop_px_from_fill(
                k, direction, float(entry_fill)
            )
        return (
            True,
            float(entry_px),
            float(entry_fill),
            entry_ts,
            entry_intra,
            stop_px,
            gslo_min_abs,
        )

    def _stop_fill(px: float, direction: int) -> float:
        if use_side_stop:
            return float(px)
        return (
            float(px * (1.0 - 0.5 * s_frac))
            if direction > 0
            else float(px * (1.0 + 0.5 * s_frac))
        )

    def _intraday_stop_hit(
        df_intra: pd.DataFrame,
        direction: int,
        stop_px: float,
        entry_ts: Optional[pd.Timestamp],
    ) -> bool:
        if df_intra is None or df_intra.empty:
            return False
        if entry_ts is not None:
            try:
                df_intra = df_intra.loc[df_intra.index >= entry_ts]
            except Exception:
                pass
        if df_intra is None or df_intra.empty:
            return False
        try:
            if direction > 0:
                col = (
                    "low_bid"
                    if use_intraday_side and "low_bid" in df_intra.columns
                    else "low"
                )
                lows = df_intra[col].astype(float)
                return bool((lows <= float(stop_px)).any())
            col = (
                "high_ask"
                if use_intraday_side and "high_ask" in df_intra.columns
                else "high"
            )
            highs = df_intra[col].astype(float)
            return bool((highs >= float(stop_px)).any())
        except Exception:
            return False

    def _intraday_stop_hit_payload(
        payload: Optional[Dict[str, Any]],
        direction: int,
        stop_px: float,
        entry_ts: Optional[pd.Timestamp],
    ) -> bool:
        if not isinstance(payload, dict):
            return False
        start_pos = 0
        if entry_ts is not None:
            try:
                idx_vals = payload.get("index")
                if idx_vals is not None:
                    ts_arr = np.asarray(idx_vals)
                    cutoff = np.datetime64(pd.Timestamp(entry_ts).to_datetime64())
                    start_pos = int(np.searchsorted(ts_arr, cutoff, side="left"))
            except Exception:
                start_pos = 0
        try:
            if direction > 0:
                lows = payload.get("low_bid") if use_intraday_side else None
                if lows is None:
                    lows = payload.get("low")
                if lows is None:
                    return False
                low_vals = np.asarray(lows, dtype=float)[start_pos:]
                if low_vals.size <= 0:
                    return False
                return bool(
                    np.any(np.isfinite(low_vals) & (low_vals <= float(stop_px)))
                )
            highs = payload.get("high_ask") if use_intraday_side else None
            if highs is None:
                highs = payload.get("high")
            if highs is None:
                return False
            high_vals = np.asarray(highs, dtype=float)[start_pos:]
            if high_vals.size <= 0:
                return False
            return bool(np.any(np.isfinite(high_vals) & (high_vals >= float(stop_px))))
        except Exception:
            return False

    def _close_fill_at(k: int, direction: int) -> float:
        if use_side_close:
            return float(close_bid[k]) if direction > 0 else float(close_ask[k])
        px = float(close[k])
        return px * (1.0 - 0.5 * s_frac) if direction > 0 else px * (1.0 + 0.5 * s_frac)

    def _mark_px_at(k: int, direction: int) -> float:
        if use_side_close:
            return float(close_bid[k]) if direction > 0 else float(close_ask[k])
        return float(close[k])

    def _intraday_close_fill(row: pd.Series, direction: int) -> Optional[float]:
        try:
            if use_end_leg_side:
                if direction > 0 and ("close_bid" in row.index):
                    px = float(row.get("close_bid"))
                    if math.isfinite(px):
                        return px
                if direction < 0 and ("close_ask" in row.index):
                    px = float(row.get("close_ask"))
                    if math.isfinite(px):
                        return px
            px_mid = float(row.get("close"))
            if not math.isfinite(px_mid):
                return None
            if use_side_close:
                return px_mid
            return (
                px_mid * (1.0 - 0.5 * s_frac)
                if direction > 0
                else px_mid * (1.0 + 0.5 * s_frac)
            )
        except Exception:
            return None

    def _intraday_end_leg_exit(
        df_intra: Optional[pd.DataFrame],
        direction: int,
        entry_ts: Optional[pd.Timestamp],
        mode: str,
    ) -> tuple[bool, Optional[float], Optional[float]]:
        if df_intra is None or df_intra.empty:
            return False, None, None
        view = df_intra
        if entry_ts is not None:
            try:
                view = view.loc[view.index >= entry_ts]
            except Exception:
                pass
        if view is None or view.empty:
            return False, None, None
        bars = view.reset_index(drop=False)
        opp_i = None
        opp_hi = None
        opp_lo = None
        for r_i, row in bars.iterrows():
            try:
                o = float(row.get("open"))
                c = float(row.get("close"))
                h = float(row.get("high"))
                l = float(row.get("low"))
            except Exception:
                continue
            if not (
                math.isfinite(o)
                and math.isfinite(c)
                and math.isfinite(h)
                and math.isfinite(l)
            ):
                continue
            col = 1 if c > o else (-1 if c < o else 0)
            is_opp = (col < 0) if direction > 0 else (col > 0)
            if mode == "color":
                if is_opp:
                    fill = _intraday_close_fill(row, direction)
                    if fill is None:
                        return False, None, None
                    return True, float(c), float(fill)
                continue
            if opp_i is None:
                if is_opp:
                    opp_i = int(r_i)
                    opp_hi = float(h)
                    opp_lo = float(l)
                continue
            try:
                if direction > 0:
                    hit = (
                        (float(l) <= float(opp_lo))
                        if mode == "break_touch"
                        else (float(c) <= float(opp_lo))
                    )
                    if hit:
                        if mode == "break_touch":
                            try:
                                px = float(opp_lo)
                                if not math.isfinite(px):
                                    return False, None, None
                                fill = (
                                    px
                                    if use_side_close
                                    else (px * (1.0 - 0.5 * s_frac))
                                )
                                return True, float(px), float(fill)
                            except Exception:
                                return False, None, None
                        fill = _intraday_close_fill(row, direction)
                        if fill is None:
                            return False, None, None
                        return True, float(c), float(fill)
                else:
                    hit = (
                        (float(h) >= float(opp_hi))
                        if mode == "break_touch"
                        else (float(c) >= float(opp_hi))
                    )
                    if hit:
                        if mode == "break_touch":
                            try:
                                px = float(opp_hi)
                                if not math.isfinite(px):
                                    return False, None, None
                                fill = (
                                    px
                                    if use_side_close
                                    else (px * (1.0 + 0.5 * s_frac))
                                )
                                return True, float(px), float(fill)
                            except Exception:
                                return False, None, None
                        fill = _intraday_close_fill(row, direction)
                        if fill is None:
                            return False, None, None
                        return True, float(c), float(fill)
            except Exception:
                continue
        return False, None, None

    def _exit_color_ok(k: int, direction: int) -> bool:
        try:
            o_k = float(df["open"].iloc[k])
            c_k = float(close[k])
        except Exception:
            return False
        if direction > 0:
            return c_k > o_k
        return c_k < o_k

    # Precompute ATR for optional stop widening or impulse filter (vectorized)
    atr_vals = None
    try:
        per = int(stop_atr_period)
        try:
            stop_mult = float(stop_atr_mult)
            stop_mult_ok = np.isfinite(stop_mult) and stop_mult > 0.0
        except Exception:
            stop_mult_ok = False
        need_atr = per > 1 and (
            stop_mult_ok or impulse_atr_mult_val > 0.0 or max_atr_pct_val > 0.0
        )
        if need_atr:
            hi_ser = df["high"].astype(float)
            lo_ser = df["low"].astype(float)
            cl_ser = df["close"].astype(float)
            hi_arr = hi_ser.to_numpy(copy=False)
            lo_arr = lo_ser.to_numpy(copy=False)
            cl_arr = cl_ser.to_numpy(copy=False)
            k = (_hash_float_arrays(hi_arr, lo_arr, cl_arr), int(per))
            if k in _ATR_CACHE:
                atr_vals = _ATR_CACHE.pop(k)
                _ATR_CACHE[k] = atr_vals
            else:
                n = cl_arr.shape[0]
                pc = np.empty_like(cl_arr)
                pc[0] = np.nan
                pc[1:] = cl_arr[:-1]
                tr1 = np.abs(hi_arr - lo_arr)
                tr2 = np.abs(hi_arr - pc)
                tr3 = np.abs(lo_arr - pc)
                tr = np.nanmax(np.vstack([tr1, tr2, tr3]), axis=0)
                if n < per:
                    atr_vals = np.full(n, np.nan, dtype=float)
                else:
                    kern = np.ones(per, dtype=float) / float(per)
                    valid = np.convolve(tr, kern, mode="valid")
                    atr_vals = np.empty(n, dtype=float)
                    atr_vals[: per - 1] = np.nan
                    atr_vals[per - 1 :] = valid
                _ATR_CACHE[k] = atr_vals
                if len(_ATR_CACHE) > _ATR_CACHE_MAX:
                    _ATR_CACHE.popitem(last=False)
        else:
            atr_vals = None
    except Exception:
        atr_vals = None

    # Apply max-ATR% filter if enabled
    atr_pct_blocked = 0
    if max_atr_pct_val > 0.0 and atr_vals is not None:
        try:
            atr_arr = np.asarray(atr_vals, dtype=float)
            cl_arr = np.asarray(close, dtype=float)
            mask = np.isfinite(atr_arr) & np.isfinite(cl_arr) & (cl_arr > 0.0)
            atr_pct = np.full(n, np.nan, dtype=float)
            atr_pct[mask] = (atr_arr[mask] / cl_arr[mask]) * 100.0
            ent = entries.to_numpy(copy=True)
            block = (ent != 0) & (atr_pct > float(max_atr_pct_val))
            if block.any():
                ent[block] = 0
                atr_pct_blocked = int(block.sum())
                entries = pd.Series(ent, index=entries.index, dtype="int8")
                entry_levels = _mask_entry_levels(entry_levels, entries)
        except Exception:
            atr_pct_blocked = 0

    # Apply max-WMA-distance filter if enabled
    wma_dist_blocked = 0
    if max_wma_dist_bps_val > 0.0:
        try:
            wma_ser = _wma(df["close"].astype(float), int(wma_period))
            wma_arr = np.asarray(wma_ser, dtype=float)
            cl_arr = np.asarray(close, dtype=float)
            mask = np.isfinite(wma_arr) & np.isfinite(cl_arr) & (wma_arr != 0.0)
            dist_bps = np.full(n, np.nan, dtype=float)
            dist_bps[mask] = (
                np.abs(cl_arr[mask] - wma_arr[mask]) / np.abs(wma_arr[mask])
            ) * 1e4
            ent = entries.to_numpy(copy=True)
            block = (ent != 0) & (dist_bps > float(max_wma_dist_bps_val))
            if block.any():
                ent[block] = 0
                wma_dist_blocked = int(block.sum())
                entries = pd.Series(ent, index=entries.index, dtype="int8")
                entry_levels = _mask_entry_levels(entry_levels, entries)
        except Exception:
            wma_dist_blocked = 0

    # Apply impulse filter if enabled
    impulse_blocked = 0
    if (
        impulse_atr_mult_val > 0.0
        and impulse_cooldown_bars_val > 0
        and atr_vals is not None
    ):
        try:
            rng = np.asarray(high, dtype=float) - np.asarray(low, dtype=float)
            cl_arr = np.asarray(close, dtype=float)
            op_arr = np.asarray(open_, dtype=float)
            atr_arr = np.asarray(atr_vals, dtype=float)
            thresh = atr_arr * float(impulse_atr_mult_val)
            valid = (
                np.isfinite(rng) & np.isfinite(thresh) & (rng > 0.0) & (thresh > 0.0)
            )
            bottom = np.asarray(low, dtype=float) + (impulse_tail_frac_val * rng)
            top = np.asarray(high, dtype=float) - (impulse_tail_frac_val * rng)
            range_ok = valid & (rng >= thresh)
            bear = range_ok & (cl_arr < op_arr) & (cl_arr <= bottom)
            bull = range_ok & (cl_arr > op_arr) & (cl_arr >= top)

            w = int(impulse_cooldown_bars_val)
            if w > 0:
                idxs = np.arange(n)
                bear_prefix = np.concatenate(([0], np.cumsum(bear.astype(int))))
                bull_prefix = np.concatenate(([0], np.cumsum(bull.astype(int))))
                start = np.maximum(0, idxs - w)
                bear_prev = (bear_prefix[idxs] - bear_prefix[start]) > 0
                bull_prev = (bull_prefix[idxs] - bull_prefix[start]) > 0

                ent = entries.to_numpy(copy=True)
                long_block = (ent > 0) & bear_prev
                short_block = (ent < 0) & bull_prev
                if long_block.any() or short_block.any():
                    ent[long_block | short_block] = 0
                    impulse_blocked = int(long_block.sum() + short_block.sum())
                    entries = pd.Series(ent, index=entries.index, dtype="int8")
                    entry_levels = _mask_entry_levels(entry_levels, entries)
        except Exception:
            impulse_blocked = 0

    prev_bar_blocked = 0
    if bool(signal_block_prev_bar_opposite):
        try:
            entries, prev_bar_blocked = _apply_prev_bar_opposite_block(
                entries,
                open_,
                high,
                low,
                close,
                prev_bar_doji_max_body_frac=prev_bar_doji_max_body_frac,
            )
            entry_levels = _mask_entry_levels(entry_levels, entries)
        except Exception:
            prev_bar_blocked = 0

    # Preserve the fully filtered signal-day values for UI/live setup
    # surfacing, then move only execution to the next available trading bar.
    signal_entries = entries.copy()
    signal_entry_levels = entry_levels.copy() if entry_levels is not None else None
    entry_signal_source = np.arange(n, dtype=int)
    if next_day_hourly:
        shifted_entries = np.zeros(n, dtype=np.int8)
        entry_signal_source = np.full(n, -1, dtype=int)
        if n > 1:
            signal_values = signal_entries.to_numpy(dtype=np.int8, copy=False)
            for source_i in range(n - 1):
                try:
                    source_day = pd.Timestamp(df.index[source_i]).normalize()
                    expected_day = source_day + pd.Timedelta(days=1)
                    if skip_weekends_flag:
                        while expected_day.weekday() >= 5:
                            expected_day += pd.Timedelta(days=1)
                    execution_day = pd.Timestamp(df.index[source_i + 1]).normalize()
                except Exception:
                    continue
                # A missing D+1 session (for example a market holiday) expires
                # the setup; it must not leak into the following trading day.
                if execution_day != expected_day:
                    continue
                shifted_entries[source_i + 1] = signal_values[source_i]
                entry_signal_source[source_i + 1] = source_i
        entries = pd.Series(shifted_entries, index=df.index, dtype="int8")
        if signal_entry_levels is not None:
            shifted_levels = np.full(n, np.nan, dtype=float)
            if n > 1:
                signal_level_values = pd.to_numeric(
                    signal_entry_levels, errors="coerce"
                ).to_numpy(dtype=float, copy=False)
                for execution_i in range(1, n):
                    source_i = int(entry_signal_source[execution_i])
                    if source_i >= 0:
                        shifted_levels[execution_i] = signal_level_values[source_i]
            entry_levels = pd.Series(shifted_levels, index=df.index, dtype="float")

    def _surface_pending_daily_signal(stats_out: Dict[str, Any]) -> None:
        """Expose a completed D signal even though its D+1 bar is not present yet."""
        stats_out["entry_next_day_hourly"] = bool(next_day_hourly)
        if not next_day_hourly or n <= 0:
            return
        stats_out["signal_on_last_bar"] = False
        try:
            direction = int(signal_entries.iloc[n - 1])
        except Exception:
            direction = 0
        if direction == 0 or signal_entry_levels is None:
            return
        try:
            trigger = float(signal_entry_levels.iloc[n - 1])
        except Exception:
            return
        if not math.isfinite(trigger):
            return
        trigger_fill = _frozen_trigger_fill(direction, trigger)
        if trigger_fill is None:
            return
        stop_px, _ = _signal_stop_px_from_fill(n - 1, direction, float(trigger_fill))
        if stop_px is None or not math.isfinite(float(stop_px)):
            return
        stats_out["signal_on_last_bar"] = True
        stats_out["signal_frozen"] = True
        stats_out["side"] = "LONG" if direction > 0 else "SHORT"
        stats_out["entry"] = float(trigger)
        stats_out["entry_trigger"] = float(trigger)
        stats_out["stop"] = float(stop_px)
        stats_out["structural_stop"] = float(_stop_px_at(n - 1, direction))
        stats_out["signal_atr"] = (
            float(atr_vals[n - 1])
            if atr_vals is not None and np.isfinite(atr_vals[n - 1])
            else None
        )
        stats_out["signal_atr_period"] = int(stop_atr_period)
        stats_out["signal_atr_mult"] = float(stop_atr_mult)
        try:
            signal_ts = pd.Timestamp(df.index[n - 1])
            stats_out["entry_time"] = signal_ts.isoformat()
            stats_out["signal_date"] = signal_ts.date().isoformat()
        except Exception:
            pass

    # Precompute trailing volume averages for 'avg20' exit mode
    try:
        _vol_ser = df["volume"].astype(float)
        _vol_avg20 = _vol_trailing_mean_shift1(_vol_ser, 20)
    except Exception:
        _vol_avg20 = None

    try:
        trailing_delay = max(0, int(trailing_start_delay_bars))
    except (TypeError, ValueError, OverflowError):
        trailing_delay = 0
    trailing_requires_close = bool(
        trailing_update_anchor_body
        or trailing_update_requires_full_body_and_entry_color
    )

    def _trailing_stop_before_bar(
        bar_i: int,
        *,
        entry_i: int,
        direction: int,
        stop_px: float,
        entry_fill: float,
        entry_color_dir: int,
        stop_anchor_idx: Optional[int],
        last_body_break_idx: Optional[int],
        gslo_min_abs: Optional[float],
    ) -> tuple[float, Optional[int], Optional[int]]:
        """Advance only trailing decisions observable before ``bar_i``.

        A body/color gate needs its decision candle's close. Its stop can
        therefore protect the NEXT bar, never earlier hours of that candle.
        Without these gates, the previous bar's extreme is already known at
        the current bar's open, so no extra bar of delay is introduced.

        Both execution engines use this transition. The candidate extreme
        and anchor remain the bar preceding the *decision* candle, matching
        the existing live recommendation rule rather than changing the rule
        to trail the confirming candle's own extreme.
        """
        unchanged = (stop_px, stop_anchor_idx, last_body_break_idx)
        decision_i = bar_i - 1 if trailing_requires_close else bar_i
        if (
            not trailing_stop_extreme
            or decision_i - entry_i < 1 + trailing_delay
            or decision_i - 1 < entry_i
        ):
            return unchanged

        def body_at(k: int) -> tuple[float, float]:
            o, c = float(open_[k]), float(close[k])
            if not (math.isfinite(o) and math.isfinite(c)):
                raise ValueError("trailing candle body is unavailable")
            return o, c

        gate_ok = True
        if trailing_update_anchor_body and stop_anchor_idx is not None:
            try:
                o_cur, c_cur = body_at(decision_i)
                o_anchor, c_anchor = body_at(stop_anchor_idx)
                gate_ok = (
                    min(o_cur, c_cur) > max(o_anchor, c_anchor)
                    if direction > 0
                    else max(o_cur, c_cur) < min(o_anchor, c_anchor)
                )
            except (IndexError, TypeError, ValueError, OverflowError):
                gate_ok = False

        if trailing_update_requires_full_body_and_entry_color:
            try:
                ref_i = (
                    last_body_break_idx if last_body_break_idx is not None else entry_i
                )
                ref_i = min(ref_i, decision_i - 1)
                o_ref, c_ref = body_at(ref_i)
                o_cur, c_cur = body_at(decision_i)
                required_color = entry_color_dir or (1 if direction > 0 else -1)
                current_color = 1 if c_cur > o_cur else (-1 if c_cur < o_cur else 0)
                cur_min, cur_max = min(o_cur, c_cur), max(o_cur, c_cur)
                body_len = cur_max - cur_min
                body_break = (
                    cur_min > max(o_ref, c_ref) - 0.1 * body_len
                    if direction > 0
                    else cur_max < min(o_ref, c_ref) + 0.1 * body_len
                )
                body_ok = bool(current_color == required_color and body_break)
            except (IndexError, TypeError, ValueError, OverflowError):
                body_ok = False
            gate_ok = gate_ok and body_ok
            if body_ok:
                last_body_break_idx = decision_i

        if not gate_ok:
            return stop_px, stop_anchor_idx, last_body_break_idx

        try:
            extreme = float(
                low_bid[decision_i - 1] if direction > 0 else high_ask[decision_i - 1]
            )
            if not math.isfinite(extreme):
                return stop_px, stop_anchor_idx, last_body_break_idx
            candidate = (
                max(stop_px, extreme) if direction > 0 else min(stop_px, extreme)
            )
            if gslo_min_abs is not None and math.isfinite(gslo_min_abs):
                candidate = (
                    min(candidate, entry_fill - gslo_min_abs - GSLO_DISTANCE_EPS)
                    if direction > 0
                    else max(candidate, entry_fill + gslo_min_abs + GSLO_DISTANCE_EPS)
                )
            # A broker-distance clamp must never loosen an existing stop.
            stop_px = (
                max(stop_px, candidate) if direction > 0 else min(stop_px, candidate)
            )
        except (IndexError, TypeError, ValueError, OverflowError):
            return stop_px, stop_anchor_idx, last_body_break_idx
        if trailing_update_anchor_body:
            stop_anchor_idx = decision_i - 1
        return stop_px, stop_anchor_idx, last_body_break_idx

    # Determine starting index for trading window if provided
    i = 0
    if start_date is not None:
        try:
            # Align to first index >= start_date
            start_ts = (
                pd.Timestamp(start_date).tz_localize(None)
                if pd.Timestamp(start_date).tzinfo
                else pd.Timestamp(start_date)
            )
            # Using searchsorted for efficiency
            i = int(df.index.searchsorted(start_ts, side="left"))
            if i < 0:
                i = 0
            if i >= n:
                i = n  # no trades will be processed
        except Exception:
            i = 0
    # When allowing multiple concurrent positions, use a day-by-day engine
    if int(max_concurrent) > 1:
        cap = float(initial_capital)
        wins = 0
        trades = 0
        gslo_premium_total = 0.0
        gslo_premium_hits = 0
        # Container for open trades
        open_trades: list[dict] = []

        # Helper to emit debug line
        def _dbg_emit(
            trd,
            exit_j_idx: int,
            exit_px: float,
            exit_fill: float,
            pnl: float,
            stopped: bool,
            premium: float = 0.0,
        ):
            if not debug:
                return
            try:
                entry_ts_info = ""
                try:
                    if trd.get("entry_ts") is not None:
                        entry_ts_info = (
                            f", entry_ts={pd.Timestamp(trd['entry_ts']).isoformat()}"
                        )
                except Exception:
                    entry_ts_info = ""
                prem_info = (
                    f", premium={premium:.2f}"
                    if premium and abs(premium) > 1e-12
                    else ""
                )
                print(
                    f"[DBG] Trade {trades}: {('LONG' if trd['dir']>0 else 'SHORT')}"
                    f" {idx[trd['entry_i']].date()} -> {idx[exit_j_idx].date()} | "
                    f"entry_mid={trd['entry_px']:.4f}, exit_mid={exit_px:.4f}, qty={trd['qty']:.4f}, "
                    f"entry_fill={trd['entry_fill']:.4f}{entry_ts_info}, exit_fill={exit_fill:.4f}, pnl={pnl:.2f}{prem_info}, cap_end={cap:.2f}"
                    f"{' (STOP)' if stopped else ''}"
                )
                initial_risk_eur = float(trd["risk_eur"])
                eff_stop_dist = float(trd["eff_stop_dist"])
                initial_stop_dist = float(trd["initial_stop_dist"])
                realized_loss_frac = (-pnl / trd["cap_entry"]) if pnl < 0 else 0.0
                print(
                    f"      risk≈{initial_risk_eur:.2f} ({rp_sanitized*100:.1f}% of cap_at_entry={trd['cap_entry']:.2f}), "
                    f"stop_dist_mid={initial_stop_dist:.4f}, eff_stop_dist≈{eff_stop_dist:.4f}, max_loss_if_stop≈{eff_stop_dist*trd['qty']:.2f} ({rp_sanitized*100:.1f}%), "
                    f"realized_loss%={realized_loss_frac*100:.2f}%"
                )
            except Exception:
                pass

        # Precompute for avg20 volume exits
        try:
            _vol_ser = df["volume"].astype(float)
            _vol_avg20 = (
                _vol_ser.rolling(window=20, min_periods=1).mean().shift(1).values
            )
        except Exception:
            _vol_avg20 = None

        j = i
        while j < n:
            sigj = int(entries.iloc[j])
            # Try to open new position if signal and below concurrency cap
            if sigj != 0 and len(open_trades) < int(max_concurrent):
                if weekend_guard:
                    try:
                        entry_weekday = int(pd.Timestamp(idx[j]).weekday())
                    except Exception:
                        entry_weekday = None
                    if entry_weekday is not None:
                        future_bars = max(0, 4 - entry_weekday)
                        try:
                            max_hold_int = int(max_hold_days)
                        except Exception:
                            max_hold_int = 0
                        if max_hold_int < 0:
                            max_hold_int = 0
                        if future_bars == 0 or max_hold_int > future_bars:
                            j += 1
                            continue
                direction = sigj
                lvl = None
                if entry_on_touch and entry_levels is not None:
                    try:
                        lvl = float(entry_levels.iloc[j])
                    except Exception:
                        lvl = None
                (
                    allow_entry,
                    entry_px,
                    entry_fill,
                    entry_ts,
                    entry_intra,
                    stop_px0,
                    gslo_min_abs,
                ) = _resolve_touch_entry(j, direction, lvl)
                # Fills and effective stop distance
                stop_fill_side = (
                    _stop_fill(stop_px0, direction) if allow_entry else None
                )
                eff_stop_dist = (
                    (entry_fill - stop_fill_side)
                    if (allow_entry and direction > 0)
                    else ((stop_fill_side - entry_fill) if allow_entry else None)
                )
                if (
                    (not allow_entry)
                    or (eff_stop_dist is None)
                    or (eff_stop_dist <= 0)
                    or (not math.isfinite(eff_stop_dist))
                ):
                    pass
                else:
                    risk_eur = rp_sanitized * cap
                    qty = risk_eur / eff_stop_dist
                    if qty > 0 and math.isfinite(qty):
                        try:
                            c_i = float(close[j])
                            o_i = float(df["open"].iloc[j])
                            entry_color_dir = (
                                1 if (c_i > o_i) else (-1 if (c_i < o_i) else 0)
                            )
                        except Exception:
                            entry_color_dir = 0
                        tr = dict(
                            dir=direction,
                            entry_i=j,
                            # Unlike the holding timer, actual opening time is
                            # not reset by a later blocked signal.
                            opened_i=j,
                            entry_px=entry_px,
                            entry_fill=float(entry_fill),
                            entry_ts=entry_ts,
                            entry_vol=float(vol[j]),
                            qty=float(qty),
                            stop_px=float(stop_px0),
                            stop_anchor_idx=(
                                int(j) if trailing_update_anchor_body else None
                            ),
                            trail_body_break_idx=(
                                int(j)
                                if trailing_update_requires_full_body_and_entry_color
                                else None
                            ),
                            cap_entry=float(cap),
                            entry_color_dir=int(entry_color_dir),
                            risk_eur=float(risk_eur),
                            eff_stop_dist=float(eff_stop_dist),
                            initial_stop_dist=float(
                                entry_fill - stop_fill_side
                                if direction > 0
                                else stop_fill_side - entry_fill
                            ),
                            gslo_min_stop_abs=(
                                float(gslo_min_abs)
                                if gslo_min_abs is not None
                                else None
                            ),
                            gslo_rate=float(gslo_premium_rate),
                        )
                        open_trades.append(tr)
            elif sigj != 0 and reset_blocked and open_trades:
                # reset existing trade metadata when a same-direction signal appears but capacity is full
                applied_reset = False
                for tr in open_trades:
                    if tr.get("dir") == sigj:
                        applied_reset = True
                        blocked_resets += 1
                        tr["entry_i"] = j
                        try:
                            tr["entry_px"] = float(close[j])
                        except Exception:
                            tr["entry_px"] = float(tr.get("entry_px", close[j]))
                        try:
                            tr["entry_vol"] = float(vol[j])
                        except Exception:
                            pass
                        if trailing_update_anchor_body:
                            tr["stop_anchor_idx"] = int(j)
                        try:
                            o_j = float(df["open"].iloc[j])
                            c_j = float(close[j])
                            tr["entry_color_dir"] = (
                                1 if (c_j > o_j) else (-1 if (c_j < o_j) else 0)
                            )
                        except Exception:
                            tr["entry_color_dir"] = tr.get("entry_color_dir", 0)
                        if trailing_update_requires_full_body_and_entry_color:
                            tr["trail_body_break_idx"] = int(j)
                        break
            # Stops known before this bar are shared by daily and hourly checks.
            for tr in open_trades:
                (
                    tr["stop_px"],
                    tr["stop_anchor_idx"],
                    tr["trail_body_break_idx"],
                ) = _trailing_stop_before_bar(
                    j,
                    entry_i=tr["entry_i"],
                    direction=tr["dir"],
                    stop_px=tr["stop_px"],
                    entry_fill=tr["entry_fill"],
                    entry_color_dir=tr["entry_color_dir"],
                    stop_anchor_idx=tr["stop_anchor_idx"],
                    last_body_break_idx=tr["trail_body_break_idx"],
                    gslo_min_abs=tr["gslo_min_stop_abs"],
                )

            # Exit checks for all open trades
            for ti, tr in enumerate(list(open_trades)):
                direction = tr["dir"]
                exit_px = None
                exit_fill = None
                stopped = False
                # STOP first
                # A close-filled daily entry did not exist during this bar's
                # earlier extremes. Intraday entries have a timestamp cutoff.
                stop_check_due = j > tr["opened_i"] or tr.get("entry_ts") is not None
                if use_intraday and stop_check_due:
                    intra_payload = _intraday_runtime_for_day(j)
                    intra = None if intra_payload is not None else _intraday_for_day(j)
                    entry_ts = None
                    try:
                        if tr.get("entry_ts") is not None:
                            entry_ts = pd.Timestamp(tr.get("entry_ts"))
                    except Exception:
                        entry_ts = None
                    if intra_payload is not None:
                        if _intraday_stop_hit_payload(
                            intra_payload, direction, float(tr["stop_px"]), entry_ts
                        ):
                            exit_px = float(tr["stop_px"])
                            exit_fill = _stop_fill(exit_px, direction)
                            stopped = True
                    elif intra is not None and not intra.empty:
                        if _intraday_stop_hit(
                            intra, direction, float(tr["stop_px"]), entry_ts
                        ):
                            exit_px = float(tr["stop_px"])
                            exit_fill = _stop_fill(exit_px, direction)
                            stopped = True
                    else:
                        if direction > 0:
                            if float(low_bid[j]) <= float(tr["stop_px"]):
                                exit_px = float(tr["stop_px"])
                                exit_fill = _stop_fill(exit_px, direction)
                                stopped = True
                        else:
                            if float(high_ask[j]) >= float(tr["stop_px"]):
                                exit_px = float(tr["stop_px"])
                                exit_fill = _stop_fill(exit_px, direction)
                                stopped = True
                elif stop_check_due:
                    if direction > 0:
                        if float(low_bid[j]) <= float(tr["stop_px"]):
                            exit_px = float(tr["stop_px"])
                            exit_fill = _stop_fill(exit_px, direction)
                            stopped = True
                    else:
                        if float(high_ask[j]) >= float(tr["stop_px"]):
                            exit_px = float(tr["stop_px"])
                            exit_fill = _stop_fill(exit_px, direction)
                            stopped = True

                # Volume/time exits if enabled and not already exited
                if exit_px is None:
                    mtm_px = _mark_px_at(j, direction)
                    pnl_pos = ((mtm_px - tr["entry_fill"]) * direction) > 0
                    _vem = (vol_exit_mode or "entry").strip().lower()
                    cond_vol = False
                    if _vem == "avg20":
                        base = None
                        try:
                            if _vol_avg20 is not None:
                                base = float(_vol_avg20[j])
                        except Exception:
                            base = None
                        if base is not None and math.isfinite(base) and base > 0:
                            cond_vol = float(vol[j]) >= base * float(vol_exit_factor)
                    elif _vem == "entry":
                        cond_vol = (
                            float(vol[j])
                            >= float(tr["entry_vol"]) * float(vol_exit_factor)
                        ) and (j >= tr["entry_i"] + 1)
                    else:
                        cond_vol = False
                    if cond_vol and (pnl_pos or not require_positive_for_exits):
                        color_gate = bool(
                            force_exit_same_color_all or require_exit_same_color
                        )
                        if color_gate:
                            if _exit_color_ok(j, direction):
                                exit_px = _mark_px_at(j, direction)
                                exit_fill = _close_fill_at(j, direction)
                        else:
                            exit_px = _mark_px_at(j, direction)
                            exit_fill = _close_fill_at(j, direction)

                if (
                    exit_px is None
                    and int(max_hold_days)
                    and (j >= tr["entry_i"] + int(max_hold_days))
                ):
                    mtm_px = _mark_px_at(j, direction)
                    pnl_pos = ((mtm_px - tr["entry_fill"]) * direction) > 0
                    if pnl_pos or not require_positive_for_exits:
                        if use_end_leg:
                            intra_end = _end_leg_intraday_for_day(j)
                            entry_cutoff = None
                            if int(j) == int(tr.get("entry_i", -1)):
                                try:
                                    if tr.get("entry_ts") is not None:
                                        entry_cutoff = pd.Timestamp(tr.get("entry_ts"))
                                except Exception:
                                    entry_cutoff = None
                            hit, end_px, end_fill = _intraday_end_leg_exit(
                                intra_end,
                                direction,
                                entry_cutoff,
                                end_leg_mode,
                            )
                            if hit and end_px is not None and end_fill is not None:
                                exit_px = float(end_px)
                                exit_fill = float(end_fill)
                        # Early-only behavior: if no intraday end-leg trigger, still
                        # perform the normal max-hold close on this same day.
                        if exit_px is None:
                            if (not force_exit_same_color_all) or _exit_color_ok(
                                j, direction
                            ):
                                exit_px = _mark_px_at(j, direction)
                                exit_fill = _close_fill_at(j, direction)

                if exit_px is not None and exit_fill is not None:
                    pnl_per_unit = (
                        float(exit_fill) - float(tr["entry_fill"])
                    ) * direction
                    trade_pnl = pnl_per_unit * float(tr["qty"])
                    premium_cost = 0.0
                    rate = (
                        float(tr.get("gslo_rate", gslo_premium_rate))
                        if stopped
                        else 0.0
                    )
                    if stopped and rate and rate > 0:
                        try:
                            notional = abs(float(tr["entry_fill"]) * float(tr["qty"]))
                        except Exception:
                            notional = 0.0
                        if notional > 0:
                            premium_cost = notional * rate
                            trade_pnl -= premium_cost
                            gslo_premium_total += premium_cost
                            gslo_premium_hits += 1
                    cap += trade_pnl
                    trades += 1
                    if trade_pnl > 0:
                        wins += 1
                    _record_trade_sample(
                        int(tr["entry_i"]),
                        int(j),
                        int(direction),
                        float(trade_pnl),
                        entry_ts_obj=tr.get("entry_ts"),
                    )
                    _dbg_emit(
                        tr,
                        j,
                        float(exit_px),
                        float(exit_fill),
                        float(trade_pnl),
                        stopped,
                        premium=premium_cost,
                    )
                    open_trades.remove(tr)

            j += 1

        # Close any remaining at last close
        last_idx = n - 1
        for tr in list(open_trades):
            exit_px = _mark_px_at(last_idx, tr["dir"])
            exit_fill = _close_fill_at(last_idx, tr["dir"])
            pnl_per_unit = (float(exit_fill) - float(tr["entry_fill"])) * tr["dir"]
            trade_pnl = pnl_per_unit * float(tr["qty"])
            cap += trade_pnl
            trades += 1
            if trade_pnl > 0:
                wins += 1
            _record_trade_sample(
                int(tr["entry_i"]),
                int(last_idx),
                int(tr["dir"]),
                float(trade_pnl),
                entry_ts_obj=tr.get("entry_ts"),
            )
            if debug:
                print(
                    f"[DBG] Trade {trades}: {('LONG' if tr['dir']>0 else 'SHORT')} {idx[tr['entry_i']].date()} -> {idx[last_idx].date()} | "
                    f"entry_mid={tr['entry_px']:.4f}, exit_mid={exit_px:.4f}, qty={tr['qty']:.4f}, entry_fill={tr['entry_fill']:.4f}, exit_fill={exit_fill:.4f}, pnl={trade_pnl:.2f}, cap_end={cap:.2f}"
                )

        # Build stats (reusing below code shape)
        total_return_frac = (cap / float(initial_capital)) - 1.0
        bars = len(df) - i if n >= i else 0
        ann = _annualized_from_total(total_return_frac, bars) * 100.0
        if bars >= 2:
            try:
                c0 = float(df["close"].iloc[i])
            except Exception:
                c0 = float(df["close"].iloc[0])
            bh = (float(df["close"].iloc[-1]) / c0 - 1.0) * 100.0
        else:
            bh = 0.0
        stats: Dict[str, Any] = {
            "name": STRATEGY_NAME,
            "trades": trades,
            "wins": wins,
            "win_ratio": (wins / trades) if trades > 0 else 0.0,
            "total_return": total_return_frac * 100.0,
            "ann_return": ann,
            "bh_return": bh,
            "end_capital": float(cap),
        }
        # Surface params (reuse existing section)
        stats["risk_pct"] = float(rp_sanitized)
        stats["wma_period"] = int(wma_period)
        stats["vol_exit_factor"] = float(vol_exit_factor)
        stats["vol_exit_mode"] = str(vol_exit_mode)
        stats["max_hold_days"] = int(max_hold_days)
        stats["require_positive_for_exits"] = bool(require_positive_for_exits)
        stats["require_break_pullback_extreme"] = bool(require_break_pullback_extreme)
        stats["enforce_color_swings"] = bool(enforce_color_swings)
        stats["trailing_stop_extreme"] = bool(trailing_stop_extreme)
        stats["trailing_start_delay_bars"] = int(trailing_start_delay_bars)
        stats["exit_on_color_reversal"] = bool(exit_on_color_reversal)
        stats["require_exit_same_color"] = bool(require_exit_same_color)
        stats["spread_bps"] = float(spread_bps_used)
        stats["entry_volume_filter_mode"] = _mode if isinstance(_mode, str) else "none"
        stats["entry_volume_lookback"] = int(entry_volume_lookback)
        stats["entry_volume_multiplier"] = float(entry_volume_multiplier)
        stats["max_atr_pct"] = float(max_atr_pct_val)
        stats["max_wma_dist_bps"] = float(max_wma_dist_bps_val)
        stats["impulse_atr_mult"] = float(impulse_atr_mult_val)
        stats["impulse_tail_frac"] = float(impulse_tail_frac_val)
        stats["impulse_cooldown_bars"] = int(impulse_cooldown_bars_val)
        stats["impulse_blocked_entries"] = int(impulse_blocked)
        stats["max_atr_pct_blocked_entries"] = int(atr_pct_blocked)
        stats["max_wma_dist_blocked_entries"] = int(wma_dist_blocked)
        stats["signal_block_prev_bar_opposite"] = bool(signal_block_prev_bar_opposite)
        stats["signal_block_prev_bar_blocked_entries"] = int(prev_bar_blocked)
        stats["regime_filter_mode"] = str(regime_mode_norm)
        stats["regime_filter_blocked_entries"] = int(regime_filter_blocked)
        if regime_mode_norm == "er":
            stats["regime_er_window"] = int(regime_er_window)
            stats["regime_er_min"] = float(regime_er_min)
        elif regime_mode_norm == "adx":
            stats["adx_period"] = int(adx_period)
            stats["min_adx"] = float(min_adx)
        elif regime_mode_norm == "wma_slope":
            stats["wma_slope_lookback"] = int(wma_slope_lookback)
            stats["min_wma_slope_bps_per_bar"] = float(min_wma_slope_bps_per_bar)
        else:
            stats["stoch_side_mode"] = str(stoch_side_mode)
            stats["stoch_side_upper"] = float(stoch_side_upper)
            stats["stoch_side_lower"] = float(stoch_side_lower)
            stats["stoch_side_allow_unknown"] = bool(stoch_side_allow_unknown)
            stats["stoch_side_direction_mode"] = str(stoch_side_direction_mode)
            stats["stoch_side_calc_style"] = str(stoch_side_calc_style)
        stats["htf_filter_mode"] = str(htf_mode_norm)
        stats["htf_trend_wma_period"] = int(htf_period) if htf_period > 1 else 0
        stats["htf_filter_period"] = int(htf_period) if htf_period > 1 else 0
        stats["htf_trend_blocked_entries"] = int(htf_trend_blocked)
        stats["entry_requires_small_body"] = bool(entry_requires_small_body)
        stats["entry_requires_wick_bias"] = bool(entry_requires_wick_bias)
        stats["entry_small_body_lookback"] = int(entry_small_body_lookback)
        stats["entry_small_body_frac_of_avg_range"] = float(
            entry_small_body_frac_of_avg_range
        )
        stats["entry_min_pullback_retrace_pct"] = float(entry_min_pullback_retrace_pct)
        stats["entry_on_touch"] = bool(entry_on_touch)
        stats["entry_next_day_hourly"] = bool(next_day_hourly)
        stats["end_leg_exit_on_max_hold_day"] = bool(end_leg_exit_on_max_hold_day)
        stats["end_leg_exit_mode"] = str(end_leg_mode)
        stats["end_leg_exit_active"] = bool(use_end_leg)
        stats["gslo_premium_paid"] = float(gslo_premium_total)
        stats["gslo_premium_trades"] = int(gslo_premium_hits)
        stats["trade_entry_times"] = list(trade_entry_times)
        stats["trade_exit_times"] = list(trade_exit_times)
        stats["trade_pnls"] = [float(v) for v in trade_pnls]
        stats["trade_return_pcts"] = [float(v) for v in trade_return_pcts]
        stats["trade_r_multiples"] = [float(v) for v in trade_r_multiples]
        stats["trade_sides"] = list(trade_sides)
        if gslo_min_stop_pct_val is not None:
            stats["gslo_min_stop_pct"] = float(gslo_min_stop_pct_val)
        # Trade execution and pending-signal surfacing are independent in this mode.
        stats["signal_on_last_bar"] = False
        _surface_pending_daily_signal(stats)
        return stats

    while i < n:
        sig = int(entries.iloc[i])
        if sig == 0:
            if collect_equity_metrics and equity_curve is not None:
                equity_curve[i] = float(cap)
            i += 1
            continue

        direction = sig  # +1 long, -1 short
        lvl = None
        if entry_on_touch and entry_levels is not None:
            try:
                lvl = float(entry_levels.iloc[i])
            except Exception:
                lvl = None
        (
            allow_entry,
            entry_px,
            entry_fill,
            entry_ts,
            entry_intra,
            stop_px,
            gslo_min_abs,
        ) = _resolve_touch_entry(i, direction, lvl)
        if not allow_entry:
            i += 1
            continue
        entry_vol = float(vol[i])
        if weekend_guard:
            try:
                entry_weekday = int(pd.Timestamp(idx[i]).weekday())
            except Exception:
                entry_weekday = None
            if entry_weekday is not None:
                future_bars = max(0, 4 - entry_weekday)
                try:
                    max_hold_int = int(max_hold_days)
                except Exception:
                    max_hold_int = 0
                if max_hold_int < 0:
                    max_hold_int = 0
                if future_bars == 0 or max_hold_int > future_bars:
                    i += 1
                    continue

        # Record entry candle color for optional trailing-update gating
        try:
            c_i = float(close[i])
            o_i = float(open_[i])
            entry_color_dir = 1 if (c_i > o_i) else (-1 if (c_i < o_i) else 0)
        except Exception:
            entry_color_dir = 0

        cap_entry = cap  # capture equity at entry for debug/reporting
        stop_px = float(stop_px) if stop_px is not None else None
        if stop_px is None or not math.isfinite(stop_px):
            i += 1
            continue
        stop_dist = (entry_fill - stop_px) if direction > 0 else (stop_px - entry_fill)
        # Track which candle's body the current stop is anchored to (for optional gating)
        stop_anchor_idx = i if trailing_update_anchor_body else None
        last_body_break_idx = (
            i if trailing_update_requires_full_body_and_entry_color else None
        )

        # Record most recent entry info for UI
        last_sig_i = i
        last_sig_side = "LONG" if direction > 0 else "SHORT"
        last_sig_entry = entry_fill
        last_sig_stop = stop_px

        # Entry fill and effective stop distance including spread
        stop_fill = _stop_fill(stop_px, direction)
        eff_stop_dist = (
            (entry_fill - stop_fill) if direction > 0 else (stop_fill - entry_fill)
        )

        # Guard against zero/negative stop distance
        if (
            (eff_stop_dist is None)
            or (eff_stop_dist <= 0)
            or (not math.isfinite(eff_stop_dist))
        ):
            if debug:
                print(
                    f"[DBG] Skip entry at {idx[i]} due to non-positive stop distance."
                )
            i += 1
            continue

        # Position sizing: risk a fraction of current capital
        # Use sanitized risk fraction
        risk_eur = rp_sanitized * cap
        # CFD-friendly fractional sizing (no flooring) using effective stop distance
        qty = risk_eur / eff_stop_dist
        if qty <= 0 or not math.isfinite(qty):
            if debug:
                print(f"[DBG] Skip entry at {idx[i]} due to zero qty (risk too small).")
            i += 1
            continue

        # Mark entry day equity
        if collect_equity_metrics and equity_curve is not None:
            equity_curve[i] = float(cap)
            if in_mkt is not None:
                in_mkt[i] = True

        # Advance through holding window: scan forward bar-by-bar.
        # Exit rules:
        #   - Stop (intraday) can trigger on any later bar (negative exit allowed)
        #   - Volume exit if vol[j] >= entry_vol * vol_exit_factor (j >= i+1)
        #       and optionally require PnL > 0 (require_positive_for_exits)
        #   - Max-hold exit at j >= i + max_hold_days
        #       and optionally require PnL > 0 (require_positive_for_exits)
        #   - Otherwise keep holding and check next day again
        exit_px = None
        exit_fill = None
        exit_j = None
        pending_vol_exit_since = None
        trade_stopped = False
        if use_intraday and entry_ts is not None:
            intra_payload = _intraday_runtime_for_day(i)
            intra = None if intra_payload is not None else _intraday_for_day(i)
            if intra_payload is not None:
                if _intraday_stop_hit_payload(
                    intra_payload, direction, float(stop_px), entry_ts
                ):
                    exit_px = float(stop_px)
                    exit_fill = _stop_fill(exit_px, direction)
                    exit_j = int(i)
                    trade_stopped = True
            elif intra is not None and not intra.empty:
                if _intraday_stop_hit(intra, direction, float(stop_px), entry_ts):
                    exit_px = float(stop_px)
                    exit_fill = _stop_fill(exit_px, direction)
                    exit_j = int(i)
                    trade_stopped = True
        j = i + 1
        while (exit_px is None) and (j < n):
            stop_px, stop_anchor_idx, last_body_break_idx = _trailing_stop_before_bar(
                j,
                entry_i=i,
                direction=direction,
                stop_px=stop_px,
                entry_fill=entry_fill,
                entry_color_dir=entry_color_dir,
                stop_anchor_idx=stop_anchor_idx,
                last_body_break_idx=last_body_break_idx,
                gslo_min_abs=gslo_min_abs,
            )
            # Stop check (intraday when available, else daily)
            stopped = False
            if use_intraday:
                intra_payload = _intraday_runtime_for_day(j)
                intra = None if intra_payload is not None else _intraday_for_day(j)
                if intra_payload is not None:
                    if _intraday_stop_hit_payload(
                        intra_payload, direction, float(stop_px), None
                    ):
                        exit_px = stop_px
                        exit_fill = _stop_fill(exit_px, direction)
                        stopped = True
                        trade_stopped = True
                elif intra is not None and not intra.empty:
                    if _intraday_stop_hit(intra, direction, float(stop_px), None):
                        exit_px = stop_px
                        exit_fill = _stop_fill(exit_px, direction)
                        stopped = True
                        trade_stopped = True
                else:
                    if direction > 0:
                        # long: stop if lowBid <= stop
                        if low_bid[j] <= stop_px:
                            exit_px = stop_px
                            exit_fill = _stop_fill(exit_px, direction)
                            stopped = True
                            trade_stopped = True
                    else:
                        # short: stop if highAsk >= stop
                        if high_ask[j] >= stop_px:
                            exit_px = stop_px
                            exit_fill = _stop_fill(exit_px, direction)
                            stopped = True
                            trade_stopped = True
            else:
                if direction > 0:
                    # long: stop if lowBid <= stop
                    if low_bid[j] <= stop_px:
                        exit_px = stop_px
                        exit_fill = _stop_fill(exit_px, direction)
                        stopped = True
                        trade_stopped = True
                else:
                    # short: stop if highAsk >= stop
                    if high_ask[j] >= stop_px:
                        exit_px = stop_px
                        exit_fill = _stop_fill(exit_px, direction)
                        stopped = True
                        trade_stopped = True

            # Equity mark-to-market for days before exit
            if (
                collect_equity_metrics
                and equity_curve is not None
                and not stopped
                and exit_px is None
            ):
                # mark-to-market using close[j]
                mtm_px = _mark_px_at(j, direction)
                mtm = (float(mtm_px) - float(entry_fill)) * float(direction)
                eq_j = float(cap) + float(mtm) * float(qty)
                equity_curve[j] = eq_j
                if in_mkt is not None:
                    in_mkt[j] = True

            # Non-stop exits
            if exit_px is None:
                mtm_px = _mark_px_at(j, direction)
                pnl_pos = ((float(mtm_px) - entry_fill) * direction) > 0
                # Candle-color exit: opposite-color bar closes -> exit at close[j]
                # Respect require_positive_for_exits when enabled: only allow
                # color-reversal exits if PnL is positive (volume/max-hold already
                # apply the same gate).
                if (
                    exit_on_color_reversal
                    and (not force_exit_same_color_all)
                    and exit_px is None
                    and (pnl_pos or not require_positive_for_exits)
                ):
                    try:
                        o_j = float(df["open"].iloc[j])
                        c_j = float(close[j])
                    except Exception:
                        o_j = None
                        c_j = None
                    if o_j is not None and c_j is not None:
                        if direction > 0:
                            # long: exit on red candle
                            if c_j < o_j:
                                exit_px = _mark_px_at(j, direction)
                                exit_fill = _close_fill_at(j, direction)
                        else:
                            # short: exit on green candle
                            if c_j > o_j:
                                exit_px = _mark_px_at(j, direction)
                                exit_fill = _close_fill_at(j, direction)
                # Volume exit with optional delay (only if j >= i+1)
                if j >= i + 1:
                    try:
                        v_factor = float(vol_exit_factor)
                        if not math.isfinite(v_factor) or v_factor <= 0:
                            v_factor = 1.0
                    except Exception:
                        v_factor = 1.0
                    _vem = (vol_exit_mode or "entry").strip().lower()
                    cond_vol = False
                    # delayed exit pending handling
                    try:
                        dly = int(vol_exit_delay_days)
                    except Exception:
                        dly = 0
                    if (pending_vol_exit_since is not None) and (
                        dly and (j >= int(pending_vol_exit_since) + max(1, dly))
                    ):
                        if (
                            pnl_pos or not require_positive_for_exits
                        ) and exit_px is None:
                            color_gate = bool(
                                force_exit_same_color_all or require_exit_same_color
                            )
                            if (not color_gate) or _exit_color_ok(j, direction):
                                exit_px = _mark_px_at(j, direction)
                                exit_fill = _close_fill_at(j, direction)
                    if exit_px is None:
                        if _vem == "none":
                            cond_vol = False
                        elif _vem == "avg20":
                            base = None
                            try:
                                if _vol_avg20 is not None:
                                    base = float(_vol_avg20[j])
                            except Exception:
                                base = None
                            if base is not None and math.isfinite(base) and base > 0:
                                cond_vol = float(vol[j]) >= base * v_factor
                        else:
                            cond_vol = float(vol[j]) >= (float(entry_vol) * v_factor)
                    if (
                        exit_px is None
                        and cond_vol
                        and (pnl_pos or not require_positive_for_exits)
                    ):
                        if dly and dly > 0:
                            pending_vol_exit_since = int(j)
                        else:
                            color_gate = bool(
                                force_exit_same_color_all or require_exit_same_color
                            )
                            if color_gate:
                                if _exit_color_ok(j, direction):
                                    exit_px = _mark_px_at(j, direction)
                                    exit_fill = _close_fill_at(j, direction)
                            else:
                                exit_px = _mark_px_at(j, direction)
                                exit_fill = _close_fill_at(j, direction)
                # Max hold
                if exit_px is None and j >= i + int(max_hold_days):
                    if pnl_pos or not require_positive_for_exits:
                        if use_end_leg:
                            intra_end = _end_leg_intraday_for_day(j)
                            entry_cutoff = None
                            if j == i and entry_ts is not None:
                                try:
                                    entry_cutoff = pd.Timestamp(entry_ts)
                                except Exception:
                                    entry_cutoff = None
                            hit, end_px, end_fill = _intraday_end_leg_exit(
                                intra_end,
                                direction,
                                entry_cutoff,
                                end_leg_mode,
                            )
                            if hit and end_px is not None and end_fill is not None:
                                exit_px = float(end_px)
                                exit_fill = float(end_fill)
                        # Early-only behavior: if no intraday end-leg trigger, still
                        # perform the normal max-hold close on this same day.
                        if exit_px is None:
                            if (not force_exit_same_color_all) or _exit_color_ok(
                                j, direction
                            ):
                                exit_px = _mark_px_at(j, direction)
                                exit_fill = _close_fill_at(j, direction)

            if exit_px is not None:
                exit_j = j
                break

            j += 1

        # If we never got an exit (e.g., not enough forward bars), exit on last available bar
        if exit_px is None:
            exit_j = n - 1
            exit_px = _mark_px_at(exit_j, direction)
            exit_fill = _close_fill_at(exit_j, direction)

        # PnL
        pnl_per_unit = (float(exit_fill) - float(entry_fill)) * direction
        trade_pnl = pnl_per_unit * qty
        premium_cost = 0.0
        if trade_stopped and gslo_premium_rate > 0:
            try:
                notional = abs(float(entry_fill) * float(qty))
            except Exception:
                notional = 0.0
            if notional > 0:
                premium_cost = notional * gslo_premium_rate
                trade_pnl -= premium_cost
                gslo_premium_total += premium_cost
                gslo_premium_hits += 1
        cap += trade_pnl
        trades += 1
        if trade_pnl > 0:
            wins += 1
        _record_trade_sample(
            int(i),
            int(exit_j),
            int(direction),
            float(trade_pnl),
            entry_ts_obj=entry_ts,
            trade_return_pct=(
                ((float(trade_pnl) / float(cap_entry)) * 100.0)
                if float(cap_entry) > 0.0
                else 0.0
            ),
            trade_r_multiple=(
                (float(trade_pnl) / float(risk_eur)) if float(risk_eur) > 0.0 else 0.0
            ),
        )

        if collect_equity_metrics and equity_curve is not None:
            # Equity at exit day equals realized cap
            equity_curve[exit_j] = float(cap)
            if in_mkt is not None:
                in_mkt[exit_j] = False

        if debug:
            # Compute and display additional risk diagnostics to verify capped losses
            initial_risk_eur = float(risk_eur)
            initial_stop_dist = float(stop_dist)
            # realized loss fraction relative to capital at entry (for losing trades)
            realized_loss_frac = (-trade_pnl / cap_entry) if trade_pnl < 0 else 0.0
            premium_info = (
                f", premium={premium_cost:.2f}"
                if premium_cost and abs(premium_cost) > 1e-12
                else ""
            )
            entry_ts_info = ""
            try:
                if entry_ts is not None:
                    entry_ts_info = f", entry_ts={pd.Timestamp(entry_ts).isoformat()}"
            except Exception:
                entry_ts_info = ""
            print(
                f"[DBG] Trade {trades}: {('LONG' if direction>0 else 'SHORT')}"
                f" {idx[i].date()} -> {idx[exit_j].date()} | "
                f"entry_mid={entry_px:.4f}, exit_mid={exit_px:.4f}, qty={qty:.4f}, "
                f"entry_fill={entry_fill:.4f}{entry_ts_info}, exit_fill={exit_fill:.4f}, pnl={trade_pnl:.2f}"
                f"{premium_info}, cap_end={cap:.2f}"
                f"{' (STOP)' if ((direction>0 and low[exit_j] <= stop_px) or (direction<0 and high[exit_j] >= stop_px)) else ''}\n"
                f"      risk≈{initial_risk_eur:.2f} ({rp_sanitized*100:.1f}% of cap_at_entry={cap_entry:.2f}), "
                f"stop_dist_mid={initial_stop_dist:.4f}, eff_stop_dist≈{eff_stop_dist:.4f}, max_loss_if_stop≈{eff_stop_dist*qty:.2f} ({rp_sanitized*100:.1f}%), "
                f"realized_loss%={realized_loss_frac*100:.2f}%"
            )

        # Move index to first bar AFTER exit to prevent overlapping positions
        i = max(i + 1, exit_j + 1)

    # Compute stats
    total_return_frac = (cap / float(initial_capital)) - 1.0
    # Bars count for annualization should reflect only the trading slice
    bars = len(df) - i if n >= i else 0
    ann = _annualized_from_total(total_return_frac, bars) * 100.0

    # Buy & hold on the tested slice (close to close)
    if bars >= 2:
        try:
            c0 = float(df["close"].iloc[i])
        except Exception:
            c0 = float(df["close"].iloc[0])
        bh = (float(df["close"].iloc[-1]) / c0 - 1.0) * 100.0
    else:
        bh = 0.0

    stats: Dict[str, Any] = {
        "name": STRATEGY_NAME,
        "trades": trades,
        "wins": wins,
        "win_ratio": (wins / trades) if trades > 0 else 0.0,
        "total_return": total_return_frac * 100.0,
        "ann_return": ann,
        "bh_return": bh,
        "end_capital": float(cap),
    }
    # Surface the risk fraction used for this run
    stats["risk_pct"] = float(rp_sanitized)
    # Surface parameters used
    stats["wma_period"] = int(wma_period)
    stats["vol_exit_factor"] = float(vol_exit_factor)
    stats["vol_exit_mode"] = str(vol_exit_mode)
    stats["max_hold_days"] = int(max_hold_days)
    stats["require_positive_for_exits"] = bool(require_positive_for_exits)
    stats["require_break_pullback_extreme"] = bool(require_break_pullback_extreme)
    stats["enforce_color_swings"] = bool(enforce_color_swings)
    stats["trailing_stop_extreme"] = bool(trailing_stop_extreme)
    stats["trailing_start_delay_bars"] = int(trailing_start_delay_bars)
    stats["exit_on_color_reversal"] = bool(exit_on_color_reversal)
    stats["require_exit_same_color"] = bool(require_exit_same_color)
    stats["spread_bps"] = float(spread_bps_used)
    stats["entry_volume_filter_mode"] = _mode if isinstance(_mode, str) else "none"
    stats["entry_volume_lookback"] = int(entry_volume_lookback)
    stats["entry_volume_multiplier"] = float(entry_volume_multiplier)
    stats["max_atr_pct"] = float(max_atr_pct_val)
    stats["max_wma_dist_bps"] = float(max_wma_dist_bps_val)
    stats["impulse_atr_mult"] = float(impulse_atr_mult_val)
    stats["impulse_tail_frac"] = float(impulse_tail_frac_val)
    stats["impulse_cooldown_bars"] = int(impulse_cooldown_bars_val)
    stats["impulse_blocked_entries"] = int(impulse_blocked)
    stats["max_atr_pct_blocked_entries"] = int(atr_pct_blocked)
    stats["max_wma_dist_blocked_entries"] = int(wma_dist_blocked)
    stats["signal_block_prev_bar_opposite"] = bool(signal_block_prev_bar_opposite)
    stats["signal_block_prev_bar_blocked_entries"] = int(prev_bar_blocked)
    stats["regime_filter_mode"] = str(regime_mode_norm)
    stats["regime_filter_blocked_entries"] = int(regime_filter_blocked)
    if regime_mode_norm == "er":
        stats["regime_er_window"] = int(regime_er_window)
        stats["regime_er_min"] = float(regime_er_min)
    elif regime_mode_norm == "adx":
        stats["adx_period"] = int(adx_period)
        stats["min_adx"] = float(min_adx)
    elif regime_mode_norm == "wma_slope":
        stats["wma_slope_lookback"] = int(wma_slope_lookback)
        stats["min_wma_slope_bps_per_bar"] = float(min_wma_slope_bps_per_bar)
    else:
        stats["stoch_side_mode"] = str(stoch_side_mode)
        stats["stoch_side_upper"] = float(stoch_side_upper)
        stats["stoch_side_lower"] = float(stoch_side_lower)
        stats["stoch_side_allow_unknown"] = bool(stoch_side_allow_unknown)
        stats["stoch_side_direction_mode"] = str(stoch_side_direction_mode)
        stats["stoch_side_calc_style"] = str(stoch_side_calc_style)
    stats["htf_filter_mode"] = str(htf_mode_norm)
    stats["htf_trend_wma_period"] = int(htf_period) if htf_period > 1 else 0
    stats["htf_filter_period"] = int(htf_period) if htf_period > 1 else 0
    stats["htf_trend_blocked_entries"] = int(htf_trend_blocked)
    stats["entry_requires_small_body"] = bool(entry_requires_small_body)
    stats["entry_requires_wick_bias"] = bool(entry_requires_wick_bias)
    stats["entry_small_body_lookback"] = int(entry_small_body_lookback)
    stats["entry_small_body_frac_of_avg_range"] = float(
        entry_small_body_frac_of_avg_range
    )
    stats["entry_min_pullback_retrace_pct"] = float(entry_min_pullback_retrace_pct)
    stats["entry_on_touch"] = bool(entry_on_touch)
    stats["entry_next_day_hourly"] = bool(next_day_hourly)
    stats["entry_touch_confirm_resolution"] = str(touch_confirm_mode)
    stats["end_leg_exit_on_max_hold_day"] = bool(end_leg_exit_on_max_hold_day)
    stats["end_leg_exit_mode"] = str(end_leg_mode)
    stats["end_leg_exit_active"] = bool(use_end_leg)
    if ts in ("long", "short"):
        stats["trade_side"] = ts
    stats["skip_weekends"] = bool(skip_weekends_flag)
    stats["weekend_entry_guard"] = bool(weekend_guard)
    stats["gslo_premium_paid"] = float(gslo_premium_total)
    stats["gslo_premium_trades"] = int(gslo_premium_hits)
    stats["trade_entry_times"] = list(trade_entry_times)
    stats["trade_exit_times"] = list(trade_exit_times)
    stats["trade_pnls"] = [float(v) for v in trade_pnls]
    stats["trade_return_pcts"] = [float(v) for v in trade_return_pcts]
    stats["trade_r_multiples"] = [float(v) for v in trade_r_multiples]
    stats["trade_sides"] = list(trade_sides)
    if blocked_resets:
        stats["blocked_signal_resets"] = int(blocked_resets)
    if gslo_min_stop_pct_val is not None:
        stats["gslo_min_stop_pct"] = float(gslo_min_stop_pct_val)
    # no same-bar trailing; stop ratchets on prior completed bar only

    # Compute optional risk metrics from equity curve
    if collect_equity_metrics and equity_curve is not None:
        # Fill any gaps with last known equity
        last = float(initial_capital)
        for k in range(n):
            if not math.isfinite(equity_curve[k]):
                equity_curve[k] = last
            last = float(equity_curve[k])
        # daily returns
        rets = []
        for k in range(1, n):
            try:
                if equity_curve[k - 1] > 0:
                    rets.append((equity_curve[k] / equity_curve[k - 1]) - 1.0)
                else:
                    rets.append(0.0)
            except Exception:
                rets.append(0.0)
        if rets:
            mu = float(np.mean(rets))
            sd = float(np.std(rets, ddof=1)) if len(rets) > 1 else float(np.std(rets))
            ann_vol = (sd * math.sqrt(252.0)) if sd and math.isfinite(sd) else 0.0
            # downside deviation
            downs = [r for r in rets if r < 0]
            dd = (
                float(np.std(downs, ddof=1))
                if len(downs) > 1
                else (float(np.std(downs)) if downs else 0.0)
            )
            sharpe = ((mu / sd) * math.sqrt(252.0)) if sd and sd > 0 else 0.0
            sortino = ((mu / dd) * math.sqrt(252.0)) if dd and dd > 0 else 0.0
        else:
            ann_vol = 0.0
            sharpe = 0.0
            sortino = 0.0
        # max drawdown
        peak = -1e100
        mdd = 0.0
        for v in equity_curve:
            if v > peak:
                peak = v
            ddv = (v / peak) - 1.0 if peak > 0 else 0.0
            if ddv < mdd:
                mdd = ddv
        tim = float(np.sum(in_mkt)) / float(n) if in_mkt is not None and n > 0 else 0.0
        stats["vol_annualized_pct"] = ann_vol * 100.0
        stats["max_drawdown_pct"] = mdd * 100.0
        stats["sharpe"] = sharpe
        stats["sortino"] = sortino
        stats["time_in_market_frac"] = tim
        stats["in_market_bars"] = int(np.sum(in_mkt)) if in_mkt is not None else 0
        # Expose equity curve and index for downstream research aggregation
        try:
            stats["equity_index"] = [pd.Timestamp(t).isoformat() for t in df.index]
        except Exception:
            stats["equity_index"] = [str(i) for i in range(n)]
        try:
            stats["equity_curve"] = [float(v) for v in equity_curve]
        except Exception:
            stats["equity_curve"] = []

    # Surface the frozen D signal before a D+1 execution bar exists.
    if next_day_hourly:
        _surface_pending_daily_signal(stats)
    # Otherwise surface latest signal details only if it occurred on the last bar.
    elif last_sig_i is not None and last_sig_i == (n - 1):
        stats["signal_on_last_bar"] = True
        stats["side"] = last_sig_side
        stats["entry"] = float(last_sig_entry) if last_sig_entry is not None else None
        stats["stop"] = float(last_sig_stop) if last_sig_stop is not None else None
        if (record_entry_trigger or entry_on_touch) and entry_levels is not None:
            try:
                lvl = float(entry_levels.iloc[last_sig_i])
                if math.isfinite(lvl):
                    stats["entry_trigger"] = lvl
            except Exception:
                pass
        # Optional: include the timestamp of the entry bar
        try:
            stats["entry_time"] = df.index[last_sig_i].isoformat()
        except Exception:
            pass
    else:
        stats["signal_on_last_bar"] = False
    return stats


# -------------- public factory (runner maker) ----------------------------------------


def get_strategy(**defaults) -> callable:
    """
    Factory returning the runnable: runner(df, initial_capital, **kwargs)
    You can override defaults (risk, etc.) by passing kwargs to get_strategy(...).
    """

    # Currently no tunables exposed; you could add, e.g., risk_pct, max_hold, etc.
    def _runner(
        df: pd.DataFrame,
        initial_capital: float,
        name: Optional[str] = None,
        debug: bool = False,
        **kwargs,
    ) -> Dict[str, Any]:
        if not isinstance(df, pd.DataFrame) or df.empty:
            raise ValueError("Empty DataFrame for strategy.")

        # Normalize structure (index, columns)
        x = _ensure_ohlcv(df)
        x = _ensure_datetime_index(x)

        # Allow override via kwargs; default to module constants
        risk_pct = (
            float(kwargs.get("risk_pct", DEFAULT_RISK_PCT))
            if "risk_pct" in kwargs
            else DEFAULT_RISK_PCT
        )
        wma_period = (
            int(kwargs.get("wma_period", DEFAULT_WMA_PERIOD))
            if "wma_period" in kwargs
            else DEFAULT_WMA_PERIOD
        )
        min_first_swing = (
            int(kwargs.get("min_first_swing", 2)) if "min_first_swing" in kwargs else 2
        )
        vol_exit_factor = (
            float(kwargs.get("vol_exit_factor", 1.0))
            if "vol_exit_factor" in kwargs
            else 1.0
        )
        vol_exit_mode = (
            str(kwargs.get("vol_exit_mode", "entry"))
            if "vol_exit_mode" in kwargs
            else "entry"
        )
        vol_exit_delay_days = (
            int(kwargs.get("vol_exit_delay_days", 0))
            if "vol_exit_delay_days" in kwargs
            else 0
        )
        max_hold_days = (
            int(kwargs.get("max_hold_days", 3)) if "max_hold_days" in kwargs else 3
        )
        require_positive_for_exits = (
            bool(kwargs.get("require_positive_for_exits", True))
            if "require_positive_for_exits" in kwargs
            else True
        )
        require_break_pullback_extreme = (
            bool(kwargs.get("require_break_pullback_extreme", False))
            if "require_break_pullback_extreme" in kwargs
            else False
        )
        enforce_color_swings = (
            bool(kwargs.get("enforce_color_swings", False))
            if "enforce_color_swings" in kwargs
            else False
        )
        entry_requires_small_body = (
            bool(kwargs.get("entry_requires_small_body", False))
            if "entry_requires_small_body" in kwargs
            else False
        )
        entry_requires_wick_bias = (
            bool(kwargs.get("entry_requires_wick_bias", False))
            if "entry_requires_wick_bias" in kwargs
            else False
        )
        entry_small_body_lookback = (
            int(kwargs.get("entry_small_body_lookback", 20))
            if "entry_small_body_lookback" in kwargs
            else 20
        )
        entry_small_body_frac_of_avg_range = (
            float(kwargs.get("entry_small_body_frac_of_avg_range", 0.35))
            if "entry_small_body_frac_of_avg_range" in kwargs
            else 0.35
        )
        entry_min_pullback_retrace_pct = (
            float(kwargs.get("entry_min_pullback_retrace_pct", 0.0))
            if "entry_min_pullback_retrace_pct" in kwargs
            else 0.0
        )
        trailing_stop_extreme = (
            bool(kwargs.get("trailing_stop_extreme", False))
            if "trailing_stop_extreme" in kwargs
            else False
        )
        trailing_start_delay_bars = (
            int(kwargs.get("trailing_start_delay_bars", 0))
            if "trailing_start_delay_bars" in kwargs
            else 0
        )
        exit_on_color_reversal = (
            bool(kwargs.get("exit_on_color_reversal", False))
            if "exit_on_color_reversal" in kwargs
            else False
        )
        require_exit_same_color = (
            bool(kwargs.get("require_exit_same_color", False))
            if "require_exit_same_color" in kwargs
            else False
        )
        force_exit_same_color_all = (
            bool(kwargs.get("force_exit_same_color_all", False))
            if "force_exit_same_color_all" in kwargs
            else False
        )
        spread_bps = (
            float(kwargs.get("spread_bps", 0.0)) if "spread_bps" in kwargs else 0.0
        )
        trailing_update_requires_full_body_and_entry_color = (
            bool(
                kwargs.get("trailing_update_requires_full_body_and_entry_color", False)
            )
            if "trailing_update_requires_full_body_and_entry_color" in kwargs
            else False
        )
        trailing_update_anchor_body = (
            bool(kwargs.get("trailing_update_anchor_body", False))
            if "trailing_update_anchor_body" in kwargs
            else False
        )
        if trailing_update_requires_full_body_and_entry_color:
            trailing_update_anchor_body = True
        disable_min_first_swing = (
            bool(kwargs.get("disable_min_first_swing", False))
            if "disable_min_first_swing" in kwargs
            else False
        )
        regime_cfg = apply_vse_filter_defaults(kwargs)
        adx_period = (
            int(regime_cfg.get("adx_period", 14)) if "adx_period" in regime_cfg else 14
        )
        min_adx = (
            float(regime_cfg.get("min_adx", 0.0)) if "min_adx" in regime_cfg else 0.0
        )
        wma_slope_lookback = (
            int(regime_cfg.get("wma_slope_lookback", 0))
            if "wma_slope_lookback" in regime_cfg
            else 0
        )
        min_wma_slope_bps_per_bar = (
            float(regime_cfg.get("min_wma_slope_bps_per_bar", 0.0))
            if "min_wma_slope_bps_per_bar" in regime_cfg
            else 0.0
        )
        regime_filter_mode = str(regime_cfg.get("regime_filter_mode", "er"))
        regime_er_window = (
            int(regime_cfg.get("regime_er_window", 7))
            if "regime_er_window" in regime_cfg
            else 7
        )
        regime_er_min = (
            float(regime_cfg.get("regime_er_min", 0.25))
            if "regime_er_min" in regime_cfg
            else 0.25
        )
        stop_atr_period = (
            int(kwargs.get("stop_atr_period", 14))
            if "stop_atr_period" in kwargs
            else 14
        )
        stop_atr_mult = (
            float(kwargs.get("stop_atr_mult", 0.0))
            if "stop_atr_mult" in kwargs
            else 0.0
        )
        max_atr_pct = (
            float(kwargs.get("max_atr_pct", 0.0)) if "max_atr_pct" in kwargs else 0.0
        )
        max_wma_dist_bps = (
            float(kwargs.get("max_wma_dist_bps", 0.0))
            if "max_wma_dist_bps" in kwargs
            else 0.0
        )
        impulse_atr_mult = (
            float(kwargs.get("impulse_atr_mult", 2.0))
            if "impulse_atr_mult" in kwargs
            else 2.0
        )
        impulse_tail_frac = (
            float(kwargs.get("impulse_tail_frac", 0.2))
            if "impulse_tail_frac" in kwargs
            else 0.2
        )
        impulse_cooldown_bars = (
            int(kwargs.get("impulse_cooldown_bars", 1))
            if "impulse_cooldown_bars" in kwargs
            else 1
        )
        skip_weekends_flag = bool(kwargs.get("skip_weekends", False))
        flat_on_friday_flag = bool(kwargs.get("flat_on_friday", False))
        max_concurrent = (
            int(kwargs.get("max_concurrent", 1)) if "max_concurrent" in kwargs else 1
        )
        reset_blocked_signals = bool(kwargs.get("reset_blocked_signals", False))
        signal_block_prev_bar_opposite = bool(
            kwargs.get("signal_block_prev_bar_opposite", True)
        )
        prev_bar_doji_max_body_frac = kwargs.get("prev_bar_doji_max_body_frac")
        entry_on_touch = bool(kwargs.get("entry_on_touch", False))
        entry_touch_confirm_resolution = str(
            kwargs.get("entry_touch_confirm_resolution", "OFF")
        )
        entry_next_day_hourly = bool(kwargs.get("entry_next_day_hourly", False))
        record_entry_trigger = bool(kwargs.get("record_entry_trigger", False))
        end_leg_exit_on_max_hold_day = bool(
            kwargs.get("end_leg_exit_on_max_hold_day", False)
        )
        end_leg_exit_mode = str(kwargs.get("end_leg_exit_mode", "color"))
        stoch_side_mode = str(regime_cfg.get("stoch_side_mode", "w7"))
        stoch_side_upper = float(regime_cfg.get("stoch_side_upper", 80.0))
        stoch_side_lower = float(regime_cfg.get("stoch_side_lower", 20.0))
        stoch_side_allow_unknown = bool(
            regime_cfg.get("stoch_side_allow_unknown", False)
        )
        stoch_side_direction_mode = str(
            regime_cfg.get("stoch_side_direction_mode", "previous")
        )
        stoch_side_calc_style = str(regime_cfg.get("stoch_side_calc_style", "current"))
        htf_filter_mode = regime_cfg.get("htf_filter_mode")
        htf_trend_wma_period = regime_cfg.get("htf_trend_wma_period")
        trade_side = kwargs.get("trade_side")
        if trade_side is None:
            trade_side = kwargs.get("side_filter")

        stats = _run_trades(
            x,
            float(initial_capital),
            trade_side=trade_side,
            risk_pct=risk_pct,
            wma_period=wma_period,
            min_first_swing=min_first_swing,
            disable_min_first_swing=disable_min_first_swing,
            stop_atr_period=stop_atr_period,
            stop_atr_mult=stop_atr_mult,
            vol_exit_factor=vol_exit_factor,
            vol_exit_mode=vol_exit_mode,
            vol_exit_delay_days=vol_exit_delay_days,
            max_hold_days=max_hold_days,
            require_positive_for_exits=require_positive_for_exits,
            require_break_pullback_extreme=require_break_pullback_extreme,
            enforce_color_swings=enforce_color_swings,
            entry_requires_small_body=entry_requires_small_body,
            entry_requires_wick_bias=entry_requires_wick_bias,
            entry_small_body_lookback=entry_small_body_lookback,
            entry_small_body_frac_of_avg_range=entry_small_body_frac_of_avg_range,
            entry_min_pullback_retrace_pct=entry_min_pullback_retrace_pct,
            adx_period=adx_period,
            min_adx=min_adx,
            wma_slope_lookback=wma_slope_lookback,
            min_wma_slope_bps_per_bar=min_wma_slope_bps_per_bar,
            regime_filter_mode=regime_filter_mode,
            regime_er_window=regime_er_window,
            regime_er_min=regime_er_min,
            trailing_stop_extreme=trailing_stop_extreme,
            trailing_start_delay_bars=trailing_start_delay_bars,
            trailing_update_requires_full_body_and_entry_color=trailing_update_requires_full_body_and_entry_color,
            trailing_update_anchor_body=trailing_update_anchor_body,
            exit_on_color_reversal=exit_on_color_reversal,
            require_exit_same_color=require_exit_same_color,
            force_exit_same_color_all=force_exit_same_color_all,
            collect_equity_metrics=bool(kwargs.get("collect_equity_metrics", False)),
            entry_volume_filter_mode=kwargs.get("entry_volume_filter_mode", "none"),
            entry_volume_lookback=kwargs.get("entry_volume_lookback", 20),
            entry_volume_multiplier=kwargs.get("entry_volume_multiplier", 1.0),
            max_atr_pct=max_atr_pct,
            max_wma_dist_bps=max_wma_dist_bps,
            impulse_atr_mult=impulse_atr_mult,
            impulse_tail_frac=impulse_tail_frac,
            impulse_cooldown_bars=impulse_cooldown_bars,
            spread_bps=spread_bps,
            entries_override=kwargs.get("entries_override"),
            signal_block_prev_bar_opposite=signal_block_prev_bar_opposite,
            prev_bar_doji_max_body_frac=prev_bar_doji_max_body_frac,
            start_date=kwargs.get("start_date"),
            skip_weekends=skip_weekends_flag,
            flat_on_friday=flat_on_friday_flag,
            debug=debug,
            entry_on_touch=entry_on_touch,
            entry_touch_confirm_resolution=entry_touch_confirm_resolution,
            entry_next_day_hourly=entry_next_day_hourly,
            record_entry_trigger=record_entry_trigger,
            intraday_df=kwargs.get("intraday_df"),
            intraday_runtime=kwargs.get("intraday_runtime"),
            end_leg_exit_on_max_hold_day=end_leg_exit_on_max_hold_day,
            end_leg_exit_mode=end_leg_exit_mode,
            end_leg_intraday_df=kwargs.get("end_leg_intraday_df"),
            stoch_side_mode=stoch_side_mode,
            stoch_side_upper=stoch_side_upper,
            stoch_side_lower=stoch_side_lower,
            stoch_side_allow_unknown=stoch_side_allow_unknown,
            stoch_side_direction_mode=stoch_side_direction_mode,
            stoch_side_calc_style=stoch_side_calc_style,
            htf_filter_mode=htf_filter_mode,
            htf_trend_wma_period=htf_trend_wma_period,
            max_concurrent=max_concurrent,
            reset_blocked_signals=reset_blocked_signals,
        )
        if name:
            stats["name"] = name
        return stats

    return _runner


# Optional module-level map for auto-discovery
STRATEGIES = {STRATEGY_NAME: get_strategy}
