from __future__ import annotations

import hashlib
import itertools
import json
import math
import os
from copy import deepcopy
from statistics import NormalDist
from typing import Any, Dict, Mapping, Optional, Sequence

from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import numpy as np
import pandas as pd

from core.management.commands.setup_of_the_day import (
    _is_crypto_epic,
    _required_history_for_strategy,
)
from core.strategies import get_registry
from core.strategies.vse_deterministic_filters import apply_vse_filter_defaults
from tools.vse_monte_carlo import monte_carlo_trade_summary
from tools.vse_objective import params_cache_key
from tools.vse_selection_support import is_biweekly_optimizer_epic
from tools.vse_touch_confirm_support import (
    apply_vse_touch_confirm_hourly_runtime,
    slice_vse_touch_confirm_hourly_runtime,
)

HERE = os.path.abspath(os.path.dirname(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
MODEL_ACCEPTANCE_PATH = os.path.join(ROOT, "data", "model_acceptance.json")
STATS_POLICY_VERSION = "v4"
# Existing decisions remain readable until their scheduled revalidation.  New
# records identify the warm-started, holdout-only scoring model explicitly.
COMPATIBLE_STATS_POLICY_VERSIONS = frozenset({"v2", "v3", "v4"})
_NORM = NormalDist()

_CRYPTO_CONFIG = {
    "class": "crypto",
    "holdout_days": 84,
    "embargo_days": 7,
    "train_trades_min": 20,
    "holdout_trades_min": 4,
    "train_neff_min": 60.0,
    "holdout_neff_min": 15.0,
    "train_dsr_min": 0.80,
    "holdout_psr_min": 0.60,
    "pbo_max": 0.20,
    "pbo_hard_min_family_count": 4,
    "pbo_hard_min_effective_trials": 1.50,
    "holdout_total_return_min": 0.0,
    "mc_p05_total_return_min": -10.0,
    "mc_p95_max_dd_max": 12.0,
    "proxy_trials": 24.0,
}

_NONCRYPTO_CONFIG = {
    "class": "noncrypto",
    "holdout_days": 126,
    "embargo_days": 10,
    "train_trades_min": 18,
    "holdout_trades_min": 3,
    "train_neff_min": 80.0,
    "holdout_neff_min": 20.0,
    "train_dsr_min": 0.75,
    "holdout_psr_min": 0.55,
    "pbo_max": 0.25,
    "pbo_hard_min_family_count": 4,
    "pbo_hard_min_effective_trials": 1.50,
    "holdout_total_return_min": 0.0,
    "mc_p05_total_return_min": -12.0,
    "mc_p95_max_dd_max": 12.0,
    "proxy_trials": 18.0,
}

_ACCEPTANCE_LOOKUP_RUNTIME_KEYS = {
    "debug",
    "end_leg_intraday_df",
    "entry_touch_confirm_resolution",
    "entry_next_day_hourly",
    "epic",
    "gslo_min_stop_pct",
    "intraday_df",
    "intraday_runtime",
    "risk_pct",
    "symbol",
}


def acceptance_class(epic: Any) -> str:
    return "crypto" if is_biweekly_optimizer_epic(epic) else "noncrypto"


def acceptance_config(epic: Any) -> Dict[str, Any]:
    return dict(
        _CRYPTO_CONFIG if acceptance_class(epic) == "crypto" else _NONCRYPTO_CONFIG
    )


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else float(default)
    except Exception:
        return float(default)


def _clip01(value: Any) -> float:
    return max(0.0, min(1.0, _safe_float(value, 0.0)))


def _score_linear(value: Any, lo: float, hi: float, *, default: float = 0.0) -> float:
    val = _safe_float(value, default)
    if hi <= lo:
        return 0.0
    return _clip01((val - float(lo)) / float(hi - lo))


def _score_inverse(
    value: Any, good: float, bad: float, *, default: float = 0.0
) -> float:
    val = _safe_float(value, default)
    if bad <= good:
        return 0.0
    return _clip01((float(bad) - val) / float(bad - good))


def _ensure_impulse_block_params(params: Mapping[str, Any] | None) -> Dict[str, Any]:
    out = dict(params or {})
    try:
        val = float(out.get("impulse_atr_mult", 0.0) or 0.0)
        if not math.isfinite(val) or val <= 0.0:
            out["impulse_atr_mult"] = 2.0
    except Exception:
        out["impulse_atr_mult"] = 2.0
    try:
        tail = float(out.get("impulse_tail_frac", 0.2) or 0.2)
        if (not math.isfinite(tail)) or tail <= 0.0 or tail >= 1.0:
            out["impulse_tail_frac"] = 0.2
    except Exception:
        out["impulse_tail_frac"] = 0.2
    try:
        cd = int(out.get("impulse_cooldown_bars", 0) or 0)
        if cd <= 0:
            out["impulse_cooldown_bars"] = 1
    except Exception:
        out["impulse_cooldown_bars"] = 1
    return out


def _apply_signal_block_params(
    params: Mapping[str, Any] | None, *, signal_block: bool
) -> Dict[str, Any]:
    out = dict(params or {})
    if signal_block:
        out.setdefault("signal_block_prev_bar_opposite", True)
        out = _ensure_impulse_block_params(out)
    else:
        out["signal_block_prev_bar_opposite"] = False
        out["impulse_atr_mult"] = 0.0
    return out


def build_optimizer_split(
    df: pd.DataFrame | None,
    *,
    epic: Any,
    holdout_days: Optional[int] = None,
    embargo_days: Optional[int] = None,
) -> Dict[str, Any]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {
            "train_df": pd.DataFrame(),
            "holdout_df": pd.DataFrame(),
            "holdout_days": int(holdout_days or 0),
            "embargo_days": int(embargo_days or 0),
            "train_bars": 0,
            "holdout_bars": 0,
        }
    cfg = acceptance_config(epic)
    holdout_n = int(holdout_days if holdout_days is not None else cfg["holdout_days"])
    embargo_n = int(embargo_days if embargo_days is not None else cfg["embargo_days"])
    try:
        last_ts = pd.Timestamp(df.index[-1])
    except Exception:
        last_ts = pd.Timestamp.utcnow()
    holdout_start = last_ts - pd.Timedelta(days=int(holdout_n))
    embargo_start = holdout_start - pd.Timedelta(days=int(embargo_n))
    try:
        train_df = df.loc[df.index < embargo_start].copy()
        holdout_df = df.loc[df.index >= holdout_start].copy()
    except Exception:
        train_df = df.iloc[: -max(1, int(len(df) * 0.2))].copy()
        holdout_df = df.iloc[-max(1, int(len(df) * 0.2)) :].copy()
    return {
        "train_df": train_df,
        "holdout_df": holdout_df,
        "holdout_days": int(holdout_n),
        "embargo_days": int(embargo_n),
        "train_bars": int(len(train_df)),
        "holdout_bars": int(len(holdout_df)),
        "train_start": (
            pd.Timestamp(train_df.index[0]).isoformat()
            if isinstance(train_df, pd.DataFrame) and not train_df.empty
            else None
        ),
        "train_end": (
            pd.Timestamp(train_df.index[-1]).isoformat()
            if isinstance(train_df, pd.DataFrame) and not train_df.empty
            else None
        ),
        "holdout_start": (
            pd.Timestamp(holdout_df.index[0]).isoformat()
            if isinstance(holdout_df, pd.DataFrame) and not holdout_df.empty
            else None
        ),
        "holdout_end": (
            pd.Timestamp(holdout_df.index[-1]).isoformat()
            if isinstance(holdout_df, pd.DataFrame) and not holdout_df.empty
            else None
        ),
    }


def _runner_for_vse(params: Mapping[str, Any] | None):
    reg = get_registry()
    entry = reg.get("Volume Second Entry")
    if entry is None:
        raise RuntimeError("Volume Second Entry not in registry")
    try:
        return entry(**dict(params or {}))
    except TypeError:
        return entry


def _holdout_warmup_requirement(params: Mapping[str, Any] | None) -> int:
    """Use the live history cushion, extended for longer configured lookbacks."""
    kw = apply_vse_filter_defaults(dict(params or {}), strip_unused=True)
    lookbacks = [200 if "wma_period" not in kw else 0, 20]
    for key in (
        "wma_period",
        "htf_trend_wma_period",
        "stop_atr_period",
        "entry_volume_lookback",
        "entry_small_body_lookback",
        "regime_er_window",
    ):
        lookbacks.append(max(0, int(_safe_float(kw.get(key), 0.0))))
    lookbacks.append(
        int(_safe_float(kw.get("wma_period"), 200.0))
        + int(_safe_float(kw.get("wma_slope_lookback"), 0.0))
    )
    lookbacks.append(2 * int(_safe_float(kw.get("adx_period"), 0.0)))
    return max(
        _required_history_for_strategy("Volume Second Entry"), max(lookbacks) + 60
    )


def _score_vse_window(
    result: Mapping[str, Any],
    scored_df: pd.DataFrame,
    *,
    capital: float,
) -> Dict[str, Any]:
    """Remove indicator warm-up from every performance metric, not just trades.

    The runner must have started flat at the scoring boundary.  Fail loudly if
    it ignored that boundary or omitted equity observations: incomplete research
    must not masquerade as a losing strategy and deactivate current overrides.
    """
    out = dict(result)
    index = pd.DatetimeIndex(pd.to_datetime(out.get("equity_index", []), utc=True))
    index = index.tz_convert(None)
    equity = np.asarray(out.get("equity_curve", []), dtype=float)
    if (
        len(index) != len(equity)
        or not len(index)
        or not index.is_unique
        or not index.is_monotonic_increasing
        or index.hasnans
        or not np.isfinite(equity).all()
        or not math.isfinite(capital)
        or capital <= 0.0
    ):
        raise ValueError(
            "VSE scored evaluation requires a complete finite equity curve"
        )
    series = pd.Series(equity, index=index)
    score_index = pd.DatetimeIndex(
        pd.to_datetime(scored_df.index, utc=True)
    ).tz_convert(None)
    start = score_index[0]
    prior = series.loc[series.index < start]
    if not np.allclose(prior.to_numpy(), capital, rtol=0.0, atol=1e-8):
        raise ValueError("VSE runner traded during indicator warm-up")
    entry_times = pd.DatetimeIndex(
        pd.to_datetime(out.get("trade_entry_times", []), utc=True)
    ).tz_convert(None)
    if (
        len(entry_times) != int(out.get("trades", 0) or 0)
        or entry_times.hasnans
        or (entry_times < start).any()
        or (entry_times >= score_index[-1].normalize() + pd.Timedelta(days=1)).any()
    ):
        raise ValueError("VSE scored evaluation contains unscored trade entries")
    scored_equity = series.reindex(score_index)
    if scored_equity.isna().any():
        raise ValueError("VSE scored evaluation is missing scoring-period equity")

    out["equity_index"] = [ts.isoformat() for ts in score_index]
    out["equity_curve"] = scored_equity.tolist()
    # Keep the baseline as metadata, NOT as another daily observation.  Otherwise
    # the first scored day's P&L disappears when pct_change() sees its first row.
    out["equity_initial_capital"] = float(capital)
    out["score_start_date"] = start.isoformat()
    out["score_end_date"] = score_index[-1].isoformat()
    out["score_bars"] = int(len(score_index))
    out["warmup_bars"] = int(len(prior))

    returns = daily_returns_from_result(out)
    mean = float(returns.mean())
    std = float(returns.std(ddof=1)) if len(returns) > 1 else 0.0
    downside = returns.loc[returns < 0.0]
    downside_std = float(downside.std(ddof=1)) if len(downside) > 1 else 0.0
    total = float(scored_equity.iloc[-1]) / float(capital) - 1.0
    growth = 1.0 + total
    try:
        annual = (
            (growth ** (252.0 / len(returns)) - 1.0) * 100.0 if growth > 0 else -100.0
        )
    except OverflowError:
        annual = float("inf")
    with_baseline = np.concatenate(([float(capital)], scored_equity.to_numpy()))
    peaks = np.maximum.accumulate(with_baseline)
    drawdown = with_baseline / peaks - 1.0
    out.update(
        end_capital=float(scored_equity.iloc[-1]),
        total_return=total * 100.0,
        ann_return=float(annual),
        bh_return=(
            (
                float(scored_df["close"].iloc[-1]) / float(scored_df["close"].iloc[0])
                - 1.0
            )
            * 100.0
            if len(scored_df) > 1 and float(scored_df["close"].iloc[0]) > 0.0
            else 0.0
        ),
        sharpe=mean / std * math.sqrt(252.0) if std > 0.0 else 0.0,
        sortino=mean / downside_std * math.sqrt(252.0) if downside_std > 0.0 else 0.0,
        vol_annualized_pct=std * math.sqrt(252.0) * 100.0,
        max_drawdown_pct=float(np.min(drawdown)) * 100.0,
        time_in_market_frac=float(out.get("in_market_bars", 0) or 0) / len(score_index),
    )
    return out


def _vse_scoring_frames(
    df: pd.DataFrame, start_date: pd.Timestamp, *, skip_weekends: bool
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Keep indicator history, and identify the sessions eligible for scoring."""
    df = df.copy()
    df.index = pd.DatetimeIndex(pd.to_datetime(df.index, utc=True)).tz_convert(None)
    if (
        df.index.hasnans
        or not df.index.is_unique
        or not df.index.is_monotonic_increasing
    ):
        raise ValueError("VSE scored evaluation requires ordered, unique daily candles")
    if skip_weekends:
        df = df.loc[df.index.weekday < 5]
    start = pd.Timestamp(start_date)
    if start.tzinfo is not None:
        start = start.tz_convert("UTC").tz_localize(None)
    scored_df = df.loc[df.index >= start]
    if scored_df.empty or pd.isna(start):
        raise ValueError("VSE scoring period is empty or invalid")
    return df, scored_df


def score_vse_from_start(
    result: Mapping[str, Any],
    df: pd.DataFrame,
    *,
    capital: float,
    start_date: pd.Timestamp,
    skip_weekends: bool,
) -> Dict[str, Any]:
    """Score an existing VSE run using the same window rules as the holdout."""
    _, scored_df = _vse_scoring_frames(df, start_date, skip_weekends=skip_weekends)
    return _score_vse_window(result, scored_df, capital=capital)


def run_vse_full_metrics(
    epic: str,
    df: pd.DataFrame,
    params: Mapping[str, Any] | None,
    *,
    capital: float,
    risk: float,
    signal_block: bool,
    touch_hourly_source: Any = None,
    require_touch_hourly: bool = False,
    score_start_date: Optional[pd.Timestamp] = None,
) -> Dict[str, Any]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return {}
    kw = apply_vse_filter_defaults(dict(params or {}), strip_unused=True)
    kw["risk_pct"] = float(risk)
    kw["debug"] = False
    kw["collect_equity_metrics"] = True
    kw["skip_weekends"] = bool(not _is_crypto_epic(epic, None))
    kw["epic"] = epic
    scored_df = df
    if score_start_date is not None:
        df, scored_df = _vse_scoring_frames(
            df, score_start_date, skip_weekends=kw["skip_weekends"]
        )
        kw["start_date"] = scored_df.index[0]
    if require_touch_hourly and touch_hourly_source is None:
        if score_start_date is not None:
            raise ValueError(
                "VSE holdout evaluation is missing required hourly candles"
            )
        return {"evaluation_error": "hourly_touch_confirm_missing"}
    if touch_hourly_source is not None and (
        bool(kw.get("entry_on_touch")) or require_touch_hourly
    ):
        window_touch_runtime = slice_vse_touch_confirm_hourly_runtime(
            # Earlier DAILY candles initialize indicators only.  Requiring
            # hourly coverage for them would unnecessarily shorten the holdout.
            touch_hourly_source,
            day_df=scored_df,
        )
        if window_touch_runtime is None:
            if score_start_date is not None:
                raise ValueError(
                    "VSE holdout hourly candles do not cover the scoring period"
                )
            if require_touch_hourly:
                return {"evaluation_error": "hourly_touch_confirm_window_missing"}
        else:
            if score_start_date is not None and require_touch_hourly:
                covered_days = window_touch_runtime["by_day"]
                if any(day not in covered_days for day in scored_df.index.date):
                    raise ValueError(
                        "VSE holdout has a scored session without hourly candles"
                    )
            kw = apply_vse_touch_confirm_hourly_runtime(kw, window_touch_runtime)
    kw = _apply_signal_block_params(kw, signal_block=bool(signal_block))
    runner = _runner_for_vse(kw)
    try:
        out = runner(df=df, initial_capital=float(capital), **kw)
    except TypeError:
        if score_start_date is not None:
            # A legacy runner without start_date must not silently trade the
            # warm-up period via the positional fallback.
            raise
        out = runner(df, float(capital))
    result = dict(out) if isinstance(out, dict) else {}
    if score_start_date is not None:
        return _score_vse_window(result, scored_df, capital=float(capital))
    return result


def daily_returns_from_result(result: Mapping[str, Any] | None) -> pd.Series:
    if not isinstance(result, Mapping):
        return pd.Series(dtype=float)
    index = result.get("equity_index")
    equity = result.get("equity_curve")
    if not index or not equity or len(index) != len(equity):
        return pd.Series(dtype=float)
    try:
        idx = pd.DatetimeIndex([pd.Timestamp(x) for x in index])
    except Exception:
        idx = pd.RangeIndex(len(equity))
    try:
        series = pd.Series([float(v) for v in equity], index=idx, dtype=float)
    except Exception:
        return pd.Series(dtype=float)
    returns = series.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)
    initial_capital = _safe_float(result.get("equity_initial_capital"), 0.0)
    if initial_capital > 0.0 and not series.empty:
        returns.iloc[0] = float(series.iloc[0]) / initial_capital - 1.0
    if isinstance(returns.index, pd.DatetimeIndex):
        returns = returns.groupby(returns.index.normalize()).sum()
    return returns.astype(float)


def total_return_pct_from_result(result: Mapping[str, Any] | None) -> float:
    rets = daily_returns_from_result(result)
    if rets.empty:
        return 0.0
    try:
        return float(((1.0 + rets).prod() - 1.0) * 100.0)
    except Exception:
        return 0.0


def sample_skew_kurtosis(
    returns: Sequence[Any] | pd.Series | np.ndarray | None,
) -> tuple[float, float]:
    base = returns if returns is not None else []
    arr = np.asarray(pd.Series(base, dtype=float), dtype=float)
    arr = arr[np.isfinite(arr)]
    n = int(arr.size)
    if n < 3:
        return 0.0, 3.0
    mu = float(np.mean(arr))
    centered = arr - mu
    m2 = float(np.mean(centered**2))
    if not math.isfinite(m2) or m2 <= 1e-16:
        return 0.0, 3.0
    m3 = float(np.mean(centered**3))
    m4 = float(np.mean(centered**4))
    skew = m3 / (m2**1.5) if m2 > 0 else 0.0
    kurt = m4 / (m2**2) if m2 > 0 else 3.0
    if not math.isfinite(skew):
        skew = 0.0
    if not math.isfinite(kurt) or kurt <= 0.0:
        kurt = 3.0
    return float(skew), float(kurt)


def effective_sample_size(
    returns: Sequence[Any] | pd.Series | np.ndarray | None,
) -> float:
    base = returns if returns is not None else []
    arr = np.asarray(pd.Series(base, dtype=float), dtype=float)
    arr = arr[np.isfinite(arr)]
    n = int(arr.size)
    if n <= 1:
        return float(n)
    x = arr - float(np.mean(arr))
    var = float(np.dot(x, x) / n)
    if not math.isfinite(var) or var <= 1e-16:
        return float(n)
    max_lag = max(1, min(10, n // 4))
    rho_sum = 0.0
    for lag in range(1, max_lag + 1):
        cov = float(np.dot(x[:-lag], x[lag:]) / (n - lag))
        rho = cov / var if var > 0.0 else 0.0
        if not math.isfinite(rho) or rho <= 0.0:
            break
        rho_sum += (1.0 - (lag / n)) * rho
    neff = float(n) / max(1.0, 1.0 + 2.0 * rho_sum)
    return float(max(1.0, min(float(n), neff)))


def _newey_west_long_run_variance(
    arr: np.ndarray, *, lags: Optional[int] = None
) -> float:
    n = int(arr.size)
    if n <= 1:
        return 0.0
    mu = float(np.mean(arr))
    x = arr - mu
    gamma0 = float(np.dot(x, x) / n)
    if not math.isfinite(gamma0) or gamma0 <= 0.0:
        return max(gamma0, 0.0)
    if lags is None:
        lags = max(1, int(math.floor(4.0 * ((n / 100.0) ** (2.0 / 9.0)))))
    lags = max(1, min(int(lags), n - 1))
    lrv = gamma0
    for lag in range(1, lags + 1):
        weight = 1.0 - (lag / (lags + 1.0))
        cov = float(np.dot(x[:-lag], x[lag:]) / n)
        lrv += 2.0 * weight * cov
    return float(max(lrv, 0.0))


def sharpe_from_returns(
    returns: Sequence[Any] | pd.Series | np.ndarray | None,
    *,
    periods_per_year: float = 252.0,
    annualize: bool = True,
    hac: bool = True,
) -> float:
    base = returns if returns is not None else []
    arr = np.asarray(pd.Series(base, dtype=float), dtype=float)
    arr = arr[np.isfinite(arr)]
    if arr.size <= 1:
        return 0.0
    mu = float(np.mean(arr))
    if hac:
        var = _newey_west_long_run_variance(arr)
    else:
        var = float(np.var(arr))
    if not math.isfinite(var) or var <= 1e-16:
        if mu > 0.0:
            return 10.0 if annualize else 1.0
        if mu < 0.0:
            return -10.0 if annualize else -1.0
        return 0.0
    sr = mu / math.sqrt(var)
    if annualize:
        sr *= math.sqrt(float(periods_per_year))
    return float(sr)


def probabilistic_sharpe_ratio(
    sharpe: float,
    *,
    benchmark: float,
    n_obs: float,
    skew: float,
    kurtosis: float,
) -> float:
    n = float(n_obs or 0.0)
    if n <= 1.0:
        return 0.0
    denom = (
        1.0
        - float(skew) * float(sharpe)
        + ((float(kurtosis) - 1.0) / 4.0) * (float(sharpe) ** 2)
    )
    denom = max(denom, 1e-12)
    z = (
        (float(sharpe) - float(benchmark))
        * math.sqrt(max(n - 1.0, 1.0))
        / math.sqrt(denom)
    )
    return float(_NORM.cdf(z))


def _sharpe_estimator_std(
    sharpe: float, *, n_obs: float, skew: float, kurtosis: float
) -> float:
    n = max(float(n_obs), 2.0)
    denom = (
        1.0
        - float(skew) * float(sharpe)
        + ((float(kurtosis) - 1.0) / 4.0) * (float(sharpe) ** 2)
    )
    denom = max(denom, 1e-12)
    return float(math.sqrt(denom / max(n - 1.0, 1.0)))


def deflated_sharpe_ratio(
    sharpe: float,
    *,
    n_obs: float,
    skew: float,
    kurtosis: float,
    effective_trials: float,
) -> tuple[float, float]:
    trials = max(float(effective_trials), 1.0)
    if trials <= 1.0:
        return (
            probabilistic_sharpe_ratio(
                sharpe,
                benchmark=0.0,
                n_obs=n_obs,
                skew=skew,
                kurtosis=kurtosis,
            ),
            0.0,
        )
    sr_std = _sharpe_estimator_std(sharpe, n_obs=n_obs, skew=skew, kurtosis=kurtosis)
    z1 = _NORM.inv_cdf(max(1e-9, min(1.0 - 1.0 / trials, 1.0 - 1e-9)))
    z2 = _NORM.inv_cdf(max(1e-9, min(1.0 - 1.0 / (trials * math.e), 1.0 - 1e-9)))
    sr_star = float(sr_std * (((1.0 - 0.5772156649) * z1) + (0.5772156649 * z2)))
    dsr = probabilistic_sharpe_ratio(
        sharpe,
        benchmark=sr_star,
        n_obs=n_obs,
        skew=skew,
        kurtosis=kurtosis,
    )
    return float(dsr), float(sr_star)


def effective_trial_count_from_returns(
    return_series_list: Sequence[pd.Series | Sequence[Any]],
) -> float:
    aligned: list[pd.Series] = []
    for item in return_series_list:
        if isinstance(item, pd.Series):
            ser = item.astype(float)
        else:
            ser = pd.Series(item, dtype=float)
        ser = ser.replace([np.inf, -np.inf], np.nan).fillna(0.0)
        if ser.empty:
            continue
        aligned.append(ser)
    if not aligned:
        return 1.0
    frame = pd.concat(aligned, axis=1).fillna(0.0)
    if frame.shape[1] <= 1:
        return 1.0
    corr = np.asarray(frame.corr().fillna(0.0), dtype=float)
    if corr.ndim != 2 or corr.shape[0] != corr.shape[1]:
        return float(frame.shape[1])
    try:
        eig = np.linalg.eigvalsh(corr)
    except Exception:
        return float(frame.shape[1])
    eig = np.clip(eig, 0.0, None)
    total = float(np.sum(eig))
    if total <= 0.0:
        return float(frame.shape[1])
    probs = eig / total
    entropy = float(-np.sum([p * math.log(p) for p in probs if p > 0.0]))
    eff = math.exp(entropy)
    return float(max(1.0, min(float(frame.shape[1]), eff)))


def cscv_pbo(
    return_series_list: Sequence[pd.Series | Sequence[Any]], *, n_slices: int = 8
) -> Dict[str, Any]:
    aligned: list[pd.Series] = []
    for item in return_series_list:
        if isinstance(item, pd.Series):
            ser = item.astype(float)
        else:
            ser = pd.Series(item, dtype=float)
        ser = ser.replace([np.inf, -np.inf], np.nan).fillna(0.0)
        if ser.empty:
            continue
        aligned.append(ser)
    if len(aligned) < 2:
        return {"pbo": None, "combos": 0, "lambda_median": None}
    frame = pd.concat(aligned, axis=1).fillna(0.0)
    t, n = frame.shape
    if t < 40 or n < 2:
        return {"pbo": None, "combos": 0, "lambda_median": None}
    slices = int(max(4, min(int(n_slices), t // 10)))
    if slices % 2 == 1:
        slices -= 1
    if slices < 4:
        return {"pbo": None, "combos": 0, "lambda_median": None}
    blocks = np.array_split(np.arange(t), slices)
    block_ids = list(range(slices))
    lambda_vals: list[float] = []
    for combo in itertools.combinations(block_ids, slices // 2):
        is_idx = np.concatenate([blocks[i] for i in combo])
        oos_idx = np.concatenate([blocks[i] for i in block_ids if i not in combo])
        if is_idx.size < 10 or oos_idx.size < 10:
            continue
        is_scores = [
            sharpe_from_returns(frame.iloc[is_idx, j], annualize=False, hac=True)
            for j in range(n)
        ]
        best_j = int(np.argmax(is_scores))
        oos_scores = np.asarray(
            [
                sharpe_from_returns(frame.iloc[oos_idx, j], annualize=False, hac=True)
                for j in range(n)
            ],
            dtype=float,
        )
        order = np.argsort(oos_scores)
        rank_pos = int(np.where(order == best_j)[0][0]) + 1
        lam = float(rank_pos) / float(n + 1)
        lambda_vals.append(lam)
    if not lambda_vals:
        return {"pbo": None, "combos": 0, "lambda_median": None}
    pbo = float(sum(1 for lam in lambda_vals if lam <= 0.5) / len(lambda_vals))
    return {
        "pbo": pbo,
        "combos": int(len(lambda_vals)),
        "lambda_median": float(np.median(np.asarray(lambda_vals, dtype=float))),
    }


def simplicity_score(params: Mapping[str, Any] | None) -> float:
    p = apply_vse_filter_defaults(dict(params or {}), strip_unused=True)
    complexity = 0.0
    if str(p.get("htf_filter_mode") or "off").strip().lower() != "off":
        complexity += 1.5
    regime = str(p.get("regime_filter_mode") or "er").strip().lower()
    if regime not in {"er", "off"}:
        complexity += 1.5
    if bool(p.get("entry_requires_wick_bias")):
        complexity += 1.0
    if bool(p.get("entry_requires_small_body")):
        complexity += 1.0
    if bool(p.get("enforce_color_swings")):
        complexity += 1.0
    if bool(p.get("trailing_stop_extreme")):
        complexity += 1.0
    if bool(p.get("disable_min_first_swing")):
        complexity += 1.0
    if float(p.get("entry_min_pullback_retrace_pct", 0.0) or 0.0) > 0.0:
        complexity += 0.5
    if str(p.get("entry_volume_filter_mode") or "none").strip().lower() != "none":
        complexity += 0.75
    return float(_score_inverse(complexity, 2.0, 9.0, default=0.0))


def params_hash(params: Mapping[str, Any] | None) -> str:
    key = params_cache_key(
        apply_vse_filter_defaults(dict(params or {}), strip_unused=True)
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def acceptance_lookup_hash(params: Mapping[str, Any] | None) -> str:
    lookup = dict(params or {})
    for key in _ACCEPTANCE_LOOKUP_RUNTIME_KEYS:
        lookup.pop(key, None)
    return params_hash(lookup)


def _jsonable_acceptance_record(record: Mapping[str, Any] | None) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in dict(record or {}).items():
        if key.startswith("_"):
            continue
        if isinstance(value, (str, int, float, bool)) or value is None:
            out[key] = value
        elif isinstance(value, Mapping):
            out[key] = _jsonable_acceptance_record(value)
        elif isinstance(value, list):
            clean = []
            for item in value:
                if isinstance(item, Mapping):
                    clean.append(_jsonable_acceptance_record(item))
                elif isinstance(item, (str, int, float, bool)) or item is None:
                    clean.append(item)
            out[key] = clean
    return out


def load_model_acceptance(path: str = MODEL_ACCEPTANCE_PATH) -> Dict[str, Any]:
    try:
        if not os.path.exists(path) or os.path.getsize(path) <= 0:
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_model_acceptance_record(
    epic: str,
    params: Mapping[str, Any] | None,
    record: Mapping[str, Any] | None,
    *,
    path: str = MODEL_ACCEPTANCE_PATH,
) -> None:
    data = load_model_acceptance(path)
    data.setdefault("version", STATS_POLICY_VERSION)
    data["generated_at"] = pd.Timestamp.utcnow().isoformat()
    data.setdefault("records", {})
    rec = _jsonable_acceptance_record(record)
    rec["params_hash"] = params_hash(params)
    rec["epic"] = str(epic or "").upper()
    data["records"][str(epic or "").upper()] = rec
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=False)
        f.write("\n")


def get_model_acceptance_record(
    epic: str,
    params: Mapping[str, Any] | None,
    *,
    path: str = MODEL_ACCEPTANCE_PATH,
) -> Optional[Dict[str, Any]]:
    data = load_model_acceptance(path)
    records = data.get("records")
    if not isinstance(records, Mapping):
        return None
    rec = records.get(str(epic or "").upper())
    if not isinstance(rec, Mapping):
        return None
    rec_version = str(rec.get("stats_policy_version") or "")
    if rec_version not in COMPATIBLE_STATS_POLICY_VERSIONS:
        return None
    if str(rec.get("params_hash") or "") != acceptance_lookup_hash(params):
        return None
    return dict(rec)


def build_stat_profile(
    epic: str,
    df: pd.DataFrame,
    params: Mapping[str, Any] | None,
    *,
    capital: float,
    risk: float,
    signal_block: bool,
    days_window: Optional[int] = None,
    holdout_days: Optional[int] = None,
    embargo_days: Optional[int] = None,
    touch_hourly_source: Any = None,
    require_touch_hourly: bool = False,
    search_effective_trials: Optional[float] = None,
    search_family_count: Optional[int] = None,
    pbo: Optional[float] = None,
    pbo_combos: int = 0,
    proxy_mode: bool = False,
) -> Dict[str, Any]:
    cfg = acceptance_config(epic)
    work_df = (
        df.tail(int(days_window)).copy()
        if (days_window and len(df) > int(days_window))
        else df.copy()
    )
    split = build_optimizer_split(
        work_df, epic=epic, holdout_days=holdout_days, embargo_days=embargo_days
    )
    train_df = split.get("train_df")
    holdout_df = split.get("holdout_df")
    warmup_required = _holdout_warmup_requirement(params)
    holdout_context = work_df
    if isinstance(holdout_df, pd.DataFrame) and not holdout_df.empty:
        # If callers supplied history older than days_window, it is still valid
        # indicator context, but must not extend either scored partition.
        holdout_context = df.loc[df.index <= holdout_df.index[-1]].copy()
        history = holdout_context.loc[holdout_context.index < holdout_df.index[0]]
        if not _is_crypto_epic(epic, None):
            history = history.loc[history.index.weekday < 5]
        if len(history) < warmup_required:
            # An unavailable evaluation is not evidence of a failing strategy.
            # Abort before any caller can persist synthetic zero-trade failures.
            raise ValueError(
                f"{epic}: insufficient daily holdout warm-up history "
                f"({len(history)} bars, need {warmup_required}); provide earlier daily candles"
            )
    train_out = (
        run_vse_full_metrics(
            epic,
            train_df,
            params,
            capital=float(capital),
            risk=float(risk),
            signal_block=bool(signal_block),
            touch_hourly_source=touch_hourly_source,
            require_touch_hourly=bool(require_touch_hourly),
        )
        if isinstance(train_df, pd.DataFrame) and not train_df.empty
        else {}
    )
    if train_out.get("evaluation_error"):
        raise ValueError(
            f"{epic}: training evaluation unavailable: {train_out['evaluation_error']}"
        )
    holdout_out = (
        run_vse_full_metrics(
            epic,
            # Preserve all available earlier daily context,
            # including embargo candles as inputs only.  Training/selection
            # still uses train_df exclusively; no warm-up positions are opened.
            holdout_context,
            params,
            capital=float(capital),
            risk=float(risk),
            signal_block=bool(signal_block),
            touch_hourly_source=touch_hourly_source,
            require_touch_hourly=bool(require_touch_hourly),
            score_start_date=pd.Timestamp(holdout_df.index[0]),
        )
        if isinstance(holdout_df, pd.DataFrame) and not holdout_df.empty
        else {}
    )
    train_returns = daily_returns_from_result(train_out)
    holdout_returns = daily_returns_from_result(holdout_out)
    train_neff = effective_sample_size(train_returns)
    holdout_neff = effective_sample_size(holdout_returns)
    train_sr_period = sharpe_from_returns(train_returns, annualize=False, hac=True)
    holdout_sr_period = sharpe_from_returns(holdout_returns, annualize=False, hac=True)
    train_sr_annual = sharpe_from_returns(train_returns, annualize=True, hac=True)
    holdout_sr_annual = sharpe_from_returns(holdout_returns, annualize=True, hac=True)
    train_skew, train_kurt = sample_skew_kurtosis(train_returns)
    holdout_skew, holdout_kurt = sample_skew_kurtosis(holdout_returns)
    trial_count = float(
        search_effective_trials
        if search_effective_trials is not None
        else cfg["proxy_trials"]
    )
    holdout_psr = probabilistic_sharpe_ratio(
        holdout_sr_period,
        benchmark=0.0,
        n_obs=holdout_neff,
        skew=holdout_skew,
        kurtosis=holdout_kurt,
    )
    mc_summary = monte_carlo_trade_summary(train_out)
    holdout_total_return = total_return_pct_from_result(holdout_out)
    train_trades = int(train_out.get("trades", 0) or 0)
    holdout_trades = int(holdout_out.get("trades", 0) or 0)
    profile: Dict[str, Any] = {
        "stats_policy_version": STATS_POLICY_VERSION,
        "acceptance_class": cfg["class"],
        "days_window": int(days_window) if days_window is not None else None,
        "proxy_mode": bool(proxy_mode),
        "params_hash": params_hash(params),
        "passed": False,
        "reasons": [],
        "split": {
            k: v for k, v in split.items() if k not in {"train_df", "holdout_df"}
        },
        "train": {
            "trades": train_trades,
            "daily_obs": int(len(train_returns)),
            "effective_n": float(train_neff),
            "sharpe_hac_period": float(train_sr_period),
            "sharpe_hac_annual": float(train_sr_annual),
            "skew": float(train_skew),
            "kurtosis": float(train_kurt),
        },
        "holdout": {
            "evaluation_mode": "daily_warmup_scored_holdout_v1",
            "warmup_bars": int(holdout_out.get("warmup_bars", 0) or 0),
            "warmup_required": int(warmup_required),
            "trades": holdout_trades,
            "daily_obs": int(len(holdout_returns)),
            "effective_n": float(holdout_neff),
            "sharpe_hac_period": float(holdout_sr_period),
            "sharpe_hac_annual": float(holdout_sr_annual),
            "psr": float(holdout_psr),
            "total_return_pct": float(holdout_total_return),
            "skew": float(holdout_skew),
            "kurtosis": float(holdout_kurt),
        },
        "search": {
            "effective_trials": float(trial_count),
            "pbo": (
                float(pbo) if pbo is not None and math.isfinite(float(pbo)) else None
            ),
            "pbo_combos": int(pbo_combos or 0),
        },
        "mc": dict(mc_summary or {}),
        "simplicity_score": simplicity_score(params),
        "evaluation_error": (
            train_out.get("evaluation_error") or holdout_out.get("evaluation_error")
        ),
    }
    profile["_train_returns"] = train_returns
    profile["_holdout_returns"] = holdout_returns
    return finalize_stat_profile(
        profile,
        search_effective_trials=trial_count,
        search_family_count=search_family_count,
        pbo=pbo,
        pbo_combos=pbo_combos,
        proxy_mode=proxy_mode,
    )


def finalize_stat_profile(
    profile: Mapping[str, Any] | None,
    *,
    search_effective_trials: Optional[float] = None,
    search_family_count: Optional[int] = None,
    pbo: Optional[float] = None,
    pbo_combos: int = 0,
    proxy_mode: Optional[bool] = None,
) -> Dict[str, Any]:
    prof = deepcopy(dict(profile or {}))
    if prof.get("acceptance_class") == "crypto":
        cfg = dict(_CRYPTO_CONFIG)
    else:
        cfg = dict(_NONCRYPTO_CONFIG)
    train = prof.get("train") if isinstance(prof.get("train"), Mapping) else {}
    holdout = prof.get("holdout") if isinstance(prof.get("holdout"), Mapping) else {}
    mc = prof.get("mc") if isinstance(prof.get("mc"), Mapping) else {}
    trial_count = float(
        search_effective_trials
        if search_effective_trials is not None
        else prof.get("search", {}).get("effective_trials") or cfg["proxy_trials"]
    )
    family_count = int(
        _safe_float(
            (
                search_family_count
                if search_family_count is not None
                else prof.get("search", {}).get("family_count")
            ),
            0.0,
        )
    )
    train_dsr, dsr_benchmark = deflated_sharpe_ratio(
        _safe_float(train.get("sharpe_hac_period"), 0.0),
        n_obs=_safe_float(train.get("effective_n"), 0.0),
        skew=_safe_float(train.get("skew"), 0.0),
        kurtosis=_safe_float(train.get("kurtosis"), 3.0),
        effective_trials=trial_count,
    )
    holdout_psr = probabilistic_sharpe_ratio(
        _safe_float(holdout.get("sharpe_hac_period"), 0.0),
        benchmark=0.0,
        n_obs=_safe_float(holdout.get("effective_n"), 0.0),
        skew=_safe_float(holdout.get("skew"), 0.0),
        kurtosis=_safe_float(holdout.get("kurtosis"), 3.0),
    )
    reasons: list[str] = []
    if prof.get("evaluation_error"):
        reasons.append(str(prof.get("evaluation_error")))
    train_trades = int(_safe_float(train.get("trades"), 0.0))
    holdout_trades = int(_safe_float(holdout.get("trades"), 0.0))
    train_neff = _safe_float(train.get("effective_n"), 0.0)
    holdout_neff = _safe_float(holdout.get("effective_n"), 0.0)
    holdout_total_return = _safe_float(holdout.get("total_return_pct"), 0.0)
    if train_trades < int(cfg["train_trades_min"]):
        reasons.append(f"train_trades {train_trades} < {int(cfg['train_trades_min'])}")
    if holdout_trades < int(cfg["holdout_trades_min"]):
        reasons.append(
            f"holdout_trades {holdout_trades} < {int(cfg['holdout_trades_min'])}"
        )
    if train_neff < float(cfg["train_neff_min"]):
        reasons.append(
            f"train_neff {train_neff:.1f} < {float(cfg['train_neff_min']):.1f}"
        )
    if holdout_neff < float(cfg["holdout_neff_min"]):
        reasons.append(
            f"holdout_neff {holdout_neff:.1f} < {float(cfg['holdout_neff_min']):.1f}"
        )
    if train_dsr < float(cfg["train_dsr_min"]):
        reasons.append(f"train_dsr {train_dsr:.3f} < {float(cfg['train_dsr_min']):.3f}")
    if holdout_psr < float(cfg["holdout_psr_min"]):
        reasons.append(
            f"holdout_psr {holdout_psr:.3f} < {float(cfg['holdout_psr_min']):.3f}"
        )
    if holdout_total_return <= float(cfg["holdout_total_return_min"]):
        reasons.append(
            f"holdout_total_return_pct {holdout_total_return:.2f} <= {float(cfg['holdout_total_return_min']):.2f}"
        )
    mc_p05 = _safe_float(mc.get("mc_p05_total_return_pct"), 0.0)
    mc_p95 = _safe_float(mc.get("mc_p95_max_dd_pct"), 0.0)
    if mc and mc_p05 < float(cfg["mc_p05_total_return_min"]):
        reasons.append(
            f"mc_p05_total_return_pct {mc_p05:.2f} < {float(cfg['mc_p05_total_return_min']):.2f}"
        )
    if mc and mc_p95 > float(cfg["mc_p95_max_dd_max"]):
        reasons.append(
            f"mc_p95_max_dd_pct {mc_p95:.2f} > {float(cfg['mc_p95_max_dd_max']):.2f}"
        )
    pbo_limit = float(cfg["pbo_max"])
    pbo_hard_enforced = bool(
        pbo is not None
        and math.isfinite(float(pbo))
        and int(pbo_combos or prof.get("search", {}).get("pbo_combos") or 0) > 0
        and family_count >= int(cfg["pbo_hard_min_family_count"])
        and trial_count >= float(cfg["pbo_hard_min_effective_trials"])
    )
    if pbo_hard_enforced and float(pbo) > pbo_limit:
        reasons.append(f"pbo {float(pbo):.3f} > {pbo_limit:.3f}")
    prof["passed"] = len(reasons) == 0
    prof["reasons"] = reasons
    prof["proxy_mode"] = (
        bool(prof.get("proxy_mode")) if proxy_mode is None else bool(proxy_mode)
    )
    prof.setdefault("search", {})
    if isinstance(prof["search"], dict):
        prof["search"]["effective_trials"] = float(trial_count)
        prof["search"]["family_count"] = int(family_count)
        prof["search"]["pbo"] = (
            float(pbo) if pbo is not None and math.isfinite(float(pbo)) else None
        )
        prof["search"]["pbo_combos"] = int(
            pbo_combos or prof["search"].get("pbo_combos") or 0
        )
        prof["search"]["pbo_enforced"] = bool(pbo_hard_enforced)
    if isinstance(prof.get("train"), dict):
        prof["train"]["dsr"] = float(train_dsr)
        prof["train"]["dsr_benchmark"] = float(dsr_benchmark)
    if isinstance(prof.get("holdout"), dict):
        prof["holdout"]["psr"] = float(holdout_psr)
    return prof


def score_statistical_acceptance(
    profile: Mapping[str, Any] | None, *, base_policy_score: float = 0.0
) -> Dict[str, Any]:
    prof = profile if isinstance(profile, Mapping) else {}
    train = prof.get("train") if isinstance(prof.get("train"), Mapping) else {}
    holdout = prof.get("holdout") if isinstance(prof.get("holdout"), Mapping) else {}
    mc = prof.get("mc") if isinstance(prof.get("mc"), Mapping) else {}
    search = prof.get("search") if isinstance(prof.get("search"), Mapping) else {}
    pbo_val_raw = search.get("pbo")
    if pbo_val_raw is None:
        pbo_quality = 0.5
    else:
        pbo_quality = _score_inverse(pbo_val_raw, 0.10, 0.60, default=0.0)
        if not bool(search.get("pbo_enforced")):
            # Clone-heavy finalist banks still carry information, but should not
            # dominate the score as if they were fully independent model sets.
            pbo_quality = 0.35 + (0.65 * pbo_quality)
    components = {
        "policy_score": _clip01(base_policy_score),
        "train_dsr": _score_linear(train.get("dsr"), 0.55, 0.95),
        "holdout_psr": _score_linear(holdout.get("psr"), 0.50, 0.90),
        "mc_quality": (
            0.5 * _score_linear(mc.get("mc_p05_total_return_pct"), -15.0, 20.0)
            + 0.5 * _score_inverse(mc.get("mc_p95_max_dd_pct"), 5.0, 20.0, default=0.0)
        ),
        "pbo_quality": pbo_quality,
        "simplicity": _safe_float(prof.get("simplicity_score"), 0.0),
    }
    weights = {
        "policy_score": 0.27,
        "train_dsr": 0.23,
        "holdout_psr": 0.20,
        "mc_quality": 0.12,
        "pbo_quality": 0.10,
        "simplicity": 0.08,
    }
    total = 0.0
    used = 0.0
    for key, weight in weights.items():
        total += float(weight) * _safe_float(components.get(key), 0.0)
        used += float(weight)
    return {
        "score": float(total / used) if used > 0.0 else 0.0,
        "components": components,
    }


def acceptance_record_for_json(
    profile: Mapping[str, Any] | None, *, base_policy_score: float = 0.0
) -> Dict[str, Any]:
    prof = deepcopy(dict(profile or {}))
    prof.pop("_train_returns", None)
    prof.pop("_holdout_returns", None)
    prof["acceptance_score"] = score_statistical_acceptance(
        prof, base_policy_score=base_policy_score
    )
    return _jsonable_acceptance_record(prof)
