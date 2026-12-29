import json
import os
import time
import tempfile
import fcntl
from datetime import datetime, timezone as _tz
from typing import Dict, Any, List

from django.core.management.base import BaseCommand
from django.conf import settings

from core.capital_auth import (
    get_token_headers,
    get_token_headers_with_retry,
    CAPITAL_BASE,
)
from decouple import config as dconfig
from core.capital_account import AccountDataError, fetch_account_funds


def _atomic_json(path: str, payload: Any) -> None:
    fd, temporary_path = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".account-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(payload, output, indent=2, allow_nan=False)
        os.replace(temporary_path, path)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)


class Command(BaseCommand):
    help = "Fetch current account equity from Capital.com and update data/account_snapshot.json and history."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        debug = bool(opts.get("debug"))

        headers = opts.get("token_headers")
        if headers is None:
            try:
                headers = get_token_headers_with_retry(
                    debug=debug, retries=3, base_delay=0.7
                )
            except Exception:
                try:
                    headers = get_token_headers(debug=debug)
                except Exception as e:
                    self.stderr.write(f"Login failed: {e}")
                    return

        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        hist_path = os.path.join(str(base_dir), "data", "account_history.json")
        snap_path = os.path.join(str(base_dir), "data", "account_snapshot.json")
        os.makedirs(os.path.dirname(hist_path), exist_ok=True)

        hdrs = dict(headers)
        api_key = dconfig("CAPITAL_API_KEY", default=None)
        if api_key:
            hdrs["X-CAP-API-KEY"] = api_key
        status_path = os.path.join(str(base_dir), "data", "account_data_status.json")
        try:
            funds = fetch_account_funds(CAPITAL_BASE, hdrs)
        except AccountDataError as exc:
            _atomic_json(
                status_path,
                {"ts": int(time.time()), "status": "unavailable", "reason": exc.reason},
            )
            self.stderr.write(
                f"Broker account data could not be verified ({exc.reason}); snapshot and history unchanged."
            )
            return
        # Cron and post-trade refreshes share this writer. Lock only the local
        # read/modify/write step, never the broker requests.
        with open(
            os.path.join(str(base_dir), "data", ".lock_account_snapshot"),
            "a",
            encoding="utf-8",
        ) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._store_snapshot_locked(base_dir, funds)

    def _store_snapshot_locked(self, base_dir, funds):
        equity = funds.equity
        hist_path = os.path.join(str(base_dir), "data", "account_history.json")
        snap_path = os.path.join(str(base_dir), "data", "account_snapshot.json")
        status_path = os.path.join(str(base_dir), "data", "account_data_status.json")

        # Load history and compute deltas relative to previous and first
        history: List[Dict[str, Any]] = []
        if os.path.exists(hist_path):
            try:
                with open(hist_path, "r", encoding="utf-8") as hf:
                    history = json.load(hf) or []
                if not isinstance(history, list):
                    raise ValueError("history is not a list")
            except (OSError, ValueError, TypeError):
                self.stderr.write(
                    "Invalid account history; snapshot and history unchanged."
                )
                return

        prev_val = None
        first_val = None
        if history:
            try:
                prev_val = float((history[-1] or {}).get("equity"))
            except Exception:
                prev_val = None
            try:
                first_val = float((history[0] or {}).get("equity"))
            except Exception:
                first_val = None

        delta_eur = None
        delta_pct = None
        if prev_val is not None and prev_val > 0:
            delta_eur = equity - prev_val
            delta_pct = (delta_eur / prev_val) * 100.0

        total_delta_eur = None
        total_delta_pct = None
        if first_val is not None and first_val > 0:
            total_delta_eur = equity - first_val
            total_delta_pct = (total_delta_eur / first_val) * 100.0

        # Append current sample
        now_ts = int(time.time())
        history.append({"ts": now_ts, "equity": equity})

        # Preserve an anchor entry (default: 2025-09-01 with €100,000)
        # Optional override: data/account_anchor.json with {"ts": <int>, "equity": <float>}
        # Use UTC for the anchor timestamp
        anchor_ts = int(datetime(2025, 9, 1, 0, 0, 0, tzinfo=_tz.utc).timestamp())
        anchor_eq = 100000.0
        try:
            anchor_path = os.path.join(str(base_dir), "data", "account_anchor.json")
            if os.path.exists(anchor_path):
                with open(anchor_path, "r", encoding="utf-8") as af:
                    aj = json.load(af) or {}
                ts0 = aj.get("ts")
                eq0 = aj.get("equity")
                if isinstance(ts0, (int, float)) and isinstance(eq0, (int, float)):
                    anchor_ts = int(ts0)
                    anchor_eq = float(eq0)
        except Exception:
            pass

        # Normalize rows and ensure a single anchor exists
        rows = []
        for it in history:
            try:
                ts = int((it or {}).get("ts"))
                eq = float((it or {}).get("equity"))
                rows.append({"ts": ts, "equity": eq})
            except Exception:
                continue
        rows.sort(key=lambda r: int(r["ts"]))

        # Ensure one anchor row present
        have_anchor = False
        anchor_row = None
        for r in rows:
            if r.get("ts") == anchor_ts:
                have_anchor = True
                anchor_row = {
                    "ts": anchor_ts,
                    "equity": float(r.get("equity", anchor_eq)),
                }
                break
        if not have_anchor:
            anchor_row = {"ts": anchor_ts, "equity": float(anchor_eq)}
            rows.append(dict(anchor_row))
            rows.sort(key=lambda r: int(r["ts"]))

        # Keep anchor + last 365 non-anchor samples
        non_anchor = [r for r in rows if int(r.get("ts")) != anchor_ts]
        non_anchor = non_anchor[-365:]
        history = [anchor_row] + non_anchor
        try:
            _atomic_json(hist_path, history)
        except OSError:
            self.stderr.write("Could not persist account history; snapshot unchanged.")
            return

        # Write snapshot
        snap = {
            "ts": int(time.time()),
            "equity": equity,
            "delta_eur": delta_eur,
            "delta_pct": delta_pct,
            "total_delta_eur": total_delta_eur,
            "total_delta_pct": total_delta_pct,
            "account_id": funds.account_id,
            "currency": funds.currency,
        }
        try:
            _atomic_json(snap_path, snap)
            _atomic_json(status_path, {"ts": snap["ts"], "status": "ok"})
            self.stdout.write(
                self.style.SUCCESS(
                    f"Account snapshot updated → {snap_path} (equity={equity:.2f})"
                )
            )
        except Exception as e:
            self.stderr.write(f"Failed to write snapshot: {e}")
