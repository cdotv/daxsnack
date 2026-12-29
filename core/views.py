import json
import os
import hmac
import hashlib
import time
import math
import subprocess
from collections import deque
from functools import wraps
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Set, List
from django.conf import settings
from django.http import JsonResponse, HttpResponse
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.cache import cache_page, never_cache
from django.shortcuts import render
from django.core.cache import cache
from django.utils import timezone
from .models import Quote, Subscription
from core.benchmark_catalog import BENCHMARK_ANCHOR_DATE, BENCHMARKS
from core.capital_auth import (
    get_token_headers,
    get_token_headers_with_retry,
    CAPITAL_BASE,
)
from core.management.commands.setup_of_the_day import fetch_last_n_day_candles
from core.management.commands.setup_of_the_day import (
    _strategy_param_overrides,  # type: ignore
    _load_candles_cache,  # type: ignore
)
from core.redis_cache import get_redis_client
from core.mail_delivery import build_multipart_message
from core.privacy import subscriber_log_id
from core.subscription_tokens import (
    SubscriptionTokenError,
    build_confirmation_link,
    read_subscription_token,
)
import requests
from django_ratelimit.decorators import ratelimit

GSLO_EPS = 1e-6


def _fetch_open_positions_map(
    cache_key: str = "capital_open_positions_map_v1", ttl: int = 45
) -> Optional[Dict[str, Set[str]]]:
    """
    Return a map of epic -> set of open directions from the Capital.com API.
    Cached briefly to avoid repeated network calls when rendering the dashboard.
    """
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return {str(k): set(v) for k, v in cached.items()}
    except Exception:
        cached = None

    try:
        headers = get_token_headers_with_retry(retries=2, base_delay=0.5)
    except Exception:
        return None

    hdrs = dict(headers)
    try:
        from decouple import config as _dc

        api_key = _dc("CAPITAL_API_KEY", default=None)
        if api_key:
            hdrs["X-CAP-API-KEY"] = api_key
    except Exception:
        pass
    hdrs.setdefault("Accept", "application/json")
    hdrs.setdefault("Content-Type", "application/json")

    try:
        resp = requests.get(
            f"{CAPITAL_BASE}/api/v1/positions", headers=hdrs, timeout=20
        )
        if not resp.ok:
            return None
        try:
            payload = resp.json()
        except Exception:
            payload = None
        items = []
        if isinstance(payload, dict):
            items = payload.get("positions") or payload.get("list") or []
        elif isinstance(payload, list):
            items = payload
        mapping: Dict[str, Set[str]] = {}
        for it in items:
            mkt = (it or {}).get("market") or {}
            pos = (it or {}).get("position") or it or {}
            epic = mkt.get("epic") or pos.get("epic") or it.get("epic")
            direction = (
                (pos.get("direction") or it.get("direction") or "").strip().upper()
            )
            if not epic:
                continue
            epic_key = str(epic).upper()
            mapping.setdefault(epic_key, set()).add(direction)
        try:
            cache.set(cache_key, {k: list(v) for k, v in mapping.items()}, ttl)
        except Exception:
            pass
        return mapping
    except Exception:
        return None


def _safe_float(val):
    try:
        f = float(val)
    except Exception:
        return None
    return f if math.isfinite(f) else None


def _safe_parse_iso_ts(val: Any) -> Optional[datetime]:
    try:
        s = str(val or "").strip()
        if not s:
            return None
        if "T" not in s and len(s) >= 10:
            s = s[:10] + "T00:00:00+00:00"
        s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt
    except Exception:
        return None


def _format_version_display(version_number: Any) -> Optional[str]:
    try:
        value = int(version_number)
    except Exception:
        return None
    if value < 0:
        return None
    left = value // 1000
    right = value % 1000
    return f"{left}.{right:03d}"


def _read_tail_jsonl(path: str, max_lines: int = 12) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    try:
        if not os.path.exists(path):
            return rows
        with open(path, "r", encoding="utf-8") as f:
            for line in deque(f, maxlen=max_lines):
                raw = str(line or "").strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except Exception:
        return []
    return rows


def _normalize_epic_list(value: Any) -> List[str]:
    items: List[str] = []
    seen: Set[str] = set()
    if not isinstance(value, list):
        return items
    for raw in value:
        epic = str(raw or "").strip().upper()
        if not epic or epic in seen:
            continue
        seen.add(epic)
        items.append(epic)
    return items


PUBLIC_ACTIVITY_GIT_COMMIT_MESSAGE_EXCLUDE = {
    "Update instrument_gate.json",
    "Update overrides_custom.json",
}


def _git_log_command_for_repo(repo_root: str, *, max_count: int = 12) -> list[str]:
    root = str(repo_root or "").strip()
    if not root:
        return []
    # Bare repos expose the freshest received commit history on this server.
    if root.endswith(".git") or (
        os.path.isfile(os.path.join(root, "HEAD"))
        and os.path.isdir(os.path.join(root, "objects"))
        and not os.path.isdir(os.path.join(root, ".git"))
    ):
        return [
            "git",
            f"--git-dir={root}",
            "log",
            f"-{int(max_count)}",
            "--date=iso-strict",
            "--pretty=format:%cI%x00%s%x1e",
        ]
    return [
        "git",
        "-C",
        root,
        "log",
        f"-{int(max_count)}",
        "--date=iso-strict",
        "--pretty=format:%cI%x00%s%x1e",
    ]


def _default_public_git_repo_root() -> str:
    candidates = [
        getattr(settings, "LIVE_REPO_BARE_PATH", None),
        getattr(settings, "LIVE_REPO_CHECKOUT_PATH", None),
        getattr(settings, "BASE_DIR", None),
    ]
    for candidate in candidates:
        root = str(candidate or "").strip()
        if root and os.path.isdir(root):
            return root
    return str(getattr(settings, "BASE_DIR", "") or "").strip()


def _latest_git_commit_activity(
    repo_root: Optional[str] = None,
    *,
    cache_key: str = "public_activity_latest_git_commit_v3",
    ttl: int = 60,
) -> Optional[Dict[str, Any]]:
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return dict(cached)
    except Exception:
        pass

    root = str(repo_root or _default_public_git_repo_root() or "").strip()
    if not root:
        return None

    try:
        proc = subprocess.run(
            _git_log_command_for_repo(root),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except Exception:
        return None
    if int(proc.returncode or 0) != 0:
        return None

    excluded_messages = {
        str(x or "").strip() for x in PUBLIC_ACTIVITY_GIT_COMMIT_MESSAGE_EXCLUDE
    }
    ts = ""
    message = ""
    for record in str(proc.stdout or "").split("\x1e"):
        record = str(record or "").strip()
        if not record:
            continue
        if "\x00" in record:
            ts_raw, message_raw = record.split("\x00", 1)
            cand_ts = str(ts_raw or "").strip()
            cand_message = str(message_raw or "").strip()
        else:
            lines = [str(line or "").strip() for line in record.splitlines()]
            lines = [line for line in lines if line]
            if len(lines) < 2:
                continue
            cand_ts = lines[0]
            cand_message = " ".join(lines[1:]).strip()
        if not cand_ts or not cand_message:
            continue
        if cand_message in excluded_messages:
            continue
        ts = cand_ts
        message = cand_message
        break
    if not ts or not message:
        return None

    item = {
        "type": "git_commit",
        "ts": ts,
        "message": message,
    }
    try:
        cache.set(cache_key, item, ttl)
    except Exception:
        pass
    return item


def _build_public_activity_feed(
    setup_payload: Optional[Dict[str, Any]],
    running_items: List[Dict[str, Any]],
    closed_items: List[Dict[str, Any]],
    *,
    day_setups_payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    events: List[Dict[str, Any]] = []
    now_ts = time.time()
    max_age_seconds = 60 * 86400.0

    def add_event(ev: Dict[str, Any], *, allow_stale: bool = False) -> None:
        try:
            ts_val = ev.get("ts")
            dt = _safe_parse_iso_ts(ts_val)
            if not dt:
                return
            ts_num = dt.timestamp()
            if (not allow_stale) and ts_num < (now_ts - max_age_seconds):
                return
            row = dict(ev)
            row["_sort_ts"] = ts_num
            events.append(row)
        except Exception:
            return

    try:
        if isinstance(setup_payload, dict):
            best = (
                setup_payload.get("best")
                if isinstance(setup_payload.get("best"), dict)
                else {}
            )
            is_watchlist = bool(
                setup_payload.get("next_day_touch")
                or best.get("next_day_touch")
                or best.get("watchlist")
            )
            if is_watchlist:
                # D+1 candidates are pending watches. The setup cards use the
                # executed records in day_setups.json, so activity must too.
                items = (
                    day_setups_payload.get("items")
                    if isinstance(day_setups_payload, dict)
                    else None
                )
                published_setups = [
                    (it, it.get("executed_at_utc"))
                    for it in (items if isinstance(items, list) else [])
                    if isinstance(it, dict) and it.get("execution_status") == "executed"
                ]
            else:
                published_setups = [(best, setup_payload.get("generated_at_utc"))]

            for setup, published_at in published_setups:
                raw = setup.get("raw") if isinstance(setup.get("raw"), dict) else {}
                inst = (
                    setup.get("instrument")
                    if isinstance(setup.get("instrument"), dict)
                    else {}
                )
                epic = str(inst.get("epic") or inst.get("symbol") or "").upper()
                side = str(setup.get("side") or "").lower()
                is_fallback = (
                    bool(raw.get("_fallback"))
                    or not epic
                    or side not in {"long", "short"}
                )
                if published_at and not is_fallback:
                    add_event(
                        {
                            "type": "setup_published",
                            "ts": published_at,
                            "epic": epic,
                            "side": side,
                        }
                    )
    except Exception:
        pass

    try:
        rows = []
        for it in running_items or []:
            if not isinstance(it, dict):
                continue
            inst = (
                it.get("instrument") if isinstance(it.get("instrument"), dict) else {}
            )
            epic = str(inst.get("epic") or inst.get("symbol") or "").upper()
            side = str(it.get("side") or "").lower()
            ts = it.get("entry_time_utc") or it.get("executed_at_utc") or it.get("date")
            dt = _safe_parse_iso_ts(ts)
            if not dt or not epic or side not in {"long", "short"}:
                continue
            rows.append(
                (
                    dt.timestamp(),
                    {
                        "type": "trade_opened",
                        "ts": ts,
                        "epic": epic,
                        "side": side,
                    },
                )
            )
        rows.sort(key=lambda x: x[0], reverse=True)
        for _, row in rows[:2]:
            add_event(row)
    except Exception:
        pass

    try:
        rows = []
        for it in closed_items or []:
            if not isinstance(it, dict):
                continue
            inst = (
                it.get("instrument") if isinstance(it.get("instrument"), dict) else {}
            )
            epic = str(inst.get("epic") or inst.get("symbol") or "").upper()
            side = str(it.get("side") or "").lower()
            ts = it.get("closed_at_utc") or it.get("date")
            dt = _safe_parse_iso_ts(ts)
            if not dt or not epic or side not in {"long", "short"}:
                continue
            pnl_val = _safe_float(it.get("pnl_pct_r"))
            if pnl_val is None:
                pnl_val = _safe_float(it.get("pnl_pct_equity"))
            outcome = "stopped" if bool(it.get("stopped_out")) else "closed"
            if outcome != "stopped" and pnl_val is not None:
                if pnl_val > 0:
                    outcome = "win"
                elif pnl_val < 0:
                    outcome = "loss"
            rows.append(
                (
                    dt.timestamp(),
                    {
                        "type": "trade_closed",
                        "ts": ts,
                        "epic": epic,
                        "side": side,
                        "outcome": outcome,
                    },
                )
            )
        rows.sort(key=lambda x: x[0], reverse=True)
        for _, row in rows[:3]:
            add_event(row)
    except Exception:
        pass

    try:
        override_path = os.path.join(settings.BASE_DIR, "data", "override_events.jsonl")
        override_rows = _read_tail_jsonl(override_path, max_lines=24)

        def _override_sort_key(row: Dict[str, Any]) -> float:
            dt = _safe_parse_iso_ts(row.get("ts"))
            return dt.timestamp() if dt else float("-inf")

        override_rows.sort(key=_override_sort_key, reverse=True)
        override_added = 0
        for row in override_rows:
            if override_added >= 2:
                break
            ts = row.get("ts")
            epic = str(row.get("epic") or "").strip().upper()
            if not ts or not epic:
                continue
            action = str(row.get("action") or "").strip().lower()
            add_event(
                {
                    "type": (
                        "override_disabled"
                        if action == "deactivate"
                        else "override_applied"
                    ),
                    "ts": ts,
                    "epic": epic,
                }
            )
            override_added += 1
    except Exception:
        pass

    try:
        gate_path = os.path.join(
            settings.BASE_DIR, "data", "instrument_gate_history.jsonl"
        )
        gate_rows = _read_tail_jsonl(gate_path, max_lines=12)

        def _gate_sort_key(row: Dict[str, Any]) -> float:
            dt = _safe_parse_iso_ts(row.get("ts"))
            return dt.timestamp() if dt else float("-inf")

        gate_rows.sort(key=_gate_sort_key, reverse=True)
        latest_row: Optional[Dict[str, Any]] = None
        previous_row: Optional[Dict[str, Any]] = None
        for row in gate_rows:
            ts = row.get("ts")
            if not ts:
                continue
            if latest_row is None:
                latest_row = row
                continue
            previous_row = row
            break
        if isinstance(latest_row, dict):
            latest_enabled = _normalize_epic_list(latest_row.get("enabled_epics"))
            previous_enabled = (
                _normalize_epic_list(previous_row.get("enabled_epics"))
                if isinstance(previous_row, dict)
                else []
            )
            previous_enabled_set = set(previous_enabled)
            latest_enabled_set = set(latest_enabled)
            add_event(
                {
                    "type": "gate_updated",
                    "ts": latest_row.get("ts"),
                    "enabled_count": len(latest_enabled),
                    "enabled_added": (
                        [
                            epic
                            for epic in latest_enabled
                            if epic not in previous_enabled_set
                        ]
                        if previous_row
                        else []
                    ),
                    "enabled_removed": (
                        [
                            epic
                            for epic in previous_enabled
                            if epic not in latest_enabled_set
                        ]
                        if previous_row
                        else []
                    ),
                }
            )
    except Exception:
        pass

    try:
        latest_commit = _latest_git_commit_activity()
        if isinstance(latest_commit, dict):
            add_event(latest_commit, allow_stale=True)
    except Exception:
        pass

    events.sort(key=lambda row: row.get("_sort_ts", float("-inf")), reverse=True)
    out: List[Dict[str, Any]] = []
    seen = set()
    for row in events:
        row = dict(row)
        row.pop("_sort_ts", None)
        dedupe_key = (
            row.get("type"),
            row.get("ts"),
            row.get("epic"),
            row.get("side"),
            row.get("outcome"),
            row.get("enabled_count"),
            tuple(row.get("enabled_added") or []),
            tuple(row.get("enabled_removed") or []),
            row.get("message"),
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        out.append(row)
        if len(out) >= 6:
            break
    return {"items": out}


def _trim_setup_record_for_ui(rec: Any) -> Any:
    """
    Keep setup records UI-compatible while dropping large raw arrays that bloat
    the inlined homepage payload.
    """
    if not isinstance(rec, dict):
        return rec
    out = dict(rec)
    raw = out.get("raw")
    if isinstance(raw, dict):
        raw_out = dict(raw)
        raw_out.pop("equity_index", None)
        raw_out.pop("equity_curve", None)
        out["raw"] = raw_out
    return out


def _trim_setup_payload_for_ui(payload: Any) -> Any:
    """
    Return a shallow-trimmed setup payload safe for homepage rendering.
    """
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    out["best"] = _trim_setup_record_for_ui(out.get("best"))
    cands = out.get("candidates")
    if isinstance(cands, list):
        out["candidates"] = [_trim_setup_record_for_ui(it) for it in cands]
    return out


def _trim_stats_bucket_for_ui(bucket: Any) -> Any:
    if not isinstance(bucket, dict):
        return None
    out: Dict[str, Any] = {}
    numeric_keys = (
        "trades",
        "win_rate",
        "sharpe",
        "volatility_ann",
        "volatility",
        "ret_best",
        "ret_worst",
        "ret_avg_win",
        "ret_avg_loss",
    )
    for key in numeric_keys:
        val = bucket.get(key)
        if isinstance(val, (int, float)) and math.isfinite(float(val)):
            if key == "trades":
                out[key] = int(val)
            else:
                out[key] = float(val)
    by_side = bucket.get("by_side")
    if isinstance(by_side, dict):
        side_out: Dict[str, Dict[str, int]] = {}
        for side in ("long", "short"):
            side_obj = by_side.get(side)
            if not isinstance(side_obj, dict):
                continue
            trades_val = side_obj.get("trades")
            if isinstance(trades_val, (int, float)) and math.isfinite(
                float(trades_val)
            ):
                side_out[side] = {"trades": int(trades_val)}
        if side_out:
            out["by_side"] = side_out
    return out or None


def _trim_instrument_stats_for_ui(stats: Any) -> Any:
    """
    Keep only instrument stats fields read by the homepage metrics renderer.
    """
    if not isinstance(stats, dict):
        return stats
    out: Dict[str, Any] = {}
    all_bucket = _trim_stats_bucket_for_ui(stats.get("all"))
    if isinstance(all_bucket, dict):
        out["all"] = all_bucket
    instruments = stats.get("instruments")
    if isinstance(instruments, dict):
        inst_out: Dict[str, Any] = {}
        for epic, bucket in instruments.items():
            trimmed = _trim_stats_bucket_for_ui(bucket)
            if isinstance(trimmed, dict):
                inst_out[str(epic).upper()] = trimmed
        out["instruments"] = inst_out
    return out


def _instrument_stats_need_rebuild(stats: Any, closed_trades: Any) -> bool:
    """Return whether the metrics snapshot no longer matches the closed ledger."""
    if not isinstance(stats, dict) or not isinstance(closed_trades, list):
        return True
    all_bucket = stats.get("all")
    if not isinstance(all_bucket, dict):
        return True

    expected_trades = 0
    latest_closed_ts = None
    for rec in closed_trades:
        if not isinstance(rec, dict):
            continue
        has_pnl = False
        for key in ("pnl_estimate_eur", "pnl_estimate"):
            try:
                value = float(rec.get(key))
                if math.isfinite(value):
                    has_pnl = True
                    break
            except (TypeError, ValueError):
                continue
        if has_pnl:
            expected_trades += 1
        try:
            closed_dt = datetime.fromisoformat(
                str(rec.get("closed_at_utc") or "").replace("Z", "+00:00")
            )
            closed_ts = closed_dt.timestamp()
            if latest_closed_ts is None or closed_ts > latest_closed_ts:
                latest_closed_ts = closed_ts
        except (TypeError, ValueError):
            continue

    try:
        actual_trades = int(all_bucket.get("trades"))
    except (TypeError, ValueError):
        return True
    if actual_trades != expected_trades:
        return True
    if expected_trades > 0 and all_bucket.get("ret_best") is None:
        return True

    updated_at = (stats.get("meta") or {}).get("updated_at")
    if latest_closed_ts is not None and updated_at:
        try:
            updated_ts = datetime.fromisoformat(
                str(updated_at).replace("Z", "+00:00")
            ).timestamp()
            if updated_ts < latest_closed_ts:
                return True
        except (TypeError, ValueError):
            return True
    return False


def _current_instrument_stats(candidate: Any) -> Any:
    """Use the snapshot when current; otherwise rebuild it from closed trades."""
    closed_path = os.path.join(settings.BASE_DIR, "data", "closed_trades.json")
    try:
        with open(closed_path, "r", encoding="utf-8") as cf:
            closed_trades = json.load(cf) or []
        if not isinstance(closed_trades, list):
            return candidate
    except (OSError, ValueError, TypeError):
        return candidate

    if not _instrument_stats_need_rebuild(candidate, closed_trades):
        return candidate
    try:
        from core.metrics import build_instrument_stats

        return build_instrument_stats(closed_trades)
    except Exception:
        return candidate


def _cache_page_anonymous(timeout_seconds: int):
    def _decorator(view_func):
        cached_view = cache_page(timeout_seconds)(view_func)

        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            user = getattr(request, "user", None)
            if user is not None and getattr(user, "is_authenticated", False):
                return view_func(request, *args, **kwargs)
            return cached_view(request, *args, **kwargs)

        return _wrapped

    return _decorator


def _build_time_trap_token(kind: str, ts: int) -> str:
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"),
        f"{kind}:{ts}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _load_benchmark_ranking_from_redis() -> list:
    try:
        r = get_redis_client()
    except Exception:
        return []
    try:
        payload = r.get("bench:latest")
    except Exception:
        payload = None
    if not payload:
        return []
    try:
        rows = json.loads(payload)
    except Exception:
        return []
    if not isinstance(rows, list):
        return []
    out = []
    for it in rows:
        if not isinstance(it, dict):
            continue
        try:
            pct = float(it.get("pct"))
        except Exception:
            continue
        if not math.isfinite(pct):
            continue
        key = str(it.get("key") or it.get("epic") or "").strip()
        label = (
            str(it.get("label") or key).replace("\r", " ").replace("\n", " ").strip()
        )
        if not key:
            continue
        out.append(
            {
                "key": key,
                "label": label,
                "pct": pct,
            }
        )
    try:
        out.sort(key=lambda x: float(x.get("pct") or 0.0), reverse=True)
    except Exception:
        pass
    return out


def _filter_benchmark_ranking_for_ui(rows) -> list:
    """Temporarily hide Daxsnack while retaining its calculated benchmark data."""
    source = rows if isinstance(rows, list) else []
    if bool(getattr(settings, "SHOW_DAXSNACK_BENCHMARK", False)):
        return list(source)
    visible = []
    for row in source:
        if not isinstance(row, dict):
            continue
        key = str(row.get("key") or row.get("epic") or "").strip().lower()
        label = str(row.get("label") or "").strip().lower()
        if key == "daxsnack" or label == "daxsnack":
            continue
        visible.append(row)
    return visible


def _build_benchmark_ranking_from_candles(acct_total_delta_pct) -> list:
    benchmark_ranking = []
    try:
        anchor_date = BENCHMARK_ANCHOR_DATE

        def _add_benchmark(key: str, label: str, pct) -> None:
            try:
                if pct is None:
                    return
                val = float(pct)
            except Exception:
                return
            safe_label = str(label or "").replace("\r", " ").replace("\n", " ").strip()
            benchmark_ranking.append(
                {
                    "key": key,
                    "label": safe_label,
                    "pct": val,
                }
            )

        def _benchmark_return(epic: str):
            try:
                df = _load_candles_cache(epic, "DAY")  # type: ignore[arg-type]
            except Exception:
                return None
            try:
                if df is None or df.empty:
                    return None
                df2 = df[
                    (df.index >= anchor_date)
                    & (df.index < anchor_date + timedelta(days=7))
                ]
                if df2.empty:
                    return None
                base = float(df2["close"].iloc[0])
                last = float(df["close"].iloc[-1])
                if not (math.isfinite(base) and base > 0 and math.isfinite(last)):
                    return None
                return (last / base - 1.0) * 100.0
            except Exception:
                return None

        _add_benchmark("daxsnack", "daxsnack", acct_total_delta_pct)

        for epic, label in BENCHMARKS:
            pct = _benchmark_return(epic)
            _add_benchmark(epic, label, pct)

        if benchmark_ranking:
            try:
                benchmark_ranking.sort(
                    key=lambda x: float(x.get("pct") or 0.0), reverse=True
                )
            except Exception:
                pass
    except Exception:
        benchmark_ranking = []
    return benchmark_ranking


def _compute_home_payload_live(use_benchmark_candles_fallback: bool = False) -> dict:
    setup_payload = None
    day_setups_payload = None
    try:
        candidates = [
            os.path.join(settings.BASE_DIR, "data", "setup_of_the_day.json"),
        ]
        for path in candidates:
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    setup_payload = json.load(f)
                break
    except Exception:
        setup_payload = None
    setup_payload = _trim_setup_payload_for_ui(setup_payload)

    try:
        day_setups_path = os.path.join(settings.BASE_DIR, "data", "day_setups.json")
        if os.path.exists(day_setups_path):
            with open(day_setups_path, "r", encoding="utf-8") as f:
                day_setups_payload = json.load(f)
    except Exception:
        day_setups_payload = None

    acct_equity = None
    acct_delta_eur = None
    acct_delta_pct = None
    acct_total_delta_eur = None
    acct_total_delta_pct = None
    est_annual_return_pct = None
    try:
        snap_path = os.path.join(settings.BASE_DIR, "data", "account_snapshot.json")
        if os.path.exists(snap_path):
            with open(snap_path, "r", encoding="utf-8") as sf:
                snap = json.load(sf) or {}
            acct_equity = _safe_float(snap.get("equity"))
            acct_delta_eur = _safe_float(snap.get("delta_eur"))
            acct_delta_pct = _safe_float(snap.get("delta_pct"))
            acct_total_delta_eur = _safe_float(snap.get("total_delta_eur"))
            acct_total_delta_pct = _safe_float(snap.get("total_delta_pct"))
    except Exception:
        pass

    try:
        hist_path = os.path.join(settings.BASE_DIR, "data", "account_history.json")
        if os.path.exists(hist_path):
            with open(hist_path, "r", encoding="utf-8") as hf:
                hist = json.load(hf) or []
            if isinstance(hist, list) and hist:
                from datetime import timezone as _tz

                anchor_ts = int(
                    BENCHMARK_ANCHOR_DATE.replace(tzinfo=_tz.utc).timestamp()
                )
                base_row = None
                for row in hist:
                    try:
                        ts = int((row or {}).get("ts"))
                        eq = float((row or {}).get("equity"))
                    except Exception:
                        continue
                    if ts >= anchor_ts:
                        base_row = (ts, eq)
                        break
                if base_row is None:
                    try:
                        r0 = hist[0] or {}
                        base_row = (int(r0.get("ts")), float(r0.get("equity")))
                    except Exception:
                        base_row = None
                if base_row is not None:
                    cur_eq = (
                        float(acct_equity)
                        if isinstance(acct_equity, (int, float))
                        else None
                    )
                    if cur_eq is None:
                        try:
                            rN = hist[-1] or {}
                            cur_eq = float(rN.get("equity"))
                            cur_ts = int(rN.get("ts"))
                        except Exception:
                            cur_eq = None
                            cur_ts = None
                    else:
                        cur_ts = int(time.time())
                    if cur_eq is not None and base_row[1] and base_row[1] > 0:
                        dt_days = (
                            max(1.0, (float(cur_ts - base_row[0]) / 86400.0))
                            if cur_ts
                            else 0.0
                        )
                        if dt_days > 0:
                            growth = (cur_eq / float(base_row[1])) - 1.0
                            try:
                                est_ann = (
                                    pow(1.0 + growth, 365.25 / dt_days) - 1.0
                                ) * 100.0
                                est_annual_return_pct = float(est_ann)
                            except Exception:
                                est_annual_return_pct = None
                            try:
                                anchored_delta_eur = float(cur_eq) - float(base_row[1])
                                anchored_delta_pct = (
                                    anchored_delta_eur / float(base_row[1])
                                ) * 100.0
                                acct_total_delta_eur = float(anchored_delta_eur)
                                acct_total_delta_pct = float(anchored_delta_pct)
                            except Exception:
                                pass
    except Exception:
        est_annual_return_pct = None

    benchmark_ranking = _load_benchmark_ranking_from_redis()
    if (not benchmark_ranking) and use_benchmark_candles_fallback:
        benchmark_ranking = _build_benchmark_ranking_from_candles(acct_total_delta_pct)

    capital_check = None
    try:
        best = (
            (setup_payload or {}).get("best")
            if isinstance(setup_payload, dict)
            else None
        )
        reserved_eur = 0.0
        try:
            open_path = os.path.join(settings.BASE_DIR, "data", "open_trades.json")
            if os.path.exists(open_path):
                with open(open_path, "r", encoding="utf-8") as f:
                    open_trades = json.load(f) or []
                if isinstance(open_trades, list):
                    for rec in open_trades:
                        if (rec or {}).get("strategy") != "Volume Second Entry":
                            continue
                        try:
                            if bool((rec or {}).get("dry_run")):
                                continue
                        except Exception:
                            pass
                        try:
                            sz = float(rec.get("size") or 0.0)
                            en = rec.get("entry_price_est")
                            st = rec.get("stop")
                            sd = (rec.get("side") or "").strip().lower()
                            if en is None or st is None or sz <= 0:
                                continue
                            en = float(en)
                            st = float(st)
                            dist = (en - st) if sd == "long" else (st - en)
                            if dist > 0:
                                reserved_eur += dist * sz
                        except Exception:
                            continue
        except Exception:
            reserved_eur = 0.0

        risk_pct = None
        try:
            risk_pct = float(((best or {}).get("raw") or {}).get("risk_pct"))
        except Exception:
            risk_pct = None
        if not isinstance(risk_pct, float) or not (risk_pct > 0):
            risk_pct = 0.01
        if isinstance(acct_equity, (int, float)) and acct_equity is not None:
            needed_eur = float(acct_equity) * float(risk_pct)
            capital_check = {
                "risk_pct": float(risk_pct),
                "enough": bool((reserved_eur + needed_eur) <= float(acct_equity)),
            }
    except Exception:
        capital_check = None

    def _closed_trades_items():
        try:
            closed_path = os.path.join(settings.BASE_DIR, "data", "closed_trades.json")
            items = []

            def _f(x):
                try:
                    if x is None:
                        return None
                    v = float(x)
                    return v if math.isfinite(v) else None
                except Exception:
                    return None

            if os.path.exists(closed_path):
                with open(closed_path, "r", encoding="utf-8") as f:
                    data = json.load(f) or []
                if isinstance(data, list):
                    now = datetime.utcnow()
                    today = now.date()

                    def is_weekend(d):
                        return d.weekday() >= 5

                    d1 = today
                    while True:
                        d1 = d1.fromordinal(d1.toordinal() - 1)
                        if not is_weekend(d1):
                            break
                    d2 = d1
                    while True:
                        d2 = d2.fromordinal(d2.toordinal() - 1)
                        if not is_weekend(d2):
                            break
                    allowed = {d1, d2}
                    cur = d2.fromordinal(d2.toordinal() + 1)
                    while cur < today:
                        if is_weekend(cur):
                            allowed.add(cur)
                        cur = cur.fromordinal(cur.toordinal() + 1)
                    allowed.add(today)

                    def parse_dt(s):
                        try:
                            return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
                        except Exception:
                            return None

                    rows = []
                    for rec in data:
                        dt = parse_dt((rec or {}).get("closed_at_utc"))
                        if not dt:
                            continue
                        if dt.date() in allowed:
                            rows.append((dt, rec))
                    rows.sort(key=lambda x: x[0], reverse=True)
                    for dt, r in rows:
                        inst = (r or {}).get("instrument") or {}
                        reason_raw = r.get("reason")
                        reason_key = str(reason_raw or "").strip().lower()
                        risk_pct = _f(r.get("risk_pct"))
                        pnl_eur = _f(r.get("pnl_estimate_eur"))
                        pnl_raw = _f(r.get("pnl_estimate"))
                        pnl_ccy = str(r.get("pnl_ccy") or "").strip().upper()
                        stopped_out = bool(reason_key in {"stopped", "strategy_stop"})
                        if not stopped_out and reason_key in {
                            "broker_closed",
                            "broker_closed_unknown",
                        }:
                            val = pnl_eur if pnl_eur is not None else pnl_raw
                            if val is not None and val < 0:
                                stopped_out = True

                        pnl_pct_equity = None
                        equity_ref = _f(r.get("equity_at_close"))
                        if equity_ref is None:
                            equity_ref = _f(r.get("equity_at_entry"))
                        try:
                            if equity_ref is not None and pnl_eur is not None:
                                pnl_pct_equity = (pnl_eur / equity_ref) * 100.0
                            elif (
                                equity_ref is not None
                                and pnl_ccy == "EUR"
                                and pnl_raw is not None
                            ):
                                pnl_pct_equity = (pnl_raw / equity_ref) * 100.0
                            elif stopped_out and equity_ref is not None:
                                entry_val = _f(r.get("entry_price_est"))
                                close_val = _f(r.get("close_price_est"))
                                qty_val = _f(r.get("qty"))
                                if qty_val is None:
                                    qty_val = _f(r.get("size"))
                                side_val = str(r.get("side") or "").strip().lower()
                                if (
                                    entry_val is not None
                                    and close_val is not None
                                    and qty_val is not None
                                    and qty_val > 0
                                    and side_val in {"long", "short"}
                                ):
                                    pnl_calc = (
                                        (close_val - entry_val) * qty_val
                                        if side_val == "long"
                                        else (entry_val - close_val) * qty_val
                                    )
                                    pnl_pct_equity = (pnl_calc / equity_ref) * 100.0
                        except Exception:
                            pnl_pct_equity = None

                        pnl_pct_r = None
                        try:
                            rp_init = _f(r.get("risk_pct_initial"))
                            if rp_init is None:
                                rp_init = risk_pct
                            entry_val = _f(r.get("entry_price_est"))
                            close_val = _f(r.get("close_price_est"))
                            base_stop = _f(r.get("initial_stop"))
                            if base_stop is None:
                                base_stop = _f(r.get("strategy_stop"))
                            if base_stop is None:
                                base_stop = _f(r.get("stop"))
                            side_val = str(r.get("side") or "").strip().lower()
                            if (
                                rp_init is not None
                                and rp_init > 0
                                and entry_val is not None
                                and close_val is not None
                                and base_stop is not None
                                and side_val in {"long", "short"}
                            ):
                                dist = (
                                    (entry_val - base_stop)
                                    if side_val == "long"
                                    else (base_stop - entry_val)
                                )
                                if dist > 0:
                                    move = (
                                        (close_val - entry_val)
                                        if side_val == "long"
                                        else (entry_val - close_val)
                                    )
                                    pnl_pct_r = (move / dist) * (rp_init * 100.0)
                        except Exception:
                            pnl_pct_r = None

                        items.append(
                            {
                                "instrument": {
                                    "name": inst.get("name") or inst.get("symbol"),
                                    "symbol": inst.get("symbol"),
                                    "epic": (r.get("epic") or inst.get("epic")),
                                },
                                "side": r.get("side"),
                                "date": dt.date().isoformat(),
                                "entry_time_utc": (
                                    r.get("entry_time_utc")
                                    or r.get("executed_at_utc")
                                    or r.get("entry_candle_ts_utc")
                                ),
                                "closed_at_utc": (
                                    r.get("closed_at_utc") or dt.isoformat()
                                ),
                                "entry": r.get("entry_price_est"),
                                "close": r.get("close_price_est"),
                                "qty": r.get("qty"),
                                "reason": reason_raw,
                                "stopped_out": stopped_out,
                                "pnl_pct_equity": pnl_pct_equity,
                                "pnl_pct_r": pnl_pct_r,
                                "risk_pct": risk_pct,
                            }
                        )
            return items
        except Exception:
            return []

    closed_items = _closed_trades_items()

    try:
        running_items = cache.get("running_items_v2_enriched")
        if running_items is None:
            running_items = _build_running_items_enriched(acct_equity)
            cache.set("running_items_v2_enriched", running_items, 60)
    except Exception:
        running_items = []

    version_number = None
    try:
        vpath = os.path.join(settings.BASE_DIR, "data", "version.json")
        if os.path.exists(vpath):
            with open(vpath, "r", encoding="utf-8") as vf:
                vj = json.load(vf) or {}
            vn = vj.get("version")
            try:
                version_number = int(vn)
            except Exception:
                version_number = None
    except Exception:
        version_number = None
    version_display = _format_version_display(version_number)

    instrument_stats = None
    try:
        stats_path = os.path.join(settings.BASE_DIR, "data", "instrument_stats.json")
        if os.path.exists(stats_path):
            with open(stats_path, "r", encoding="utf-8") as sf:
                instrument_stats = json.load(sf) or None
    except Exception:
        instrument_stats = None

    instrument_stats = _current_instrument_stats(instrument_stats)
    instrument_stats = _trim_instrument_stats_for_ui(instrument_stats)
    public_activity = _build_public_activity_feed(
        setup_payload,
        running_items,
        closed_items,
        day_setups_payload=day_setups_payload,
    )

    return {
        "setup_payload": setup_payload,
        "day_setups_payload": day_setups_payload,
        "acct_equity": acct_equity,
        "acct_delta_eur": acct_delta_eur,
        "acct_delta_pct": acct_delta_pct,
        "acct_total_delta_eur": acct_total_delta_eur,
        "acct_total_delta_pct": acct_total_delta_pct,
        "est_annual_return_pct": est_annual_return_pct,
        "benchmark_ranking": benchmark_ranking,
        "capital_check": capital_check,
        "running_items": running_items,
        "closed_items": closed_items,
        "public_activity": public_activity,
        "version_number": version_number,
        "version_display": version_display,
        "instrument_stats": instrument_stats,
    }


def _load_precomputed_home_payload(
    cache_key: str = "home_payload_v1", ttl_seconds: int = 20
) -> Optional[dict]:
    try:
        cached = cache.get(cache_key)
        if isinstance(cached, dict):
            return cached
    except Exception:
        pass
    try:
        path = os.path.join(settings.BASE_DIR, "data", "home_payload.json")
        if not os.path.exists(path):
            return None
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f) or {}
        payload = (
            raw.get("payload")
            if isinstance(raw, dict) and isinstance(raw.get("payload"), dict)
            else raw
        )
        if isinstance(payload, dict):
            payload = dict(payload)
            payload["setup_payload"] = _trim_setup_payload_for_ui(
                payload.get("setup_payload")
            )
            payload["instrument_stats"] = _trim_instrument_stats_for_ui(
                payload.get("instrument_stats")
            )
            payload["version_display"] = payload.get(
                "version_display"
            ) or _format_version_display(payload.get("version_number"))
            try:
                cache.set(cache_key, payload, ttl_seconds)
            except Exception:
                pass
            return payload
    except Exception:
        return None
    return None


@never_cache
@ensure_csrf_cookie
def form_tokens(request):
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed"}, status=405)
    ts = int(time.time())
    return JsonResponse(
        {
            "ts": ts,
            "contact": {
                "ts": ts,
                "ttoken": _build_time_trap_token("contact-v1", ts),
            },
            "subscribe": {
                "ts": ts,
                "ttoken": _build_time_trap_token("subscribe-v1", ts),
            },
        }
    )


@_cache_page_anonymous(60)
def best_trade(request):
    quote = Quote.objects.order_by("-timestamp").first()
    from core.site_profile import get_site_profile
    from core.setup_provider import load_home_payload

    provider = getattr(settings, "TRADING_SYSTEM_HOME_PAYLOAD_PROVIDER", "")
    payload = (
        load_home_payload(request) if provider else _load_precomputed_home_payload()
    )
    if provider:
        payload["acct_total_delta_pct"] = payload["account_total_delta_pct"]
    if not isinstance(payload, dict):
        payload = _compute_home_payload_live(use_benchmark_candles_fallback=False)
    benchmark_live = None if provider else _load_benchmark_ranking_from_redis()
    if benchmark_live:
        payload["benchmark_ranking"] = benchmark_live

    setup_payload = _trim_setup_payload_for_ui(payload.get("setup_payload"))
    day_setups_payload = payload.get("day_setups_payload")
    acct_equity = payload.get("acct_equity")
    acct_delta_eur = payload.get("acct_delta_eur")
    acct_delta_pct = payload.get("acct_delta_pct")
    acct_total_delta_eur = payload.get("acct_total_delta_eur")
    acct_total_delta_pct = payload.get("acct_total_delta_pct")
    est_annual_return_pct = payload.get("est_annual_return_pct")
    benchmark_ranking = _filter_benchmark_ranking_for_ui(
        payload.get("benchmark_ranking") or []
    )
    capital_check = payload.get("capital_check")
    running_items = payload.get("running_items") or []
    closed_items = payload.get("closed_items") or []
    public_activity = payload.get("public_activity") or {"items": []}
    version_number = payload.get("version_number")
    version_display = payload.get("version_display") or _format_version_display(
        version_number
    )
    instrument_stats = _trim_instrument_stats_for_ui(
        _current_instrument_stats(payload.get("instrument_stats"))
    )
    show_account_total_performance = bool(
        getattr(settings, "SHOW_ACCOUNT_TOTAL_PERFORMANCE", True)
    )
    show_est_annual_return = bool(getattr(settings, "SHOW_EST_ANNUAL_RETURN", False))
    show_account_summary = (
        show_account_total_performance and bool(acct_total_delta_pct)
    ) or show_est_annual_return

    return render(
        request,
        "index.html",
        {
            "quote": quote,
            "now": datetime.utcnow(),
            # Kept for backward compatibility; form submissions now fetch fresh tokens.
            "contact_ts": "",
            "contact_sig": "",
            "subscribe_ts": "",
            "subscribe_sig": "",
            "account_equity": acct_equity,
            "account_delta_eur": acct_delta_eur,
            "account_delta_pct": acct_delta_pct,
            "account_total_delta_eur": acct_total_delta_eur,
            "account_total_delta_pct": acct_total_delta_pct,
            "show_account_total_performance": show_account_total_performance,
            "show_est_annual_return": show_est_annual_return,
            "show_account_summary": show_account_summary,
            "est_annual_return_pct": est_annual_return_pct,
            "version_number": version_number,
            "version_display": version_display,
            "frontend_data": {
                "siteProfile": get_site_profile(),
                "injectedSetup": setup_payload,
                "injectedDaySetups": day_setups_payload,
                "capitalCheck": capital_check,
                "injectedRunning": {"items": running_items},
                "injectedClosed": {"items": closed_items},
                "injectedPublicActivity": public_activity,
                "injectedInstrumentStats": instrument_stats,
                "injectedBenchmarkRanking": benchmark_ranking,
                "benchmarkLabels": dict(BENCHMARKS),
                "benchmarkSnapshotUrl": "/api/live/benchmarks/",
                "openTradesSnapshotUrl": "/api/live/open-trades/",
                "accountTotalDeltaPct": acct_total_delta_pct,
            },
        },
    )


LIVE_SNAPSHOT_MAX_BYTES = 256 * 1024


def _ratelimit_key_global(group, request):
    return "global"


def _ratelimited_response():
    response = JsonResponse({"ok": False, "error": "Too many requests."}, status=429)
    response["Retry-After"] = "60"
    response["Cache-Control"] = "no-store"
    return response


def _live_snapshot_response(request, redis_key, transform=None):
    if request.method != "GET":
        return JsonResponse({"error": "Method not allowed"}, status=405)
    if request.GET:
        return JsonResponse({"error": "Query parameters are not supported"}, status=400)
    if getattr(request, "limited", False):
        return _ratelimited_response()

    try:
        client = get_redis_client()
        payload = client.get(redis_key)
    except Exception:
        return JsonResponse({"error": "Live data unavailable"}, status=503)

    if payload is None:
        rows = []
    else:
        if isinstance(payload, bytes):
            raw_bytes = payload
            try:
                payload = payload.decode("utf-8")
            except UnicodeDecodeError:
                return JsonResponse({"error": "Invalid live data"}, status=502)
        elif isinstance(payload, str):
            raw_bytes = payload.encode("utf-8")
        else:
            return JsonResponse({"error": "Invalid live data"}, status=502)
        if len(raw_bytes) > LIVE_SNAPSHOT_MAX_BYTES:
            return JsonResponse({"error": "Live data exceeds size limit"}, status=502)
        try:
            rows = json.loads(payload)
        except (TypeError, ValueError):
            return JsonResponse({"error": "Invalid live data"}, status=502)
        if not isinstance(rows, list):
            return JsonResponse({"error": "Invalid live data"}, status=502)

    if transform is not None:
        try:
            rows = transform(rows)
        except Exception:
            return JsonResponse({"error": "Invalid live data"}, status=502)

    response = JsonResponse(
        rows,
        safe=False,
        json_dumps_params={"separators": (",", ":")},
    )
    response["Cache-Control"] = "public, max-age=2, stale-while-revalidate=3"
    return response


@ratelimit(
    group="live_snapshot_ip_minute", key="ip", rate="120/m", method="GET", block=False
)
@ratelimit(
    group="live_snapshot_global_minute",
    key=_ratelimit_key_global,
    rate="3000/m",
    method="GET",
    block=False,
)
def benchmarks_snapshot(request):
    return _live_snapshot_response(
        request,
        "bench:latest",
        transform=_filter_benchmark_ranking_for_ui,
    )


@ratelimit(
    group="live_snapshot_ip_minute", key="ip", rate="120/m", method="GET", block=False
)
@ratelimit(
    group="live_snapshot_global_minute",
    key=_ratelimit_key_global,
    rate="3000/m",
    method="GET",
    block=False,
)
def open_trades_snapshot(request):
    return _live_snapshot_response(request, "open:latest")


def retired_sse_stream(request):
    if request.method != "GET":
        return HttpResponse(status=405)
    if request.GET:
        return HttpResponse(status=400)
    response = HttpResponse(status=204)
    response["Cache-Control"] = "public, max-age=86400"
    return response


def _build_running_items_enriched(acct_equity=None):
    """Build running-items with enrichment from cached candles.
    - Reads open_trades.json
    - Loads daily candles from data/candles/<EPIC>_DAY.csv via _load_candles_cache
    - Computes last_close, entry_reached, stop-open status, pnl_pct
    - Computes exit_due (volume/hold rules) using _strategy_param_overrides
    - Computes trailing stop suggestion (prior-bar extreme)
    - Confirms stop-outs against the Capital.com API when possible
    """
    items = []
    try:
        try:
            acct_eq = (
                float(acct_equity) if isinstance(acct_equity, (int, float)) else None
            )
            if acct_eq is not None and not (acct_eq > 0):
                acct_eq = None
        except Exception:
            acct_eq = None

        open_path = os.path.join(settings.BASE_DIR, "data", "open_trades.json")
        if not os.path.exists(open_path):
            return []
        with open(open_path, "r", encoding="utf-8") as f:
            data = json.load(f) or []
        if not isinstance(data, list):
            return []
        stopped_candidates = []
        for rec in data:
            try:
                if (rec or {}).get("strategy") != "Volume Second Entry":
                    continue
                if bool(rec.get("dry_run")):
                    continue
                inst = (rec.get("instrument") or {}) if isinstance(rec, dict) else {}
                epic = inst.get("epic") or rec.get("epic")
                side_raw = (
                    (rec.get("side") or "").strip().lower()
                    if isinstance(rec, dict)
                    else ""
                )
                direction = (
                    (rec.get("direction") or "").strip().upper()
                    if isinstance(rec, dict)
                    else ""
                )
                if not direction:
                    if side_raw == "long":
                        direction = "BUY"
                    elif side_raw == "short":
                        direction = "SELL"
                try:
                    risk_pct = (
                        float(rec.get("risk_pct"))
                        if rec.get("risk_pct") is not None
                        else None
                    )
                except Exception:
                    risk_pct = None
                # If the ledger lacks risk_pct (e.g., broker recoveries), derive it from equity.
                if risk_pct is None and acct_eq is not None:
                    try:
                        entry_num = (
                            float(rec.get("entry_price_est"))
                            if rec.get("entry_price_est") is not None
                            else None
                        )
                    except Exception:
                        entry_num = None
                    try:
                        stop_guess = rec.get("initial_stop")
                        if stop_guess is None:
                            stop_guess = rec.get("stop")
                        stop_num = float(stop_guess) if stop_guess is not None else None
                    except Exception:
                        stop_num = None
                    try:
                        size_num = (
                            float(rec.get("size"))
                            if rec.get("size") is not None
                            else None
                        )
                    except Exception:
                        size_num = None
                    try:
                        if (
                            entry_num is not None
                            and stop_num is not None
                            and size_num is not None
                            and size_num > 0
                            and side_raw in {"long", "short"}
                        ):
                            dist = (
                                (entry_num - stop_num)
                                if side_raw == "long"
                                else (stop_num - entry_num)
                            )
                            if dist > 0:
                                risk_amt = dist * size_num
                                if risk_amt > 0:
                                    risk_pct = float(risk_amt / acct_eq)
                    except Exception:
                        risk_pct = None
                row = {
                    "date": (rec.get("entry_time_utc") or "").split("T")[0] or None,
                    "entry_time_utc": rec.get("entry_time_utc"),
                    "instrument": {
                        "symbol": inst.get("symbol"),
                        "name": inst.get("name") or inst.get("symbol"),
                        "epic": epic,
                        "tv_symbol": inst.get("tv_symbol"),
                    },
                    "strategy": "Volume Second Entry",
                    "side": rec.get("side"),
                    "direction": direction or None,
                    "entry": rec.get("entry_price_est"),
                    "stop": (
                        rec.get("strategy_stop")
                        if rec.get("strategy_stop") is not None
                        else rec.get("stop")
                    ),
                    # Surface initial stop and latest trailing info from the monitor ledger
                    "initial_stop": rec.get("initial_stop"),
                    "trailing_stop_recommended": rec.get("trailing_stop_recommended"),
                    "trailing_reposition_required": rec.get(
                        "trailing_reposition_required"
                    ),
                    "trailing_last_updated": rec.get("trailing_last_updated"),
                    "size": rec.get("size"),
                    "risk_pct": risk_pct,
                    "risk_pct_initial": (
                        rec.get("risk_pct_initial")
                        if rec.get("risk_pct_initial") is not None
                        else risk_pct
                    ),
                    "pnl_pct_r": None,
                    "gslo": (
                        bool(rec.get("guaranteed_stop"))
                        if isinstance(rec.get("guaranteed_stop"), (bool, int))
                        else False
                    ),
                    "raw": {
                        "_open_trade": True,
                        "entry_volume": rec.get("entry_volume"),
                        "pending_vol_exit_since_days": rec.get(
                            "pending_vol_exit_since_days"
                        ),
                    },
                }
                # Baseline status
                status = {
                    "open": True,
                    "reason": None,
                    "entry_reached": None,
                    "pnl_pct": None,
                    "last_close": None,
                    "exit_due": None,
                    "exit_reason": None,
                    "trailing": {
                        "enabled": False,
                        "suggested_stop": None,
                        "reposition": None,
                    },
                }

                # Enrichment from cached daily candles
                try:
                    if epic:
                        df = _load_candles_cache(epic, "DAY")  # type: ignore[arg-type]
                    else:
                        df = None
                except Exception:
                    df = None

                # Derive entry date and side/entry/stop numbers
                try:
                    dt = _parse_iso_date(row.get("date") or "")
                except Exception:
                    dt = None
                side = side_raw
                entry = row.get("entry")
                stop = row.get("stop")

                if df is not None and not df.empty and isinstance(dt, datetime):
                    try:
                        ep_up = (str(epic or "")).upper()
                        is_crypto = ep_up in {
                            "BTCUSD",
                            "BTCGBP",
                            "BTCEUR",
                            "ETHUSD",
                            "ETHGBP",
                            "ETHEUR",
                            "UNIUSD",
                            "DOGEUSD",
                            "DOTUSD",
                            "SOLUSD",
                            "XRPUSD",
                        }
                    except Exception:
                        is_crypto = False
                    try:
                        ov = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                    except Exception:
                        ov = {}
                    try:
                        default_skip = False if is_crypto else True
                        skip_weekends_flag = bool(ov.get("skip_weekends", default_skip))
                    except Exception:
                        skip_weekends_flag = False if is_crypto else True
                    try:
                        idx = df.index
                        if hasattr(idx, "weekday"):
                            if (not is_crypto) or skip_weekends_flag:
                                df = df.loc[idx.weekday < 5].copy()
                    except Exception:
                        pass
                    try:
                        row["skip_weekends"] = bool(skip_weekends_flag)
                    except Exception:
                        row["skip_weekends"] = True
                    try:
                        df2 = df[df.index >= dt]
                        if df2 is None or len(df2) == 0:
                            df2 = df
                    except Exception:
                        df2 = df
                    # Last close/volume
                    try:
                        last_close = float(df2["close"].iloc[-1])
                        status["last_close"] = last_close
                    except Exception:
                        last_close = None
                    try:
                        last_vol = float(df2["volume"].iloc[-1])
                    except Exception:
                        last_vol = None

                    # Entry reached?
                    try:
                        if entry is not None and side in ("long", "short"):
                            e = float(entry)
                            if side == "long":
                                status["entry_reached"] = bool((df2["high"] >= e).any())
                            else:
                                status["entry_reached"] = bool((df2["low"] <= e).any())
                    except Exception:
                        pass

                    # Stop hit on bars strictly after entry day (side-aware: bid for longs, ask for shorts)
                    try:
                        if stop is not None and side in ("long", "short"):
                            try:
                                df_stop = df[df.index > dt]
                            except Exception:
                                df_stop = df2.iloc[0:0]
                            s = float(stop)
                            if side == "long":
                                series = (
                                    df_stop["low_bid"]
                                    if "low_bid" in df_stop.columns
                                    else df_stop["low"]
                                )
                                stopped = bool((series.astype(float) <= s).any())
                            else:
                                series = (
                                    df_stop["high_ask"]
                                    if "high_ask" in df_stop.columns
                                    else df_stop["high"]
                                )
                                stopped = bool((series.astype(float) >= s).any())
                            # Keep item visible in running list; mark stopped-out for UI
                            status["open"] = True
                            if stopped:
                                status["stopped_out"] = True
                                stopped_candidates.append(
                                    {
                                        "row": row,
                                        "status": status,
                                        "epic": epic,
                                        "direction": direction,
                                        "side": side,
                                        "entry": entry,
                                        "stop": stop,
                                        "last_close": last_close,
                                        "risk_pct": risk_pct,
                                    }
                                )
                    except Exception:
                        pass

                    # Simple PnL vs entry
                    try:
                        if entry is not None:
                            e = float(entry)
                            if e > 0 and side in ("long", "short"):
                                # If trade has been stopped out, fall back to recorded risk when available
                                if bool(status.get("stopped_out")):
                                    if risk_pct is not None and math.isfinite(risk_pct):
                                        status["pnl_pct"] = (
                                            -abs(float(risk_pct)) * 100.0
                                        )
                                    elif stop is not None:
                                        s = float(stop)
                                        if side == "long":
                                            status["pnl_pct"] = (s - e) / e * 100.0
                                        else:
                                            status["pnl_pct"] = (e - s) / e * 100.0
                                else:
                                    if last_close is not None:
                                        if side == "long":
                                            status["pnl_pct"] = (
                                                (last_close - e) / e * 100.0
                                            )
                                        else:
                                            status["pnl_pct"] = (
                                                (e - last_close) / e * 100.0
                                            )
                    except Exception:
                        pass

                    # R-based PnL% (same formula as UI, anchored to initial stop)
                    try:
                        rp_init = row.get("risk_pct_initial")
                        rp_init = (
                            float(rp_init)
                            if isinstance(rp_init, (int, float))
                            else None
                        )
                        base_stop = (
                            row.get("initial_stop")
                            if row.get("initial_stop") is not None
                            else stop
                        )
                        exit_price = None
                        if bool(status.get("stopped_out")) and stop is not None:
                            exit_price = float(stop)
                        elif last_close is not None:
                            exit_price = float(last_close)
                        if (
                            rp_init is not None
                            and rp_init > 0
                            and entry is not None
                            and base_stop is not None
                            and exit_price is not None
                            and side in ("long", "short")
                        ):
                            e = float(entry)
                            bs = float(base_stop)
                            dist = (e - bs) if side == "long" else (bs - e)
                            if dist > 0:
                                move = (
                                    (exit_price - e)
                                    if side == "long"
                                    else (e - exit_price)
                                )
                                row["pnl_pct_r"] = (move / dist) * (rp_init * 100.0)
                    except Exception:
                        pass

                    # Exit conditions (VSE)
                    try:
                        if (
                            row.get("strategy") == "Volume Second Entry"
                        ) and dt is not None:
                            days_since = max(0, len(df2) - 1)
                            pnl_pos = None
                            try:
                                if (
                                    entry is not None
                                    and last_close is not None
                                    and side in ("long", "short")
                                ):
                                    e = float(entry)
                                    if e > 0:
                                        pnl_pos = (
                                            (last_close - e) > 0
                                            if side == "long"
                                            else (e - last_close) > 0
                                        )
                            except Exception:
                                pnl_pos = None
                            # Entry bar volume if available (from ledger)
                            try:
                                entry_vol = float(
                                    ((row.get("raw") or {}).get("entry_volume"))
                                )
                            except Exception:
                                entry_vol = None
                            # Delayed volume-exit state (when enabled per-instrument)
                            pending_since_days = None
                            try:
                                val_pend = (row.get("raw") or {}).get(
                                    "pending_vol_exit_since_days"
                                )
                                if isinstance(val_pend, (int, float)):
                                    pending_since_days = int(val_pend)
                            except Exception:
                                pending_since_days = None
                            try:
                                require_pos_flag = bool(
                                    ov.get("require_positive_for_exits", True)
                                )
                            except Exception:
                                require_pos_flag = True
                            try:
                                require_exit_same_color = bool(
                                    ov.get("require_exit_same_color", False)
                                )
                            except Exception:
                                require_exit_same_color = False
                            pnl_ok = bool((pnl_pos is True) or (not require_pos_flag))
                            # Overrides
                            # Volume exit rule
                            vol_exit = False
                            if days_since >= 1 and last_vol is not None and pnl_ok:
                                try:
                                    mode = (
                                        str(ov.get("vol_exit_mode", "entry"))
                                        .strip()
                                        .lower()
                                    )
                                except Exception:
                                    mode = "entry"
                                try:
                                    vfac = float(ov.get("vol_exit_factor", 1.0))
                                    if not (vfac > 0):
                                        vfac = 1.0
                                except Exception:
                                    vfac = 1.0
                                try:
                                    dly = int(ov.get("vol_exit_delay_days", 0))
                                    if dly < 0:
                                        dly = 0
                                except Exception:
                                    dly = 0

                                cond_vol = False
                                if mode == "none":
                                    cond_vol = False
                                elif mode == "avg20":
                                    try:
                                        trail = (
                                            df["volume"]
                                            .astype(float)
                                            .rolling(window=20, min_periods=1)
                                            .mean()
                                            .shift(1)
                                        )
                                        base = (
                                            float(trail.iloc[-1])
                                            if trail is not None
                                            else None
                                        )
                                    except Exception:
                                        base = None
                                    if base is not None and base > 0:
                                        cond_vol = float(last_vol) >= base * vfac
                                else:
                                    if entry_vol is not None:
                                        cond_vol = (
                                            float(last_vol) >= float(entry_vol) * vfac
                                        )

                                vol_exit_matured = False
                                if dly and dly > 0:
                                    if (pending_since_days is not None) and (
                                        days_since
                                        >= int(pending_since_days) + max(1, dly)
                                    ):
                                        vol_exit = True
                                        vol_exit_matured = True
                                else:
                                    vol_exit = bool(cond_vol)

                                if (
                                    vol_exit
                                    and require_exit_same_color
                                    and not vol_exit_matured
                                ):
                                    try:
                                        o_last = float(df2["open"].iloc[-1])
                                        c_last = float(df2["close"].iloc[-1])
                                        color_ok = (
                                            (c_last > o_last)
                                            if side == "long"
                                            else (c_last < o_last)
                                        )
                                    except Exception:
                                        color_ok = False
                                    if not color_ok:
                                        vol_exit = False

                            # Max-hold positive-only (override)
                            try:
                                mh = int(ov.get("max_hold_days", 3))
                                if mh <= 0:
                                    mh = 3
                            except Exception:
                                mh = 3
                            max_hold_exit = bool(days_since >= mh and pnl_ok)

                            if vol_exit:
                                status["exit_due"] = True
                                status["exit_reason"] = "volume_exit"
                            elif max_hold_exit:
                                status["exit_due"] = True
                                status["exit_reason"] = "max_hold_positive"
                            else:
                                status["exit_due"] = False
                                status["exit_reason"] = None
                            try:
                                entry_val = float(entry) if entry is not None else None
                            except Exception:
                                entry_val = None

                            # Trailing: only when enabled by overrides; prefer recommended stop + reposition flag
                            trail = {
                                "enabled": False,
                                "suggested_stop": None,
                                "reposition": None,
                            }
                            try:
                                trailing_on = bool(ov.get("trailing_stop_extreme"))
                            except Exception:
                                trailing_on = False
                            if trailing_on:
                                try:
                                    suggested = row.get("trailing_stop_recommended")
                                    reposition = bool(
                                        row.get("trailing_reposition_required")
                                    )
                                    last_upd = row.get("trailing_last_updated")
                                    if suggested is not None and stop is not None:
                                        trail["enabled"] = True
                                        trail["suggested_stop"] = float(suggested)
                                        trail["reposition"] = bool(reposition)
                                    elif last_upd is not None and stop is not None:
                                        trail["enabled"] = True
                                        trail["suggested_stop"] = float(stop)
                                        trail["reposition"] = False
                                except Exception:
                                    pass
                            status["trailing"] = trail
                    except Exception:
                        pass

                row["open_trade"] = True
                row["status"] = status
                row.pop("raw", None)
                items.append(row)
            except Exception:
                continue

        if stopped_candidates:
            positions_map = _fetch_open_positions_map()
            if positions_map:
                for cand in stopped_candidates:
                    epic_key = str((cand.get("epic") or "")).upper()
                    if not epic_key:
                        continue
                    directions = positions_map.get(epic_key)
                    if not directions:
                        continue
                    dir_key = (cand.get("direction") or "").strip().upper()
                    if dir_key and dir_key not in directions:
                        continue
                    status = cand.get("status") or {}
                    if "stopped_out" in status:
                        status.pop("stopped_out", None)
                    status["open"] = True
                    entry_val = cand.get("entry")
                    last_close_val = cand.get("last_close")
                    side_val = (cand.get("side") or "").strip().lower()
                    try:
                        entry_float = (
                            float(entry_val) if entry_val is not None else None
                        )
                    except Exception:
                        entry_float = None
                    try:
                        last_close_float = (
                            float(last_close_val)
                            if last_close_val is not None
                            else None
                        )
                    except Exception:
                        last_close_float = None
                    if (
                        entry_float is not None
                        and last_close_float is not None
                        and abs(entry_float) > 1e-9
                    ):
                        try:
                            if side_val == "long":
                                status["pnl_pct"] = (
                                    (last_close_float - entry_float)
                                    / entry_float
                                    * 100.0
                                )
                            elif side_val == "short":
                                status["pnl_pct"] = (
                                    (entry_float - last_close_float)
                                    / entry_float
                                    * 100.0
                                )
                        except Exception:
                            pass

        # Sort newest first by entry time
        try:

            def _key(x):
                dt = x.get("entry_time_utc") or x.get("date") or ""
                try:
                    return int(
                        datetime.fromisoformat(
                            str(dt).replace("Z", "+00:00")
                        ).timestamp()
                    )
                except Exception:
                    return 0

            items.sort(key=_key, reverse=True)
        except Exception:
            pass
        return items
    except Exception:
        return []


def setup_of_the_day_json(request):
    """
    Endpoint removed from URLs. Keep function for backward compatibility if referenced
    elsewhere, but return 404 to avoid exposing internal data.
    """
    return JsonResponse({"error": "not available"}, status=404)


def _parse_iso_date(s: str):
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except Exception:
        return None


def running_setups(request):
    # Public access disabled: data is injected server-side in best_trade()
    # to avoid external API calls from client polling.
    return JsonResponse({"error": "not available"}, status=404)
    """
    Return only actual running trades backed by the local open_trades.json ledger.
    Previously this endpoint mixed in recent historical setups (best‑effort status),
    which could show instruments that were never executed. This now restricts output
    to trades that were actually recorded as open.
    """
    # Load open VSE trades to display
    open_rows = []
    try:
        open_path = os.path.join(settings.BASE_DIR, "data", "open_trades.json")
        if os.path.exists(open_path):
            with open(open_path, "r", encoding="utf-8") as f:
                open_trades = json.load(f) or []
            if isinstance(open_trades, list):
                for rec in open_trades:
                    if (rec or {}).get("strategy") != "Volume Second Entry":
                        continue
                    # Skip any preview/dry-run records to keep only actual broker orders
                    if bool(rec.get("dry_run")):
                        continue
                    inst = (
                        (rec.get("instrument") or {}) if isinstance(rec, dict) else {}
                    )
                    epic = inst.get("epic") or rec.get("epic")
                    # Build a candidate-like row for status rendering
                    row = {
                        "date": (rec.get("entry_time_utc") or "").split("T")[0] or None,
                        "entry_time_utc": rec.get("entry_time_utc"),
                        "instrument": {
                            "symbol": inst.get("symbol"),
                            "name": inst.get("name") or inst.get("symbol"),
                            "epic": epic,
                            "tv_symbol": inst.get("tv_symbol"),
                        },
                        "strategy": "Volume Second Entry",
                        "side": rec.get("side"),
                        "entry": rec.get("entry_price_est"),
                        "stop": (
                            rec.get("strategy_stop")
                            if rec.get("strategy_stop") is not None
                            else rec.get("stop")
                        ),
                        "initial_stop": rec.get("initial_stop"),
                        "trailing_stop_recommended": rec.get(
                            "trailing_stop_recommended"
                        ),
                        "trailing_last_updated": rec.get("trailing_last_updated"),
                        "size": rec.get("size"),
                        "risk_pct": rec.get("risk_pct"),
                        "gslo": (
                            bool(rec.get("guaranteed_stop"))
                            if isinstance(rec.get("guaranteed_stop"), (bool, int))
                            else False
                        ),
                        # Include minimal details for exit computation (non-sensitive)
                        "raw": {
                            "_open_trade": True,
                            "entry_volume": rec.get("entry_volume"),
                            "pending_vol_exit_since_days": rec.get(
                                "pending_vol_exit_since_days"
                            ),
                        },
                    }
                    open_rows.append(row)
    except Exception:
        open_rows = []

    # Compute status for open trades only
    out = []
    # Try to obtain token headers once; if fails, return without status
    headers = None
    try:
        headers = get_token_headers()
    except Exception:
        headers = None

    for it in open_rows:
        row = dict(it or {})
        status = {
            "open": None,
            "reason": None,
            "entry_reached": None,
            "pnl_pct": None,
            "last_close": None,
            "exit_due": None,
            "exit_reason": None,
        }
        try:
            epic = (row.get("instrument") or {}).get("epic")
            side = (row.get("side") or "").strip().lower()
            stop = row.get("stop")
            entry = row.get("entry")
            dt = _parse_iso_date(row.get("date") or "")
            is_open_trade = bool((row.get("raw") or {}).get("_open_trade"))
            if not (
                headers
                and epic
                and stop is not None
                and side in ("long", "short")
                and dt
            ):
                # If we cannot validate via API but this is a recorded open trade,
                # trust the ledger and treat it as open so the UI shows it.
                if is_open_trade:
                    status["open"] = True
                row["status"] = status
                out.append(row)
                continue

            # fetch recent daily candles
            df = fetch_last_n_day_candles(
                epic=epic, token_headers=headers, max_n=90, debug=False
            )
            if df is None or df.empty:
                row["status"] = status
                out.append(row)
                continue

            # filter from setup date onward (for last_close, pnl, etc.)
            try:
                mask = df.index >= df.index.tz_localize(None).tz_localize(
                    None
                )  # harmless no-op
            except Exception:
                mask = slice(None)
            try:
                df2 = df[df.index >= dt]
            except Exception:
                df2 = df

            if df2 is None or df2.empty:
                row["status"] = status
                out.append(row)
                continue

            last_close = float(df2["close"].iloc[-1])
            status["last_close"] = last_close
            try:
                last_vol = float(df2["volume"].iloc[-1])
            except Exception:
                last_vol = None

            # entry reached?
            if entry is not None:
                if side == "long":
                    status["entry_reached"] = bool((df2["high"] >= float(entry)).any())
                else:
                    status["entry_reached"] = bool((df2["low"] <= float(entry)).any())

            # stop hit? If for long any low <= stop, for short any high >= stop
            # For open-trade records originating from open_trades.json, ignore the entry day
            # to avoid false "stopped" when an intraday spike before the actual entry breached the stop.
            try:
                if is_open_trade:
                    # exclude the entry day from the stop check; only consider strictly later bars
                    try:
                        df_stop = df[df.index > dt]
                    except Exception:
                        df_stop = df2.iloc[0:0]
                else:
                    df_stop = df2
                if side == "long":
                    ser = (
                        df_stop["low_bid"]
                        if "low_bid" in df_stop.columns
                        else df_stop["low"]
                    )
                    stopped = bool((ser.astype(float) <= float(stop)).any())
                    status["open"] = not stopped
                else:
                    ser = (
                        df_stop["high_ask"]
                        if "high_ask" in df_stop.columns
                        else df_stop["high"]
                    )
                    stopped = bool((ser.astype(float) >= float(stop)).any())
                    status["open"] = not stopped
                if stopped:
                    status["stopped_out"] = True
            except Exception:
                # If anything goes wrong, keep status.open as None
                pass

            # simple pnl vs entry; if stopped out, freeze at stop-hit PnL
            if entry is not None:
                e = float(entry)
                if e > 0 and side in ("long", "short"):
                    if bool(status.get("stopped_out")) and (stop is not None):
                        s = float(stop)
                        if side == "long":
                            status["pnl_pct"] = (s - e) / e * 100.0
                        else:
                            status["pnl_pct"] = (e - s) / e * 100.0
                    else:
                        if side == "long":
                            status["pnl_pct"] = (last_close - e) / e * 100.0
                        else:
                            status["pnl_pct"] = (e - last_close) / e * 100.0

            # Compute exit_due for VSE open trades: require a later bar than entry
            try:
                # Only for VSE and when we have an entry date context
                if (row.get("strategy") == "Volume Second Entry") and dt is not None:
                    # Bars since entry day (df2 starts at entry day)
                    days_since = max(0, len(df2) - 1)

                    # PnL positive?
                    pnl_pos = None
                    try:
                        if entry is not None and float(entry) > 0:
                            if side == "long":
                                pnl_pos = (last_close - float(entry)) > 0
                            else:
                                pnl_pos = (float(entry) - last_close) > 0
                    except Exception:
                        pnl_pos = None

                    # Entry volume if available (from open_trades)
                    entry_vol = None
                    try:
                        entry_vol = float(((row.get("raw") or {}).get("entry_volume")))
                    except Exception:
                        entry_vol = None

                    # Delayed volume-exit state (when enabled per-instrument)
                    pending_since_days = None
                    try:
                        val_pend = (row.get("raw") or {}).get(
                            "pending_vol_exit_since_days"
                        )
                        if isinstance(val_pend, (int, float)):
                            pending_since_days = int(val_pend)
                    except Exception:
                        pending_since_days = None

                    # Resolve per-instrument overrides (align with monitor_vse_exits)
                    try:
                        ov = (
                            _strategy_param_overrides(
                                "Volume Second Entry", epic=epic, symbol=None
                            )
                            or {}
                        )
                    except Exception:
                        ov = {}

                    # Surface skip_weekends for potential frontend consumers
                    try:
                        row["skip_weekends"] = bool(ov.get("skip_weekends", True))
                    except Exception:
                        row["skip_weekends"] = True

                    try:
                        require_pos_flag = bool(
                            ov.get("require_positive_for_exits", True)
                        )
                    except Exception:
                        require_pos_flag = True
                    try:
                        require_exit_same_color = bool(
                            ov.get("require_exit_same_color", False)
                        )
                    except Exception:
                        require_exit_same_color = False
                    pnl_ok = bool((pnl_pos is True) or (not require_pos_flag))

                    # Volume exit rule (supports delayed exits via pending_vol_exit_since_days)
                    vol_exit = False
                    if days_since >= 1 and last_vol is not None and pnl_ok:
                        try:
                            mode = str(ov.get("vol_exit_mode", "entry")).strip().lower()
                        except Exception:
                            mode = "entry"
                        try:
                            vfac = float(ov.get("vol_exit_factor", 1.0))
                            if not (vfac > 0):
                                vfac = 1.0
                        except Exception:
                            vfac = 1.0
                        try:
                            dly = int(ov.get("vol_exit_delay_days", 0))
                            if dly < 0:
                                dly = 0
                        except Exception:
                            dly = 0

                        cond_vol = False
                        if mode == "none":
                            cond_vol = False
                        elif mode == "avg20":
                            try:
                                trail = (
                                    df["volume"]
                                    .astype(float)
                                    .rolling(window=20, min_periods=1)
                                    .mean()
                                    .shift(1)
                                )
                                base = (
                                    float(trail.iloc[-1]) if trail is not None else None
                                )
                            except Exception:
                                base = None
                            if base is not None and base > 0:
                                cond_vol = float(last_vol) >= base * vfac
                        else:
                            # default: compare against entry bar's volume
                            if entry_vol is not None:
                                cond_vol = float(last_vol) >= float(entry_vol) * vfac

                        vol_exit_matured = False
                        if dly and dly > 0:
                            if (pending_since_days is not None) and (
                                days_since >= int(pending_since_days) + max(1, dly)
                            ):
                                vol_exit = True
                                vol_exit_matured = True
                        else:
                            vol_exit = bool(cond_vol)

                        if (
                            vol_exit
                            and require_exit_same_color
                            and not vol_exit_matured
                        ):
                            try:
                                o_last = float(df2["open"].iloc[-1])
                                c_last = float(df2["close"].iloc[-1])
                                color_ok = (
                                    (c_last > o_last)
                                    if side == "long"
                                    else (c_last < o_last)
                                )
                            except Exception:
                                color_ok = False
                            if not color_ok:
                                vol_exit = False

                    # Max-hold positive-only with override
                    try:
                        mh = int(ov.get("max_hold_days", 3))
                        if mh <= 0:
                            mh = 3
                    except Exception:
                        mh = 3
                    max_hold_exit = bool(days_since >= mh and pnl_ok)

                    if vol_exit:
                        status["exit_due"] = True
                        status["exit_reason"] = "volume_exit"
                    elif max_hold_exit:
                        status["exit_due"] = True
                        status["exit_reason"] = "max_hold_positive"
                    else:
                        status["exit_due"] = False
                        status["exit_reason"] = None

                    # Trailing stop: only when enabled by overrides; prefer recommended + reposition
                    trail = {
                        "enabled": False,
                        "suggested_stop": None,
                        "reposition": None,
                    }
                    try:
                        trailing_on = bool(ov.get("trailing_stop_extreme"))
                    except Exception:
                        trailing_on = False
                    if trailing_on:
                        try:
                            suggested = row.get("trailing_stop_recommended")
                            reposition = bool(row.get("trailing_reposition_required"))
                            last_upd = row.get("trailing_last_updated")
                            if suggested is not None and stop is not None:
                                trail["enabled"] = True
                                trail["suggested_stop"] = float(suggested)
                                trail["reposition"] = bool(reposition)
                            elif last_upd is not None and stop is not None:
                                trail["enabled"] = True
                                trail["suggested_stop"] = float(stop)
                                trail["reposition"] = False
                        except Exception:
                            pass
                    status["trailing"] = trail
            except Exception:
                pass
        except Exception:
            pass
        # If this is an open-trade record and we couldn't determine status,
        # default to open=True so it renders next to Today's Setup.
        if is_open_trade and not isinstance(status.get("open"), bool):
            status["open"] = True
        # Mark open-trade items distinctly for the frontend if needed
        if (row.get("raw") or {}).get("_open_trade"):
            row["open_trade"] = True
        row["status"] = status
        out.append(row)

    return JsonResponse({"items": out}, status=200)


def _ratelimit_key_email(group, request):
    try:
        data = json.loads(request.body.decode("utf-8")) if request.body else {}
        email = (data.get("email") or "").strip().lower()
        return f"email:{email}" if email else "email:missing"
    except Exception:
        return "email:invalid"


@ratelimit(group="contact_ip_minute", key="ip", rate="5/m", method="POST", block=False)
@ratelimit(group="contact_ip_hour", key="ip", rate="20/h", method="POST", block=False)
@ratelimit(
    group="contact_email_hour",
    key=_ratelimit_key_email,
    rate="10/h",
    method="POST",
    block=False,
)
@ratelimit(
    group="contact_global_hour",
    key=_ratelimit_key_global,
    rate="100/h",
    method="POST",
    block=False,
)
def contact(request):
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)
    if getattr(request, "limited", False):
        return _ratelimited_response()
    try:
        data = json.loads(request.body.decode("utf-8")) if request.body else {}
    except Exception:
        data = {}
    name = (data.get("name") or "").strip()
    email = (data.get("email") or "").strip()
    message = (data.get("message") or "").strip()
    honeypot = (data.get("homepage") or data.get("hp") or "").strip()
    ts_raw = data.get("ts")
    token = (data.get("ttoken") or "").strip()
    now = int(time.time())
    suspicious = False
    if honeypot:
        suspicious = True
    try:
        ts = int(ts_raw)
    except Exception:
        ts = 0
    if ts:
        expected = hmac.new(
            settings.SECRET_KEY.encode("utf-8"),
            f"contact-v1:{ts}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if token and not hmac.compare_digest(token, expected):
            suspicious = True
        # Allow immediate submissions and small clock skew; only reject very old tokens
        # or tokens far in the future (>5 minutes).
        if (now - ts) > 12 * 3600 or (ts - now) > 300:
            suspicious = True

    errors = {}
    if not name:
        errors["name"] = "Bitte Namen angeben."
    elif len(name) > 200:
        errors["name"] = "Name ist zu lang."
    if not email:
        errors["email"] = "Bitte E‑Mail angeben."
    else:
        try:
            validate_email(email)
        except ValidationError:
            errors["email"] = "Ungültige E‑Mail-Adresse."
    if not message:
        errors["message"] = "Bitte eine Nachricht eingeben."
    elif len(message) > 5000:
        errors["message"] = "Nachricht ist zu lang."

    if errors:
        return JsonResponse({"ok": False, "errors": errors}, status=400)

    if suspicious:
        return JsonResponse({"ok": True})

    recipient = settings.CONTACT_EMAIL
    subject = "Kontakt (Impressum) – daxsnack"
    ip = request.META.get("REMOTE_ADDR")
    ua = request.META.get("HTTP_USER_AGENT")
    body = (
        f"Name: {name}\n"
        f"E‑Mail: {email}\n"
        f"IP: {ip}\nUser-Agent: {ua}\n"
        "\nNachricht:\n" + message
    )

    try:
        send_mail(
            subject=subject,
            message=body,
            from_email=None,  # use DEFAULT_FROM_EMAIL
            recipient_list=[recipient],
            fail_silently=False,
        )
    except Exception as e:
        return JsonResponse(
            {"ok": False, "error": "Senden fehlgeschlagen."}, status=500
        )

    return JsonResponse({"ok": True})


def _site_url() -> str:
    val = getattr(settings, "SITE_URL", "https://example.com") or "https://example.com"
    return val.rstrip("/")


@ratelimit(
    group="subscribe_ip_minute", key="ip", rate="5/m", method="POST", block=False
)
@ratelimit(group="subscribe_ip_hour", key="ip", rate="30/h", method="POST", block=False)
@ratelimit(
    group="subscribe_email_hour",
    key=_ratelimit_key_email,
    rate="3/h",
    method="POST",
    block=False,
)
@ratelimit(
    group="subscribe_global_hour",
    key=_ratelimit_key_global,
    rate="100/h",
    method="POST",
    block=False,
)
def subscribe(request):
    if request.method != "POST":
        return JsonResponse({"error": "Method not allowed"}, status=405)
    if getattr(request, "limited", False):
        return _ratelimited_response()
    try:
        data = json.loads(request.body.decode("utf-8")) if request.body else {}
    except Exception:
        data = {}
    email = (data.get("email") or "").strip().lower()
    language = "de" if str(data.get("lang") or "").lower() == "de" else "en"
    hp = (data.get("homepage") or "").strip()
    log_id = subscriber_log_id(email)
    try:
        import sys

        print(
            f"[subscribe] start {log_id} hp={'1' if hp else '0'} limited={getattr(request, 'limited', False)}",
            file=sys.stdout,
            flush=True,
        )
    except Exception:
        pass
    # Treat time-trap tokens as optional to avoid false positives behind caches/CDNs.
    # CSRF + rate limiting remain in place for protection.
    suspicious = bool(hp)

    errors = {}
    if not email:
        errors["email"] = (
            "Bitte gib eine E‑Mail-Adresse ein."
            if language == "de"
            else "Please enter an email address."
        )
    else:
        try:
            validate_email(email)
        except ValidationError:
            errors["email"] = (
                "Bitte gib eine gültige E‑Mail-Adresse ein."
                if language == "de"
                else "Please enter a valid email address."
            )
    if errors:
        return JsonResponse({"ok": False, "errors": errors}, status=400)

    if suspicious:
        try:
            import sys

            print(
                f"[subscribe] suspicious honeypot for {log_id}",
                file=sys.stdout,
                flush=True,
            )
        except Exception:
            pass
        return JsonResponse({"ok": True})

    # Ignore existing rows (confirmed or pending) to block repeated confirmations
    existing = Subscription.objects.filter(email=email).first()
    if existing is not None:
        if existing.is_active:
            try:
                import sys

                print(
                    f"[subscribe] ignored duplicate confirmed request for {log_id}",
                    file=sys.stdout,
                    flush=True,
                )
            except Exception:
                pass
            return JsonResponse({"ok": True})
        if existing.confirmed_at is None:
            try:
                import sys

                print(
                    f"[subscribe] ignored unconfirmed duplicate request for {log_id}",
                    file=sys.stdout,
                    flush=True,
                )
            except Exception:
                pass
            return JsonResponse({"ok": True})
        # Fall through: no other expected states; treat as duplicate.
        return JsonResponse({"ok": True})

    sub = Subscription(email=email)
    sub.confirm_token_hash = ""
    sub.unsubscribe_token_hash = ""
    sub.language = language
    sub.is_active = False
    sub.confirmed_at = None
    sub.save()
    try:
        import sys

        print(
            f"[subscribe] saved row {log_id} active=False", file=sys.stdout, flush=True
        )
    except Exception:
        pass

    site = _site_url()
    confirm_link = build_confirmation_link(sub, site)

    if language == "de":
        subject = "daxsnack-Abonnement bestätigen"
        text = (
            "Bitte bestätige deine E-Mail-Adresse, um das tägliche Setup zu erhalten.\n\n"
            f"Abonnement bestätigen: {confirm_link}\n\n"
            "Dieser Bestätigungslink ist 7 Tage gültig. Falls du diese E-Mail nicht "
            "angefordert hast, kannst du sie ignorieren."
        )
        html = f"""
          <div style='font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220'>
            <p>Bitte bestätige deine E-Mail-Adresse, um das <strong>tägliche Setup</strong> zu erhalten.</p>
            <p><a href="{confirm_link}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Abonnement bestätigen</a></p>
            <p style='color:#666'>Dieser Bestätigungslink ist 7 Tage gültig. Falls du diese E-Mail nicht angefordert hast, kannst du sie ignorieren.</p>
          </div>
        """
    else:
        subject = "Confirm your daxsnack subscription"
        text = (
            "Please confirm your email to receive the Setup Of The Day.\n\n"
            f"Confirm: {confirm_link}\n\n"
            "This confirmation link expires in 7 days. If you did not request this, "
            "you can ignore this email."
        )
        html = f"""
          <div style='font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220'>
            <p>Please confirm your email to receive the <strong>Setup Of The Day</strong>.</p>
            <p><a href="{confirm_link}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Confirm subscription</a></p>
            <p style='color:#666'>This confirmation link expires in 7 days. If you did not request this, you can ignore this email.</p>
          </div>
        """
    try:
        msg = build_multipart_message(
            subject=subject,
            text=text,
            html=html,
            to=email,
        )
        msg.send(fail_silently=False)
        try:
            import sys

            print(
                f"[subscribe] confirmation queued for {log_id}",
                file=sys.stdout,
                flush=True,
            )
        except Exception:
            pass
    except Exception:
        return JsonResponse({"ok": False, "error": "Sending failed."}, status=500)

    # Notify site owner about new subscription requests
    try:
        owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
            settings, "DEFAULT_FROM_EMAIL", None
        )
        if owner:
            ip = request.META.get("REMOTE_ADDR")
            ua = request.META.get("HTTP_USER_AGENT")
            about = "new"
            subj2 = f"Subscription ({about}): {email}"
            body2 = (
                f"Type: {about}\n" f"Email: {email}\n" f"IP: {ip}\nUser-Agent: {ua}\n"
            )
            send_mail(subj2, body2, None, [owner], fail_silently=True)
    except Exception:
        pass

    return JsonResponse({"ok": True})


_SUBSCRIPTION_ACTION_COPY = {
    "en": {
        "home": "return to daxsnack",
        "invalid_title": "invalid link",
        "invalid_message": "this link is invalid or has expired.",
        "confirm_title": "confirm subscription",
        "confirm_message": "confirm that you want to receive the setup of the day by email.",
        "confirm_button": "confirm subscription",
        "confirmed_title": "subscription confirmed",
        "confirmed_message": "you will receive the next setup of the day by email.",
        "unsubscribe_title": "unsubscribe",
        "unsubscribe_message": "confirm that you no longer want to receive daxsnack emails.",
        "unsubscribe_button": "unsubscribe",
        "unsubscribed_title": "unsubscribed",
        "unsubscribed_message": "you will no longer receive daxsnack emails.",
    },
    "de": {
        "home": "zurück zu daxsnack",
        "invalid_title": "ungültiger link",
        "invalid_message": "dieser link ist ungültig oder abgelaufen.",
        "confirm_title": "abonnement bestätigen",
        "confirm_message": "bestätige, dass du das tägliche setup per e-mail erhalten möchtest.",
        "confirm_button": "abonnement bestätigen",
        "confirmed_title": "abonnement bestätigt",
        "confirmed_message": "du erhältst das nächste tägliche setup per e-mail.",
        "unsubscribe_title": "abmelden",
        "unsubscribe_message": "bestätige, dass du keine daxsnack-e-mails mehr erhalten möchtest.",
        "unsubscribe_button": "abmelden",
        "unsubscribed_title": "abgemeldet",
        "unsubscribed_message": "du erhältst keine daxsnack-e-mails mehr.",
    },
}


def _subscription_action_response(
    request,
    *,
    language="en",
    title_key,
    message_key,
    status=200,
    form_action=None,
    button_key=None,
    token=None,
):
    lang = str(language or "en").lower()
    if lang not in _SUBSCRIPTION_ACTION_COPY:
        lang = "en"
    copy = _SUBSCRIPTION_ACTION_COPY[lang]
    response = render(
        request,
        "subscription_action.html",
        {
            "language": lang,
            "title": copy[title_key],
            "message": copy[message_key],
            "home_label": copy["home"],
            "form_action": form_action,
            "button_label": copy.get(button_key) if button_key else None,
            "token": token,
        },
        status=status,
    )
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "origin"
    response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    return response


def _subscription_from_token(token, purpose):
    try:
        claims = read_subscription_token(token, purpose)
    except SubscriptionTokenError:
        return None
    return Subscription.objects.filter(pk=claims["subscription_id"]).first()


def _subscription_token_from_request(request):
    source = request.POST if request.method == "POST" else request.GET
    return str(source.get("t") or "").strip()


@never_cache
def confirm_subscribe(request):
    if request.method not in {"GET", "POST"}:
        response = HttpResponse(status=405)
        response["Allow"] = "GET, POST"
        return response
    token = _subscription_token_from_request(request)
    sub = _subscription_from_token(token, "confirm") if token else None
    if sub is None:
        return _subscription_action_response(
            request,
            title_key="invalid_title",
            message_key="invalid_message",
            status=400,
        )
    if request.method == "GET" and not sub.is_active:
        return _subscription_action_response(
            request,
            language=sub.language,
            title_key="confirm_title",
            message_key="confirm_message",
            form_action="/subscribe/confirm/",
            button_key="confirm_button",
            token=token,
        )
    if request.method == "POST" and not sub.is_active:
        sub.is_active = True
        sub.confirmed_at = timezone.now()
        sub.save(update_fields=["is_active", "confirmed_at"])
    return _subscription_action_response(
        request,
        language=sub.language,
        title_key="confirmed_title",
        message_key="confirmed_message",
    )


@never_cache
def unsubscribe(request):
    if request.method not in {"GET", "POST"}:
        response = HttpResponse(status=405)
        response["Allow"] = "GET, POST"
        return response
    token = _subscription_token_from_request(request)
    sub = _subscription_from_token(token, "unsubscribe") if token else None
    if sub is None:
        return _subscription_action_response(
            request,
            title_key="invalid_title",
            message_key="invalid_message",
            status=400,
        )
    if request.method == "GET":
        return _subscription_action_response(
            request,
            language=sub.language,
            title_key="unsubscribe_title",
            message_key="unsubscribe_message",
            form_action="/unsubscribe/",
            button_key="unsubscribe_button",
            token=token,
        )
    try:
        import sys

        print(
            f"[unsubscribe] removing {subscriber_log_id(sub.email)}",
            file=sys.stdout,
            flush=True,
        )
    except Exception:
        pass
    language = sub.language
    sub.delete()
    return _subscription_action_response(
        request,
        language=language,
        title_key="unsubscribed_title",
        message_key="unsubscribed_message",
    )


@csrf_exempt
@never_cache
def unsubscribe_one_click(request):
    if request.method != "POST":
        response = HttpResponse(status=405)
        response["Allow"] = "POST"
        return response
    if request.POST.get("List-Unsubscribe") != "One-Click":
        return HttpResponse(status=400)

    token = str(request.GET.get("t") or "").strip()
    try:
        claims = read_subscription_token(token, "unsubscribe")
    except SubscriptionTokenError:
        return HttpResponse(status=400)

    sub = Subscription.objects.filter(pk=claims["subscription_id"]).first()
    if sub is not None:
        try:
            import sys

            print(
                f"[unsubscribe] one-click removing {subscriber_log_id(sub.email)}",
                file=sys.stdout,
                flush=True,
            )
        except Exception:
            pass
        sub.delete()
    return HttpResponse(status=204)
