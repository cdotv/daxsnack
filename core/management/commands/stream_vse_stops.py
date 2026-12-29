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


def _utc_now_iso() -> str:
    return datetime.utcnow().replace(tzinfo=timezone.utc).isoformat()


def _safe_float(val: Any) -> Optional[float]:
    try:
        f = float(val)
    except Exception:
        return None
    if not math.isfinite(f):
        return None
    return f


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


class Command(BaseCommand):
    help = "Stream Capital.com prices and trigger VSE strategy-stop exits (cron-free stop-only replacement)."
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
            "--skip-crypto",
            action="store_true",
            help="Skip crypto epics (GSLO not applicable)",
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--debug", action="store_true")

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

        self._session: Optional[CapitalStreamSession] = None
        self._corr_id = 0
        self._trades_lock = threading.Lock()
        self._trades_by_epic: Dict[str, List[Dict[str, Any]]] = {}
        self._inflight_lock = threading.Lock()
        self._inflight_ids: set[str] = set()
        self._tokens: Dict[str, str] = {}
        self._token_ts = 0.0
        self._login_jitter_done = False
        self._health = StreamHealth(str(self.base_dir), "vse_stops")
        self._backoff = ReconnectBackoff(self.reconnect_seconds, maximum_seconds=300.0)
        self._action_worker = SerialActionWorker(
            name="vse-stop-actions",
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
                    self.stderr.write(f"[stream] session error: {e}")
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
                self.stdout.write("[stream] no open VSE trades; sleeping")
            return "idle"
        if not self._ensure_tokens():
            return None
        stream_endpoint = self._get_stream_endpoint(self._tokens)
        if not stream_endpoint:
            return None

        session = CapitalStreamSession(
            name="vse-stops",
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
                    self.stderr.write(f"[stream] login failed: {e}")
                except Exception:
                    pass
                return {}

    def _ensure_tokens(self) -> bool:
        if self._tokens:
            if self.debug:
                age = int(time.time() - self._token_ts) if self._token_ts else 0
                self.stdout.write(f"[stream] using cached token headers (age={age}s)")
            return True
        if not self._login_jitter_done:
            self._login_jitter_done = True
            delay = sample_login_jitter_delay()
            if delay > 0:
                if self.debug:
                    self.stdout.write(f"[stream] startup login jitter {delay:.2f}s")
                time.sleep(delay)
        if self.debug:
            self.stdout.write("[stream] logging in for token headers")
        self._tokens = self._login_tokens()
        if not self._tokens:
            return False
        self._token_ts = time.time()
        return True

    def _invalidate_tokens(self, reason: str) -> None:
        self._tokens = {}
        self._token_ts = 0.0
        if self.debug:
            self.stdout.write(f"[stream] token headers invalidated ({reason})")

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
            stop_val = tr.get("stop")
            if stop_val is None:
                continue
            side = tr.get("side")
            if side == "long":
                px = bid
                hit = (px is not None) and (px <= float(stop_val))
            else:
                px = ofr
                hit = (px is not None) and (px >= float(stop_val))
            if hit and px is not None:
                self._trigger_stop(tr, float(px), ts_val)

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
                    "[stream] warning: >40 epics; only subscribing to first 40"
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
            return
        try:
            with open(self.open_path, "r", encoding="utf-8") as f:
                open_trades = json.load(f) or []
        except Exception:
            open_trades = []
        if not isinstance(open_trades, list):
            open_trades = []

        for rec in open_trades:
            try:
                if not isinstance(rec, dict):
                    continue
                if (rec.get("strategy") or "").strip().lower() != "volume second entry":
                    continue
                if rec.get("dry_run"):
                    continue
                if rec.get("close_pending"):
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
                direction = (rec.get("direction") or "").strip().upper()
                side = (rec.get("side") or "").strip().lower()
                if direction not in ("BUY", "SELL"):
                    if side == "long":
                        direction = "BUY"
                    elif side == "short":
                        direction = "SELL"
                if direction not in ("BUY", "SELL"):
                    continue
                if side not in ("long", "short"):
                    side = "long" if direction == "BUY" else "short"
                stop_val = rec.get("strategy_stop")
                if stop_val is None:
                    stop_val = rec.get("initial_stop")
                if stop_val is None:
                    stop_val = rec.get("stop")
                stop_val = _safe_float(stop_val)
                if stop_val is None:
                    continue
                trade_id = _trade_key_from_rec(rec, epic_key, direction)
                trades_by_epic.setdefault(epic_key, []).append(
                    {
                        "id": str(trade_id),
                        "epic": str(epic_raw),
                        "epic_key": str(epic_key),
                        "direction": direction,
                        "side": side,
                        "stop": float(stop_val),
                    }
                )
            except Exception:
                continue

        with self._trades_lock:
            self._trades_by_epic = trades_by_epic

    def _trigger_stop(
        self, trade: Dict[str, Any], price: float, ts_ms: Optional[int]
    ) -> None:
        trade_id = str(trade.get("id"))
        with self._inflight_lock:
            if trade_id in self._inflight_ids:
                return
            self._inflight_ids.add(trade_id)
        if not self._action_worker.submit(
            trade_id, self._handle_stop_hit, trade, price, ts_ms
        ):
            with self._inflight_lock:
                self._inflight_ids.discard(trade_id)

    def _handle_stop_hit(
        self, trade: Dict[str, Any], price: float, ts_ms: Optional[int]
    ) -> None:
        trade_id = str(trade.get("id"))
        epic = trade.get("epic")
        try:
            if self.dry_run:
                self.stdout.write(f"[stream] dry-run: {epic} stop hit @ {price}")
                return

            fd = self._try_lock()
            if fd is None:
                if self.debug:
                    self.stdout.write(f"[stream] lock busy; skipping stop for {epic}")
                return

            try:
                if not self._mark_stop_hit(epic, trade_id, price, ts_ms):
                    return
                args = ["--stop-only", "--force-all", "--epic", str(epic)]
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

    def _mark_stop_hit(
        self, epic: Any, trade_id: str, price: float, ts_ms: Optional[int]
    ) -> bool:
        if not os.path.exists(self.open_path):
            return False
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
                rec_dir = (rec.get("direction") or "").strip().upper()
                if rec_dir not in ("BUY", "SELL"):
                    side = (rec.get("side") or "").strip().lower()
                    if side == "long":
                        rec_dir = "BUY"
                    elif side == "short":
                        rec_dir = "SELL"
                if rec_dir not in ("BUY", "SELL"):
                    continue
                rec_key = _trade_key_from_rec(rec, rec_epic_key, rec_dir)
                if rec_key != trade_id:
                    continue
                if rec.get("dry_run") or rec.get("close_pending"):
                    return False
                rec["strategy_stop_hit"] = True
                rec["strategy_stop_hit_ts_utc"] = _utc_now_iso()
                rec["strategy_stop_hit_px"] = float(price)
                if ts_ms is not None:
                    rec["strategy_stop_hit_ts_ms"] = int(ts_ms)
                updated = True
                break
            except Exception:
                continue

        if not updated:
            return False

        # Atomic write to avoid partial updates.
        try:
            tmp = self.open_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(open_trades, f, indent=2)
            os.replace(tmp, self.open_path)
            if self.debug:
                self.stdout.write(f"[stream] marked stop hit for {epic}")
            return True
        except Exception as e:
            try:
                self.stderr.write(f"[stream] failed to write open_trades: {e}")
            except Exception:
                pass
            return False
