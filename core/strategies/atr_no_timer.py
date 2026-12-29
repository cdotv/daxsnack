# data/strategies/atr_no_timer.py
import numpy as np
import pandas as pd
from .base import (
    BacktestStats,
    period_years,
    months_between,
    buyhold_return,
    ann_from_total,
    max_drawdown_from_curve,
    clip_return,
)


def _atr(df: pd.DataFrame, window: int = 14) -> pd.Series:
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)

    tr1 = (high - low).abs()
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)

    atr = tr.ewm(alpha=1 / float(window), adjust=False, min_periods=window).mean()
    return atr


def run(
    df: pd.DataFrame,
    capital: float,
    atr_window: int = 14,
    tp_k: float = 1.5,
    sl_k: float = 1.0,
    cap_per_trade: float | None = None,
) -> BacktestStats:
    """
    Simple ATR take-profit/stop strategy with *no bar timer*:
    - Enter long at close[t]; TP = entry + tp_k*ATR[t]; SL = entry - sl_k*ATR[t]
    - Exit the first day price crosses TP or SL (conservative: SL if both).
    - We compute a sequence of independent trade returns and compound them.
    """
    if df is None or len(df) < max(atr_window + 2, 20):
        raise ValueError("Too few candles")

    atr = _atr(df, window=atr_window)
    cl = df["close"].astype(float)
    hi = df["high"].astype(float)
    lo = df["low"].astype(float)

    entries = df.index[:-1]
    rets = []
    entry_ts_list = []
    exit_ts_list = []

    idx = df.index
    for i in range(len(idx) - 1):
        a = atr.iloc[i]
        if not np.isfinite(a) or a <= 0:
            continue
        entry = cl.iloc[i]
        tp = entry + tp_k * a
        sl = entry - sl_k * a

        hit_ret = None
        hit_exit_ts = None
        for j in range(i + 1, len(idx)):
            h = hi.iloc[j]
            l = lo.iloc[j]
            if l <= sl and h >= tp:
                hit_ret = (sl / entry) - 1.0
                hit_exit_ts = idx[j]
                break
            elif h >= tp:
                hit_ret = (tp / entry) - 1.0
                hit_exit_ts = idx[j]
                break
            elif l <= sl:
                hit_ret = (sl / entry) - 1.0
                hit_exit_ts = idx[j]
                break

        if hit_ret is not None:
            rets.append(clip_return(hit_ret, cap_per_trade))
            entry_ts_list.append(idx[i])
            exit_ts_list.append(hit_exit_ts)

    if not rets:
        raise ValueError("No valid ATR trades")

    eq = pd.Series(
        (1.0 + pd.Series(rets)).cumprod() * capital, index=pd.RangeIndex(0, len(rets))
    )
    wins = float(sum(r > 0 for r in rets))
    total_ret = (eq.iloc[-1] / capital - 1.0) * 100.0
    years = period_years(df.index)
    ann = ann_from_total(total_ret, years)
    tpm = len(rets) / months_between(df.index)
    trades_df = pd.DataFrame(
        {"entry": entry_ts_list, "exit": exit_ts_list, "ret": rets}
    )
    mdd = max_drawdown_from_curve(eq)

    return BacktestStats(
        strategy_name="Multi-Day ATR",
        trades=len(rets),
        trades_per_month=float(tpm),
        win_rate=float(100.0 * wins / max(len(rets), 1)),
        total_return=float(total_ret),
        ann_return=float(ann),
        bh_return=float(buyhold_return(df)),
        end_capital=float(eq.iloc[-1]),
        max_drawdown=mdd,
        equity_curve=eq,
        trades_table=trades_df,
    )
