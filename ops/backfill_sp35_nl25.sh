#!/usr/bin/env bash
# Run from the DAXSnack root with the demo price feed and the virtualenv active.
# Example after the Christmas Eve close: bash ops/backfill_sp35_nl25.sh 2026-12-24
set -eu
umask 077
python - "$@" <<'PY'
import datetime
from pathlib import Path
import subprocess
import sys

import pandas as pd
from decouple import config
from core import capital_auth as auth
from core.management.commands import fetch_candles as fc

if auth.CAPITAL_BASE != auth.DEMO_CAPITAL_BASE or auth.live_new_trades_enabled():
    raise SystemExit("Use the isolated demo environment")

if len(sys.argv) != 2:
    raise SystemExit(
        "Supply the last completed session date (YYYY-MM-DD) for both indices"
    )
expected = datetime.date.fromisoformat(sys.argv[1])
subprocess.run(
    [
        sys.executable,
        "manage.py",
        "fetch_candles",
        "--epic",
        "SP35|NL25",
        "--max",
        "1000",
        "--hourly-days",
        "1500",
    ],
    check=True,
)


def read(epic, bar):
    return pd.read_csv(
        f"data/candles/{epic}_{bar}.csv", index_col="date", parse_dates=True
    )


headers = None
for epic in ("SP35", "NL25"):
    day, hour = read(epic, "DAY"), read(epic, "HOUR")
    for bars in (day, hour):
        if bars.empty or bars.index.max().date() != expected:
            raise SystemExit(f"Check the latest completed session for {epic}")
        if not bars.index.is_unique or not bars.index.is_monotonic_increasing:
            raise SystemExit(f"Check {epic} candle timestamps")
    # The first hourly page may begin mid-session.
    first = hour.index.min().normalize() + pd.Timedelta(days=1)
    end = day.index.min() - pd.Timedelta(seconds=1)
    if len(day) < 1000 and first < end:
        if headers is None:
            headers = auth.get_token_headers_with_retry()
            headers["X-CAP-API-KEY"] = config("CAPITAL_API_KEY")
        status, data = fc._capital_get_prices(
            f"{auth.DEMO_CAPITAL_BASE}/api/v1/prices/{epic}",
            headers,
            {
                "resolution": "DAY",
                "max": 1000,
                "from": fc._fmt_ts(first),
                "to": fc._fmt_ts(end),
            },
        )
        if status != 200 or not data.get("prices"):
            raise SystemExit(f"{epic} missing earlier history")
        fc._save_candles_cache(epic, fc._parse_prices_to_df(data["prices"]), "DAY")
        day = read(epic, "DAY")
    recent = day.tail(1000)
    required = [
        "volume",
        "open",
        "high",
        "low",
        "close",
        "open_bid",
        "open_ask",
        "close_bid",
        "close_ask",
    ]
    for bars in (recent, hour.loc[hour.index >= recent.index.min()]):
        if bars[required].isna().any().any():
            raise SystemExit(f"Missing candle fields for {epic}")
    if (recent.volume <= 0).any():
        raise SystemExit(f"Check {epic} daily volume")
    grouped = hour.groupby(hour.index.normalize())
    if len(recent) < 1000 or not recent.index.isin(grouped.groups).all():
        raise SystemExit(f"{epic} needs more history")
    for column, values in (
        ("open", grouped.open.first()),
        ("close", grouped.close.last()),
    ):
        if not (recent[column] - values.reindex(recent.index)).abs().le(1e-6).all():
            raise SystemExit(f"Check {epic} hourly {column} against DAY")
    print(f"{epic} DAY={len(day)} HOUR={len(hour)} last={recent.index.max().date()}")

# A nonempty weekly list takes precedence over the manual catalog on DS.
# Leave that list alone during a candle fetch, but flag any missing gate inputs.
weekly = Path("data/best_strategies.json")
if weekly.is_file():
    from tools.vse_build_instrument_gate import _load_best_rows

    rows = _load_best_rows(str(weekly), ["sp35", "nl25"], "Volume Second Entry")
    found = {row.get("epic") or row.get("instrument_epic") for row in rows}
    missing = sorted({"SP35", "NL25"} - found)
    if missing:
        print(
            f"WARNING: {', '.join(missing)} missing from {weekly}. "
            "Refresh the full 21-instrument weekly backtest before building the gate.",
            file=sys.stderr,
        )
PY
