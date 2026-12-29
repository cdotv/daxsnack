from __future__ import annotations

import math
from typing import Any, Dict, Mapping, Optional, Tuple

from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import pandas as pd

from core.strategies.vse_deterministic_filters import (
    apply_vse_filter_defaults,
    htf_trend_allows,
    regime_filter_allows,
)
from tools.vse_selection_support import is_biweekly_optimizer_epic

VSE_SETUP_SCORE_BARS = 180
OPTIMIZER_POLICY_VERSION = "v2"
GATE_POLICY_VERSION = "v3"
SETUP_POLICY_VERSION = "v2"
OPTIMIZER_FINALIST_TOP_REFINED = 5
OPTIMIZER_FINALIST_TOP_SWEEP = 3


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except Exception:
        return int(default)


def _safe_float(value: Any, default: float) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else float(default)
    except Exception:
        return float(default)


def _clip01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _score_linear(value: Any, lo: float, hi: float, *, default: float = 0.0) -> float:
    val = _safe_float(value, float(default))
    if hi <= lo:
        return 0.0
    return _clip01((val - float(lo)) / float(hi - lo))


def _score_inverse(
    value: Any, good: float, bad: float, *, default: float = 0.0
) -> float:
    val = _safe_float(value, float(default))
    if bad <= good:
        return 0.0
    return _clip01((float(bad) - val) / float(bad - good))


def _score_log_percent(value: Any, *, floor: float = 0.0, cap: float = 400.0) -> float:
    val = _safe_float(value, 0.0)
    if val <= floor:
        return 0.0
    if cap <= floor:
        return 0.0
    return _clip01(
        math.log1p(max(0.0, val - floor)) / math.log1p(max(1.0, cap - floor))
    )


def _weighted_score(
    components: Mapping[str, Any], weights: Mapping[str, float]
) -> float:
    total = 0.0
    used = 0.0
    for key, weight in weights.items():
        if key not in components:
            continue
        val = _safe_float(components.get(key), 0.0)
        total += float(weight) * val
        used += float(weight)
    if used <= 0.0:
        return 0.0
    return float(total / used)


def _get_metric(
    summary: Mapping[str, Any] | None,
    metrics: Mapping[str, Any] | None,
    *keys: str,
    default: float = 0.0,
) -> float:
    if isinstance(metrics, Mapping):
        for key in keys:
            if metrics.get(key) is not None:
                return _safe_float(metrics.get(key), default)
    if isinstance(summary, Mapping):
        for key in keys:
            if summary.get(key) is not None:
                return _safe_float(summary.get(key), default)
    return float(default)


def normalize_vse_policy_params(params: Mapping[str, Any] | None) -> Dict[str, Any]:
    try:
        return apply_vse_filter_defaults(dict(params or {}), strip_unused=True)
    except Exception:
        return apply_vse_filter_defaults({}, strip_unused=True)


def vse_setup_score_bars(_epic: Any = None) -> int:
    return int(VSE_SETUP_SCORE_BARS)


def optimizer_policy_config(objective: str = "robust") -> Dict[str, Any]:
    objective_norm = str(objective or "robust").strip().lower()
    robust_weights = {
        "median_sharpe": 0.25,
        "beat_frac": 0.15,
        "recent_overlay": 0.10,
        "edge": 0.10,
        "dd_quality": 0.10,
        "mc_quality": 0.10,
        "pos_sharpe_frac": 0.10,
        "annual_return": 0.05,
        "trades": 0.05,
    }
    raw_weights = {
        "raw_sharpe": 0.35,
        "recent_overlay": 0.10,
        "mc_quality": 0.15,
        "annual_return": 0.15,
        "dd_quality": 0.10,
        "trades": 0.05,
        "median_sharpe": 0.10,
    }
    return {
        "version": OPTIMIZER_POLICY_VERSION,
        "objective": objective_norm,
        "min_windows": 6,
        "median_trades_min": 10.0,
        "pos_sharpe_frac_min": 0.70,
        "median_sharpe_min": 1.0,
        "beat_frac_min": 0.55,
        "beat_frac_edge_min": 0.50,
        "median_sharpe_edge_min": 0.10,
        "dd_worst_add_max": 5.0,
        "dd_abs_max": 30.0,
        "mc_min_trades": 12,
        "mc_p05_total_return_min": -15.0,
        "mc_p95_max_dd_max": 25.0,
        "mc_prob_dd_gt_10_max": 0.75,
        "weights": raw_weights if objective_norm == "raw" else robust_weights,
    }


def qualify_optimizer_candidate(
    summary: Mapping[str, Any] | None,
    metrics: Mapping[str, Any] | None,
    *,
    epic: Any = None,
    objective: str = "robust",
    config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = dict(optimizer_policy_config(objective))
    if isinstance(config, Mapping):
        cfg.update(config)
    summary = summary if isinstance(summary, Mapping) else {}
    metrics = metrics if isinstance(metrics, Mapping) else {}
    reasons: list[str] = []
    windows = int(_safe_float(summary.get("windows"), 0.0))
    median_trades = _get_metric(
        summary, metrics, "median_trades", "trades", default=0.0
    )
    pos_sharpe_frac = _get_metric(summary, metrics, "pos_sharpe_frac", default=0.0)
    median_sharpe = _get_metric(
        summary, metrics, "median_sharpe", "sharpe", default=0.0
    )
    beat_frac = _get_metric(summary, metrics, "beat_frac", default=0.0)
    base_median_sharpe = _get_metric(
        summary, metrics, "base_median_sharpe", default=float("nan")
    )
    median_sharpe_edge = (
        float(median_sharpe - base_median_sharpe)
        if math.isfinite(base_median_sharpe)
        else float("nan")
    )
    worst_dd = abs(
        _get_metric(
            summary, metrics, "worst_dd", "max_dd_pct", "max_drawdown_pct", default=0.0
        )
    )
    base_worst_dd = abs(
        _get_metric(summary, metrics, "base_worst_dd", default=float("nan"))
    )
    trades = int(
        round(_get_metric(summary, metrics, "trades", "median_trades", default=0.0))
    )
    mc_p05_total = _get_metric(
        summary, metrics, "mc_p05_total_return_pct", default=float("nan")
    )
    mc_p95_dd = _get_metric(summary, metrics, "mc_p95_max_dd_pct", default=float("nan"))
    mc_prob_dd = _get_metric(summary, metrics, "mc_prob_dd_gt_10", default=float("nan"))
    recent_available = int(_safe_float(summary.get("recent_overlay_available"), 0.0))

    if windows > 0 and windows < int(cfg["min_windows"]):
        reasons.append(f"windows {windows} < {int(cfg['min_windows'])}")
    if median_trades < float(cfg["median_trades_min"]):
        reasons.append(
            f"median_trades {median_trades:.2f} < {float(cfg['median_trades_min']):.2f}"
        )
    if pos_sharpe_frac < float(cfg["pos_sharpe_frac_min"]):
        reasons.append(
            f"pos_sharpe_frac {pos_sharpe_frac:.2f} < {float(cfg['pos_sharpe_frac_min']):.2f}"
        )
    if median_sharpe < float(cfg["median_sharpe_min"]):
        reasons.append(
            f"median_sharpe {median_sharpe:.2f} < {float(cfg['median_sharpe_min']):.2f}"
        )
    if math.isfinite(base_median_sharpe):
        beat_ok = beat_frac >= float(cfg["beat_frac_min"])
        edge_ok = median_sharpe_edge >= float(
            cfg["median_sharpe_edge_min"]
        ) and beat_frac >= float(cfg["beat_frac_edge_min"])
        if not (beat_ok or edge_ok):
            reasons.append(
                "baseline_outperformance "
                f"(beat={beat_frac:.2f}, edge={median_sharpe_edge if math.isfinite(median_sharpe_edge) else 0.0:.2f})"
            )
    if worst_dd > float(cfg["dd_abs_max"]):
        reasons.append(f"worst_dd {worst_dd:.2f} > {float(cfg['dd_abs_max']):.2f}")
    elif math.isfinite(base_worst_dd):
        allowed = min(
            float(cfg["dd_abs_max"]), base_worst_dd + float(cfg["dd_worst_add_max"])
        )
        if worst_dd > allowed:
            reasons.append(f"worst_dd {worst_dd:.2f} > allowed {allowed:.2f}")
    if trades >= int(cfg["mc_min_trades"]):
        if math.isfinite(mc_p05_total) and mc_p05_total < float(
            cfg["mc_p05_total_return_min"]
        ):
            reasons.append(
                f"mc_p05_total_return_pct {mc_p05_total:.2f} < {float(cfg['mc_p05_total_return_min']):.2f}"
            )
        if math.isfinite(mc_p95_dd) and mc_p95_dd > float(cfg["mc_p95_max_dd_max"]):
            reasons.append(
                f"mc_p95_max_dd_pct {mc_p95_dd:.2f} > {float(cfg['mc_p95_max_dd_max']):.2f}"
            )
        if math.isfinite(mc_prob_dd) and mc_prob_dd > float(
            cfg["mc_prob_dd_gt_10_max"]
        ):
            reasons.append(
                f"mc_prob_dd_gt_10 {mc_prob_dd:.2f} > {float(cfg['mc_prob_dd_gt_10_max']):.2f}"
            )
    if recent_available <= 0 and is_biweekly_optimizer_epic(epic):
        reasons.append("recent_overlay_missing_biweekly")

    return {
        "policy_version": str(cfg["version"]),
        "objective": str(cfg["objective"]),
        "passed": len(reasons) == 0,
        "reasons": reasons,
        "windows": windows,
        "median_trades": float(median_trades),
        "median_sharpe": float(median_sharpe),
        "pos_sharpe_frac": float(pos_sharpe_frac),
        "beat_frac": float(beat_frac),
        "median_sharpe_edge": (
            float(median_sharpe_edge) if math.isfinite(median_sharpe_edge) else None
        ),
        "worst_dd_abs": float(worst_dd),
        "recent_overlay_available": int(recent_available),
        "mc_p05_total_return_pct": (
            float(mc_p05_total) if math.isfinite(mc_p05_total) else None
        ),
        "mc_p95_max_dd_pct": float(mc_p95_dd) if math.isfinite(mc_p95_dd) else None,
        "mc_prob_dd_gt_10": float(mc_prob_dd) if math.isfinite(mc_prob_dd) else None,
    }


def score_optimizer_candidate(
    summary: Mapping[str, Any] | None,
    metrics: Mapping[str, Any] | None,
    *,
    epic: Any = None,
    objective: str = "robust",
    config: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    cfg = dict(optimizer_policy_config(objective))
    if isinstance(config, Mapping):
        cfg.update(config)
    summary = summary if isinstance(summary, Mapping) else {}
    metrics = metrics if isinstance(metrics, Mapping) else {}
    median_sharpe = _get_metric(summary, metrics, "median_sharpe", default=0.0)
    raw_sharpe = _get_metric(summary, metrics, "sharpe", default=0.0)
    beat_frac = _get_metric(summary, metrics, "beat_frac", default=0.0)
    recent_score = _get_metric(summary, metrics, "recent_overlay_score", default=-0.5)
    recent_available = int(_safe_float(summary.get("recent_overlay_available"), 0.0))
    base_median_sharpe = _get_metric(
        summary, metrics, "base_median_sharpe", default=0.0
    )
    median_sharpe_edge = max(0.0, float(median_sharpe - base_median_sharpe))
    worst_dd_abs = abs(
        _get_metric(
            summary, metrics, "worst_dd", "max_dd_pct", "max_drawdown_pct", default=0.0
        )
    )
    mc_p05_total = _get_metric(
        summary, metrics, "mc_p05_total_return_pct", default=float("nan")
    )
    mc_p95_dd = _get_metric(summary, metrics, "mc_p95_max_dd_pct", default=float("nan"))
    mc_prob_dd = _get_metric(summary, metrics, "mc_prob_dd_gt_10", default=float("nan"))
    pos_sharpe_frac = _get_metric(summary, metrics, "pos_sharpe_frac", default=0.0)
    ann = _get_metric(
        summary, metrics, "annual_return_pct", "annual_pct", "ann_return", default=0.0
    )
    trades = _get_metric(summary, metrics, "median_trades", "trades", default=0.0)

    mc_parts: list[float] = []
    if math.isfinite(mc_p05_total):
        mc_parts.append(_score_linear(mc_p05_total, -10.0, 25.0))
    if math.isfinite(mc_p95_dd):
        mc_parts.append(_score_inverse(mc_p95_dd, 6.0, 22.0, default=0.0))
    if math.isfinite(mc_prob_dd):
        mc_parts.append(_score_inverse(mc_prob_dd, 0.10, 0.65, default=0.0))
    mc_quality = float(sum(mc_parts) / len(mc_parts)) if mc_parts else 0.5

    components = {
        "median_sharpe": _score_linear(median_sharpe, 1.0, 4.0),
        "raw_sharpe": _score_linear(raw_sharpe, 1.0, 4.0),
        "beat_frac": _score_linear(beat_frac, 0.50, 1.00),
        "recent_overlay": (
            0.35 if recent_available <= 0 else _score_linear(recent_score, -0.25, 1.50)
        ),
        "edge": _score_linear(median_sharpe_edge, 0.0, 0.50),
        "dd_quality": _score_inverse(worst_dd_abs, 2.0, 12.0, default=0.0),
        "mc_quality": mc_quality,
        "pos_sharpe_frac": _score_linear(pos_sharpe_frac, 0.70, 1.00),
        "annual_return": _score_linear(ann, 5.0, 60.0),
        "trades": _score_linear(trades, 10.0, 40.0),
    }
    score = _weighted_score(components, cfg.get("weights") or {})
    return {
        "policy_version": str(cfg["version"]),
        "objective": str(cfg["objective"]),
        "score": float(score),
        "components": components,
    }


def score_gate_combo(
    portfolio_metrics: Mapping[str, Any] | None,
    *,
    mc_summary: Optional[Mapping[str, Any]] = None,
    skipped_entries: int = 0,
    skipped_cap: Optional[int] = None,
) -> Dict[str, Any]:
    portfolio_metrics = (
        portfolio_metrics if isinstance(portfolio_metrics, Mapping) else {}
    )
    mc_summary = mc_summary if isinstance(mc_summary, Mapping) else {}
    sharpe = _safe_float(portfolio_metrics.get("sharpe"), 0.0)
    ann = _safe_float(portfolio_metrics.get("ann_return_pct"), 0.0)
    total = _safe_float(portfolio_metrics.get("total_return_pct"), 0.0)
    mc_p05_total = _safe_float(mc_summary.get("mc_p05_total_return_pct"), 0.0)
    mc_p95_dd = _safe_float(mc_summary.get("mc_p95_max_dd_pct"), 0.0)
    skip_eff = 1.0
    if skipped_cap is not None and int(skipped_cap) > 0:
        skip_eff = _score_inverse(
            float(skipped_entries), 0.0, float(skipped_cap), default=0.0
        )
    components = {
        "sharpe": _score_linear(sharpe, 1.0, 8.0),
        "annual_return": _score_log_percent(ann, floor=0.0, cap=800.0),
        "total_return": _score_log_percent(total, floor=0.0, cap=500.0),
        "mc_p05_total_return": _score_log_percent(mc_p05_total, floor=-10.0, cap=300.0),
        "mc_p95_dd": _score_inverse(mc_p95_dd, 4.0, 12.0, default=0.0),
        "skip_efficiency": skip_eff,
    }
    weights = {
        "sharpe": 0.40,
        "annual_return": 0.20,
        "total_return": 0.05,
        "mc_p05_total_return": 0.15,
        "mc_p95_dd": 0.15,
        "skip_efficiency": 0.05,
    }
    return {
        "policy_version": GATE_POLICY_VERSION,
        "score": _weighted_score(components, weights),
        "components": components,
    }


def score_setup_candidate(candidate: Mapping[str, Any] | None) -> Dict[str, Any]:
    cand = candidate if isinstance(candidate, Mapping) else {}
    scores = cand.get("scores") if isinstance(cand.get("scores"), Mapping) else {}
    raw = cand.get("raw") if isinstance(cand.get("raw"), Mapping) else {}
    sharpe_recent = _safe_float(
        (
            scores.get("sharpe_recent_adjusted")
            if scores.get("sharpe_recent_adjusted") is not None
            else scores.get("sharpe")
        ),
        0.0,
    )
    recent_score = _safe_float(scores.get("recent_overlay_score"), -0.5)
    ann = _safe_float(scores.get("ann_return"), 0.0)
    win_rate = _safe_float(scores.get("win_rate"), 0.0)
    end_capital = _safe_float(raw.get("end_capital"), 10_000.0)
    components = {
        "sharpe_recent_adjusted": _score_linear(sharpe_recent, 2.0, 4.5),
        "recent_overlay": _score_linear(recent_score, -0.25, 1.50),
        "annual_return": _score_linear(ann, 5.0, 80.0),
        "win_rate": _score_linear(win_rate, 0.55, 0.85),
        "end_capital": _score_linear(end_capital, 10_000.0, 12_000.0),
    }
    weights = {
        "sharpe_recent_adjusted": 0.50,
        "recent_overlay": 0.20,
        "annual_return": 0.15,
        "win_rate": 0.10,
        "end_capital": 0.05,
    }
    return {
        "policy_version": SETUP_POLICY_VERSION,
        "score": _weighted_score(components, weights),
        "components": components,
    }


def build_vse_scored_frame(
    df: Optional[pd.DataFrame],
    *,
    score_bars: int,
    warmup_bars: int,
) -> tuple[pd.DataFrame, Optional[pd.Timestamp]]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return pd.DataFrame(), None
    score_n = max(1, _safe_int(score_bars, VSE_SETUP_SCORE_BARS))
    warmup_n = max(0, _safe_int(warmup_bars, 0))
    total_n = max(score_n, score_n + warmup_n)
    use = df.iloc[-min(len(df), total_n) :].copy()
    if use.empty:
        return pd.DataFrame(), None
    if len(use) <= score_n:
        try:
            return use, pd.Timestamp(use.index[0])
        except Exception:
            return use, None
    try:
        start_date = pd.Timestamp(use.index[-score_n])
    except Exception:
        start_date = None
    return use, start_date


def apply_vse_touch_hourly_runtime_if_available(
    epic: str,
    day_df: Optional[pd.DataFrame],
    run_kwargs: Mapping[str, Any] | None,
) -> tuple[Dict[str, Any], bool]:
    out = dict(run_kwargs or {})
    try:
        from tools.vse_touch_confirm_support import (
            apply_vse_touch_confirm_hourly_runtime,
            load_vse_touch_confirm_hourly_runtime,
        )
    except Exception:
        return out, False
    try:
        runtime = load_vse_touch_confirm_hourly_runtime(epic, day_df=day_df)
    except Exception:
        runtime = None
    if runtime is None:
        return out, False
    try:
        return apply_vse_touch_confirm_hourly_runtime(out, runtime), True
    except Exception:
        return out, False


def evaluate_vse_filter_prechecks(
    df: Optional[pd.DataFrame],
    side: Any,
    params: Mapping[str, Any] | None,
    *,
    asof_ts: Any = None,
    htf_allow_when_unknown: bool = True,
) -> tuple[bool, Dict[str, Any], bool, Dict[str, Any]]:
    params_norm = normalize_vse_policy_params(params)
    if not isinstance(df, pd.DataFrame) or df.empty:
        regime_info = {
            "regime_filter_mode": str(params_norm.get("regime_filter_mode", "er")),
            "reason": "no_data",
        }
        htf_info = {
            "htf_filter_mode": str(params_norm.get("htf_filter_mode", "wma200")),
            "reason": "no_data",
        }
        return True, regime_info, bool(htf_allow_when_unknown), htf_info

    if asof_ts is None:
        try:
            asof_ts = df.index[-1]
        except Exception:
            asof_ts = None

    regime_ok, regime_info = regime_filter_allows(
        df,
        side,
        asof_ts=asof_ts,
        mode=params_norm.get("regime_filter_mode"),
        regime_er_window=_safe_int(params_norm.get("regime_er_window", 7), 7),
        regime_er_min=_safe_float(params_norm.get("regime_er_min", 0.25), 0.25),
        adx_period=_safe_int(params_norm.get("adx_period", 14), 14),
        min_adx=_safe_float(params_norm.get("min_adx", 10.0), 10.0),
        wma_period=_safe_int(params_norm.get("wma_period", 60), 60),
        wma_slope_lookback=_safe_int(params_norm.get("wma_slope_lookback", 3), 3),
        min_wma_slope_bps_per_bar=_safe_float(
            params_norm.get("min_wma_slope_bps_per_bar", 2.5),
            2.5,
        ),
        allow_when_unknown=bool(params_norm.get("stoch_side_allow_unknown", False)),
        stoch_side_mode=params_norm.get("stoch_side_mode", "w7"),
        stoch_side_upper=_safe_float(params_norm.get("stoch_side_upper", 80.0), 80.0),
        stoch_side_lower=_safe_float(params_norm.get("stoch_side_lower", 20.0), 20.0),
        stoch_side_direction_mode=params_norm.get(
            "stoch_side_direction_mode", "previous"
        ),
        stoch_side_calc_style=params_norm.get("stoch_side_calc_style", "current"),
    )
    htf_ok, htf_info = htf_trend_allows(
        df,
        side,
        mode=params_norm.get("htf_filter_mode"),
        period=params_norm.get("htf_trend_wma_period"),
        asof_ts=asof_ts,
        allow_when_unknown=bool(htf_allow_when_unknown),
    )
    return bool(regime_ok), dict(regime_info or {}), bool(htf_ok), dict(htf_info or {})
