# ==================================
# FILE: core/strategies/multi_day_atr.py
# ==================================
from __future__ import annotations

from typing import Dict, Optional

import pandas as pd


def _calc_buyhold_pct(df: pd.DataFrame) -> float:
    if df.empty:
        return 0.0
    start = float(df["close"].iloc[0])
    end = float(df["close"].iloc[-1])
    if start <= 0:
        return 0.0
    return (end / start - 1.0) * 100.0


def _annualize(total_return: float, bars: int) -> float:
    if bars <= 0:
        return 0.0
    base = 1.0 + total_return
    if base <= 0.0:
        return -100.0
    ann = base ** (252.0 / bars) - 1.0
    return ann * 100.0


def atr(
    high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14
) -> pd.Series:
    prev = close.shift(1)
    tr = pd.concat(
        [(high - low).abs(), (high - prev).abs(), (low - prev).abs()], axis=1
    ).max(axis=1)
    return tr.rolling(window=period, min_periods=period).mean()


def run_multi_day_atr(
    df: pd.DataFrame,
    capital: float = 10000.0,
    risk_pct: float = 0.01,
    atr_mult: float = 1.0,
    max_hold_days: int = 3,
) -> Dict:
    """
    Simple robust long-only daily ATR breakout with fixed-fractional sizing:
      - Entry long when close > yesterday close + 0.2*ATR(14)
      - Stop = entry - ATR(14)
      - Exit stop or after max_hold_days bars at close
    """
    if len(df) < 60:
        return {
            "trades": 0,
            "wins": 0,
            "losses": 0,
            "tpm": 0.0,
            "total_return_pct": 0.0,
            "ann_return_pct": 0.0,
            "bh_return_pct": _calc_buyhold_pct(df),
            "end_capital": capital,
        }

    d = df.copy().reset_index(drop=True)
    d["atr"] = atr(d["high"], d["low"], d["close"], 14)
    d["long_trigger"] = (d["close"].shift(1) + 0.2 * d["atr"].shift(1)) < d["close"]

    cur_cap = float(capital)
    trades = wins = losses = 0
    i = 15
    while i < len(d) - 1:
        if bool(d.loc[i, "long_trigger"]):
            entry = float(d.loc[i + 1, "open"])
            atrv = float(max(d.loc[i, "atr"], 1e-9))
            stop = entry - atr_mult * atrv
            risk_amt = cur_cap * risk_pct
            if entry <= stop:
                i += 1
                continue
            qty = risk_amt / (entry - stop)
            exit_price = None
            exit_idx = None
            for h in range(1, max_hold_days + 1):
                j = min(i + h, len(d) - 1)
                lo = float(d.loc[j, "low"])
                if lo <= stop:
                    exit_price = stop
                    exit_idx = j
                    break
                if h == max_hold_days:
                    exit_price = float(d.loc[j, "close"])
                    exit_idx = j
                    break
            pnl = (exit_price - entry) * qty  # type: ignore[operator]
            cur_cap += pnl  # type: ignore[operator]
            trades += 1
            if pnl > 0:  # type: ignore[operator]
                wins += 1
            else:
                losses += 1
            i = (exit_idx or i) + 1
            continue
        i += 1

    bars = max(1, len(d))
    tpm = trades / (bars / 21.0)
    total_return = (cur_cap / capital) - 1.0
    ann = _annualize(total_return, bars)
    bh = _calc_buyhold_pct(d)

    # Detect if a new signal occurred on the last available bar for UI surfacing.
    signal_on_last_bar = False
    side: Optional[str] = None
    entry_px: Optional[float] = None
    stop_px: Optional[float] = None
    entry_time: Optional[str] = None
    last = len(d) - 1
    if last >= 1 and bool(d.loc[last, "long_trigger"]):
        signal_on_last_bar = True
        side = "LONG"
        # We plan to enter next bar's open; approximate with current close for preview
        entry_px = (
            float(d.loc[last, "close"]) if pd.notna(d.loc[last, "close"]) else None
        )
        atrv_last = (
            float(max(d.loc[last, "atr"], 1e-9))
            if pd.notna(d.loc[last, "atr"])
            else None
        )
        if entry_px is not None and atrv_last is not None:
            stop_px = entry_px - atr_mult * atrv_last
        # derive entry time if original df had a DatetimeIndex
        try:
            entry_time = df.index[-1].isoformat()
        except Exception:
            entry_time = None

    return {
        "trades": trades,
        "wins": wins,
        "losses": losses,
        "tpm": float(tpm),
        "total_return_pct": total_return * 100.0,
        "ann_return_pct": float(ann),
        "bh_return_pct": float(bh),
        "end_capital": float(cur_cap),
        # latest signal fields for setup-of-the-day UI
        "signal_on_last_bar": signal_on_last_bar,
        "side": side,
        "entry": entry_px,
        "stop": stop_px,
        "entry_time": entry_time,
    }


STRATEGIES = {
    "Multi-Day ATR": run_multi_day_atr,
}
