import json
import math
import os
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import requests
from core.input_validation import data_file, instrument_code
from django.conf import settings
from django.core.management import call_command
from core.capital_account import ExecutionDeferred, session_offset_hours
from core.execution_quotes import fetch_execution_quote, validate_quote
from core.live_mirror_state import MirrorStore, TERMINAL_STATES
from core.management.commands.execute_setup import Command as ExecuteSetupCommand
from core.management.commands.execute_setup import _round_down_to_step
from django.core.management.base import BaseCommand

from core.capital_auth import (
    CAPITAL_BASE,
    get_token_headers,
    get_token_headers_with_retry,
    sample_login_jitter_delay,
)
from core.capital_stream import (
    CapitalStreamSession,
    CoalescingQuoteWorker,
    ReconnectBackoff,
    SerialActionWorker,
    StreamHealth,
    stream_command_logger,
    wait_for_reconnect,
)
from core.mail_delivery import build_subscriber_message
from core.management.commands.monitor_vse_exits import _canonical_epic
from core.management.commands.fetch_candles import _fetch_intraday_history
from core.management.commands.setup_of_the_day import (
    _fmt_px,
    _is_crypto_epic,
    _load_candles_cache,
    _required_history_for_strategy,
    _strategy_param_overrides,
)
from core.strategies import get_registry
from core.vse_live_evaluator import live_entry_candidate
from core.subscription_tokens import build_unsubscribe_link
from core.strategies.vse_deterministic_filters import (
    apply_vse_filter_defaults,
    resolve_htf_filter_mode,
    htf_trend_allows,
    regime_filter_allows,
)
from tools.vse_policy_support import (
    evaluate_vse_filter_prechecks,
    normalize_vse_policy_params,
)

DEFAULT_STREAM_ENDPOINT = "wss://api-streaming-capital.backend-capital.com/connect"

# Live entry guardrails (touch mode)
MIN_PRICE = 1e-9
MIN_STOP_DIST_BPS = 5.0
# Keep percent caps permissive and rely mainly on R-distance cap to reject stale triggers.
MAX_TOUCH_OVERSHOOT_R = 12.0
MAX_TOUCH_OVERSHOOT_PCT_CRYPTO = 100.0
MAX_TOUCH_OVERSHOOT_PCT_NONCRYPTO = 100.0
# Temporary runtime toggle: disable stale-trigger distance rejection.
ENABLE_TOUCH_OVERSHOOT_CAP = False
# Recompute instability guards
UNSTABLE_WINDOW_SEC = 60.0
UNSTABLE_MIN_SAMPLES = 6
INVALID_STRIKES_TO_DROP = 2
MAX_STOP_SPAN_PCT = 25.0
MAX_ENTRY_SPAN_PCT = 3.0

# Consensus before execution
CONSENSUS_MIN_SAMPLES = 3
CONSENSUS_WINDOW_SEC = 20.0
ENTRY_TOL_BPS = 15.0
STOP_TOL_BPS = 25.0
MAX_RECOMPUTE_AGE_SEC = 3.0

# Structured telemetry
STREAM_TELEMETRY_FILENAME = "stream_vse_events.jsonl"
SECOND_ENTRY_STATE_FILENAME = "stream_vse_touch_state.json"
TELEMETRY_DEFAULT_THROTTLE_SEC = 20.0
MAX_CONCURRENT_CRYPTO_TRADES = 2
FULL_REFERENCE_INTERVAL_SEC = 60.0
LIVE_REFERENCE_REFRESH_SEC = 1.0
LIVE_EVALUATION_MIN_INTERVAL_SEC = 0.2
LATEST_EXECUTION_QUOTE_MAX_AGE_SEC = 2.0
ACCOUNT_RETRY_INITIAL_SECONDS = 30.0
ACCOUNT_RETRY_MAX_SECONDS = 300.0

# 1-hour second-entry confirmation built from live ticks
SECOND_ENTRY_CONFIRM_BAR_MS = 3_600_000
SECOND_ENTRY_CONFIRM_MAX_BARS = 720
SECOND_ENTRY_MIN_CORRECTION_BARS = 1
SECOND_ENTRY_CONFIRM_CACHE_LOOKBACK_BARS = 96
SECOND_ENTRY_CONFIRM_API_BACKFILL_HOURS = 6
SECOND_ENTRY_CONFIRM_API_HYDRATE_SEC = 300.0


def _utc_now_iso() -> str:
    return datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()


def _execution_window_open(signal: Dict[str, Any]) -> bool:
    now = datetime.now(timezone.utc)
    if (
        signal.get("next_day_touch")
        and signal.get("valid_date") != now.date().isoformat()
    ):
        return False
    try:
        for key, is_start in (("valid_from_utc", True), ("valid_to_utc", False)):
            value = signal.get(key)
            if value:
                limit = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                if limit.tzinfo is None:
                    limit = limit.replace(tzinfo=timezone.utc)
                if (is_start and now < limit) or (not is_start and now >= limit):
                    return False
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def _safe_float(val: Any) -> Optional[float]:
    try:
        f = float(val)
    except Exception:
        return None
    if not math.isfinite(f):
        return None
    return f


def _as_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        s = val.strip().lower()
        if s in {"1", "true", "yes", "on"}:
            return True
        if s in {"0", "false", "no", "off", ""}:
            return False
    return bool(default)


def _median(values: List[float]) -> Optional[float]:
    clean: List[float] = []
    for v in values:
        try:
            fv = float(v)
        except Exception:
            continue
        if math.isfinite(fv):
            clean.append(fv)
    if not clean:
        return None
    clean.sort()
    n = len(clean)
    m = n // 2
    if n % 2 == 1:
        return float(clean[m])
    return float((clean[m - 1] + clean[m]) / 2.0)


def _dir_sign_from_ohlc(open_px: Any, close_px: Any) -> int:
    o = _safe_float(open_px)
    c = _safe_float(close_px)
    if o is None or c is None:
        return 0
    if c > o:
        return 1
    if c < o:
        return -1
    return 0


def _parse_epic_filter(raw_epics: Any) -> set[str]:
    if isinstance(raw_epics, list):
        raw = ",".join([str(x) for x in raw_epics if x])
    else:
        raw = raw_epics or ""
    terms = [t.strip().upper() for t in re.split(r"[|,]", raw) if t and t.strip()]
    return {_canonical_epic(t) for t in terms if t}


def _signal_id_for(sig: Dict[str, Any]) -> str:
    sid = sig.get("signal_id")
    if isinstance(sid, str) and sid.strip():
        return sid.strip()
    watch_id = sig.get("watch_id")
    if isinstance(watch_id, str) and watch_id.strip():
        return watch_id.strip()
    inst = sig.get("instrument") or {}
    epic = inst.get("epic") or sig.get("epic") or ""
    side = str(sig.get("side") or "").strip().lower()
    sig_date = sig.get("valid_date") or sig.get("signal_date") or sig.get("date") or ""
    if side not in {"long", "short"}:
        side = "watch"
    return f"{_canonical_epic(epic)}:{side}:{sig_date}"


def _coerce_ts(val: Any) -> Optional[pd.Timestamp]:
    try:
        ts = pd.to_datetime(val, utc=True)
        if pd.isna(ts):
            return None
        return ts
    except Exception:
        return None


def _align_ts(
    ts: Optional[pd.Timestamp], idx: pd.DatetimeIndex
) -> Optional[pd.Timestamp]:
    if ts is None:
        return None
    try:
        if idx.tz is None:
            return ts.tz_convert(None) if ts.tzinfo else ts
        if ts.tzinfo is None:
            return ts.tz_localize(idx.tz)
        return ts.tz_convert(idx.tz)
    except Exception:
        return ts


def _apply_weekend_filter(df: pd.DataFrame, skip_weekends_flag: bool) -> pd.DataFrame:
    if not skip_weekends_flag or not isinstance(df.index, pd.DatetimeIndex) or df.empty:
        return df
    try:
        mask = pd.DatetimeIndex(df.index).weekday < 5
        return df.loc[mask].copy()
    except Exception:
        return df


def _prev_bar_opposite_color(
    df: pd.DataFrame, entry_ts: Optional[pd.Timestamp]
) -> bool:
    if df is None or df.empty or entry_ts is None:
        return False
    if not isinstance(df.index, pd.DatetimeIndex):
        return False
    ts_cmp = _align_ts(entry_ts, df.index)
    if ts_cmp is None:
        return False
    try:
        pos = int(df.index.get_indexer([ts_cmp])[0])
    except Exception:
        return False
    if pos <= 0:
        return False
    try:
        sig_o = float(df["open"].iloc[pos])
        sig_c = float(df["close"].iloc[pos])
        prev_o = float(df["open"].iloc[pos - 1])
        prev_c = float(df["close"].iloc[pos - 1])
    except Exception:
        return False
    if not (
        math.isfinite(sig_o)
        and math.isfinite(sig_c)
        and math.isfinite(prev_o)
        and math.isfinite(prev_c)
    ):
        return False
    sig_dir = 1 if sig_c > sig_o else (-1 if sig_c < sig_o else 0)
    prev_dir = 1 if prev_c > prev_o else (-1 if prev_c < prev_o else 0)
    return sig_dir != 0 and prev_dir != 0 and (prev_dir == -sig_dir)


class Command(BaseCommand):
    help = "Stream Capital.com prices and execute next-day VSE entries when touch triggers hit."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--epic",
            action="append",
            default=None,
            help="Filter to specific epic(s). Repeat or pass comma/| separated list.",
        )
        parser.add_argument(
            "--refresh-seconds",
            type=int,
            default=30,
            help="Reload setup_of_the_day interval",
        )
        parser.add_argument(
            "--ping-seconds",
            type=int,
            default=300,
            help="Ping interval; must be < 600s",
        )
        parser.add_argument(
            "--reconnect-seconds", type=int, default=5, help="Sleep between reconnects"
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        self.base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        self.setup_path = os.path.join(
            str(self.base_dir), "data", "setup_of_the_day.json"
        )
        self.open_path = os.path.join(str(self.base_dir), "data", "open_trades.json")
        self.lock_path = os.path.join(str(self.base_dir), ".lock_vse_entries")
        self.telemetry_path = os.path.join(
            str(self.base_dir), "data", STREAM_TELEMETRY_FILENAME
        )
        self.touch_state_path = os.path.join(
            str(self.base_dir), "data", SECOND_ENTRY_STATE_FILENAME
        )
        self.epic_filter = _parse_epic_filter(opts.get("epic"))
        self.refresh_seconds = max(5, int(opts.get("refresh_seconds") or 30))
        self.ping_seconds = max(60, int(opts.get("ping_seconds") or 300))
        self.reconnect_seconds = max(1, int(opts.get("reconnect_seconds") or 5))
        self.dry_run = bool(opts.get("dry_run"))
        self.debug = bool(opts.get("debug"))

        self._session: Optional[CapitalStreamSession] = None
        self._corr_id = 0
        self._signals_lock = threading.Lock()
        self._signals_by_epic: Dict[str, List[Dict[str, Any]]] = {}
        self._signals_by_id: Dict[str, Dict[str, Any]] = {}
        self._inflight_lock = threading.Lock()
        self._inflight_ids: set[str] = set()
        self._execution_retry_after: Dict[str, float] = {}
        self._tokens: Dict[str, str] = {}
        self._token_ts = 0.0
        self._login_jitter_done = False
        self._daily_cache: Dict[str, pd.DataFrame] = {}
        self._daily_cache_signature: Dict[str, Tuple[int, int]] = {}
        self._market_state_lock = threading.RLock()
        self._today_bar: Dict[str, Dict[str, Any]] = {}
        self._last_daily_refresh_at: Dict[str, float] = {}
        self._vse_runner = None
        self._last_debug_vals: Dict[str, Tuple[str, float, float]] = {}
        self._last_active_summary: Optional[Tuple[int, int]] = None
        self._no_signals_logged = False
        self._health_lock = threading.Lock()
        self._signal_health: Dict[str, Dict[str, Any]] = {}
        self._telemetry_lock = threading.Lock()
        self._telemetry_last_emit: Dict[str, float] = {}
        self._log_lock = threading.Lock()
        self._log_last_day: Dict[str, str] = {}
        self._confirm_bar_lock = threading.Lock()
        self._confirm_bar_current: Dict[str, Dict[str, Any]] = {}
        self._confirm_bar_closed: Dict[str, deque] = {}
        self._confirm_api_hydrate_ts: Dict[str, float] = {}
        self._touch_lock = threading.Lock()
        self._touch_state: Dict[str, Dict[str, Any]] = {}
        self._reference_last_at: Dict[str, float] = {}
        self._live_reference_cache: Dict[str, Dict[str, Any]] = {}
        self._fast_gate_disabled_ids: set[str] = set()
        self._latest_quote_lock = threading.Lock()
        self._latest_quotes: Dict[str, Dict[str, Any]] = {}
        self._setup_signature: Optional[Tuple[int, int]] = None
        self._load_persisted_touch_state()
        self._health = StreamHealth(str(self.base_dir), "vse_entries")
        self._backoff = ReconnectBackoff(self.reconnect_seconds, maximum_seconds=300.0)
        self._quote_worker = CoalescingQuoteWorker(
            name="vse-entry-evaluator",
            processor=self._process_quote_payload,
            max_keys=40,
            min_interval_seconds=LIVE_EVALUATION_MIN_INTERVAL_SEC,
            health=self._health,
        )
        self._quote_worker.start()
        self._action_worker = SerialActionWorker(
            name="vse-entry-actions",
            max_pending=100,
            health=self._health,
        )
        self._action_worker.start()

        while True:
            result: Any = None
            try:
                result = self._run_stream_session()
            except KeyboardInterrupt:
                break
            except Exception as e:
                try:
                    self._log_error(f"[stream] session error: {e}", key="session_error")
                except Exception:
                    pass
            if result == "idle":
                self._backoff.reset()
                self._health.update(
                    force=True, state="idle", idle_reason="no_active_signals"
                )
                # Mirror recovery also runs when the demo consumed the last
                # watch and there is no websocket subscription left.
                time.sleep(min(self.refresh_seconds, 2))
                continue
            stable = isinstance(result, CapitalStreamSession) and result.was_stable
            delay = wait_for_reconnect(
                self._health,
                self._backoff,
                stable=stable,
                reason=(
                    "websocket_closed" if result is not None else "session_start_failed"
                ),
            )
            time.sleep(delay)
        self._quote_worker.stop()
        self._action_worker.stop()

    def _run_stream_session(self) -> Any:
        self._schedule_mirror_recovery()
        self._refresh_signals()
        if not self._signals_by_epic:
            if self.debug and not self._no_signals_logged:
                self._log_info(
                    "[stream] no active next-day signals; sleeping",
                    key="no_active_signals",
                    require_debug=True,
                )
                self._no_signals_logged = True
            return "idle"
        self._no_signals_logged = False
        if not self._ensure_tokens():
            return None
        self._hydrate_confirm_bars(set(self._signals_by_epic.keys()), fetch_latest=True)
        stream_endpoint = self._get_stream_endpoint(self._tokens)
        if not stream_endpoint:
            return None

        # Force a complete reference evaluation after every reconnect.
        self._reference_last_at.clear()
        self._live_reference_cache.clear()
        session = CapitalStreamSession(
            name="vse-entry",
            endpoint=stream_endpoint,
            tokens=self._tokens,
            ping_seconds=self.ping_seconds,
            on_open=self._on_open,
            on_message=self._on_message,
            on_close=self._on_close,
            on_error=self._on_error,
            periodic_tasks=(
                ("refresh", self.refresh_seconds, self._refresh_session),
                ("mirror_recovery", 2, self._schedule_mirror_recovery),
            ),
            health=self._health,
            logger=stream_command_logger(self, debug=self.debug),
        )
        self._session = session
        try:
            session.run()
        finally:
            if self._session is session:
                self._session = None
        return session

    def _login_tokens(self) -> Dict[str, str]:
        try:
            return get_token_headers_with_retry(
                debug=self.debug, retries=3, base_delay=0.7
            )
        except Exception:
            try:
                return get_token_headers(debug=self.debug)
            except Exception as e:
                try:
                    self._log_error(f"[stream] login failed: {e}", key="login_failed")
                except Exception:
                    pass
                return {}

    def _ensure_tokens(self) -> bool:
        if self._tokens:
            if self.debug:
                age = int(time.time() - self._token_ts) if self._token_ts else 0
                self._log_info(
                    f"[stream] using cached token headers (age={age}s)",
                    key="cached_token_headers",
                    require_debug=True,
                )
            return True
        if not self._login_jitter_done:
            self._login_jitter_done = True
            delay = sample_login_jitter_delay()
            if delay > 0:
                if self.debug:
                    self._log_info(
                        f"[stream] startup login jitter {delay:.2f}s",
                        key="startup_login_jitter",
                        require_debug=True,
                    )
                time.sleep(delay)
        if self.debug:
            self._log_info(
                "[stream] logging in for token headers",
                key="logging_in",
                require_debug=True,
            )
        self._tokens = self._login_tokens()
        self._session_offset_hours = None
        if not self._tokens:
            return False
        self._token_ts = time.time()
        return True

    def _invalidate_tokens(self, reason: str) -> None:
        self._tokens = {}
        self._session_offset_hours = None
        self._token_ts = 0.0
        if self.debug:
            self._log_info(
                f"[stream] token headers invalidated ({reason})",
                key=f"token_invalidated|{reason}",
                require_debug=True,
            )

    def _get_stream_endpoint(self, headers: Dict[str, str]) -> str:
        self._session_offset_hours = None
        try:
            hdrs = dict(headers or {})
            hdrs.setdefault("Accept", "application/json")
            hdrs.setdefault("Content-Type", "application/json")
            resp = requests.get(
                f"{CAPITAL_BASE}/api/v1/session", headers=hdrs, timeout=20
            )
            if resp.status_code in (401, 403):
                self._invalidate_tokens(f"auth failed HTTP {resp.status_code}")
                return ""
            if resp.ok:
                data = resp.json() or {}
                if headers is self._tokens:
                    self._session_offset_hours = session_offset_hours(
                        data.get("timezoneOffset")
                    )
                host = (
                    data.get("streamingHost")
                    or data.get("streamEndpoint")
                    or data.get("streamingEndpoint")
                )
                if isinstance(host, str) and host.strip():
                    host = host.strip()
                    if host.endswith("/"):
                        host = host[:-1]
                    if not host.endswith("/connect"):
                        host = host + "/connect"
                    return host
        except Exception:
            pass
        return DEFAULT_STREAM_ENDPOINT

    def _next_corr(self) -> str:
        self._corr_id += 1
        return str(self._corr_id)

    def _ws_send(
        self, payload: Dict[str, Any], session: Optional[CapitalStreamSession] = None
    ) -> bool:
        target = session or self._session
        if target is None:
            return False
        target.send(payload)
        return True

    def _mark_and_check_daily_log(self, key: str) -> bool:
        k = str(key or "").strip()
        if not k:
            return True
        day = datetime.utcnow().date().isoformat()
        with self._log_lock:
            last = self._log_last_day.get(k)
            if last == day:
                return False
            self._log_last_day[k] = day
            return True

    def _log_info(
        self, msg: str, *, key: Optional[str] = None, require_debug: bool = False
    ) -> None:
        if require_debug and not self.debug:
            return
        use_key = f"out|{key or msg}"
        if not self._mark_and_check_daily_log(use_key):
            return
        try:
            self.stdout.write(str(msg))
        except Exception:
            return

    def _log_error(self, msg: str, *, key: Optional[str] = None) -> None:
        use_key = f"err|{key or msg}"
        if not self._mark_and_check_daily_log(use_key):
            return
        try:
            self.stderr.write(str(msg))
        except Exception:
            return

    def _on_open(self, session: CapitalStreamSession, ws) -> None:
        with self._latest_quote_lock:
            self._latest_quotes.clear()
        self._send_subscribe(session=session)

    def _on_close(self, session: CapitalStreamSession, ws, *args) -> None:
        with self._latest_quote_lock:
            self._latest_quotes.clear()
        return None

    def _on_error(self, session: CapitalStreamSession, ws, error) -> None:
        try:
            msg = str(error).lower()
            if "401" in msg or "403" in msg or "unauth" in msg:
                self._invalidate_tokens("websocket auth error")
        except Exception:
            pass

    def _on_message(self, session: CapitalStreamSession, ws, message: str) -> None:
        """Keep the websocket reader O(1); strategy work happens in one worker."""
        try:
            data = json.loads(message)
        except Exception:
            return
        if not isinstance(data, dict) or data.get("destination") != "quote":
            return
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return
        epic = payload.get("epic")
        if not isinstance(epic, str):
            return
        bid = _safe_float(payload.get("bid"))
        ofr = _safe_float(payload.get("ofr"))
        if bid is None and ofr is None:
            return
        self._remember_latest_quote(
            session_id=session.session_id,
            epic=epic,
            bid=bid,
            ofr=ofr,
            timestamp=payload.get("timestamp"),
        )
        queued_payload = dict(payload)
        queued_payload["_stream_session_id"] = session.session_id
        self._quote_worker.submit(
            f"{session.session_id}:{_canonical_epic(epic)}", queued_payload
        )

    def _remember_latest_quote(
        self,
        *,
        session_id: str,
        epic: str,
        bid: Optional[float],
        ofr: Optional[float],
        timestamp: Any,
    ) -> None:
        """Keep the newest raw quote independently of the coalescing worker."""
        lock = getattr(self, "_latest_quote_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._latest_quote_lock = lock
        latest = getattr(self, "_latest_quotes", None)
        if not isinstance(latest, dict):
            latest = {}
            self._latest_quotes = latest
        record = {
            "session_id": str(session_id),
            "bid": bid,
            "ofr": ofr,
            "timestamp": timestamp,
            "received_at_monotonic": time.monotonic(),
        }
        with lock:
            latest[_canonical_epic(epic)] = record

    def _fresh_execution_quote(
        self, epic: str, side: str
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Return a current two-sided quote or a retryable fail-closed reason."""
        side_normalized = str(side or "").strip().lower()
        if side_normalized not in {"long", "short"}:
            return False, "pre_exec_invalid_side", None
        active_session = getattr(self, "_session", None)
        if active_session is None or not bool(getattr(active_session, "active", True)):
            return False, "pre_exec_quote_stream_disconnected", None
        lock = getattr(self, "_latest_quote_lock", None)
        latest = getattr(self, "_latest_quotes", None)
        if lock is None or not isinstance(latest, dict):
            return False, "pre_exec_no_current_quote", None
        with lock:
            stored = latest.get(_canonical_epic(epic))
            quote = dict(stored) if isinstance(stored, dict) else None
        if not isinstance(quote, dict):
            return False, "pre_exec_no_current_quote", None
        if str(quote.get("session_id") or "") != str(active_session.session_id):
            return False, "pre_exec_quote_session_mismatch", None

        bid = _safe_float(quote.get("bid"))
        ofr = _safe_float(quote.get("ofr"))
        received_at = _safe_float(quote.get("received_at_monotonic"))
        if (
            bid is None
            or ofr is None
            or bid <= MIN_PRICE
            or ofr <= MIN_PRICE
            or ofr < bid
            or received_at is None
        ):
            return False, "pre_exec_invalid_current_quote", None
        age = max(0.0, time.monotonic() - float(received_at))
        if age > float(LATEST_EXECUTION_QUOTE_MAX_AGE_SEC):
            return (
                False,
                "pre_exec_stale_current_quote",
                {
                    "bid": bid,
                    "ofr": ofr,
                    "age_seconds": age,
                },
            )
        quote.update(
            {
                "bid": bid,
                "ofr": ofr,
                "mid": (bid + ofr) / 2.0,
                "price": ofr if side_normalized == "long" else bid,
                "age_seconds": age,
                "source": "stream",
                "base_url": CAPITAL_BASE.rstrip("/"),
                "epic": _canonical_epic(epic),
            }
        )
        try:
            quote = validate_quote(quote, side_normalized)
        except ExecutionDeferred as exc:
            return False, exc.reason, quote
        return True, "", quote

    def _execution_quote_for_account(
        self, base_url, headers, epic, side, *, timezone_offset_hours=None
    ):
        # Never use the DEMO subscription to authorize a LIVE order. If this
        # stream belongs to the requested account environment, give its reader
        # a short opportunity to deliver the next tick before a fresh REST read.
        if base_url.rstrip("/") == CAPITAL_BASE.rstrip("/"):
            for attempt in range(3):
                ok, _reason, quote = self._fresh_execution_quote(epic, side)
                if ok and quote is not None:
                    return quote
                if attempt < 2:
                    time.sleep(0.1)
            if headers is getattr(self, "_tokens", None):
                timezone_offset_hours = getattr(self, "_session_offset_hours", None)
        # A stale tick can roll over while the order is still valid. Re-read
        # once without redoing login/sizing. Never extend the entry deadline.
        for attempt in range(2):
            try:
                return fetch_execution_quote(
                    base_url,
                    headers,
                    epic,
                    side,
                    timezone_offset_hours=timezone_offset_hours,
                )
            except ExecutionDeferred as exc:
                if attempt or exc.reason != "pre_exec_stale_current_quote":
                    raise
                time.sleep(0.35)

    def _execution_command(self):
        # Execution and recovery are serialized by the entry lock. Keep auth
        # in this worker, never in the durable mirror intent or trade record.
        if not hasattr(self, "_mirror_sessions"):
            self._mirror_sessions = {}
        command = ExecuteSetupCommand(stdout=self.stdout, stderr=self.stderr)
        command._mirror_sessions = self._mirror_sessions
        command.execution_quote_provider = self._execution_quote_for_account
        return command

    def _schedule_mirror_recovery(self, session=None):
        if self.dry_run:
            return
        try:
            for job in MirrorStore(self.base_dir).due():
                epic = (job["context"]["best"].get("instrument") or {}).get("epic")
                if (
                    self.epic_filter
                    and _canonical_epic(epic or "") not in self.epic_filter
                ):
                    continue
                self._action_worker.submit(
                    f"mirror:{job['demo_id']}",
                    self._recover_mirror_action,
                    job["demo_id"],
                )
        except Exception as exc:
            self._log_error(
                f"[live-mirror] recovery scan failed: {type(exc).__name__}",
                key="mirror_recovery_scan",
            )
            self._health.update(
                mirror_status="recovery_error", mirror_error=type(exc).__name__
            )

    def _recover_mirror_action(self, demo_id):
        import fcntl

        with open(self.lock_path, "a+") as guard:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            command = self._execution_command()
            result = command.recover_live_mirror(demo_id)
            job = MirrorStore(self.base_dir).load(demo_id)
            self._health.update(
                mirror_status=result.get("execution_status"),
                mirror_error=result.get("error"),
                mirror_attempts=result.get("attempts"),
                mirror_demo_id=demo_id,
            )
            if job:
                sid = _signal_id_for(job["context"]["best"])
                self._emit_telemetry(
                    event="live_mirror_status",
                    reason=result.get("error") or job["state"],
                    sig={"signal_id": sid},
                    values={
                        "demo_id": demo_id,
                        "state": job["state"],
                        "attempts": job["attempts"],
                        "quote": job.get("quote"),
                    },
                    throttle_key="",
                    throttle_sec=0.0,
                )
                if job["state"] in TERMINAL_STATES:
                    self._mark_signal(
                        sid,
                        "executed" if result.get("ok") else "partial",
                        None if result.get("ok") else f"live_mirror_{job['state']}",
                        deal_id=demo_id,
                    )

    def _process_quote_payload(self, epic_key: str, payload: Dict[str, Any]) -> None:
        active_session = self._session
        if (
            active_session is None
            or payload.get("_stream_session_id") != active_session.session_id
        ):
            return
        message = json.dumps(
            {"destination": "quote", "payload": payload}, separators=(",", ":")
        )
        self._process_quote_message(message)

    def _process_quote_message(self, message: str) -> None:
        try:
            data = json.loads(message)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        if data.get("destination") != "quote":
            return
        payload = data.get("payload") or {}
        epic = payload.get("epic")
        if not isinstance(epic, str):
            return
        epic_key = _canonical_epic(epic)
        # Preserve hourly OHLC extremes from all quotes coalesced by the worker,
        # then apply the newest quote last so its close remains authoritative.
        confirm_payloads: List[Dict[str, Any]] = []
        for candidate in (
            payload.get("_long_touch"),
            payload.get("_short_touch"),
            payload,
        ):
            if not isinstance(candidate, dict):
                continue
            if any(
                candidate is existing or candidate == existing
                for existing in confirm_payloads
            ):
                continue
            confirm_payloads.append(candidate)
        for candidate in confirm_payloads:
            candidate_bid = _safe_float(candidate.get("bid"))
            candidate_ofr = _safe_float(candidate.get("ofr"))
            if candidate_bid is None and candidate_ofr is None:
                continue
            try:
                candidate_ts_raw = candidate.get("timestamp")
                candidate_ts = (
                    int(candidate_ts_raw) if candidate_ts_raw is not None else None
                )
            except Exception:
                candidate_ts = None
            candidate_ts_ms = self._tick_ts_ms(candidate_ts)
            if candidate_bid is not None and candidate_ofr is not None:
                candidate_mid = (float(candidate_bid) + float(candidate_ofr)) / 2.0
            else:
                candidate_mid = float(
                    candidate_bid if candidate_bid is not None else candidate_ofr
                )
            if math.isfinite(candidate_mid):
                self._update_confirm_bar_from_tick(
                    epic_key, candidate_mid, int(candidate_ts_ms)
                )

        with self._signals_lock:
            signals = list(self._signals_by_epic.get(epic_key, []))
        for sig in signals:
            sid = str(sig.get("signal_id") or "")
            if not sid:
                sid = _signal_id_for(
                    sig.get("signal") if isinstance(sig.get("signal"), dict) else sig
                )
            if self._signal_is_dropped(sid):
                continue
            expected_side = str(sig.get("side") or "").strip().lower()
            evaluation_payloads: List[Tuple[str, Dict[str, Any]]] = []
            if expected_side == "long":
                selected = payload.get("_long_touch")
                evaluation_payloads.append(
                    ("long", selected if isinstance(selected, dict) else payload)
                )
            elif expected_side == "short":
                selected = payload.get("_short_touch")
                evaluation_payloads.append(
                    ("short", selected if isinstance(selected, dict) else payload)
                )
            else:
                for role, selected in (
                    ("long", payload.get("_long_touch")),
                    ("short", payload.get("_short_touch")),
                ):
                    if isinstance(selected, dict):
                        evaluation_payloads.append((role, selected))
                if not any(
                    payload == existing
                    for _existing_role, existing in evaluation_payloads
                ):
                    evaluation_payloads.append(("latest", payload))
                try:
                    evaluation_payloads.sort(
                        key=lambda item: int(item[1].get("timestamp") or 0)
                    )
                except Exception:
                    pass

            evaluated: List[
                Tuple[
                    bool,
                    Dict[str, Any],
                    Optional[float],
                    Optional[float],
                    Optional[int],
                    int,
                ]
            ] = []
            for role, selected_payload in evaluation_payloads:
                candidate_bid = _safe_float(selected_payload.get("bid"))
                candidate_ofr = _safe_float(selected_payload.get("ofr"))
                if candidate_bid is None and candidate_ofr is None:
                    continue
                try:
                    candidate_ts_raw = selected_payload.get("timestamp")
                    candidate_ts = (
                        int(candidate_ts_raw) if candidate_ts_raw is not None else None
                    )
                except Exception:
                    candidate_ts = None
                candidate_ts_ms = self._tick_ts_ms(candidate_ts)
                candidate_live = self._recompute_live_signal(
                    sig,
                    candidate_bid,
                    candidate_ofr,
                    use_fast_gate=True,
                )
                if not isinstance(candidate_live, dict):
                    continue
                candidate_side = str(candidate_live.get("side") or "").strip().lower()
                if role in {"long", "short"} and candidate_side != role:
                    continue
                candidate_trigger = _safe_float(
                    candidate_live.get("entry_trigger") or candidate_live.get("entry")
                )
                if candidate_side == "long":
                    candidate_px = (
                        candidate_ofr if candidate_ofr is not None else candidate_bid
                    )
                    candidate_hit = (
                        candidate_px is not None
                        and candidate_trigger is not None
                        and candidate_px >= candidate_trigger
                    )
                elif candidate_side == "short":
                    candidate_px = (
                        candidate_bid if candidate_bid is not None else candidate_ofr
                    )
                    candidate_hit = (
                        candidate_px is not None
                        and candidate_trigger is not None
                        and candidate_px <= candidate_trigger
                    )
                else:
                    candidate_hit = False
                evaluated.append(
                    (
                        bool(candidate_hit),
                        candidate_live,
                        candidate_bid,
                        candidate_ofr,
                        candidate_ts,
                        int(candidate_ts_ms),
                    )
                )
                if candidate_hit:
                    break
            if not evaluated:
                continue
            hit_evaluations = [item for item in evaluated if item[0]]
            _selected_hit, live, bid, ofr, ts_val, ts_ms = (
                hit_evaluations[0] if hit_evaluations else evaluated[-1]
            )
            side = live.get("side")
            entry_trigger = live.get("entry_trigger") or live.get("entry")
            entry_trigger = _safe_float(entry_trigger)
            stop_val = _safe_float(live.get("stop"))
            if (
                entry_trigger is None
                or stop_val is None
                or side not in ("long", "short")
            ):
                self._emit_telemetry(
                    event="recompute_reject",
                    reason="invalid_recompute_values",
                    sig=sig,
                    epic=epic_key,
                    side=str(side) if side else None,
                    values={
                        "bid": bid,
                        "ask": ofr,
                        "entry_trigger": entry_trigger,
                        "stop": stop_val,
                    },
                    throttle_key=f"{sid}|invalid_recompute_values",
                    throttle_sec=20.0,
                )
                drop_reason = self._record_invalid_recompute(sid, time.time())
                if drop_reason:
                    self._drop_signal(
                        sid,
                        drop_reason,
                        epic=epic_key,
                        side=str(side) if side else None,
                    )
                continue
            now_ts = time.time()
            if _as_bool(live.get("frozen_daily_signal"), default=False):
                stop_quote = bid if side == "long" else ofr
                stop_invalidated = stop_quote is not None and (
                    (side == "long" and float(stop_quote) <= float(stop_val))
                    or (side == "short" and float(stop_quote) >= float(stop_val))
                )
                if stop_invalidated:
                    self._drop_signal(
                        sid,
                        "stop_invalidated_before_entry",
                        epic=epic_key,
                        side=str(side),
                    )
                    continue
            if side == "long":
                px = ofr if ofr is not None else bid
                hit_raw = (px is not None) and (px >= float(entry_trigger))
            else:
                px = bid if bid is not None else ofr
                hit_raw = (px is not None) and (px <= float(entry_trigger))
            if px is None:
                continue
            valid_for_hit, invalid_reason, check_info = (
                self._validate_live_signal_for_hit(
                    epic_key=epic_key,
                    side=str(side),
                    px=float(px),
                    entry_trigger=float(entry_trigger),
                    stop_val=float(stop_val),
                    enforce_touch_overshoot=not _as_bool(
                        live.get("frozen_daily_signal"), default=False
                    ),
                )
            )
            if not valid_for_hit:
                self._emit_telemetry(
                    event="recompute_reject",
                    reason=invalid_reason,
                    sig=live,
                    epic=epic_key,
                    side=str(side),
                    values={
                        "bid": bid,
                        "ask": ofr,
                        "price": px,
                        "entry_trigger": entry_trigger,
                        "stop": stop_val,
                        **(check_info or {}),
                    },
                    throttle_key=f"{sid}|{invalid_reason}",
                    throttle_sec=20.0,
                )
                if invalid_reason in {
                    "invalid_price_values",
                    "invalid_stop",
                    "stop_too_close",
                    "invalid_side",
                }:
                    drop_reason = self._record_invalid_recompute(sid, now_ts)
                    if drop_reason:
                        self._drop_signal(
                            sid, drop_reason, epic=epic_key, side=str(side)
                        )
                if self.debug:
                    self._log_info(
                        f"[stream] reject {epic_key} {side}: {invalid_reason}",
                        key=f"reject|{epic_key}|{side}|{invalid_reason}",
                        require_debug=True,
                    )
                continue
            drop_reason = self._record_valid_recompute(
                sid,
                side=str(side),
                entry_trigger=float(entry_trigger),
                stop_val=float(stop_val),
                now_ts=now_ts,
            )
            if drop_reason:
                self._drop_signal(sid, drop_reason, epic=epic_key, side=str(side))
                continue

            hit_for_structure = bool(hit_raw)
            if hit_raw and px is not None:
                if not self._has_consensus(sid, side=str(side), now_ts=now_ts):
                    self._emit_telemetry(
                        event="hold_no_consensus",
                        reason="consensus_pending",
                        sig=live,
                        epic=epic_key,
                        side=str(side),
                        values={
                            "bid": bid,
                            "ask": ofr,
                            "price": px,
                            "entry_trigger": entry_trigger,
                            "stop": stop_val,
                        },
                        throttle_key=f"{sid}|consensus_pending",
                        throttle_sec=20.0,
                    )
                    self._debug_write(
                        f"[stream] hold {epic_key} {side}: no consensus yet",
                        throttle_key=f"{sid}|hold_no_consensus",
                        throttle_sec=60.0,
                    )
                    hit_for_structure = False
                if hit_for_structure and not _as_bool(
                    live.get("frozen_daily_signal"), default=False
                ):
                    try:
                        mid_for_gate = (
                            ((float(bid) + float(ofr)) / 2.0)
                            if (bid is not None and ofr is not None)
                            else float(px)
                        )
                    except Exception:
                        mid_for_gate = float(px)
                    raw_live = live.get("raw") if isinstance(live, dict) else {}
                    if not isinstance(raw_live, dict):
                        raw_live = {}
                    raw_live = apply_vse_filter_defaults(raw_live)
                    regime_mode = raw_live.get("regime_filter_mode", "er")
                    htf_mode = raw_live.get("htf_filter_mode", "wma200")
                    skip_weekends_gate = _as_bool(
                        raw_live.get("skip_weekends"),
                        default=(not _is_crypto_epic(epic_key)),
                    )
                    regime_ok, regime_info = self._regime_filter_ok(
                        epic_key=epic_key,
                        side=str(side),
                        mid=float(mid_for_gate),
                        mode=regime_mode,
                        regime_er_window=raw_live.get("regime_er_window", 7),
                        regime_er_min=raw_live.get("regime_er_min", 0.25),
                        adx_period=raw_live.get("adx_period", 14),
                        min_adx=raw_live.get("min_adx", 10.0),
                        wma_period=raw_live.get("wma_period", 60),
                        wma_slope_lookback=raw_live.get("wma_slope_lookback", 3),
                        min_wma_slope_bps_per_bar=raw_live.get(
                            "min_wma_slope_bps_per_bar", 2.5
                        ),
                        allow_unknown=bool(
                            raw_live.get("stoch_side_allow_unknown", False)
                        ),
                        stoch_side_mode=raw_live.get("stoch_side_mode", "w7"),
                        stoch_side_upper=raw_live.get("stoch_side_upper", 80.0),
                        stoch_side_lower=raw_live.get("stoch_side_lower", 20.0),
                        stoch_side_direction_mode=raw_live.get(
                            "stoch_side_direction_mode", "previous"
                        ),
                        stoch_side_calc_style=raw_live.get(
                            "stoch_side_calc_style", "current"
                        ),
                        skip_weekends=skip_weekends_gate,
                    )
                    if not regime_ok:
                        regime_reason = f"regime_filter_{regime_mode}"
                        self._emit_telemetry(
                            event="hold_regime_filter",
                            reason=regime_reason,
                            sig=live,
                            epic=epic_key,
                            side=str(side),
                            values={
                                "bid": bid,
                                "ask": ofr,
                                "price": px,
                                "entry_trigger": entry_trigger,
                                "stop": stop_val,
                                **(regime_info or {}),
                            },
                            throttle_key=f"{sid}|{regime_reason}",
                            throttle_sec=20.0,
                        )
                        self._debug_write(
                            f"[stream] hold {epic_key} {side}: {regime_reason}",
                            throttle_key=f"{sid}|hold_{regime_reason}",
                            throttle_sec=120.0,
                        )
                        hit_for_structure = False
                    else:
                        self._emit_telemetry(
                            event="pass_regime_filter",
                            reason="regime_filter_pass",
                            sig=live,
                            epic=epic_key,
                            side=str(side),
                            values={
                                "bid": bid,
                                "ask": ofr,
                                "price": px,
                                "gate_mid": mid_for_gate,
                                "entry_trigger": entry_trigger,
                                "stop": stop_val,
                                **(regime_info or {}),
                            },
                            throttle_key=f"{sid}|pass_regime_filter|{regime_mode}",
                            throttle_sec=20.0,
                        )
                        self._debug_write(
                            f"[stream] hold {epic_key} {side}: regime_filter_pass mode={regime_mode} "
                            f"mid={mid_for_gate:.6f}",
                            throttle_key=f"{sid}|dbg_pass_regime_filter|{regime_mode}",
                            throttle_sec=120.0,
                        )
                if hit_for_structure and not _as_bool(
                    live.get("frozen_daily_signal"), default=False
                ):
                    trend_ok, trend_info = self._htf_trend_ok(
                        epic_key=epic_key,
                        side=str(side),
                        mid=float(mid_for_gate),
                        htf_filter_mode=htf_mode,
                        htf_trend_wma_period=raw_live.get("htf_trend_wma_period"),
                        skip_weekends=skip_weekends_gate,
                    )
                    if not trend_ok:
                        trend_reason = f"htf_filter_{resolve_htf_filter_mode(raw_live)}"
                        self._emit_telemetry(
                            event="hold_trend_filter",
                            reason=trend_reason,
                            sig=live,
                            epic=epic_key,
                            side=str(side),
                            values={
                                "bid": bid,
                                "ask": ofr,
                                "price": px,
                                "entry_trigger": entry_trigger,
                                "stop": stop_val,
                                **(trend_info or {}),
                            },
                            throttle_key=f"{sid}|{trend_reason}",
                            throttle_sec=20.0,
                        )
                        self._debug_write(
                            f"[stream] hold {epic_key} {side}: {trend_reason}",
                            throttle_key=f"{sid}|hold_{trend_reason}",
                            throttle_sec=120.0,
                        )
                        hit_for_structure = False
                    else:
                        self._emit_telemetry(
                            event="pass_trend_filter",
                            reason="htf_filter_pass",
                            sig=live,
                            epic=epic_key,
                            side=str(side),
                            values={
                                "bid": bid,
                                "ask": ofr,
                                "price": px,
                                "gate_mid": mid_for_gate,
                                "entry_trigger": entry_trigger,
                                "stop": stop_val,
                                **(trend_info or {}),
                            },
                            throttle_key=f"{sid}|pass_trend_filter|{htf_mode}",
                            throttle_sec=20.0,
                        )
                        self._debug_write(
                            f"[stream] hold {epic_key} {side}: htf_filter_pass mode={htf_mode} "
                            f"mid={mid_for_gate:.6f}",
                            throttle_key=f"{sid}|dbg_pass_trend_filter|{htf_mode}",
                            throttle_sec=120.0,
                        )
                if hit_for_structure:
                    self._emit_telemetry(
                        event="trigger_hit",
                        reason="entry_trigger_hit",
                        sig=live,
                        epic=epic_key,
                        side=str(side),
                        values={
                            "bid": bid,
                            "ask": ofr,
                            "price": px,
                            "entry_trigger": entry_trigger,
                            "stop": stop_val,
                        },
                        throttle_key=f"{sid}|trigger_hit",
                        throttle_sec=5.0,
                    )

            status, seq_info = self._advance_second_entry_confirmation(
                sid=sid,
                epic_key=epic_key,
                side=str(side),
                hit=bool(hit_for_structure),
                px=float(px),
                stop_val=float(stop_val),
                ts_ms=int(ts_ms),
                cancel_on_stop=_as_bool(live.get("frozen_daily_signal"), default=False),
                valid_from_utc=live.get("valid_from_utc"),
            )
            if status == "reject_stop_invalidated":
                self._drop_signal(
                    sid,
                    "stop_invalidated_before_entry",
                    epic=epic_key,
                    side=str(side),
                )
                continue
            if status == "reject_stop_inside_correction":
                self._emit_telemetry(
                    event="signal_drop",
                    reason="stop_inside_correction",
                    sig=live,
                    epic=epic_key,
                    side=str(side),
                    values={
                        "entry_trigger": entry_trigger,
                        "stop": stop_val,
                        **(seq_info or {}),
                    },
                    throttle_key="",
                    throttle_sec=0.0,
                )
                self._drop_touch_state(sid)
                self._mark_signal(sid, "skipped", "stop_inside_correction")
                if self.debug:
                    self._log_info(
                        f"[stream] skip {epic_key} {side}: stop inside correction",
                        key=f"skip_stop_inside_correction|{epic_key}|{side}",
                        require_debug=True,
                    )
                continue
            if status in {"wait_hit", "wait_correction", "wait_break"}:
                if status != "wait_hit":
                    self._emit_telemetry(
                        event="hold_second_entry_structure",
                        reason=status,
                        sig=live,
                        epic=epic_key,
                        side=str(side),
                        values={
                            "entry_trigger": entry_trigger,
                            "stop": stop_val,
                            **(seq_info or {}),
                        },
                        throttle_key=f"{sid}|{status}",
                        throttle_sec=20.0,
                    )
                continue

            self._emit_telemetry(
                event="trigger_confirmed_second_entry",
                reason="second_entry_confirmed",
                sig=live,
                epic=epic_key,
                side=str(side),
                values={
                    "price": px,
                    "entry_trigger": entry_trigger,
                    "stop": stop_val,
                    **(seq_info or {}),
                },
                throttle_key=f"{sid}|second_entry_confirmed",
                throttle_sec=2.0,
            )
            if self.debug:
                self._log_info(
                    f"[stream] second-entry confirmed {epic_key} {side} @ {px}",
                    key=f"second_entry_confirmed|{epic_key}|{side}",
                    require_debug=True,
                )
            self._trigger_entry(live, float(px), ts_val)

        # Evaluating a retained touch can temporarily set today's close to an
        # older extreme. Always finish the batch at the newest quote while
        # retaining every high/low seen during the evaluations.
        latest_bid = _safe_float(payload.get("bid"))
        latest_ofr = _safe_float(payload.get("ofr"))
        if latest_bid is not None or latest_ofr is not None:
            if latest_bid is not None and latest_ofr is not None:
                latest_mid = (latest_bid + latest_ofr) / 2.0
            else:
                latest_mid = float(latest_bid if latest_bid is not None else latest_ofr)
            self._get_today_bar(epic_key, latest_mid, persist=True)

    def _refresh_session(self, session: CapitalStreamSession) -> None:
        self._refresh_signals()
        self._sync_subscriptions(session=session)

    def _send_subscribe(self, session: Optional[CapitalStreamSession] = None) -> None:
        target_session = session or self._session
        if target_session is None:
            return
        with self._signals_lock:
            desired = sorted(self._signals_by_epic.keys())
        if self.epic_filter:
            desired = [e for e in desired if e in self.epic_filter]
        if not desired:
            return
        # Capital streaming allows max 40 epics per subscription
        chunks = [desired[i : i + 40] for i in range(0, len(desired), 40)]
        for chunk in chunks:
            self._ws_send(
                {
                    "destination": "marketData.subscribe",
                    "correlationId": self._next_corr(),
                    "cst": self._tokens.get("CST"),
                    "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                    "payload": {"epics": chunk},
                },
                session=session,
            )
            target_session.add_subscriptions(chunk)

    def _send_unsubscribe(
        self,
        epics: List[str],
        session: Optional[CapitalStreamSession] = None,
    ) -> None:
        if not epics:
            return
        target_session = session or self._session
        if target_session is None:
            return
        self._ws_send(
            {
                "destination": "marketData.unsubscribe",
                "correlationId": self._next_corr(),
                "cst": self._tokens.get("CST"),
                "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                "payload": {"epics": epics},
            },
            session=session,
        )
        target_session.remove_subscriptions(epics)

    def _sync_subscriptions(
        self, session: Optional[CapitalStreamSession] = None
    ) -> None:
        target_session = session or self._session
        if target_session is None:
            return
        with self._signals_lock:
            desired = set(self._signals_by_epic.keys())
        if self.epic_filter:
            desired = {e for e in desired if e in self.epic_filter}
        subscribed = target_session.subscribed_epics()
        to_add = sorted(desired - subscribed)
        to_drop = sorted(subscribed - desired)
        if to_drop:
            self._send_unsubscribe(to_drop, session=session)
        if to_add:
            chunks = [to_add[i : i + 40] for i in range(0, len(to_add), 40)]
            for chunk in chunks:
                self._ws_send(
                    {
                        "destination": "marketData.subscribe",
                        "correlationId": self._next_corr(),
                        "cst": self._tokens.get("CST"),
                        "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                        "payload": {"epics": chunk},
                    },
                    session=session,
                )
                target_session.add_subscriptions(chunk)
        if not desired:
            target_session.close("idle_no_active_signals")

    def _emit_telemetry(
        self,
        *,
        event: str,
        reason: Optional[str] = None,
        sig: Optional[Dict[str, Any]] = None,
        epic: Optional[str] = None,
        side: Optional[str] = None,
        values: Optional[Dict[str, Any]] = None,
        throttle_key: Optional[str] = None,
        throttle_sec: float = 0.0,
    ) -> None:
        try:
            rec: Dict[str, Any] = {
                "ts_utc": _utc_now_iso(),
                "event": str(event),
            }
            if reason:
                rec["reason"] = str(reason)
            if isinstance(sig, dict):
                sid = sig.get("signal_id")
                if not sid:
                    sid = _signal_id_for(
                        sig.get("signal")
                        if isinstance(sig.get("signal"), dict)
                        else sig
                    )
                if sid:
                    rec["signal_id"] = str(sid)
                if epic is None:
                    inst = (
                        sig.get("instrument")
                        if isinstance(sig.get("instrument"), dict)
                        else {}
                    )
                    epic = sig.get("epic") or (
                        inst.get("epic") if isinstance(inst, dict) else None
                    )
                if side is None:
                    side = sig.get("side")
            if epic:
                rec["epic"] = _canonical_epic(str(epic))
            if side:
                rec["side"] = str(side).strip().lower()
            if isinstance(values, dict):
                for k, v in values.items():
                    if v is None:
                        continue
                    if isinstance(v, float) and not math.isfinite(v):
                        continue
                    rec[str(k)] = v

            if throttle_sec <= 0.0:
                throttle_sec = float(TELEMETRY_DEFAULT_THROTTLE_SEC)
            if throttle_key is None:
                throttle_key = "|".join(
                    [
                        str(rec.get("event") or ""),
                        str(rec.get("reason") or ""),
                        str(rec.get("signal_id") or ""),
                        str(rec.get("epic") or ""),
                        str(rec.get("side") or ""),
                    ]
                )
            now_ts = time.time()
            with self._telemetry_lock:
                if throttle_key:
                    last = self._telemetry_last_emit.get(throttle_key)
                    if isinstance(last, (int, float)) and (
                        now_ts - float(last)
                    ) < float(throttle_sec):
                        return
                    self._telemetry_last_emit[throttle_key] = float(now_ts)
                try:
                    os.makedirs(os.path.dirname(self.telemetry_path), exist_ok=True)
                    with open(self.telemetry_path, "a", encoding="utf-8") as tf:
                        tf.write(json.dumps(rec, ensure_ascii=True) + "\n")
                except Exception:
                    return
        except Exception:
            return

    def _debug_write(
        self,
        msg: str,
        *,
        throttle_key: Optional[str] = None,
        throttle_sec: float = 0.0,
    ) -> None:
        key = str(throttle_key) if throttle_key else str(msg)
        self._log_info(str(msg), key=f"debug|{key}", require_debug=True)

    def _prune_signal_health(self, active_ids: set[str]) -> None:
        with self._health_lock:
            if not active_ids:
                self._signal_health = {}
                return
            stale = [sid for sid in self._signal_health.keys() if sid not in active_ids]
            for sid in stale:
                self._signal_health.pop(sid, None)

    def _prune_touch_state(self, active_ids: set[str]) -> None:
        changed = False
        with self._touch_lock:
            if not active_ids:
                if self._touch_state:
                    self._touch_state = {}
                    changed = True
            else:
                stale = [
                    sid for sid in self._touch_state.keys() if sid not in active_ids
                ]
                for sid in stale:
                    self._touch_state.pop(sid, None)
                changed = bool(stale)
        if changed:
            self._persist_touch_state()

    def _drop_touch_state(self, sid: str) -> None:
        if not sid:
            return
        changed = False
        with self._touch_lock:
            changed = sid in self._touch_state
            self._touch_state.pop(sid, None)
        if changed:
            self._persist_touch_state()

    def _touch_state_for(self, sid: str, side: str) -> Dict[str, Any]:
        with self._touch_lock:
            st = self._touch_state.get(sid)
            if not isinstance(st, dict) or st.get("side") != side:
                st = {
                    "side": side,
                    "phase": "wait_hit",
                    "was_hit": False,
                    "last_closed_start_ms": None,
                    "arm_ts_ms": None,
                    "arm_price": None,
                    "correction_bars": 0,
                    "corr_low": None,
                    "corr_high": None,
                }
                self._touch_state[sid] = st
            return dict(st)

    def _set_touch_state(self, sid: str, state: Dict[str, Any]) -> None:
        if not sid or not isinstance(state, dict):
            return
        with self._touch_lock:
            self._touch_state[sid] = dict(state)
        self._persist_touch_state()

    def _touch_state_snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._touch_lock:
            out: Dict[str, Dict[str, Any]] = {}
            for sid, st in self._touch_state.items():
                if not isinstance(st, dict):
                    continue
                out[str(sid)] = {
                    "side": str(st.get("side") or ""),
                    "phase": str(st.get("phase") or "wait_hit"),
                    "was_hit": bool(st.get("was_hit")),
                    "last_closed_start_ms": st.get("last_closed_start_ms"),
                    "arm_ts_ms": st.get("arm_ts_ms"),
                    "arm_price": st.get("arm_price"),
                    "correction_bars": int(st.get("correction_bars") or 0),
                    "corr_low": st.get("corr_low"),
                    "corr_high": st.get("corr_high"),
                }
            return out

    def _persist_touch_state(self) -> None:
        path = getattr(self, "touch_state_path", None)
        if not path:
            return
        try:
            payload = self._touch_state_snapshot()
            tmp_path = f"{path}.tmp"
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=True)
            os.replace(tmp_path, path)
        except Exception as e:
            if self.debug:
                self._log_error(
                    f"[stream] persist touch state failed: {e}",
                    key="persist_touch_state_failed",
                )

    def _load_persisted_touch_state(self) -> None:
        path = getattr(self, "touch_state_path", None)
        if not path or not os.path.exists(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f) or {}
        except Exception as e:
            if self.debug:
                self._log_error(
                    f"[stream] load touch state failed: {e}",
                    key="load_touch_state_failed",
                )
            return
        if not isinstance(raw, dict):
            return
        loaded: Dict[str, Dict[str, Any]] = {}
        for sid, st in raw.items():
            if not isinstance(sid, str) or not isinstance(st, dict):
                continue
            side = str(st.get("side") or "").strip().lower()
            if side not in {"long", "short"}:
                continue
            loaded[sid] = {
                "side": side,
                "phase": str(st.get("phase") or "wait_hit"),
                "was_hit": bool(st.get("was_hit")),
                "last_closed_start_ms": st.get("last_closed_start_ms"),
                "arm_ts_ms": st.get("arm_ts_ms"),
                "arm_price": st.get("arm_price"),
                "correction_bars": int(st.get("correction_bars") or 0),
                "corr_low": st.get("corr_low"),
                "corr_high": st.get("corr_high"),
            }
        with self._touch_lock:
            self._touch_state = loaded

    def _hourly_df_to_closed_confirm_bars(
        self, df: pd.DataFrame
    ) -> List[Dict[str, Any]]:
        if df is None or df.empty or not isinstance(df.index, pd.DatetimeIndex):
            return []
        use = df.copy()
        try:
            if use.index.tz is not None:
                use.index = use.index.tz_convert(None)
        except Exception:
            pass
        current_hour_start = pd.Timestamp.utcnow().floor("h").tz_localize(None)
        use = use.loc[use.index < current_hour_start].copy()
        if use.empty:
            return []
        out: List[Dict[str, Any]] = []
        for ts, row in use.iterrows():
            start_ts = pd.Timestamp(ts).tz_localize(None)
            start_ms = int(start_ts.timestamp() * 1000.0)
            open_px = _safe_float(row.get("open"))
            high_px = _safe_float(row.get("high"))
            low_px = _safe_float(row.get("low"))
            close_px = _safe_float(row.get("close"))
            if None in (open_px, high_px, low_px, close_px):
                continue
            out.append(
                {
                    "start_ms": start_ms,
                    "end_ms": int(start_ms + int(SECOND_ENTRY_CONFIRM_BAR_MS) - 1),
                    "open": float(open_px),
                    "high": float(high_px),
                    "low": float(low_px),
                    "close": float(close_px),
                    "low_bid": _safe_float(row.get("low_bid")),
                    "high_ask": _safe_float(row.get("high_ask")),
                }
            )
        return out

    def _merge_closed_confirm_bars(
        self, epic_key: str, bars: List[Dict[str, Any]]
    ) -> None:
        if not bars:
            return
        with self._confirm_bar_lock:
            dq = self._confirm_bar_closed.get(epic_key)
            merged: Dict[int, Dict[str, Any]] = {}
            if isinstance(dq, deque):
                for b in list(dq):
                    try:
                        merged[int(b.get("start_ms"))] = dict(b)
                    except Exception:
                        continue
            for b in bars:
                try:
                    merged[int(b.get("start_ms"))] = dict(b)
                except Exception:
                    continue
            ordered = [merged[k] for k in sorted(merged.keys())]
            self._confirm_bar_closed[epic_key] = deque(
                ordered[-int(SECOND_ENTRY_CONFIRM_MAX_BARS) :],
                maxlen=int(SECOND_ENTRY_CONFIRM_MAX_BARS),
            )

    def _seed_current_confirm_bar_from_hourly_df(
        self, epic_key: str, df: pd.DataFrame
    ) -> None:
        if df is None or df.empty or not isinstance(df.index, pd.DatetimeIndex):
            return
        use = df.copy()
        try:
            if use.index.tz is not None:
                use.index = use.index.tz_convert(None)
        except Exception:
            pass
        current_hour_start = pd.Timestamp.utcnow().floor("h").tz_localize(None)
        try:
            row = use.loc[current_hour_start]
        except Exception:
            return
        if isinstance(row, pd.DataFrame):
            row = row.iloc[-1]
        open_px = _safe_float(row.get("open"))
        high_px = _safe_float(row.get("high"))
        low_px = _safe_float(row.get("low"))
        close_px = _safe_float(row.get("close"))
        if None in (open_px, high_px, low_px, close_px):
            return
        start_ms = int(current_hour_start.timestamp() * 1000.0)
        seeded = {
            "start_ms": start_ms,
            "open": float(open_px),
            "high": float(high_px),
            "low": float(low_px),
            "close": float(close_px),
        }
        with self._confirm_bar_lock:
            cur = self._confirm_bar_current.get(epic_key)
            if not isinstance(cur, dict):
                self._confirm_bar_current[epic_key] = seeded
                return
            try:
                cur_start = int(cur.get("start_ms") or 0)
            except Exception:
                cur_start = 0
            if cur_start != start_ms:
                self._confirm_bar_current[epic_key] = seeded

    def _fetch_confirm_hourly_history(
        self,
        epic_key: str,
        start_dt: pd.Timestamp,
        end_dt: pd.Timestamp,
    ) -> pd.DataFrame:
        if not self._ensure_tokens():
            return pd.DataFrame()
        attempts = 0
        while attempts < 2:
            attempts += 1
            try:
                return _fetch_intraday_history(
                    epic_key,
                    self._tokens,
                    start_dt,
                    end_dt,
                    resolution="HOUR",
                    max_per=500,
                    debug=False,
                )
            except requests.HTTPError as e:
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status not in (401, 403) or attempts >= 2:
                    raise
                self._invalidate_tokens(f"hydrate confirm bars HTTP {status}")
                if not self._ensure_tokens():
                    return pd.DataFrame()
            except Exception:
                raise
        return pd.DataFrame()

    def _hydrate_confirm_bars(
        self, epics: set[str], fetch_latest: bool = False
    ) -> None:
        if not epics:
            return
        for epic_key in sorted({_canonical_epic(e) for e in epics if e}):
            try:
                bars: List[Dict[str, Any]] = []
                merged_df = pd.DataFrame()
                try:
                    df_cache = _load_candles_cache(epic_key, resolution="HOUR")
                except Exception:
                    df_cache = pd.DataFrame()
                if isinstance(df_cache, pd.DataFrame) and not df_cache.empty:
                    merged_df = df_cache.copy()
                    df_cache = df_cache.tail(
                        int(SECOND_ENTRY_CONFIRM_CACHE_LOOKBACK_BARS)
                    ).copy()
                    bars.extend(self._hourly_df_to_closed_confirm_bars(df_cache))
                if fetch_latest and self._tokens:
                    last_fetch = float(
                        self._confirm_api_hydrate_ts.get(epic_key) or 0.0
                    )
                    now_ts = time.time()
                    if now_ts - last_fetch >= float(
                        SECOND_ENTRY_CONFIRM_API_HYDRATE_SEC
                    ):
                        end_dt = pd.Timestamp.utcnow().tz_localize(None)
                        start_dt = end_dt - pd.Timedelta(
                            hours=int(SECOND_ENTRY_CONFIRM_API_BACKFILL_HOURS)
                        )
                        df_api = self._fetch_confirm_hourly_history(
                            epic_key, start_dt, end_dt
                        )
                        self._confirm_api_hydrate_ts[epic_key] = now_ts
                        if isinstance(df_api, pd.DataFrame) and not df_api.empty:
                            if merged_df is None or merged_df.empty:
                                merged_df = df_api.copy()
                            else:
                                merged_df = pd.concat([merged_df, df_api]).sort_index()
                                merged_df = merged_df[
                                    ~merged_df.index.duplicated(keep="last")
                                ]
                            bars.extend(self._hourly_df_to_closed_confirm_bars(df_api))
                self._merge_closed_confirm_bars(epic_key, bars)
                if isinstance(merged_df, pd.DataFrame) and not merged_df.empty:
                    self._seed_current_confirm_bar_from_hourly_df(epic_key, merged_df)
            except Exception as e:
                if self.debug:
                    self._log_error(
                        f"[stream] hydrate confirm bars failed for {epic_key}: {e}",
                        key=f"hydrate_confirm_bars_failed|{epic_key}",
                    )

    def _signal_health_state(self, sid: str) -> Dict[str, Any]:
        with self._health_lock:
            state = self._signal_health.get(sid)
            if not isinstance(state, dict):
                state = {
                    "samples": [],  # list[dict(ts, side, entry, stop)]
                    "invalid_ts": [],  # list[float]
                    "dropped": False,
                    "drop_reason": None,
                }
                self._signal_health[sid] = state
            return state

    def _signal_is_dropped(self, sid: str) -> bool:
        with self._health_lock:
            st = self._signal_health.get(sid) or {}
            return bool(st.get("dropped"))

    def _drop_signal(
        self,
        sid: str,
        reason: str,
        *,
        epic: Optional[str] = None,
        side: Optional[str] = None,
    ) -> None:
        if not sid:
            return
        changed = False
        with self._health_lock:
            st = self._signal_health.get(sid) or {}
            if not st.get("dropped"):
                st["dropped"] = True
                st["drop_reason"] = reason
                self._signal_health[sid] = st
                changed = True
        if changed:
            self._drop_touch_state(sid)
            self._emit_telemetry(
                event="signal_drop",
                reason=reason,
                sig={"signal_id": sid},
                epic=epic,
                side=side,
                values={},
                throttle_key="",
                throttle_sec=0.0,
            )
            if self.debug:
                self._log_info(
                    f"[stream] drop {sid}: {reason}",
                    key=f"signal_drop|{sid}|{reason}",
                    require_debug=True,
                )
            self._mark_signal(sid, "skipped", reason)

    def _record_invalid_recompute(self, sid: str, now_ts: float) -> Optional[str]:
        st = self._signal_health_state(sid)
        with self._health_lock:
            inv = st.get("invalid_ts")
            if not isinstance(inv, list):
                inv = []
            inv.append(float(now_ts))
            cutoff = float(now_ts) - float(UNSTABLE_WINDOW_SEC)
            inv = [t for t in inv if isinstance(t, (int, float)) and float(t) >= cutoff]
            st["invalid_ts"] = inv
            self._signal_health[sid] = st
            if len(inv) >= int(INVALID_STRIKES_TO_DROP):
                return "unstable_recompute_invalid_values"
        return None

    def _record_valid_recompute(
        self,
        sid: str,
        *,
        side: str,
        entry_trigger: float,
        stop_val: float,
        now_ts: float,
    ) -> Optional[str]:
        st = self._signal_health_state(sid)
        with self._health_lock:
            samples = st.get("samples")
            if not isinstance(samples, list):
                samples = []
            samples.append(
                {
                    "ts": float(now_ts),
                    "side": str(side),
                    "entry": float(entry_trigger),
                    "stop": float(stop_val),
                }
            )
            keep_sec = max(float(UNSTABLE_WINDOW_SEC), float(CONSENSUS_WINDOW_SEC))
            cutoff = float(now_ts) - keep_sec
            samples = [
                s
                for s in samples
                if isinstance(s, dict)
                and isinstance(s.get("ts"), (int, float))
                and float(s["ts"]) >= cutoff
            ]
            st["samples"] = samples
            self._signal_health[sid] = st

            unstable_cutoff = float(now_ts) - float(UNSTABLE_WINDOW_SEC)
            unstable = [
                s
                for s in samples
                if isinstance(s, dict)
                and s.get("side") == side
                and isinstance(s.get("ts"), (int, float))
                and float(s["ts"]) >= unstable_cutoff
            ]
            if len(unstable) < int(UNSTABLE_MIN_SAMPLES):
                return None
            ent = [
                float(s.get("entry"))
                for s in unstable
                if isinstance(s.get("entry"), (int, float))
            ]
            stp = [
                float(s.get("stop"))
                for s in unstable
                if isinstance(s.get("stop"), (int, float))
            ]
            if len(ent) < int(UNSTABLE_MIN_SAMPLES) or len(stp) < int(
                UNSTABLE_MIN_SAMPLES
            ):
                return None
            ent_med = _median(ent)
            stp_med = _median(stp)
            if (
                ent_med is None
                or stp_med is None
                or abs(ent_med) <= MIN_PRICE
                or abs(stp_med) <= MIN_PRICE
            ):
                return "unstable_recompute_invalid_values"
            ent_span_pct = ((max(ent) - min(ent)) / abs(ent_med)) * 100.0
            stp_span_pct = ((max(stp) - min(stp)) / abs(stp_med)) * 100.0
            if ent_span_pct > float(MAX_ENTRY_SPAN_PCT):
                return "unstable_recompute_entry_span"
            if stp_span_pct > float(MAX_STOP_SPAN_PCT):
                return "unstable_recompute_stop_span"
        return None

    def _has_consensus(self, sid: str, *, side: str, now_ts: float) -> bool:
        with self._health_lock:
            st = self._signal_health.get(sid) or {}
            samples = st.get("samples")
            if not isinstance(samples, list):
                return False
            cutoff = float(now_ts) - float(CONSENSUS_WINDOW_SEC)
            recent = [
                s
                for s in samples
                if isinstance(s, dict)
                and s.get("side") == side
                and isinstance(s.get("ts"), (int, float))
                and float(s["ts"]) >= cutoff
            ]
            if len(recent) < int(CONSENSUS_MIN_SAMPLES):
                return False
            recent.sort(key=lambda s: float(s.get("ts", 0.0)))
            last_ts = float(recent[-1].get("ts") or 0.0)
            if (float(now_ts) - last_ts) > float(MAX_RECOMPUTE_AGE_SEC):
                return False
            entries = [
                float(s.get("entry"))
                for s in recent
                if isinstance(s.get("entry"), (int, float))
            ]
            stops = [
                float(s.get("stop"))
                for s in recent
                if isinstance(s.get("stop"), (int, float))
            ]
            if len(entries) < int(CONSENSUS_MIN_SAMPLES) or len(stops) < int(
                CONSENSUS_MIN_SAMPLES
            ):
                return False
            ent_med = _median(entries)
            stp_med = _median(stops)
            if (
                ent_med is None
                or stp_med is None
                or abs(ent_med) <= MIN_PRICE
                or abs(stp_med) <= MIN_PRICE
            ):
                return False
            for v in entries:
                dev_bps = (abs(float(v) - ent_med) / abs(ent_med)) * 10000.0
                if dev_bps > float(ENTRY_TOL_BPS):
                    return False
            for v in stops:
                dev_bps = (abs(float(v) - stp_med) / abs(stp_med)) * 10000.0
                if dev_bps > float(STOP_TOL_BPS):
                    return False
            return True

    def _validate_live_signal_for_hit(
        self,
        *,
        epic_key: str,
        side: str,
        px: float,
        entry_trigger: float,
        stop_val: float,
        enforce_touch_overshoot: bool = True,
    ) -> Tuple[bool, str, Dict[str, Any]]:
        info: Dict[str, Any] = {}
        if not (
            math.isfinite(px)
            and math.isfinite(entry_trigger)
            and math.isfinite(stop_val)
        ):
            return False, "invalid_price_values", info
        if px <= MIN_PRICE or entry_trigger <= MIN_PRICE or stop_val <= MIN_PRICE:
            return False, "invalid_price_values", info
        stop_dist = abs(float(px) - float(stop_val))
        min_stop_dist_abs = abs(float(px)) * (float(MIN_STOP_DIST_BPS) / 10000.0)
        info["stop_dist"] = float(stop_dist)
        info["min_stop_dist_abs"] = float(min_stop_dist_abs)
        if stop_dist < min_stop_dist_abs:
            return False, "stop_too_close", info
        if side == "long":
            # Validate stop orientation against current market price.
            # In touch-mode we execute at market, so trigger can be far from current px
            # while still carrying a valid protective stop.
            if not (float(stop_val) < float(px)):
                return False, "invalid_stop", info
        elif side == "short":
            if not (float(stop_val) > float(px)):
                return False, "invalid_stop", info
        else:
            return False, "invalid_side", info
        overshoot = abs(float(px) - float(entry_trigger))
        overshoot_cap_pct = (
            float(MAX_TOUCH_OVERSHOOT_PCT_CRYPTO)
            if _is_crypto_epic(epic_key)
            else float(MAX_TOUCH_OVERSHOOT_PCT_NONCRYPTO)
        )
        overshoot_cap_abs = abs(float(px)) * (overshoot_cap_pct / 100.0)
        overshoot_cap_r = float(MAX_TOUCH_OVERSHOOT_R) * stop_dist
        allowed_overshoot = min(overshoot_cap_abs, overshoot_cap_r)
        info["overshoot"] = float(overshoot)
        info["allowed_overshoot"] = float(allowed_overshoot)
        info["overshoot_cap_abs"] = float(overshoot_cap_abs)
        info["overshoot_cap_r"] = float(overshoot_cap_r)
        if allowed_overshoot <= 0.0:
            return False, "invalid_price_values", info
        info["overshoot_check_enabled"] = bool(
            ENABLE_TOUCH_OVERSHOOT_CAP and enforce_touch_overshoot
        )
        if (
            ENABLE_TOUCH_OVERSHOOT_CAP
            and enforce_touch_overshoot
            and overshoot > allowed_overshoot
        ):
            return False, "trigger_too_far_from_market", info
        return True, "", info

    def _tick_ts_ms(self, ts_val: Optional[int]) -> int:
        try:
            if ts_val is not None:
                out = int(ts_val)
                if out > 0:
                    if out < 10_000_000_000:
                        out *= 1000
                    return int(out)
        except Exception:
            pass
        return int(time.time() * 1000.0)

    def _confirm_bar_start_ms(self, ts_ms: int) -> int:
        return int(ts_ms // int(SECOND_ENTRY_CONFIRM_BAR_MS)) * int(
            SECOND_ENTRY_CONFIRM_BAR_MS
        )

    def _update_confirm_bar_from_tick(
        self, epic_key: str, mid_px: float, ts_ms: int
    ) -> None:
        if not (math.isfinite(mid_px) and mid_px > MIN_PRICE):
            return
        start_ms = self._confirm_bar_start_ms(ts_ms)
        with self._confirm_bar_lock:
            cur = self._confirm_bar_current.get(epic_key)
            if not isinstance(cur, dict):
                self._confirm_bar_current[epic_key] = {
                    "start_ms": int(start_ms),
                    "open": float(mid_px),
                    "high": float(mid_px),
                    "low": float(mid_px),
                    "close": float(mid_px),
                }
                return
            cur_start = int(cur.get("start_ms") or start_ms)
            if start_ms < cur_start:
                return
            if start_ms > cur_start:
                closed = {
                    "start_ms": int(cur_start),
                    "end_ms": int(cur_start + int(SECOND_ENTRY_CONFIRM_BAR_MS) - 1),
                    "open": _safe_float(cur.get("open")),
                    "high": _safe_float(cur.get("high")),
                    "low": _safe_float(cur.get("low")),
                    "close": _safe_float(cur.get("close")),
                }
                if all(
                    isinstance(closed.get(k), (int, float))
                    for k in ("open", "high", "low", "close")
                ):
                    dq = self._confirm_bar_closed.get(epic_key)
                    if not isinstance(dq, deque):
                        dq = deque(maxlen=int(SECOND_ENTRY_CONFIRM_MAX_BARS))
                        self._confirm_bar_closed[epic_key] = dq
                    dq.append(closed)
                self._confirm_bar_current[epic_key] = {
                    "start_ms": int(start_ms),
                    "open": float(mid_px),
                    "high": float(mid_px),
                    "low": float(mid_px),
                    "close": float(mid_px),
                }
                return
            try:
                hi = float(cur.get("high"))
            except Exception:
                hi = float(mid_px)
            try:
                lo = float(cur.get("low"))
            except Exception:
                lo = float(mid_px)
            cur["high"] = max(float(mid_px), hi)
            cur["low"] = min(float(mid_px), lo)
            cur["close"] = float(mid_px)
            self._confirm_bar_current[epic_key] = cur

    def _closed_confirm_bars_since(
        self, epic_key: str, last_start_ms: Optional[int]
    ) -> List[Dict[str, Any]]:
        with self._confirm_bar_lock:
            dq = self._confirm_bar_closed.get(epic_key)
            if not isinstance(dq, deque) or not dq:
                return []
            bars = [dict(x) for x in list(dq)]
        if last_start_ms is None:
            return []
        out: List[Dict[str, Any]] = []
        for b in bars:
            try:
                st = int(b.get("start_ms"))
            except Exception:
                continue
            if st > int(last_start_ms):
                out.append(b)
        return out

    def _latest_closed_confirm_bar_start_ms(self, epic_key: str) -> Optional[int]:
        with self._confirm_bar_lock:
            dq = self._confirm_bar_closed.get(epic_key)
            if not isinstance(dq, deque) or not dq:
                return None
            try:
                return int((dq[-1] or {}).get("start_ms"))
            except Exception:
                return None

    def _advance_second_entry_confirmation(
        self,
        *,
        sid: str,
        epic_key: str,
        side: str,
        hit: bool,
        px: float,
        stop_val: float,
        ts_ms: int,
        cancel_on_stop: bool = False,
        valid_from_utc: Any = None,
    ) -> Tuple[str, Dict[str, Any]]:
        """
        1-hour confirmation sequence after a trigger touch:
        - arm on new touch event
        - wait for >=1 opposite-color closed 1h bar (correction)
        - require strict close break of correction extreme
        - execute only when strategy stop is outside correction invalidation
          (otherwise skip signal; do not widen stop)
        """
        if cancel_on_stop:
            valid_from_ms = None
            try:
                if isinstance(valid_from_utc, str) and valid_from_utc:
                    valid_from_ms = int(
                        datetime.fromisoformat(
                            valid_from_utc.replace("Z", "+00:00")
                        ).timestamp()
                        * 1000
                    )
            except Exception:
                valid_from_ms = None
            with self._confirm_bar_lock:
                closed = list(self._confirm_bar_closed.get(epic_key) or [])
            for bar in closed:
                try:
                    start_ms = int(bar.get("start_ms"))
                except Exception:
                    start_ms = None
                if valid_from_ms is not None and (
                    start_ms is None or start_ms < int(valid_from_ms)
                ):
                    continue
                extreme = _safe_float(
                    bar.get("low_bid") if side == "long" else bar.get("high_ask")
                )
                if extreme is None:
                    extreme = _safe_float(
                        bar.get("low") if side == "long" else bar.get("high")
                    )
                if extreme is None:
                    continue
                if (side == "long" and extreme <= float(stop_val)) or (
                    side == "short" and extreme >= float(stop_val)
                ):
                    return "reject_stop_invalidated", {
                        "phase": "cancelled",
                        "stop": float(stop_val),
                        "stop_extreme": float(extreme),
                        "bar_start_ms": start_ms,
                    }
        st = self._touch_state_for(sid, side)
        side_sign = 1 if side == "long" else -1
        phase = str(st.get("phase") or "wait_hit")
        last_seen = st.get("last_closed_start_ms")
        if last_seen is None:
            if phase == "wait_hit":
                st["last_closed_start_ms"] = self._latest_closed_confirm_bar_start_ms(
                    epic_key
                )
            else:
                try:
                    arm_ts = int(st.get("arm_ts_ms"))
                    st["last_closed_start_ms"] = int(
                        self._confirm_bar_start_ms(arm_ts)
                        - int(SECOND_ENTRY_CONFIRM_BAR_MS)
                    )
                except Exception:
                    st["last_closed_start_ms"] = (
                        self._latest_closed_confirm_bar_start_ms(epic_key)
                    )
            last_seen = st.get("last_closed_start_ms")
        new_bars = self._closed_confirm_bars_since(epic_key, last_seen)
        if new_bars:
            try:
                st["last_closed_start_ms"] = int(new_bars[-1].get("start_ms"))
            except Exception:
                pass

        was_hit = bool(st.get("was_hit"))
        new_hit = bool(hit) and (not was_hit)

        if phase == "wait_hit" and new_hit:
            st["phase"] = "wait_correction"
            st["arm_ts_ms"] = int(ts_ms)
            st["arm_price"] = float(px)
            st["last_closed_start_ms"] = int(
                self._confirm_bar_start_ms(int(ts_ms))
                - int(SECOND_ENTRY_CONFIRM_BAR_MS)
            )
            st["correction_bars"] = 0
            st["corr_low"] = None
            st["corr_high"] = None
            phase = "wait_correction"
            # Only use bars that close after the touch-arm event.
            new_bars = []

        for bar in new_bars:
            b_dir = _dir_sign_from_ohlc(bar.get("open"), bar.get("close"))
            bh = _safe_float(bar.get("high"))
            bl = _safe_float(bar.get("low"))
            bclose = _safe_float(bar.get("close"))
            if bclose is None:
                continue
            phase = str(st.get("phase") or "wait_hit")
            if phase not in {"wait_correction", "wait_break"}:
                continue
            if b_dir == (-side_sign):
                st["phase"] = "wait_break"
                try:
                    st["correction_bars"] = int(st.get("correction_bars") or 0) + 1
                except Exception:
                    st["correction_bars"] = 1
                if bh is not None:
                    old_h = _safe_float(st.get("corr_high"))
                    st["corr_high"] = bh if old_h is None else max(old_h, bh)
                if bl is not None:
                    old_l = _safe_float(st.get("corr_low"))
                    st["corr_low"] = bl if old_l is None else min(old_l, bl)
                continue

            if b_dir != side_sign:
                continue

            corr_n = int(st.get("correction_bars") or 0)
            if corr_n < int(SECOND_ENTRY_MIN_CORRECTION_BARS):
                continue

            corr_high = _safe_float(st.get("corr_high"))
            corr_low = _safe_float(st.get("corr_low"))
            if side_sign > 0:
                break_level = corr_high
                broke = (
                    break_level is not None
                    and math.isfinite(float(bclose))
                    and float(bclose) > float(break_level)
                )
                invalidation = corr_low
                stop_ok = (
                    invalidation is not None
                    and math.isfinite(float(stop_val))
                    and float(stop_val) <= float(invalidation)
                )
            else:
                break_level = corr_low
                broke = (
                    break_level is not None
                    and math.isfinite(float(bclose))
                    and float(bclose) < float(break_level)
                )
                invalidation = corr_high
                stop_ok = (
                    invalidation is not None
                    and math.isfinite(float(stop_val))
                    and float(stop_val) >= float(invalidation)
                )

            if not broke:
                continue

            ctx = {
                "phase": "ready",
                "break_level": break_level,
                "break_close": bclose,
                "correction_bars": corr_n,
                "corr_high": corr_high,
                "corr_low": corr_low,
                "invalidation": invalidation,
            }
            if not stop_ok:
                st["phase"] = "wait_hit"
                st["arm_ts_ms"] = None
                st["arm_price"] = None
                st["correction_bars"] = 0
                st["corr_low"] = None
                st["corr_high"] = None
                st["was_hit"] = bool(hit)
                self._set_touch_state(sid, st)
                return "reject_stop_inside_correction", ctx

            st["phase"] = "wait_hit"
            st["arm_ts_ms"] = None
            st["arm_price"] = None
            st["correction_bars"] = 0
            st["corr_low"] = None
            st["corr_high"] = None
            st["was_hit"] = bool(hit)
            self._set_touch_state(sid, st)
            return "ready", ctx

        st["was_hit"] = bool(hit)
        self._set_touch_state(sid, st)

        phase = str(st.get("phase") or "wait_hit")
        if phase == "wait_correction":
            return "wait_correction", {
                "phase": phase,
                "arm_price": _safe_float(st.get("arm_price")),
                "arm_ts_ms": st.get("arm_ts_ms"),
            }
        if phase == "wait_break":
            return "wait_break", {
                "phase": phase,
                "correction_bars": int(st.get("correction_bars") or 0),
                "corr_high": _safe_float(st.get("corr_high")),
                "corr_low": _safe_float(st.get("corr_low")),
            }
        return "wait_hit", {"phase": phase}

    def _get_vse_runner(self):
        if self._vse_runner is None:
            registry = get_registry(debug=self.debug)
            runner = registry.get("Volume Second Entry")
            if runner is None:
                return None
            try:
                runner = runner()
            except TypeError:
                pass
            self._vse_runner = runner
        return self._vse_runner

    def _get_daily_df(self, epic: str) -> pd.DataFrame:
        epic_key = _canonical_epic(epic)
        daily_signatures = getattr(self, "_daily_cache_signature", None)
        if not isinstance(daily_signatures, dict):
            daily_signatures = {}
            self._daily_cache_signature = daily_signatures
        reference_last_at = getattr(self, "_reference_last_at", None)
        if not isinstance(reference_last_at, dict):
            reference_last_at = {}
            self._reference_last_at = reference_last_at
        live_reference_cache = getattr(self, "_live_reference_cache", None)
        if not isinstance(live_reference_cache, dict):
            live_reference_cache = {}
            self._live_reference_cache = live_reference_cache
        disabled_fast_gates = getattr(self, "_fast_gate_disabled_ids", None)
        if not isinstance(disabled_fast_gates, set):
            disabled_fast_gates = set()
            self._fast_gate_disabled_ids = disabled_fast_gates
        cache_path = os.path.join(
            str(self.base_dir),
            "data",
            "candles",
            f"{instrument_code(epic_key)}_DAY.csv",
        )
        try:
            stat = os.stat(data_file(cache_path, ".csv"))
            signature = (int(stat.st_mtime_ns), int(stat.st_size))
        except Exception:
            signature = (0, 0)
        if daily_signatures.get(epic_key) != signature:
            self._daily_cache.pop(epic_key, None)
            daily_signatures[epic_key] = signature
            with self._signals_lock:
                affected_ids = [
                    str(item.get("signal_id") or "")
                    for item in self._signals_by_epic.get(epic_key, [])
                ]
            for affected_id in affected_ids:
                reference_last_at.pop(affected_id, None)
                live_reference_cache.pop(affected_id, None)
                disabled_fast_gates.discard(affected_id)
        df = self._daily_cache.get(epic_key)
        if df is None or df.empty:
            df = _load_candles_cache(epic_key, resolution="DAY")
            self._daily_cache[epic_key] = df
        try:
            return df.copy()
        except Exception:
            return pd.DataFrame()

    def _seed_today_bar_from_daily(
        self, epic: str, today: datetime.date
    ) -> Optional[Dict[str, Any]]:
        try:
            df_day = _load_candles_cache(_canonical_epic(epic), resolution="DAY")
        except Exception:
            df_day = pd.DataFrame()
        if (
            df_day is None
            or df_day.empty
            or not isinstance(df_day.index, pd.DatetimeIndex)
        ):
            return None
        try:
            mask = pd.DatetimeIndex(df_day.index).date == today
            today_df = df_day.loc[mask]
        except Exception:
            today_df = df_day.iloc[0:0]
        if today_df.empty:
            return None
        try:
            o = float(today_df["open"].iloc[0])
            h = float(today_df["high"].max())
            l = float(today_df["low"].min())
            c = float(today_df["close"].iloc[-1])
            v = float(today_df["volume"].sum())
        except Exception:
            return None
        return {
            "date": today,
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "volume": v,
            "volume_known": True,
        }

    def _get_today_bar(
        self, epic: str, mid: float, *, persist: bool = True
    ) -> Dict[str, Any]:
        lock = getattr(self, "_market_state_lock", None)
        if lock is None:
            epic_key = _canonical_epic(epic)
            previous = self._today_bar.get(epic_key)
            previous_copy = dict(previous) if isinstance(previous, dict) else None
            result = dict(self._get_today_bar_unlocked(epic, mid))
            if not persist:
                if previous_copy is None:
                    self._today_bar.pop(epic_key, None)
                else:
                    self._today_bar[epic_key] = previous_copy
            return result
        with lock:
            epic_key = _canonical_epic(epic)
            previous = self._today_bar.get(epic_key)
            previous_copy = dict(previous) if isinstance(previous, dict) else None
            result = dict(self._get_today_bar_unlocked(epic, mid))
            if not persist:
                if previous_copy is None:
                    self._today_bar.pop(epic_key, None)
                else:
                    self._today_bar[epic_key] = previous_copy
            return result

    def _get_today_bar_unlocked(self, epic: str, mid: float) -> Dict[str, Any]:
        epic_key = _canonical_epic(epic)
        today = datetime.utcnow().date()
        now_ts = time.time()
        bar = self._today_bar.get(epic_key)
        if isinstance(bar, dict) and bar.get("date") != today:
            bar = None
        if bar is None:
            bar = self._seed_today_bar_from_daily(epic_key, today)
            if self.debug:
                if bar is not None:
                    self._log_info(
                        f"[stream] seed {epic_key} today bar: daily cache",
                        key=f"seed_today_bar|{epic_key}|daily",
                        require_debug=True,
                    )
                else:
                    self._log_info(
                        f"[stream] seed {epic_key} today bar: quote-only",
                        key=f"seed_today_bar|{epic_key}|quote_only",
                        require_debug=True,
                    )
            self._last_daily_refresh_at[epic_key] = now_ts
        else:
            last_refresh = float(self._last_daily_refresh_at.get(epic_key, 0.0) or 0.0)
            if now_ts - last_refresh >= 3600.0:
                self._last_daily_refresh_at[epic_key] = now_ts
                daily_bar = self._seed_today_bar_from_daily(epic_key, today)
                if isinstance(daily_bar, dict):
                    prev_known = bool(bar.get("volume_known"))
                    prev_vol = bar.get("volume")
                    bar["volume"] = daily_bar.get("volume", prev_vol)
                    bar["volume_known"] = True
                    if not prev_known:
                        daily_open = _safe_float(daily_bar.get("open"))
                        if daily_open is not None:
                            bar["open"] = daily_open
                        daily_high = _safe_float(daily_bar.get("high"))
                        daily_low = _safe_float(daily_bar.get("low"))
                        cur_high = _safe_float(bar.get("high"))
                        cur_low = _safe_float(bar.get("low"))
                        if daily_high is not None and cur_high is not None:
                            bar["high"] = max(cur_high, daily_high)
                        elif daily_high is not None:
                            bar["high"] = daily_high
                        if daily_low is not None and cur_low is not None:
                            bar["low"] = min(cur_low, daily_low)
                        elif daily_low is not None:
                            bar["low"] = daily_low
                    if self.debug:
                        if not prev_known:
                            self._log_info(
                                f"[stream] refresh {epic_key} today volume: daily cache (upgrade)",
                                key=f"refresh_today_volume|{epic_key}|upgrade",
                                require_debug=True,
                            )
                        elif prev_vol != bar.get("volume"):
                            self._log_info(
                                f"[stream] refresh {epic_key} today volume: daily cache",
                                key=f"refresh_today_volume|{epic_key}",
                                require_debug=True,
                            )
        if bar is None:
            bar = {
                "date": today,
                "open": mid,
                "high": mid,
                "low": mid,
                "close": mid,
                "volume": float("nan"),
                "volume_known": False,
            }
        try:
            px = float(mid)
            if not math.isfinite(px):
                return bar
        except Exception:
            return bar
        try:
            o = float(bar.get("open", px))
        except Exception:
            o = px
        try:
            h = float(bar.get("high", px))
        except Exception:
            h = px
        try:
            l = float(bar.get("low", px))
        except Exception:
            l = px
        bar["open"] = o if math.isfinite(o) else px
        bar["high"] = max(h, px)
        bar["low"] = min(l, px)
        bar["close"] = px
        self._today_bar[epic_key] = bar
        return bar

    def _apply_today_bar(self, df: pd.DataFrame, bar: Dict[str, Any]) -> pd.DataFrame:
        try:
            ts = pd.Timestamp(datetime.combine(bar["date"], datetime.min.time()))
        except Exception:
            return df
        try:
            if isinstance(df.index, pd.DatetimeIndex) and df.index.tz is not None:
                ts = ts.tz_localize(df.index.tz)
        except Exception:
            pass
        row = {
            "open": bar.get("open"),
            "high": bar.get("high"),
            "low": bar.get("low"),
            "close": bar.get("close"),
            "volume": bar.get("volume", 0.0),
        }
        if df is None or df.empty:
            try:
                df = pd.DataFrame([row], index=[ts])
            except Exception:
                return df
        else:
            try:
                if ts in df.index:
                    for k, v in row.items():
                        df.at[ts, k] = v
                else:
                    df = pd.concat([df, pd.DataFrame([row], index=[ts])])
            except Exception:
                pass
        try:
            df = df.sort_index()
        except Exception:
            pass
        return df

    def _htf_trend_ok(
        self,
        *,
        epic_key: str,
        side: str,
        mid: float,
        htf_filter_mode: Any = "wma200",
        htf_trend_wma_period: Any = None,
        skip_weekends: bool = False,
        update_market_state: bool = True,
    ) -> Tuple[bool, Dict[str, Any]]:
        """
        Higher-timeframe filter using the resolved HTF mode.
        Missing data => pass-through.
        """
        info: Dict[str, Any] = {}
        try:
            px = float(mid)
            if not math.isfinite(px) or px <= MIN_PRICE:
                return True, info
        except Exception:
            return True, info

        df_daily = self._get_daily_df(epic_key)
        if df_daily is None or df_daily.empty or "close" not in df_daily.columns:
            return True, info
        df_daily = _apply_weekend_filter(df_daily, bool(skip_weekends))
        if df_daily is None or df_daily.empty or "close" not in df_daily.columns:
            return True, info
        bar = self._get_today_bar(epic_key, px, persist=update_market_state)
        df_use = self._apply_today_bar(df_daily, bar)
        if df_use is None or df_use.empty or "close" not in df_use.columns:
            return True, info
        _regime_ok, _regime_info, ok, htf_info = evaluate_vse_filter_prechecks(
            df_use,
            side,
            normalize_vse_policy_params(
                {
                    "htf_filter_mode": htf_filter_mode,
                    "htf_trend_wma_period": htf_trend_wma_period,
                }
            ),
            asof_ts=df_use.index[-1],
            htf_allow_when_unknown=True,
        )
        try:
            if isinstance(htf_info, dict):
                info.update(htf_info)
        except Exception:
            pass
        return bool(ok), info

    def _regime_filter_ok(
        self,
        *,
        epic_key: str,
        side: str,
        mid: float,
        mode: Any = "er",
        regime_er_window: int = 7,
        regime_er_min: float = 0.25,
        adx_period: int = 14,
        min_adx: float = 10.0,
        wma_period: int = 60,
        wma_slope_lookback: int = 3,
        min_wma_slope_bps_per_bar: float = 2.5,
        allow_unknown: bool = False,
        stoch_side_mode: Any = "w7",
        stoch_side_upper: float = 80.0,
        stoch_side_lower: float = 20.0,
        stoch_side_direction_mode: Any = "previous",
        stoch_side_calc_style: Any = "current",
        skip_weekends: bool = False,
        update_market_state: bool = True,
    ) -> Tuple[bool, Dict[str, Any]]:
        info: Dict[str, Any] = {}
        try:
            px = float(mid)
            if not math.isfinite(px) or px <= MIN_PRICE:
                return True, info
        except Exception:
            return True, info

        df_daily = self._get_daily_df(epic_key)
        if df_daily is None or df_daily.empty or "close" not in df_daily.columns:
            return True, info
        df_daily = _apply_weekend_filter(df_daily, bool(skip_weekends))
        if df_daily is None or df_daily.empty or "close" not in df_daily.columns:
            return True, info
        bar = self._get_today_bar(epic_key, px, persist=update_market_state)
        df_use = self._apply_today_bar(df_daily, bar)
        if df_use is None or df_use.empty or "close" not in df_use.columns:
            return True, info
        ok, regime_info, _htf_ok, _htf_info = evaluate_vse_filter_prechecks(
            df_use,
            side,
            normalize_vse_policy_params(
                {
                    "regime_filter_mode": mode,
                    "regime_er_window": regime_er_window,
                    "regime_er_min": regime_er_min,
                    "adx_period": adx_period,
                    "min_adx": min_adx,
                    "wma_period": wma_period,
                    "wma_slope_lookback": wma_slope_lookback,
                    "min_wma_slope_bps_per_bar": min_wma_slope_bps_per_bar,
                    "stoch_side_allow_unknown": allow_unknown,
                    "stoch_side_mode": stoch_side_mode,
                    "stoch_side_upper": stoch_side_upper,
                    "stoch_side_lower": stoch_side_lower,
                    "stoch_side_direction_mode": stoch_side_direction_mode,
                    "stoch_side_calc_style": stoch_side_calc_style,
                }
            ),
            asof_ts=df_use.index[-1],
            htf_allow_when_unknown=True,
        )
        try:
            if isinstance(regime_info, dict):
                info.update(regime_info)
        except Exception:
            pass
        return bool(ok), info

    def _recompute_live_signal(
        self,
        sig: Dict[str, Any],
        bid: Optional[float],
        ofr: Optional[float],
        *,
        use_fast_gate: bool = False,
        update_market_state: bool = True,
    ) -> Optional[Dict[str, Any]]:
        src = sig.get("signal") if isinstance(sig, dict) else None
        if not isinstance(src, dict):
            src = sig if isinstance(sig, dict) else None
        if not isinstance(src, dict):
            return None
        sid = str(sig.get("signal_id") or _signal_id_for(src))
        inst = src.get("instrument") or {}
        epic = sig.get("epic") or inst.get("epic") or src.get("epic")
        if not epic:
            return None
        epic_key = _canonical_epic(epic)
        side_expected = str(sig.get("side") or src.get("side") or "").strip().lower()
        fixed_side = side_expected in ("long", "short")
        if bid is None and ofr is None:
            return None
        mid = None
        try:
            if bid is not None and ofr is not None:
                mid = (float(bid) + float(ofr)) / 2.0
            elif bid is not None:
                mid = float(bid)
            elif ofr is not None:
                mid = float(ofr)
        except Exception:
            mid = None
        if mid is None or not math.isfinite(mid):
            return None

        # New causal setup format: D's complete strategy result is immutable.
        # D+1 ticks and hourly bars may only advance its execution sequence;
        # they must never recalculate side, trigger, ATR, or stop.
        if _as_bool(src.get("frozen_daily_signal"), default=False):
            side = str(src.get("side") or side_expected or "").strip().lower()
            entry_trigger = _safe_float(src.get("entry_trigger") or src.get("entry"))
            stop_val = _safe_float(src.get("stop"))
            if (
                side not in {"long", "short"}
                or entry_trigger is None
                or stop_val is None
            ):
                return None
            signal_date = (
                src.get("signal_date")
                or src.get("date")
                or datetime.utcnow().date().isoformat()
            )
            watch_id = str(
                src.get("watch_id") or sig.get("signal_id") or _signal_id_for(src)
            )
            live = dict(src)
            live.update(
                {
                    "signal_id": watch_id,
                    "watch_id": watch_id,
                    "live_signal_id": f"{epic_key}:{side}:{signal_date}",
                    "execution_mode": "vse_live_watchlist",
                    "epic": epic_key,
                    "side": side,
                    "entry_trigger": float(entry_trigger),
                    "entry": float(entry_trigger),
                    "stop": float(stop_val),
                    "frozen_daily_signal": True,
                }
            )
            stream_health = getattr(self, "_health", None)
            if stream_health is not None:
                stream_health.update(
                    evaluator_mode="frozen_daily_signal",
                    evaluator_last_signal_id=sid,
                    parity_status="frozen",
                )
            return live

        df_daily = self._get_daily_df(epic_key)
        if df_daily is None or df_daily.empty:
            return None

        overrides = _strategy_param_overrides(
            "Volume Second Entry", epic=epic_key, symbol=inst.get("symbol")
        )
        try:
            overrides = dict(overrides or {})
        except Exception:
            overrides = {}

        bar = self._get_today_bar(epic_key, mid, persist=update_market_state)
        try:
            vol_mode = (
                (overrides.get("entry_volume_filter_mode") or "none").strip().lower()
            )
        except Exception:
            vol_mode = "none"
        if vol_mode != "none":
            try:
                if not bool(bar.get("volume_known", False)):
                    self._emit_telemetry(
                        event="recompute_reject",
                        reason="volume_unknown_filtered",
                        sig={
                            "signal_id": sid,
                            "epic": epic_key,
                            "side": side_expected if fixed_side else None,
                        },
                        epic=epic_key,
                        side=side_expected if fixed_side else None,
                        values={
                            "entry_volume_filter_mode": vol_mode,
                            "volume_known": False,
                        },
                        throttle_key=f"{sid}|volume_unknown_filtered",
                        throttle_sec=60.0,
                    )
                    return None
            except Exception:
                return None
        df_use = self._apply_today_bar(df_daily, bar)
        if df_use is None or df_use.empty:
            return None

        overrides.pop("gslo_min_stop_pct", None)
        overrides["entry_on_touch"] = True
        overrides["record_entry_trigger"] = True
        overrides["collect_equity_metrics"] = False
        overrides.setdefault("epic", epic_key)
        if inst.get("symbol"):
            overrides.setdefault("symbol", inst.get("symbol"))
        if "skip_weekends" not in overrides:
            try:
                overrides["skip_weekends"] = not _is_crypto_epic(epic_key)
            except Exception:
                overrides["skip_weekends"] = False

        min_hist = _required_history_for_strategy("Volume Second Entry")
        try:
            wma_p = int(overrides.get("wma_period"))
        except Exception:
            wma_p = None
        if wma_p and wma_p > 0:
            min_hist = max(min_hist, int(wma_p) + 60)
        if len(df_use) < min_hist:
            return None
        window = max(60, min_hist)
        fwd_df = df_use.iloc[-window:].copy()
        runner = self._get_vse_runner()
        if runner is None:
            return None
        reference_last_at = getattr(self, "_reference_last_at", None)
        if not isinstance(reference_last_at, dict):
            reference_last_at = {}
            self._reference_last_at = reference_last_at
        disabled_fast_gates = getattr(self, "_fast_gate_disabled_ids", None)
        if not isinstance(disabled_fast_gates, set):
            disabled_fast_gates = set()
            self._fast_gate_disabled_ids = disabled_fast_gates
        live_reference_cache = getattr(self, "_live_reference_cache", None)
        if not isinstance(live_reference_cache, dict):
            live_reference_cache = {}
            self._live_reference_cache = live_reference_cache
        stream_health = getattr(self, "_health", None)
        gate_result: Optional[Dict[str, Any]] = None
        reference_due = False
        gate_started = time.monotonic()
        if use_fast_gate and sid not in disabled_fast_gates:
            try:
                gate_result = live_entry_candidate(fwd_df, **overrides)
            except Exception as exc:
                gate_result = None
                if stream_health is not None:
                    stream_health.update(
                        force=True,
                        parity_status="fast_gate_error_reference_fallback",
                        parity_signal_id=sid,
                        parity_error=str(exc),
                    )
            last_reference = float(reference_last_at.get(sid, 0.0) or 0.0)
            reference_due = (
                time.monotonic() - last_reference
            ) >= FULL_REFERENCE_INTERVAL_SEC
            if (
                isinstance(gate_result, dict)
                and not bool(gate_result.get("candidate"))
                and not reference_due
            ):
                if stream_health is not None:
                    stream_health.update(
                        evaluator_mode="fast_no_candidate",
                        evaluator_last_signal_id=sid,
                        evaluator_last_seconds=round(
                            time.monotonic() - gate_started, 4
                        ),
                    )
                return None

            cached_reference = live_reference_cache.get(sid)
            gate_side = (
                str(gate_result.get("side") or "").strip().lower()
                if isinstance(gate_result, dict)
                else ""
            )
            if isinstance(cached_reference, dict):
                cache_age = time.monotonic() - float(
                    cached_reference.get("at_monotonic", 0.0) or 0.0
                )
                cached_gate_side = (
                    str(cached_reference.get("gate_side") or "").strip().lower()
                )
                if (
                    cache_age < LIVE_REFERENCE_REFRESH_SEC
                    and gate_side in {"long", "short"}
                    and gate_side == cached_gate_side
                ):
                    cached_live = cached_reference.get("live")
                    if stream_health is not None:
                        stream_health.update(
                            evaluator_mode="incremental_cached_reference",
                            evaluator_last_signal_id=sid,
                            evaluator_last_seconds=round(
                                time.monotonic() - gate_started, 4
                            ),
                            reference_cache_age_seconds=round(cache_age, 4),
                        )
                    if not isinstance(cached_live, dict):
                        return None
                    live = dict(cached_live)
                    fast_trigger = _safe_float(gate_result.get("entry_trigger"))
                    if fast_trigger is not None:
                        live["entry_trigger"] = fast_trigger
                        live["entry"] = fast_trigger
                    return live

        reference_started = time.monotonic()
        stats = runner(
            fwd_df, 10000.0, name="Volume Second Entry", debug=False, **overrides
        )
        if not isinstance(stats, dict):
            return None
        reference_last_at[sid] = time.monotonic()
        full_has_signal = bool(stats.get("signal_on_last_bar"))
        gate_side = (
            str(gate_result.get("side") or "").strip().lower()
            if isinstance(gate_result, dict)
            else ""
        )

        def _cache_live_reference(value: Optional[Dict[str, Any]]) -> None:
            if not use_fast_gate or gate_side not in {"long", "short"}:
                return
            live_reference_cache[sid] = {
                "at_monotonic": time.monotonic(),
                "gate_side": gate_side,
                "live": dict(value) if isinstance(value, dict) else None,
            }

        parity_mismatch = ""
        if use_fast_gate and isinstance(gate_result, dict) and full_has_signal:
            reference_side = str(stats.get("side") or "").strip().lower()
            if not bool(gate_result.get("candidate")):
                parity_mismatch = "fast_gate_false_negative"
            elif gate_side != reference_side:
                parity_mismatch = "fast_gate_side_mismatch"
            else:
                gate_trigger = _safe_float(gate_result.get("entry_trigger"))
                reference_trigger = _safe_float(stats.get("entry_trigger"))
                if gate_trigger is not None and reference_trigger is not None:
                    denom = max(abs(gate_trigger), abs(reference_trigger), MIN_PRICE)
                    trigger_deviation_bps = (
                        abs(gate_trigger - reference_trigger) / denom
                    ) * 10_000.0
                    if trigger_deviation_bps > float(ENTRY_TOL_BPS):
                        parity_mismatch = "fast_gate_trigger_mismatch"

        if parity_mismatch:
            # The full implementation is authoritative. Disable the optimization
            # for this signal, but fail closed for this one uncertain evaluation.
            disabled_fast_gates.add(sid)
            live_reference_cache.pop(sid, None)
            self._emit_telemetry(
                event="live_parity_mismatch",
                reason=parity_mismatch,
                sig=sig,
                epic=epic_key,
                side=side_expected if fixed_side else None,
                values={
                    "gate": gate_result,
                    "reference_side": stats.get("side"),
                    "reference_trigger": stats.get("entry_trigger"),
                },
                throttle_key="",
                throttle_sec=0.0,
            )
            if stream_health is not None:
                stream_health.update(
                    force=True,
                    parity_status="mismatch_fast_gate_disabled",
                    parity_signal_id=sid,
                    parity_checked_at_utc=_utc_now_iso(),
                )
            return None
        if stream_health is not None:
            stream_health.update(
                evaluator_mode=(
                    "full_fallback"
                    if sid in disabled_fast_gates
                    else "fast_plus_reference"
                ),
                evaluator_last_signal_id=sid,
                evaluator_last_seconds=round(time.monotonic() - gate_started, 4),
                reference_last_seconds=round(time.monotonic() - reference_started, 4),
                parity_status="ok",
                parity_checked_at_utc=_utc_now_iso(),
            )
        if not bool(stats.get("signal_on_last_bar")):
            _cache_live_reference(None)
            return None
        side = (stats.get("side") or "").strip().lower()
        if side not in ("long", "short"):
            _cache_live_reference(None)
            return None
        if fixed_side and side != side_expected:
            _cache_live_reference(None)
            return None

        entry_ts = _coerce_ts(stats.get("entry_time"))
        if _as_bool(overrides.get("signal_block_prev_bar_opposite"), default=True):
            df_chk = _apply_weekend_filter(
                fwd_df, bool(overrides.get("skip_weekends", False))
            )
            if not _prev_bar_opposite_color(df_chk, entry_ts):
                _cache_live_reference(None)
                return None

        entry_trigger = _safe_float(stats.get("entry_trigger") or stats.get("entry"))
        stop_val = _safe_float(stats.get("stop"))
        if entry_trigger is None or stop_val is None:
            _cache_live_reference(None)
            return None

        if self.debug:
            try:
                last = self._last_debug_vals.get(epic_key)
                entry_fmt = _fmt_px(entry_trigger)
                stop_fmt = _fmt_px(stop_val)
                cur = (side, entry_fmt, stop_fmt)
                if last != cur:
                    self._debug_write(
                        f"[stream] recompute {epic_key} {side} entry={entry_fmt} stop={stop_fmt}",
                        throttle_key=f"{sid}|recompute|{side}|{entry_fmt}|{stop_fmt}",
                        throttle_sec=120.0,
                    )
                    self._last_debug_vals[epic_key] = cur
            except Exception:
                pass

        live = dict(src)
        signal_date = (
            src.get("valid_date")
            or src.get("signal_date")
            or src.get("date")
            or datetime.utcnow().date().isoformat()
        )
        watch_id = str(
            src.get("watch_id") or sig.get("signal_id") or _signal_id_for(src)
        )
        live_signal_id = f"{epic_key}:{side}:{signal_date}"
        live.update(
            {
                "signal_id": watch_id,
                "watch_id": watch_id,
                "live_signal_id": live_signal_id,
                "execution_mode": "vse_live_watchlist",
                "epic": epic_key,
                "side": side,
                "entry_trigger": entry_trigger,
                "entry": entry_trigger,
                "stop": stop_val,
                "raw": stats,
            }
        )
        _cache_live_reference(live)
        return live

    def _refresh_signals(self) -> None:
        payload = {}
        try:
            setup_stat = os.stat(self.setup_path)
            setup_signature = (int(setup_stat.st_mtime_ns), int(setup_stat.st_size))
        except Exception:
            setup_signature = (0, 0)
        setup_changed = setup_signature != getattr(self, "_setup_signature", None)
        self._setup_signature = setup_signature
        if os.path.exists(self.setup_path):
            try:
                with open(self.setup_path, "r", encoding="utf-8") as f:
                    payload = json.load(f) or {}
            except Exception:
                payload = {}
        today = datetime.utcnow().date().isoformat()
        now = datetime.utcnow().replace(tzinfo=timezone.utc)

        items: List[Dict[str, Any]] = []
        cands = payload.get("candidates") if isinstance(payload, dict) else None
        if isinstance(cands, list):
            items.extend([c for c in cands if isinstance(c, dict)])
        best = payload.get("best") if isinstance(payload, dict) else None
        if isinstance(best, dict):
            items.append(best)

        by_id: Dict[str, Dict[str, Any]] = {}
        for sig in items:
            if not sig.get("next_day_touch"):
                continue
            if not _as_bool(sig.get("frozen_daily_signal"), default=False):
                # Legacy side-neutral watches depended on a changing D+1 daily
                # candle and are deliberately not executable in the causal mode.
                continue
            inst = sig.get("instrument") or {}
            epic = inst.get("epic") or sig.get("epic")
            if not epic:
                continue
            epic_key = _canonical_epic(epic)
            if self.epic_filter and epic_key not in self.epic_filter:
                continue
            if sig.get("consumed_at_utc") or sig.get("execution_status"):
                continue
            valid_date = sig.get("valid_date")
            if not isinstance(valid_date, str) or not valid_date:
                continue
            if valid_date != today:
                continue
            frozen_side = str(sig.get("side") or "").strip().lower()
            frozen_trigger = _safe_float(sig.get("entry_trigger") or sig.get("entry"))
            frozen_stop = _safe_float(sig.get("stop"))
            if (
                frozen_side not in {"long", "short"}
                or frozen_trigger is None
                or frozen_stop is None
            ):
                continue
            vf = sig.get("valid_from_utc")
            vt = sig.get("valid_to_utc")
            try:
                if isinstance(vf, str) and vf:
                    if now < datetime.fromisoformat(vf.replace("Z", "+00:00")):
                        continue
                if isinstance(vt, str) and vt:
                    if now > datetime.fromisoformat(vt.replace("Z", "+00:00")):
                        continue
            except Exception:
                pass
            sid = _signal_id_for(sig)
            if sid in by_id:
                continue
            by_id[sid] = {
                "signal_id": sid,
                "epic": epic_key,
                "side": frozen_side,
                "signal": sig,
            }

        by_epic: Dict[str, List[Dict[str, Any]]] = {}
        for s in by_id.values():
            by_epic.setdefault(s["epic"], []).append(s)

        with self._signals_lock:
            self._signals_by_epic = by_epic
            self._signals_by_id = by_id
        retry_after = {}
        for sid, item in by_id.items():
            try:
                retry = item["signal"].get("execution_retry") or {}
                retry_after[sid] = datetime.fromisoformat(
                    retry["not_before_utc"].replace("Z", "+00:00")
                ).timestamp()
            except (KeyError, TypeError, ValueError, AttributeError):
                pass
        with getattr(self, "_inflight_lock", self._signals_lock):
            self._execution_retry_after = retry_after
        if setup_changed:
            reference_last_at = getattr(self, "_reference_last_at", None)
            if isinstance(reference_last_at, dict):
                reference_last_at.clear()
            live_reference_cache = getattr(self, "_live_reference_cache", None)
            if isinstance(live_reference_cache, dict):
                live_reference_cache.clear()
            disabled_fast_gates = getattr(self, "_fast_gate_disabled_ids", None)
            if isinstance(disabled_fast_gates, set):
                disabled_fast_gates.clear()
        self._prune_signal_health(set(by_id.keys()))
        self._prune_touch_state(set(by_id.keys()))
        self._hydrate_confirm_bars(set(by_epic.keys()), fetch_latest=False)
        if self.debug:
            total = sum(len(v) for v in by_epic.values())
            summary = (int(total), int(len(by_epic)))
            if summary != self._last_active_summary:
                self._log_info(
                    f"[stream] active signals: {summary[0]} epics: {summary[1]}",
                    key="active_signals_summary",
                    require_debug=True,
                )
                self._last_active_summary = summary

    def _trigger_entry(
        self, sig: Dict[str, Any], px: float, ts_val: Optional[int]
    ) -> None:
        sid = sig.get("signal_id") or ""
        if not sid:
            return
        with self._inflight_lock:
            if time.time() < getattr(self, "_execution_retry_after", {}).get(sid, 0.0):
                return
            if sid in self._inflight_ids:
                return
            self._inflight_ids.add(sid)
        if not self._action_worker.submit(sid, self._handle_entry_action, sig, px):
            with self._inflight_lock:
                self._inflight_ids.discard(sid)

    def _handle_entry_action(self, sig: Dict[str, Any], px: float) -> None:
        sid = sig.get("signal_id") or ""
        try:
            self._attempt_entry(sig, px)
        finally:
            with self._inflight_lock:
                self._inflight_ids.discard(sid)

    def _attempt_entry(self, sig: Dict[str, Any], px: float) -> None:
        sid = sig.get("signal_id") or ""
        epic = sig.get("epic")
        side = sig.get("side")
        if not sid or not epic or not side:
            return

        start_ts = datetime.utcnow().replace(tzinfo=timezone.utc)
        lockf = None
        try:
            lockf = open(self.lock_path, "a+", encoding="utf-8")
            try:
                import fcntl

                fcntl.flock(lockf, fcntl.LOCK_EX)
            except Exception:
                pass

            # Re-load signal to confirm it is still active
            signal = self._reload_signal(sid)
            if not signal:
                return
            # The demo may already have opened before a process crash, even if
            # the ordinary trade file/watch update did not complete.
            try:
                for job in MirrorStore(self.base_dir).jobs():
                    saved = job["context"]["best"]
                    if _signal_id_for(saved) == sid:
                        self._mark_signal(
                            sid,
                            "executed" if job["state"] == "confirmed" else "partial",
                            (
                                None
                                if job["state"] == "confirmed"
                                else f"live_mirror_{job['state']}"
                            ),
                            deal_id=job["demo_id"],
                        )
                        return
                    if job["state"] not in TERMINAL_STATES and _canonical_epic(
                        saved["instrument"]["epic"]
                    ) == _canonical_epic(epic):
                        self._defer_execution(sid, "live_mirror_unresolved")
                        return
            except (OSError, ValueError, TypeError, KeyError):
                self._defer_execution(sid, "live_mirror_journal_unavailable")
                return
            exec_signal = dict(signal)
            exec_signal.update(
                {
                    "entry": sig.get("entry"),
                    "entry_trigger": sig.get("entry_trigger"),
                    "stop": sig.get("stop"),
                    "side": sig.get("side"),
                    "raw": sig.get("raw"),
                }
            )
            try:
                if px is not None:
                    exec_signal["entry"] = float(px)
            except Exception:
                pass

            if self._open_trade_exists(epic):
                self._mark_signal(sid, "skipped", "open_trade_exists")
                return
            broker_position_exists = self._broker_has_open_epic(epic)
            if broker_position_exists is None:
                self._defer_execution(sid, "account_positions_unavailable")
                return
            if broker_position_exists:
                self._mark_signal(sid, "skipped", "broker_position_exists")
                return
            if _is_crypto_epic(epic):
                open_crypto = self._open_crypto_trade_count()
                if open_crypto >= int(MAX_CONCURRENT_CRYPTO_TRADES):
                    self._mark_signal(sid, "skipped", "crypto_cap_reached")
                    return

            quote_ok, quote_reason, current_quote = self._fresh_execution_quote(
                str(epic), str(side)
            )
            if not quote_ok or not isinstance(current_quote, dict):
                quote_values = (
                    dict(current_quote) if isinstance(current_quote, dict) else {}
                )
                quote_values["touch_price"] = _safe_float(px)
                self._emit_telemetry(
                    event="entry_precheck_reject",
                    reason=str(quote_reason or "pre_exec_no_current_quote"),
                    sig={"signal_id": sid},
                    epic=epic,
                    side=side,
                    values=quote_values,
                    throttle_key=f"{sid}|entry_precheck_reject|{quote_reason}",
                    throttle_sec=5.0,
                )
                stream_health = getattr(self, "_health", None)
                if stream_health is not None:
                    stream_health.update(
                        force=True,
                        execution_quote_status=str(
                            quote_reason or "pre_exec_no_current_quote"
                        ),
                        execution_quote_checked_at_utc=_utc_now_iso(),
                    )
                return
            bid_now = float(current_quote["bid"])
            ofr_now = float(current_quote["ofr"])
            px = float(current_quote["price"])
            exec_signal["entry"] = px
            stream_health = getattr(self, "_health", None)
            if stream_health is not None:
                stream_health.update(
                    execution_quote_status="fresh",
                    execution_quote_age_seconds=round(
                        float(current_quote.get("age_seconds") or 0.0), 4
                    ),
                    execution_quote_checked_at_utc=_utc_now_iso(),
                )

            pre_ok, pre_reason, pre_live, pre_info = self._pre_execute_revalidate(
                sid=sid,
                signal=exec_signal,
                bid=bid_now,
                ofr=ofr_now,
            )
            if not pre_ok:
                self._emit_telemetry(
                    event="entry_precheck_reject",
                    reason=str(pre_reason or "pre_exec_reject"),
                    sig={"signal_id": sid},
                    epic=epic,
                    side=side,
                    values={
                        "price": _safe_float(px),
                        **(pre_info or {}),
                    },
                    throttle_key=f"{sid}|entry_precheck_reject|{pre_reason}",
                    throttle_sec=20.0,
                )
                if self.debug:
                    self._log_info(
                        f"[stream] hold {epic} {side}: {pre_reason}",
                        key=f"entry_precheck_reject|{sid}|{pre_reason}",
                        require_debug=True,
                    )
                # Drop only clearly invalid/unstable states; dynamic holds should stay retryable.
                if str(pre_reason or "").startswith(
                    "pre_exec_unstable_recompute_"
                ) or str(pre_reason or "") in {
                    "pre_exec_invalid_side",
                    "pre_exec_invalid_stop",
                    "pre_exec_invalid_price_values",
                    "pre_exec_side_mismatch",
                    "pre_exec_stop_invalidated_before_entry",
                }:
                    self._drop_signal(
                        sid, str(pre_reason), epic=str(epic), side=str(side)
                    )
                return

            if isinstance(pre_live, dict):
                exec_signal.update(
                    {
                        "entry": pre_live.get("entry"),
                        "entry_trigger": pre_live.get("entry_trigger"),
                        "stop": pre_live.get("stop"),
                        "side": pre_live.get("side"),
                        "raw": pre_live.get("raw"),
                    }
                )
                try:
                    if px is not None:
                        exec_signal["entry"] = float(px)
                except Exception:
                    pass

            # Build a temporary setup file for execute_setup
            try:
                payload = {"best": exec_signal}
                tmp_path = os.path.join(
                    str(self.base_dir),
                    "data",
                    f"setup_of_the_day.trigger.{sid.replace(':','_')}.json",
                )
                with open(tmp_path, "w", encoding="utf-8") as tf:
                    json.dump(payload, tf, indent=2)
            except Exception as e:
                if self.debug:
                    self._log_error(
                        f"[stream] failed to write temp setup: {e}",
                        key="temp_setup_write_failed",
                    )
                self._mark_signal(sid, "failed", "temp_write_failed")
                return

            before = self._load_open_trades()
            deferred = None
            execution_command = self._execution_command()
            execution_command.pre_submit_guard = (
                lambda *context: self._pre_submit_entry_guard(
                    sid, exec_signal, *context
                )
            )
            try:
                call_command(
                    execution_command,
                    setup_path=tmp_path,
                    market=True,
                    dry_run=self.dry_run,
                    debug=self.debug,
                )
            except ExecutionDeferred as exc:
                deferred = exc.reason
            except Exception as e:
                if self.debug:
                    self._log_error(
                        f"[stream] execute_setup failed: {e}",
                        key="execute_setup_failed",
                    )
            finally:
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
            after = self._load_open_trades()

            new_rec = self._find_new_trade(after, before, epic, start_ts)
            if new_rec is not None and not self.dry_run:
                try:
                    self._append_day_setup(exec_signal, new_rec, px)
                except Exception as e:
                    if self.debug:
                        self._log_error(
                            f"[stream] day_setups append failed: {e}",
                            key="day_setups_append_failed",
                        )
                live_leg = (new_rec.get("broker_accounts") or {}).get("live") or {}
                partial = bool(live_leg) and not live_leg.get("deal_id")
                self._mark_signal(
                    sid,
                    "partial" if partial else "executed",
                    (
                        (live_leg.get("error") or "live_mirror_pending")
                        if partial
                        else None
                    ),
                    deal_id=new_rec.get("id"),
                )
                if getattr(self, "_health", None) is not None:
                    self._health.update(
                        mirror_status=live_leg.get(
                            "execution_status",
                            "confirmed" if live_leg.get("deal_id") else "not_requested",
                        ),
                        mirror_error=live_leg.get("error"),
                    )
                try:
                    self._notify_entry_subscribers(exec_signal, new_rec)
                except Exception as e:
                    if self.debug:
                        self._log_error(
                            f"[stream] entry email failed: {e}",
                            key="entry_email_failed",
                        )
            elif deferred is not None:
                if deferred.startswith("pre_exec_unstable_recompute_") or deferred in {
                    "pre_exec_invalid_side",
                    "pre_exec_invalid_stop",
                    "pre_exec_invalid_price_values",
                    "pre_exec_side_mismatch",
                    "pre_exec_stop_invalidated_before_entry",
                }:
                    self._drop_signal(sid, deferred, epic=str(epic), side=str(side))
                else:
                    self._defer_execution(sid, deferred)
            else:
                self._mark_signal(sid, "failed", "execution_failed")
        finally:
            try:
                if lockf:
                    lockf.close()
            except Exception:
                pass

    def _reload_signal(self, sid: str) -> Optional[Dict[str, Any]]:
        if not os.path.exists(self.setup_path):
            return None
        try:
            with open(self.setup_path, "r", encoding="utf-8") as f:
                payload = json.load(f) or {}
        except Exception:
            return None
        candidates = payload.get("candidates") if isinstance(payload, dict) else None
        items = []
        if isinstance(candidates, list):
            items.extend([c for c in candidates if isinstance(c, dict)])
        best = payload.get("best") if isinstance(payload, dict) else None
        if isinstance(best, dict):
            items.append(best)
        for sig in items:
            if _signal_id_for(sig) == sid:
                if sig.get("consumed_at_utc") or sig.get("execution_status"):
                    return None
                if not _execution_window_open(sig):
                    return None
                retry = sig.get("execution_retry") or {}
                try:
                    retry_at = datetime.fromisoformat(
                        retry["not_before_utc"].replace("Z", "+00:00")
                    ).timestamp()
                    if time.time() < retry_at:
                        return None
                except (KeyError, TypeError, ValueError, AttributeError):
                    pass
                return sig
        return None

    def _defer_execution(self, sid: str, reason: str) -> None:
        """Persist a cooldown without consuming a watch; no order was sent."""
        with open(self.setup_path, "r", encoding="utf-8") as source:
            payload = json.load(source)
        changed = False
        retry_at = 0.0
        metadata = {}
        for signal in [payload.get("best"), *(payload.get("candidates") or [])]:
            if not isinstance(signal, dict) or _signal_id_for(signal) != sid:
                continue
            if (
                signal.get("consumed_at_utc")
                or signal.get("execution_status")
                or not _execution_window_open(signal)
            ):
                continue
            previous = signal.get("execution_retry") or {}
            try:
                attempts = max(0, min(int(previous.get("attempts", 0)), 1000)) + 1
            except (TypeError, ValueError, AttributeError):
                attempts = 1
            delay = (
                min(
                    ACCOUNT_RETRY_MAX_SECONDS,
                    ACCOUNT_RETRY_INITIAL_SECONDS * (2 ** min(attempts - 1, 4)),
                )
                if reason.startswith("account_")
                else 2.0
            )
            retry_at = time.time() + delay
            metadata = {
                "attempts": attempts,
                "reason": reason,
                "last_attempt_at_utc": _utc_now_iso(),
                "not_before_utc": datetime.fromtimestamp(
                    retry_at, timezone.utc
                ).isoformat(),
            }
            signal["execution_retry"] = metadata
            changed = True
        if not changed:
            return
        import tempfile

        fd, temporary_path = tempfile.mkstemp(
            dir=os.path.dirname(self.setup_path), prefix=".vse-retry-"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(payload, output, indent=2, allow_nan=False)
            os.replace(temporary_path, self.setup_path)
        finally:
            if os.path.exists(temporary_path):
                os.unlink(temporary_path)
        with self._inflight_lock:
            if not hasattr(self, "_execution_retry_after"):
                self._execution_retry_after = {}
            self._execution_retry_after[sid] = retry_at
        self._emit_telemetry(
            event="execution_deferred",
            reason=reason,
            sig={"signal_id": sid},
            values=metadata,
            throttle_key="",
            throttle_sec=0.0,
        )
        if getattr(self, "_health", None) is not None:
            self._health.update(
                execution_status="deferred",
                execution_reason=reason,
                execution_retry_at_utc=metadata["not_before_utc"],
            )

    def _pre_submit_entry_guard(
        self,
        sid: str,
        signal: Dict[str, Any],
        order: Dict[str, Any],
        cash: float,
        target_risk: float,
        per_unit: float,
        entry_ref: float,
        stop_ref: float,
        min_size: float,
        size_step: float,
        min_utilization: float,
    ) -> Dict[str, float]:
        """Recheck the watch after API reads and only shrink size for a new quote."""
        if self._reload_signal(sid) is None:
            raise ExecutionDeferred("pre_exec_watch_inactive")
        epic = str(
            signal.get("epic") or (signal.get("instrument") or {}).get("epic") or ""
        )
        side = str(signal.get("side") or "").lower()
        ok, reason, quote = self._fresh_execution_quote(epic, side)
        if not ok or not isinstance(quote, dict):
            quote = self._execution_quote_for_account(
                CAPITAL_BASE, self._tokens, epic, side
            )
        ok, reason, _live, _info = self._pre_execute_revalidate(
            sid=sid,
            signal=signal,
            bid=quote["bid"],
            ofr=quote["ofr"],
        )
        if not ok:
            raise ExecutionDeferred(reason or "pre_exec_reject")
        price = float(quote["price"])
        distance = abs(float(entry_ref) - float(stop_ref))
        if distance <= 0.0 or price <= 0.0:
            raise ExecutionDeferred("pre_exec_invalid_sizing_reference")
        current_per_unit = float(per_unit) * abs(price - float(stop_ref)) / distance
        if current_per_unit <= 0.0 or not math.isfinite(current_per_unit):
            raise ExecutionDeferred("pre_exec_invalid_sizing_reference")
        original_qty = float(order["size"])
        # Preserve both the risk ceiling and the already-checked margin/notional
        # ceiling when the quote has moved during account and market API reads.
        qty = _round_down_to_step(
            min(
                original_qty,
                cash * target_risk / current_per_unit,
                original_qty * float(entry_ref) / price,
            ),
            size_step,
        )
        actual_risk = qty * current_per_unit / cash
        if (
            qty < float(min_size or size_step)
            or actual_risk + 1e-9 < target_risk * min_utilization
        ):
            raise ExecutionDeferred("pre_exec_quote_requires_resizing")
        order["size"] = qty
        # Revalidation itself can take time. Recheck immediately before POST,
        # not just before strategy/account computations.
        validate_quote(quote, side)
        if self._reload_signal(sid) is None:
            raise ExecutionDeferred("pre_exec_watch_inactive")
        return {
            "price": price,
            "per_unit_account": current_per_unit,
            "risk_pct": actual_risk,
        }

    def _pre_execute_revalidate(
        self,
        *,
        sid: str,
        signal: Dict[str, Any],
        bid: float,
        ofr: float,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]], Dict[str, Any]]:
        info: Dict[str, Any] = {}
        epic = _canonical_epic(
            (signal.get("epic") or (signal.get("instrument") or {}).get("epic") or "")
        )
        side_expected = str(signal.get("side") or "").strip().lower()
        if not epic or side_expected not in {"long", "short"}:
            return False, "pre_exec_invalid_side", None, info
        bid_val = _safe_float(bid)
        ofr_val = _safe_float(ofr)
        if (
            bid_val is None
            or ofr_val is None
            or bid_val <= MIN_PRICE
            or ofr_val <= MIN_PRICE
            or ofr_val < bid_val
        ):
            return False, "pre_exec_invalid_price_values", None, info
        px_val = ofr_val if side_expected == "long" else bid_val
        mid_val = (bid_val + ofr_val) / 2.0
        info.update({"quote_bid": bid_val, "quote_ofr": ofr_val, "quote_mid": mid_val})

        # Recompute at execution moment so dynamic gates use fresh live state.
        wrapped = {
            "signal_id": sid,
            "epic": epic,
            "side": side_expected,
            "signal": signal,
        }
        live = self._recompute_live_signal(
            wrapped,
            float(bid_val),
            float(ofr_val),
            update_market_state=False,
        )
        if not isinstance(live, dict):
            return False, "pre_exec_recompute_failed", None, info

        def _levels_match(first: Dict[str, Any], second: Dict[str, Any]) -> bool:
            if (
                str(first.get("side") or "").strip().lower()
                != str(second.get("side") or "").strip().lower()
            ):
                return False
            for key, tolerance_bps in (
                ("entry_trigger", ENTRY_TOL_BPS),
                ("stop", STOP_TOL_BPS),
            ):
                a = _safe_float(
                    first.get(key)
                    or (first.get("entry") if key == "entry_trigger" else None)
                )
                b = _safe_float(
                    second.get(key)
                    or (second.get("entry") if key == "entry_trigger" else None)
                )
                if a is None or b is None:
                    return False
                denom = max(abs(a), abs(b), MIN_PRICE)
                if (abs(a - b) / denom) * 10_000.0 > float(tolerance_bps):
                    return False
            return True

        expected_snapshot = {
            "side": side_expected,
            "entry_trigger": signal.get("entry_trigger") or signal.get("entry"),
            "stop": signal.get("stop"),
        }
        if not _levels_match(expected_snapshot, live):
            # Rebuild from the same current candle snapshot and require two full
            # reference runs to agree before allowing this order.
            self._daily_cache.pop(epic, None)
            retry_live = self._recompute_live_signal(
                wrapped,
                float(bid_val),
                float(ofr_val),
                update_market_state=False,
            )
            if not isinstance(retry_live, dict) or not _levels_match(live, retry_live):
                info["parity_status"] = "unstable_after_rebuild"
                stream_health = getattr(self, "_health", None)
                if stream_health is not None:
                    stream_health.update(
                        force=True,
                        parity_status="pre_exec_unstable_blocked",
                        parity_signal_id=sid,
                        parity_checked_at_utc=_utc_now_iso(),
                    )
                return False, "pre_exec_reference_mismatch", retry_live, info
            live = retry_live
            info["parity_status"] = "resynced_to_reference"
            stream_health = getattr(self, "_health", None)
            if stream_health is not None:
                stream_health.update(
                    force=True,
                    parity_status="pre_exec_resynced",
                    parity_signal_id=sid,
                    parity_checked_at_utc=_utc_now_iso(),
                )

        side_live = str(live.get("side") or "").strip().lower()
        if side_live not in {"long", "short"} or side_live != side_expected:
            return False, "pre_exec_side_mismatch", live, info
        entry_trigger = _safe_float(live.get("entry_trigger") or live.get("entry"))
        stop_val = _safe_float(live.get("stop"))
        if entry_trigger is None or stop_val is None:
            return False, "pre_exec_invalid_price_values", live, info
        if _as_bool(live.get("frozen_daily_signal"), default=False):
            stop_quote = bid_val if side_live == "long" else ofr_val
            if (side_live == "long" and stop_quote <= float(stop_val)) or (
                side_live == "short" and stop_quote >= float(stop_val)
            ):
                info["stop_quote"] = float(stop_quote)
                info["stop"] = float(stop_val)
                return (
                    False,
                    "pre_exec_stop_invalidated_before_entry",
                    live,
                    info,
                )

        # Refresh recompute health exactly on the levels we are about to execute.
        now_ts = time.time()
        drop_reason = self._record_valid_recompute(
            sid,
            side=side_live,
            entry_trigger=float(entry_trigger),
            stop_val=float(stop_val),
            now_ts=now_ts,
        )
        if drop_reason:
            return False, f"pre_exec_{drop_reason}", live, info
        if not self._has_consensus(sid, side=side_live, now_ts=now_ts):
            return False, "pre_exec_no_consensus", live, info

        valid_for_hit, invalid_reason, check_info = self._validate_live_signal_for_hit(
            epic_key=epic,
            side=side_live,
            px=float(px_val),
            entry_trigger=float(entry_trigger),
            stop_val=float(stop_val),
            enforce_touch_overshoot=not _as_bool(
                live.get("frozen_daily_signal"), default=False
            ),
        )
        if isinstance(check_info, dict):
            info.update(check_info)
        if not valid_for_hit:
            return False, f"pre_exec_{invalid_reason}", live, info

        if _as_bool(live.get("frozen_daily_signal"), default=False):
            # The completed hourly correction/break sequence is the entry
            # confirmation. Do not re-open D's daily filters or require price to
            # remain beyond the original touch trigger after that hourly close.
            info["frozen_daily_signal"] = True
            return True, "", live, info

        hit_now = (
            bool(float(px_val) >= float(entry_trigger))
            if side_live == "long"
            else bool(float(px_val) <= float(entry_trigger))
        )
        info["hit_now"] = bool(hit_now)
        if not hit_now:
            return False, "pre_exec_trigger_not_hit", live, info

        raw_live = live.get("raw") if isinstance(live.get("raw"), dict) else {}
        raw_live = apply_vse_filter_defaults(raw_live)
        regime_mode = raw_live.get("regime_filter_mode", "er")
        htf_mode = raw_live.get("htf_filter_mode", "wma200")
        skip_weekends_gate = _as_bool(
            raw_live.get("skip_weekends"),
            default=(not _is_crypto_epic(epic)),
        )
        regime_ok, regime_info = self._regime_filter_ok(
            epic_key=epic,
            side=side_live,
            mid=float(mid_val),
            mode=regime_mode,
            regime_er_window=raw_live.get("regime_er_window", 7),
            regime_er_min=raw_live.get("regime_er_min", 0.25),
            adx_period=raw_live.get("adx_period", 14),
            min_adx=raw_live.get("min_adx", 10.0),
            wma_period=raw_live.get("wma_period", 60),
            wma_slope_lookback=raw_live.get("wma_slope_lookback", 3),
            min_wma_slope_bps_per_bar=raw_live.get("min_wma_slope_bps_per_bar", 2.5),
            allow_unknown=bool(raw_live.get("stoch_side_allow_unknown", False)),
            stoch_side_mode=raw_live.get("stoch_side_mode", "w7"),
            stoch_side_upper=raw_live.get("stoch_side_upper", 80.0),
            stoch_side_lower=raw_live.get("stoch_side_lower", 20.0),
            stoch_side_direction_mode=raw_live.get(
                "stoch_side_direction_mode", "previous"
            ),
            stoch_side_calc_style=raw_live.get("stoch_side_calc_style", "current"),
            skip_weekends=skip_weekends_gate,
            update_market_state=False,
        )
        if isinstance(regime_info, dict):
            info.update(regime_info)
        if not regime_ok:
            return False, f"pre_exec_regime_filter_{regime_mode}", live, info
        self._emit_telemetry(
            event="pre_exec_regime_filter_pass",
            reason="pre_exec_regime_filter_pass",
            sig=live,
            epic=epic,
            side=side_live,
            values={
                "price": px_val,
                "entry_trigger": entry_trigger,
                "stop": stop_val,
                "hit_now": hit_now,
                **(regime_info or {}),
            },
            throttle_key=f"{sid}|pre_exec_regime_filter_pass|{regime_mode}",
            throttle_sec=10.0,
        )

        trend_ok, trend_info = self._htf_trend_ok(
            epic_key=epic,
            side=side_live,
            mid=float(mid_val),
            htf_filter_mode=htf_mode,
            htf_trend_wma_period=raw_live.get("htf_trend_wma_period"),
            skip_weekends=skip_weekends_gate,
            update_market_state=False,
        )
        if isinstance(trend_info, dict):
            info.update(trend_info)
        if not trend_ok:
            return False, f"pre_exec_htf_filter_{htf_mode}", live, info
        self._emit_telemetry(
            event="pre_exec_trend_filter_pass",
            reason="pre_exec_htf_filter_pass",
            sig=live,
            epic=epic,
            side=side_live,
            values={
                "price": px_val,
                "entry_trigger": entry_trigger,
                "stop": stop_val,
                "hit_now": hit_now,
                **(trend_info or {}),
            },
            throttle_key=f"{sid}|pre_exec_trend_filter_pass|{htf_mode}",
            throttle_sec=10.0,
        )

        return True, "", live, info

    def _load_open_trades(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.open_path):
            return []
        try:
            with open(self.open_path, "r", encoding="utf-8") as f:
                data = json.load(f) or []
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _open_trade_exists(self, epic: str) -> bool:
        epic_key = _canonical_epic(epic)
        for rec in self._load_open_trades():
            try:
                ep = _canonical_epic(
                    (rec.get("epic") or (rec.get("instrument") or {}).get("epic") or "")
                )
                if ep == epic_key:
                    return True
            except Exception:
                continue
        return False

    def _open_crypto_trade_count(self) -> int:
        n = 0
        for rec in self._load_open_trades():
            try:
                if not isinstance(rec, dict):
                    continue
                if bool(rec.get("dry_run")):
                    continue
                ep = rec.get("epic") or (rec.get("instrument") or {}).get("epic") or ""
                if _is_crypto_epic(ep):
                    n += 1
            except Exception:
                continue
        return n

    def _broker_has_open_epic(self, epic: str) -> Optional[bool]:
        try:
            hdrs = dict(self._tokens or {})
            hdrs.setdefault("Accept", "application/json")
            rr = requests.get(
                f"{CAPITAL_BASE}/api/v1/positions", headers=hdrs, timeout=20
            )
            if getattr(rr, "status_code", 0) in (401, 403):
                self._invalidate_tokens("broker positions authentication expired")
                self._ensure_tokens()
                return None
            if not rr.ok:
                return None
            payload = rr.json() or {}
            items = (
                payload.get("positions", payload.get("list"))
                if isinstance(payload, dict)
                else payload
            )
            if not isinstance(items, list):
                return None
            epic_key = _canonical_epic(epic)
            for pos in items:
                if not isinstance(pos, dict):
                    continue
                inst = pos.get("market") or pos.get("instrument") or pos
                ep = (inst.get("epic") if isinstance(inst, dict) else None) or pos.get(
                    "epic"
                )
                if ep and _canonical_epic(ep) == epic_key:
                    return True
        except Exception:
            return None
        return False

    def _find_new_trade(
        self,
        after: List[Dict[str, Any]],
        before: List[Dict[str, Any]],
        epic: str,
        start_ts: datetime,
    ) -> Optional[Dict[str, Any]]:
        epic_key = _canonical_epic(epic)
        before_ids = {str(r.get("id")) for r in before if isinstance(r, dict)}
        for rec in after:
            if not isinstance(rec, dict):
                continue
            try:
                ep = _canonical_epic(
                    (rec.get("epic") or (rec.get("instrument") or {}).get("epic") or "")
                )
                if ep != epic_key:
                    continue
                rid = str(rec.get("id"))
                if rid in before_ids:
                    continue
                ent = rec.get("entry_time_utc")
                if isinstance(ent, str) and ent:
                    try:
                        ent_dt = datetime.fromisoformat(ent.replace("Z", "+00:00"))
                        if ent_dt < start_ts:
                            continue
                    except Exception:
                        pass
                return rec
            except Exception:
                continue
        return None

    def _mark_signal(
        self,
        sid: str,
        status: str,
        reason: Optional[str] = None,
        deal_id: Optional[str] = None,
    ) -> None:
        if not os.path.exists(self.setup_path):
            return
        try:
            with open(self.setup_path, "r", encoding="utf-8") as f:
                payload = json.load(f) or {}
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        changed = False
        matched_sig: Optional[Dict[str, Any]] = None

        def _apply(sig: Dict[str, Any]) -> None:
            nonlocal changed, matched_sig
            if _signal_id_for(sig) != sid:
                return
            sig["consumed_at_utc"] = _utc_now_iso()
            sig["execution_status"] = status
            if reason:
                sig["execution_reason"] = reason
            else:
                sig.pop("execution_reason", None)
            if deal_id:
                sig["deal_id"] = deal_id
            changed = True
            matched_sig = dict(sig)

        best = payload.get("best")
        if isinstance(best, dict):
            _apply(best)
        cands = payload.get("candidates")
        if isinstance(cands, list):
            for c in cands:
                if isinstance(c, dict):
                    _apply(c)
        if changed:
            try:
                with open(self.setup_path, "w", encoding="utf-8") as f:
                    json.dump(payload, f, indent=2)
            except Exception:
                pass
            with self._health_lock:
                self._signal_health.pop(sid, None)
            self._drop_touch_state(sid)
            self._emit_telemetry(
                event="signal_status",
                reason=str(reason or status or ""),
                sig=(
                    matched_sig if isinstance(matched_sig, dict) else {"signal_id": sid}
                ),
                values={
                    "status": str(status),
                    "deal_id": deal_id,
                },
                throttle_key="",
                throttle_sec=0.0,
            )

    def _append_day_setup(
        self, signal: Dict[str, Any], rec: Dict[str, Any], trigger_px: float
    ) -> None:
        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        day_path = os.path.join(str(base_dir), "data", "day_setups.json")
        os.makedirs(os.path.dirname(day_path), exist_ok=True)

        executed_at = None
        try:
            executed_at = rec.get("entry_time_utc")
        except Exception:
            executed_at = None
        if not (isinstance(executed_at, str) and executed_at):
            executed_at = _utc_now_iso()
        try:
            exec_date = executed_at.split("T")[0]
        except Exception:
            exec_date = datetime.utcnow().date().isoformat()

        # Load existing aggregate (preserve same-day executions)
        agg = {"date": exec_date, "items": [], "last_generated_at_utc": executed_at}
        if os.path.exists(day_path):
            try:
                with open(day_path, "r", encoding="utf-8") as df:
                    cur = json.load(df) or {}
                if isinstance(cur, dict):
                    agg = cur
            except Exception:
                pass
        if (agg or {}).get("date") != exec_date:
            agg = {"date": exec_date, "items": [], "last_generated_at_utc": executed_at}
        agg["last_generated_at_utc"] = executed_at

        # Pull the setup run timestamp for reference (best-effort)
        setup_gen = None
        try:
            if os.path.exists(self.setup_path):
                with open(self.setup_path, "r", encoding="utf-8") as sf:
                    sp = json.load(sf) or {}
                if isinstance(sp, dict):
                    setup_gen = sp.get("generated_at_utc")
        except Exception:
            setup_gen = None

        inst = signal.get("instrument") or {}
        epic = inst.get("epic") or signal.get("epic")
        entry_trigger = signal.get("entry_trigger")
        if entry_trigger is None:
            entry_trigger = signal.get("entry")
        entry_trigger = _safe_float(entry_trigger)
        stop_val = _safe_float(signal.get("stop"))

        item = {
            "signal_id": signal.get("signal_id") or _signal_id_for(signal),
            "instrument": inst,
            "strategy": signal.get("strategy"),
            "side": signal.get("side"),
            "entry": entry_trigger,
            "stop": stop_val,
            "raw": signal.get("raw"),
            "scores": signal.get("scores"),
            "guaranteed_stop": signal.get("guaranteed_stop"),
            "date": exec_date,
            "generated_at_utc": setup_gen,
            "execution_status": "executed",
            "executed_at_utc": executed_at,
            "signal_date": signal.get("signal_date"),
            "valid_date": signal.get("valid_date"),
            "entry_trigger": entry_trigger,
            "trigger_price": _safe_float(trigger_px),
            "deal_id": rec.get("id"),
            "entry_price_est": rec.get("entry_price_est"),
        }

        # If guaranteed_stop isn't populated, default to GSLO-enabled policy.
        if item.get("guaranteed_stop") is None and epic:
            try:
                item["guaranteed_stop"] = True
            except Exception:
                pass

        # Attach risk_pct and size estimate for UI convenience
        try:
            rp = (
                ((signal.get("raw") or {}).get("risk_pct"))
                if isinstance(signal.get("raw"), dict)
                else None
            )
            rp = float(rp) if isinstance(rp, (int, float)) else 0.01
        except Exception:
            rp = 0.01
        size_est = None
        try:
            snap_p = os.path.join(str(base_dir), "data", "account_snapshot.json")
            acct_equity = None
            if os.path.exists(snap_p):
                with open(snap_p, "r", encoding="utf-8") as sf:
                    snapj = json.load(sf) or {}
                ev = snapj.get("equity")
                if isinstance(ev, (int, float)):
                    acct_equity = float(ev)
            if (
                acct_equity is not None
                and isinstance(entry_trigger, (int, float))
                and isinstance(stop_val, (int, float))
                and entry_trigger != stop_val
            ):
                dist = abs(float(entry_trigger) - float(stop_val))
                if dist > 0:
                    size_est = (float(acct_equity) * float(rp)) / float(dist)
        except Exception:
            size_est = None
        item["risk_pct"] = float(rp)
        if isinstance(size_est, (int, float)):
            item["size_est"] = float(size_est)

        items = agg.get("items") if isinstance(agg, dict) else None
        if not isinstance(items, list):
            items = []

        # Deduplicate by signal_id or (epic, strategy, side, date)
        def _key(it: Dict[str, Any]) -> Tuple[str, str, str, str]:
            try:
                inst2 = it.get("instrument") or {}
                ep = (inst2.get("epic") or "").upper()
                st = (it.get("strategy") or "").strip().lower()
                sd = (str(it.get("side") or "")).strip().lower()
                dt = (it.get("date") or "").strip()
                return (ep, st, sd, dt)
            except Exception:
                return ("", "", "", "")

        new_key = _key(item)
        new_sid = str(item.get("signal_id") or "")
        updated = False
        new_items = []
        for it in items:
            if not isinstance(it, dict):
                continue
            sid = str(it.get("signal_id") or "")
            if (new_sid and sid == new_sid) or (
                new_key == _key(it) and new_key != ("", "", "", "")
            ):
                new_items.append(item)
                updated = True
            else:
                new_items.append(it)
        if not updated:
            new_items.append(item)

        # Cap list size
        if len(new_items) > 24:
            new_items = new_items[:24]

        agg["items"] = new_items
        with open(day_path, "w", encoding="utf-8") as df:
            json.dump(agg, df, indent=2)

    def _notify_entry_subscribers(
        self, signal: Dict[str, Any], rec: Dict[str, Any]
    ) -> None:
        try:
            from core.models import Subscription
        except Exception:
            return
        active = list(
            Subscription.objects.filter(is_active=True, confirmed_at__isnull=False)
        )
        if not active:
            return

        inst = signal.get("instrument") or {}
        sym = inst.get("symbol") or "—"
        nm = inst.get("name") or sym
        side = signal.get("side") or "—"
        entry_trigger = signal.get("entry_trigger") or signal.get("entry")
        stop = signal.get("stop")
        epic = inst.get("epic") or signal.get("epic")
        entry_est = rec.get("entry_price_est") if isinstance(rec, dict) else None
        entry_val = entry_est if entry_est is not None else entry_trigger
        site_url = (
            getattr(settings, "SITE_URL", "https://example.com")
            or "https://example.com"
        ).rstrip("/")
        tvsym = f"CAPITALCOM:{epic}" if epic else None
        tv_url = (
            f"https://www.tradingview.com/chart/?symbol={tvsym}"
            if tvsym
            else f"https://www.tradingview.com/search/?query={nm}"
        )

        gslo_enabled = True

        for sub in active:
            unsub_link = build_unsubscribe_link(sub, site_url)
            lang = (getattr(sub, "language", "en") or "en").lower()
            if lang == "de":
                subject = f"Setup gefunden: {nm} ({side})"
                text = (
                    "Setup gefunden\n\n"
                    f"Instrument: {nm} ({sym})\n"
                    f"Richtung:   {side}\n"
                    f"Auftrag:    Market mit Stopp Loss\n"
                    f"Einstieg:   {_fmt_px(entry_val)}\n"
                    f"Stopp:      {_fmt_px(stop)}\n"
                    + (
                        "GSLO:      aktiviert (garantierter Stopp)\n"
                        if gslo_enabled
                        else ""
                    )
                    + f"Öffnen:    {site_url}\n"
                    + f"Chart:     {tv_url}\n"
                    + f"\nZum Abmelden: {unsub_link}\n"
                )
                html = f"""
                <div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220">
                  <h2 style="margin:0 0 12px 0;">Setup gefunden</h2>
                  <p style="margin:0 0 8px 0;"><strong>Instrument:</strong> {nm} ({sym})</p>
                  <p style="margin:0 0 8px 0;"><strong>Richtung:</strong> {side}</p>
                  <p style="margin:0 0 8px 0;"><strong>Auftrag:</strong> Market mit Stopp Loss</p>
                  <p style="margin:0 0 8px 0;"><strong>Einstieg (vor Schluss):</strong> {_fmt_px(entry_val)} &nbsp; &nbsp; <strong>Stopp:</strong> {_fmt_px(stop)}</p>
                  {('<p style="margin:0 0 8px 0;"><strong>GSLO:</strong> aktiviert (garantierter Stopp)</p>' if gslo_enabled else '')}
                  <p style="margin:12px 0;">
                    <a href="{site_url}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Dashboard öffnen</a>
                    &nbsp; &nbsp;
                    <a href="{tv_url}" style="color:#0b5cff;text-decoration:none;">TradingView öffnen</a>
                  </p>
                  <p style="margin-top:24px;color:#6c757d;font-size:12px;">Zum Abmelden klicke <a href="{unsub_link}">abmelden</a>.</p>
                </div>
                """
            else:
                subject = f"Setup found: {nm} ({side})"
                text = (
                    "Setup found\n\n"
                    f"Instrument: {nm} ({sym})\n"
                    f"Side: {side}\n"
                    f"Order: market with stop loss\n"
                    f"Entry: {_fmt_px(entry_val)}\n"
                    f"Stop: {_fmt_px(stop)}\n"
                    + ("GSLO: enabled (guaranteed stop)\n" if gslo_enabled else "")
                    + f"Open: {site_url}\n"
                    + f"Chart: {tv_url}\n"
                    + f"\nTo unsubscribe: {unsub_link}\n"
                )
                html = f"""
                <div style="font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Arial,sans-serif;line-height:1.5;color:#0b1220">
                  <h2 style="margin:0 0 12px 0;">Setup found</h2>
                  <p style="margin:0 0 8px 0;"><strong>Instrument:</strong> {nm} ({sym})</p>
                  <p style="margin:0 0 8px 0;"><strong>Side:</strong> {side}</p>
                  <p style="margin:0 0 8px 0;"><strong>Order:</strong> market with stop loss</p>
                  <p style="margin:0 0 8px 0;"><strong>Entry (pre-close):</strong> {_fmt_px(entry_val)} &nbsp; &nbsp; <strong>Stop:</strong> {_fmt_px(stop)}</p>
                  {('<p style="margin:0 0 8px 0;"><strong>GSLO:</strong> enabled (guaranteed stop)</p>' if gslo_enabled else '')}
                  <p style="margin:12px 0;">
                    <a href="{site_url}" style="background:#0b5cff;color:#fff;padding:10px 14px;border-radius:8px;text-decoration:none;">Open Dashboard</a>
                    &nbsp; &nbsp;
                    <a href="{tv_url}" style="color:#0b5cff;text-decoration:none;">Open TradingView</a>
                  </p>
                  <p style="margin-top:24px;color:#6c757d;font-size:12px;">To unsubscribe, click <a href="{unsub_link}">unsubscribe</a>.</p>
                </div>
                """
            msg = build_subscriber_message(
                subject=subject,
                text=text,
                html=html,
                subscription=sub,
                site_url=site_url,
            )
            msg.send(fail_silently=True)
