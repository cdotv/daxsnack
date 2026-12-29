#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

HERE = os.path.abspath(os.path.dirname(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
import sys

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core.input_validation import data_file
from core.runtime_limits import apply_process_thread_env_defaults

apply_process_thread_env_defaults()

import pandas as pd

from core.management.commands.setup_of_the_day import (  # noqa: E402
    _is_crypto_epic,
    _load_candles_cache,
    _strategy_param_overrides,
)
from core.management.commands.stream_vse_entries import (  # noqa: E402
    Command as StreamEntriesCommand,
    _apply_weekend_filter,
)
from core.management.commands.monitor_vse_exits import _canonical_epic  # noqa: E402
from core.strategies.vse_deterministic_filters import (  # noqa: E402
    apply_vse_filter_defaults,
    htf_trend_allows,
    regime_filter_allows,
)


@dataclass
class Candidate:
    epic: str
    side: str
    symbol: Optional[str]
    valid_date: Optional[str]
    signal_id: Optional[str]


def _parse_epic_filter(raw: str) -> set[str]:
    if not raw:
        return set()
    terms = [t.strip().upper() for t in re.split(r"[|,]", raw) if t and t.strip()]
    return {_canonical_epic(t) for t in terms if t}


def _as_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _load_candidates(
    path: str, *, epic_filter: set[str], valid_only_today: bool
) -> List[Candidate]:
    out: List[Candidate] = []
    try:
        path = data_file(path)
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except Exception:
        return out
    cands = []
    if isinstance(payload, dict):
        cands = payload.get("candidates") or []
    elif isinstance(payload, list):
        cands = payload
    if not isinstance(cands, list):
        return out
    today_iso = datetime.now(timezone.utc).date().isoformat()
    for row in cands:
        if not isinstance(row, dict):
            continue
        if not bool(row.get("next_day_touch")):
            continue
        inst = row.get("instrument") if isinstance(row.get("instrument"), dict) else {}
        epic = _canonical_epic(
            (inst.get("epic") or row.get("epic") or "").strip().upper()
        )
        side = str(row.get("side") or "").strip().lower()
        if not epic or side not in {"long", "short"}:
            continue
        if epic_filter and epic not in epic_filter:
            continue
        valid_date = row.get("valid_date")
        if valid_only_today and isinstance(valid_date, str) and valid_date != today_iso:
            continue
        out.append(
            Candidate(
                epic=epic,
                side=side,
                symbol=(
                    inst.get("symbol") if isinstance(inst.get("symbol"), str) else None
                ),
                valid_date=(valid_date if isinstance(valid_date, str) else None),
                signal_id=(
                    row.get("signal_id")
                    if isinstance(row.get("signal_id"), str)
                    else None
                ),
            )
        )
    return out


def _setup_checks(
    df_chk: pd.DataFrame, side: str, overrides: Dict[str, Any]
) -> Dict[str, Any]:
    overrides = apply_vse_filter_defaults(overrides)
    asof = (
        df_chk.index[-1]
        if isinstance(df_chk.index, pd.DatetimeIndex) and len(df_chk)
        else None
    )
    regime_ok, regime_info = regime_filter_allows(
        df_chk,
        side,
        mode=overrides.get("regime_filter_mode"),
        asof_ts=asof,
        regime_er_window=overrides.get("regime_er_window", 7),
        regime_er_min=overrides.get("regime_er_min", 0.25),
        adx_period=overrides.get("adx_period", 14),
        min_adx=overrides.get("min_adx", 10.0),
        wma_period=overrides.get("wma_period", 60),
        wma_slope_lookback=overrides.get("wma_slope_lookback", 3),
        min_wma_slope_bps_per_bar=overrides.get("min_wma_slope_bps_per_bar", 2.5),
        allow_when_unknown=False,
        stoch_side_mode=overrides.get("stoch_side_mode", "w7"),
        stoch_side_upper=overrides.get("stoch_side_upper", 80.0),
        stoch_side_lower=overrides.get("stoch_side_lower", 20.0),
        stoch_side_direction_mode=overrides.get(
            "stoch_side_direction_mode", "previous"
        ),
        stoch_side_calc_style=overrides.get("stoch_side_calc_style", "current"),
    )
    htf_ok, htf_info = htf_trend_allows(
        df_chk,
        side,
        mode=overrides.get("htf_filter_mode"),
        period=overrides.get("htf_trend_wma_period"),
        asof_ts=asof,
        allow_when_unknown=True,
    )
    return {
        "regime_ok": bool(regime_ok),
        "regime_info": regime_info if isinstance(regime_info, dict) else {},
        "htf_ok": bool(htf_ok),
        "htf_info": htf_info if isinstance(htf_info, dict) else {},
        "mode": overrides.get("regime_filter_mode", "er"),
        "htf_mode": overrides.get("htf_filter_mode", "wma200"),
    }


def _stream_checks(
    cmd: StreamEntriesCommand,
    *,
    epic: str,
    side: str,
    mid: float,
    regime_mode: str,
    htf_mode: str,
    overrides: Dict[str, Any],
    skip_weekends: bool,
) -> Dict[str, Any]:
    regime_ok, regime_info = cmd._regime_filter_ok(
        epic_key=epic,
        side=side,
        mid=float(mid),
        mode=regime_mode,
        regime_er_window=overrides.get("regime_er_window", 7),
        regime_er_min=overrides.get("regime_er_min", 0.25),
        adx_period=overrides.get("adx_period", 14),
        min_adx=overrides.get("min_adx", 10.0),
        wma_period=overrides.get("wma_period", 60),
        wma_slope_lookback=overrides.get("wma_slope_lookback", 3),
        min_wma_slope_bps_per_bar=overrides.get("min_wma_slope_bps_per_bar", 2.5),
        allow_unknown=False,
        stoch_side_mode=overrides.get("stoch_side_mode", "w7"),
        stoch_side_upper=overrides.get("stoch_side_upper", 80.0),
        stoch_side_lower=overrides.get("stoch_side_lower", 20.0),
        stoch_side_direction_mode=overrides.get(
            "stoch_side_direction_mode", "previous"
        ),
        stoch_side_calc_style=overrides.get("stoch_side_calc_style", "current"),
        skip_weekends=bool(skip_weekends),
    )
    htf_ok, htf_info = cmd._htf_trend_ok(
        epic_key=epic,
        side=side,
        mid=float(mid),
        htf_filter_mode=htf_mode,
        htf_trend_wma_period=overrides.get("htf_trend_wma_period"),
        skip_weekends=bool(skip_weekends),
    )
    return {
        "regime_ok": bool(regime_ok),
        "regime_info": regime_info if isinstance(regime_info, dict) else {},
        "htf_ok": bool(htf_ok),
        "htf_info": htf_info if isinstance(htf_info, dict) else {},
    }


def _eq_float(a: Any, b: Any, tol: float = 1e-9) -> bool:
    try:
        fa = float(a)
        fb = float(b)
    except Exception:
        return a == b
    if not (math.isfinite(fa) and math.isfinite(fb)):
        return a == b
    return abs(fa - fb) <= float(tol)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Check next-day-touch parity between setup and stream paths."
    )
    ap.add_argument(
        "--setup-file", default=os.path.join(ROOT, "data", "setup_of_the_day.json")
    )
    ap.add_argument(
        "--epic", default="", help="Optional epic filter (comma or | separated)."
    )
    ap.add_argument(
        "--include-non-today",
        action="store_true",
        help="Include candidates whose valid_date is not today (UTC).",
    )
    ap.add_argument(
        "--check-dynamic",
        action="store_true",
        help="Compare dynamic filters (stoch/HTF). Off by default because these are stream-owned in next-day-touch mode.",
    )
    ap.add_argument(
        "--strict", action="store_true", help="Exit non-zero when mismatches are found."
    )
    args = ap.parse_args()

    epic_filter = _parse_epic_filter(args.epic or "")
    candidates = _load_candidates(
        args.setup_file,
        epic_filter=epic_filter,
        valid_only_today=(not bool(args.include_non_today)),
    )
    if not candidates:
        print("No eligible next-day-touch candidates found in setup file.")
        return 0

    if not bool(args.check_dynamic):
        print(
            f"Candidates: {len(candidates)} | Dynamic parity checks skipped by design "
            f"(next-day-touch defers regime/HTF to stream). Use --check-dynamic to compare them."
        )
        return 0

    cmd = StreamEntriesCommand()
    cmd.debug = False
    cmd._daily_cache = {}
    cmd._today_bar = {}
    cmd._last_daily_refresh_at = {}
    cmd._vse_runner = None

    checked = 0
    mismatches: List[Dict[str, Any]] = []
    skipped = 0

    for cand in candidates:
        df_daily = _load_candles_cache(cand.epic, resolution="DAY")
        if df_daily is None or df_daily.empty:
            skipped += 1
            continue
        try:
            overrides = dict(
                _strategy_param_overrides(
                    "Volume Second Entry", epic=cand.epic, symbol=cand.symbol
                )
                or {}
            )
        except Exception:
            overrides = {}
        overrides = apply_vse_filter_defaults(overrides)
        skip_weekends = bool(
            overrides.get(
                "skip_weekends", (not _is_crypto_epic(cand.epic, cand.symbol))
            )
        )
        df_chk = _apply_weekend_filter(df_daily.copy(), skip_weekends)
        if df_chk is None or df_chk.empty:
            skipped += 1
            continue
        try:
            mid = float(pd.to_numeric(df_chk["close"], errors="coerce").iloc[-1])
        except Exception:
            skipped += 1
            continue
        if not math.isfinite(mid):
            skipped += 1
            continue

        setup_res = _setup_checks(df_chk, cand.side, overrides)
        stream_res = _stream_checks(
            cmd,
            epic=cand.epic,
            side=cand.side,
            mid=mid,
            regime_mode=str(setup_res["mode"]),
            htf_mode=str(setup_res["htf_mode"]),
            overrides=overrides,
            skip_weekends=_as_bool(
                overrides.get(
                    "skip_weekends", (not _is_crypto_epic(cand.epic, cand.symbol))
                )
            ),
        )
        checked += 1

        mismatch_fields: List[str] = []
        if setup_res["regime_ok"] != stream_res["regime_ok"]:
            mismatch_fields.append("regime_ok")
        if setup_res["htf_ok"] != stream_res["htf_ok"]:
            mismatch_fields.append("htf_ok")
        s_reg = (setup_res.get("regime_info") or {}).get("regime")
        t_reg = (stream_res.get("regime_info") or {}).get("regime")
        if (s_reg is not None or t_reg is not None) and s_reg != t_reg:
            mismatch_fields.append("regime")
        s_wma = (setup_res.get("htf_info") or {}).get("htf_wma")
        t_wma = (stream_res.get("htf_info") or {}).get("htf_wma")
        if (s_wma is not None or t_wma is not None) and not _eq_float(s_wma, t_wma):
            mismatch_fields.append("htf_wma")

        if mismatch_fields:
            mismatches.append(
                {
                    "epic": cand.epic,
                    "side": cand.side,
                    "signal_id": cand.signal_id,
                    "fields": mismatch_fields,
                    "setup": {
                        "regime_ok": setup_res["regime_ok"],
                        "htf_ok": setup_res["htf_ok"],
                        "regime_info": setup_res.get("regime_info"),
                        "htf_info": setup_res.get("htf_info"),
                    },
                    "stream": {
                        "regime_ok": stream_res["regime_ok"],
                        "htf_ok": stream_res["htf_ok"],
                        "regime_info": stream_res.get("regime_info"),
                        "htf_info": stream_res.get("htf_info"),
                    },
                }
            )

    print(
        f"Candidates: {len(candidates)} | Checked: {checked} | Skipped: {skipped} | Mismatches: {len(mismatches)}"
    )
    if mismatches:
        for m in mismatches:
            print(
                f"[MISMATCH] {m.get('epic')} {m.get('side')} fields={','.join(m.get('fields') or [])} "
                f"signal_id={m.get('signal_id') or '-'}"
            )
    else:
        print(
            "Parity OK: setup deterministic checks match stream deterministic checks."
        )

    if mismatches and bool(args.strict):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
