import pandas as pd
import numpy as np


def calculate_atr(df: pd.DataFrame, period: int = 14):
    high_low = df["high"] - df["low"]
    high_close = (df["high"] - df["close"].shift()).abs()
    low_close = (df["low"] - df["close"].shift()).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    atr = tr.rolling(window=period, min_periods=period).mean()
    return atr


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
signal_type: atr_reversal
direction: {direction}
reason: {reason}
entry: {entry}
stop: {stop}
target: {target}
""".strip(),
    }


def find_atr_reversal_signals(df: pd.DataFrame):
    """
    Detect the *best* (long or short) ATR 2-candle reversal using ONLY the last 2 candles.
    Earlier candles used solely for swing targets.
    Rules:
      LONG:   c1 red, c2 green; (c1.low - c2.low) < 0.5*ATR
      SHORT:  c1 green, c2 red;  (c2.high - c1.high) < 0.5*ATR
    Stop at c2’s extreme; entry at c2 close; target at context swing.
    """
    if df is None or len(df) < 16:
        return None

    df = df.copy()
    df["atr"] = calculate_atr(df, period=14)

    # Use ONLY last 2 candles for the pattern
    last_two = df.iloc[-2:]
    c1, c2 = last_two.iloc[0], last_two.iloc[1]
    atr = df["atr"].iloc[-1]
    if pd.isna(atr):
        return None

    context = df.iloc[:-2]
    if context.empty:
        return None

    best = None

    # ---------- LONG ----------
    # c1 red, c2 green, low test within 0.5*ATR
    if (
        (c1["close"] < c1["open"])
        and (c2["close"] > c2["open"])
        and ((c1["low"] - c2["low"]) < 0.5 * atr)
    ):
        entry = float(c2["close"])
        stop = float(c2["low"])
        risk = entry - stop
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
                reason="2-candle long reversal; green after red; ATR filter passed",
            )

    # ---------- SHORT ----------
    # c1 green, c2 red, high test within 0.5*ATR
    if (
        (c1["close"] > c1["open"])
        and (c2["close"] < c2["open"])
        and ((c2["high"] - c1["high"]) < 0.5 * atr)
    ):
        entry = float(c2["close"])
        stop = float(c2["high"])
        risk = stop - entry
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
                reason="2-candle short reversal; red after green; ATR filter passed",
            )
            if (best is None) or (cand["score"] > best["score"]):
                best = cand

    return best
