import os
import json
from typing import Any, Dict, Optional

from django.core.management.base import BaseCommand
from django.conf import settings

from core.capital_auth import get_token_headers_with_retry
from decouple import config as dconfig


def _load_open_trades(base_dir: str) -> list[dict]:
    path = os.path.join(str(base_dir), "data", "open_trades.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            rows = json.load(f) or []
        return rows if isinstance(rows, list) else []
    except Exception:
        return []


def _save_open_trades(base_dir: str, rows: list[dict]) -> bool:
    try:
        path = os.path.join(str(base_dir), "data", "open_trades.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=2)
        return True
    except Exception:
        return False


class Command(BaseCommand):
    help = "One-off: update the stop level for an open position on Capital.com (demo/live)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--epic",
            required=True,
            help="EPIC of the open position (e.g., US500, DE40)",
        )
        parser.add_argument(
            "--stop", type=float, required=True, help="New stop level (price)"
        )
        parser.add_argument(
            "--deal-id",
            default=None,
            help="Override dealId; otherwise use open_trades.json",
        )
        parser.add_argument(
            "--direction", default=None, help="BUY/SELL (optional, improves matching)"
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="Preview only; do not call the API"
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        epic = (opts.get("epic") or "").strip().upper()
        new_stop = float(opts.get("stop"))
        deal_id_opt = opts.get("deal_id")
        direction_opt = (opts.get("direction") or "").strip().upper() or None
        dry = bool(opts.get("dry_run"))
        debug = bool(opts.get("debug"))

        if not epic:
            self.stderr.write("Missing --epic")
            return

        # Prepare headers with retry + API key
        try:
            headers = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception as e:
            self.stderr.write(f"Login failed: {e}")
            return
        api_key = dconfig("CAPITAL_API_KEY", default=None)
        if api_key:
            headers["X-CAP-API-KEY"] = api_key
        headers.setdefault("Accept", "application/json")
        headers.setdefault("Content-Type", "application/json")

        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()

        # Build a minimal trade record for the helper
        rec: Dict[str, Any] = {"epic": epic}
        if direction_opt:
            rec["direction"] = direction_opt

        # Attempt to source dealId from CLI override or open_trades.json
        deal_id = None
        if isinstance(deal_id_opt, str) and deal_id_opt.strip():
            deal_id = deal_id_opt.strip()
        else:
            # Try from open_trades.json
            rows = _load_open_trades(base_dir)

            # Prefer entries with a real deal id (not local-*) and matching epic
            def _is_real_id(s: Optional[str]) -> bool:
                return isinstance(s, str) and s and not s.startswith("local-")

            chosen: Optional[Dict[str, Any]] = None
            for r in rows:
                try:
                    if (r or {}).get("epic") != epic:
                        continue
                    if direction_opt:
                        d0 = (r.get("direction") or "").strip().upper()
                        if d0 != direction_opt:
                            continue
                    if _is_real_id(r.get("id")):
                        chosen = r
                        break
                    # fallback to any matching record
                    if chosen is None:
                        chosen = r
                except Exception:
                    continue
            if chosen is not None:
                rec.setdefault(
                    "direction", (chosen.get("direction") or "").strip().upper()
                )
                deal_id = chosen.get("id")
                # If record has a current stop, keep it for logging and local persistence
                try:
                    rec["stop"] = (
                        float(chosen.get("stop"))
                        if chosen.get("stop") is not None
                        else None
                    )
                except Exception:
                    rec["stop"] = None

        if not (
            isinstance(deal_id, str) and deal_id and not deal_id.startswith("local-")
        ):
            self.stderr.write(
                "Could not resolve a broker dealId. Provide --deal-id or ensure open_trades.json contains a real id."
            )
            return
        rec["id"] = deal_id

        if dry:
            self.stdout.write(
                self.style.WARNING(
                    f"DRY RUN → would update stop for {epic} dealId={deal_id} to {new_stop}"
                )
            )
            return

        # Reuse monitor helper for stop update; import locally to avoid circulars on Django load
        try:
            from core.management.commands.monitor_vse_exits import Command as _Mon
        except Exception as e:
            self.stderr.write(f"Internal import failed: {e}")
            return

        ok = False
        try:
            ok = _Mon()._update_trailing_stop(rec, float(new_stop), headers, debug)
        except Exception as e:
            self.stderr.write(f"Update failed: {e}")
            ok = False

        if not ok:
            self.stderr.write(
                "Stop update was not accepted by the broker (see debug logs for details)."
            )
            return

        # Persist local stop so UI reflects the change immediately
        rows = _load_open_trades(base_dir)
        changed = False
        for r in rows:
            if (r or {}).get("epic") == epic and (
                (r.get("id") or "") == deal_id or deal_id_opt is not None
            ):
                r["stop"] = float(new_stop)
                r["trailing_last_updated"] = float(new_stop)
                changed = True
        if changed:
            if _save_open_trades(base_dir, rows):
                self.stdout.write(self.style.SUCCESS("Local open_trades.json updated."))
        self.stdout.write(
            self.style.SUCCESS(
                f"Stop updated on broker for {epic} (dealId={deal_id}) to {new_stop}"
            )
        )
