from __future__ import annotations

from typing import Any, Optional

from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd

from core.management.commands.setup_of_the_day import _load_candles_cache

VSE_TOUCH_CONFIRM_HOURLY_RUNTIME_KIND = "vse_touch_confirm_hourly_runtime_v1"


def _normalize_vse_touch_confirm_hourly_df(
    hourly_df: Optional[pd.DataFrame],
) -> Optional[pd.DataFrame]:
    if (
        hourly_df is None
        or hourly_df.empty
        or not isinstance(hourly_df.index, pd.DatetimeIndex)
    ):
        return None

    use = hourly_df.copy()
    try:
        if use.index.tz is not None:
            use.index = use.index.tz_convert(None)
    except Exception:
        pass
    use = use[~use.index.duplicated(keep="last")].sort_index()
    required_cols = {"open", "high", "low", "close"}
    if not required_cols.issubset(set(use.columns)):
        return None
    # Cached hourly files can contain the currently forming UTC candle.  The
    # execution model is close-confirmed, so research must never inspect it.
    try:
        current_hour_start = pd.Timestamp.utcnow().floor("h").tz_localize(None)
        use = use.loc[use.index < current_hour_start].copy()
    except Exception:
        return None
    return use if not use.empty else None


def _day_df_bounds(
    day_df: Optional[pd.DataFrame],
) -> tuple[Optional[pd.Timestamp], Optional[pd.Timestamp]]:
    if (
        not isinstance(day_df, pd.DataFrame)
        or day_df.empty
        or not isinstance(day_df.index, pd.DatetimeIndex)
    ):
        return None, None
    try:
        day_idx = day_df.index
        if day_idx.tz is not None:
            day_idx = day_idx.tz_convert(None)
        req_start = pd.Timestamp(day_idx.min()).normalize()
        req_end = pd.Timestamp(day_idx.max()).normalize()
        return req_start, req_end
    except Exception:
        return None, None


def _trim_vse_touch_confirm_hourly_df(
    hourly_df: Optional[pd.DataFrame],
    *,
    day_df: Optional[pd.DataFrame] = None,
) -> Optional[pd.DataFrame]:
    use = _normalize_vse_touch_confirm_hourly_df(hourly_df)
    if use is None or use.empty:
        return None

    req_start, req_end = _day_df_bounds(day_df)
    if req_start is not None and req_end is not None:
        try:
            start = req_start - pd.Timedelta(days=1)
            end = req_end + pd.Timedelta(days=2)
            use = use.loc[(use.index >= start) & (use.index < end)].copy()
        except Exception:
            pass
        if req_start is not None and req_end is not None and not use.empty:
            try:
                got_start = pd.Timestamp(use.index.min()).normalize()
                got_end = pd.Timestamp(use.index.max()).normalize()
                if got_start > req_start or got_end < req_end:
                    return None
            except Exception:
                return None
    return use if not use.empty else None


def trim_daily_df_to_touch_hourly_coverage(
    epic: str,
    day_df: pd.DataFrame,
    *,
    max_trailing_bars: int = 1,
) -> tuple[pd.DataFrame, int, Optional[pd.Timestamp]]:
    """Drop a small trailing daily suffix that is newer than cached hourly coverage."""
    if (
        not isinstance(day_df, pd.DataFrame)
        or day_df.empty
        or not isinstance(day_df.index, pd.DatetimeIndex)
    ):
        return day_df, 0, None
    try:
        hourly_df = _load_candles_cache(str(epic).strip().upper(), "HOUR")
    except Exception:
        hourly_df = None
    use = _normalize_vse_touch_confirm_hourly_df(hourly_df)
    if use is None or use.empty:
        return day_df, 0, None
    try:
        last_hourly_day = pd.Timestamp(use.index.max()).normalize()
    except Exception:
        return day_df, 0, None
    try:
        day_idx = day_df.index
        if day_idx.tz is not None:
            day_idx = day_idx.tz_convert(None)
        keep_mask = day_idx.normalize() <= last_hourly_day
    except Exception:
        return day_df, 0, last_hourly_day
    dropped = int(len(day_df) - int(keep_mask.sum()))
    if dropped <= 0:
        return day_df, 0, last_hourly_day
    try:
        max_trailing_i = max(0, int(max_trailing_bars))
    except Exception:
        max_trailing_i = 1
    if dropped > max_trailing_i:
        return day_df, 0, last_hourly_day
    trimmed = day_df.loc[keep_mask].copy()
    return trimmed, dropped, last_hourly_day


def _is_vse_touch_confirm_hourly_runtime(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and obj.get("__kind__") == VSE_TOUCH_CONFIRM_HOURLY_RUNTIME_KIND
        and isinstance(obj.get("by_day"), dict)
    )


def prepare_vse_touch_confirm_hourly_runtime(
    hourly_df: Optional[pd.DataFrame],
) -> Optional[dict[str, Any]]:
    use = _normalize_vse_touch_confirm_hourly_df(hourly_df)
    if use is None or use.empty:
        return None

    use_side = (("close_bid" in use.columns) and ("close_ask" in use.columns)) or (
        ("low_bid" in use.columns) and ("high_ask" in use.columns)
    )
    by_day: dict[Any, dict[str, Any]] = {}
    for day_key, grp in use.groupby(use.index.date):
        if grp is None or grp.empty:
            continue
        open_vals = pd.to_numeric(grp["open"], errors="coerce").to_numpy(
            dtype=float, copy=False
        )
        high_vals = pd.to_numeric(grp["high"], errors="coerce").to_numpy(
            dtype=float, copy=False
        )
        low_vals = pd.to_numeric(grp["low"], errors="coerce").to_numpy(
            dtype=float, copy=False
        )
        close_vals = pd.to_numeric(grp["close"], errors="coerce").to_numpy(
            dtype=float, copy=False
        )
        dir_vals = np.zeros(len(grp), dtype=np.int8)
        finite = np.isfinite(open_vals) & np.isfinite(close_vals)
        dir_vals[finite & (close_vals > open_vals)] = 1
        dir_vals[finite & (close_vals < open_vals)] = -1
        by_day[day_key] = {
            "index": grp.index.to_numpy(copy=False),
            "open": open_vals,
            "high": high_vals,
            "low": low_vals,
            "close": close_vals,
            "dir": dir_vals,
            "low_bid": (
                pd.to_numeric(grp["low_bid"], errors="coerce").to_numpy(
                    dtype=float, copy=False
                )
                if "low_bid" in grp.columns
                else None
            ),
            "high_ask": (
                pd.to_numeric(grp["high_ask"], errors="coerce").to_numpy(
                    dtype=float, copy=False
                )
                if "high_ask" in grp.columns
                else None
            ),
            "close_bid": (
                pd.to_numeric(grp["close_bid"], errors="coerce").to_numpy(
                    dtype=float, copy=False
                )
                if "close_bid" in grp.columns
                else None
            ),
            "close_ask": (
                pd.to_numeric(grp["close_ask"], errors="coerce").to_numpy(
                    dtype=float, copy=False
                )
                if "close_ask" in grp.columns
                else None
            ),
        }
    if not by_day:
        return None

    days_sorted = sorted(by_day.keys())
    return {
        "__kind__": VSE_TOUCH_CONFIRM_HOURLY_RUNTIME_KIND,
        "use_side": bool(use_side),
        "by_day": by_day,
        "start_day": days_sorted[0],
        "end_day": days_sorted[-1],
    }


def slice_vse_touch_confirm_hourly_runtime(
    hourly_source: Any,
    *,
    day_df: Optional[pd.DataFrame] = None,
) -> Optional[dict[str, Any]]:
    req_start, req_end = _day_df_bounds(day_df)

    if _is_vse_touch_confirm_hourly_runtime(hourly_source):
        runtime = hourly_source
        if req_start is None or req_end is None:
            return runtime
        start_day = (req_start - pd.Timedelta(days=1)).date()
        end_day_exclusive = (req_end + pd.Timedelta(days=2)).date()
        by_day_src = runtime.get("by_day") if isinstance(runtime, dict) else None
        if not isinstance(by_day_src, dict):
            return None
        by_day = {
            day_key: payload
            for day_key, payload in by_day_src.items()
            if start_day <= day_key < end_day_exclusive
        }
        if not by_day:
            return None
        days_sorted = sorted(by_day.keys())
        if days_sorted[0] > req_start.date() or days_sorted[-1] < req_end.date():
            return None
        return {
            "__kind__": VSE_TOUCH_CONFIRM_HOURLY_RUNTIME_KIND,
            "use_side": bool(runtime.get("use_side")),
            "by_day": by_day,
            "start_day": days_sorted[0],
            "end_day": days_sorted[-1],
        }

    trimmed = _trim_vse_touch_confirm_hourly_df(hourly_source, day_df=day_df)
    if trimmed is None or trimmed.empty:
        return None
    return prepare_vse_touch_confirm_hourly_runtime(trimmed)


def load_vse_touch_confirm_hourly_df(
    epic: str,
    *,
    day_df: Optional[pd.DataFrame] = None,
) -> Optional[pd.DataFrame]:
    """Load cached hourly candles trimmed to the daily evaluation window."""
    try:
        hourly_df = _load_candles_cache(str(epic).strip().upper(), "HOUR")
    except Exception:
        hourly_df = None
    return _trim_vse_touch_confirm_hourly_df(hourly_df, day_df=day_df)


def load_vse_touch_confirm_hourly_runtime(
    epic: str,
    *,
    day_df: Optional[pd.DataFrame] = None,
) -> Optional[dict[str, Any]]:
    hourly_df = load_vse_touch_confirm_hourly_df(epic, day_df=day_df)
    if hourly_df is None or hourly_df.empty:
        return None
    return prepare_vse_touch_confirm_hourly_runtime(hourly_df)


def apply_vse_touch_confirm_hourly_runtime(
    kw: dict,
    hourly_source: Any,
) -> dict:
    out = dict(kw or {})
    out["entry_on_touch"] = True
    out["entry_touch_confirm_resolution"] = "HOUR"
    out["entry_next_day_hourly"] = True
    out.pop("intraday_runtime", None)
    runtime = slice_vse_touch_confirm_hourly_runtime(hourly_source)
    if runtime is not None:
        out.pop("intraday_df", None)
        out["intraday_runtime"] = runtime
    elif isinstance(hourly_source, pd.DataFrame) and not hourly_source.empty:
        out["intraday_df"] = hourly_source
    return out
