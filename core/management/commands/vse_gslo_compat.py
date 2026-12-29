import os
import json
from typing import Dict, Any, List, Tuple

import pandas as pd
import requests
from django.core.management.base import BaseCommand

from core.capital_auth import get_token_headers_with_retry, CAPITAL_BASE
from core.management.commands.setup_of_the_day import fetch_last_n_day_candles
from core.strategies.volume_second_entry import _detect_entries, DEFAULT_WMA_PERIOD

INSTRUMENTS: List[Tuple[str, str]] = [
    ("US Cocoa", "USCOCOA"),
    ("Coffee Arabica", "COFFEEARABICA"),
    ("DE40", "DE40"),
    ("US500", "US500"),
    ("Silver", "SILVER"),
    ("Copper", "COPPER"),
    ("Corn", "CORN"),
]


def _flt(x):
    try:
        return float(x)
    except Exception:
        return None


class Command(BaseCommand):
    help = (
        "Check, for VSE entries, how often Capital.com's minimum GSLO distance (percent) "
        "exceeds the VSE's own initial stop distance (entry to bar extreme)."
    )

    def add_arguments(self, parser):
        parser.add_argument("--fetch-max", type=int, default=450)
        parser.add_argument("--wma-period", type=int, default=150)
        parser.add_argument(
            "--require-break",
            action="store_true",
            default=True,
            help="Require breakout of pullback extreme at entry (default: true)",
        )
        parser.add_argument(
            "--enforce-color-swings",
            action="store_true",
            default=True,
            help="Use candle color to enforce swing breaks (default: true)",
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        fetch_max = int(opts.get("fetch_max"))
        wma = int(opts.get("wma_period") or DEFAULT_WMA_PERIOD)
        req_break = bool(opts.get("require_break"))
        enforce_colors = bool(opts.get("enforce_color_swings"))
        debug = bool(opts.get("debug"))

        try:
            headers = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception as e:
            self.stderr.write(f"Auth failed: {e}")
            return

        # Ensure API key header for markets endpoint
        try:
            from decouple import config as _dc

            api_key = _dc("CAPITAL_API_KEY", default=None)
            if api_key:
                headers["X-CAP-API-KEY"] = api_key
        except Exception:
            pass

        results: List[Dict[str, Any]] = []
        for name, epic in INSTRUMENTS:
            # Fetch market rules
            min_gslo_pct = None
            try:
                r = requests.get(
                    f"{CAPITAL_BASE}/api/v1/markets/{epic}", headers=headers, timeout=20
                )
                if r.ok:
                    j = r.json() or {}
                    rules = j.get("dealingRules") or {}
                    mg = rules.get("minGuaranteedStopDistance") or {}
                    if (
                        isinstance(mg, dict)
                        and (mg.get("unit") or "").upper() == "PERCENTAGE"
                    ):
                        min_gslo_pct = _flt(mg.get("value"))
            except Exception:
                min_gslo_pct = None

            # Fetch candles
            try:
                df = fetch_last_n_day_candles(
                    epic=epic, token_headers=headers, max_n=fetch_max, debug=debug
                )
            except Exception as e:
                self.stderr.write(f"{name:<14} fetch failed: {e}")
                continue
            if df is None or df.empty:
                self.stderr.write(f"{name:<14} no data")
                continue

            # Drop weekend stubs for non-crypto instruments to align with daily selector
            try:
                ep_up = (str(epic or "")).upper()
                # Treat these epics as crypto (keep weekends): align with other tools
                is_crypto = ep_up in {
                    "BTCUSD",
                    "BTCGBP",
                    "BTCEUR",
                    "UNIUSD",
                    "DOGEUSD",
                    "DOTUSD",
                    "ETHUSD",
                    "ETHGBP",
                    "ETHEUR",
                    "SOLUSD",
                    "XRPUSD",
                }
            except Exception:
                is_crypto = False
            if not is_crypto:
                try:
                    if isinstance(df.index, pd.DatetimeIndex) and len(df) > 0:
                        df = df.loc[df.index.weekday < 5].copy()
                except Exception:
                    pass

            # Detect entries using VSE logic
            try:
                x = df.copy()
                sig = _detect_entries(
                    x,
                    wma_period=wma,
                    min_first_swing=2,
                    require_break_pullback_extreme=req_break,
                    enforce_color_swings=enforce_colors,
                )
            except Exception as e:
                self.stderr.write(f"{name:<14} detect failed: {e}")
                continue

            # Compute per-entry stop distance (percent)
            total_entries = 0
            violations = 0
            dists: List[float] = []
            viol_diffs: List[float] = []
            for ts, v in sig.items():
                if int(v) == 0:
                    continue
                try:
                    i = x.index.get_loc(ts)
                except Exception:
                    continue
                if isinstance(i, slice):
                    # Should be a single location; skip ambiguous
                    continue
                direction = int(v)
                entry_px = _flt(x["close"].iloc[i])
                if entry_px is None:
                    continue
                if direction > 0:
                    stop_px = _flt(x["low"].iloc[i])
                else:
                    stop_px = _flt(x["high"].iloc[i])
                if stop_px is None:
                    continue
                dist_pct = abs(entry_px - stop_px) / entry_px * 100.0
                dists.append(dist_pct)
                total_entries += 1
                if isinstance(min_gslo_pct, float) and min_gslo_pct is not None:
                    if min_gslo_pct > dist_pct + 1e-12:
                        violations += 1
                        viol_diffs.append(min_gslo_pct - dist_pct)

            row = {
                "instrument": name,
                "epic": epic,
                "entries": total_entries,
                "min_gslo_pct": min_gslo_pct,
                "violations": violations,
                "violation_rate_pct": (
                    (violations / total_entries * 100.0) if total_entries > 0 else None
                ),
                "avg_stop_dist_pct": (sum(dists) / len(dists)) if dists else None,
                "median_stop_dist_pct": (
                    float(pd.Series(dists).median()) if dists else None
                ),
                "avg_violation_excess_pct": (
                    (sum(viol_diffs) / len(viol_diffs)) if viol_diffs else None
                ),
                "max_violation_excess_pct": (max(viol_diffs) if viol_diffs else None),
            }
            results.append(row)

        # Print pretty summary
        for r in results:
            self.stdout.write(
                (
                    f"{r['instrument']:<16} ({r['epic']})\n"
                    f"  min GSLO: {r['min_gslo_pct']}%\n"
                    f"  entries: {r['entries']}  violations: {r['violations']}  rate={r['violation_rate_pct']:.1f}%\n"
                    f"  avg stop%: {r['avg_stop_dist_pct']:.3f}%  median stop%: {r['median_stop_dist_pct']:.3f}%\n"
                    f"  avg excess when viol: {(r['avg_violation_excess_pct'] or 0.0):.3f}%  max excess: {(r['max_violation_excess_pct'] or 0.0):.3f}%\n"
                )
            )

        # Save JSON
        out_path = os.path.join(os.getcwd(), "data", "vse_gslo_compat.json")
        try:
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump({"results": results}, f, indent=2)
            self.stdout.write(self.style.SUCCESS(f"Saved results → {out_path}"))
        except Exception as e:
            self.stderr.write(f"Failed to save: {e}")
