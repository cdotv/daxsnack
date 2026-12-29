"""Isolate a candle refresh while keeping instrument data out of the command line."""

import subprocess
import sys

from core.input_validation import ROOT, instrument_code


def refresh_candles(
    epic: str,
    *,
    daily_max: int = 30,
    include_hourly: bool = False,
    hourly_days: int | None = None,
) -> subprocess.CompletedProcess[str]:
    code = instrument_code(epic)
    cmd = [
        sys.executable,
        str(ROOT / "manage.py"),
        "fetch_candles",
        "--epic-stdin",
        "--max",
        str(max(1, int(daily_max))),
        "--merge-today",
    ]
    if include_hourly:
        cmd.append("--hourly")
        if hourly_days is not None and int(hourly_days) > 0:
            cmd.extend(["--hourly-days", str(int(hourly_days))])
    return subprocess.run(cmd, input=code, capture_output=True, text=True)
