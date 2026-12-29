#!/usr/bin/env python3
"""
backtest_all.py

Scans instruments and strategies, runs back/forward windows by *last N candles* (not dates),
and saves winners to JSON.

Three use-cases:
1) Local research:      --back 300 --forward 100  (simulate forward out-of-sample)
2) Server weekly cron:  --back 300 --forward 0    (save winners → data/best_strategies.json)
3) Server daily cron:   use setup_of_the_day.py (not this script) to publish “setup of the day”

Requirements:
- Token headers provided by `core.capital_auth.get_token_headers()`
- Candle fetch via `core.management.commands.setup_of_the_day.fetch_last_n_day_candles()`
- Strategies in `core/strategies` package registered into REGISTRY.

CLI examples:
  python backtest_all.py \
    --capital 10000 \
    --back 300 \
    --forward 100 \
    --fetch_max 450 \
    --save_best_path data/best_strategies.json \
    --strategies "Volume Second Entry" \
    --universe "US Cocoa" \
    --debug
"""

from __future__ import annotations

import argparse
import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, Set

from core.input_validation import data_file
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import pandas as pd

# ---- load capital helpers ----
try:
    from core.capital_auth import get_token_headers as _get_token_headers
except Exception as e:
    _get_token_headers = None

try:
    # Candles & universe helpers live here
    from core.management.commands.setup_of_the_day import (
        fetch_last_n_day_candles,
        build_instrument_universe,
        _load_candles_cache,  # type: ignore
        _merge_with_cache,  # type: ignore
        _required_history_for_strategy,  # type: ignore
        _strategy_param_overrides,  # type: ignore
        _maybe_merge_partial_today,  # type: ignore
    )
except Exception as e:
    fetch_last_n_day_candles = None  # type: ignore
    build_instrument_universe = None  # type: ignore
    _load_candles_cache = None  # type: ignore
    _merge_with_cache = None  # type: ignore
    _required_history_for_strategy = None  # type: ignore
    _strategy_param_overrides = None  # type: ignore
    _maybe_merge_partial_today = None  # type: ignore

# ---- strategy registry ----
try:
    from core.strategies import get_registry
except Exception as e:
    get_registry = None  # type: ignore


@dataclass
class Slice:
    back: pd.DataFrame
    fwd: Optional[pd.DataFrame]
    all: pd.DataFrame


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Backtest all strategies over last N candles."
    )
    p.add_argument("--capital", type=float, default=10_000.0)
    p.add_argument(
        "--back",
        type=int,
        default=300,
        help="Back window (candles) immediately preceding the forward window.",
    )
    p.add_argument(
        "--forward",
        type=int,
        default=100,
        help="Forward window (candles) at end; 0 = no forward test.",
    )
    p.add_argument(
        "--fetch_max",
        type=int,
        default=450,
        help="Total candles to fetch (>= back+forward).",
    )
    p.add_argument(
        "--universe",
        type=str,
        default="",
        help="Filter instruments by substring of symbol or name.",
    )
    p.add_argument("--save_best_path", type=str, default="data/best_strategies.json")
    p.add_argument(
        "--strategies",
        nargs="*",
        default=[],
        help='Limit to specific strategies by name (e.g. "Volume Second Entry").',
    )
    p.add_argument("--debug", action="store_true")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Do not write output; print winners JSON to stdout",
    )

    # Force-add instruments to output regardless of filters
    # Accepts either:
    #   • free-form tokens (name/symbol/epic) separated by '|' or ','
    #     e.g. --force-add "Gold|Silver|BTCUSD|COPPER|vix|COFFEE"
    #     → uses "Volume Second Entry" by default
    #   • explicit pairs "Instrument:Strategy" (kept for compatibility)
    #     e.g. --force-add "US Cocoa:Multi-Day ATR"
    p.add_argument(
        "--force-add",
        nargs="*",
        default=[],
        help='Tokens or pairs. Example: "Gold|Silver|BTCUSD" or "US Cocoa:Multi-Day ATR"',
    )

    # --- Tunables for Volume Second Entry (namespaced) ---
    p.add_argument(
        "--vse-risk",
        type=float,
        default=0.01,
        help="Risk per trade (fraction of capital), default 0.01 (1 percent)",
    )
    p.add_argument(
        "--vse-vol-exit",
        type=str,
        default="entry",
        choices=["entry", "avg20", "entry1.1_or_avg20"],
        help="Volume exit threshold mode",
    )
    p.add_argument(
        "--vse-pb-breakout",
        action="store_true",
        help="VSE: require second-swing entry bar to close beyond pullback extreme (LONG: close > pullback high; SHORT: close < pullback low)",
    )
    p.add_argument(
        "--vse-trailing-extreme",
        action="store_true",
        help="VSE: enable trailing stop that ratchets to prior bar's extreme (LONG: highest low; SHORT: lowest high)",
    )
    p.add_argument(
        "--vse-trailing-delay",
        type=int,
        default=0,
        help="VSE: delay trailing activation by N bars after entry (default 0)",
    )
    p.add_argument(
        "--vse-exit-on-color",
        action="store_true",
        help="VSE: exit on opposite-color candle (LONG: red close<open; SHORT: green close>open)",
    )
    p.add_argument(
        "--vse-color-swings",
        action="store_true",
        help="VSE: when building swings, force a down bar (close<open) to break an up swing, and a up bar (close>open) to break a down swing",
    )
    p.add_argument(
        "--vse-entry-small-body",
        action="store_true",
        help="VSE: only enter if the signal candle's real body is small (<=35 percent of its range)",
    )
    p.add_argument(
        "--vse-min-pullback",
        type=float,
        default=0.0,
        help="VSE: require the pullback to retrace at least this fraction of the prior swing (0 disables)",
    )

    return p.parse_args()


def dbg(msg: str, debug: bool):
    if debug:
        print(msg)


def get_token_headers(debug: bool) -> Dict[str, str]:
    if _get_token_headers is None:
        raise RuntimeError("core.capital_auth.get_token_headers is unavailable.")
    dbg("[DBG] POST /session for token (get_token_headers) ...", debug)
    return _get_token_headers()


def build_slice(df: pd.DataFrame, back: int, fwd: int) -> Slice:
    """
    Slice by last N candles; forward is the last segment, back is the 300 candles before forward.
    """
    total = back + fwd if fwd > 0 else back
    if len(df) < total:
        return Slice(back=pd.DataFrame(), fwd=None, all=df.copy())
    # Preserve DatetimeIndex (or 'date' column) instead of resetting index
    tail = df.iloc[-total:].copy()
    if fwd > 0:
        return Slice(
            back=tail.iloc[:back].copy(), fwd=tail.iloc[back:].copy(), all=tail
        )
    else:
        return Slice(back=tail, fwd=None, all=tail)


def _compute_required_total(
    epic: str, symbol: str, strategies: dict, back: int, fwd: int, fetch_max: int
) -> int:
    """Compute how many candles to fetch for this instrument.

    Ensures enough history for strategy requirements (e.g., WMA) and the requested
    back+forward slice. Uses per-instrument overrides (e.g., USCOCOA VSE WMA=275).
    """
    total = back + (fwd if fwd > 0 else 0)
    need = total
    if _required_history_for_strategy is None:
        return max(fetch_max, need)

    # consider each selected strategy
    for strat_name in strategies.keys():
        base_req = _required_history_for_strategy(strat_name)
        need = max(need, base_req)
        # include overrides that may increase WMA needs
        if _strategy_param_overrides is not None:
            ov = _strategy_param_overrides(strat_name, epic=epic, symbol=symbol)
            w = None
            try:
                w = int(ov.get("wma_period")) if ov else None
            except Exception:
                w = None
            if w and w > 0:
                need = max(need, w + 60)  # cushion beyond WMA length

    # Also ensure we have at least the total slice
    need = max(need, total)
    return max(fetch_max, need)


def run_strategy(
    entry, df: pd.DataFrame, capital: float, instrument: dict, debug: bool, **kwargs
) -> dict:
    """
    Every registry entry is a factory; call it to get a runner, then run.
    """
    # Resolve factory vs runner
    try:
        runner = entry(**kwargs)  # prefer factory -> runner
    except TypeError:
        runner = entry  # already a runner

    # Call runner with flexible parameter names
    call_kwargs = dict(kwargs)
    call_kwargs["debug"] = debug
    call_kwargs["instrument"] = instrument
    try:
        result = runner(df=df, initial_capital=capital, **call_kwargs)
    except TypeError:
        try:
            result = runner(df=df, capital=capital, **call_kwargs)
        except TypeError:
            try:
                result = runner(df, capital, **call_kwargs)
            except TypeError:
                result = runner(df=df, initial_capital=capital)

    # Normalize common fields
    strategy_name = result.get("strategy_name") or result.get("name") or "Unnamed"
    result["strategy_name"] = strategy_name
    result.setdefault("instrument_name", instrument.get("name"))

    # num_trades normalization
    if "num_trades" not in result:
        t = result.get("trades", 0)
        if isinstance(t, int):
            result["num_trades"] = t
        elif isinstance(t, (list, tuple)):
            result["num_trades"] = len(t)
        else:
            result["num_trades"] = 0

    # win rate normalization
    if "win_rate" not in result:
        if "win_ratio" in result and isinstance(result["win_ratio"], (int, float)):
            result["win_rate"] = float(result["win_ratio"])  # already 0..1
        elif (
            isinstance(result.get("wins"), int)
            and isinstance(result.get("trades"), int)
            and result.get("trades", 0) > 0
        ):
            result["win_rate"] = result["wins"] / max(1, result["trades"])  # type: ignore[index]
        else:
            result["win_rate"] = 0.0

    # return metrics normalization
    if "total_return" not in result and isinstance(
        result.get("total_return_pct"), (int, float)
    ):
        result["total_return"] = float(result["total_return_pct"])  # already percent
    result.setdefault("total_return", 0.0)

    if "ann_return" not in result and isinstance(
        result.get("ann_return_pct"), (int, float)
    ):
        result["ann_return"] = float(result["ann_return_pct"])  # already percent
    result.setdefault("ann_return", 0.0)

    result.setdefault("end_capital", capital)
    return result


def main():
    args = parse_args()
    print(
        f"[DBG] ARGS: back={args.back}, forward={args.forward}, fetch_max={args.fetch_max}"
    )
    # Build strategy registry
    if get_registry is None:
        raise RuntimeError("core.strategies.get_registry not available.")
    registry = get_registry(debug=args.debug)

    # Strategy selection
    if args.strategies:
        missing = [s for s in args.strategies if s not in registry]
        if missing:
            raise RuntimeError(f"Requested strategies not found: {missing}")
        chosen = {k: registry[k] for k in args.strategies}
    else:
        chosen = dict(registry)

    # Universe
    if build_instrument_universe is None:
        raise RuntimeError("setup_of_the_day.build_instrument_universe not available.")
    instruments = build_instrument_universe("data/manual_instruments.json")
    if args.universe:
        raw = (args.universe or "").strip()
        # Allow multiple terms via comma or '|'
        terms = [
            t.strip().lower()
            for chunk in raw.split("|")
            for t in chunk.split(",")
            if t.strip()
        ]

        def _match(instr: dict) -> bool:
            sym = (instr.get("symbol") or "").lower()
            nm = (instr.get("name") or "").lower()
            ep = (instr.get("epic") or "").lower()
            return any((tok in sym) or (tok in nm) or (tok in ep) for tok in terms)

        instruments = [it for it in instruments if _match(it)]
    if not instruments:
        print("[INFO] No instruments matched the filter; exiting.")
        return

    # Parse --force-add inputs
    #  - explicit pairs "Instrument:Strategy" (exact match against symbol/name)
    #  - free-form tokens split by '|' or ','; match by substring against symbol/name/epic
    DEFAULT_FORCE_STRATEGY = "Volume Second Entry"
    force_pairs_lower: List[Tuple[str, str]] = []
    force_terms_lower: List[str] = []
    for raw in args.force_add:
        s = str(raw or "").strip()
        if not s:
            continue
        # Support strings like "Gold|Silver|BTCUSD" as one arg
        # Split by '|' first, then by ',' for flexibility
        chunks: List[str] = []
        for chunk in s.split("|"):
            chunks.extend([t for t in chunk.split(",") if t])
        for tok in chunks:
            tok = tok.strip()
            if not tok:
                continue
            if ":" in tok:
                a, b = tok.split(":", 1)
                force_pairs_lower.append((a.strip().lower(), b.strip()))
            else:
                force_terms_lower.append(tok.lower())

    # Force-add is intended to ensure presence in output, not to skip backtesting.
    # We intentionally do NOT build a skip set here so instruments still run and update candles.

    # Token headers once
    # Token headers once (optional in offline/dry contexts)
    try:
        token_headers = get_token_headers(debug=args.debug)
    except Exception as e:
        token_headers = {}
        dbg(
            f"[WARN] Capital token unavailable: {e}. Proceeding with cache-first candles.",
            args.debug,
        )

    # Strategy tunables (only VSE currently consumes these names)
    vse_kwargs = dict(
        risk_pct=args.vse_risk,
        vol_exit_mode=args.vse_vol_exit,
        require_break_pullback_extreme=args.vse_pb_breakout,
        trailing_stop_extreme=args.vse_trailing_extreme,
        trailing_start_delay_bars=args.vse_trailing_delay,
        exit_on_color_reversal=args.vse_exit_on_color,
        enforce_color_swings=args.vse_color_swings,
        entry_requires_small_body=args.vse_entry_small_body,
        entry_min_pullback_retrace_pct=args.vse_min_pullback,
    )

    all_results: List[dict] = []
    winners: List[dict] = []

    for instr in instruments:
        name = instr.get("name") or instr.get("symbol") or "Unknown"
        epic = instr.get("epic")
        if not epic:
            if args.debug:
                print(f"[WARN] {name} has no epic → skip")
            continue

        # Do not skip force-added instruments; still backtest them so candles and stats update

        # Fetch candles (merge cache + live; auto-size for strategy requirements)
        if fetch_last_n_day_candles is None:
            raise RuntimeError(
                "setup_of_the_day.fetch_last_n_day_candles not available."
            )
        need_total = _compute_required_total(
            epic,
            instr.get("symbol") or name,
            chosen,
            args.back,
            args.forward,
            args.fetch_max,
        )
        dbg(
            f"{name:<15} [DBG] need_total={need_total} (fetch_max={args.fetch_max})",
            args.debug,
        )
        # Prefer cache when it already satisfies the need
        df_cache = None
        if _load_candles_cache is not None:
            try:
                df_cache = _load_candles_cache(epic, "DAY")
            except Exception:
                df_cache = None
        if df_cache is not None and not df_cache.empty and len(df_cache) >= need_total:
            df = df_cache
        else:
            try:
                df_live = fetch_last_n_day_candles(
                    epic=epic,
                    token_headers=token_headers,
                    max_n=need_total,
                    debug=args.debug,
                )
            except Exception as e:
                print(f"{name:<15} → [WARN] initial fetch error: {e}")
                df_live = pd.DataFrame()
            # Merge with cache for longer indicators
            if _merge_with_cache is not None:
                df = _merge_with_cache(epic, df_live, resolution="DAY")
            else:
                df = df_live

        # If still short, try larger pull once
        if (
            df is None or len(df) < need_total
        ) and fetch_last_n_day_candles is not None:
            try:
                df_more = fetch_last_n_day_candles(
                    epic=epic,
                    token_headers=token_headers,
                    max_n=max(need_total + 100, args.fetch_max),
                    debug=args.debug,
                )
                if _merge_with_cache is not None:
                    df = _merge_with_cache(epic, df_more, resolution="DAY")
                else:
                    df = df_more
            except Exception:
                pass

        # Verify fields: accept DatetimeIndex named 'date' OR a 'date' column, and OHLCV columns
        if df is None or df.empty:
            print(f"{name:<15} → [SKIP] No candles fetched.")
            continue
        missing = [
            c for c in ("open", "high", "low", "close", "volume") if c not in df.columns
        ]
        if missing:
            print(f"{name:<15} → [SKIP] candles missing columns {missing}")
            continue
        if not isinstance(df.index, pd.DatetimeIndex) and "date" not in df.columns:
            print(
                f"{name:<15} → [SKIP] candles missing datetime index or 'date' column"
            )
            continue

        sl = build_slice(df, back=args.back, fwd=args.forward)
        need = args.back + (args.forward or 0)
        if len(sl.all) < need:
            print(
                f"{name:<15} → [SKIP] Not enough candles (have {len(sl.all)}, need {need})."
            )
            continue

        # BACK
        back_best: Optional[dict] = None
        for strat_name, factory in chosen.items():
            try:
                # Pass namespaced kwargs only to strategies that declare interest.
                kw = {}
                if strat_name.lower().startswith("volume second entry"):
                    kw.update(vse_kwargs)
                    # Apply per-instrument overrides (e.g., US Cocoa tuned params)
                    if _strategy_param_overrides is not None:
                        ov = _strategy_param_overrides(
                            strat_name, epic=epic, symbol=instr.get("symbol")
                        )
                        if isinstance(ov, dict):
                            kw.update(ov)
                res_back = run_strategy(
                    factory, sl.back, args.capital, instr, args.debug, **kw
                )
            except Exception as e:
                print(f"{name:<15} [WARN] {strat_name}: error on BACK: {e}")
                continue

            # Common identifiers
            res_back["instrument_symbol"] = instr.get("symbol")
            res_back["instrument_epic"] = epic
            # Compatibility aliases for setup_of_the_day consumer
            res_back["symbol"] = instr.get("symbol")
            res_back["epic"] = epic
            res_back["strategy"] = res_back.get("strategy_name")
            res_back["window"] = "BACK"
            all_results.append(res_back)

            # Track best by ann_return then win_rate
            key = (res_back.get("ann_return", 0.0), res_back.get("win_rate", 0.0))
            if (back_best is None) or key > (back_best.get("_k") or (0, 0)):
                res_back["_k"] = key
                back_best = res_back

        if back_best is None:
            continue

        # FORWARD (optional)
        if args.forward > 0 and sl.fwd is not None and not sl.fwd.empty:
            strat_name = back_best["strategy_name"]
            factory = chosen.get(strat_name)
            if factory is None:
                # If best strategy isn't among chosen (shouldn't happen), skip forward
                winners.append(back_best)
                continue
            try:
                kw = {}
                if strat_name.lower().startswith("volume second entry"):
                    kw.update(vse_kwargs)
                    if _strategy_param_overrides is not None:
                        ov = _strategy_param_overrides(
                            strat_name, epic=epic, symbol=instr.get("symbol")
                        )
                        if isinstance(ov, dict):
                            kw.update(ov)
                # Provide full context DF, but start trading at first bar of forward window
                try:
                    kw["start_date"] = sl.fwd.index[0]
                except Exception:
                    pass
                res_fwd = run_strategy(
                    factory, sl.all, args.capital, instr, args.debug, **kw
                )
            except Exception as e:
                print(f"{name:<15} [WARN] {strat_name}: error on FWD: {e}")
                winners.append(back_best)
            else:
                res_fwd.update(
                    {
                        "instrument_symbol": instr.get("symbol"),
                        "instrument_epic": epic,
                        "symbol": instr.get("symbol"),
                        "epic": epic,
                        "strategy": res_fwd.get("strategy_name")
                        or back_best.get("strategy_name"),
                        "window": "FWD",
                    }
                )
                all_results.append(res_fwd)
                # Store a merged "winner" snapshot (prefers FWD metrics when present)
                merged = dict(back_best)
                merged.update(
                    {
                        "fwd_num_trades": res_fwd.get("num_trades", 0),
                        "fwd_win_rate": res_fwd.get("win_rate", 0.0),
                        "fwd_total_return": res_fwd.get("total_return", 0.0),
                        "fwd_ann_return": res_fwd.get("ann_return", 0.0),
                        "fwd_end_capital": res_fwd.get("end_capital", args.capital),
                        # Ensure compatibility aliases present
                        "symbol": instr.get("symbol"),
                        "epic": epic,
                        "strategy": res_fwd.get("strategy_name")
                        or back_best.get("strategy_name"),
                    }
                )
                winners.append(merged)
        else:
            winners.append(back_best)

    # Force-add explicit pairs (Instrument:Strategy) and token matches (default to VSE)
    if force_pairs_lower or force_terms_lower:
        for instr in instruments:
            sym = (instr.get("symbol") or "").lower()
            nm = (instr.get("name") or "").lower()
            ep = (instr.get("epic") or "").lower()
            # 1) Exact matches for explicit pairs
            for want_instr, want_strat in force_pairs_lower:
                if want_instr not in (sym, nm, ep):
                    continue
                winners.append(
                    {
                        "instrument_name": instr.get("name"),
                        "instrument_symbol": instr.get("symbol"),
                        "instrument_epic": instr.get("epic"),
                        "strategy_name": want_strat,
                        # aliases for consumers
                        "symbol": instr.get("symbol"),
                        "epic": instr.get("epic"),
                        "strategy": want_strat,
                        "num_trades": 0,
                        "win_rate": 0.0,
                        "total_return": 0.0,
                        "ann_return": 0.0,
                        "end_capital": args.capital,
                        "_forced": True,
                    }
                )
            # 2) Substring matches for free-form tokens; default to VSE
            for term in force_terms_lower:
                if not (term in sym or term in nm or term in ep):
                    continue
                winners.append(
                    {
                        "instrument_name": instr.get("name"),
                        "instrument_symbol": instr.get("symbol"),
                        "instrument_epic": instr.get("epic"),
                        "strategy_name": DEFAULT_FORCE_STRATEGY,
                        # aliases for consumers
                        "symbol": instr.get("symbol"),
                        "epic": instr.get("epic"),
                        "strategy": DEFAULT_FORCE_STRATEGY,
                        "num_trades": 0,
                        "win_rate": 0.0,
                        "total_return": 0.0,
                        "ann_return": 0.0,
                        "end_capital": args.capital,
                        "_forced": True,
                    }
                )

    # De-duplicate winners by (instrument_epic, strategy_name), keep best by ann_return then win_rate
    dedup: Dict[Tuple[str, str], dict] = {}
    for w in winners:
        key = (w.get("instrument_epic"), w.get("strategy_name"))
        score = (w.get("ann_return", 0.0), w.get("win_rate", 0.0))
        if key not in dedup or score > (dedup[key].get("_score") or (0.0, 0.0)):
            w["_score"] = score
            dedup[key] = w
    filtered = list(dedup.values())

    # Save best strategies list
    if getattr(args, "dry_run", False):
        print(json.dumps(filtered, indent=2))
        print(
            f"[INFO] DRY RUN: would save {len(filtered)} strategies to {args.save_best_path}"
        )
    else:
        out_path = data_file(args.save_best_path)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(filtered, f, indent=2)
        print(f"[INFO] Saved best strategies → {out_path} ({len(filtered)})")


if __name__ == "__main__":
    main()
