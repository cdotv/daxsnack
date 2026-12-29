import json
import math
import os
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand

from core.capital_auth import (
    CAPITAL_BASE,
    get_token_headers,
    get_token_headers_with_retry,
    sample_login_jitter_delay,
)
from core.capital_stream import (
    CapitalStreamSession,
    ReconnectBackoff,
    SerialActionWorker,
    StreamHealth,
    stream_command_logger,
    wait_for_reconnect,
)
from core.management.commands.monitor_vse_exits import _canonical_epic
from core.management.commands.setup_of_the_day import _is_crypto_epic

DEFAULT_STREAM_ENDPOINT = "wss://api-streaming-capital.backend-capital.com/connect"
BEST_PERSIST_STEP_R = 0.05
DEFAULT_PENDING_CLOSE_RECONCILE_SECONDS = 900


def _utc_now_iso() -> str:
    return datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()


def _safe_float(val: Any) -> Optional[float]:
    try:
        out = float(val)
    except Exception:
        return None
    if not math.isfinite(out):
        return None
    return out


def _parse_epic_filter(raw_epics: Any) -> set[str]:
    if isinstance(raw_epics, list):
        raw = ",".join([str(x) for x in raw_epics if x])
    else:
        raw = raw_epics or ""
    terms = [t.strip().upper() for t in re.split(r"[|,]", raw) if t and t.strip()]
    return {_canonical_epic(t) for t in terms if t}


def _trade_key_from_rec(rec: Dict[str, Any], epic_key: str, direction: str) -> str:
    rid = rec.get("id")
    if rid:
        return str(rid)
    return f"{epic_key}:{direction}:{rec.get('entry_time_utc') or ''}"


def _infer_direction(rec: Dict[str, Any]) -> Optional[str]:
    direction = (rec.get("direction") or "").strip().upper()
    if direction in ("BUY", "SELL"):
        return direction
    side = (rec.get("side") or "").strip().lower()
    if side == "long":
        return "BUY"
    if side == "short":
        return "SELL"
    return None


def _parse_utc_ts(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    except Exception:
        return None


class Command(BaseCommand):
    help = "Stream Capital.com prices and trigger VSE trail-touch exits (arm at 1.5R, give back 0.25R)."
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
            default=60,
            help="Reload open_trades and resubscribe interval",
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
        parser.add_argument(
            "--skip-crypto", action="store_true", help="Skip crypto epics"
        )
        parser.add_argument(
            "--arm-r",
            type=float,
            default=1.5,
            help="Arm threshold in R units (default: 1.5)",
        )
        parser.add_argument(
            "--giveback-r",
            type=float,
            default=0.25,
            help="Allowed pullback from best favorable move in R units (default: 0.25)",
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--debug", action="store_true")
        parser.add_argument(
            "--pending-close-reconcile-seconds",
            type=int,
            default=DEFAULT_PENDING_CLOSE_RECONCILE_SECONDS,
            help="Minimum seconds between close_pending reconciliation checks per trade; 0 disables",
        )

    def handle(self, *args, **opts):
        self.base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        self.open_path = os.path.join(str(self.base_dir), "data", "open_trades.json")
        self.lock_path = os.path.join(str(self.base_dir), ".lock_vse_monitor")
        self.epic_filter = _parse_epic_filter(opts.get("epic"))
        self.refresh_seconds = max(5, int(opts.get("refresh_seconds") or 60))
        self.ping_seconds = max(60, int(opts.get("ping_seconds") or 300))
        self.reconnect_seconds = max(1, int(opts.get("reconnect_seconds") or 5))
        self.skip_crypto = bool(opts.get("skip_crypto"))
        self.dry_run = bool(opts.get("dry_run"))
        self.debug = bool(opts.get("debug"))
        self.pending_close_reconcile_seconds = max(
            0, int(opts.get("pending_close_reconcile_seconds") or 0)
        )

        self.default_arm_r = float(opts.get("arm_r") or 1.5)
        self.default_giveback_r = float(opts.get("giveback_r") or 0.25)
        if not (
            self.default_arm_r > 0
            and self.default_giveback_r > 0
            and self.default_arm_r > self.default_giveback_r
        ):
            raise ValueError(
                "arm-r and giveback-r must be > 0 and arm-r must be > giveback-r"
            )

        self._session: Optional[CapitalStreamSession] = None
        self._corr_id = 0
        self._trades_lock = threading.Lock()
        self._trades_by_epic: Dict[str, List[Dict[str, Any]]] = {}
        self._state_lock = threading.Lock()
        self._state: Dict[str, Dict[str, Any]] = {}
        self._file_lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._inflight_ids: set[str] = set()
        self._pending_reconcile_last_ts: Dict[str, float] = {}
        self._tokens: Dict[str, str] = {}
        self._token_ts = 0.0
        self._login_jitter_done = False
        self._health = StreamHealth(str(self.base_dir), "vse_trail_touch")
        self._backoff = ReconnectBackoff(self.reconnect_seconds, maximum_seconds=300.0)
        self._action_worker = SerialActionWorker(
            name="vse-trail-actions",
            max_pending=200,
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
                    self.stderr.write(f"[trail] session error: {e}")
                except Exception:
                    pass
            if result == "idle":
                self._backoff.reset()
                self._health.update(
                    force=True, state="idle", idle_reason="no_open_trades"
                )
                time.sleep(self.refresh_seconds)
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
        self._action_worker.stop()

    def _run_stream_session(self) -> Any:
        self._refresh_trades()
        if not self._trades_by_epic:
            if self.debug:
                self.stdout.write("[trail] no open VSE trades; sleeping")
            return "idle"
        if not self._ensure_tokens():
            return None
        stream_endpoint = self._get_stream_endpoint(self._tokens)
        if not stream_endpoint:
            return None

        session = CapitalStreamSession(
            name="vse-trail",
            endpoint=stream_endpoint,
            tokens=self._tokens,
            ping_seconds=self.ping_seconds,
            on_open=self._on_open,
            on_message=self._on_message,
            on_close=self._on_close,
            on_error=self._on_error,
            periodic_tasks=(("refresh", self.refresh_seconds, self._refresh_session),),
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
                    self.stderr.write(f"[trail] login failed: {e}")
                except Exception:
                    pass
                return {}

    def _ensure_tokens(self) -> bool:
        if self._tokens:
            if self.debug:
                age = int(time.time() - self._token_ts) if self._token_ts else 0
                self.stdout.write(f"[trail] using cached token headers (age={age}s)")
            return True
        if not self._login_jitter_done:
            self._login_jitter_done = True
            delay = sample_login_jitter_delay()
            if delay > 0:
                if self.debug:
                    self.stdout.write(f"[trail] startup login jitter {delay:.2f}s")
                time.sleep(delay)
        if self.debug:
            self.stdout.write("[trail] logging in for token headers")
        self._tokens = self._login_tokens()
        if not self._tokens:
            return False
        self._token_ts = time.time()
        return True

    def _invalidate_tokens(self, reason: str) -> None:
        self._tokens = {}
        self._token_ts = 0.0
        if self.debug:
            self.stdout.write(f"[trail] token headers invalidated ({reason})")

    def _get_stream_endpoint(self, headers: Dict[str, str]) -> str:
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

    def _on_open(self, session: CapitalStreamSession, ws) -> None:
        self._send_subscribe(session=session)

    def _on_close(self, session: CapitalStreamSession, ws, *args) -> None:
        return None

    def _on_error(self, session: CapitalStreamSession, ws, error) -> None:
        try:
            msg = str(error).lower()
            if "401" in msg or "403" in msg or "unauth" in msg:
                self._invalidate_tokens("websocket auth error")
        except Exception:
            pass

    def _on_message(self, session: CapitalStreamSession, ws, message: str) -> None:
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
        bid = _safe_float(payload.get("bid"))
        ofr = _safe_float(payload.get("ofr"))
        if bid is None and ofr is None:
            return
        try:
            ts = payload.get("timestamp")
            ts_val = int(ts) if ts is not None else None
        except Exception:
            ts_val = None

        with self._trades_lock:
            trades = list(self._trades_by_epic.get(epic_key, []))
        for tr in trades:
            self._process_tick_for_trade(tr, bid=bid, ofr=ofr, ts_ms=ts_val)

    def _process_tick_for_trade(
        self,
        trade: Dict[str, Any],
        bid: Optional[float],
        ofr: Optional[float],
        ts_ms: Optional[int],
    ) -> None:
        trade_id = str(trade.get("id"))
        side = trade.get("side")
        entry = _safe_float(trade.get("entry"))
        risk_r = _safe_float(trade.get("r"))
        arm_r = _safe_float(trade.get("arm_r")) or self.default_arm_r
        give_r = _safe_float(trade.get("give_r")) or self.default_giveback_r

        if (
            side not in ("long", "short")
            or entry is None
            or risk_r is None
            or risk_r <= 0
        ):
            return

        px = bid if side == "long" else ofr
        if px is None:
            return

        with self._state_lock:
            st = dict(self._state.get(trade_id) or {})
            best_r = _safe_float(st.get("best_r"))
            if best_r is None:
                best_r = _safe_float(trade.get("seed_best_r")) or 0.0
            armed = bool(st.get("armed"))
            if not armed:
                armed = bool(trade.get("seed_armed")) or (best_r >= arm_r)
            persist_bucket = st.get("persist_bucket")
            if not isinstance(persist_bucket, int):
                persist_bucket = int(math.floor(best_r / BEST_PERSIST_STEP_R))
            persist_generation = int(st.get("persist_generation") or 0)
            persisted_generation = int(st.get("persisted_generation") or 0)

        fav_r = ((px - entry) / risk_r) if side == "long" else ((entry - px) / risk_r)
        if not math.isfinite(fav_r):
            return

        best_changed = False
        if fav_r > best_r:
            best_r = fav_r
            best_changed = True

        arm_changed = False
        if (not armed) and (best_r >= arm_r):
            armed = True
            arm_changed = True

        level = None
        hit = False
        if armed:
            floor_r = best_r - give_r
            if side == "long":
                level = entry + (floor_r * risk_r)
                hit = px <= float(level)
            else:
                level = entry - (floor_r * risk_r)
                hit = px >= float(level)

        new_bucket = int(math.floor(best_r / BEST_PERSIST_STEP_R))
        persist_dirty = persist_generation > persisted_generation
        should_persist = (
            arm_changed
            or (best_changed and new_bucket > persist_bucket)
            or persist_dirty
        )
        with self._state_lock:
            current = dict(self._state.get(trade_id) or {})
            persisted_bucket = current.get("persist_bucket")
            if not isinstance(persisted_bucket, int):
                persisted_bucket = persist_bucket
            current_generation = int(
                current.get("persist_generation") or persist_generation
            )
            current_persisted_generation = int(
                current.get("persisted_generation") or persisted_generation
            )
            if arm_changed or (best_changed and new_bucket > int(persisted_bucket)):
                current_generation += 1
            self._state[trade_id] = {
                **current,
                "best_r": float(best_r),
                "armed": bool(armed),
                "level": (float(level) if level is not None else None),
                "persist_bucket": int(persisted_bucket),
                "persist_generation": int(current_generation),
                "persisted_generation": int(current_persisted_generation),
                "persist_trade": dict(trade),
                "persist_price": float(px),
                "persist_ts_ms": ts_ms,
            }

        if should_persist:
            self._action_worker.submit(
                f"persist:{trade_id}",
                self._flush_trail_state,
                trade_id,
            )

        if hit:
            self._trigger_trail_touch(
                trade, price=float(px), ts_ms=ts_ms, best_r=float(best_r), level=level
            )

    def _flush_trail_state(self, trade_id: str) -> None:
        """Persist the newest in-memory trail state without blocking quote reads."""
        while True:
            with self._state_lock:
                state = dict(self._state.get(str(trade_id)) or {})
            desired_generation = int(state.get("persist_generation") or 0)
            persisted_generation = int(state.get("persisted_generation") or 0)
            if desired_generation <= persisted_generation:
                return
            trade = state.get("persist_trade")
            if not isinstance(trade, dict):
                return
            best_r = _safe_float(state.get("best_r"))
            if best_r is None:
                return
            ok = self._persist_trail_state(
                trade,
                best_r=float(best_r),
                armed=bool(state.get("armed")),
                level=_safe_float(state.get("level")),
                price=_safe_float(state.get("persist_price")),
                ts_ms=state.get("persist_ts_ms"),
            )
            if not ok:
                return
            persisted_bucket = int(math.floor(float(best_r) / BEST_PERSIST_STEP_R))
            with self._state_lock:
                current = dict(self._state.get(str(trade_id)) or {})
                current["persisted_generation"] = max(
                    int(current.get("persisted_generation") or 0),
                    desired_generation,
                )
                current["persist_bucket"] = max(
                    int(current.get("persist_bucket") or persisted_bucket),
                    persisted_bucket,
                )
                self._state[str(trade_id)] = current
                if int(current.get("persist_generation") or 0) <= desired_generation:
                    return

    def _refresh_session(self, session: CapitalStreamSession) -> None:
        self._refresh_trades()
        self._send_subscribe(session=session)

    def _send_subscribe(self, session: Optional[CapitalStreamSession] = None) -> None:
        target_session = session or self._session
        if target_session is None:
            return
        subscribed = target_session.subscribed_epics()
        with self._trades_lock:
            epics = sorted(self._trades_by_epic.keys())
        if not epics:
            if subscribed:
                self._ws_send(
                    {
                        "destination": "marketData.unsubscribe",
                        "correlationId": self._next_corr(),
                        "cst": self._tokens.get("CST"),
                        "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                        "payload": {"epics": sorted(subscribed)},
                    },
                    session=session,
                )
                target_session.replace_subscriptions(())
            target_session.close("idle_no_open_trades")
            return
        if len(epics) > 40:
            epics = epics[:40]
            try:
                self.stderr.write(
                    "[trail] warning: >40 epics; only subscribing to first 40"
                )
            except Exception:
                pass
        new_set = set(epics)
        removed = subscribed - new_set
        added = new_set - subscribed

        if removed:
            self._ws_send(
                {
                    "destination": "marketData.unsubscribe",
                    "correlationId": self._next_corr(),
                    "cst": self._tokens.get("CST"),
                    "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                    "payload": {"epics": sorted(removed)},
                },
                session=session,
            )
            target_session.remove_subscriptions(removed)
        if added:
            self._ws_send(
                {
                    "destination": "marketData.subscribe",
                    "correlationId": self._next_corr(),
                    "cst": self._tokens.get("CST"),
                    "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                    "payload": {"epics": sorted(added)},
                },
                session=session,
            )
            target_session.add_subscriptions(added)

    def _refresh_trades(self) -> None:
        trades_by_epic: Dict[str, List[Dict[str, Any]]] = {}
        if not os.path.exists(self.open_path):
            with self._trades_lock:
                self._trades_by_epic = {}
            with self._state_lock:
                self._state = {}
            return
        try:
            with open(self.open_path, "r", encoding="utf-8") as f:
                open_trades = json.load(f) or []
        except Exception:
            open_trades = []
        if not isinstance(open_trades, list):
            open_trades = []
        if self._maybe_reconcile_pending_closes(open_trades):
            try:
                with open(self.open_path, "r", encoding="utf-8") as f:
                    open_trades = json.load(f) or []
            except Exception:
                open_trades = []
            if not isinstance(open_trades, list):
                open_trades = []

        active_ids: set[str] = set()
        for rec in open_trades:
            try:
                if not isinstance(rec, dict):
                    continue
                if (rec.get("strategy") or "").strip().lower() != "volume second entry":
                    continue
                if rec.get("dry_run") or rec.get("close_pending"):
                    continue
                if rec.get("trail_touch_hit") or rec.get("trail_touch_hit_ts_utc"):
                    continue
                if rec.get("strategy_stop_hit") or rec.get("strategy_stop_hit_ts_utc"):
                    continue
                epic_raw = rec.get("epic")
                if not epic_raw:
                    continue
                epic_key = _canonical_epic(epic_raw)
                if self.epic_filter and epic_key not in self.epic_filter:
                    continue
                if self.skip_crypto and _is_crypto_epic(epic_raw, None):
                    continue

                direction = _infer_direction(rec)
                if direction not in ("BUY", "SELL"):
                    continue
                side = (rec.get("side") or "").strip().lower()
                if side not in ("long", "short"):
                    side = "long" if direction == "BUY" else "short"

                entry = _safe_float(rec.get("entry_price_est"))
                base_stop = _safe_float(rec.get("initial_stop"))
                if base_stop is None:
                    base_stop = _safe_float(rec.get("strategy_stop"))
                if base_stop is None:
                    base_stop = _safe_float(rec.get("stop"))
                if entry is None or base_stop is None:
                    continue

                risk_r = abs(float(entry) - float(base_stop))
                if not (risk_r > 0):
                    continue

                arm_r = _safe_float(rec.get("trail_touch_arm_r"))
                if arm_r is None:
                    arm_r = self.default_arm_r
                give_r = _safe_float(rec.get("trail_touch_giveback_r"))
                if give_r is None:
                    give_r = self.default_giveback_r
                if not (arm_r > 0 and give_r > 0 and arm_r > give_r):
                    continue

                trade_id = _trade_key_from_rec(rec, epic_key, direction)
                active_ids.add(str(trade_id))

                trades_by_epic.setdefault(epic_key, []).append(
                    {
                        "id": str(trade_id),
                        "epic": str(epic_raw),
                        "epic_key": str(epic_key),
                        "direction": direction,
                        "side": side,
                        "entry": float(entry),
                        "r": float(risk_r),
                        "arm_r": float(arm_r),
                        "give_r": float(give_r),
                        "seed_best_r": _safe_float(
                            rec.get("trail_touch_best_favorable_r")
                        ),
                        "seed_armed": bool(rec.get("trail_touch_armed")),
                    }
                )
            except Exception:
                continue

        with self._trades_lock:
            self._trades_by_epic = trades_by_epic
        with self._state_lock:
            # Drop stale state entries that no longer exist in open trades.
            stale = [k for k in self._state.keys() if k not in active_ids]
            for k in stale:
                self._state.pop(k, None)

    def _maybe_reconcile_pending_closes(
        self, open_trades: List[Dict[str, Any]]
    ) -> bool:
        if self.dry_run or self.pending_close_reconcile_seconds <= 0:
            return False
        now_ts = time.time()
        due_epics: set[str] = set()
        due_keys: List[str] = []
        for rec in open_trades:
            try:
                if not isinstance(rec, dict):
                    continue
                if (rec.get("strategy") or "").strip().lower() != "volume second entry":
                    continue
                if rec.get("dry_run"):
                    continue
                pending = (
                    bool(rec.get("close_pending"))
                    or bool(rec.get("demo_close_pending"))
                    or bool(rec.get("live_close_pending"))
                    or bool(rec.get("demo_closed_at_utc"))
                    or bool(rec.get("live_closed_at_utc"))
                )
                if not pending:
                    continue
                epic_raw = rec.get("epic")
                if not epic_raw:
                    continue
                epic_key = _canonical_epic(epic_raw)
                if self.epic_filter and epic_key not in self.epic_filter:
                    continue
                direction = _infer_direction(rec) or ""
                trade_key = _trade_key_from_rec(rec, epic_key, direction)
                last_seen = float(self._pending_reconcile_last_ts.get(trade_key) or 0.0)
                if now_ts - last_seen < self.pending_close_reconcile_seconds:
                    continue
                last_attempt = _parse_utc_ts(rec.get("last_close_attempt_utc"))
                if (
                    last_attempt is not None
                    and now_ts - last_attempt < self.pending_close_reconcile_seconds
                ):
                    continue
                due_epics.add(str(epic_raw))
                due_keys.append(trade_key)
            except Exception:
                continue
        if not due_epics:
            return False

        fd = self._try_lock()
        if fd is None:
            if self.debug:
                self.stdout.write(
                    "[trail] monitor lock busy; pending close reconciliation deferred"
                )
            return False
        try:
            for key in due_keys:
                self._pending_reconcile_last_ts[key] = now_ts
            args = ["--pending-only", "--force-all"]
            for epic in sorted(due_epics):
                args.extend(["--epic", epic])
            if self.debug:
                self.stdout.write(
                    f"[trail] reconciling pending close(s): {', '.join(sorted(due_epics))}"
                )
                args.append("--debug")
            call_command("monitor_vse_exits", *args)
            return True
        finally:
            try:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                fd.close()
            except Exception:
                pass

    def _trigger_trail_touch(
        self,
        trade: Dict[str, Any],
        price: float,
        ts_ms: Optional[int],
        best_r: float,
        level: Optional[float],
    ) -> None:
        trade_id = str(trade.get("id"))
        with self._inflight_lock:
            if trade_id in self._inflight_ids:
                return
            self._inflight_ids.add(trade_id)
        if not self._action_worker.submit(
            f"exit:{trade_id}",
            self._handle_trail_touch_hit,
            trade,
            price,
            ts_ms,
            best_r,
            level,
        ):
            with self._inflight_lock:
                self._inflight_ids.discard(trade_id)

    def _handle_trail_touch_hit(
        self,
        trade: Dict[str, Any],
        price: float,
        ts_ms: Optional[int],
        best_r: float,
        level: Optional[float],
    ) -> None:
        trade_id = str(trade.get("id"))
        epic = trade.get("epic")
        try:
            if self.dry_run:
                self.stdout.write(f"[trail] dry-run: {epic} trail touch hit @ {price}")
                return

            fd = self._try_lock()
            if fd is None:
                if self.debug:
                    self.stdout.write(
                        f"[trail] lock busy; skipping trail exit for {epic}"
                    )
                return

            try:
                if not self._mark_trail_touch_hit(trade, price, ts_ms, best_r, level):
                    return
                args = ["--trail-only", "--force-all", "--epic", str(epic)]
                if self.debug:
                    args.append("--debug")
                call_command("monitor_vse_exits", *args)
            finally:
                try:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
                except Exception:
                    pass
                try:
                    fd.close()
                except Exception:
                    pass
        finally:
            with self._inflight_lock:
                self._inflight_ids.discard(trade_id)

    def _persist_trail_state(
        self,
        trade: Dict[str, Any],
        best_r: float,
        armed: bool,
        level: Optional[float],
        price: Optional[float],
        ts_ms: Optional[int],
    ) -> bool:
        if not os.path.exists(self.open_path):
            return False
        trade_id = str(trade.get("id"))
        epic = trade.get("epic")
        with self._file_lock:
            try:
                with open(self.open_path, "r", encoding="utf-8") as f:
                    open_trades = json.load(f) or []
            except Exception:
                return False
            if not isinstance(open_trades, list):
                return False

            updated = False
            for rec in open_trades:
                try:
                    if not isinstance(rec, dict):
                        continue
                    rec_epic_raw = rec.get("epic") or ""
                    rec_epic_key = _canonical_epic(rec_epic_raw)
                    rec_dir = _infer_direction(rec)
                    if rec_dir not in ("BUY", "SELL"):
                        continue
                    rec_key = _trade_key_from_rec(rec, rec_epic_key, rec_dir)
                    if rec_key != trade_id:
                        continue
                    if rec.get("dry_run") or rec.get("close_pending"):
                        return False
                    rec["trail_touch_arm_r"] = float(trade.get("arm_r"))
                    rec["trail_touch_giveback_r"] = float(trade.get("give_r"))
                    rec["trail_touch_r"] = float(trade.get("r"))
                    rec["trail_touch_best_favorable_r"] = float(best_r)
                    rec["trail_touch_armed"] = bool(armed)
                    if level is not None:
                        rec["trail_touch_level"] = float(level)
                    rec["trail_touch_state_ts_utc"] = _utc_now_iso()
                    if price is not None:
                        rec["trail_touch_last_px"] = float(price)
                    if ts_ms is not None:
                        rec["trail_touch_state_ts_ms"] = int(ts_ms)
                    updated = True
                    break
                except Exception:
                    continue

            if not updated:
                return False

            try:
                tmp = self.open_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(open_trades, f, indent=2)
                os.replace(tmp, self.open_path)
                if self.debug and epic:
                    self.stdout.write(
                        f"[trail] state {epic}: best={best_r:.4f}R armed={armed}"
                    )
                return True
            except Exception as e:
                try:
                    self.stderr.write(f"[trail] failed to write open_trades: {e}")
                except Exception:
                    pass
                return False

    def _mark_trail_touch_hit(
        self,
        trade: Dict[str, Any],
        price: float,
        ts_ms: Optional[int],
        best_r: float,
        level: Optional[float],
    ) -> bool:
        if not os.path.exists(self.open_path):
            return False
        trade_id = str(trade.get("id"))
        epic = trade.get("epic")
        with self._file_lock:
            try:
                with open(self.open_path, "r", encoding="utf-8") as f:
                    open_trades = json.load(f) or []
            except Exception:
                return False
            if not isinstance(open_trades, list):
                return False

            updated = False
            for rec in open_trades:
                try:
                    if not isinstance(rec, dict):
                        continue
                    rec_epic_raw = rec.get("epic") or ""
                    rec_epic_key = _canonical_epic(rec_epic_raw)
                    rec_dir = _infer_direction(rec)
                    if rec_dir not in ("BUY", "SELL"):
                        continue
                    rec_key = _trade_key_from_rec(rec, rec_epic_key, rec_dir)
                    if rec_key != trade_id:
                        continue
                    if rec.get("dry_run") or rec.get("close_pending"):
                        return False
                    rec["trail_touch_arm_r"] = float(trade.get("arm_r"))
                    rec["trail_touch_giveback_r"] = float(trade.get("give_r"))
                    rec["trail_touch_r"] = float(trade.get("r"))
                    rec["trail_touch_best_favorable_r"] = float(best_r)
                    rec["trail_touch_armed"] = True
                    if level is not None:
                        rec["trail_touch_level"] = float(level)
                    rec["trail_touch_hit"] = True
                    rec["trail_touch_hit_ts_utc"] = _utc_now_iso()
                    rec["trail_touch_hit_px"] = float(price)
                    if ts_ms is not None:
                        rec["trail_touch_hit_ts_ms"] = int(ts_ms)
                    updated = True
                    break
                except Exception:
                    continue

            if not updated:
                return False

            try:
                tmp = self.open_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(open_trades, f, indent=2)
                os.replace(tmp, self.open_path)
                if self.debug:
                    self.stdout.write(
                        f"[trail] marked trail-touch hit for {epic} @ {price}"
                    )
                return True
            except Exception as e:
                try:
                    self.stderr.write(f"[trail] failed to write open_trades: {e}")
                except Exception:
                    pass
                return False

    def _try_lock(self):
        try:
            import fcntl

            fd = open(self.lock_path, "a+")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fd.close()
                return None
            return fd
        except Exception:
            return None
