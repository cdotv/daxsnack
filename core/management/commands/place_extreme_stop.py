import os
import json
from typing import Any, Dict, Optional

from django.core.management.base import BaseCommand
from django.core.management import call_command
from django.conf import settings

from core.capital_auth import get_token_headers_with_retry
from core.management.commands.setup_of_the_day import fetch_last_n_day_candles


class Command(BaseCommand):
    help = "Place a MARKET trade with the stop at today's daily extreme (low for LONG, high for SHORT)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--epic", required=True, help="EPIC to trade (e.g., BTCUSD)"
        )
        parser.add_argument("--side", choices=["LONG", "SHORT"], default="LONG")
        parser.add_argument(
            "--risk-pct",
            type=float,
            default=None,
            help="Optional risk override (capped by policy)",
        )
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        epic = str(opts.get("epic") or "").strip()
        side = str(opts.get("side") or "LONG").upper()
        risk_pct = opts.get("risk_pct", None)
        dry = bool(opts.get("dry_run"))
        debug = bool(opts.get("debug"))
        if not epic:
            self.stderr.write("Missing --epic")
            return

        # Fetch last daily candle to compute extreme
        try:
            headers = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception as e:
            self.stderr.write(f"Login failed: {e}")
            return
        try:
            df = fetch_last_n_day_candles(
                epic=epic, token_headers=headers, max_n=1, debug=debug
            )
        except Exception as e:
            self.stderr.write(f"Failed to fetch daily candle: {e}")
            return
        if df is None or df.empty:
            self.stderr.write("No daily candle data; cannot compute stop.")
            return
        try:
            hi = float(df["high"].iloc[-1])
            lo = float(df["low"].iloc[-1])
        except Exception:
            self.stderr.write("Missing high/low in daily candle; cannot compute stop.")
            return
        stop = float(lo) if side == "LONG" else float(hi)

        # Build a minimal setup payload pointing to the computed stop
        best: Dict[str, Any] = {
            "instrument": {
                "symbol": epic,
                "name": epic,
                "epic": epic,
            },
            "strategy": "Volume Second Entry",
            "side": side,
            "entry": None,  # MARKET order will fetch current reference price
            "stop": float(stop),
            "raw": {
                "risk_pct": (
                    float(risk_pct) if isinstance(risk_pct, (int, float)) else None
                ),
            },
        }
        payload = {"best": best}

        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        tmp_path = os.path.join(str(base_dir), "data", f"tmp_setup_extreme_{epic}.json")
        os.makedirs(os.path.dirname(tmp_path), exist_ok=True)
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
        except Exception as e:
            self.stderr.write(f"Failed to write {tmp_path}: {e}")
            return

        # Delegate to execute_setup which applies all risk rules and caps
        kwargs = dict(setup_path=tmp_path, market=True, dry_run=dry, debug=debug)
        if risk_pct is not None:
            kwargs["risk_pct"] = float(risk_pct)
        call_command("execute_setup", **kwargs)
