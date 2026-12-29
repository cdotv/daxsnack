import json
import math
import os
import time
from typing import Any, Dict, List, Optional

import requests
from django.conf import settings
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
from core.management.commands.setup_of_the_day import _load_candles_cache
from core.redis_cache import get_redis_client

DEFAULT_STREAM_ENDPOINT = "wss://api-streaming-capital.backend-capital.com/connect"
REDIS_KEY_LATEST = "open:latest"
REDIS_KEY_TS = "open:updated_ts"


def _safe_float(val: Any) -> Optional[float]:
    try:
        f = float(val)
    except Exception:
        return None
    if not math.isfinite(f):
        return None
    return f


class Command(BaseCommand):
    help = "Stream live prices for open VSE trades and publish updates for the UI."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--emit-seconds",
            type=int,
            default=1,
            help="Minimum seconds between Redis updates",
        )
        parser.add_argument(
            "--republish-seconds",
            type=int,
            default=300,
            help="Republish last snapshot interval",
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
            "--redis-ttl", type=int, default=120, help="Redis TTL for live payloads"
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        self.base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        self.open_path = os.path.join(str(self.base_dir), "data", "open_trades.json")
        self.emit_seconds = max(1, int(opts.get("emit_seconds") or 1))
        self.republish_seconds = max(30, int(opts.get("republish_seconds") or 300))
        self.refresh_seconds = max(5, int(opts.get("refresh_seconds") or 60))
        self.ping_seconds = max(60, int(opts.get("ping_seconds") or 300))
        self.reconnect_seconds = max(1, int(opts.get("reconnect_seconds") or 5))
        self.redis_ttl = max(30, int(opts.get("redis_ttl") or 120))
        self.debug = bool(opts.get("debug"))

        self._redis = get_redis_client()
        self._tokens: Dict[str, str] = {}
        self._session: Optional[CapitalStreamSession] = None
        self._corr_id = 0
        self._last_emit_ts = 0.0
        self._last_publish_ts = 0.0
        self._last_payload = ""
        self._epic_map: Dict[str, str] = {}
        self._quotes: Dict[str, Dict[str, Any]] = {}
        self._token_ts = 0.0
        self._login_jitter_done = False
        self._health = StreamHealth(str(self.base_dir), "open_trades")
        self._backoff = ReconnectBackoff(self.reconnect_seconds, maximum_seconds=300.0)
        self._publish_worker = SerialActionWorker(
            name="open-trade-publisher",
            max_pending=4,
            health=self._health,
        )
        self._publish_worker.start()

        while True:
            result: Any = None
            try:
                result = self._run_stream_session()
            except KeyboardInterrupt:
                break
            except Exception as e:
                try:
                    self.stderr.write(f"[open-stream] session error: {e}")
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
        self._publish_worker.stop()

    def _run_stream_session(self) -> Any:
        self._refresh_trades()
        if not self._epic_map:
            if self.debug:
                self.stdout.write("[open-stream] no open VSE trades; sleeping")
            return "idle"
        if not self._ensure_tokens():
            return None

        if self.debug:
            self.stdout.write("[open-stream] starting websocket")

        stream_endpoint = self._get_stream_endpoint(self._tokens)
        if not stream_endpoint:
            return None
        session = CapitalStreamSession(
            name="open-stream",
            endpoint=stream_endpoint,
            tokens=self._tokens,
            ping_seconds=self.ping_seconds,
            on_open=self._on_open,
            on_message=self._on_message,
            on_close=self._on_close,
            on_error=self._on_error,
            periodic_tasks=(
                ("refresh", self.refresh_seconds, self._refresh_session),
                (
                    "republish",
                    self.republish_seconds,
                    lambda _session: self._queue_publish(force=True),
                ),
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
                    self.stderr.write(f"[open-stream] login failed: {e}")
                except Exception:
                    pass
                return {}

    def _ensure_tokens(self) -> bool:
        if self._tokens:
            if self.debug:
                age = int(time.time() - self._token_ts) if self._token_ts else 0
                self.stdout.write(
                    f"[open-stream] using cached token headers (age={age}s)"
                )
            return True
        if not self._login_jitter_done:
            self._login_jitter_done = True
            delay = sample_login_jitter_delay()
            if delay > 0:
                if self.debug:
                    self.stdout.write(
                        f"[open-stream] startup login jitter {delay:.2f}s"
                    )
                time.sleep(delay)
        if self.debug:
            self.stdout.write("[open-stream] logging in for token headers")
        self._tokens = self._login_tokens()
        if not self._tokens:
            return False
        self._token_ts = time.time()
        return True

    def _invalidate_tokens(self, reason: str) -> None:
        self._tokens = {}
        self._token_ts = 0.0
        if self.debug:
            self.stdout.write(f"[open-stream] token headers invalidated ({reason})")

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
        epic_raw = payload.get("epic")
        if not isinstance(epic_raw, str):
            return
        epic_key = _canonical_epic(epic_raw)
        epic = self._epic_map.get(epic_key) or epic_raw
        bid = _safe_float(payload.get("bid"))
        ask = _safe_float(payload.get("ofr"))
        if bid is None and ask is None:
            return
        mid = None
        if bid is not None and ask is not None:
            mid = (bid + ask) / 2.0
        try:
            ts = payload.get("timestamp")
            ts_val = int(ts) if ts is not None else None
        except Exception:
            ts_val = None
        quote = {
            "epic": epic,
            "bid": bid,
            "ask": ask,
            "mid": mid,
            "ts": ts_val,
        }
        self._quotes[epic_key] = quote
        self._queue_publish()

    def _refresh_session(self, session: CapitalStreamSession) -> None:
        self._refresh_trades(session=session)

    def _load_open_trades(self) -> Dict[str, str]:
        epics: Dict[str, str] = {}
        try:
            if not os.path.exists(self.open_path):
                return epics
            with open(self.open_path, "r", encoding="utf-8") as f:
                data = json.load(f) or []
            if not isinstance(data, list):
                return epics
            for rec in data:
                try:
                    if (rec or {}).get("strategy") != "Volume Second Entry":
                        continue
                    if bool(rec.get("dry_run")):
                        continue
                    inst = rec.get("instrument") or {}
                    epic_raw = inst.get("epic") or rec.get("epic") or inst.get("symbol")
                    if not epic_raw:
                        continue
                    epic = str(epic_raw).strip().upper()
                    if not epic:
                        continue
                    epic_key = _canonical_epic(epic)
                    if epic_key not in epics:
                        epics[epic_key] = epic
                except Exception:
                    continue
        except Exception:
            return {}
        return epics

    def _refresh_trades(self, session: Optional[CapitalStreamSession] = None) -> None:
        new_map = self._load_open_trades()
        if new_map == self._epic_map:
            return
        removed = set(self._epic_map.keys()) - set(new_map.keys())
        added = set(new_map.keys()) - set(self._epic_map.keys())
        self._epic_map = dict(new_map)
        for k in removed:
            self._quotes.pop(k, None)
        for k in added:
            epic = self._epic_map.get(k)
            base = self._load_last_close(epic) if epic else None
            if base is not None:
                self._quotes[k] = {
                    "epic": epic,
                    "mid": base,
                    "bid": None,
                    "ask": None,
                    "ts": None,
                }
        self._seed_baseline()
        self._send_subscribe(session=session)
        self._queue_publish(force=True)

    def _queue_publish(self, force: bool = False) -> None:
        key = "republish" if force else "publish"
        self._publish_worker.submit(
            key,
            self._maybe_publish,
            force=force,
            replace_pending=True,
        )

    def _load_last_close(self, epic: Optional[str]) -> Optional[float]:
        if not epic:
            return None
        try:
            df = _load_candles_cache(epic, "DAY")
            if df is None or df.empty:
                return None
            last = _safe_float(df["close"].iloc[-1])
            return float(last) if last is not None else None
        except Exception:
            return None

    def _seed_baseline(self) -> None:
        for epic_key, epic in self._epic_map.items():
            if epic_key in self._quotes:
                continue
            base = self._load_last_close(epic)
            if base is None:
                continue
            self._quotes[epic_key] = {
                "epic": epic,
                "mid": base,
                "bid": None,
                "ask": None,
                "ts": None,
            }

    def _send_subscribe(self, session: Optional[CapitalStreamSession] = None) -> None:
        target_session = session or self._session
        if target_session is None:
            return
        if not self._epic_map:
            subscribed = target_session.subscribed_epics()
            if subscribed:
                self._ws_send(
                    {
                        "destination": "marketData.unsubscribe",
                        "correlationId": self._next_corr(),
                        "cst": self._tokens.get("CST"),
                        "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                        "payload": {"epics": sorted(subscribed)},
                    },
                    session=target_session,
                )
                target_session.replace_subscriptions(())
            target_session.close("idle_no_open_trades")
            return
        epics = list(self._epic_map.values())
        if len(epics) > 40:
            epics = epics[:40]
            if self.debug:
                self.stderr.write(
                    "[open-stream] too many epics for one session (max 40); truncating"
                )
        target = set(epics)
        subscribed = target_session.subscribed_epics()
        if subscribed == target:
            return
        if subscribed:
            self._ws_send(
                {
                    "destination": "marketData.unsubscribe",
                    "correlationId": self._next_corr(),
                    "cst": self._tokens.get("CST"),
                    "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                    "payload": {"epics": list(subscribed)},
                },
                session=session,
            )
            target_session.replace_subscriptions(())
        self._ws_send(
            {
                "destination": "marketData.subscribe",
                "correlationId": self._next_corr(),
                "cst": self._tokens.get("CST"),
                "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                "payload": {"epics": list(target)},
            },
            session=session,
        )
        target_session.replace_subscriptions(target)

    def _build_snapshot(self) -> List[Dict[str, Any]]:
        for _attempt in range(3):
            try:
                quotes = [
                    (key, dict(value or {})) for key, value in self._quotes.items()
                ]
                break
            except RuntimeError:
                continue
        else:
            # A refresh kept changing the map. The next queued publish retries.
            raise RuntimeError("live quote map changed during snapshot")
        rows: List[Dict[str, Any]] = []
        for key, quote in sorted(quotes, key=lambda item: item[0]):
            epic = quote.get("epic")
            if not epic:
                continue
            row = {"epic": epic}
            if quote.get("bid") is not None:
                row["bid"] = quote.get("bid")
            if quote.get("ask") is not None:
                row["ask"] = quote.get("ask")
            if quote.get("mid") is not None:
                row["mid"] = quote.get("mid")
            if quote.get("ts") is not None:
                row["ts"] = quote.get("ts")
            rows.append(row)
        return rows

    def _maybe_publish(self, force: bool = False) -> None:
        now = time.time()
        if not force and (now - self._last_emit_ts) < self.emit_seconds:
            return
        snapshot = self._build_snapshot()
        payload = json.dumps(snapshot, separators=(",", ":"))
        if (
            (not force)
            and payload == self._last_payload
            and (now - self._last_publish_ts) < self.republish_seconds
        ):
            return
        self._last_payload = payload
        self._last_emit_ts = now
        self._last_publish_ts = now
        try:
            self._redis.set(REDIS_KEY_LATEST, payload, ex=self.redis_ttl)
            self._redis.set(REDIS_KEY_TS, str(int(now)), ex=self.redis_ttl)
        except Exception:
            pass
