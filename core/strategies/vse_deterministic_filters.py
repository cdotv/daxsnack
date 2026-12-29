from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd

DEFAULT_STOCH_LENGTH = 6
DEFAULT_STOCH_RSI_LENGTH = 6
DEFAULT_STOCH_K = 3
DEFAULT_STOCH_D = 3
DEFAULT_STOCH_WINDOW = 7
DEFAULT_STOCH_UPPER = 80.0
DEFAULT_STOCH_LOWER = 20.0
DEFAULT_STOCH_DIRECTION_MODE = "previous"
DEFAULT_STOCH_CALC_STYLE = "current"
DEFAULT_REGIME_FILTER_MODE = "er"
DEFAULT_REGIME_ER_WINDOW = 7
DEFAULT_REGIME_ER_MIN = 0.25
DEFAULT_REGIME_ADX_PERIOD = 14
DEFAULT_REGIME_ADX_MIN = 10.0
DEFAULT_REGIME_SLOPE_LOOKBACK = 3
DEFAULT_REGIME_SLOPE_MIN_BPS = 2.5
DEFAULT_HTF_FILTER_MODE = "wma200"
DEFAULT_HTF_WMA100_PERIOD = 100
DEFAULT_HTF_WMA200_PERIOD = 200

_REGIME_MODE_FIELDS = {
    "er": {"regime_er_window", "regime_er_min"},
    "adx": {"adx_period", "min_adx"},
    "wma_slope": {"wma_slope_lookback", "min_wma_slope_bps_per_bar"},
    "stoch": {
        "stoch_side_mode",
        "stoch_side_upper",
        "stoch_side_lower",
        "stoch_side_allow_unknown",
        "stoch_side_direction_mode",
        "stoch_side_calc_style",
    },
}

_HTF_MODE_PERIODS = {
    "off": 0,
    "wma100": DEFAULT_HTF_WMA100_PERIOD,
    "wma200": DEFAULT_HTF_WMA200_PERIOD,
}


def _align_ts(
    ts: Optional[pd.Timestamp], idx: pd.DatetimeIndex
) -> Optional[pd.Timestamp]:
    if ts is None:
        return None
    try:
        if idx.tz is None:
            return ts.tz_convert(None) if ts.tzinfo else ts
        if ts.tzinfo is None:
            return ts.tz_localize(idx.tz)
        return ts.tz_convert(idx.tz)
    except Exception:
        return ts


def _slice_asof(df: pd.DataFrame, asof_ts: Optional[Any]) -> pd.DataFrame:
    if asof_ts is None or df is None or df.empty:
        return df
    if not isinstance(df.index, pd.DatetimeIndex):
        return df
    try:
        ts = pd.to_datetime(asof_ts, utc=True)
    except Exception:
        return df
    if pd.isna(ts):
        return df
    ts_cmp = _align_ts(ts, df.index)
    if ts_cmp is None:
        return df
    try:
        return df.loc[df.index <= ts_cmp].copy()
    except Exception:
        return df


def _close_series(df_or_close: Any, asof_ts: Optional[Any] = None) -> pd.Series:
    if isinstance(df_or_close, pd.Series):
        ser = pd.to_numeric(df_or_close, errors="coerce")
        return pd.Series(ser, index=df_or_close.index, dtype="float64")
    if isinstance(df_or_close, pd.DataFrame):
        df_use = _slice_asof(df_or_close, asof_ts)
        if df_use is None or df_use.empty or "close" not in df_use.columns:
            return pd.Series(dtype="float64")
        ser = pd.to_numeric(df_use["close"], errors="coerce")
        return pd.Series(ser, index=df_use.index, dtype="float64")
    try:
        ser = pd.to_numeric(pd.Series(df_or_close), errors="coerce")
        return pd.Series(ser, dtype="float64")
    except Exception:
        return pd.Series(dtype="float64")


def _ohlc_frame(df_or_close: Any, asof_ts: Optional[Any] = None) -> pd.DataFrame:
    if not isinstance(df_or_close, pd.DataFrame):
        return pd.DataFrame()
    df_use = _slice_asof(df_or_close, asof_ts)
    if df_use is None or df_use.empty:
        return pd.DataFrame()
    req = ("high", "low", "close")
    if any(col not in df_use.columns for col in req):
        return pd.DataFrame()
    out = df_use.loc[
        :, [col for col in ("open", "high", "low", "close") if col in df_use.columns]
    ].copy()
    for col in ("high", "low", "close"):
        out[col] = pd.to_numeric(out[col], errors="coerce")
    return out


def _linear_wma(close: pd.Series, period: int) -> pd.Series:
    cl = _close_series(close)
    try:
        per = int(period)
    except Exception:
        per = 1
    if cl.empty:
        return pd.Series(dtype="float64")
    if per <= 1:
        return pd.Series(
            pd.to_numeric(cl, errors="coerce"), index=cl.index, dtype="float64"
        )
    vals = pd.to_numeric(cl, errors="coerce").to_numpy(dtype=float)
    if vals.size < per:
        return pd.Series(
            np.full(vals.size, np.nan, dtype=float), index=cl.index, dtype="float64"
        )
    weights = np.arange(1, per + 1, dtype=float)
    weights = weights / weights.sum()
    valid = np.convolve(vals, weights, mode="valid")
    out = np.empty(vals.size, dtype=float)
    out[: per - 1] = np.nan
    out[per - 1 :] = valid
    return pd.Series(out, index=cl.index, dtype="float64")


def normalize_regime_filter_mode(mode: Any) -> str:
    m = str(mode or "").strip().lower().replace("-", "_")
    if m == "slope":
        m = "wma_slope"
    if m in {"", "off", "none", "disabled", "false", "0"}:
        return DEFAULT_REGIME_FILTER_MODE
    if m in {"er", "adx", "wma_slope", "stoch"}:
        return m
    if m in {"stoch_rsi", "stochrsi"}:
        return "stoch"
    return DEFAULT_REGIME_FILTER_MODE


def normalize_htf_filter_mode(mode: Any, *, period: Any = None) -> str:
    m = str(mode or "").strip().lower().replace("-", "_")
    if m in {"", "default"}:
        m = ""
    if m in {"off", "none", "disabled", "false", "0"}:
        return "off"
    if m in {"wma100", "100", "w100"}:
        return "wma100"
    if m in {"wma200", "200", "w200"}:
        return "wma200"
    if m:
        return DEFAULT_HTF_FILTER_MODE
    try:
        per = int(period) if period is not None else None
    except Exception:
        per = None
    if per is None:
        return DEFAULT_HTF_FILTER_MODE
    if per <= 1:
        return "off"
    if per <= DEFAULT_HTF_WMA100_PERIOD:
        return "wma100"
    return "wma200"


def htf_filter_period_for_mode(mode: Any) -> int:
    mode_norm = normalize_htf_filter_mode(mode)
    return int(_HTF_MODE_PERIODS.get(mode_norm, DEFAULT_HTF_WMA200_PERIOD))


def resolve_htf_filter_mode(params: Optional[Dict[str, Any]]) -> str:
    raw = dict(params or {})
    return normalize_htf_filter_mode(
        raw.get("htf_filter_mode"),
        period=raw.get("htf_trend_wma_period"),
    )


def apply_htf_filter_defaults(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = dict(params or {})
    mode = resolve_htf_filter_mode(out)
    out["htf_filter_mode"] = mode
    out["htf_trend_wma_period"] = int(htf_filter_period_for_mode(mode))
    return out


def htf_filter_is_compatible(
    strategy_wma: Any,
    htf_mode: Any,
    *,
    for_search: bool = False,
) -> bool:
    mode_norm = normalize_htf_filter_mode(htf_mode)
    if mode_norm == "off":
        return True
    try:
        wma = int(strategy_wma)
    except Exception:
        return False
    if wma <= 0:
        return False
    if mode_norm == "wma100":
        return wma <= 75 if for_search else wma < DEFAULT_HTF_WMA100_PERIOD
    return wma <= 100 if for_search else wma < DEFAULT_HTF_WMA200_PERIOD


def apply_regime_filter_defaults(
    params: Optional[Dict[str, Any]],
    *,
    strip_unused: bool = False,
) -> Dict[str, Any]:
    out = dict(params or {})
    mode = normalize_regime_filter_mode(out.get("regime_filter_mode"))
    out["regime_filter_mode"] = mode
    if mode == "er":
        out.setdefault("regime_er_window", DEFAULT_REGIME_ER_WINDOW)
        out.setdefault("regime_er_min", DEFAULT_REGIME_ER_MIN)
    elif mode == "adx":
        out.setdefault("adx_period", DEFAULT_REGIME_ADX_PERIOD)
        out.setdefault("min_adx", DEFAULT_REGIME_ADX_MIN)
    elif mode == "wma_slope":
        out.setdefault("wma_slope_lookback", DEFAULT_REGIME_SLOPE_LOOKBACK)
        out.setdefault("min_wma_slope_bps_per_bar", DEFAULT_REGIME_SLOPE_MIN_BPS)
    else:
        out.setdefault("stoch_side_mode", f"w{DEFAULT_STOCH_WINDOW}")
        out.setdefault("stoch_side_upper", DEFAULT_STOCH_UPPER)
        out.setdefault("stoch_side_lower", DEFAULT_STOCH_LOWER)
        out.setdefault("stoch_side_allow_unknown", False)
        out.setdefault("stoch_side_direction_mode", DEFAULT_STOCH_DIRECTION_MODE)
        out.setdefault("stoch_side_calc_style", DEFAULT_STOCH_CALC_STYLE)

    if strip_unused:
        keep = set(_REGIME_MODE_FIELDS.get(mode, set()))
        for mode_name, fields in _REGIME_MODE_FIELDS.items():
            if mode_name == mode:
                continue
            for field in fields:
                out.pop(field, None)
    return out


def apply_vse_filter_defaults(
    params: Optional[Dict[str, Any]],
    *,
    strip_unused: bool = False,
) -> Dict[str, Any]:
    out = apply_regime_filter_defaults(params, strip_unused=strip_unused)
    return apply_htf_filter_defaults(out)


def _er_regime_series(
    df_or_close: Any,
    *,
    asof_ts: Optional[Any] = None,
    window: int = DEFAULT_REGIME_ER_WINDOW,
    min_er: float = DEFAULT_REGIME_ER_MIN,
) -> Tuple[pd.Series, Dict[str, Any]]:
    close = _close_series(df_or_close, asof_ts=asof_ts)
    try:
        win = max(2, int(window))
    except Exception:
        win = DEFAULT_REGIME_ER_WINDOW
    try:
        min_ratio = float(min_er)
        if not math.isfinite(min_ratio) or min_ratio <= 0.0:
            min_ratio = DEFAULT_REGIME_ER_MIN
    except Exception:
        min_ratio = DEFAULT_REGIME_ER_MIN
    info: Dict[str, Any] = {
        "mode": "er",
        "regime_filter_mode": "er",
        "regime_er_window": int(win),
        "regime_er_min": float(min_ratio),
    }
    if close.empty:
        return pd.Series(dtype="int8"), info
    diff_abs = close.diff().abs()
    denom = diff_abs.rolling(window=win - 1, min_periods=win - 1).sum()
    net_move = close - close.shift(win - 1)
    er = (net_move.abs() / denom.replace(0.0, np.nan)).replace(
        [np.inf, -np.inf], np.nan
    )
    reg = np.zeros(len(close), dtype=np.int8)
    er_vals = pd.to_numeric(er, errors="coerce").to_numpy(dtype=float)
    net_vals = pd.to_numeric(net_move, errors="coerce").to_numpy(dtype=float)
    long_mask = (
        np.isfinite(er_vals)
        & np.isfinite(net_vals)
        & (er_vals >= min_ratio)
        & (net_vals > 0.0)
    )
    short_mask = (
        np.isfinite(er_vals)
        & np.isfinite(net_vals)
        & (er_vals >= min_ratio)
        & (net_vals < 0.0)
    )
    reg[long_mask] = 1
    reg[short_mask] = -1
    reg_ser = pd.Series(reg, index=close.index, dtype="int8")
    try:
        info["last_er"] = float(er.iloc[-1])
    except Exception:
        info["last_er"] = float("nan")
    try:
        info["last_net_move"] = float(net_move.iloc[-1])
    except Exception:
        info["last_net_move"] = float("nan")
    try:
        tail = pd.to_numeric(close.iloc[-win:], errors="coerce")
        info["last_close_window"] = [
            float(v) for v in tail.tolist() if v is not None and math.isfinite(float(v))
        ]
    except Exception:
        info["last_close_window"] = []
    try:
        idx_tail = close.index[-win:]
        info["last_close_window_index"] = [
            str(pd.Timestamp(ts).isoformat()) for ts in idx_tail
        ]
    except Exception:
        info["last_close_window_index"] = []
    return reg_ser, info


def _adx_regime_series(
    df_or_close: Any,
    *,
    asof_ts: Optional[Any] = None,
    period: int = DEFAULT_REGIME_ADX_PERIOD,
    min_adx: float = DEFAULT_REGIME_ADX_MIN,
) -> Tuple[pd.Series, Dict[str, Any]]:
    df = _ohlc_frame(df_or_close, asof_ts=asof_ts)
    try:
        per = max(2, int(period))
    except Exception:
        per = DEFAULT_REGIME_ADX_PERIOD
    try:
        thr = float(min_adx)
        if not math.isfinite(thr) or thr <= 0.0:
            thr = DEFAULT_REGIME_ADX_MIN
    except Exception:
        thr = DEFAULT_REGIME_ADX_MIN
    info: Dict[str, Any] = {
        "mode": "adx",
        "regime_filter_mode": "adx",
        "adx_period": int(per),
        "min_adx": float(thr),
    }
    if df.empty:
        return pd.Series(dtype="int8"), info
    hi = pd.to_numeric(df["high"], errors="coerce")
    lo = pd.to_numeric(df["low"], errors="coerce")
    cl = pd.to_numeric(df["close"], errors="coerce")
    pc = cl.shift(1)
    up_move = (hi - hi.shift(1)).clip(lower=0.0)
    down_move = (lo.shift(1) - lo).clip(lower=0.0)
    pos_dm = up_move.where(up_move > down_move, 0.0)
    neg_dm = down_move.where(down_move > up_move, 0.0)
    tr = pd.concat(
        [
            (hi - lo).abs(),
            (hi - pc).abs(),
            (lo - pc).abs(),
        ],
        axis=1,
    ).max(axis=1)
    alpha = 1.0 / float(per)
    tr_rma = tr.ewm(alpha=alpha, adjust=False, min_periods=per).mean()
    pos_rma = pos_dm.ewm(alpha=alpha, adjust=False, min_periods=per).mean()
    neg_rma = neg_dm.ewm(alpha=alpha, adjust=False, min_periods=per).mean()
    di_p = 100.0 * (pos_rma / tr_rma)
    di_m = 100.0 * (neg_rma / tr_rma)
    dx = ((di_p - di_m).abs() / (di_p + di_m).replace(0.0, pd.NA)).fillna(0.0) * 100.0
    adx = dx.ewm(alpha=alpha, adjust=False, min_periods=per).mean()
    reg = np.zeros(len(df), dtype=np.int8)
    adx_vals = pd.to_numeric(adx, errors="coerce").to_numpy(dtype=float)
    di_p_vals = pd.to_numeric(di_p, errors="coerce").to_numpy(dtype=float)
    di_m_vals = pd.to_numeric(di_m, errors="coerce").to_numpy(dtype=float)
    strong = np.isfinite(adx_vals) & (adx_vals >= thr)
    reg[strong & (di_p_vals > di_m_vals)] = 1
    reg[strong & (di_m_vals > di_p_vals)] = -1
    reg_ser = pd.Series(reg, index=df.index, dtype="int8")
    try:
        info["adx_last"] = float(adx.iloc[-1])
    except Exception:
        info["adx_last"] = float("nan")
    try:
        info["di_plus_last"] = float(di_p.iloc[-1])
    except Exception:
        info["di_plus_last"] = float("nan")
    try:
        info["di_minus_last"] = float(di_m.iloc[-1])
    except Exception:
        info["di_minus_last"] = float("nan")
    return reg_ser, info


def _wma_slope_regime_series(
    df_or_close: Any,
    *,
    asof_ts: Optional[Any] = None,
    wma_period: int = 60,
    lookback: int = DEFAULT_REGIME_SLOPE_LOOKBACK,
    min_bps: float = DEFAULT_REGIME_SLOPE_MIN_BPS,
) -> Tuple[pd.Series, Dict[str, Any]]:
    close = _close_series(df_or_close, asof_ts=asof_ts)
    try:
        per = max(2, int(wma_period))
    except Exception:
        per = 60
    try:
        lb = max(1, int(lookback))
    except Exception:
        lb = DEFAULT_REGIME_SLOPE_LOOKBACK
    try:
        thr = float(min_bps)
        if not math.isfinite(thr) or thr <= 0.0:
            thr = DEFAULT_REGIME_SLOPE_MIN_BPS
    except Exception:
        thr = DEFAULT_REGIME_SLOPE_MIN_BPS
    info: Dict[str, Any] = {
        "mode": "wma_slope",
        "regime_filter_mode": "wma_slope",
        "wma_period": int(per),
        "wma_slope_lookback": int(lb),
        "min_wma_slope_bps_per_bar": float(thr),
    }
    if close.empty:
        return pd.Series(dtype="int8"), info
    wma = _linear_wma(close, per)
    wlag = wma.shift(lb)
    slope_bps = ((wma - wlag) / wlag.replace(0.0, pd.NA)) * (10000.0 / float(lb))
    reg = np.zeros(len(close), dtype=np.int8)
    vals = pd.to_numeric(slope_bps, errors="coerce").to_numpy(dtype=float)
    reg[np.isfinite(vals) & (vals >= thr)] = 1
    reg[np.isfinite(vals) & (vals <= -thr)] = -1
    reg_ser = pd.Series(reg, index=close.index, dtype="int8")
    try:
        info["slope_bps_last"] = float(slope_bps.iloc[-1])
    except Exception:
        info["slope_bps_last"] = float("nan")
    return reg_ser, info


def parse_stoch_side_mode(mode: Any) -> Tuple[bool, int, str]:
    m = str(mode or "").strip().lower()
    if m in {"", "off", "none", "disabled", "false", "0"}:
        return False, 0, "off"
    if m in {"on", "enabled", "true", "1", "w"}:
        return True, DEFAULT_STOCH_WINDOW, f"w{DEFAULT_STOCH_WINDOW}"
    if m.startswith("w"):
        try:
            n = int(m[1:])
            if n > 0:
                return True, n, f"w{n}"
        except Exception:
            pass
    return True, DEFAULT_STOCH_WINDOW, f"w{DEFAULT_STOCH_WINDOW}"


def parse_stoch_side_direction_mode(mode: Any) -> str:
    m = str(mode or "").strip().lower()
    if m in {"previous", "same", "aligned", "match"}:
        return "previous"
    if m in {"reversed", "reverse", "opposite", "flip"}:
        return "reversed"
    return DEFAULT_STOCH_DIRECTION_MODE


def parse_stoch_calc_style(style: Any) -> str:
    s = str(style or "").strip().lower()
    if s in {"tv", "tradingview", "wilder", "rma"}:
        return "tv"
    return DEFAULT_STOCH_CALC_STYLE


def compute_stoch_rsi_kd(
    close: pd.Series,
    *,
    length: int = DEFAULT_STOCH_LENGTH,
    rsi_length: int = DEFAULT_STOCH_RSI_LENGTH,
    k_smooth: int = DEFAULT_STOCH_K,
    d_smooth: int = DEFAULT_STOCH_D,
    calc_style: Any = DEFAULT_STOCH_CALC_STYLE,
) -> Tuple[pd.Series, pd.Series]:
    cl = _close_series(close)
    if cl.empty:
        return pd.Series(dtype="float64"), pd.Series(dtype="float64")
    try:
        ln = max(1, int(length))
    except Exception:
        ln = DEFAULT_STOCH_LENGTH
    try:
        rln = max(1, int(rsi_length))
    except Exception:
        rln = DEFAULT_STOCH_RSI_LENGTH
    try:
        ks = max(1, int(k_smooth))
    except Exception:
        ks = DEFAULT_STOCH_K
    try:
        ds = max(1, int(d_smooth))
    except Exception:
        ds = DEFAULT_STOCH_D

    calc_norm = parse_stoch_calc_style(calc_style)
    delta = cl.diff()
    gain = delta.where(delta > 0.0, 0.0)
    loss = (-delta.where(delta < 0.0, 0.0)).abs()
    if calc_norm == "tv":
        avg_gain = gain.ewm(
            alpha=(1.0 / float(rln)), adjust=False, min_periods=rln
        ).mean()
        avg_loss = loss.ewm(
            alpha=(1.0 / float(rln)), adjust=False, min_periods=rln
        ).mean()
    else:
        avg_gain = gain.rolling(window=rln, min_periods=rln).mean()
        avg_loss = loss.rolling(window=rln, min_periods=rln).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    try:
        ag = avg_gain.to_numpy(dtype=float)
        al = avg_loss.to_numpy(dtype=float)
        rv = rsi.to_numpy(dtype=float)
        both_zero = (ag == 0.0) & (al == 0.0)
        only_gain = (ag > 0.0) & (al == 0.0)
        only_loss = (ag == 0.0) & (al > 0.0)
        rv[both_zero] = 50.0
        rv[only_gain] = 100.0
        rv[only_loss] = 0.0
        rsi = pd.Series(rv, index=cl.index, dtype="float64")
    except Exception:
        rsi = pd.Series(rsi, index=cl.index, dtype="float64")

    min_rsi = rsi.rolling(window=ln, min_periods=ln).min()
    max_rsi = rsi.rolling(window=ln, min_periods=ln).max()
    denom = (max_rsi - min_rsi).replace(0.0, np.nan)
    stoch = 100.0 * (rsi - min_rsi) / denom
    k = stoch.rolling(window=ks, min_periods=ks).mean()
    d = k.rolling(window=ds, min_periods=ds).mean()
    return (
        pd.Series(pd.to_numeric(k, errors="coerce"), index=cl.index, dtype="float64"),
        pd.Series(pd.to_numeric(d, errors="coerce"), index=cl.index, dtype="float64"),
    )


def stoch_side_regime_series(
    df_or_close: Any,
    *,
    mode: Any = "w7",
    asof_ts: Optional[Any] = None,
    length: int = DEFAULT_STOCH_LENGTH,
    rsi_length: int = DEFAULT_STOCH_RSI_LENGTH,
    k_smooth: int = DEFAULT_STOCH_K,
    d_smooth: int = DEFAULT_STOCH_D,
    upper: float = DEFAULT_STOCH_UPPER,
    lower: float = DEFAULT_STOCH_LOWER,
    calc_style: Any = DEFAULT_STOCH_CALC_STYLE,
) -> Tuple[pd.Series, pd.Series, pd.Series, Dict[str, Any]]:
    enabled, window, mode_norm = parse_stoch_side_mode(mode)
    calc_norm = parse_stoch_calc_style(calc_style)
    info: Dict[str, Any] = {
        "enabled": bool(enabled),
        "mode": mode_norm,
        "window": int(window),
        "upper": float(upper),
        "lower": float(lower),
        "calc_style": calc_norm,
    }
    close = _close_series(df_or_close, asof_ts=asof_ts)
    if close.empty:
        return (
            pd.Series(dtype="int8"),
            pd.Series(dtype="float64"),
            pd.Series(dtype="float64"),
            info,
        )
    k_ser, d_ser = compute_stoch_rsi_kd(
        close,
        length=length,
        rsi_length=rsi_length,
        k_smooth=k_smooth,
        d_smooth=d_smooth,
        calc_style=calc_norm,
    )
    n = len(k_ser)
    if n == 0 or not enabled:
        return (
            pd.Series(np.zeros(n, dtype=np.int8), index=close.index, dtype="int8"),
            k_ser,
            d_ser,
            info,
        )

    reg = np.zeros(n, dtype=np.int8)
    k_vals = pd.to_numeric(k_ser, errors="coerce").to_numpy(dtype=float)
    up = float(upper)
    lo = float(lower)
    w = max(1, int(window))
    for i in range(n):
        left = max(0, i - w + 1)
        seg = k_vals[left : i + 1]
        if seg.size == 0:
            continue
        long_hits = np.where(np.isfinite(seg) & (seg >= up))[0]
        short_hits = np.where(np.isfinite(seg) & (seg <= lo))[0]
        if long_hits.size == 0 and short_hits.size == 0:
            reg[i] = 0
            continue
        if long_hits.size > 0 and short_hits.size == 0:
            reg[i] = 1
            continue
        if short_hits.size > 0 and long_hits.size == 0:
            reg[i] = -1
            continue
        if int(long_hits[-1]) > int(short_hits[-1]):
            reg[i] = 1
        elif int(short_hits[-1]) > int(long_hits[-1]):
            reg[i] = -1
        else:
            reg[i] = 0

    return (
        pd.Series(reg, index=close.index, dtype="int8"),
        k_ser,
        d_ser,
        info,
    )


def stoch_side_allows(
    df_or_close: Any,
    side: Any,
    *,
    mode: Any = "w7",
    asof_ts: Optional[Any] = None,
    length: int = DEFAULT_STOCH_LENGTH,
    rsi_length: int = DEFAULT_STOCH_RSI_LENGTH,
    k_smooth: int = DEFAULT_STOCH_K,
    d_smooth: int = DEFAULT_STOCH_D,
    upper: float = DEFAULT_STOCH_UPPER,
    lower: float = DEFAULT_STOCH_LOWER,
    allow_when_unknown: bool = False,
    direction_mode: Any = DEFAULT_STOCH_DIRECTION_MODE,
    calc_style: Any = DEFAULT_STOCH_CALC_STYLE,
) -> Tuple[bool, Dict[str, Any]]:
    side_norm = str(side or "").strip().lower()
    if side_norm not in {"long", "short"}:
        return True, {"enabled": False, "reason": "invalid_side"}
    dir_norm = parse_stoch_side_direction_mode(direction_mode)
    calc_norm = parse_stoch_calc_style(calc_style)
    regime_ser, k_ser, d_ser, info = stoch_side_regime_series(
        df_or_close,
        mode=mode,
        asof_ts=asof_ts,
        length=length,
        rsi_length=rsi_length,
        k_smooth=k_smooth,
        d_smooth=d_smooth,
        upper=upper,
        lower=lower,
        calc_style=calc_norm,
    )
    if not bool(info.get("enabled")):
        return True, info
    if regime_ser.empty:
        out = dict(info)
        out["reason"] = "insufficient_data"
        out["allow_when_unknown"] = bool(allow_when_unknown)
        return bool(allow_when_unknown), out

    last_reg = int(regime_ser.iloc[-1])
    try:
        k_last = float(k_ser.iloc[-1]) if len(k_ser) else float("nan")
    except Exception:
        k_last = float("nan")
    try:
        d_last = float(d_ser.iloc[-1]) if len(d_ser) else float("nan")
    except Exception:
        d_last = float("nan")

    out = dict(info)
    out["k_last"] = k_last
    out["d_last"] = d_last
    out["regime"] = "long" if last_reg > 0 else "short" if last_reg < 0 else "none"
    out["allow_when_unknown"] = bool(allow_when_unknown)
    out["direction_mode"] = dir_norm
    out["calc_style"] = calc_norm
    # Regime unknown -> respect allow_when_unknown.
    if last_reg == 0:
        out["reason"] = "unknown_regime"
        return bool(allow_when_unknown), out
    # Direction behavior:
    # - neutral : require known regime only; do not force side by sign.
    # - previous: side must match regime sign.
    # - reversed: side must oppose regime sign.
    if dir_norm == "previous":
        ok = (side_norm == "long" and last_reg > 0) or (
            side_norm == "short" and last_reg < 0
        )
        if not ok:
            out["reason"] = "side_mismatch_previous"
        return bool(ok), out
    if dir_norm == "reversed":
        ok = (side_norm == "long" and last_reg < 0) or (
            side_norm == "short" and last_reg > 0
        )
        if not ok:
            out["reason"] = "side_mismatch_reversed"
        return bool(ok), out
    return True, out


def regime_filter_regime_series(
    df_or_close: Any,
    *,
    mode: Any = DEFAULT_REGIME_FILTER_MODE,
    asof_ts: Optional[Any] = None,
    regime_er_window: int = DEFAULT_REGIME_ER_WINDOW,
    regime_er_min: float = DEFAULT_REGIME_ER_MIN,
    adx_period: int = DEFAULT_REGIME_ADX_PERIOD,
    min_adx: float = DEFAULT_REGIME_ADX_MIN,
    wma_period: int = 60,
    wma_slope_lookback: int = DEFAULT_REGIME_SLOPE_LOOKBACK,
    min_wma_slope_bps_per_bar: float = DEFAULT_REGIME_SLOPE_MIN_BPS,
    stoch_side_mode: Any = f"w{DEFAULT_STOCH_WINDOW}",
    stoch_side_upper: float = DEFAULT_STOCH_UPPER,
    stoch_side_lower: float = DEFAULT_STOCH_LOWER,
    stoch_side_calc_style: Any = DEFAULT_STOCH_CALC_STYLE,
) -> Tuple[pd.Series, Dict[str, Any]]:
    mode_norm = normalize_regime_filter_mode(mode)
    if mode_norm == "er":
        return _er_regime_series(
            df_or_close,
            asof_ts=asof_ts,
            window=regime_er_window,
            min_er=regime_er_min,
        )
    if mode_norm == "adx":
        return _adx_regime_series(
            df_or_close,
            asof_ts=asof_ts,
            period=adx_period,
            min_adx=min_adx,
        )
    if mode_norm == "wma_slope":
        return _wma_slope_regime_series(
            df_or_close,
            asof_ts=asof_ts,
            wma_period=wma_period,
            lookback=wma_slope_lookback,
            min_bps=min_wma_slope_bps_per_bar,
        )
    reg_ser, _k_ser, _d_ser, info = stoch_side_regime_series(
        df_or_close,
        mode=stoch_side_mode,
        asof_ts=asof_ts,
        upper=stoch_side_upper,
        lower=stoch_side_lower,
        calc_style=stoch_side_calc_style,
    )
    info = dict(info)
    info["mode"] = "stoch"
    info["regime_filter_mode"] = "stoch"
    return reg_ser, info


def regime_filter_allows(
    df_or_close: Any,
    side: Any,
    *,
    mode: Any = DEFAULT_REGIME_FILTER_MODE,
    asof_ts: Optional[Any] = None,
    allow_when_unknown: bool = False,
    regime_er_window: int = DEFAULT_REGIME_ER_WINDOW,
    regime_er_min: float = DEFAULT_REGIME_ER_MIN,
    adx_period: int = DEFAULT_REGIME_ADX_PERIOD,
    min_adx: float = DEFAULT_REGIME_ADX_MIN,
    wma_period: int = 60,
    wma_slope_lookback: int = DEFAULT_REGIME_SLOPE_LOOKBACK,
    min_wma_slope_bps_per_bar: float = DEFAULT_REGIME_SLOPE_MIN_BPS,
    stoch_side_mode: Any = f"w{DEFAULT_STOCH_WINDOW}",
    stoch_side_upper: float = DEFAULT_STOCH_UPPER,
    stoch_side_lower: float = DEFAULT_STOCH_LOWER,
    stoch_side_direction_mode: Any = DEFAULT_STOCH_DIRECTION_MODE,
    stoch_side_calc_style: Any = DEFAULT_STOCH_CALC_STYLE,
) -> Tuple[bool, Dict[str, Any]]:
    side_norm = str(side or "").strip().lower()
    if side_norm not in {"long", "short"}:
        return True, {
            "regime_filter_mode": normalize_regime_filter_mode(mode),
            "reason": "invalid_side",
        }
    mode_norm = normalize_regime_filter_mode(mode)
    if mode_norm == "stoch":
        ok, info = stoch_side_allows(
            df_or_close,
            side,
            mode=stoch_side_mode,
            asof_ts=asof_ts,
            upper=stoch_side_upper,
            lower=stoch_side_lower,
            allow_when_unknown=allow_when_unknown,
            direction_mode=stoch_side_direction_mode,
            calc_style=stoch_side_calc_style,
        )
        info = dict(info or {})
        info["regime_filter_mode"] = "stoch"
        return bool(ok), info

    reg_ser, info = regime_filter_regime_series(
        df_or_close,
        mode=mode_norm,
        asof_ts=asof_ts,
        regime_er_window=regime_er_window,
        regime_er_min=regime_er_min,
        adx_period=adx_period,
        min_adx=min_adx,
        wma_period=wma_period,
        wma_slope_lookback=wma_slope_lookback,
        min_wma_slope_bps_per_bar=min_wma_slope_bps_per_bar,
        stoch_side_mode=stoch_side_mode,
        stoch_side_upper=stoch_side_upper,
        stoch_side_lower=stoch_side_lower,
        stoch_side_calc_style=stoch_side_calc_style,
    )
    out = dict(info or {})
    out["allow_when_unknown"] = bool(allow_when_unknown)
    if reg_ser.empty:
        out["reason"] = "insufficient_data"
        return bool(allow_when_unknown), out
    last_reg = int(reg_ser.iloc[-1])
    out["regime"] = "long" if last_reg > 0 else "short" if last_reg < 0 else "none"
    if last_reg == 0:
        if mode_norm == "er":
            try:
                last_er = float(out.get("last_er"))
                min_er = float(out.get("regime_er_min"))
                if (
                    math.isfinite(last_er)
                    and math.isfinite(min_er)
                    and last_er < min_er
                ):
                    out["reason"] = "range_detected"
                else:
                    out["reason"] = "flat_net_move"
            except Exception:
                out["reason"] = "unknown_regime"
        elif mode_norm == "adx":
            try:
                adx_last = float(out.get("adx_last"))
                min_adx_val = float(out.get("min_adx"))
                if (
                    math.isfinite(adx_last)
                    and math.isfinite(min_adx_val)
                    and adx_last < min_adx_val
                ):
                    out["reason"] = "adx_below_min"
                else:
                    out["reason"] = "di_tie"
            except Exception:
                out["reason"] = "unknown_regime"
        elif mode_norm == "wma_slope":
            out["reason"] = "slope_below_min"
        else:
            out["reason"] = "unknown_regime"
        return bool(allow_when_unknown), out
    ok = (side_norm == "long" and last_reg > 0) or (
        side_norm == "short" and last_reg < 0
    )
    if not ok:
        out["reason"] = "side_mismatch"
    return bool(ok), out


def htf_filter_allows(
    df_or_close: Any,
    side: Any,
    *,
    mode: Any = None,
    period: Optional[int] = None,
    asof_ts: Optional[Any] = None,
    allow_when_unknown: bool = True,
) -> Tuple[bool, Dict[str, Any]]:
    mode_norm = normalize_htf_filter_mode(mode, period=period)
    per = int(
        htf_filter_period_for_mode(mode_norm)
        if period is None
        else htf_filter_period_for_mode(mode_norm)
    )
    info: Dict[str, Any] = {
        "htf_filter_mode": mode_norm,
        "htf_wma_period": int(per),
        "htf_filter_period": int(per),
    }
    side_norm = str(side or "").strip().lower()
    if side_norm not in {"long", "short"}:
        info["reason"] = "invalid_side"
        return True, info
    if mode_norm == "off" or per <= 1:
        info["reason"] = "disabled"
        return True, info
    close = _close_series(df_or_close, asof_ts=asof_ts)
    if close.empty:
        info["reason"] = "no_data"
        return bool(allow_when_unknown), info
    vals = pd.to_numeric(close, errors="coerce").to_numpy(dtype=float)
    if vals.shape[0] < per:
        info["reason"] = "insufficient_history"
        return bool(allow_when_unknown), info
    win = vals[-per:]
    if not np.isfinite(win).all():
        info["reason"] = "invalid_window"
        return bool(allow_when_unknown), info
    weights = np.arange(1, per + 1, dtype=float)
    try:
        wma = float(np.dot(win, weights) / weights.sum())
        cl = float(vals[-1])
    except Exception:
        info["reason"] = "calc_error"
        return bool(allow_when_unknown), info
    if not (math.isfinite(wma) and math.isfinite(cl)):
        info["reason"] = "invalid_values"
        return bool(allow_when_unknown), info
    info["htf_close"] = cl
    info["htf_wma"] = wma
    if side_norm == "long":
        ok = cl > wma
    else:
        ok = cl < wma
    if not ok:
        info["reason"] = "side_mismatch"
    return ok, info


def htf_trend_allows(
    df_or_close: Any,
    side: Any,
    *,
    mode: Any = None,
    period: Optional[int] = None,
    asof_ts: Optional[Any] = None,
    allow_when_unknown: bool = True,
) -> Tuple[bool, Dict[str, Any]]:
    return htf_filter_allows(
        df_or_close,
        side,
        mode=mode,
        period=period,
        asof_ts=asof_ts,
        allow_when_unknown=allow_when_unknown,
    )
