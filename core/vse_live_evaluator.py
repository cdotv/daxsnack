"""Low-cost conservative entry gate for the live Volume Second Entry stream."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

from core.strategies import volume_second_entry as strategy


def _side_allowed(direction: int, kwargs: Dict[str, Any]) -> bool:
    side_filter = (
        str(kwargs.get("trade_side") or kwargs.get("side_filter") or "").strip().lower()
    )
    return not (
        (side_filter == "long" and direction < 0)
        or (side_filter == "short" and direction > 0)
    )


def _direction_runs(
    frame: pd.DataFrame, *, enforce_color_swings: bool
) -> List[Tuple[int, int, int]]:
    """Mirror the detector's swing construction without calculating its filters."""
    close = frame["close"].astype(float)
    open_ = frame["open"].astype(float)
    direction = np.sign(close.diff().fillna(0.0)).astype(int).to_numpy(copy=True)

    previous = 0
    for index in range(len(direction)):
        if direction[index] == 0:
            direction[index] = previous
        previous = int(direction[index])

    runs: List[Tuple[int, int, int]] = []
    current_direction = 0
    run_start = 0
    for index, raw_direction in enumerate(direction):
        bar_direction = int(raw_direction)
        if enforce_color_swings and current_direction != 0:
            close_value = float(close.iloc[index])
            open_value = float(open_.iloc[index])
            candle_direction = (
                1
                if close_value > open_value
                else (-1 if close_value < open_value else 0)
            )
            if current_direction > 0 and candle_direction < 0:
                bar_direction = -1
            elif current_direction < 0 and candle_direction > 0:
                bar_direction = 1

        if current_direction == 0 and bar_direction != 0:
            current_direction = bar_direction
            run_start = index
        elif bar_direction != 0 and bar_direction != current_direction:
            runs.append((run_start, index - 1, current_direction))
            current_direction = bar_direction
            run_start = index

    if current_direction != 0:
        runs.append((run_start, len(direction) - 1, current_direction))
    return runs


def live_entry_candidate(df: pd.DataFrame, **kwargs: Any) -> Dict[str, Any]:
    """Return a conservative newest-bar candidate in linear, low-cost time.

    This intentionally checks only conditions that every full-strategy entry must
    satisfy: swing structure, breakout/touch and WMA level. Regime, candle, risk,
    volume and other optional filters can only remove an entry, so they stay in
    the authoritative full strategy run. A false positive merely causes that full
    run; a negative result cannot hide a valid strategy entry.
    """
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {"candidate": False}
    frame = strategy._ensure_datetime_index(strategy._ensure_ohlcv(df))
    if bool(kwargs.get("skip_weekends", False)) and isinstance(
        frame.index, pd.DatetimeIndex
    ):
        frame = frame.loc[pd.DatetimeIndex(frame.index).weekday < 5].copy()
    if len(frame) < 10:
        return {"candidate": False}

    entry_time = frame.index[-1].isoformat()
    override = kwargs.get("entries_override")
    if override is not None:
        try:
            entries = (
                override.reindex(frame.index)
                .fillna(0)
                .astype(float)
                .clip(-1, 1)
                .round()
                .astype("int8")
            )
        except Exception:
            entries = None
        if entries is not None:
            direction = int(entries.iloc[-1])
            if direction == 0 or not _side_allowed(direction, kwargs):
                return {"candidate": False, "entry_time": entry_time}
            return {
                "candidate": True,
                "side": "long" if direction > 0 else "short",
                "entry_time": entry_time,
            }

    runs = _direction_runs(
        frame,
        enforce_color_swings=bool(kwargs.get("enforce_color_swings", False)),
    )
    if len(runs) < 3:
        return {"candidate": False, "entry_time": entry_time}

    first, pullback, current = runs[-3:]
    _first_start, _first_end, first_direction = first
    pullback_start, pullback_end, pullback_direction = pullback
    current_start, current_end, direction = current
    last_index = len(frame) - 1
    if (
        current_end != last_index
        or first_direction == 0
        or pullback_direction == 0
        or direction == 0
        or first_direction != direction
        or pullback_direction != -first_direction
        or not _side_allowed(direction, kwargs)
    ):
        return {"candidate": False, "entry_time": entry_time}

    try:
        period = int(kwargs.get("wma_period", strategy.DEFAULT_WMA_PERIOD))
    except Exception:
        period = strategy.DEFAULT_WMA_PERIOD
    if period <= 0:
        period = strategy.DEFAULT_WMA_PERIOD
    wma_value = float(strategy._wma(frame["close"], period).iloc[-1])
    if not math.isfinite(wma_value):
        return {"candidate": False, "entry_time": entry_time}

    on_touch = bool(kwargs.get("entry_on_touch", False))
    require_break = bool(kwargs.get("require_break_pullback_extreme", False))
    trigger = wma_value
    if require_break:
        if direction > 0:
            pullback_level = float(
                frame["high"].iloc[pullback_start : pullback_end + 1].max()
            )
            trigger = max(pullback_level, wma_value)
            observed = float(
                frame["high"].iloc[-1] if on_touch else frame["close"].iloc[-1]
            )
            crossed = observed > trigger
        else:
            pullback_level = float(
                frame["low"].iloc[pullback_start : pullback_end + 1].min()
            )
            trigger = min(pullback_level, wma_value)
            observed = float(
                frame["low"].iloc[-1] if on_touch else frame["close"].iloc[-1]
            )
            crossed = observed < trigger
    else:
        # Classic timing can only signal on the first bar of the current run.
        if current_start != last_index:
            return {"candidate": False, "entry_time": entry_time}
        observed = float(
            (frame["high"].iloc[-1] if direction > 0 else frame["low"].iloc[-1])
            if on_touch
            else frame["close"].iloc[-1]
        )
        crossed = observed > trigger if direction > 0 else observed < trigger

    if not math.isfinite(trigger) or not math.isfinite(observed) or not crossed:
        return {"candidate": False, "entry_time": entry_time}
    return {
        "candidate": True,
        "side": "long" if direction > 0 else "short",
        "entry_time": entry_time,
        "entry_trigger": float(trigger),
    }
