#!/usr/bin/env python3
"""
End-to-end VSE optimization pipeline for a single epic:
  1) Run best-by-Sharpe sweep and append to an epic-specific best-runs JSON file
     2) Refine around that candidate and pick the top robust variant
     3) Validate via multi-window stability check
     4) If PASS and --apply, write parameters to data/overrides_custom.json

Usage examples:
  python tools/vse_optimize_and_update.py --epic BTCUSD --days 500 --apply
  python tools/vse_optimize_and_update.py --epic SILVER --days 1000 --fast --target-dd 10 --min-trades 25 --apply

Notes:
  - The overrides_custom.json overlay is read by _strategy_param_overrides() and
    takes precedence over hardcoded overrides. Remove the epic entry to revert.
  - This script uses the CLI tools for consistency and parses their JSON output.
  - The sweep step streams its stdout so you can see the progress bars/ETA.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional
from contextlib import contextmanager
import fcntl

HERE = os.path.abspath(os.path.dirname(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.input_validation import data_file, instrument_code
from core.broker_url import broker_url
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import requests
import pandas as pd
from decouple import config as _dc

from core.capital_auth import (
    get_token_headers_with_retry,
    CAPITAL_BASE,
    sample_login_jitter_delay,
)
from core.management.commands.setup_of_the_day import (
    _load_candles_cache,
    _strategy_param_overrides,
    _persist_gslo_min_stop_pct,
    _is_crypto_epic,
)
from core.strategies.vse_deterministic_filters import (
    apply_vse_filter_defaults,
    resolve_htf_filter_mode,
)
from tools.vse_objective import (
    build_selection_reason,
    normalize_objective,
    params_cache_key,
    rank_candidate,
)
from tools.vse_policy_support import (
    OPTIMIZER_FINALIST_TOP_REFINED,
    OPTIMIZER_FINALIST_TOP_SWEEP,
)
from tools.vse_stats_support import (
    MODEL_ACCEPTANCE_PATH,
    STATS_POLICY_VERSION,
    acceptance_class,
    acceptance_config,
    acceptance_record_for_json,
    build_stat_profile,
    cscv_pbo,
    effective_trial_count_from_returns,
    finalize_stat_profile,
    get_model_acceptance_record,
    save_model_acceptance_record,
    score_statistical_acceptance,
)
from tools.vse_history_support import (
    append_override_event_record,
    append_strategy_history_record,
)
from tools.vse_selection_support import selection_penalty
from tools.vse_touch_confirm_support import load_vse_touch_confirm_hourly_runtime

APPLY_LOCK_PATH = os.path.join(ROOT, "data", ".vse_apply.lock")
_STARTUP_LOGIN_JITTER_DONE = False
_RUN_ISSUES: list[str] = []
_CURRENT_RUN_EPIC: Optional[str] = None
CRYPTO_PROMOTION_CONFIRM_MIN_DAYS = 700


def _enable_line_buffered_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(line_buffering=True)
            except Exception:
                pass


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


def _apply_startup_login_jitter_once() -> float:
    global _STARTUP_LOGIN_JITTER_DONE
    if _STARTUP_LOGIN_JITTER_DONE:
        return 0.0
    _STARTUP_LOGIN_JITTER_DONE = True
    delay = float(sample_login_jitter_delay() or 0.0)
    if delay > 0.0:
        print(f"> Startup login jitter {delay:.2f}s")
        time.sleep(delay)
    return delay


def _record_run_issue(message: Any) -> None:
    text = str(message or "").strip()
    if not text:
        return
    if text in _RUN_ISSUES:
        return
    if len(_RUN_ISSUES) >= 20:
        marker = "...additional issues omitted..."
        if not _RUN_ISSUES or _RUN_ISSUES[-1] != marker:
            _RUN_ISSUES.append(marker)
        return
    _RUN_ISSUES.append(text[:4000])


def _record_output_issues(text: Optional[str]) -> None:
    if not text:
        return
    for raw_line in str(text).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        low = line.lower()
        if (
            "[err]" in line
            or "login failed" in low
            or "http 429" in low
            or "too many requests" in low
        ):
            _record_run_issue(line)


def _notify_owner_run_issues(
    *,
    exit_code: int,
    started_at: datetime,
    finished_at: datetime,
    runtime_seconds: float,
    exception_text: Optional[str] = None,
) -> None:
    if not _RUN_ISSUES and not exception_text:
        return
    try:
        from django.conf import settings
        from django.core.mail import send_mail

        owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
            settings, "DEFAULT_FROM_EMAIL", None
        )
        if not owner:
            return
        epic = _CURRENT_RUN_EPIC or "UNKNOWN"
        subject = f"VSE optimize error alert: {epic}"
        body_lines = [
            f"Epic: {epic}",
            f"Exit code: {int(exit_code)}",
            f"Started: {started_at.isoformat()}",
            f"Finished: {finished_at.isoformat()}",
            f"Runtime seconds: {runtime_seconds:.2f}",
            f"Command: {' '.join(sys.argv)}",
            "",
            "Issues:",
        ]
        if _RUN_ISSUES:
            body_lines.extend(f"- {item}" for item in _RUN_ISSUES)
        else:
            body_lines.append("- none captured")
        if exception_text:
            body_lines += [
                "",
                "Exception:",
                exception_text[-12000:],
            ]
        send_mail(subject, "\n".join(body_lines), None, [owner], fail_silently=True)
    except Exception:
        pass


def _force_positive_exits(params: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not isinstance(params, dict):
        return {}
    out = apply_vse_filter_defaults(dict(params), strip_unused=True)
    out["require_positive_for_exits"] = True
    out["require_exit_same_color"] = True
    out.setdefault("signal_block_prev_bar_opposite", True)
    return out


def _apply_trade_side(
    params: Optional[Dict[str, Any]], args: argparse.Namespace
) -> Dict[str, Any]:
    out = dict(params or {})
    side = getattr(args, "trade_side", None)
    if side is None:
        return out
    try:
        norm = str(side).strip().lower()
    except Exception:
        norm = ""
    if norm in ("long", "short"):
        out["trade_side"] = norm
    else:
        out.pop("trade_side", None)
    return out


def _coerce_float(value: Any) -> Optional[float]:
    try:
        out = float(value)
        if math.isfinite(out):
            return out
    except Exception:
        pass
    return None


def _normalize_summary_metrics(
    summary: Optional[Dict[str, Any]],
    metrics: Optional[Dict[str, Any]],
    *,
    selection_reason: Optional[Dict[str, Any]] = None,
) -> tuple[Dict[str, Any], Dict[str, Any]]:
    out_summary = dict(summary) if isinstance(summary, dict) else {}
    out_metrics = dict(metrics) if isinstance(metrics, dict) else {}
    reason = selection_reason if isinstance(selection_reason, dict) else {}

    annual = None
    for val in (
        out_metrics.get("annual_return_pct"),
        out_metrics.get("annual_pct"),
        out_metrics.get("ann_return"),
        out_summary.get("annual_return_pct"),
        out_summary.get("annual_pct"),
        out_summary.get("ann_return"),
        reason.get("annual_return_pct"),
    ):
        annual = _coerce_float(val)
        if annual is not None:
            break
    if annual is not None:
        out_metrics.setdefault("annual_return_pct", annual)
        out_metrics.setdefault("annual_pct", annual)
        out_metrics.setdefault("ann_return", annual)
        out_summary.setdefault("annual_return_pct", annual)

    worst_dd = None
    for val in (
        out_summary.get("worst_dd"),
        out_metrics.get("worst_dd"),
        out_metrics.get("max_dd_pct"),
        out_metrics.get("max_drawdown_pct"),
        reason.get("worst_dd"),
    ):
        worst_dd = _coerce_float(val)
        if worst_dd is not None:
            break
    if worst_dd is not None:
        out_summary.setdefault("worst_dd", worst_dd)
        out_metrics.setdefault("worst_dd", worst_dd)
        out_metrics.setdefault("max_dd_pct", worst_dd)
        out_metrics.setdefault("max_drawdown_pct", worst_dd)

    trades = None
    for val in (
        out_summary.get("median_trades"),
        out_metrics.get("median_trades"),
        out_metrics.get("trades"),
        reason.get("trades"),
    ):
        trades = _coerce_float(val)
        if trades is not None:
            break
    if trades is not None:
        out_summary.setdefault("median_trades", trades)
        out_metrics.setdefault("median_trades", trades)
        out_metrics.setdefault("trades", trades)

    median_sh = None
    for val in (
        out_summary.get("median_sharpe"),
        out_metrics.get("median_sharpe"),
        out_metrics.get("sharpe"),
        reason.get("median_sharpe"),
    ):
        median_sh = _coerce_float(val)
        if median_sh is not None:
            break
    if median_sh is not None:
        out_summary.setdefault("median_sharpe", median_sh)
        out_metrics.setdefault("median_sharpe", median_sh)

    winrate = None
    for val in (
        out_metrics.get("winrate_pct"),
        reason.get("winrate_pct"),
    ):
        winrate = _coerce_float(val)
        if winrate is not None:
            break
    if winrate is not None:
        out_metrics.setdefault("winrate_pct", winrate)

    for key in (
        "recent_overlay_available",
        "recent_overlay_windows",
        "recent_overlay_score",
        "recent_overlay_score_adjusted",
        "recent_overlay_annual_return_pct",
        "recent_short_days",
        "recent_short_bars",
        "recent_short_trades",
        "recent_short_wins",
        "recent_short_win_rate",
        "recent_short_loss_rate",
        "recent_short_sharpe",
        "recent_short_annual_return_pct",
        "recent_short_cluster_count_3d",
        "recent_short_min_gap_days",
        "recent_short_trades_per_30d",
        "recent_short_used",
        "recent_medium_days",
        "recent_medium_bars",
        "recent_medium_trades",
        "recent_medium_wins",
        "recent_medium_win_rate",
        "recent_medium_loss_rate",
        "recent_medium_sharpe",
        "recent_medium_annual_return_pct",
        "recent_medium_cluster_count_3d",
        "recent_medium_min_gap_days",
        "recent_medium_trades_per_30d",
        "recent_medium_used",
        "mc_median_total_return_pct",
        "mc_p05_total_return_pct",
        "mc_p95_max_dd_pct",
        "mc_prob_dd_gt_10",
        "mc_prob_loss_streak_ge_4",
    ):
        if key not in out_summary and key in reason:
            out_summary[key] = reason.get(key)

    return out_summary, out_metrics


def _candidate_days_window(epic: str, days_value: Any) -> int:
    try:
        if days_value is not None:
            out = int(days_value)
            if out > 0:
                return out
    except Exception:
        pass
    return 500 if _is_crypto_epic(epic) else 1000


def _load_stat_eval_environment(
    epic: str,
    *,
    days_value: Any,
    entry_on_touch_hourly: bool,
    cache: Dict[tuple[str, int, bool], Dict[str, Any]],
) -> Dict[str, Any]:
    key = (
        str(epic).upper(),
        int(_candidate_days_window(epic, days_value)),
        bool(entry_on_touch_hourly),
    )
    cached = cache.get(key)
    if isinstance(cached, dict):
        return cached
    df = _load_candles_cache(epic, "DAY")
    if df is None or df.empty:
        env = {"df": pd.DataFrame(), "touch_hourly_source": None}
        cache[key] = env
        return env
    try:
        if not _is_crypto_epic(epic) and isinstance(df.index, pd.DatetimeIndex):
            df = df.loc[df.index.weekday < 5].copy()
    except Exception:
        pass
    days_window = _candidate_days_window(epic, days_value)
    if len(df) > days_window:
        df = df.tail(int(days_window)).copy()
    touch_source = None
    if entry_on_touch_hourly:
        touch_source = load_vse_touch_confirm_hourly_runtime(epic, day_df=df)
    env = {
        "df": df,
        "touch_hourly_source": touch_source,
        "days_window": days_window,
    }
    cache[key] = env
    return env


def _stat_summary_text(profile: Mapping[str, Any] | None) -> str:
    prof = profile if isinstance(profile, Mapping) else {}
    train = prof.get("train") if isinstance(prof.get("train"), Mapping) else {}
    hold = prof.get("holdout") if isinstance(prof.get("holdout"), Mapping) else {}
    search = prof.get("search") if isinstance(prof.get("search"), Mapping) else {}
    parts = [
        f"class={prof.get('acceptance_class')}",
        f"pass={'yes' if prof.get('passed') else 'no'}",
        f"train_dsr={float(train.get('dsr', 0.0) or 0.0):.3f}",
        f"hold_psr={float(hold.get('psr', 0.0) or 0.0):.3f}",
        f"hold_ret={float(hold.get('total_return_pct', 0.0) or 0.0):.2f}",
        f"trial_eff={float(search.get('effective_trials', 0.0) or 0.0):.2f}",
    ]
    if search.get("pbo") is not None:
        parts.append(f"pbo={float(search.get('pbo') or 0.0):.3f}")
    return " ".join(parts)


def _current_override_stat_profile(
    epic: str,
    args: argparse.Namespace,
    *,
    days_value: Any,
    env_cache: Dict[tuple[str, int, bool], Dict[str, Any]],
    profile_cache: Dict[tuple[str, int, bool, str], Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    current_params = (
        args._current_overrides
        if isinstance(getattr(args, "_current_overrides", None), dict)
        else {}
    )
    if not isinstance(current_params, dict) or not current_params:
        return None
    params = _apply_trade_side(_force_positive_exits(current_params), args)
    if not getattr(args, "signal_block", True):
        params["signal_block_prev_bar_opposite"] = False
        params["impulse_atr_mult"] = 0.0
    if getattr(args, "entry_on_touch", False):
        params["entry_on_touch"] = True
    cache_key = (
        str(epic).upper(),
        int(_candidate_days_window(epic, days_value)),
        bool(getattr(args, "entry_on_touch_hourly", False)),
        params_cache_key(params),
    )
    cached = profile_cache.get(cache_key)
    if isinstance(cached, dict):
        return cached

    env = _load_stat_eval_environment(
        epic,
        days_value=days_value,
        entry_on_touch_hourly=bool(getattr(args, "entry_on_touch_hourly", False)),
        cache=env_cache,
    )
    df_env = env.get("df")
    if not isinstance(df_env, pd.DataFrame) or df_env.empty:
        profile = {
            "stats_policy_version": STATS_POLICY_VERSION,
            "acceptance_class": acceptance_class(epic),
            "days_window": _candidate_days_window(epic, days_value),
            "passed": False,
            "reasons": ["daily_cache_missing"],
            "train": {},
            "holdout": {},
            "search": {
                "effective_trials": float(
                    acceptance_config(epic).get("proxy_trials", 1.0)
                ),
                "pbo": None,
                "pbo_combos": 0,
            },
            "mc": {},
            "simplicity_score": 0.0,
            "proxy_mode": True,
        }
        profile_cache[cache_key] = profile
        return profile

    saved_acceptance = get_model_acceptance_record(epic, params)
    saved_search = (
        saved_acceptance.get("search") if isinstance(saved_acceptance, dict) else None
    )
    saved_has_exact_search = bool(
        isinstance(saved_acceptance, dict)
        and not bool(saved_acceptance.get("proxy_mode"))
        and isinstance(saved_search, dict)
        and saved_search.get("effective_trials") is not None
    )
    if not saved_has_exact_search:
        profile = {
            "stats_policy_version": STATS_POLICY_VERSION,
            "acceptance_class": acceptance_class(epic),
            "days_window": _candidate_days_window(epic, days_value),
            "passed": False,
            "reasons": ["missing_exact_optimizer_acceptance"],
            "train": {},
            "holdout": {},
            "search": {
                "effective_trials": None,
                "family_count": 0,
                "pbo": None,
                "pbo_combos": 0,
                "pbo_enforced": False,
            },
            "mc": {},
            "simplicity_score": 0.0,
            "proxy_mode": False,
        }
        profile_cache[cache_key] = profile
        return profile
    profile = build_stat_profile(
        epic,
        df_env,
        params,
        capital=float(args.capital),
        risk=float(args.risk),
        signal_block=bool(args.signal_block),
        days_window=None,
        touch_hourly_source=env.get("touch_hourly_source"),
        require_touch_hourly=bool(getattr(args, "entry_on_touch_hourly", False)),
        search_effective_trials=(
            float(saved_search.get("effective_trials"))
            if saved_has_exact_search
            else None
        ),
        search_family_count=(
            int(saved_search.get("family_count") or 0)
            if saved_has_exact_search
            else None
        ),
        pbo=(
            float(saved_search.get("pbo"))
            if saved_has_exact_search and saved_search.get("pbo") is not None
            else None
        ),
        pbo_combos=(
            int(saved_search.get("pbo_combos") or 0) if saved_has_exact_search else 0
        ),
        proxy_mode=False,
    )
    profile_cache[cache_key] = profile
    return profile


_NON_DEACTIVATING_ACCEPTANCE_REASONS = frozenset(
    {
        "daily_cache_missing",
        "missing_exact_optimizer_acceptance",
        "hourly_touch_confirm_missing",
    }
)


def _normalized_failure_reasons(bits: Any) -> list[str]:
    out: list[str] = []
    if isinstance(bits, list):
        for item in bits:
            try:
                text = str(item).strip()
            except Exception:
                text = ""
            if text:
                out.append(text)
    return out


def _stat_profile_is_validation_failure(profile: Mapping[str, Any] | None) -> bool:
    prof = profile if isinstance(profile, Mapping) else {}
    if bool(prof.get("passed")):
        return False
    reasons = _normalized_failure_reasons(prof.get("reasons"))
    if not reasons:
        return False
    for reason in reasons:
        if str(reason).strip().lower() not in _NON_DEACTIVATING_ACCEPTANCE_REASONS:
            return True
    return False


def _disabled_acceptance_record(
    profile: Mapping[str, Any] | None,
    *,
    failure_kind: str,
    reasons: list[str],
) -> Dict[str, Any]:
    out = dict(profile or {})
    out["passed"] = False
    out["reasons"] = list(reasons)
    out["validation_failure"] = {
        "kind": str(failure_kind),
        "reasons": list(reasons),
    }
    return out


def _persist_current_override_deactivation(
    epic: str,
    args: argparse.Namespace,
    *,
    days_value: Any,
    current_params: Mapping[str, Any] | None,
    current_stat_profile: Mapping[str, Any] | None,
    stability_fail_reasons: Optional[list[str]] = None,
) -> Optional[Dict[str, Any]]:
    if not getattr(args, "apply", False):
        return None
    if not isinstance(current_params, Mapping) or not current_params:
        return None
    params = _apply_trade_side(_force_positive_exits(dict(current_params)), args)
    if not getattr(args, "signal_block", True):
        params["signal_block_prev_bar_opposite"] = False
        params["impulse_atr_mult"] = 0.0
    if getattr(args, "entry_on_touch", False):
        params["entry_on_touch"] = True

    failure_kind: Optional[str] = None
    failure_reasons: list[str] = []
    if stability_fail_reasons:
        failure_kind = "stability"
        failure_reasons = [
            f"stability:{x}"
            for x in _normalized_failure_reasons(stability_fail_reasons)
        ]
        if not failure_reasons:
            failure_reasons = ["stability:failed"]
    elif _stat_profile_is_validation_failure(current_stat_profile):
        failure_kind = "statistical_acceptance"
        failure_reasons = _normalized_failure_reasons(
            (current_stat_profile or {}).get("reasons")
        )
    if not failure_kind or not failure_reasons:
        return None

    record = acceptance_record_for_json(
        _disabled_acceptance_record(
            current_stat_profile,
            failure_kind=failure_kind,
            reasons=failure_reasons,
        ),
        base_policy_score=0.0,
    )
    save_model_acceptance_record(epic, params, record)
    event_path = append_override_event_record(
        repo_root=ROOT,
        record={
            "action": "deactivate",
            "source": "current",
            "strategy": "volume second entry",
            "epic": str(epic).upper(),
            "days": (int(days_value) if days_value is not None else None),
            "params": _force_positive_exits(params),
            "validation_failure_kind": failure_kind,
            "validation_reasons": list(failure_reasons),
        },
    )
    return {
        "failure_kind": failure_kind,
        "failure_reasons": list(failure_reasons),
        "event_path": event_path,
        "model_acceptance_path": MODEL_ACCEPTANCE_PATH,
    }


def _selection_penalty(
    params: Optional[Dict[str, Any]],
    summary: Optional[Dict[str, Any]],
    *,
    epic: Optional[str] = None,
) -> tuple[float, Dict[str, Any]]:
    return selection_penalty(params, summary, epic=epic)


def _refresh_candles(
    epic: str,
    *,
    include_hourly: bool = False,
    hourly_days: Optional[int] = None,
) -> None:
    """Best-effort candle refresh so downstream sweeps see latest data."""
    _apply_startup_login_jitter_once()
    fetch_cmd = [
        sys.executable,
        os.path.join(ROOT, "manage.py"),
        "fetch_candles",
        "--epic=" + instrument_code(epic),
        "--max",
        "30",
        "--merge-today",
    ]
    if include_hourly:
        fetch_cmd.append("--hourly")
        if hourly_days is not None and int(hourly_days) > 0:
            fetch_cmd += ["--hourly-days", str(int(hourly_days))]
    print("> Refreshing candles:", " ".join(fetch_cmd))
    proc = subprocess.run(fetch_cmd, capture_output=True, text=True)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    _record_output_issues(out)
    _record_output_issues(err)
    if proc.returncode != 0:
        if out:
            sys.stderr.write(out + "\n")
        if err:
            sys.stderr.write(err + "\n")
        _record_run_issue(f"fetch_candles failed for {epic} (exit={proc.returncode})")
        print("[WARN] fetch_candles failed; continuing with cached candles")
        return
    if out:
        print(out)
    if err:
        print(err)


def _hourly_backfill_days_for_daily_window(
    epic: str, day_candles: Optional[int]
) -> Optional[int]:
    try:
        day_candles_i = int(day_candles) if day_candles is not None else None
    except Exception:
        day_candles_i = None
    if day_candles_i is None or day_candles_i <= 0:
        return None
    if _is_crypto_epic(epic):
        return max(1, int(day_candles_i) + 3)
    # Non-crypto daily caches usually omit weekends. Convert trading-day windows
    # into a safe calendar-day backfill span so the hourly cache can cover the
    # full optimizer window without silently truncating the front edge.
    return int(math.ceil(float(day_candles_i) * (7.0 / 5.0))) + 30


def _required_hourly_refresh_days(
    epic: str, requested_day_candles: Optional[int]
) -> Optional[int]:
    fallback = _hourly_backfill_days_for_daily_window(epic, requested_day_candles)
    try:
        day_df = _load_candles_cache(epic, "DAY")
    except Exception:
        day_df = None
    if day_df is None or day_df.empty:
        return fallback
    try:
        day_idx = pd.to_datetime(day_df.index, utc=True, errors="coerce")
        if isinstance(day_idx, pd.DatetimeIndex):
            try:
                day_idx = day_idx.tz_convert(None)
            except Exception:
                pass
        day_start = pd.Timestamp(day_idx.min()).normalize()
        day_end = pd.Timestamp(day_idx.max()).normalize()
        required_full_span = int(max(1, (day_end - day_start).days + 2))
    except Exception:
        return fallback

    try:
        hourly_df = _load_candles_cache(epic, "HOUR")
    except Exception:
        hourly_df = None
    if hourly_df is not None and not hourly_df.empty:
        try:
            hourly_idx = pd.to_datetime(hourly_df.index, utc=True, errors="coerce")
            if isinstance(hourly_idx, pd.DatetimeIndex):
                try:
                    hourly_idx = hourly_idx.tz_convert(None)
                except Exception:
                    pass
            hourly_start = pd.Timestamp(hourly_idx.min()).normalize()
            hourly_end = pd.Timestamp(hourly_idx.max()).normalize()
            if hourly_start <= day_start and hourly_end >= day_end:
                return None
        except Exception:
            pass

    if fallback is None:
        return required_full_span
    return max(int(fallback), int(required_full_span))


def _refresh_gslo_min_stop(epic: str) -> Optional[float]:
    """Best-effort refresh of GSLO min stop distance for an epic."""
    _apply_startup_login_jitter_once()
    try:
        headers = get_token_headers_with_retry(debug=False, retries=3, base_delay=0.7)
    except Exception as e:
        _record_run_issue(f"GSLO refresh auth failed for {epic}: {e}")
        print(f"[WARN] GSLO refresh: auth failed ({e}); continuing")
        return None
    hdrs = dict(headers)
    try:
        api_key = _dc("CAPITAL_API_KEY", default=None)
        if api_key:
            hdrs["X-CAP-API-KEY"] = api_key
    except Exception:
        pass
    try:
        r = requests.get(
            broker_url(CAPITAL_BASE, "markets", epic),
            headers=hdrs,
            allow_redirects=False,
            timeout=20,
        )
    except Exception as e:
        _record_run_issue(f"GSLO refresh request failed for {epic}: {e}")
        print(f"[WARN] GSLO refresh: request failed for {epic} ({e}); continuing")
        return None
    if not r.ok:
        _record_run_issue(f"GSLO refresh HTTP {r.status_code} for {epic}")
        print(f"[WARN] GSLO refresh: HTTP {r.status_code} for {epic}; continuing")
        return None
    try:
        j = r.json() or {}
    except Exception as e:
        _record_run_issue(f"GSLO refresh bad JSON for {epic}: {e}")
        print(f"[WARN] GSLO refresh: bad JSON for {epic} ({e}); continuing")
        return None
    inst = j.get("instrument") or {}
    if inst.get("guaranteedStopAllowed") is False:
        print(f"> GSLO refresh: not allowed for {epic}")
        return None
    rules = j.get("dealingRules") or {}
    mg = rules.get("minGuaranteedStopDistance") or {}
    if not isinstance(mg, dict) or (mg.get("unit") or "").upper() != "PERCENTAGE":
        print(f"[WARN] GSLO refresh: missing minGuaranteedStopDistance for {epic}")
        return None
    try:
        pct = float(mg.get("value"))
    except Exception:
        pct = None
    if pct is None or pct <= 0:
        print(f"[WARN] GSLO refresh: invalid minGuaranteedStopDistance for {epic}")
        return None
    _persist_gslo_min_stop_pct(epic, pct)
    print(f"> GSLO refresh: {epic} min stop = {pct}%")
    return float(pct)


def _format_duration(seconds: float) -> str:
    total_seconds = max(0, int(round(seconds)))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
    if minutes or hours:
        parts.append(f"{minutes}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _parse_last_json(stdout: str) -> Dict[str, Any] | None:
    """Extract the last complete JSON object from an arbitrary stdout string.

    We walk the text once, tracking brace depth while ignoring braces inside
    quoted strings. Every time the depth returns to zero we attempt to decode
    that slice and remember the most recent successful parse.
    """
    if not stdout:
        return None

    latest: Dict[str, Any] | None = None
    depth = 0
    start: int | None = None
    in_string = False
    escape = False

    for idx, ch in enumerate(stdout):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue

        if ch == '"':
            in_string = True
            continue

        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}":
            if depth == 0:
                continue
            depth -= 1
            if depth == 0 and start is not None:
                frag = stdout[start : idx + 1]
                try:
                    latest = json.loads(frag)
                except Exception:
                    pass
                start = None

    return latest


def _write_overrides(
    epic: str, params: Dict[str, Any], *, strat: str = "volume second entry"
) -> str:
    path = os.path.join(ROOT, "data", "overrides_custom.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                data = {}
        else:
            data = {}
    except Exception:
        data = {}
    s = (strat or "").strip().lower()
    ep = (epic or "").strip().upper()
    data.setdefault(s, {})
    if not isinstance(data[s], dict):
        data[s] = {}
    data[s][ep] = _force_positive_exits(params)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return path


def _append_strategy_history(
    epic: str,
    params: Dict[str, Any],
    *,
    strat: str = "volume second entry",
    source: Optional[str] = None,
    days: Optional[int] = None,
    confirmation_days: Optional[int] = None,
    objective: Optional[str] = None,
    selection_reason: Optional[Dict[str, Any]] = None,
) -> str:
    rec: Dict[str, Any] = {
        "strategy": strat,
        "epic": epic,
        "params": _force_positive_exits(params),
    }
    if source:
        rec["source"] = source
    if days is not None:
        rec["days"] = days
    if confirmation_days is not None:
        rec["confirmation_days"] = int(confirmation_days)
    if objective:
        rec["objective"] = str(objective)
    if isinstance(selection_reason, dict) and selection_reason:
        rec["selection_reason"] = selection_reason
    paths = append_strategy_history_record(repo_root=ROOT, record=rec)
    return (
        paths.get("jsonl")
        or paths.get("json")
        or os.path.join(ROOT, "data", "strategy_history.jsonl")
    )


@contextmanager
def _apply_lock():
    """Serialize writes to shared data files across parallel runs."""
    os.makedirs(os.path.dirname(APPLY_LOCK_PATH), exist_ok=True)
    fd = os.open(APPLY_LOCK_PATH, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _load_json_file(path: str) -> Optional[Dict[str, Any]]:
    try:
        path = data_file(path)
        if not os.path.exists(path) or os.path.getsize(path) <= 0:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _safe_filename_component(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in str(value or "").strip())
    return cleaned.strip("_") or "run"


def _best_runs_path(epic: str, *, days: Optional[int]) -> str:
    safe_epic = _safe_filename_component((epic or "").upper())
    return os.path.join(ROOT, "data", f"vse_best_runs_{safe_epic}.json")


def _artifact_root(args: argparse.Namespace | None = None) -> str:
    root = getattr(args, "_artifact_root", None) if args is not None else None
    if isinstance(root, str) and root.strip():
        return root
    return os.path.join(ROOT, "data")


def _cleanup_dry_run_tmp(args: argparse.Namespace | None = None) -> None:
    if args is not None:
        try:
            args._dry_run_tmp = None
        except Exception:
            pass


def _create_dry_run_artifact_root() -> str:
    tmp_base = os.path.join(ROOT, "data", "tmp")
    os.makedirs(tmp_base, exist_ok=True)
    return tempfile.mkdtemp(prefix="vse_optimize_dryrun_", dir=tmp_base)


def _latest_best_record(
    epic: str,
    *,
    days: Optional[int],
    best_json_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Return newest best-by-Sharpe record for epic from the selected best-runs file."""
    path = data_file(best_json_path or os.path.join(ROOT, "data", "vse_best_runs.json"))
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            arr = json.load(f)
        if not isinstance(arr, list):
            return None
    except Exception:
        return None
    ep = (epic or "").strip().upper()
    rows = [
        r
        for r in arr
        if isinstance(r, dict) and (str(r.get("epic") or "").upper() == ep)
    ]
    if not rows:
        return None
    if days is not None:
        d = int(days)
        by_used = [r for r in rows if int(r.get("days_used") or -1) == d]
        by_arg = [r for r in rows if int(r.get("days") or -1) == d]
        rows = by_used or by_arg or rows
    # newest by run_ts
    rows.sort(key=lambda r: str(r.get("run_ts") or ""), reverse=True)
    return rows[0] if rows else None


def _latest_best_params(
    epic: str,
    *,
    days: Optional[int],
    best_json_path: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    record = _latest_best_record(epic, days=days, best_json_path=best_json_path)
    if not record:
        return None
    params = record.get("best_params")
    return (
        _force_positive_exits(params) if isinstance(params, dict) and params else None
    )


def _stability_check_params(
    epic: str,
    params: Dict[str, Any],
    args: argparse.Namespace,
    *,
    suffix: str,
    days: Optional[int],
    absolute_only: bool = False,
) -> tuple[bool, list[str]]:
    """Run vse_stability_check on a specific params dict and return (pass, reasons)."""
    params_json = json.dumps(_force_positive_exits(params))
    out_path = os.path.join(_artifact_root(args), f"vse_stability_{epic}_{suffix}.json")
    stab_cmd = [
        sys.executable,
        os.path.join(ROOT, "tools", "vse_stability_check.py"),
        "--epic",
        epic,
        "--params",
        params_json,
        "--out",
        out_path,
    ]
    if getattr(args, "entry_on_touch_hourly", False):
        stab_cmd.append("--entry-on-touch-hourly")
    elif getattr(args, "entry_on_touch", False):
        stab_cmd.append("--entry-on-touch")
    if absolute_only:
        stab_cmd.append("--absolute-only")
    if days is not None:
        stab_cmd += ["--days", str(days)]
    stability_default_min_windows = 6
    custom_anchored: Optional[list[int]] = None
    custom_roll_len: Optional[int] = None
    custom_roll_step: Optional[int] = None
    custom_roll_years: Optional[int] = None
    try:
        if _is_crypto_epic(epic) and days is not None:
            custom_anchored = [int(days), 180, 252]
            custom_roll_len = 252
            custom_roll_step = 63
            custom_roll_years = 2
            stab_cmd += [
                "--anchored",
                ",".join(str(x) for x in custom_anchored),
                "--roll-len",
                str(custom_roll_len),
                "--roll-step",
                str(custom_roll_step),
                "--roll-years",
                str(custom_roll_years),
            ]
        elif not _is_crypto_epic(epic):
            custom_anchored = [252, 504]
            custom_roll_len = 252
            custom_roll_step = 63
            custom_roll_years = 2
            stab_cmd += [
                "--anchored",
                ",".join(str(x) for x in custom_anchored),
                "--roll-years",
                str(custom_roll_years),
            ]
    except Exception:
        pass
    if args.stab_min_windows is not None:
        stab_cmd += ["--min-windows", str(args.stab_min_windows)]
    elif (
        days is not None
        and custom_anchored is not None
        and custom_roll_len is not None
        and custom_roll_step is not None
        and custom_roll_years is not None
    ):
        eval_bars = max(1, int(days))
        anchored_windows = sum(
            1
            for length in custom_anchored
            if int(length) > 0 and eval_bars >= int(length)
        )
        rolling_windows = 0
        roll_total = int(custom_roll_len) * max(1, int(custom_roll_years))
        if eval_bars >= roll_total:
            rolling_windows = (
                (roll_total - int(custom_roll_len)) // int(custom_roll_step)
            ) + 1
        feasible_windows = int(anchored_windows + rolling_windows)
        if 3 <= feasible_windows < stability_default_min_windows:
            stab_cmd += ["--min-windows", str(feasible_windows)]
    if args.stab_median_trades_min is not None:
        stab_cmd += ["--median-trades-min", str(args.stab_median_trades_min)]
    if args.stab_pos_sharpe_frac_min is not None:
        stab_cmd += ["--pos-sharpe-frac-min", str(args.stab_pos_sharpe_frac_min)]
    if args.stab_median_sharpe_min is not None:
        stab_cmd += ["--median-sharpe-min", str(args.stab_median_sharpe_min)]
    if args.stab_beat_frac_min is not None:
        stab_cmd += ["--beat-frac-min", str(args.stab_beat_frac_min)]
    if args.stab_median_sharpe_edge is not None:
        stab_cmd += ["--median-sharpe-edge", str(args.stab_median_sharpe_edge)]
    if args.stab_dd_worst_add_max is not None:
        stab_cmd += ["--dd-worst-add-max", str(args.stab_dd_worst_add_max)]
    if args.stab_dd_abs_max is not None:
        stab_cmd += ["--dd-abs-max", str(args.stab_dd_abs_max)]
    if args.signal_block:
        stab_cmd += ["--signal-block"]
    else:
        stab_cmd += ["--no-signal-block"]
    print(f"> Stability check ({suffix}):", " ".join(stab_cmd[:5]) + " ...")
    proc = _run(stab_cmd)
    if proc.returncode not in (0, 1):
        sys.stderr.write(proc.stdout + "\n" + proc.stderr)
        raise RuntimeError("stability_check execution failed")
    stab_json = _load_json_file(out_path) or _parse_last_json(proc.stdout)
    if not stab_json or "pass" not in stab_json:
        raise RuntimeError("Could not parse stability output")
    passed = bool(stab_json["pass"])
    fail_reasons: list[str] = []
    if not passed:
        try:
            fr = stab_json.get("fail_reasons")
            if isinstance(fr, list):
                fail_reasons = [str(x) for x in fr if x]
        except Exception:
            fail_reasons = []
    state_msg = "PASS"
    if not passed:
        state_msg = "FAIL"
        if fail_reasons:
            state_msg += " (" + "; ".join(fail_reasons) + ")"
    print(f"> Stability ({suffix}): {state_msg}")
    return passed, fail_reasons


def _score_candidate(
    candidate: Dict[str, Any], *, epic: Optional[str] = None, objective: str = "robust"
) -> tuple:
    """Rank candidates by the configured objective."""
    summary = candidate.get("summary") if isinstance(candidate, dict) else {}
    metrics = candidate.get("metrics") if isinstance(candidate, dict) else {}
    params = candidate.get("params") if isinstance(candidate, dict) else {}
    if not isinstance(summary, dict):
        summary = {}
    if not isinstance(metrics, dict):
        metrics = {}
    if not isinstance(params, dict):
        params = {}
    summary, metrics = _normalize_summary_metrics(
        summary,
        metrics,
        selection_reason=(
            candidate.get("selection_reason") if isinstance(candidate, dict) else None
        ),
    )
    penalty, _ = _selection_penalty(params, summary, epic=epic)
    return rank_candidate(
        summary, metrics, epic=epic, penalty=penalty, objective=objective
    )


def _candidate_htf_mode(candidate: Dict[str, Any]) -> str:
    params = candidate.get("params") if isinstance(candidate, dict) else {}
    if not isinstance(params, dict):
        return "wma200"
    return resolve_htf_filter_mode(params)


def _candidate_strategy_wma(candidate: Dict[str, Any]) -> int:
    params = candidate.get("params") if isinstance(candidate, dict) else {}
    try:
        return int((params or {}).get("wma_period") or 0)
    except Exception:
        return 0


def _candidate_median_sharpe(candidate: Dict[str, Any]) -> float:
    summary = candidate.get("summary") if isinstance(candidate, dict) else {}
    metrics = candidate.get("metrics") if isinstance(candidate, dict) else {}
    if not isinstance(summary, dict):
        summary = {}
    if not isinstance(metrics, dict):
        metrics = {}
    summary, metrics = _normalize_summary_metrics(
        summary,
        metrics,
        selection_reason=(
            candidate.get("selection_reason") if isinstance(candidate, dict) else None
        ),
    )
    try:
        if summary.get("median_sharpe") is not None:
            return float(summary.get("median_sharpe") or 0.0)
        if metrics.get("median_sharpe") is not None:
            return float(metrics.get("median_sharpe") or 0.0)
        return float(metrics.get("sharpe") or 0.0)
    except Exception:
        return 0.0


def _is_small_wma_off_candidate(candidate: Dict[str, Any]) -> bool:
    return (
        _candidate_htf_mode(candidate) == "off"
        and _candidate_strategy_wma(candidate) <= 20
    )


def _apply_cross_run_small_wma_off_guard(
    candidates: list[dict],
    *,
    epic: str,
    day_values: list[Optional[int]],
) -> list[dict]:
    explicit_days = [d for d in day_values if d is not None]
    if len(explicit_days) < 2:
        return candidates

    day_best: Dict[int, dict] = {}
    day_best_filtered: Dict[int, dict] = {}
    for day in explicit_days:
        day_candidates = [cand for cand in candidates if cand.get("days") == day]
        if not day_candidates:
            continue
        ranked = sorted(
            day_candidates,
            key=lambda cand: (
                cand.get("robust_score")
                if isinstance(cand.get("robust_score"), tuple)
                else _score_candidate(cand, epic=epic, objective="robust")
            ),
            reverse=True,
        )
        day_best[day] = ranked[0]
        filtered = [cand for cand in ranked if _candidate_htf_mode(cand) != "off"]
        if filtered:
            day_best_filtered[day] = filtered[0]

    kept: list[dict] = []
    rejected: list[tuple[dict, Dict[str, Any]]] = []
    for cand in candidates:
        if not _is_small_wma_off_candidate(cand):
            kept.append(cand)
            continue
        details: Dict[str, Any] = {
            "applied": True,
            "days_checked": list(explicit_days),
            "strategy_wma": _candidate_strategy_wma(cand),
            "passed": True,
            "reason": "passed",
            "per_day": {},
        }
        allowed = True
        for day in explicit_days:
            best = day_best.get(day)
            filtered = day_best_filtered.get(day)
            day_info: Dict[str, Any] = {
                "best_mode": (
                    _candidate_htf_mode(best) if isinstance(best, dict) else None
                ),
                "best_wma": (
                    _candidate_strategy_wma(best) if isinstance(best, dict) else None
                ),
                "best_label": best.get("label") if isinstance(best, dict) else None,
                "best_median_sharpe": (
                    _candidate_median_sharpe(best) if isinstance(best, dict) else None
                ),
                "best_filtered_mode": (
                    _candidate_htf_mode(filtered)
                    if isinstance(filtered, dict)
                    else None
                ),
                "best_filtered_wma": (
                    _candidate_strategy_wma(filtered)
                    if isinstance(filtered, dict)
                    else None
                ),
                "best_filtered_label": (
                    filtered.get("label") if isinstance(filtered, dict) else None
                ),
                "best_filtered_median_sharpe": (
                    _candidate_median_sharpe(filtered)
                    if isinstance(filtered, dict)
                    else None
                ),
            }
            day_passed = bool(
                isinstance(best, dict) and _is_small_wma_off_candidate(best)
            )
            day_info["passed"] = day_passed
            if not day_passed:
                allowed = False
                day_info["reason"] = "off_not_best_candidate_for_day"
            else:
                day_info["reason"] = "passed"
            details["per_day"][str(day)] = day_info
        if allowed:
            sel = cand.get("selection_reason")
            if isinstance(sel, dict):
                sel["htf_off_cross_run_guard"] = dict(details)
            kept.append(cand)
        else:
            details["passed"] = False
            details["reason"] = "off_not_best_across_all_days"
            rejected.append((cand, details))

    for cand, details in rejected:
        label = cand.get("label") or cand.get("source") or "candidate"
        days_val = cand.get("days")
        print(
            f"> Cross-run HTF guard rejected {label} (days={days_val}) "
            f"for {epic}: small-WMA htf=off did not win all configured day runs"
        )
        sel = cand.get("selection_reason")
        if isinstance(sel, dict):
            sel["htf_off_cross_run_guard"] = dict(details)
    return kept


def _format_selection_reason(reason: Dict[str, Any]) -> str:
    beat_val = reason.get("beat_frac")
    beat_txt = f"{float(beat_val):.2f}" if beat_val is not None else "n/a"
    recent_txt = "n/a"
    if int(float(reason.get("recent_overlay_available") or 0.0)) > 0:
        recent_txt = f"{float(reason.get('recent_overlay_score') or 0.0):.3f}"
    if bool(reason.get("qualification_passed")):
        qual_txt = "pass"
    elif bool(reason.get("qualification_relaxed")):
        qual_txt = "relaxed-pass"
    else:
        qual_txt = "fail"
    policy_txt = f"{float(reason.get('policy_score') or 0.0):.3f}"
    return (
        f"objective={reason.get('objective')} "
        f"policy={policy_txt} "
        f"qual={qual_txt} "
        f"median_sh={float(reason.get('median_sharpe') or 0.0):.3f} "
        f"recent={recent_txt} "
        f"beat={beat_txt} "
        f"pos={float(reason.get('pos_sharpe_frac') or 0.0):.2f} "
        f"worst_dd={float(reason.get('worst_dd') or 0.0):.2f} "
        f"annual={float(reason.get('annual_return_pct') or 0.0):.2f} "
        f"touch_pen={float(reason.get('touch_fragility_penalty') or 0.0):.3f} "
        f"recent_pen={float(reason.get('recent_behavior_penalty') or 0.0):.3f}"
    )


def _print_metrics_block(
    label: str,
    params: Dict[str, Any],
    metrics: Optional[Dict[str, Any]],
    summary: Optional[Dict[str, Any]] = None,
) -> None:
    if not metrics and not summary:
        return
    metrics = metrics or {}
    summary = summary if isinstance(summary, dict) else {}
    summary, metrics = _normalize_summary_metrics(summary, metrics)
    hold = params.get("max_hold_days") if isinstance(params, dict) else None
    trades_val = (
        summary.get("median_trades")
        if summary.get("median_trades") is not None
        else (
            metrics.get("median_trades")
            if metrics.get("median_trades") is not None
            else metrics.get("trades")
        )
    )
    trades = float(trades_val or 0.0)
    winrate = float(metrics.get("winrate_pct") or 0.0)
    sharpe_val = (
        summary.get("median_sharpe")
        if summary.get("median_sharpe") is not None
        else (
            metrics.get("median_sharpe")
            if metrics.get("median_sharpe") is not None
            else metrics.get("sharpe")
        )
    )
    sharpe = float(sharpe_val or 0.0)
    max_dd_val = (
        summary.get("worst_dd")
        if summary.get("worst_dd") is not None
        else (
            metrics.get("worst_dd")
            if metrics.get("worst_dd") is not None
            else metrics.get("max_dd_pct")
        )
    )
    max_dd = float(max_dd_val or 0.0)
    annual = float(
        metrics.get("annual_return_pct")
        if metrics.get("annual_return_pct") is not None
        else (
            metrics.get("annual_pct")
            if metrics.get("annual_pct") is not None
            else (
                metrics.get("ann_return")
                if metrics.get("ann_return") is not None
                else 0.0
            )
        )
    )
    latest = metrics.get("latest_trades")
    print(f"\n[{label}]")
    print("MAXH TRADES  WINRATE % SHARPE  MAX DD %  ANNUAL %  ")
    print("---------------------------------------------------")
    hold_disp = f"{int(hold):>5}" if isinstance(hold, (int, float)) else "    -"
    trades_disp = f"{trades:>8.0f}"
    print(
        f"{hold_disp}{trades_disp}{winrate:>10.2f}{sharpe:>8.3f}{max_dd:>10.2f}{annual:>10.2f}"
    )
    if isinstance(latest, list) and latest:
        print("\nNewest 5 trades")
        print("ENTRY DATE  EXIT DATE   SIDE   ENTRY     EXIT      PNL       ")
        print("-------------------------------------------------------------")
        for t in latest[:5]:
            entry = str(t.get("entry_date") or "")[:10].rjust(12)
            exit_d = str(t.get("exit_date") or "")[:10].rjust(12)
            side = str(t.get("side") or "")[:7].rjust(7)
            try:
                entry_fill = f"{float(t.get('entry_fill') or 0.0):>10.3f}"
            except Exception:
                entry_fill = f"{t.get('entry_fill') or '':>10}"
            try:
                exit_fill = f"{float(t.get('exit_fill') or 0.0):>10.3f}"
            except Exception:
                exit_fill = f"{t.get('exit_fill') or '':>10}"
            try:
                pnl = f"{float(t.get('pnl') or 0.0):>10.2f}"
            except Exception:
                pnl = f"{t.get('pnl') or '':>10}"
            print(f"{entry}{exit_d}{side}{entry_fill}{exit_fill}{pnl}")


def _print_param_deltas(
    label: str,
    current: Dict[str, Any],
    new: Dict[str, Any],
    *,
    baseline_desc: str = "current overrides",
) -> None:
    base = current or {}
    candidate = new or {}
    keys = sorted(set(base.keys()) | set(candidate.keys()))
    deltas = []
    for key in keys:
        old = base.get(key, "<missing>")
        new_val = candidate.get(key, "<missing>")
        if old == new_val:
            continue
        deltas.append((key, old, new_val))
    if not deltas:
        print(f"> {label}: no parameter changes vs {baseline_desc}")
        return
    print(f"> {label}: parameter changes vs {baseline_desc}")
    for key, old, new_val in deltas:
        print(f"    - {key}: {old!r} -> {new_val!r}")


def _prepare_pipeline_for_days(
    epic: str,
    args: argparse.Namespace,
    days_value: Optional[int],
) -> dict:
    """Run sweep+refine and capture artifacts for follow-up stability checks."""
    day_label = str(days_value) if days_value is not None else "ALL"
    day_suffix = f"_d{days_value}" if days_value is not None else ""
    best_runs_path = os.path.join(
        _artifact_root(args),
        os.path.basename(_best_runs_path(epic, days=days_value)),
    )
    stat_cfg = acceptance_config(epic)
    holdout_days = int(stat_cfg.get("holdout_days", 0) or 0)
    embargo_days = int(stat_cfg.get("embargo_days", 0) or 0)
    print(f"\n=== Optimizing {epic} (days={day_label}) ===")

    find_cmd = [
        sys.executable,
        os.path.join(ROOT, "tools", "vse_find_best_by_sharpe.py"),
        "--epic",
        epic,
        "--capital",
        str(args.capital),
        "--risk",
        str(args.risk),
        "--min-trades",
        str(args.min_trades),
    ]
    if getattr(args, "entry_on_touch_hourly", False):
        find_cmd.append("--entry-on-touch-hourly")
    elif getattr(args, "entry_on_touch", False):
        find_cmd.append("--entry-on-touch")
    if getattr(args, "trade_side", None):
        find_cmd += ["--trade-side", str(args.trade_side)]
    if args.fast:
        find_cmd.append("--fast")
    if days_value is not None:
        find_cmd += ["--days", str(days_value)]
    if args.max_wma:
        find_cmd += ["--max-wma", str(int(args.max_wma))]
    if args.min_winrate is not None:
        find_cmd += ["--min-winrate", str(args.min_winrate)]
    if getattr(args, "objective", None):
        find_cmd += ["--objective", str(args.objective)]
    if args.stage2_mode:
        find_cmd += ["--stage2-mode", args.stage2_mode]
    if holdout_days > 0:
        find_cmd += ["--holdout-days", str(holdout_days)]
    if embargo_days > 0:
        find_cmd += ["--embargo-days", str(embargo_days)]
    find_cmd += ["--out", best_runs_path]
    if args.signal_block:
        find_cmd += ["--signal-block"]
    else:
        find_cmd += ["--no-signal-block"]
    print("> Running sweep:", " ".join(find_cmd))
    p1 = subprocess.run(find_cmd)
    if p1.returncode != 0:
        _record_run_issue(
            f"find_best_by_sharpe failed for {epic} days={day_label} (exit={p1.returncode})"
        )
        print(f"[ERR] find_best_by_sharpe failed (exit={p1.returncode})")
        return {"exit_code": 2}

    refine_cmd = [
        sys.executable,
        os.path.join(ROOT, "tools", "vse_refine_params.py"),
        "--epic",
        epic,
        "--target-dd",
        str(args.target_dd),
        "--top",
        str(args.top),
    ]
    if getattr(args, "entry_on_touch_hourly", False):
        refine_cmd.append("--entry-on-touch-hourly")
    elif getattr(args, "entry_on_touch", False):
        refine_cmd.append("--entry-on-touch")
    if getattr(args, "trade_side", None):
        refine_cmd += ["--trade-side", str(args.trade_side)]
    if days_value is not None:
        refine_cmd += ["--days", str(days_value)]
    if args.min_winrate is not None:
        refine_cmd += ["--min-winrate", str(args.min_winrate)]
    if args.max_wma:
        refine_cmd += ["--max-wma", str(int(args.max_wma))]
    if getattr(args, "objective", None):
        refine_cmd += ["--objective", str(args.objective)]
    if holdout_days > 0:
        refine_cmd += ["--holdout-days", str(holdout_days)]
    if embargo_days > 0:
        refine_cmd += ["--embargo-days", str(embargo_days)]
    refine_cmd += ["--best-json", best_runs_path]
    if args.signal_block:
        refine_cmd += ["--signal-block"]
    else:
        refine_cmd += ["--no-signal-block"]
    print("> Refining:", " ".join(refine_cmd))
    p2 = _run(refine_cmd)
    if p2.returncode != 0:
        sys.stderr.write(p2.stdout + "\n" + p2.stderr)
        _record_output_issues(p2.stdout)
        _record_output_issues(p2.stderr)
        _record_run_issue(
            f"refine_params failed for {epic} days={day_label} (exit={p2.returncode})"
        )
        print("[ERR] refine_params failed")
        return {"exit_code": 3}

    refine_obj = _parse_last_json(p2.stdout)
    refine_out_text = (
        json.dumps(refine_obj, indent=2)
        if refine_obj is not None
        else (p2.stdout or "")
    )
    refine_out_path = os.path.join(
        _artifact_root(args), f"vse_refine_{instrument_code(epic)}{day_suffix}.json"
    )
    try:
        refine_out_path = data_file(refine_out_path)
        os.makedirs(os.path.dirname(refine_out_path), exist_ok=True)
        with open(refine_out_path, "w", encoding="utf-8") as rf:
            rf.write(refine_out_text)
        print(f"> Saved refine output: {refine_out_path}")
    except Exception as e:
        print(f"[WARN] Could not save refine output to file: {e}")

    ref_json_disk = (
        refine_obj if refine_obj is not None else _load_json_file(refine_out_path)
    )
    ref_json = ref_json_disk or _parse_last_json(p2.stdout)
    refined_params: Optional[Dict[str, Any]] = None
    top_container: Optional[Dict[str, Any]] = None
    refined_summary: Optional[Dict[str, Any]] = None
    refined_metrics: Optional[Dict[str, Any]] = None
    for candidate in (ref_json_disk, ref_json):
        if not isinstance(candidate, dict):
            continue
        top = candidate.get("top")
        if isinstance(top, list) and top:
            top_container = candidate
            first_entry = top[0] if isinstance(top[0], dict) else {}
            refined_summary = first_entry.get("summary")
            refined_metrics = first_entry.get("metrics")
            cand = first_entry.get("params") if isinstance(first_entry, dict) else None
            if isinstance(cand, dict) and cand:
                refined_params = cand
            break

    lower_hold_variants: list[dict] = []
    if args.scan_lower_max_hold and top_container:
        top_list = top_container.get("top")
        if isinstance(top_list, list) and top_list:
            best_params_entry = (
                top_list[0].get("params") if isinstance(top_list[0], dict) else None
            )
            best_hold: Optional[int] = None
            if isinstance(best_params_entry, dict):
                try:
                    best_hold = int(best_params_entry.get("max_hold_days"))
                except (TypeError, ValueError):
                    best_hold = None
            if isinstance(best_hold, int) and best_hold > 1:
                seen_holds = {best_hold}
                for entry in top_list[1:]:
                    if not isinstance(entry, dict):
                        continue
                    params = entry.get("params")
                    if not isinstance(params, dict):
                        continue
                    summary = entry.get("summary")
                    metrics = entry.get("metrics")
                    try:
                        hold_val = int(params.get("max_hold_days"))
                    except (TypeError, ValueError):
                        continue
                    if hold_val in seen_holds or hold_val < 1:
                        continue
                    if hold_val < best_hold:
                        lower_hold_variants.append(
                            {
                                "hold": hold_val,
                                "params": params,
                                "summary": summary,
                                "metrics": metrics,
                            }
                        )
                        seen_holds.add(hold_val)
                lower_hold_variants.sort(key=lambda x: x["hold"], reverse=True)
    if top_container is None:
        if isinstance(ref_json, dict) and "base" in ref_json and "summary" in ref_json:
            print("> Refine: no valid variants; using sweep-best fallback")
        elif not ref_json:
            print("[WARN] Unable to parse refine stdout; using sweep-best fallback")

    sweep_record = _latest_best_record(
        epic, days=days_value, best_json_path=best_runs_path
    )
    sweep_best_params = (
        sweep_record.get("best_params") if isinstance(sweep_record, dict) else None
    )
    sweep_best_params = (
        sweep_best_params if isinstance(sweep_best_params, dict) else None
    )

    if isinstance(refined_params, dict) and refined_params:
        label = f"Refined (days={day_label})"
        if isinstance(refined_metrics, dict):
            _print_metrics_block(
                label, refined_params, refined_metrics, refined_summary
            )
        current_overrides = getattr(args, "_current_overrides", {}) or {}
        baseline = sweep_best_params or current_overrides or {}
        desc = "sweep-best" if sweep_best_params else "current overrides"
        _print_param_deltas(label, baseline, refined_params, baseline_desc=desc)

    return {
        "exit_code": 0,
        "days": days_value,
        "refine_out_path": refine_out_path,
        "best_runs_path": best_runs_path,
        "refined_params": refined_params,
        "refined_summary": refined_summary,
        "refined_metrics": refined_metrics,
        "refined_source": "refined",
        "top_container": top_container,
        "lower_hold_variants": lower_hold_variants,
        "sweep_record": sweep_record,
    }


def _collect_refined_candidates_for_day(
    args: argparse.Namespace, day_data: dict
) -> list[dict]:
    days_value = day_data.get("days")
    refined_params = day_data.get("refined_params")
    refined_summary = day_data.get("refined_summary")
    refined_metrics = day_data.get("refined_metrics")
    refined_source = day_data.get("refined_source") or "refined"
    top_container = day_data.get("top_container")

    entries: list[dict] = []
    seen_param_keys: set[str] = set()

    top_list = top_container.get("top") if isinstance(top_container, dict) else None
    if isinstance(top_list, list) and top_list:
        for idx, top_entry in enumerate(
            top_list[: int(OPTIMIZER_FINALIST_TOP_REFINED)], start=1
        ):
            if not isinstance(top_entry, dict):
                continue
            cand_params = top_entry.get("params")
            if not isinstance(cand_params, dict) or not cand_params:
                continue
            key = params_cache_key(cand_params)
            if key in seen_param_keys:
                continue
            seen_param_keys.add(key)
            summary = top_entry.get("summary") or refined_summary
            metrics = top_entry.get("metrics") or refined_metrics
            summary, metrics = _normalize_summary_metrics(
                summary, metrics, selection_reason=top_entry.get("selection_reason")
            )
            params_out = _apply_trade_side(_force_positive_exits(cand_params), args)
            if not getattr(args, "signal_block", True):
                params_out["signal_block_prev_bar_opposite"] = False
                params_out["impulse_atr_mult"] = 0.0
            if getattr(args, "entry_on_touch", False):
                params_out["entry_on_touch"] = True
            label = refined_source if idx == 1 else f"{refined_source}-top{idx}"
            entries.append(
                {
                    "params": params_out,
                    "summary": summary,
                    "metrics": metrics,
                    "selection_reason": top_entry.get("selection_reason"),
                    "source": refined_source,
                    "days": days_value,
                    "label": label,
                }
            )
    elif isinstance(refined_params, dict) and refined_params:
        refined_summary, refined_metrics = _normalize_summary_metrics(
            refined_summary, refined_metrics
        )
        params_out = _apply_trade_side(_force_positive_exits(refined_params), args)
        if not getattr(args, "signal_block", True):
            params_out["signal_block_prev_bar_opposite"] = False
            params_out["impulse_atr_mult"] = 0.0
        if getattr(args, "entry_on_touch", False):
            params_out["entry_on_touch"] = True
        entries.append(
            {
                "params": params_out,
                "summary": refined_summary,
                "metrics": refined_metrics,
                "source": refined_source,
                "days": days_value,
                "label": refined_source,
            }
        )

    if args.scan_lower_max_hold:
        for variant in day_data.get("lower_hold_variants", []):
            params = variant.get("params")
            if not isinstance(params, dict) or not params:
                continue
            summary = variant.get("summary") or refined_summary
            metrics = variant.get("metrics") or refined_metrics
            summary, metrics = _normalize_summary_metrics(summary, metrics)
            hold_val = variant.get("hold")
            label = f"{refined_source}-hold{hold_val}" if hold_val else refined_source
            params_out = _apply_trade_side(_force_positive_exits(params), args)
            if not getattr(args, "signal_block", True):
                params_out["signal_block_prev_bar_opposite"] = False
                params_out["impulse_atr_mult"] = 0.0
            if getattr(args, "entry_on_touch", False):
                params_out["entry_on_touch"] = True
            entries.append(
                {
                    "params": params_out,
                    "summary": summary,
                    "metrics": metrics,
                    "source": refined_source,
                    "days": days_value,
                    "label": label,
                }
            )

    return entries


def _collect_sweep_candidate_for_day(
    args: argparse.Namespace, day_data: dict
) -> Optional[dict]:
    days_value = day_data.get("days")
    record = day_data.get("sweep_record")
    if not isinstance(record, dict):
        return None
    params = record.get("best_params")
    if not isinstance(params, dict) or not params:
        return None
    summary = record.get("summary")
    metrics = record.get("metrics") or {}
    summary, metrics = _normalize_summary_metrics(
        summary, metrics, selection_reason=record.get("selection_reason")
    )
    if not isinstance(summary, dict):
        summary = {
            "median_sharpe": metrics.get("median_sharpe") or metrics.get("sharpe"),
            "annual_return_pct": (
                metrics.get("annual_return_pct")
                if metrics.get("annual_return_pct") is not None
                else (
                    metrics.get("annual_pct")
                    if metrics.get("annual_pct") is not None
                    else metrics.get("ann_return")
                )
            ),
            "worst_dd": metrics.get("worst_dd") or metrics.get("max_drawdown_pct"),
            "median_trades": (
                metrics.get("median_trades")
                if metrics.get("median_trades") is not None
                else metrics.get("trades")
            ),
        }
    params_out = _apply_trade_side(_force_positive_exits(params), args)
    if not getattr(args, "signal_block", True):
        params_out["signal_block_prev_bar_opposite"] = False
        params_out["impulse_atr_mult"] = 0.0
    if getattr(args, "entry_on_touch", False):
        params_out["entry_on_touch"] = True
    return {
        "params": params_out,
        "summary": summary,
        "metrics": metrics,
        "selection_reason": record.get("selection_reason"),
        "source": "sweep-best",
        "days": days_value,
        "label": "sweep-best",
    }


def _collect_sweep_candidates_for_day(
    args: argparse.Namespace, day_data: dict
) -> list[dict]:
    days_value = day_data.get("days")
    record = day_data.get("sweep_record")
    if not isinstance(record, dict):
        return []
    top_candidates = record.get("top_candidates")
    entries: list[dict] = []
    seen_param_keys: set[str] = set()
    best_entry = _collect_sweep_candidate_for_day(args, day_data)
    if isinstance(best_entry, dict):
        best_params = best_entry.get("params")
        if isinstance(best_params, dict) and best_params:
            seen_param_keys.add(params_cache_key(best_params))
        entries.append(best_entry)
    if isinstance(top_candidates, list) and top_candidates:
        next_rank = 2 if entries else 1
        for top_entry in top_candidates:
            if len(entries) >= int(OPTIMIZER_FINALIST_TOP_SWEEP):
                break
            if not isinstance(top_entry, dict):
                continue
            params = top_entry.get("params")
            if not isinstance(params, dict) or not params:
                continue
            summary, metrics = _normalize_summary_metrics(
                top_entry.get("summary"),
                top_entry.get("metrics"),
                selection_reason=top_entry.get("selection_reason"),
            )
            params_out = _apply_trade_side(_force_positive_exits(params), args)
            if not getattr(args, "signal_block", True):
                params_out["signal_block_prev_bar_opposite"] = False
                params_out["impulse_atr_mult"] = 0.0
            if getattr(args, "entry_on_touch", False):
                params_out["entry_on_touch"] = True
            key = params_cache_key(params_out)
            if key in seen_param_keys:
                continue
            seen_param_keys.add(key)
            label = "sweep-best" if next_rank == 1 else f"sweep-top{next_rank}"
            entries.append(
                {
                    "params": params_out,
                    "summary": summary,
                    "metrics": metrics,
                    "selection_reason": top_entry.get("selection_reason"),
                    "source": "sweep-best",
                    "days": days_value,
                    "label": label,
                }
            )
            next_rank += 1
    if not entries:
        single = _collect_sweep_candidate_for_day(args, day_data)
        if single:
            entries.append(single)
    return entries


def _run_candidate_stability(
    epic: str,
    args: argparse.Namespace,
    candidate: dict,
) -> dict:
    params = candidate.get("params")
    if not isinstance(params, dict) or not params:
        return {"passed": False}
    params = _apply_trade_side(_force_positive_exits(params), args)
    if not getattr(args, "signal_block", True):
        params["signal_block_prev_bar_opposite"] = False
        params["impulse_atr_mult"] = 0.0
    if getattr(args, "entry_on_touch", False):
        params["entry_on_touch"] = True
    days_value = candidate.get("days")
    absolute_only = bool(candidate.get("absolute_stability_only"))
    day_suffix = f"_d{days_value}" if days_value is not None else ""
    label = candidate.get("label") or candidate.get("source") or "candidate"
    suffix = f"{label}{day_suffix}"
    try:
        passed, fail_reasons = _stability_check_params(
            epic,
            params,
            args,
            suffix=suffix,
            days=days_value,
            absolute_only=absolute_only,
        )
    except RuntimeError as e:
        _record_run_issue(
            f"Stability check failed for {epic} label={label} days={days_value}: {e}"
        )
        print(f"[ERR] Stability check ({label}, days={days_value}) failed: {e}")
        return {"exit_code": 4}
    return {"passed": bool(passed), "fail_reasons": list(fail_reasons)}


def _wma_family_bucket(value: Any) -> str:
    try:
        wma = int(value or 0)
    except Exception:
        wma = 0
    if wma <= 15:
        return "wma_00_15"
    if wma <= 25:
        return "wma_16_25"
    if wma <= 35:
        return "wma_26_35"
    if wma <= 45:
        return "wma_36_45"
    if wma <= 60:
        return "wma_46_60"
    if wma <= 90:
        return "wma_61_90"
    return "wma_91_plus"


def _candidate_family_key(candidate: Mapping[str, Any] | None) -> tuple[Any, ...]:
    params = candidate.get("params") if isinstance(candidate, Mapping) else None
    if not isinstance(params, Mapping):
        return (
            candidate.get("days") if isinstance(candidate, Mapping) else None,
            "missing",
        )
    p = apply_vse_filter_defaults(dict(params), strip_unused=True)
    regime = str(p.get("regime_filter_mode") or "off").strip().lower()
    htf_mode = (
        str(resolve_htf_filter_mode(p) or p.get("htf_filter_mode") or "off")
        .strip()
        .lower()
    )
    if htf_mode in {"", "none", "null"}:
        htf_mode = "off"
    elif htf_mode.startswith("wma"):
        htf_mode = "wma"
    entry_volume = str(p.get("entry_volume_filter_mode") or "none").strip().lower()
    vol_exit = str(p.get("vol_exit_mode") or "entry").strip().lower()
    try:
        hold = int(p.get("max_hold_days") or 0)
    except Exception:
        hold = 0
    return (
        candidate.get("days") if isinstance(candidate, Mapping) else None,
        regime,
        htf_mode,
        _wma_family_bucket(p.get("wma_period")),
        hold,
        entry_volume,
        vol_exit,
        bool(p.get("trailing_stop_extreme")),
    )


def _candidate_rank_key(candidate: Mapping[str, Any] | None) -> tuple[Any, ...]:
    if not isinstance(candidate, Mapping):
        return tuple()
    score = candidate.get("score")
    if isinstance(score, tuple):
        return score
    if isinstance(score, list):
        return tuple(score)
    return tuple()


def _family_diversify_candidate_pool(
    candidates: list[dict], *, per_family_cap: int = 2
) -> list[dict]:
    ranked = sorted(candidates, key=_candidate_rank_key, reverse=True)
    selected: list[dict] = []
    family_counts: dict[tuple[Any, ...], int] = {}
    selected_ids: set[int] = set()

    for cand in ranked:
        family_key = _candidate_family_key(cand)
        cand["family_key"] = family_key
        if family_key in family_counts:
            continue
        family_counts[family_key] = 1
        selected.append(cand)
        selected_ids.add(id(cand))

    for cand in ranked:
        if id(cand) in selected_ids:
            continue
        family_key = cand.get("family_key") if isinstance(cand, dict) else None
        if not isinstance(family_key, tuple):
            family_key = _candidate_family_key(cand)
            cand["family_key"] = family_key
        count = int(family_counts.get(family_key, 0))
        if count >= int(max(1, per_family_cap)):
            continue
        family_counts[family_key] = count + 1
        selected.append(cand)
        selected_ids.add(id(cand))
    return selected


def _dedupe_candidate_pool(candidates: list[dict]) -> list[dict]:
    out: list[dict] = []
    seen: set[tuple[Any, str]] = set()
    for cand in candidates:
        params = cand.get("params") if isinstance(cand, dict) else None
        if not isinstance(params, dict) or not params:
            continue
        key = (
            cand.get("days"),
            params_cache_key(params),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(cand)
    return out


def _candidate_meets_policy_qualification(
    candidate: Mapping[str, Any] | None,
    *,
    current_override_profile: Mapping[str, Any] | None = None,
) -> bool:
    if not isinstance(candidate, Mapping):
        return False
    reason = candidate.get("selection_reason")
    if not isinstance(reason, Mapping):
        return False
    if bool(reason.get("qualification_passed")):
        return True
    qual_reasons_raw = reason.get("qualification_reasons")
    if not isinstance(qual_reasons_raw, list) or not qual_reasons_raw:
        return False
    qual_reasons = [str(item).strip() for item in qual_reasons_raw if str(item).strip()]
    if not qual_reasons:
        return False
    baseline_only = all(
        item.startswith("baseline_outperformance") for item in qual_reasons
    )
    if not baseline_only:
        return False
    if isinstance(current_override_profile, Mapping) and bool(
        current_override_profile.get("passed")
    ):
        return False
    if isinstance(reason, dict):
        reason["qualification_relaxed"] = True
        reason["qualification_relaxed_reason"] = "no_exact_accepted_baseline"
    return True


def _crypto_promotion_confirmation_days(
    explicit_day_values: list[int],
) -> Optional[int]:
    eligible: list[int] = []
    for day in explicit_day_values:
        try:
            value = int(day)
        except Exception:
            continue
        if value >= int(CRYPTO_PROMOTION_CONFIRM_MIN_DAYS):
            eligible.append(value)
    if not eligible:
        return None
    return max(eligible)


def main() -> int:
    global _CURRENT_RUN_EPIC
    _RUN_ISSUES.clear()
    _CURRENT_RUN_EPIC = None
    _enable_line_buffered_stdio()
    ap = argparse.ArgumentParser(
        description="VSE optimize-refine-validate pipeline with optional auto-update"
    )
    ap.add_argument("--epic", required=True)
    ap.add_argument(
        "--days",
        type=int,
        action="append",
        default=None,
        help="Limit sweep/refine to the most recent N days (repeat to test multiple windows; default = full history)",
    )
    ap.add_argument("--capital", type=float, default=10_000.0)
    ap.add_argument("--risk", type=float, default=0.01)
    ap.add_argument(
        "--objective",
        choices=["robust", "raw"],
        default="robust",
        help="Candidate selection objective (default: robust).",
    )
    ap.add_argument("--min-trades", type=int, default=0)
    ap.add_argument(
        "--min-winrate",
        type=float,
        default=None,
        help="Minimum win rate percentage to require during sweep/refine",
    )
    ap.add_argument(
        "--fast", action="store_true", help="Use faster grid in find_best_by_sharpe"
    )
    ap.add_argument(
        "--stage2-mode",
        choices=["local", "grid"],
        default="local",
        help="Stage 2 refinement mode for find_best_by_sharpe (default: local toggles).",
    )
    ap.add_argument(
        "--target-dd", type=float, default=5.0, help="Refine: max allowed abs worst DD"
    )
    ap.add_argument(
        "--top",
        type=int,
        default=1,
        help="Refine: how many top variants to consider (default 1)",
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="Persist optimizer artifacts and write passing params to data/overrides_custom.json. Omit for full dry run.",
    )
    ap.add_argument(
        "--max-wma",
        type=int,
        default=None,
        help="Cap WMA period used during sweep/refine (e.g., 60)",
    )
    ap.add_argument(
        "--scan-lower-max-hold",
        action="store_true",
        help="Re-evaluate refined variants with smaller max_hold_days if available.",
    )
    ap.add_argument(
        "--refresh-gslo",
        action="store_true",
        help="Refresh GSLO min stop distance from Capital.com before sweep/refine.",
    )
    signal_group = ap.add_mutually_exclusive_group()
    signal_group.add_argument(
        "--signal-block",
        dest="signal_block",
        action="store_true",
        help="Apply setup-of-the-day block defaults for VSE; previous-bar opposite remains sweepable (default).",
    )
    signal_group.add_argument(
        "--no-signal-block",
        dest="signal_block",
        action="store_false",
        help="Disable setup-of-the-day blocks (previous-bar opposite and impulse block) for VSE.",
    )
    ap.set_defaults(signal_block=True)
    ap.add_argument(
        "--entry-on-touch",
        action="store_true",
        help="Optimize/validate VSE using entry-on-touch (intrabar touch) instead of close-based entries.",
    )
    ap.add_argument(
        "--entry-on-touch-hourly",
        action="store_true",
        help="Optimize/validate VSE by freezing each completed daily signal and confirming it on the next trading day with cached closed 1h candles. Implies --entry-on-touch.",
    )
    ap.add_argument(
        "--trade-side",
        choices=["both", "long", "short"],
        default=None,
        help="Optional side filter for VSE: long-only, short-only, or both (default).",
    )

    # Optional: pass-through stability thresholds
    ap.add_argument("--stab-min-windows", type=int, default=None)
    ap.add_argument("--stab-median-trades-min", type=int, default=None)
    ap.add_argument("--stab-pos-sharpe-frac-min", type=float, default=None)
    ap.add_argument("--stab-median-sharpe-min", type=float, default=None)
    ap.add_argument("--stab-beat-frac-min", type=float, default=None)
    ap.add_argument("--stab-median-sharpe-edge", type=float, default=None)
    ap.add_argument("--stab-dd-worst-add-max", type=float, default=None)
    ap.add_argument("--stab-dd-abs-max", type=float, default=None)
    args = ap.parse_args()
    args.objective = normalize_objective(args.objective)
    args._artifact_root = os.path.join(ROOT, "data")
    args._dry_run_tmp = None
    if not bool(args.apply):
        dry_run_tmp = _create_dry_run_artifact_root()
        args._dry_run_tmp = dry_run_tmp
        args._artifact_root = dry_run_tmp

    epic = args.epic.strip().upper()
    _CURRENT_RUN_EPIC = epic
    print(
        f"\n===== START vse_optimize_and_update epic={epic} pid={os.getpid()} "
        f"ts={datetime.now(timezone.utc).isoformat()} ====="
    )
    if not bool(args.apply):
        print(
            f"> Dry run mode: repo writes disabled, artifacts in {args._artifact_root}"
        )

    raw_days: list[int] = []
    if isinstance(args.days, list) and args.days:
        raw_days = [int(d) for d in args.days if d is not None]

    if raw_days:
        day_values = sorted(set(raw_days))
    else:
        day_values = [None]
    explicit_day_values = sorted(set(raw_days)) if raw_days else []
    crypto_promotion_confirm_days = _crypto_promotion_confirmation_days(
        explicit_day_values
    )

    hourly_refresh_days: Optional[int] = None
    if bool(args.entry_on_touch_hourly):
        fallback_day_candles = (
            max(int(d) for d in raw_days if d is not None)
            if raw_days
            else (500 if _is_crypto_epic(epic) else 1000)
        )
        hourly_refresh_days = _required_hourly_refresh_days(epic, fallback_day_candles)

    if args.refresh_gslo:
        _refresh_gslo_min_stop(epic)
    try:
        _refresh_candles(
            epic,
            include_hourly=bool(args.entry_on_touch_hourly),
            hourly_days=hourly_refresh_days,
        )
    except Exception as e:
        print(
            f"[WARN] Candle refresh raised exception: {e}; proceeding with existing cache"
        )

    args._current_overrides = _force_positive_exits(
        _strategy_param_overrides("Volume Second Entry", epic=epic, symbol=None) or {}
    )

    day_runs: list[dict] = []
    for day in day_values:
        prep = _prepare_pipeline_for_days(epic, args, day)
        exit_code = prep.get("exit_code", 0)
        if exit_code not in (0,):
            _cleanup_dry_run_tmp(args)
            return exit_code
        day_runs.append(prep)

    candidates: list[dict] = []
    for run in day_runs:
        candidates.extend(_collect_refined_candidates_for_day(args, run))
        candidates.extend(_collect_sweep_candidates_for_day(args, run))

    candidates = _dedupe_candidate_pool(candidates)
    stat_env_cache: Dict[tuple[str, int, bool], Dict[str, Any]] = {}
    current_stat_cache: Dict[tuple[str, int, bool, str], Dict[str, Any]] = {}
    crypto_confirmation_cache: Dict[tuple[str, int], bool] = {}

    if not candidates:
        if args.apply:
            print("> Not applying since no candidate parameters were collected")
        _cleanup_dry_run_tmp(args)
        return 1

    for cand in candidates:
        params = cand.get("params") if isinstance(cand, dict) else {}
        summary, metrics = _normalize_summary_metrics(
            cand.get("summary") if isinstance(cand, dict) else {},
            cand.get("metrics") if isinstance(cand, dict) else {},
            selection_reason=(
                cand.get("selection_reason") if isinstance(cand, dict) else None
            ),
        )
        cand["summary"] = summary
        cand["metrics"] = metrics
        penalty, penalty_info = _selection_penalty(
            params if isinstance(params, dict) else {}, summary, epic=epic
        )
        touch_pen = float(penalty_info.get("touch_fragility_penalty", 0.0) or 0.0)
        recent_pen = float(penalty_info.get("recent_behavior_penalty", 0.0) or 0.0)
        touch_pen_comps = penalty_info.get("touch_fragility_penalty_components") or {}
        recent_pen_comps = penalty_info.get("recent_behavior_penalty_components") or {}
        cand["selection_penalty_total"] = float(penalty)
        cand["touch_fragility_penalty"] = touch_pen
        cand["touch_fragility_penalty_components"] = touch_pen_comps
        cand["recent_behavior_penalty"] = recent_pen
        cand["recent_behavior_penalty_components"] = recent_pen_comps
        cand["selection_reason"] = build_selection_reason(
            summary,
            metrics,
            epic=epic,
            penalty=penalty,
            objective=args.objective,
            touch_penalty=touch_pen,
            recent_penalty=recent_pen,
        )
        if isinstance(cand["selection_reason"], dict):
            cand["selection_reason"]["touch_fragility_penalty_components"] = dict(
                touch_pen_comps
            )
            cand["selection_reason"]["recent_behavior_penalty_components"] = dict(
                recent_pen_comps
            )
        cand["score"] = _score_candidate(cand, epic=epic, objective=args.objective)
        cand["robust_score"] = _score_candidate(cand, epic=epic, objective="robust")

    candidates = _apply_cross_run_small_wma_off_guard(
        candidates,
        epic=epic,
        day_values=day_values,
    )
    qualified_candidates = []
    for cand in candidates:
        current_profile = _current_override_stat_profile(
            epic,
            args,
            days_value=cand.get("days") if isinstance(cand, dict) else None,
            env_cache=stat_env_cache,
            profile_cache=current_stat_cache,
        )
        if isinstance(cand, dict):
            cand["current_override_stat_profile"] = current_profile
        if _candidate_meets_policy_qualification(
            cand,
            current_override_profile=current_profile,
        ):
            qualified_candidates.append(cand)
    if qualified_candidates:
        candidates = qualified_candidates
    if candidates:
        candidates = _family_diversify_candidate_pool(candidates)
    stat_groups: Dict[Any, list[dict]] = {}
    for cand in candidates:
        params = cand.get("params") if isinstance(cand, dict) else None
        if not isinstance(params, dict) or not params:
            continue
        env = _load_stat_eval_environment(
            epic,
            days_value=cand.get("days"),
            entry_on_touch_hourly=bool(getattr(args, "entry_on_touch_hourly", False)),
            cache=stat_env_cache,
        )
        df_env = env.get("df")
        base_policy_score = float(
            (
                (cand.get("selection_reason") or {}) if isinstance(cand, dict) else {}
            ).get("policy_score")
            or 0.0
        )
        if not isinstance(df_env, pd.DataFrame) or df_env.empty:
            profile = {
                "stats_policy_version": STATS_POLICY_VERSION,
                "acceptance_class": acceptance_class(epic),
                "days_window": _candidate_days_window(epic, cand.get("days")),
                "passed": False,
                "reasons": ["daily_cache_missing"],
                "train": {},
                "holdout": {},
                "search": {
                    "effective_trials": float(
                        acceptance_config(epic).get("proxy_trials", 1.0)
                    ),
                    "pbo": None,
                    "pbo_combos": 0,
                },
                "mc": {},
                "simplicity_score": 0.0,
            }
        else:
            profile = build_stat_profile(
                epic,
                df_env,
                params,
                capital=float(args.capital),
                risk=float(args.risk),
                signal_block=bool(args.signal_block),
                days_window=None,
                touch_hourly_source=env.get("touch_hourly_source"),
                require_touch_hourly=bool(
                    getattr(args, "entry_on_touch_hourly", False)
                ),
                proxy_mode=False,
            )
        cand["stat_profile"] = profile
        stat_score = score_statistical_acceptance(
            profile, base_policy_score=base_policy_score
        )
        cand["stat_score"] = float(stat_score.get("score") or 0.0)
        cand["stat_score_components"] = dict(stat_score.get("components") or {})
        if isinstance(cand.get("selection_reason"), dict):
            cand["selection_reason"]["statistical_acceptance"] = (
                acceptance_record_for_json(
                    profile,
                    base_policy_score=base_policy_score,
                )
            )
        stat_groups.setdefault(cand.get("days"), []).append(cand)

    for day_key, group in stat_groups.items():
        family_count = len(
            {
                (
                    cand.get("family_key")
                    if isinstance(cand, dict)
                    and isinstance(cand.get("family_key"), tuple)
                    else _candidate_family_key(cand)
                )
                for cand in group
            }
        )
        train_series = []
        for cand in group:
            profile = cand.get("stat_profile")
            series = (
                profile.get("_train_returns") if isinstance(profile, dict) else None
            )
            if isinstance(series, pd.Series) and not series.empty:
                train_series.append(series)
        eff_trials = (
            effective_trial_count_from_returns(train_series)
            if train_series
            else float(acceptance_config(epic).get("proxy_trials", 1.0))
        )
        pbo_info = cscv_pbo(
            train_series, n_slices=(8 if acceptance_class(epic) == "crypto" else 10)
        )
        for cand in group:
            profile = cand.get("stat_profile")
            if not isinstance(profile, dict):
                continue
            base_policy_score = float(
                (
                    (cand.get("selection_reason") or {})
                    if isinstance(cand, dict)
                    else {}
                ).get("policy_score")
                or 0.0
            )
            finalized = finalize_stat_profile(
                profile,
                search_effective_trials=eff_trials,
                search_family_count=family_count,
                pbo=pbo_info.get("pbo"),
                pbo_combos=int(pbo_info.get("combos") or 0),
                proxy_mode=False,
            )
            cand["stat_profile"] = finalized
            stat_score = score_statistical_acceptance(
                finalized, base_policy_score=base_policy_score
            )
            cand["stat_score"] = float(stat_score.get("score") or 0.0)
            cand["stat_score_components"] = dict(stat_score.get("components") or {})
            if isinstance(cand.get("selection_reason"), dict):
                cand["selection_reason"]["statistical_acceptance"] = (
                    acceptance_record_for_json(
                        finalized,
                        base_policy_score=base_policy_score,
                    )
                )
    if not candidates:
        print(
            "> No new candidate survived policy qualification / cross-run HTF guard; falling back to current overrides"
        )
    else:
        stat_passed_candidates = [
            cand
            for cand in candidates
            if bool(
                (
                    (cand.get("stat_profile") or {}) if isinstance(cand, dict) else {}
                ).get("passed")
            )
        ]
        if stat_passed_candidates:
            candidates = stat_passed_candidates
        else:
            print(
                "> No new candidate survived statistical acceptance; falling back to current overrides"
            )
            candidates = []
    try:
        for cand in candidates:
            current_profile = _current_override_stat_profile(
                epic,
                args,
                days_value=cand.get("days"),
                env_cache=stat_env_cache,
                profile_cache=current_stat_cache,
            )
            cand["current_override_stat_profile"] = current_profile
            cand["absolute_stability_only"] = not bool(
                isinstance(current_profile, dict) and current_profile.get("passed")
            )
        if candidates:
            candidates.sort(
                key=lambda c: (c.get("stat_score", 0.0), c.get("score", tuple())),
                reverse=True,
            )

        chosen = None
        for cand in candidates:
            label = cand.get("label") or cand.get("source") or "candidate"
            days_val = cand.get("days")
            pen = float(cand.get("selection_penalty_total") or 0.0)
            touch_pen = float(cand.get("touch_fragility_penalty") or 0.0)
            recent_pen = float(cand.get("recent_behavior_penalty") or 0.0)
            summary = cand.get("summary") if isinstance(cand, dict) else {}
            metrics = cand.get("metrics") if isinstance(cand, dict) else {}
            if not isinstance(summary, dict):
                summary = {}
            if not isinstance(metrics, dict):
                metrics = {}
            med_sh = (
                summary.get("median_sharpe")
                if summary.get("median_sharpe") is not None
                else (
                    metrics.get("median_sharpe")
                    if metrics.get("median_sharpe") is not None
                    else metrics.get("sharpe")
                )
            )
            beat_frac = summary.get("beat_frac")
            worst_dd = (
                summary.get("worst_dd")
                if summary.get("worst_dd") is not None
                else (
                    metrics.get("max_dd_pct")
                    if metrics.get("max_dd_pct") is not None
                    else metrics.get("max_drawdown_pct")
                )
            )
            windows = int(summary.get("windows") or 0)
            pos_frac = summary.get("pos_sharpe_frac")
            raw_sh = metrics.get("sharpe")
            selection_reason = (
                cand.get("selection_reason") if isinstance(cand, dict) else {}
            )
            extra = []
            if windows:
                extra.append(f"windows={windows}")
            if med_sh is not None:
                extra.append(f"med_sh={float(med_sh):.3f}")
            if beat_frac is not None:
                extra.append(f"beat={float(beat_frac):.2f}")
            if pos_frac is not None:
                extra.append(f"pos={float(pos_frac):.2f}")
            if worst_dd is not None:
                extra.append(f"worst_dd={float(worst_dd):.2f}")
            if raw_sh is not None:
                extra.append(f"raw_sh={float(raw_sh):.3f}")
            if pen > 0:
                extra.append(f"sel_pen={pen:.3f}")
            if touch_pen > 0:
                extra.append(f"touch_pen={touch_pen:.3f}")
            if recent_pen > 0:
                extra.append(f"recent_pen={recent_pen:.3f}")
            extra_txt = (" | " + " ".join(extra)) if extra else ""
            print(
                f"> Stability queue → {label} (days={days_val if days_val is not None else 'ALL'}) "
                f"rank={cand['score']}{extra_txt}"
            )
            if isinstance(selection_reason, dict) and selection_reason:
                print(f"  reason: {_format_selection_reason(selection_reason)}")
            stat_profile = cand.get("stat_profile") if isinstance(cand, dict) else None
            if isinstance(stat_profile, dict):
                print(f"  stats: {_stat_summary_text(stat_profile)}")
            current_stat_profile = (
                cand.get("current_override_stat_profile")
                if isinstance(cand, dict)
                else None
            )
            if isinstance(current_stat_profile, dict) and not bool(
                current_stat_profile.get("passed")
            ):
                print(
                    "  baseline: current overrides not statistically accepted; using absolute stability only"
                )
            result = _run_candidate_stability(epic, args, cand)
            exit_code = result.get("exit_code")
            if exit_code not in (None, 0):
                return exit_code
            if not result.get("passed"):
                continue
            if _is_crypto_epic(epic) and explicit_day_values:
                candidate_window = _candidate_days_window(epic, days_val)
                if candidate_window < int(CRYPTO_PROMOTION_CONFIRM_MIN_DAYS):
                    if crypto_promotion_confirm_days is None:
                        print(
                            f"> Crypto promotion guard rejected {label} "
                            f"(days={days_val if days_val is not None else 'ALL'}): "
                            f"no configured confirmation horizon >= {CRYPTO_PROMOTION_CONFIRM_MIN_DAYS}"
                        )
                        continue
                    if int(crypto_promotion_confirm_days) > int(candidate_window):
                        print(
                            f"> Crypto promotion confirmation → {label} "
                            f"(days={days_val if days_val is not None else 'ALL'}) "
                            f"must also pass days={int(crypto_promotion_confirm_days)}"
                        )
                        params = cand.get("params") if isinstance(cand, dict) else None
                        if not isinstance(params, dict) or not params:
                            continue
                        confirm_key = (
                            params_cache_key(params),
                            int(crypto_promotion_confirm_days),
                        )
                        confirm_passed = crypto_confirmation_cache.get(confirm_key)
                        if confirm_passed is None:
                            confirm_current_profile = _current_override_stat_profile(
                                epic,
                                args,
                                days_value=int(crypto_promotion_confirm_days),
                                env_cache=stat_env_cache,
                                profile_cache=current_stat_cache,
                            )
                            confirm_absolute_only = not bool(
                                isinstance(confirm_current_profile, dict)
                                and confirm_current_profile.get("passed")
                            )
                            if isinstance(confirm_current_profile, dict) and not bool(
                                confirm_current_profile.get("passed")
                            ):
                                print(
                                    "  baseline(confirm): current overrides not statistically accepted; using absolute stability only"
                                )
                            confirm_candidate = dict(cand)
                            confirm_candidate["days"] = int(
                                crypto_promotion_confirm_days
                            )
                            confirm_candidate["label"] = (
                                f"{label}-confirm{int(crypto_promotion_confirm_days)}"
                            )
                            confirm_candidate["absolute_stability_only"] = (
                                confirm_absolute_only
                            )
                            confirm_result = _run_candidate_stability(
                                epic, args, confirm_candidate
                            )
                            exit_code = confirm_result.get("exit_code")
                            if exit_code not in (None, 0):
                                return exit_code
                            confirm_passed = bool(confirm_result.get("passed"))
                            crypto_confirmation_cache[confirm_key] = confirm_passed
                        if not bool(confirm_passed):
                            print(
                                f"> Crypto promotion guard rejected {label} "
                                f"(days={days_val if days_val is not None else 'ALL'}): "
                                f"failed confirmation stability at days={int(crypto_promotion_confirm_days)}"
                            )
                            continue
                        cand["promotion_confirmation_days"] = int(
                            crypto_promotion_confirm_days
                        )
                        if isinstance(selection_reason, dict):
                            selection_reason["crypto_promotion_confirmation_days"] = (
                                int(crypto_promotion_confirm_days)
                            )
                            selection_reason["crypto_promotion_confirmation_passed"] = (
                                True
                            )
            chosen = cand
            break

        if chosen and chosen.get("params"):
            params = chosen["params"]
            source = chosen.get("source", "refined")
            days_label = chosen.get("days")
            confirmation_days = chosen.get("promotion_confirmation_days")
            selection_reason = (
                chosen.get("selection_reason") if isinstance(chosen, dict) else None
            )
            if isinstance(selection_reason, dict) and selection_reason:
                print(f"> Winner reason: {_format_selection_reason(selection_reason)}")
            if args.apply:
                with _apply_lock():
                    path = _write_overrides(epic, params)
                    stat_profile = (
                        chosen.get("stat_profile") if isinstance(chosen, dict) else None
                    )
                    if isinstance(stat_profile, dict):
                        save_model_acceptance_record(
                            epic,
                            params,
                            acceptance_record_for_json(
                                stat_profile,
                                base_policy_score=float(
                                    (selection_reason or {}).get("policy_score") or 0.0
                                ),
                            ),
                        )
                    override_event: Dict[str, Any] = {
                        "source": source,
                        "strategy": "volume second entry",
                        "epic": epic,
                        "days": days_label,
                        "objective": args.objective,
                        "params": _force_positive_exits(params),
                        "selection_reason": (
                            selection_reason
                            if isinstance(selection_reason, dict)
                            else None
                        ),
                    }
                    if confirmation_days is not None:
                        override_event["confirmation_days"] = int(confirmation_days)
                    override_event_path = append_override_event_record(
                        repo_root=ROOT,
                        record=override_event,
                    )
                    hist_path = _append_strategy_history(
                        epic,
                        params,
                        strat="volume second entry",
                        source=source,
                        days=days_label,
                        confirmation_days=confirmation_days,
                        objective=args.objective,
                        selection_reason=(
                            selection_reason
                            if isinstance(selection_reason, dict)
                            else None
                        ),
                    )
                if days_label is None:
                    print(
                        f"> Updated overrides for {epic} ({source}, days=ALL) -> {path}"
                    )
                else:
                    print(
                        f"> Updated overrides for {epic} ({source}, days={days_label}) -> {path}"
                    )
                if isinstance(chosen.get("stat_profile"), dict):
                    print(f"> Saved model acceptance -> {MODEL_ACCEPTANCE_PATH}")
                print(f"> Appended override event -> {override_event_path}")
                print(f"> Appended strategy history entry -> {hist_path}")
            return 0

        # No new candidate passed; retest current overrides before deactivating
        current_params = (
            args._current_overrides
            if isinstance(getattr(args, "_current_overrides", None), dict)
            else {}
        )
        current_passed = False
        deactivation_result: Optional[Dict[str, Any]] = None
        if current_params:
            fallback_days = max(
                (int(d) for d in day_values if d is not None), default=None
            )
            current_stat_profile = _current_override_stat_profile(
                epic,
                args,
                days_value=fallback_days,
                env_cache=stat_env_cache,
                profile_cache=current_stat_cache,
            )
            if isinstance(current_stat_profile, dict) and bool(
                current_stat_profile.get("passed")
            ):
                label_days = fallback_days if fallback_days is not None else "ALL"
                print(f"> Stability queue → current overrides (days={label_days})")
                print(f"  stats: {_stat_summary_text(current_stat_profile)}")
                cur_candidate = {
                    "params": current_params,
                    "source": "current",
                    "label": "current",
                    "days": fallback_days,
                    "absolute_stability_only": False,
                }
                cur_result = _run_candidate_stability(epic, args, cur_candidate)
                exit_code = cur_result.get("exit_code")
                if exit_code not in (None, 0):
                    return exit_code
                current_passed = bool(cur_result.get("passed"))
                if not current_passed:
                    deactivation_result = _persist_current_override_deactivation(
                        epic,
                        args,
                        days_value=fallback_days,
                        current_params=current_params,
                        current_stat_profile=current_stat_profile,
                        stability_fail_reasons=list(
                            cur_result.get("fail_reasons") or []
                        ),
                    )
            else:
                print(
                    "> Current overrides are not statistically accepted; not keeping them as fallback"
                )
                deactivation_result = _persist_current_override_deactivation(
                    epic,
                    args,
                    days_value=fallback_days,
                    current_params=current_params,
                    current_stat_profile=current_stat_profile,
                )
        else:
            print("> No current overrides found to re-test")

        if current_passed:
            print("> Current overrides remain stable; no update applied")
            return 0
        if isinstance(deactivation_result, dict):
            print(
                "> Disabled current overrides after validation failure "
                f"({deactivation_result.get('failure_kind')})"
            )
            print(
                f"> Saved model acceptance -> {deactivation_result.get('model_acceptance_path')}"
            )
            print(
                f"> Appended override event -> {deactivation_result.get('event_path')}"
            )
        if args.apply:
            print("> Not applying since no candidate (short or long) passed stability")
        return 1
    finally:
        _cleanup_dry_run_tmp(args)


if __name__ == "__main__":
    _enable_line_buffered_stdio()
    _start_time = time.perf_counter()
    _started_at = datetime.now(timezone.utc)
    _exit_code = 1
    _exception_text: Optional[str] = None
    try:
        _exit_code = main()
    except Exception:
        _exception_text = traceback.format_exc()
        _record_run_issue("Unhandled exception in vse_optimize_and_update")
        _record_run_issue(_exception_text)
        raise
    finally:
        _elapsed = time.perf_counter() - _start_time
        _elapsed_msg = _format_duration(_elapsed)
        _finished_at_dt = datetime.now(timezone.utc)
        _finished_at = _finished_at_dt.isoformat()
        _notify_owner_run_issues(
            exit_code=int(_exit_code),
            started_at=_started_at,
            finished_at=_finished_at_dt,
            runtime_seconds=_elapsed,
            exception_text=_exception_text,
        )
        print(
            f"===== END vse_optimize_and_update exit={_exit_code} ts={_finished_at} ====="
        )
        print(
            f"> Total runtime: {_elapsed_msg} (start={_started_at.isoformat()}, end={_finished_at})"
        )
    sys.exit(_exit_code)
