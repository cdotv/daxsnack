# data/strategies/base.py
from dataclasses import dataclass
from typing import Optional
import numpy as np
import pandas as pd


@dataclass
class BacktestStats:
    strategy_name: str
    trades: int
    trades_per_month: float
    win_rate: float
    total_return: float
    ann_return: float
    bh_return: float
    end_capital: float
    max_drawdown: float
    equity_curve: Optional[pd.Series] = None
    trades_table: Optional[pd.DataFrame] = None  # columns: entry, exit, ret


# --------- Shared helpers (identical math to your in-file versions) ----------
def period_years(idx: pd.DatetimeIndex) -> float:
    if len(idx) < 2:
        return 1.0
    days = (idx[-1] - idx[0]).days
    return max(days / 365.25, 1e-9)


def months_between(idx: pd.DatetimeIndex) -> float:
    if len(idx) < 2:
        return 1.0 / 30
    start = idx[0]
    end = idx[-1]
    months = (end.year - start.year) * 12 + (end.month - start.month)
    return max(months + 1, 1)


def max_drawdown_from_curve(curve: pd.Series) -> float:
    if curve is None or curve.empty:
        return 0.0
    peak = curve.cummax()
    dd = (curve / peak - 1.0).min()
    return float(abs(dd)) * 100.0


def buyhold_return(df: pd.DataFrame) -> float:
    if df is None or df.empty:
        return 0.0
    start = df["close"].iloc[0]
    end = df["close"].iloc[-1]
    if start <= 0:
        return 0.0
    return (end / start - 1.0) * 100.0


def ann_from_total(total_pct: float, years: float) -> float:
    total = 1.0 + total_pct / 100.0
    if years <= 0:
        return 0.0
    return (total ** (1.0 / years) - 1.0) * 100.0


def clip_return(ret: float, cap_per_trade: float | None) -> float:
    """
    Optional symmetric per-trade cap, e.g. 0.05 for ±5%. If None, pass-through.
    """
    if cap_per_trade is None or not np.isfinite(ret):
        return float(ret)
    lo, hi = -abs(cap_per_trade), abs(cap_per_trade)
    return float(np.clip(ret, lo, hi))
