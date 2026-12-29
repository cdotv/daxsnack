import json
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import requests
from django.conf import settings
from django.core.management.base import BaseCommand

from core.benchmark_catalog import BENCHMARK_ANCHOR_DATE, BENCHMARKS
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
from core.management.commands.setup_of_the_day import (
    _load_candles_cache,
    _parse_prices_to_df,
    _save_candles_cache,
)
from core.redis_cache import get_redis_client

DEFAULT_STREAM_ENDPOINT = "wss://api-streaming-capital.backend-capital.com/connect"
REDIS_KEY_LATEST = "bench:latest"
REDIS_KEY_TS = "bench:updated_ts"

ANCHOR_DATE = BENCHMARK_ANCHOR_DATE


def _safe_float(val: Any) -> Optional[float]:
    try:
        f = float(val)
    except Exception:
        return None
    if not math.isfinite(f):
        return None
    return f


def _account_total_delta_pct(base_dir: str) -> Optional[float]:
    snap_path = os.path.join(base_dir, "data", "account_snapshot.json")
    try:
        if os.path.exists(snap_path):
            with open(snap_path, "r", encoding="utf-8") as sf:
                snap = json.load(sf) or {}
            val = _safe_float(snap.get("total_delta_pct"))
            if val is not None:
                return float(val)
    except Exception:
        pass

    hist_path = os.path.join(base_dir, "data", "account_history.json")
    try:
        if not os.path.exists(hist_path):
            return None
        with open(hist_path, "r", encoding="utf-8") as hf:
            hist = json.load(hf) or []
        if not isinstance(hist, list) or not hist:
            return None
        rows = []
        for it in hist:
            try:
                ts = int((it or {}).get("ts"))
                eq = float((it or {}).get("equity"))
                rows.append((ts, eq))
            except Exception:
                continue
        if not rows:
            return None
        rows.sort(key=lambda x: x[0])
        anchor_ts = int(ANCHOR_DATE.timestamp())
        base = None
        for ts, eq in rows:
            if ts >= anchor_ts:
                base = (ts, eq)
                break
        if base is None:
            base = rows[0]
        cur = rows[-1]
        if base[1] and base[1] > 0:
            return ((cur[1] - base[1]) / base[1]) * 100.0
    except Exception:
        return None
    return None


class Command(BaseCommand):
    help = "Stream benchmark prices and publish live comparison data into Redis."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument(
            "--emit-seconds",
            type=int,
            default=1,
            help="Minimum seconds between Redis updates",
        )
        parser.add_argument(
            "--emit-min-change",
            type=float,
            default=0.01,
            help="Minimum pct change to publish",
        )
        parser.add_argument(
            "--republish-seconds",
            type=int,
            default=300,
            help="Republish last snapshot interval",
        )
        parser.add_argument(
            "--equity-refresh-seconds",
            type=int,
            default=60,
            help="Refresh daxsnack equity interval",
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
            "--redis-ttl", type=int, default=600, help="Redis TTL for live payloads"
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        self.base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        self.emit_seconds = max(1, int(opts.get("emit_seconds") or 1))
        self.emit_min_change = float(opts.get("emit_min_change") or 0.0)
        self.republish_seconds = max(30, int(opts.get("republish_seconds") or 300))
        self.equity_refresh_seconds = max(
            10, int(opts.get("equity_refresh_seconds") or 60)
        )
        self.ping_seconds = max(60, int(opts.get("ping_seconds") or 300))
        self.reconnect_seconds = max(1, int(opts.get("reconnect_seconds") or 5))
        self.redis_ttl = max(60, int(opts.get("redis_ttl") or 600))
        self.debug = bool(opts.get("debug"))

        self._benchmarks = []
        self._bench_by_epic: Dict[str, Dict[str, Any]] = {}
        for epic, label in BENCHMARKS:
            ep_key = _canonical_epic(epic)
            self._bench_by_epic[ep_key] = {"epic": epic, "label": label, "key": ep_key}
            self._benchmarks.append(ep_key)

        self._base_prices: Dict[str, float] = {}
        for epic_key in self._benchmarks:
            base = self._load_base_price(epic_key)
            if base is not None:
                self._base_prices[epic_key] = float(base)
                if self.debug:
                    self.stdout.write(f"[bench] base {epic_key} = {base}")

        self._redis = get_redis_client()
        self._tokens: Dict[str, str] = {}
        self._session: Optional[CapitalStreamSession] = None
        self._corr_id = 0
        self._last_emit_ts = 0.0
        self._last_sent: Dict[str, float] = {}
        self._last_prices: Dict[str, float] = {}
        self._bench_pcts: Dict[str, float] = {}
        self._daxsnack_pct: Optional[float] = _account_total_delta_pct(self.base_dir)
        self._publish_lock = threading.Lock()
        self._token_ts = 0.0
        self._login_jitter_done = False
        self._health = StreamHealth(str(self.base_dir), "benchmarks")
        self._backoff = ReconnectBackoff(self.reconnect_seconds, maximum_seconds=300.0)
        self._publish_worker = SerialActionWorker(
            name="benchmark-publisher",
            max_pending=4,
            health=self._health,
        )
        self._publish_worker.start()

        # Seed baseline snapshot from cached daily closes so the list renders
        # even before any live ticks arrive.
        self._seed_baseline()
        self._queue_publish(force=True)

        while True:
            result: Optional[CapitalStreamSession] = None
            try:
                result = self._run_stream_session()
            except KeyboardInterrupt:
                break
            except Exception as e:
                try:
                    self.stderr.write(f"[bench] session error: {e}")
                except Exception:
                    pass
            delay = wait_for_reconnect(
                self._health,
                self._backoff,
                stable=bool(result and result.was_stable),
                reason=(
                    "websocket_closed" if result is not None else "session_start_failed"
                ),
            )
            time.sleep(delay)
        self._publish_worker.stop()

    def _load_base_price(self, epic: str) -> Optional[float]:
        try:
            df = _load_candles_cache(epic, "DAY")
            if df is None or df.empty:
                return None
            df2 = df[
                (df.index >= ANCHOR_DATE) & (df.index < ANCHOR_DATE + timedelta(days=7))
            ]
            if df2.empty:
                return None
            base = _safe_float(df2["close"].iloc[0])
            return float(base) if base is not None and base > 0 else None
        except Exception:
            return None

    def _load_last_close(self, epic: str) -> Optional[float]:
        try:
            df = _load_candles_cache(epic, "DAY")
            if df is None or df.empty:
                return None
            last = _safe_float(df["close"].iloc[-1])
            return float(last) if last is not None else None
        except Exception:
            return None

    def _run_stream_session(self) -> Optional[CapitalStreamSession]:
        if not self._ensure_tokens():
            return None
        self._bootstrap_missing_history()
        if not self._tokens:
            return None
        if self.debug:
            self.stdout.write("[bench] starting websocket")

        stream_endpoint = self._get_stream_endpoint(self._tokens)
        if not stream_endpoint:
            return None

        session = CapitalStreamSession(
            name="bench",
            endpoint=stream_endpoint,
            tokens=self._tokens,
            ping_seconds=self.ping_seconds,
            on_open=self._on_open,
            on_message=self._on_message,
            on_close=self._on_close,
            on_error=self._on_error,
            periodic_tasks=(
                ("equity", self.equity_refresh_seconds, self._refresh_equity),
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
                    self.stderr.write(f"[bench] login failed: {e}")
                except Exception:
                    pass
                return {}

    def _bootstrap_missing_history(self) -> None:
        """Fetch daily history for newly added benchmarks before subscribing."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        updated = False
        for epic_key in self._benchmarks:
            if epic_key in self._base_prices:
                continue
            epic = self._bench_by_epic[epic_key]["epic"]
            try:
                start = ANCHOR_DATE
                # Keep each page below the API's 1,000-candle limit, including
                # seven-day markets, even after the anchor is several years old.
                while start < now:
                    end = min(start + timedelta(days=900), now)
                    for attempt in range(3):
                        time.sleep(0.2)
                        response = requests.get(
                            f"{CAPITAL_BASE}/api/v1/prices/{epic}",
                            headers=self._tokens,
                            params={
                                "resolution": "DAY",
                                "max": 1000,
                                "from": start.strftime("%Y-%m-%dT%H:%M:%S"),
                                "to": end.strftime("%Y-%m-%dT%H:%M:%S"),
                            },
                            timeout=30,
                        )
                        if response.status_code in (401, 403):
                            self._invalidate_tokens("benchmark history auth failed")
                            return
                        if response.status_code not in (429, 500, 502, 503, 504):
                            break
                        if attempt < 2:
                            time.sleep(1.0 * (2**attempt))
                    response.raise_for_status()
                    frame = _parse_prices_to_df(
                        (response.json() or {}).get("prices") or []
                    )
                    _save_candles_cache(epic_key, frame, "DAY", debug=self.debug)
                    start = end
                base = self._load_base_price(epic_key)
                if base is None:
                    self.stderr.write(f"[bench] {epic}: no price at comparison start")
                    continue
                self._base_prices[epic_key] = base
                updated = True
            except Exception as e:
                self.stderr.write(f"[bench] history unavailable for {epic}: {e}")
        if updated:
            self._seed_baseline()
            self._queue_publish(force=True)

    def _ensure_tokens(self) -> bool:
        if self._tokens:
            if self.debug:
                age = int(time.time() - self._token_ts) if self._token_ts else 0
                self.stdout.write(f"[bench] using cached token headers (age={age}s)")
            return True
        if not self._login_jitter_done:
            self._login_jitter_done = True
            delay = sample_login_jitter_delay()
            if delay > 0:
                if self.debug:
                    self.stdout.write(f"[bench] startup login jitter {delay:.2f}s")
                time.sleep(delay)
        if self.debug:
            self.stdout.write("[bench] logging in for token headers")
        self._tokens = self._login_tokens()
        if not self._tokens:
            return False
        self._token_ts = time.time()
        return True

    def _invalidate_tokens(self, reason: str) -> None:
        self._tokens = {}
        self._token_ts = 0.0
        if self.debug:
            self.stdout.write(f"[bench] token headers invalidated ({reason})")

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
        if epic_key not in self._bench_by_epic:
            return
        bid = _safe_float(payload.get("bid"))
        ofr = _safe_float(payload.get("ofr"))
        if bid is None and ofr is None:
            return
        price = None
        if bid is not None and ofr is not None:
            price = (float(bid) + float(ofr)) / 2.0
        elif bid is not None:
            price = float(bid)
        else:
            price = float(ofr)
        self._last_prices[epic_key] = float(price)

        base = self._base_prices.get(epic_key)
        if base is None or not (base > 0):
            return
        pct = ((float(price) / float(base)) - 1.0) * 100.0
        self._bench_pcts[epic_key] = float(pct)
        self._queue_publish()

    def _send_subscribe(self, session: Optional[CapitalStreamSession] = None) -> None:
        epics = [self._bench_by_epic[k]["epic"] for k in self._benchmarks]
        if not epics:
            return
        if len(epics) > 40:
            epics = epics[:40]
            try:
                self.stderr.write(
                    "[bench] warning: >40 epics; only subscribing to first 40"
                )
            except Exception:
                pass
        self._ws_send(
            {
                "destination": "marketData.subscribe",
                "correlationId": self._next_corr(),
                "cst": self._tokens.get("CST"),
                "securityToken": self._tokens.get("X-SECURITY-TOKEN"),
                "payload": {"epics": epics},
            },
            session=session,
        )
        target_session = session or self._session
        if target_session is not None:
            target_session.replace_subscriptions(epics)

    def _refresh_equity(self, session: CapitalStreamSession) -> None:
        val = _account_total_delta_pct(self.base_dir)
        if val is not None:
            self._daxsnack_pct = float(val)
            self._queue_publish()

    def _queue_publish(self, force: bool = False) -> None:
        key = "republish" if force else "publish"
        self._publish_worker.submit(
            key,
            self._maybe_publish,
            force=force,
            replace_pending=True,
        )

    def _seed_baseline(self) -> None:
        for epic_key in self._benchmarks:
            base = self._base_prices.get(epic_key)
            if base is None or not (base > 0):
                continue
            last = self._load_last_close(epic_key)
            if last is None:
                continue
            pct = ((float(last) / float(base)) - 1.0) * 100.0
            self._bench_pcts[epic_key] = float(pct)

    def _maybe_publish(self, force: bool = False) -> None:
        with self._publish_lock:
            now = time.time()
            if (not force) and (now - self._last_emit_ts) < float(self.emit_seconds):
                return

            items = []
            if isinstance(self._daxsnack_pct, (int, float)) and math.isfinite(
                float(self._daxsnack_pct)
            ):
                items.append(
                    {
                        "key": "daxsnack",
                        "label": "daxsnack",
                        "pct": float(self._daxsnack_pct),
                    }
                )
            for epic_key in self._benchmarks:
                pct = self._bench_pcts.get(epic_key)
                if pct is None or not math.isfinite(float(pct)):
                    continue
                meta = self._bench_by_epic.get(epic_key) or {}
                items.append(
                    {
                        "key": meta.get("key") or epic_key,
                        "label": meta.get("label") or epic_key,
                        "pct": float(pct),
                    }
                )

            if not items:
                return

            items.sort(key=lambda x: float(x.get("pct") or 0.0), reverse=True)

            if (not force) and self.emit_min_change > 0 and self._last_sent:
                changed = False
                for it in items:
                    try:
                        key = str(it.get("key"))
                        pct = float(it.get("pct"))
                        prev = self._last_sent.get(key)
                        if prev is None or abs(pct - prev) >= float(
                            self.emit_min_change
                        ):
                            changed = True
                            break
                    except Exception:
                        continue
                if not changed:
                    return

            payload = json.dumps(items, separators=(",", ":"))
            try:
                self._redis.set(REDIS_KEY_LATEST, payload, ex=self.redis_ttl)
                self._redis.set(REDIS_KEY_TS, str(int(now)), ex=self.redis_ttl)
            except Exception:
                return

            self._last_emit_ts = now
            self._last_sent = {
                str(it.get("key")): float(it.get("pct") or 0.0) for it in items
            }
