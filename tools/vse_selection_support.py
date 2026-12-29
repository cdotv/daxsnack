from __future__ import annotations

import math
import re
from typing import Any, Callable, Dict, Mapping, Sequence, Tuple

from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import pandas as pd

from core.strategies.vse_deterministic_filters import apply_vse_filter_defaults

_CRYPTO_EPICS = {
    "BTCUSD",
    "BTCGBP",
    "BTCEUR",
    "UNIUSD",
    "DOGEUSD",
    "ETHUSD",
    "ETHGBP",
    "ETHEUR",
    "DOTUSD",
    "SOLUSD",
    "XRPUSD",
}

_BIWEEKLY_OPT_EPICS = {
    "BTCUSD",
    "UNIUSD",
    "DOGEUSD",
    "ETHUSD",
    "SOLUSD",
    "XRPUSD",
}

_TOUCH_PEN_CAP = 0.30
_TOUCH_PEN_VOL_NONE = 0.12
_TOUCH_PEN_ADX_MAX = 0.08
_TOUCH_PEN_SLOPE_OFF = 0.10
_TOUCH_PEN_SLOPE_SOFT_MAX = 0.05
_TOUCH_PEN_IMPULSE_OFF = 0.06
_TOUCH_PEN_FIRST_SWING_DISABLED = 0.08

_RECENT_SHORT_WEIGHT = 0.65
_RECENT_MEDIUM_WEIGHT = 0.35
_RECENT_SHORT_MIN_TRADES = 3
_RECENT_MEDIUM_MIN_TRADES = 5
_RECENT_SHARPE_MIN = 2.0
_SLOW_RECENT_SHORT_DAYS = 63
_SLOW_RECENT_MEDIUM_DAYS = 126
_RECENT_CLUSTER_GAP_DAYS = 3.0
_RECENT_SETUP_SHARPE_WEIGHT = 0.25
_RECENT_SETUP_WEAK_SHARPE_PENALTY_WEIGHT = 0.20
_RECENT_CRYPTO_SHORT_TRADE_SOFT_CAP = 4
_RECENT_CRYPTO_MEDIUM_TRADE_SOFT_CAP = 8
_RECENT_BEHAVIOR_CAP = 0.25
_RECENT_SETUP_MISSING_PENALTY = 0.10
_RECENT_SETUP_MISSING_PENALTY_MONTHLY = 0.75
_RECENT_SETUP_FULL_COVERAGE_MIN = 0.999
_RECENT_SETUP_SHORT_LOSS_RATE_HARD = 0.75
_RECENT_SETUP_CLUSTER_LOSS_RATE_HARD = 0.60
_RECENT_SETUP_CLUSTER_MIN_TRADES = 4
_LAST_WINDOW_RE = re.compile(r"^last_(\d+)$")
_ROLL_WINDOW_RE = re.compile(r"^roll_(\d+)_(\d+)$")


def _safe_num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else float(default)
    except Exception:
        return float(default)


def normalize_epic(epic: Any) -> str:
    try:
        return str(epic or "").strip().upper()
    except Exception:
        return ""


def is_crypto_epic(epic: Any) -> bool:
    return normalize_epic(epic) in _CRYPTO_EPICS


def is_biweekly_optimizer_epic(epic: Any) -> bool:
    return normalize_epic(epic) in _BIWEEKLY_OPT_EPICS


def recent_overlay_window_days(epic: Any) -> Tuple[int, int]:
    epic_key = normalize_epic(epic)
    if epic_key in _BIWEEKLY_OPT_EPICS:
        return 42, 84
    return _SLOW_RECENT_SHORT_DAYS, _SLOW_RECENT_MEDIUM_DAYS


def effective_min_first_swing(params: Mapping[str, Any] | None) -> int:
    if not isinstance(params, Mapping):
        return 2
    if bool(params.get("disable_min_first_swing")):
        return 1
    try:
        out = int(params.get("min_first_swing", 2) or 2)
    except Exception:
        out = 2
    return max(1, out)


def first_swing_profile_dict(min_first_swing: Any) -> Dict[str, Any]:
    try:
        val = int(min_first_swing)
    except Exception:
        val = 2
    val = max(1, val)
    if val <= 1:
        return {"disable_min_first_swing": True, "min_first_swing": 1}
    return {"disable_min_first_swing": False, "min_first_swing": int(val)}


def first_swing_profiles(
    params: Mapping[str, Any] | None,
    *,
    exhaustive: bool = False,
) -> list[Dict[str, Any]]:
    del exhaustive  # reserved for future differentiation
    vals = [effective_min_first_swing(params), 1, 2, 3, 4]
    out: list[Dict[str, Any]] = []
    seen: set[tuple[Any, Any]] = set()
    for val in vals:
        profile = first_swing_profile_dict(val)
        key = (
            bool(profile.get("disable_min_first_swing")),
            int(profile.get("min_first_swing", 1) or 1),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(profile)
    return out


def robust_window_recency_weights(
    labels: Sequence[Any], total_bars: int
) -> list[float]:
    total = max(int(total_bars or 0), 1)
    ranked: list[tuple[int, tuple[int, int, int]]] = []
    for idx, label_obj in enumerate(labels):
        label = str(label_obj or "")
        length = total
        end = total
        kind = 0
        m_last = _LAST_WINDOW_RE.match(label)
        m_roll = _ROLL_WINDOW_RE.match(label)
        if m_roll:
            try:
                start = int(m_roll.group(1))
                end = int(m_roll.group(2))
                length = max(1, end - start)
                kind = 1
            except Exception:
                end = total
                length = total
                kind = -1
        elif m_last:
            try:
                length = max(1, int(m_last.group(1)))
                end = total
                kind = 2
            except Exception:
                end = total
                length = total
                kind = -1
        elif label == "all":
            end = total
            length = total
            kind = -2
        ranked.append((idx, (int(end), -int(length), int(kind))))

    ranked.sort(key=lambda item: (item[1][0], item[1][1], item[1][2], item[0]))
    weights = [1.0] * len(ranked)
    for rank, (idx, _) in enumerate(ranked, start=1):
        weights[idx] = float(rank)
    return weights


def weighted_mean(values: Sequence[Any], weights: Sequence[Any]) -> float:
    vals: list[float] = []
    wts: list[float] = []
    for value, weight in zip(values, weights):
        try:
            v = float(value)
            w = float(weight)
        except Exception:
            continue
        if not math.isfinite(v) or not math.isfinite(w) or w <= 0.0:
            continue
        vals.append(v)
        wts.append(w)
    if not vals or not wts:
        return 0.0
    denom = sum(wts)
    if denom <= 0.0:
        return 0.0
    return float(sum(v * w for v, w in zip(vals, wts)) / denom)


def touch_fragility_penalty(
    params: Mapping[str, Any] | None,
    epic: Any = None,
) -> tuple[float, Dict[str, float]]:
    comps: Dict[str, float] = {
        "volume_none": 0.0,
        "adx_soft": 0.0,
        "slope_soft": 0.0,
        "impulse_off": 0.0,
        "first_swing_disabled": 0.0,
    }
    if not isinstance(params, Mapping):
        return 0.0, comps
    if not bool(params.get("entry_on_touch")):
        return 0.0, comps

    params_norm = apply_vse_filter_defaults(dict(params))
    if bool(params_norm.get("disable_min_first_swing")):
        comps["first_swing_disabled"] = float(_TOUCH_PEN_FIRST_SWING_DISABLED)

    epic_key = normalize_epic(epic or params_norm.get("epic"))
    if not epic_key or epic_key not in _CRYPTO_EPICS:
        total = sum(float(v) for v in comps.values())
        return float(min(float(_TOUCH_PEN_CAP), total)), comps

    mode = (
        str(params_norm.get("entry_volume_filter_mode", "none") or "none")
        .strip()
        .lower()
    )
    if mode == "none":
        comps["volume_none"] = float(_TOUCH_PEN_VOL_NONE)

    regime_mode = (
        str(params_norm.get("regime_filter_mode", "er") or "er").strip().lower()
    )
    if regime_mode == "adx":
        min_adx = _safe_num(params_norm.get("min_adx", 10.0), 10.0)
        comps["adx_soft"] = float(_TOUCH_PEN_ADX_MAX) * max(
            0.0, (10.0 - min_adx) / 10.0
        )
    elif regime_mode == "wma_slope":
        try:
            slope_lb = int(params_norm.get("wma_slope_lookback", 0) or 0)
        except Exception:
            slope_lb = 0
        slope_thr = _safe_num(params_norm.get("min_wma_slope_bps_per_bar", 0.0), 0.0)
        if slope_lb <= 0 or slope_thr <= 0.0:
            comps["slope_soft"] = float(_TOUCH_PEN_SLOPE_OFF)
        elif slope_thr < 2.5:
            comps["slope_soft"] = float(_TOUCH_PEN_SLOPE_SOFT_MAX) * (
                (2.5 - slope_thr) / 2.5
            )

    impulse_atr = _safe_num(params_norm.get("impulse_atr_mult", 0.0), 0.0)
    if impulse_atr <= 0.0:
        comps["impulse_off"] = float(_TOUCH_PEN_IMPULSE_OFF)

    total = sum(float(v) for v in comps.values())
    total = min(float(_TOUCH_PEN_CAP), float(total))
    return float(total), comps


def _trade_entry_timestamps(metrics: Mapping[str, Any] | None) -> list[pd.Timestamp]:
    if not isinstance(metrics, Mapping):
        return []
    raw = metrics.get("trade_entry_times")
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return []
    out: list[pd.Timestamp] = []
    for item in raw:
        try:
            ts = pd.Timestamp(item)
        except Exception:
            continue
        if pd.isna(ts):
            continue
        out.append(ts)
    out.sort()
    return out


def _trade_gap_stats(entry_times: Sequence[pd.Timestamp]) -> tuple[int, float]:
    if not entry_times or len(entry_times) < 2:
        return 0, 0.0
    cluster_count = 0
    min_gap = float("inf")
    prev = entry_times[0]
    for ts in entry_times[1:]:
        try:
            gap_days = float((ts - prev).total_seconds()) / 86400.0
        except Exception:
            prev = ts
            continue
        if math.isfinite(gap_days):
            if gap_days < min_gap:
                min_gap = gap_days
            if gap_days <= float(_RECENT_CLUSTER_GAP_DAYS):
                cluster_count += 1
        prev = ts
    if not math.isfinite(min_gap):
        min_gap = 0.0
    return int(cluster_count), float(min_gap)


def _trade_win_loss_stats(
    metrics: Mapping[str, Any] | None, trades: int
) -> tuple[int, float, float]:
    if trades <= 0 or not isinstance(metrics, Mapping):
        return 0, 0.0, 0.0
    wins = None
    try:
        wins_raw = metrics.get("wins")
        if wins_raw is not None:
            wins = int(wins_raw)
    except Exception:
        wins = None
    if wins is None:
        try:
            win_ratio = float(metrics.get("win_ratio"))
            if math.isfinite(win_ratio):
                wins = int(round(win_ratio * float(trades)))
        except Exception:
            wins = None
    if wins is None:
        try:
            winrate_pct = float(metrics.get("winrate_pct"))
            if math.isfinite(winrate_pct):
                wins = int(round((winrate_pct / 100.0) * float(trades)))
        except Exception:
            wins = None
    wins_i = max(0, min(int(trades), int(wins or 0)))
    win_rate = float(wins_i) / float(trades) if trades > 0 else 0.0
    loss_rate = max(0.0, 1.0 - win_rate)
    return wins_i, float(win_rate), float(loss_rate)


def build_recent_overlay_summary(
    df: pd.DataFrame | None,
    epic: Any,
    eval_window: Callable[[str, pd.DataFrame], Mapping[str, Any]],
) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "recent_overlay_windows": 0,
        "recent_overlay_available": 0,
        "recent_overlay_score": 0.0,
        "recent_overlay_annual_return_pct": 0.0,
    }
    if df is None or not isinstance(df, pd.DataFrame) or df.empty:
        return out
    if not isinstance(df.index, pd.DatetimeIndex) or len(df.index) == 0:
        return out

    short_days, medium_days = recent_overlay_window_days(epic)
    end_ts = pd.Timestamp(df.index.max())
    window_defs = (
        ("short", short_days, _RECENT_SHORT_MIN_TRADES, float(_RECENT_SHORT_WEIGHT)),
        (
            "medium",
            medium_days,
            _RECENT_MEDIUM_MIN_TRADES,
            float(_RECENT_MEDIUM_WEIGHT),
        ),
    )

    used_score_weight = 0.0
    used_ann_weight = 0.0
    score_sum = 0.0
    ann_sum = 0.0
    used_windows = 0

    for label, days, min_trades, weight in window_defs:
        start_ts = end_ts - pd.Timedelta(days=int(days) - 1)
        wdf = df.loc[df.index >= start_ts].copy()
        key_base = f"recent_{label}"
        out[f"{key_base}_days"] = int(days)
        out[f"{key_base}_bars"] = int(len(wdf))
        out[f"{key_base}_trades"] = 0
        out[f"{key_base}_wins"] = 0
        out[f"{key_base}_win_rate"] = 0.0
        out[f"{key_base}_loss_rate"] = 0.0
        out[f"{key_base}_sharpe"] = 0.0
        out[f"{key_base}_annual_return_pct"] = 0.0
        out[f"{key_base}_cluster_count_3d"] = 0
        out[f"{key_base}_min_gap_days"] = 0.0
        out[f"{key_base}_trades_per_30d"] = 0.0
        out[f"{key_base}_coverage"] = 0.0
        out[f"{key_base}_effective_sharpe"] = 0.0
        out[f"{key_base}_used"] = False
        if wdf.empty:
            continue

        metrics = eval_window(label, wdf)
        trades = int(_safe_num(metrics.get("trades"), 0.0))
        sharpe = _safe_num(metrics.get("sharpe"), 0.0)
        annual = _safe_num(
            (
                metrics.get("annual_return_pct")
                if metrics.get("annual_return_pct") is not None
                else (
                    metrics.get("ann_return_pct")
                    if metrics.get("ann_return_pct") is not None
                    else (
                        metrics.get("annual_pct")
                        if metrics.get("annual_pct") is not None
                        else metrics.get("ann_return")
                    )
                )
            ),
            0.0,
        )
        out[f"{key_base}_trades"] = trades
        out[f"{key_base}_sharpe"] = float(sharpe)
        out[f"{key_base}_annual_return_pct"] = float(annual)
        wins_i, win_rate, loss_rate = _trade_win_loss_stats(metrics, trades)
        entry_times = _trade_entry_timestamps(metrics)
        cluster_count, min_gap_days = _trade_gap_stats(entry_times)
        out[f"{key_base}_wins"] = int(wins_i)
        out[f"{key_base}_win_rate"] = float(win_rate)
        out[f"{key_base}_loss_rate"] = float(loss_rate)
        out[f"{key_base}_cluster_count_3d"] = int(cluster_count)
        out[f"{key_base}_min_gap_days"] = float(min_gap_days)
        out[f"{key_base}_trades_per_30d"] = (
            float(trades) * 30.0 / float(days) if days > 0 else 0.0
        )
        coverage = 0.0
        if int(min_trades) > 0 and trades > 0:
            coverage = min(1.0, float(trades) / float(min_trades))
        out[f"{key_base}_coverage"] = float(coverage)
        out[f"{key_base}_effective_sharpe"] = float(sharpe) * float(coverage)

        if trades <= 0:
            continue

        out[f"{key_base}_used"] = True
        used_windows += 1
        used_score_weight += float(weight)
        used_ann_weight += float(weight)
        score_sum += float(weight) * float(out[f"{key_base}_effective_sharpe"])
        ann_sum += float(weight) * float(annual)

    out["recent_overlay_windows"] = int(used_windows)
    out["recent_overlay_available"] = 1 if used_windows > 0 else 0
    if used_score_weight > 0.0:
        out["recent_overlay_score"] = float(score_sum / used_score_weight)
    if used_ann_weight > 0.0:
        out["recent_overlay_annual_return_pct"] = float(ann_sum / used_ann_weight)
    return out


def _recent_window_present(summary: Mapping[str, Any] | None, label: str) -> bool:
    if not isinstance(summary, Mapping):
        return False
    key_base = f"recent_{label}"
    if bool(summary.get(f"{key_base}_used")):
        return True
    trades = int(_safe_num(summary.get(f"{key_base}_trades"), 0.0))
    if trades > 0:
        return True
    sharpe_raw = summary.get(f"{key_base}_sharpe")
    if sharpe_raw is not None:
        sharpe = _safe_num(sharpe_raw, float("nan"))
        if math.isfinite(sharpe):
            return bool(summary.get("recent_overlay_available"))
    return False


def _recent_window_coverage(summary: Mapping[str, Any] | None, label: str) -> float:
    if not isinstance(summary, Mapping):
        return 0.0
    key_base = f"recent_{label}"
    coverage = _safe_num(summary.get(f"{key_base}_coverage"), -1.0)
    if coverage >= 0.0:
        return float(min(1.0, coverage))
    return 1.0 if _recent_window_present(summary, label) else 0.0


def _recent_overlay_decision(
    summary: Mapping[str, Any] | None,
    epic: Any = None,
    *,
    context: str,
) -> tuple[bool, Dict[str, Any]]:
    info: Dict[str, Any] = {
        "applied": True,
        "passed": True,
        "reason": "passed",
        "context": str(context or "gate"),
    }
    if not isinstance(summary, Mapping):
        info["reason"] = "summary_missing"
        return True, info
    short_used = _recent_window_present(summary, "short")
    medium_used = _recent_window_present(summary, "medium")
    short_trades = int(_safe_num(summary.get("recent_short_trades"), 0.0))
    medium_trades = int(_safe_num(summary.get("recent_medium_trades"), 0.0))
    short_sharpe = _safe_num(summary.get("recent_short_sharpe"), 0.0)
    medium_sharpe = _safe_num(summary.get("recent_medium_sharpe"), 0.0)
    short_effective = _safe_num(summary.get("recent_short_effective_sharpe"), 0.0)
    medium_effective = _safe_num(summary.get("recent_medium_effective_sharpe"), 0.0)
    short_coverage = _recent_window_coverage(summary, "short")
    medium_coverage = _recent_window_coverage(summary, "medium")
    short_loss_rate = _safe_num(summary.get("recent_short_loss_rate"), 0.0)
    medium_loss_rate = _safe_num(summary.get("recent_medium_loss_rate"), 0.0)
    short_clusters = int(_safe_num(summary.get("recent_short_cluster_count_3d"), 0.0))
    medium_clusters = int(_safe_num(summary.get("recent_medium_cluster_count_3d"), 0.0))
    overlay_score = _safe_num(summary.get("recent_overlay_score"), 0.0)
    best_recent_sharpe = max(
        float(short_sharpe) if short_used else float("-inf"),
        float(medium_sharpe) if medium_used else float("-inf"),
    )
    if not math.isfinite(best_recent_sharpe):
        best_recent_sharpe = 0.0
    best_recent_effective_sharpe = max(
        float(short_effective) if short_used else float("-inf"),
        float(medium_effective) if medium_used else float("-inf"),
    )
    if not math.isfinite(best_recent_effective_sharpe):
        best_recent_effective_sharpe = 0.0
    max_coverage = max(
        float(short_coverage) if short_used else 0.0,
        float(medium_coverage) if medium_used else 0.0,
    )
    info["recent_short_sharpe"] = float(short_sharpe)
    info["recent_medium_sharpe"] = float(medium_sharpe)
    info["recent_short_effective_sharpe"] = float(short_effective)
    info["recent_medium_effective_sharpe"] = float(medium_effective)
    info["recent_short_coverage"] = float(short_coverage)
    info["recent_medium_coverage"] = float(medium_coverage)
    info["recent_short_loss_rate"] = float(short_loss_rate)
    info["recent_medium_loss_rate"] = float(medium_loss_rate)
    info["recent_short_cluster_count_3d"] = int(short_clusters)
    info["recent_medium_cluster_count_3d"] = int(medium_clusters)
    info["recent_overlay_score"] = float(overlay_score)
    info["recent_best_sharpe"] = float(best_recent_sharpe)
    info["recent_best_effective_sharpe"] = float(best_recent_effective_sharpe)
    if not short_used and not medium_used:
        if is_biweekly_optimizer_epic(epic):
            info["passed"] = False
            info["reason"] = "no_recent_trades_biweekly"
            return False, info
        info["reason"] = "no_recent_trades_monthly_soft"
        return True, info
    if str(context or "").strip().lower() == "setup":
        both_used = bool(short_used and medium_used)
        full_coverage = float(short_coverage) >= float(
            _RECENT_SETUP_FULL_COVERAGE_MIN
        ) and float(medium_coverage) >= float(_RECENT_SETUP_FULL_COVERAGE_MIN)
        if both_used and full_coverage and short_sharpe <= 0.0 and medium_sharpe <= 0.0:
            info["passed"] = False
            info["reason"] = "recent_both_windows_negative"
            return False, info
        if short_trades >= int(_RECENT_SETUP_CLUSTER_MIN_TRADES):
            if short_loss_rate >= float(_RECENT_SETUP_SHORT_LOSS_RATE_HARD):
                info["passed"] = False
                info["reason"] = "recent_short_loss_rate_high"
                return False, info
            if short_clusters > 0 and short_loss_rate >= float(
                _RECENT_SETUP_CLUSTER_LOSS_RATE_HARD
            ):
                info["passed"] = False
                info["reason"] = "recent_short_loss_cluster"
                return False, info
        if best_recent_sharpe <= float(_RECENT_SHARPE_MIN):
            info["reason"] = "recent_sharpe_soft_weak"
            return True, info
        if (not is_biweekly_optimizer_epic(epic)) and max_coverage < 0.999:
            info["reason"] = "recent_sample_thin_monthly_soft"
            return True, info
        return True, info
    if best_recent_sharpe <= float(_RECENT_SHARPE_MIN):
        info["passed"] = False
        info["reason"] = "recent_sharpe_below_min"
        return False, info
    if (not is_biweekly_optimizer_epic(epic)) and max_coverage < 0.999:
        info["reason"] = "recent_sample_thin_monthly_soft"
        return True, info
    return True, info


def recent_overlay_gate_decision(
    summary: Mapping[str, Any] | None,
    epic: Any = None,
) -> tuple[bool, Dict[str, Any]]:
    return _recent_overlay_decision(summary, epic, context="gate")


def recent_overlay_setup_decision(
    summary: Mapping[str, Any] | None,
    epic: Any = None,
) -> tuple[bool, Dict[str, Any]]:
    return _recent_overlay_decision(summary, epic, context="setup")


def recent_overlay_setup_adjusted_sharpe(
    sharpe: Any,
    summary: Mapping[str, Any] | None,
    epic: Any = None,
) -> float:
    base = _safe_num(sharpe, 0.0)
    if not isinstance(summary, Mapping):
        return float(base)
    short_used = _recent_window_present(summary, "short")
    medium_used = _recent_window_present(summary, "medium")
    score = _safe_num(summary.get("recent_overlay_score"), 0.0)
    score = max(-2.0, min(2.0, float(score)))
    max_coverage = max(
        _recent_window_coverage(summary, "short") if short_used else 0.0,
        _recent_window_coverage(summary, "medium") if medium_used else 0.0,
    )
    if not short_used and not medium_used:
        if bool(summary.get("recent_overlay_available")):
            return float(base + (float(_RECENT_SETUP_SHARPE_WEIGHT) * float(score)))
        if is_biweekly_optimizer_epic(epic):
            return float(base - 2.0)
        return float(base - _RECENT_SETUP_MISSING_PENALTY_MONTHLY)
    best_recent = max(
        (
            _safe_num(summary.get("recent_short_sharpe"), float("-inf"))
            if short_used
            else float("-inf")
        ),
        (
            _safe_num(summary.get("recent_medium_sharpe"), float("-inf"))
            if medium_used
            else float("-inf")
        ),
    )
    weak_penalty = 0.0
    if math.isfinite(float(best_recent)) and best_recent < float(_RECENT_SHARPE_MIN):
        weak_penalty = min(
            0.50,
            float(_RECENT_SETUP_WEAK_SHARPE_PENALTY_WEIGHT)
            * (float(_RECENT_SHARPE_MIN) - float(best_recent)),
        )
    adjusted = float(
        base + (float(_RECENT_SETUP_SHARPE_WEIGHT) * float(score)) - float(weak_penalty)
    )
    if (not is_biweekly_optimizer_epic(epic)) and max_coverage < 0.999:
        adjusted -= float(_RECENT_SETUP_MISSING_PENALTY_MONTHLY) * float(
            1.0 - max_coverage
        )
    return float(adjusted)


def recent_behavior_penalty(
    summary: Mapping[str, Any] | None,
    epic: Any = None,
) -> tuple[float, Dict[str, float]]:
    comps: Dict[str, float] = {
        "recent_trade_density": 0.0,
        "recent_trade_clusters": 0.0,
        "recent_loss_rate": 0.0,
        "medium_trade_density": 0.0,
    }
    if not isinstance(summary, Mapping):
        return 0.0, comps
    if not is_biweekly_optimizer_epic(epic):
        return 0.0, comps
    if int(_safe_num(summary.get("recent_overlay_available"), 0.0)) <= 0:
        return 0.0, comps

    short_trades = int(_safe_num(summary.get("recent_short_trades"), 0.0))
    medium_trades = int(_safe_num(summary.get("recent_medium_trades"), 0.0))
    short_clusters = int(_safe_num(summary.get("recent_short_cluster_count_3d"), 0.0))
    short_loss_rate = _safe_num(summary.get("recent_short_loss_rate"), 0.0)

    if short_trades > _RECENT_CRYPTO_SHORT_TRADE_SOFT_CAP:
        comps["recent_trade_density"] = min(
            0.09,
            0.03 * float(short_trades - _RECENT_CRYPTO_SHORT_TRADE_SOFT_CAP),
        )
    if medium_trades > _RECENT_CRYPTO_MEDIUM_TRADE_SOFT_CAP:
        comps["medium_trade_density"] = min(
            0.05,
            0.01 * float(medium_trades - _RECENT_CRYPTO_MEDIUM_TRADE_SOFT_CAP),
        )
    if short_clusters > 0:
        comps["recent_trade_clusters"] = min(0.12, 0.05 * float(short_clusters))
    if short_trades >= 4 and short_loss_rate > 0.5:
        comps["recent_loss_rate"] = min(
            0.08,
            0.16 * float(short_loss_rate - 0.5),
        )

    total = min(float(_RECENT_BEHAVIOR_CAP), sum(float(v) for v in comps.values()))
    return float(total), comps


def selection_penalty(
    params: Mapping[str, Any] | None,
    summary: Mapping[str, Any] | None,
    *,
    epic: Any = None,
) -> tuple[float, Dict[str, Any]]:
    touch_pen, touch_comps = touch_fragility_penalty(params, epic)
    recent_pen, recent_comps = recent_behavior_penalty(summary, epic)
    total = min(0.50, float(touch_pen) + float(recent_pen))
    return float(total), {
        "touch_fragility_penalty": float(touch_pen),
        "touch_fragility_penalty_components": touch_comps,
        "recent_behavior_penalty": float(recent_pen),
        "recent_behavior_penalty_components": recent_comps,
    }
