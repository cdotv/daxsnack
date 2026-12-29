"""
core/strategies/wireups.py
------------------------------------------------------------------------
Adds registry entries for additional strategies that don’t yet expose a
registry-facing API. We adapt their run() signatures to the unified
runner(df, initial_capital, **kwargs) shape and normalize outputs.

This module is auto-discovered by core.strategies.__init__ via the
register(registry) hook below.
"""

from __future__ import annotations

from typing import Any, Dict, Callable

import pandas as pd

from .base import BacktestStats
from . import multi_day_hold as _mdh
from . import one_day_hold as _odh
from . import atr_no_timer as _ant
from . import multi_day_atr as _mdat


def _bt_to_dict(bt: BacktestStats) -> Dict[str, Any]:
    """Convert BacktestStats dataclass to the dict shape used by the app."""
    wins = None
    trades = bt.trades if isinstance(bt.trades, (int, float)) else None
    if trades and trades > 0:
        # Use fractional win ratio for consistent scoring
        wins = None  # unknown raw win count
        win_ratio = None
    else:
        win_ratio = None

    out: Dict[str, Any] = {
        "name": bt.strategy_name,
        "trades": bt.trades,
        # the scoring path prefers win_rate (0..1) or win_ratio; we provide win_ratio
        "win_ratio": None,  # unknown without wins; left None
        "total_return": bt.total_return,  # percent
        "ann_return": bt.ann_return,  # percent
        "bh_return": bt.bh_return,  # percent
        "end_capital": bt.end_capital,
        "tpm": bt.trades_per_month,
        # No single-bar signal in these baseline strategies
        "signal_on_last_bar": False,
    }
    return out


def _wrap_one_day_hold() -> Callable[[pd.DataFrame, float], Dict[str, Any]]:
    def runner(
        df: pd.DataFrame,
        initial_capital: float,
        name: str | None = None,
        debug: bool = False,
        **kw,
    ) -> Dict[str, Any]:
        bt = _odh.run(
            df, capital=float(initial_capital), cap_per_trade=kw.get("cap_per_trade")
        )
        d = _bt_to_dict(bt)
        if name:
            d["name"] = name
        return d

    return runner


def _wrap_multi_day_hold(days: int) -> Callable[[pd.DataFrame, float], Dict[str, Any]]:
    def runner(
        df: pd.DataFrame,
        initial_capital: float,
        name: str | None = None,
        debug: bool = False,
        **kw,
    ) -> Dict[str, Any]:
        bt = _mdh.run(
            df,
            hold_days=int(days),
            capital=float(initial_capital),
            cap_per_trade=kw.get("cap_per_trade"),
        )
        d = _bt_to_dict(bt)
        if name:
            d["name"] = name
        return d

    return runner


def _wrap_atr_no_timer() -> Callable[[pd.DataFrame, float], Dict[str, Any]]:
    def runner(
        df: pd.DataFrame,
        initial_capital: float,
        name: str | None = None,
        debug: bool = False,
        **kw,
    ) -> Dict[str, Any]:
        bt = _ant.run(
            df,
            capital=float(initial_capital),
            atr_window=int(kw.get("atr_window", 14)),
            tp_k=float(kw.get("tp_k", 1.5)),
            sl_k=float(kw.get("sl_k", 1.0)),
            cap_per_trade=kw.get("cap_per_trade"),
        )
        d = _bt_to_dict(bt)
        if name:
            d["name"] = name
        return d

    return runner


def _wrap_multi_day_atr(
    atr_mult: float,
) -> Callable[[pd.DataFrame, float], Dict[str, Any]]:
    def runner(
        df: pd.DataFrame,
        initial_capital: float,
        name: str | None = None,
        debug: bool = False,
        **kw,
    ) -> Dict[str, Any]:
        out = _mdat.run_multi_day_atr(
            df,
            capital=float(initial_capital),
            risk_pct=float(kw.get("risk_pct", 0.01)),
            atr_mult=float(atr_mult),
            max_hold_days=int(kw.get("max_hold_days", 3)),
        )
        if name:
            out["name"] = name
        return out

    return runner


def register(registry: Dict[str, Callable[..., Any]]):
    """Add additional strategy entries to the shared registry."""
    # Hold-based baselines
    registry["One-Day Hold"] = _wrap_one_day_hold()
    registry["Multi-Day Hold (2d)"] = _wrap_multi_day_hold(2)
    registry["Multi-Day Hold (3d)"] = _wrap_multi_day_hold(3)
    registry["Multi-Day Hold (5d)"] = _wrap_multi_day_hold(5)

    # ATR variants
    registry["ATR No Timer"] = _wrap_atr_no_timer()
    registry["Multi-Day ATR (x1.5)"] = _wrap_multi_day_atr(1.5)

    # Note: core/strategies already registers
    #  - "Multi-Day ATR" (default x1.0)
    #  - "Volume Second Entry"
