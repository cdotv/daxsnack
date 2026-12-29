import json
import os
import re
from typing import Any, Dict, Optional, List

from core.input_validation import data_file, instrument_code
from django.core.management.base import BaseCommand
from django.core.management import call_command
from django.conf import settings


def _read_setup(path: str) -> Optional[Dict[str, Any]]:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        return None
    return None


def _parse_universe_terms(s: Optional[str]) -> List[str]:
    s = (s or "").strip()
    if not s:
        return []
    parts = re.split(r"[|,]", s)
    return [p.strip() for p in parts if p.strip()]


def _matches_universe(
    symbol: Optional[str], name: Optional[str], epic: Optional[str], terms: List[str]
) -> bool:
    if not terms:
        return True
    pool = []
    if symbol:
        pool.append(str(symbol))
    if name:
        pool.append(str(name))
    if epic:
        pool.append(str(epic))
    low = [p.lower() for p in pool]
    for t in terms:
        tl = t.lower()
        if any(tl in f for f in low):
            return True
    return False


def _is_tradeable_vse(c: Dict[str, Any]) -> bool:
    if not isinstance(c, dict):
        return False
    if (c.get("strategy") or "").strip() != "Volume Second Entry":
        return False
    inst = c.get("instrument") or {}
    if not inst.get("epic"):
        return False
    if c.get("side") is None or c.get("stop") is None:
        return False
    return True


class Command(BaseCommand):
    help = (
        "Automatically execute demo trades on Capital.com for today's Setups of the Day, "
        "restricted to 'Volume Second Entry'. Reads data/setup_of_the_day.json and submits "
        "MARKET orders via the execute_setup command."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--setup-path",
            default=None,
            help="Path to setup_of_the_day.json (defaults to BASE_DIR/data/setup_of_the_day.json)",
        )
        parser.add_argument(
            "--universe",
            type=str,
            default="",
            help="Filter by substrings of symbol, name, or epic (comma or '|' separated, e.g. 'EURUSD,BTC|US Cocoa').",
        )
        parser.add_argument(
            "--risk-pct",
            type=float,
            default=None,
            help="Override risk per trade fraction. If omitted, uses strategy default (e.g., VSE=0.01).",
        )
        parser.add_argument(
            "--market",
            action="store_true",
            default=True,
            help="Place a MARKET order (recommended for automation).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview only; do not submit order to Capital.com",
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        debug = bool(opts.get("debug"))
        risk_pct = opts.get("risk_pct", None)
        use_market = bool(opts.get("market"))
        dry = bool(opts.get("dry_run"))
        universe_terms = _parse_universe_terms(opts.get("universe"))

        base_dir = getattr(settings, "BASE_DIR", None) or os.getcwd()
        setup_path = opts.get("setup_path") or os.path.join(
            str(base_dir), "data", "setup_of_the_day.json"
        )

        payload = _read_setup(setup_path)
        if not payload:
            self.stderr.write(f"Setup payload missing or invalid at {setup_path}")
            return

        # Build list of tradeable VSE candidates, respecting --universe
        def _in_universe(c: Dict[str, Any]) -> bool:
            inst = c.get("instrument") or {}
            return _matches_universe(
                inst.get("symbol"), inst.get("name"), inst.get("epic"), universe_terms
            )

        candidates: List[Dict[str, Any]] = []

        raw_list = payload.get("candidates") if isinstance(payload, dict) else None
        if isinstance(raw_list, list) and raw_list:
            candidates = [
                c for c in raw_list if _is_tradeable_vse(c) and _in_universe(c)
            ]

        if not candidates:
            best_only = payload.get("best") if isinstance(payload, dict) else None
            if (
                isinstance(best_only, dict)
                and _is_tradeable_vse(best_only)
                and _in_universe(best_only)
            ):
                candidates = [best_only]

        if not candidates:
            msg = "No tradeable VSE candidates found"
            if universe_terms:
                msg += " within the requested --universe; no trade executed."
            else:
                msg += "; no trade executed."
            self.stdout.write(self.style.WARNING(msg))
            return

        # De-duplicate by (epic, side)
        seen = set()
        uniq: List[Dict[str, Any]] = []
        for c in candidates:
            inst = c.get("instrument") or {}
            k = (inst.get("epic"), c.get("side"))
            if k in seen:
                continue
            seen.add(k)
            uniq.append(c)

        # Guard: drop any candidates whose epic is already present in open_trades.json (any side)
        try:
            open_epics: set[str] = set()
            ot_path = os.path.join(str(base_dir), "data", "open_trades.json")
            if os.path.exists(ot_path):
                try:
                    with open(ot_path, "r", encoding="utf-8") as f:
                        open_trades = json.load(f) or []
                    if isinstance(open_trades, list):
                        for rec in open_trades:
                            try:
                                ep = (
                                    (rec.get("instrument") or {}).get("epic")
                                    or rec.get("epic")
                                    or ""
                                )
                                ep = str(ep).strip().upper()
                                if ep:
                                    open_epics.add(ep)
                            except Exception:
                                continue
                except Exception:
                    open_epics = set()
            if open_epics:
                kept: List[Dict[str, Any]] = []
                for c in uniq:
                    ep = (
                        str(((c.get("instrument") or {}).get("epic") or ""))
                        .strip()
                        .upper()
                    )
                    if ep and ep in open_epics:
                        try:
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Skip execution: {ep} already open; drop from candidates."
                                )
                            )
                        except Exception:
                            pass
                        continue
                    kept.append(c)
                uniq = kept
        except Exception:
            # Best-effort; if anything fails here, proceed without the extra guard
            pass

        # Execute each candidate sequentially
        for cand in uniq:
            ep = (cand.get("instrument") or {}).get("epic")
            trade_payload = {
                "generated_at_utc": payload.get("generated_at_utc"),
                "best": cand,
            }
            try:
                trade_path = data_file(
                    os.path.join(
                        str(base_dir),
                        "data",
                        f"setup_of_the_day_trade_{instrument_code(ep)}.json",
                    )
                )
                os.makedirs(os.path.dirname(trade_path), exist_ok=True)
                with open(trade_path, "w", encoding="utf-8") as f:
                    json.dump(trade_payload, f, indent=2)
            except Exception as e:
                self.stderr.write(f"Failed to write trade setup: {e}")
                continue

            self.stdout.write(
                self.style.WARNING(
                    f"Executing VSE setup → epic={ep} side={cand.get('side')} stop={cand.get('stop')} market={use_market} dry={dry} "
                    + (
                        f"risk_pct={risk_pct}"
                        if risk_pct is not None
                        else "risk=from_strategy"
                    )
                )
            )
            try:
                kwargs = dict(
                    setup_path=trade_path,
                    market=use_market,
                    dry_run=dry,
                    debug=debug,
                )
                if risk_pct is not None:
                    kwargs["risk_pct"] = float(risk_pct)
                call_command("execute_setup", **kwargs)
            except Exception as e:
                self.stderr.write(f"execute_setup failed for {ep}: {e}")
