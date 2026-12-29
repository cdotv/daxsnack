from __future__ import annotations

import json
import math
from typing import Any, Mapping

from tools.vse_policy_support import (
    qualify_optimizer_candidate,
    score_optimizer_candidate,
)

_RECENT_OVERLAY_MISSING_PEN = 0.05


def normalize_objective(value: Any) -> str:
    try:
        norm = str(value or "").strip().lower()
    except Exception:
        norm = ""
    return "raw" if norm == "raw" else "robust"


def safe_num(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
        return out if math.isfinite(out) else float(default)
    except Exception:
        return float(default)


def params_cache_key(params: Mapping[str, Any] | None) -> str:
    if not isinstance(params, Mapping):
        return "{}"
    try:
        return json.dumps(
            dict(params), sort_keys=True, separators=(",", ":"), default=str
        )
    except Exception:
        return repr(sorted((str(k), str(v)) for k, v in dict(params).items()))


def rank_candidate(
    summary: Mapping[str, Any] | None,
    metrics: Mapping[str, Any] | None,
    *,
    epic: Any = None,
    penalty: float = 0.0,
    objective: str = "robust",
) -> tuple:
    objective_norm = normalize_objective(objective)
    summary = summary if isinstance(summary, Mapping) else {}
    metrics = metrics if isinstance(metrics, Mapping) else {}

    sharpe_raw_obj = metrics.get("sharpe")
    if sharpe_raw_obj is None:
        sharpe_raw_obj = summary.get("sharpe")
    if sharpe_raw_obj is None:
        sharpe_raw_obj = summary.get("median_sharpe")
    sharpe_raw = safe_num(sharpe_raw_obj, 0.0)

    sharpe_adj_obj = metrics.get("sharpe_adjusted")
    if sharpe_adj_obj is None:
        sharpe_adj_obj = summary.get("sharpe_adjusted")
    sharpe_adj = safe_num(sharpe_adj_obj, sharpe_raw - float(penalty))

    ann = safe_num(
        (
            metrics.get("annual_return_pct")
            if metrics.get("annual_return_pct") is not None
            else (
                metrics.get("annual_pct")
                if metrics.get("annual_pct") is not None
                else (
                    metrics.get("ann_return")
                    if metrics.get("ann_return") is not None
                    else (
                        summary.get("annual_return_pct")
                        if summary.get("annual_return_pct") is not None
                        else (
                            summary.get("annual_pct")
                            if summary.get("annual_pct") is not None
                            else (
                                summary.get("ann_return")
                                if summary.get("ann_return") is not None
                                else 0.0
                            )
                        )
                    )
                )
            )
        ),
        0.0,
    )
    dd = safe_num(
        (
            metrics.get("max_dd_pct")
            if metrics.get("max_dd_pct") is not None
            else (
                metrics.get("max_drawdown_pct")
                if metrics.get("max_drawdown_pct") is not None
                else (
                    summary.get("worst_dd")
                    if summary.get("worst_dd") is not None
                    else summary.get("max_drawdown_pct", 0.0) or 0.0
                )
            )
        ),
        0.0,
    )
    trades = safe_num(
        (
            metrics.get("trades")
            if metrics.get("trades") is not None
            else (
                summary.get("median_trades")
                if summary.get("median_trades") is not None
                else summary.get("trades", 0.0) or 0.0
            )
        ),
        0.0,
    )
    recent_overlay_available = int(
        safe_num(summary.get("recent_overlay_available"), 0.0)
    )
    recent_overlay_score = safe_num(summary.get("recent_overlay_score"), 0.0)
    recent_overlay_score_adj = float(recent_overlay_score) - float(penalty)
    recent_overlay_annual = safe_num(
        summary.get("recent_overlay_annual_return_pct"), 0.0
    )
    recent_overlay_missing_penalty = (
        0.0 if recent_overlay_available > 0 else float(_RECENT_OVERLAY_MISSING_PEN)
    )
    sharpe_recent_adj = float(sharpe_adj) - float(recent_overlay_missing_penalty)
    mc_p05_total_return_pct = safe_num(
        (
            metrics.get("mc_p05_total_return_pct")
            if metrics.get("mc_p05_total_return_pct") is not None
            else summary.get("mc_p05_total_return_pct")
        ),
        0.0,
    )
    mc_p95_max_dd_pct = safe_num(
        (
            metrics.get("mc_p95_max_dd_pct")
            if metrics.get("mc_p95_max_dd_pct") is not None
            else summary.get("mc_p95_max_dd_pct")
        ),
        0.0,
    )
    mc_prob_dd_gt_10 = safe_num(
        (
            metrics.get("mc_prob_dd_gt_10")
            if metrics.get("mc_prob_dd_gt_10") is not None
            else summary.get("mc_prob_dd_gt_10")
        ),
        1.0,
    )
    policy_epic = (
        epic if epic is not None else metrics.get("epic") or summary.get("epic")
    )
    qual = qualify_optimizer_candidate(
        summary, metrics, epic=policy_epic, objective=objective_norm
    )
    policy = score_optimizer_candidate(
        summary, metrics, epic=policy_epic, objective=objective_norm
    )
    policy_passed = 1 if bool(qual.get("passed")) else 0
    policy_score = safe_num(policy.get("score"), 0.0)

    if objective_norm == "raw":
        return (
            policy_passed,
            policy_score,
            recent_overlay_available,
            recent_overlay_score_adj,
            mc_p05_total_return_pct,
            -mc_p95_max_dd_pct,
            -mc_prob_dd_gt_10,
            sharpe_recent_adj,
            ann,
            -abs(dd),
            trades,
            sharpe_raw,
        )

    median_sharpe = safe_num(
        (
            summary.get("median_sharpe")
            if summary.get("median_sharpe") is not None
            else (
                metrics.get("median_sharpe")
                if metrics.get("median_sharpe") is not None
                else sharpe_raw
            )
        ),
        0.0,
    )
    median_sharpe_adj = float(median_sharpe) - float(penalty)
    median_sharpe_recent_adj = float(median_sharpe_adj) - float(
        recent_overlay_missing_penalty
    )
    base_median_sharpe = safe_num(summary.get("base_median_sharpe"), 0.0)
    median_sharpe_edge = float(median_sharpe) - float(base_median_sharpe)
    pos_sharpe_frac = safe_num(summary.get("pos_sharpe_frac"), 0.0)
    beat_frac = summary.get("beat_frac")
    beat_frac = safe_num(beat_frac, 0.5 if summary.get("windows") else 0.0)

    worst_window_sharpe = median_sharpe
    per_rows = summary.get("per")
    if isinstance(per_rows, list) and per_rows:
        vals = []
        for row in per_rows:
            try:
                vals.append(float(row[1]))
            except Exception:
                continue
        if vals:
            worst_window_sharpe = min(vals)

    worst_dd = safe_num(summary.get("worst_dd"), dd)
    median_trades = safe_num(summary.get("median_trades"), trades)
    robust_windows = int(safe_num(summary.get("windows"), 0.0))
    robust_available = 1 if robust_windows > 0 else 0
    return (
        policy_passed,
        policy_score,
        robust_available,
        median_sharpe_recent_adj,
        recent_overlay_available,
        recent_overlay_score_adj,
        beat_frac,
        median_sharpe_edge,
        pos_sharpe_frac,
        worst_window_sharpe,
        -abs(worst_dd),
        median_trades,
        mc_p05_total_return_pct,
        -mc_p95_max_dd_pct,
        -mc_prob_dd_gt_10,
        recent_overlay_annual,
        ann,
        sharpe_adj,
        sharpe_raw,
    )


def build_selection_reason(
    summary: Mapping[str, Any] | None,
    metrics: Mapping[str, Any] | None,
    *,
    epic: Any = None,
    penalty: float = 0.0,
    objective: str = "robust",
    touch_penalty: float | None = None,
    recent_penalty: float | None = None,
) -> dict[str, Any]:
    objective_norm = normalize_objective(objective)
    summary = summary if isinstance(summary, Mapping) else {}
    metrics = metrics if isinstance(metrics, Mapping) else {}
    policy_epic = (
        epic if epic is not None else metrics.get("epic") or summary.get("epic")
    )
    rank = rank_candidate(
        summary, metrics, epic=policy_epic, penalty=penalty, objective=objective_norm
    )

    sharpe_raw_obj = metrics.get("sharpe")
    if sharpe_raw_obj is None:
        sharpe_raw_obj = summary.get("sharpe")
    if sharpe_raw_obj is None:
        sharpe_raw_obj = summary.get("median_sharpe")
    sharpe_raw = safe_num(sharpe_raw_obj, 0.0)
    sharpe_adjusted = safe_num(
        metrics.get("sharpe_adjusted"), sharpe_raw - float(penalty)
    )
    recent_overlay_score = safe_num(summary.get("recent_overlay_score"), 0.0)
    touch_penalty_val = safe_num(
        penalty if touch_penalty is None else touch_penalty, 0.0
    )
    recent_penalty_val = safe_num(recent_penalty, 0.0)
    qual = qualify_optimizer_candidate(
        summary, metrics, epic=policy_epic, objective=objective_norm
    )
    policy = score_optimizer_candidate(
        summary, metrics, epic=policy_epic, objective=objective_norm
    )

    return {
        "objective": objective_norm,
        "rank": list(rank),
        "policy_version": policy.get("policy_version"),
        "policy_score": safe_num(policy.get("score"), 0.0),
        "policy_components": dict(policy.get("components") or {}),
        "qualification_passed": bool(qual.get("passed")),
        "qualification_reasons": list(qual.get("reasons") or []),
        "median_sharpe": safe_num(
            (
                summary.get("median_sharpe")
                if summary.get("median_sharpe") is not None
                else (
                    metrics.get("median_sharpe")
                    if metrics.get("median_sharpe") is not None
                    else sharpe_raw
                )
            ),
            0.0,
        ),
        "beat_frac": (
            safe_num(summary.get("beat_frac"), 0.0)
            if summary.get("beat_frac") is not None
            else None
        ),
        "pos_sharpe_frac": safe_num(summary.get("pos_sharpe_frac"), 0.0),
        "worst_dd": safe_num(
            (
                summary.get("worst_dd")
                if summary.get("worst_dd") is not None
                else (
                    metrics.get("max_dd_pct")
                    if metrics.get("max_dd_pct") is not None
                    else metrics.get("max_drawdown_pct")
                )
            ),
            0.0,
        ),
        "annual_return_pct": safe_num(
            (
                metrics.get("annual_return_pct")
                if metrics.get("annual_return_pct") is not None
                else (
                    metrics.get("annual_pct")
                    if metrics.get("annual_pct") is not None
                    else (
                        metrics.get("ann_return")
                        if metrics.get("ann_return") is not None
                        else (
                            summary.get("annual_return_pct")
                            if summary.get("annual_return_pct") is not None
                            else (
                                summary.get("annual_pct")
                                if summary.get("annual_pct") is not None
                                else summary.get("ann_return")
                            )
                        )
                    )
                )
            ),
            0.0,
        ),
        "recent_overlay_available": int(
            safe_num(summary.get("recent_overlay_available"), 0.0)
        ),
        "recent_overlay_windows": int(
            safe_num(summary.get("recent_overlay_windows"), 0.0)
        ),
        "recent_overlay_score": recent_overlay_score,
        "recent_overlay_score_adjusted": float(recent_overlay_score) - float(penalty),
        "recent_overlay_missing_penalty": (
            0.0
            if int(safe_num(summary.get("recent_overlay_available"), 0.0)) > 0
            else float(_RECENT_OVERLAY_MISSING_PEN)
        ),
        "recent_overlay_annual_return_pct": safe_num(
            summary.get("recent_overlay_annual_return_pct"), 0.0
        ),
        "recent_short_days": int(safe_num(summary.get("recent_short_days"), 0.0)),
        "recent_short_bars": int(safe_num(summary.get("recent_short_bars"), 0.0)),
        "recent_short_trades": int(safe_num(summary.get("recent_short_trades"), 0.0)),
        "recent_short_wins": int(safe_num(summary.get("recent_short_wins"), 0.0)),
        "recent_short_win_rate": safe_num(summary.get("recent_short_win_rate"), 0.0),
        "recent_short_loss_rate": safe_num(summary.get("recent_short_loss_rate"), 0.0),
        "recent_short_sharpe": safe_num(summary.get("recent_short_sharpe"), 0.0),
        "recent_short_annual_return_pct": safe_num(
            summary.get("recent_short_annual_return_pct"), 0.0
        ),
        "recent_short_cluster_count_3d": int(
            safe_num(summary.get("recent_short_cluster_count_3d"), 0.0)
        ),
        "recent_short_min_gap_days": safe_num(
            summary.get("recent_short_min_gap_days"), 0.0
        ),
        "recent_short_trades_per_30d": safe_num(
            summary.get("recent_short_trades_per_30d"), 0.0
        ),
        "recent_short_used": bool(summary.get("recent_short_used")),
        "recent_medium_days": int(safe_num(summary.get("recent_medium_days"), 0.0)),
        "recent_medium_bars": int(safe_num(summary.get("recent_medium_bars"), 0.0)),
        "recent_medium_trades": int(safe_num(summary.get("recent_medium_trades"), 0.0)),
        "recent_medium_wins": int(safe_num(summary.get("recent_medium_wins"), 0.0)),
        "recent_medium_win_rate": safe_num(summary.get("recent_medium_win_rate"), 0.0),
        "recent_medium_loss_rate": safe_num(
            summary.get("recent_medium_loss_rate"), 0.0
        ),
        "recent_medium_sharpe": safe_num(summary.get("recent_medium_sharpe"), 0.0),
        "recent_medium_annual_return_pct": safe_num(
            summary.get("recent_medium_annual_return_pct"), 0.0
        ),
        "recent_medium_cluster_count_3d": int(
            safe_num(summary.get("recent_medium_cluster_count_3d"), 0.0)
        ),
        "recent_medium_min_gap_days": safe_num(
            summary.get("recent_medium_min_gap_days"), 0.0
        ),
        "recent_medium_trades_per_30d": safe_num(
            summary.get("recent_medium_trades_per_30d"), 0.0
        ),
        "recent_medium_used": bool(summary.get("recent_medium_used")),
        "mc_median_total_return_pct": safe_num(
            (
                metrics.get("mc_median_total_return_pct")
                if metrics.get("mc_median_total_return_pct") is not None
                else summary.get("mc_median_total_return_pct")
            ),
            0.0,
        ),
        "mc_p05_total_return_pct": safe_num(
            (
                metrics.get("mc_p05_total_return_pct")
                if metrics.get("mc_p05_total_return_pct") is not None
                else summary.get("mc_p05_total_return_pct")
            ),
            0.0,
        ),
        "mc_p95_max_dd_pct": safe_num(
            (
                metrics.get("mc_p95_max_dd_pct")
                if metrics.get("mc_p95_max_dd_pct") is not None
                else summary.get("mc_p95_max_dd_pct")
            ),
            0.0,
        ),
        "mc_prob_dd_gt_10": safe_num(
            (
                metrics.get("mc_prob_dd_gt_10")
                if metrics.get("mc_prob_dd_gt_10") is not None
                else summary.get("mc_prob_dd_gt_10")
            ),
            0.0,
        ),
        "mc_prob_loss_streak_ge_4": safe_num(
            (
                metrics.get("mc_prob_loss_streak_ge_4")
                if metrics.get("mc_prob_loss_streak_ge_4") is not None
                else summary.get("mc_prob_loss_streak_ge_4")
            ),
            0.0,
        ),
        "selection_penalty_total": safe_num(penalty, 0.0),
        "touch_fragility_penalty": touch_penalty_val,
        "recent_behavior_penalty": recent_penalty_val,
        "sharpe": sharpe_raw,
        "sharpe_adjusted": sharpe_adjusted,
        "trades": safe_num(
            (
                metrics.get("trades")
                if metrics.get("trades") is not None
                else (
                    summary.get("median_trades")
                    if summary.get("median_trades") is not None
                    else summary.get("trades")
                )
            ),
            0.0,
        ),
        "winrate_pct": safe_num(metrics.get("winrate_pct"), 0.0),
    }
