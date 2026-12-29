# data/strategies/multi_day_hold.py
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


def run(
    df: pd.DataFrame, hold_days: int, capital: float, cap_per_trade: float | None = None
) -> BacktestStats:
    """
    Enter at close[t], exit at close[t + hold_days]. One trade per bar with a full window.
    """
    if df is None or len(df) < hold_days + 2:
        raise ValueError("Too few candles")

    cl = df["close"].values
    raw = cl[hold_days:] / cl[:-hold_days] - 1.0
    rets = np.array([clip_return(r, cap_per_trade) for r in raw], dtype=float)

    entry_idx = df.index[:-hold_days]
    exit_idx = df.index[hold_days:]

    equity = pd.Series(
        (1.0 + pd.Series(rets, index=exit_idx)).cumprod() * capital, index=exit_idx
    )
    wins = float((rets > 0).sum())
    total_ret = (equity.iloc[-1] / capital - 1.0) * 100.0
    years = period_years(df.index)
    ann = ann_from_total(total_ret, years)
    tpm = len(rets) / months_between(df.index)

    trades_df = pd.DataFrame({"entry": entry_idx, "exit": exit_idx, "ret": rets})
    mdd = max_drawdown_from_curve(equity)

    return BacktestStats(
        strategy_name=f"Multi-Day Hold ({hold_days}d)",
        trades=len(rets),
        trades_per_month=float(tpm),
        win_rate=float(100.0 * wins / max(len(rets), 1)),
        total_return=float(total_ret),
        ann_return=float(ann),
        bh_return=float(buyhold_return(df)),
        end_capital=float(equity.iloc[-1]),
        max_drawdown=mdd,
        equity_curve=equity,
        trades_table=trades_df,
    )
