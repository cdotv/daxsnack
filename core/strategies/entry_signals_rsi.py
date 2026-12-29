import pandas as pd
from core.signals.signal_texts import stoch_rsi_explanation


def compute_stoch_rsi(closes, length=6, rsi_length=6, k=3, d=3):
    closes = pd.Series(closes)
    delta = closes.diff()
    gain = delta.where(delta > 0, 0)
    loss = -delta.where(delta < 0, 0)

    avg_gain = gain.rolling(rsi_length).mean()
    avg_loss = loss.rolling(rsi_length).mean()
    rs = avg_gain / avg_loss
    rsi = 100 - (100 / (1 + rs))

    min_rsi = rsi.rolling(length).min()
    max_rsi = rsi.rolling(length).max()
    stoch_rsi = (rsi - min_rsi) / (max_rsi - min_rsi)

    fast_k = stoch_rsi.rolling(k).mean()
    fast_d = fast_k.rolling(d).mean()

    return fast_k, fast_d


def detect_stoch_rsi_signal(prices):
    closes = [c["closePrice"]["bid"] for c in prices]
    fast_k, fast_d = compute_stoch_rsi(closes)

    if fast_k is None or fast_d is None:
        return None

    k = fast_k.iloc[-2:]
    d = fast_d.iloc[-2:]

    if k.isnull().any() or d.isnull().any():
        return None

    if (
        k.iloc[-2] < 0.2
        and d.iloc[-2] < 0.2
        and k.iloc[-2] < d.iloc[-2]
        and k.iloc[-1] > d.iloc[-1]
    ):
        last_two = prices[-2:]
        if (
            last_two[0]["closePrice"]["bid"] < last_two[0]["openPrice"]["bid"]
            and last_two[1]["closePrice"]["bid"] > last_two[1]["openPrice"]["bid"]
        ):

            entry = round(last_two[1]["closePrice"]["bid"], 4)
            stop = round(entry - (entry * 0.02), 4)
            target = round(entry + (entry - stop) * 2, 4)
            rr = round((target - entry) / (entry - stop), 2)
            score = min(10, round(rr * 2.5, 1))

            return {
                "type": "stoch rsi entry",
                "entry": entry,
                "stop": stop,
                "target": target,
                "rr": rr,
                "score": score,
                "text": stoch_rsi_explanation(entry, stop, target, rr, score),
            }

    return None
