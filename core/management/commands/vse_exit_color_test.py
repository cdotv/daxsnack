import os
import json
from typing import Dict, Any, List, Tuple

import pandas as pd
from django.core.management.base import BaseCommand

from core.capital_auth import get_token_headers_with_retry
from core.management.commands.setup_of_the_day import fetch_last_n_day_candles
from core.strategies.volume_second_entry import get_strategy

INSTRUMENTS: List[Tuple[str, str]] = [
    ("US Cocoa", "USCOCOA"),
    ("Coffee Arabica", "COFFEEARABICA"),
    ("DE40", "DE40"),
    ("US500", "US500"),
    ("Silver", "SILVER"),
    ("Copper", "COPPER"),
]


def _fmt(x):
    try:
        return float(x)
    except Exception:
        return None


class Command(BaseCommand):
    help = (
        "Compare VSE performance with/without requiring same-color exit on the volume-exit day. "
        "Outputs per-instrument stats for both variants."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--fetch-max",
            type=int,
            default=450,
            help="Number of daily bars to fetch per instrument",
        )
        parser.add_argument(
            "--capital", type=float, default=10000.0, help="Initial capital"
        )
        parser.add_argument(
            "--vol-exit-factor",
            type=float,
            default=1.0,
            help="Volume exit factor (>= 1.0)",
        )
        parser.add_argument(
            "--max-hold-days", type=int, default=5, help="Max holding days"
        )
        parser.add_argument(
            "--wma-period", type=int, default=150, help="WMA period for trend filter"
        )
        parser.add_argument("--debug", action="store_true")

    def handle(self, *args, **opts):
        fetch_max = int(opts.get("fetch_max"))
        capital = float(opts.get("capital"))
        vfac = float(opts.get("vol_exit_factor") or 1.0)
        hold = int(opts.get("max_hold_days") or 5)
        wma = int(opts.get("wma_period") or 150)
        debug = bool(opts.get("debug"))

        try:
            headers = get_token_headers_with_retry(
                debug=debug, retries=3, base_delay=0.7
            )
        except Exception as e:
            self.stderr.write(f"Auth failed: {e}")
            return

        # Prepare runners
        base_runner = get_strategy()
        color_runner = get_strategy()

        rows: List[Dict[str, Any]] = []
        for name, epic in INSTRUMENTS:
            # Fetch data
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

            # Align to strategy needs
            try:
                x = df.copy()
                # VSE needs at least ~wma bars
                if len(x) < (wma + 10):
                    self.stdout.write(
                        self.style.WARNING(f"{name:<14} short history ({len(x)} bars)")
                    )
            except Exception:
                x = df

            # Baseline: no same-color requirement
            base_stats = base_runner(
                x,
                capital,
                name="VSE (baseline)",
                debug=False,
                wma_period=wma,
                vol_exit_factor=vfac,
                max_hold_days=hold,
                require_positive_for_exits=True,
                require_break_pullback_extreme=True,
                trailing_stop_extreme=True,
                trailing_start_delay_bars=0,
                enforce_color_swings=True,
                require_exit_same_color=False,
                skip_weekends=True,
            )
            # Variant: require same-color candle on the volume exit day
            col_stats = color_runner(
                x,
                capital,
                name="VSE (exit same-color)",
                debug=False,
                wma_period=wma,
                vol_exit_factor=vfac,
                max_hold_days=hold,
                require_positive_for_exits=True,
                require_break_pullback_extreme=True,
                trailing_stop_extreme=True,
                trailing_start_delay_bars=0,
                enforce_color_swings=True,
                require_exit_same_color=True,
                skip_weekends=True,
            )

            row = {
                "instrument": name,
                "epic": epic,
                "baseline": {
                    "trades": base_stats.get("trades"),
                    "wins": base_stats.get("wins"),
                    "win_rate": _fmt(base_stats.get("win_ratio")),
                    "ann_return_pct": _fmt(base_stats.get("ann_return")),
                    "total_return_pct": _fmt(base_stats.get("total_return")),
                    "end_capital": _fmt(base_stats.get("end_capital")),
                },
                "same_color": {
                    "trades": col_stats.get("trades"),
                    "wins": col_stats.get("wins"),
                    "win_rate": _fmt(col_stats.get("win_ratio")),
                    "ann_return_pct": _fmt(col_stats.get("ann_return")),
                    "total_return_pct": _fmt(col_stats.get("total_return")),
                    "end_capital": _fmt(col_stats.get("end_capital")),
                },
            }
            rows.append(row)

        # Print a readable summary
        for r in rows:
            b = r["baseline"]
            c = r["same_color"]
            wr_b = (
                (b["win_rate"] * 100.0)
                if isinstance(b["win_rate"], (int, float)) and b["win_rate"] is not None
                else None
            )
            wr_c = (
                (c["win_rate"] * 100.0)
                if isinstance(c["win_rate"], (int, float)) and c["win_rate"] is not None
                else None
            )
            self.stdout.write(
                (
                    f"{r['instrument']:<16} ({r['epic']})\n"
                    f"  • Baseline          → trades={b['trades']} win={wr_b:.1f}% ann={b['ann_return_pct']:.2f}% total={b['total_return_pct']:.2f}% end€={b['end_capital']:.2f}\n"
                    f"  • Exit same-color   → trades={c['trades']} win={wr_c:.1f}% ann={c['ann_return_pct']:.2f}% total={c['total_return_pct']:.2f}% end€={c['end_capital']:.2f}\n"
                )
            )

        # Also dump machine-readable JSON for further analysis
        out_path = os.path.join(os.getcwd(), "data", "vse_exit_same_color_results.json")
        try:
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump({"results": rows}, f, indent=2)
            self.stdout.write(self.style.SUCCESS(f"Saved results → {out_path}"))
        except Exception as e:
            self.stderr.write(f"Failed to save results: {e}")
