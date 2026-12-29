import os
import builtins
from io import StringIO
from typing import Optional

from django.core.management.base import BaseCommand
from django.core.management import call_command


class Command(BaseCommand):
    help = (
        "Generate today's Setup of the Day and automatically execute a demo trade "
        "for Volume Second Entry if found. Combines setup_of_the_day + auto_execute_setup."
    )
    requires_system_checks = []

    def add_arguments(self, parser):
        # Generation parameters
        parser.add_argument("--fetch-max", type=int, default=150)
        parser.add_argument("--capital", type=float, default=10000.0)
        parser.add_argument(
            "--universe",
            type=str,
            default="",
            help=(
                "Filter instruments by substring of symbol, name, or epic. "
                "Supports multiple terms via comma or '|' (e.g. 'US Cocoa,EURUSD|BTC')."
            ),
        )
        parser.add_argument(
            "--use-instrument-gate",
            action="store_true",
            help="Filter setup candidates using the instrument gate file.",
        )
        parser.add_argument(
            "--instrument-gate-path",
            default="data/instrument_gate.json",
            help="Path to instrument gate JSON (used with --use-instrument-gate).",
        )
        parser.add_argument(
            "--next-day-touch",
            action="store_true",
            help="Generate next-day VSE watchlist items only (no auto-execution; side and entries are streamed).",
        )

        # Email policy during generation
        parser.add_argument(
            "--email",
            choices=["none", "owner", "subscribers"],
            default="subscribers",
            help="Who to email when generating setup: subscribers (default), owner, or none.",
        )
        parser.add_argument(
            "--notify",
            default=None,
            help="Override recipient when --email owner is used",
        )

        # Execution parameters
        parser.add_argument(
            "--risk-pct",
            type=float,
            default=None,
            help="Optional risk override; otherwise strategy default is used",
        )
        parser.add_argument(
            "--limit", action="store_true", help="Use LIMIT at entry instead of MARKET"
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview only; do not place an order or write files",
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        fetch_max = int(opts.get("fetch_max"))
        capital = float(opts.get("capital"))
        universe = (opts.get("universe") or "").strip()
        use_instrument_gate = bool(opts.get("use_instrument_gate"))
        instrument_gate_path = (
            opts.get("instrument_gate_path") or "data/instrument_gate.json"
        )
        email_mode = opts.get("email") or "none"
        notify = opts.get("notify")
        risk_pct = opts.get("risk_pct", None)
        limit = bool(opts.get("limit"))
        dry = bool(opts.get("dry_run"))
        debug = bool(opts.get("debug"))
        next_day_touch = bool(opts.get("next_day_touch"))

        # Special dry-run mode: compute setup using setup_of_the_day
        # but prevent any file writes (including JSON) and skip execution/emails.
        if dry:
            os.environ["SETUP_NO_EMAILS"] = "1"
            self.stdout.write(
                self.style.WARNING(
                    "Generating Setup of the Day (dry-run: no files will be written, no trade executed; preview only) ..."
                )
            )
            try:
                kwargs = dict(
                    fetch_max=fetch_max, capital=capital, debug=debug, preview_only=True
                )
                if universe:
                    kwargs["universe"] = universe
                if use_instrument_gate:
                    kwargs["use_instrument_gate"] = True
                    kwargs["instrument_gate_path"] = instrument_gate_path
                if next_day_touch:
                    kwargs["next_day_touch"] = True
                if email_mode == "owner":
                    kwargs["send_email"] = True
                    if notify:
                        kwargs["notify"] = notify

                real_open = builtins.open

                def open_no_writes(file, mode="r", *args, **kwargs):
                    m = str(mode)
                    if "w" in m or "a" in m or "+" in m:
                        return StringIO()
                    return real_open(file, mode, *args, **kwargs)

                builtins.open = open_no_writes
                try:
                    call_command("setup_of_the_day", **kwargs)
                finally:
                    builtins.open = real_open
            except Exception as e:
                self.stderr.write(f"setup_of_the_day (dry-run) failed: {e}")
            return

        # Step 1: Generate setup (suppress subscriber emails now to reflect execution outcome later)
        suppress_now = email_mode == "subscribers" or email_mode == "none"
        if suppress_now:
            os.environ["SETUP_NO_EMAILS"] = "1"
        else:
            os.environ.pop("SETUP_NO_EMAILS", None)

        self.stdout.write(self.style.WARNING("Generating Setup of the Day ..."))
        try:
            kwargs = dict(fetch_max=fetch_max, capital=capital, debug=debug)
            if universe:
                kwargs["universe"] = universe
            if use_instrument_gate:
                kwargs["use_instrument_gate"] = True
                kwargs["instrument_gate_path"] = instrument_gate_path
            if next_day_touch:
                kwargs["next_day_touch"] = True
            if email_mode == "owner":
                kwargs["send_email"] = True
                if notify:
                    kwargs["notify"] = notify
            call_command("setup_of_the_day", **kwargs)
        except Exception as e:
            self.stderr.write(f"setup_of_the_day failed: {e}")
            return

        if next_day_touch:
            self.stdout.write(
                self.style.WARNING(
                    "next-day-touch mode: skipping auto execution and subscriber emails."
                )
            )
            return

        # Execute trade for Volume Second Entry
        self.stdout.write(
            self.style.WARNING("Executing Volume Second Entry trade if present ...")
        )
        try:
            kwargs2 = dict(market=(not limit), dry_run=dry, debug=debug)
            if risk_pct is not None:
                kwargs2["risk_pct"] = float(risk_pct)
            if universe:
                kwargs2["universe"] = (
                    universe  # NEW: thread filter to auto_execute_setup as well
                )
            call_command("auto_execute_setup", **kwargs2)
        except Exception as e:
            self.stderr.write(f"auto_execute_setup failed: {e}")

        # Step 3: If subscribers should be emailed, send them now using the already-generated files
        if email_mode == "subscribers":
            try:
                os.environ.pop("SETUP_NO_EMAILS", None)
            except Exception:
                pass
            self.stdout.write(
                self.style.WARNING("Emailing subscribers with final setups ...")
            )
            try:
                call_command("setup_of_the_day", emails_only=True, debug=debug)
            except Exception as e:
                self.stderr.write(f"emails-only send failed: {e}")
