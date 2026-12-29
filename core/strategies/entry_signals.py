import pandas as pd
import numpy as np
from ta.momentum import StochRSIIndicator


def _stoch_rsi(df: pd.DataFrame):
    """
    Compute Stoch RSI with your specified params.
    Returns (k, d) pandas Series aligned with df.
    """
    ind = StochRSIIndicator(close=df["close"], window=6, smooth1=3, smooth2=3)
    return ind.stochrsi_k(), ind.stochrsi_d()


def _second_entry_long_valid(c1, c2, c3, c4) -> bool:
    """
    4-candle pattern for LONG second-entry:
      1) c1 red (end of correction)
      2) c2 green with HH over c1.high
      3) c3 red with LL under c2.low
      4) c4 green (confirmation)
    """
    return (
        (c1["close"] < c1["open"])
        and (c2["close"] > c2["open"])
        and (c2["high"] > c1["high"])
        and (c3["close"] < c3["open"])
        and (c3["low"] < c2["low"])
        and (c4["close"] > c4["open"])
    )


def _second_entry_short_valid(c1, c2, c3, c4) -> bool:
    """
    4-candle pattern for SHORT second-entry (mirror):
      1) c1 green (end of correction up)
      2) c2 red with LL under c1.low
      3) c3 green with HH over c2.high
      4) c4 red (confirmation)
    """
    return (
        (c1["close"] > c1["open"])
        and (c2["close"] < c2["open"])
        and (c2["low"] < c1["low"])
        and (c3["close"] > c3["open"])
        and (c3["high"] > c2["high"])
        and (c4["close"] < c4["open"])
    )


def _stoch_rsi_long_valid(
    k_series: pd.Series, d_series: pd.Series, confirm_green: bool
) -> bool:
    """
    LONG: %K / %D cross up below 20, confirmed by a green candle.
    Use the last two Stoch RSI points for cross check.
    """
    k_prev, k_now = k_series.iloc[-2], k_series.iloc[-1]
    d_prev, d_now = d_series.iloc[-2], d_series.iloc[-1]
    return (
        (k_prev < 20 and d_prev < 20)
        and (k_prev < d_prev)
        and (k_now > d_now)
        and confirm_green
    )


def _stoch_rsi_short_valid(
    k_series: pd.Series, d_series: pd.Series, confirm_red: bool
) -> bool:
    """
    SHORT: %K / %D cross down above 80, confirmed by a red candle.
    """
    k_prev, k_now = k_series.iloc[-2], k_series.iloc[-1]
    d_prev, d_now = d_series.iloc[-2], d_series.iloc[-1]
    return (
        (k_prev > 80 and d_prev > 80)
        and (k_prev > d_prev)
        and (k_now < d_now)
        and confirm_red
    )


def _build_result(
    direction: str, entry: float, stop: float, target: float, score: float, reason: str
):
    return {
        "direction": direction,
        "entry_price": float(entry),
        "stop_loss": float(stop),
        "target_price": float(target),
        "score": float(round(score, 4)),
        "explanation": f"""
signal_type: second_entry_rsi_combo
direction: {direction}
reason: {reason}
entry: {entry}
stop: {stop}
target: {target}
""".strip(),
    }


def find_combined_second_entry_rsi_signals(df: pd.DataFrame):
    """
    Detect the *best* (long or short) combined Second-Entry + Stoch RSI signal.
    Validation strictly uses the last 4 candles. Earlier candles provide context targets.
    Returns the best dict or None.
    """
    if df is None or len(df) < 30:
        return None

    df = df.copy()
    # Compute Stoch RSI
    k, d = _stoch_rsi(df)
    df["stoch_rsi_k"] = k
    df["stoch_rsi_d"] = d

    # Use ONLY last 4 candles for setup validation
    latest = df.iloc[-4:]
    c1, c2, c3, c4 = latest.iloc[0], latest.iloc[1], latest.iloc[2], latest.iloc[3]

    # Context (everything before the last 4 candles) for swing target selection
    context = df.iloc[:-4]
    if context.empty:
        return None

    best = None

    # ---------- LONG ----------
    if _second_entry_long_valid(c1, c2, c3, c4):
        # Stoch RSI confirm (use last 5 bars to be safe, but cross check is last two points)
        k_tail = df["stoch_rsi_k"].iloc[-5:].dropna()
        d_tail = df["stoch_rsi_d"].iloc[-5:].dropna()
        if len(k_tail) >= 2 and len(d_tail) >= 2:
            if _stoch_rsi_long_valid(
                k_tail, d_tail, confirm_green=(c4["close"] > c4["open"])
            ):
                entry = float(c4["close"])
                stop = float(c4["low"])
                risk = entry - stop
                # Target: recent swing high from context
                swing_high = float(context["high"].max())
                reward = swing_high - entry
                if risk > 0 and reward > 0:
                    score = reward / risk
                    best = _build_result(
                        direction="long",
                        entry=entry,
                        stop=stop,
                        target=swing_high,
                        score=score,
                        reason="Second-entry long + Stoch RSI cross up below 20 confirmed by green candle",
                    )

    # ---------- SHORT ----------
    if _second_entry_short_valid(c1, c2, c3, c4):
        k_tail = df["stoch_rsi_k"].iloc[-5:].dropna()
        d_tail = df["stoch_rsi_d"].iloc[-5:].dropna()
        if len(k_tail) >= 2 and len(d_tail) >= 2:
            if _stoch_rsi_short_valid(
                k_tail, d_tail, confirm_red=(c4["close"] < c4["open"])
            ):
                entry = float(c4["close"])
                stop = float(c4["high"])
                risk = stop - entry
                # Target: recent swing low from context
                swing_low = float(context["low"].min())
                reward = entry - swing_low
                if risk > 0 and reward > 0:
                    score = reward / risk
                    cand = _build_result(
                        direction="short",
                        entry=entry,
                        stop=stop,
                        target=swing_low,
                        score=score,
                        reason="Second-entry short + Stoch RSI cross down above 80 confirmed by red candle",
                    )
                    if (best is None) or (cand["score"] > best["score"]):
                        best = cand

    return best
