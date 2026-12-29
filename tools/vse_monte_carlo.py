from __future__ import annotations

import math
from typing import Any, Mapping, Optional, Sequence

from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd

_DEFAULT_TRADE_MC_PATHS = 600
_DEFAULT_TRADE_BLOCK_LEN = 3
_DEFAULT_PORTFOLIO_MC_PATHS = 800
_DEFAULT_PORTFOLIO_BLOCK_LEN = 10


def _safe_float_array(
    values: Sequence[Any] | None, *, scale: float = 1.0
) -> np.ndarray:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return np.asarray([], dtype=float)
    out: list[float] = []
    for value in values:
        try:
            val = float(value)
        except Exception:
            continue
        if not math.isfinite(val):
            continue
        out.append(float(val) * float(scale))
    return np.asarray(out, dtype=float)


def _moving_block_bootstrap_sample(
    values: np.ndarray,
    *,
    block_len: int,
    rng: np.random.Generator,
) -> np.ndarray:
    n = int(values.size)
    if n <= 0:
        return np.asarray([], dtype=float)
    if n == 1:
        return values.copy()
    block = max(1, min(int(block_len), n))
    if block <= 1:
        idx = rng.integers(0, n, size=n, endpoint=False)
        return values[idx]
    starts = rng.integers(
        0, n, size=max(1, int(math.ceil(float(n) / float(block))) + 1), endpoint=False
    )
    out = np.empty(n, dtype=float)
    pos = 0
    for start in starts:
        if pos >= n:
            break
        take = min(block, n - pos)
        src_idx = np.arange(int(start), int(start) + take, dtype=int) % n
        out[pos : pos + take] = values[src_idx]
        pos += take
    if pos < n:
        out[pos:] = values[rng.integers(0, n, size=(n - pos), endpoint=False)]
    return out


def _loss_streak_at_least(returns: np.ndarray, length: int) -> bool:
    if returns.size <= 0 or length <= 0:
        return False
    streak = 0
    for value in returns:
        if float(value) < 0.0:
            streak += 1
            if streak >= length:
                return True
        else:
            streak = 0
    return False


def _max_drawdown_pct(returns: np.ndarray) -> float:
    if returns.size <= 0:
        return 0.0
    eq = np.cumprod(1.0 + returns)
    peak = np.maximum.accumulate(eq)
    drawdown = np.divide(eq, peak, out=np.ones_like(eq), where=peak > 0.0) - 1.0
    try:
        return float(abs(np.min(drawdown)) * 100.0)
    except Exception:
        return 0.0


def _annualize_total_return(
    total_return: float, periods: int, periods_per_year: float
) -> float:
    if periods <= 0 or periods_per_year <= 0.0:
        return 0.0
    growth = 1.0 + float(total_return)
    if growth <= 0.0:
        return -100.0
    years = float(periods) / float(periods_per_year)
    if years <= 0.0:
        return 0.0
    try:
        return (float(growth) ** (1.0 / float(years)) - 1.0) * 100.0
    except Exception:
        return 0.0


def summarize_resampled_paths(
    sampled_returns: np.ndarray,
    *,
    periods_per_year: float,
) -> dict[str, Any]:
    if sampled_returns.ndim != 2 or sampled_returns.size <= 0:
        return {}
    total_returns = np.prod(1.0 + sampled_returns, axis=1) - 1.0
    max_dds = np.asarray(
        [_max_drawdown_pct(path) for path in sampled_returns], dtype=float
    )
    annual_returns = np.asarray(
        [
            _annualize_total_return(
                float(total), sampled_returns.shape[1], periods_per_year
            )
            for total in total_returns
        ],
        dtype=float,
    )
    loss_streak_flags = np.asarray(
        [_loss_streak_at_least(path, 4) for path in sampled_returns],
        dtype=bool,
    )
    prob_dd_gt_10 = float(np.mean(max_dds > 10.0)) if max_dds.size else 0.0
    prob_dd_gt_15 = float(np.mean(max_dds > 15.0)) if max_dds.size else 0.0
    prob_loss_streak_ge_4 = (
        float(np.mean(loss_streak_flags)) if loss_streak_flags.size else 0.0
    )
    return {
        "mc_paths": int(sampled_returns.shape[0]),
        "mc_periods": int(sampled_returns.shape[1]),
        "mc_median_total_return_pct": (
            float(np.median(total_returns) * 100.0) if total_returns.size else 0.0
        ),
        "mc_p05_total_return_pct": (
            float(np.percentile(total_returns, 5.0) * 100.0)
            if total_returns.size
            else 0.0
        ),
        "mc_p95_total_return_pct": (
            float(np.percentile(total_returns, 95.0) * 100.0)
            if total_returns.size
            else 0.0
        ),
        "mc_median_annual_return_pct": (
            float(np.median(annual_returns)) if annual_returns.size else 0.0
        ),
        "mc_p05_annual_return_pct": (
            float(np.percentile(annual_returns, 5.0)) if annual_returns.size else 0.0
        ),
        "mc_p95_max_dd_pct": (
            float(np.percentile(max_dds, 95.0)) if max_dds.size else 0.0
        ),
        "mc_prob_dd_gt_10": prob_dd_gt_10,
        "mc_prob_dd_gt_15": prob_dd_gt_15,
        "mc_prob_loss_streak_ge_4": prob_loss_streak_ge_4,
    }


def resampled_return_paths(
    values: Sequence[Any] | np.ndarray | None,
    *,
    paths: int,
    block_len: int,
    seed: int,
) -> np.ndarray:
    if isinstance(values, np.ndarray):
        arr = values.astype(float, copy=False)
    else:
        arr = _safe_float_array(values, scale=1.0)
    arr = arr[np.isfinite(arr)]
    if arr.size <= 0:
        return np.asarray([], dtype=float).reshape(0, 0)
    rng = np.random.default_rng(int(seed))
    return np.asarray(
        [
            _moving_block_bootstrap_sample(arr, block_len=int(block_len), rng=rng)
            for _ in range(max(1, int(paths)))
        ],
        dtype=float,
    )


def monte_carlo_trade_summary(
    metrics: Mapping[str, Any] | None,
    *,
    paths: int = _DEFAULT_TRADE_MC_PATHS,
    block_len: int = _DEFAULT_TRADE_BLOCK_LEN,
    seed: int = 17,
) -> dict[str, Any]:
    if not isinstance(metrics, Mapping):
        return {}
    source = None
    trade_returns = _safe_float_array(metrics.get("trade_return_pcts"), scale=0.01)
    if trade_returns.size > 0:
        source = "trade_return_pcts"
    else:
        trade_returns = _safe_float_array(metrics.get("trade_r_multiples"), scale=0.01)
        if trade_returns.size > 0:
            source = "trade_r_multiples_proxy"
    if trade_returns.size < 4:
        return {}
    samples = resampled_return_paths(
        trade_returns,
        paths=int(paths),
        block_len=int(block_len),
        seed=int(seed),
    )
    summary = summarize_resampled_paths(samples, periods_per_year=252.0)
    if summary:
        summary["mc_source"] = str(source or "unknown")
        summary["mc_input_count"] = int(trade_returns.size)
        summary["mc_block_len"] = int(max(1, int(block_len)))
    return summary


def monte_carlo_daily_return_summary(
    daily_returns: Sequence[Any] | pd.Series | None,
    *,
    index: Optional[Sequence[Any]] = None,
    paths: int = _DEFAULT_PORTFOLIO_MC_PATHS,
    block_len: int = _DEFAULT_PORTFOLIO_BLOCK_LEN,
    seed: int = 23,
) -> dict[str, Any]:
    if isinstance(daily_returns, pd.Series):
        series = daily_returns.astype(float)
        idx = series.index
        values = series.to_numpy(dtype=float, copy=False)
    else:
        values = _safe_float_array(daily_returns, scale=1.0)
        idx = pd.DatetimeIndex([pd.Timestamp(x) for x in index]) if index else None
    values = values[np.isfinite(values)]
    if values.size < 10:
        return {}
    periods_per_year = 252.0
    if isinstance(idx, pd.DatetimeIndex) and len(idx) >= 2:
        try:
            years = float((pd.Timestamp(idx[-1]) - pd.Timestamp(idx[0])).days) / 365.25
        except Exception:
            years = 0.0
        if years > 0.0:
            periods_per_year = float(values.size) / float(years)
    samples = resampled_return_paths(
        values,
        paths=int(paths),
        block_len=int(block_len),
        seed=int(seed),
    )
    summary = summarize_resampled_paths(samples, periods_per_year=periods_per_year)
    if summary:
        summary["mc_source"] = "daily_returns"
        summary["mc_block_len"] = int(max(1, int(block_len)))
        summary["mc_periods_per_year"] = float(periods_per_year)
    return summary
