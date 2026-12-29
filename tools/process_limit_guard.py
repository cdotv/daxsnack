#!/usr/bin/env python3
"""Lightweight process/thread limit guard for cron.

This intentionally avoids Django, pandas, numpy, ps, and other heavy imports so
it can still run when the account is under task pressure.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.input_validation import data_file


@dataclass
class ProcInfo:
    pid: int
    threads: int
    state: str
    name: str
    cmd: str


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _parse_status(text: str) -> tuple[Optional[int], int, str, str]:
    uid: Optional[int] = None
    threads = 1
    state = "?"
    name = "?"
    for raw in text.splitlines():
        if raw.startswith("Uid:"):
            parts = raw.split()
            if len(parts) >= 2:
                try:
                    uid = int(parts[1])
                except Exception:
                    uid = None
        elif raw.startswith("Threads:"):
            parts = raw.split()
            if len(parts) >= 2:
                try:
                    threads = max(int(parts[1]), 1)
                except Exception:
                    threads = 1
        elif raw.startswith("State:"):
            state = raw.split(":", 1)[1].strip()
        elif raw.startswith("Name:"):
            name = raw.split(":", 1)[1].strip()
    return uid, threads, state, name


def _cmdline(proc_dir: Path, fallback: str) -> str:
    try:
        raw = proc_dir.joinpath("cmdline").read_bytes()
        cmd = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        if cmd:
            return cmd
    except Exception:
        pass
    return fallback


def collect_processes(uid: Optional[int] = None) -> list[ProcInfo]:
    target_uid = os.getuid() if uid is None else int(uid)
    out: list[ProcInfo] = []
    for proc_dir in Path("/proc").iterdir():
        if not proc_dir.name.isdigit():
            continue
        status = _read_text(proc_dir / "status")
        if not status:
            continue
        proc_uid, threads, state, name = _parse_status(status)
        if proc_uid != target_uid:
            continue
        pid = int(proc_dir.name)
        out.append(
            ProcInfo(
                pid=pid,
                threads=threads,
                state=state,
                name=name,
                cmd=_cmdline(proc_dir, name),
            )
        )
    return out


def _task_limit() -> Optional[int]:
    try:
        import resource

        soft, _hard = resource.getrlimit(resource.RLIMIT_NPROC)
        if isinstance(soft, int) and soft > 0:
            return soft
    except Exception:
        return None
    return None


def _format_report(
    procs: Iterable[ProcInfo],
    *,
    level: str,
    top: int,
    message: str,
) -> str:
    rows = sorted(procs, key=lambda p: (-p.threads, p.pid))
    total_processes = len(rows)
    total_tasks = sum(p.threads for p in rows)
    limit = _task_limit()
    ts = datetime.now().astimezone().isoformat(timespec="seconds")
    lines = [
        f"{ts} {level}: {message}",
        f"tasks={total_tasks} processes={total_processes} limit={limit if limit is not None else 'unknown'}",
        "top_by_threads:",
    ]
    for proc in rows[: max(int(top), 0)]:
        cmd = " ".join(proc.cmd.split())
        if len(cmd) > 220:
            cmd = cmd[:217] + "..."
        lines.append(
            f"  pid={proc.pid} threads={proc.threads} state={proc.state} name={proc.name} cmd={cmd}"
        )
    return "\n".join(lines) + "\n"


def _append_log(path: str, text: str) -> None:
    if not path:
        return
    path = data_file(path, ".log", ".txt")
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(text)


def _load_restart_state(path: str) -> dict[str, float]:
    if not path:
        return {}
    try:
        data = json.loads(Path(data_file(path)).read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_restart_state(path: str, state: dict[str, float]) -> None:
    if not path:
        return
    p = Path(data_file(path))
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=p.parent, delete=False, encoding="utf-8"
    ) as tmp:
        json.dump(state, tmp, sort_keys=True)
    try:
        os.replace(tmp.name, p)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _supervisor_targets(requested: list[str]) -> list[str]:
    """Resolve names against the local supervisor before restarting any target."""
    syntax = re.compile(
        r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,80}(?::(?:[a-zA-Z0-9_.-]{1,80}|\*))?"
    )
    for name in requested:
        if not syntax.fullmatch(name) or name.lower() == "all":
            raise ValueError("Invalid supervisor target")

    # The scheduled emergency recovery must also work under process pressure.
    # Other names are selected only from the supervisor's own inventory.
    approved = {"streams:*": "streams:*"}
    if any(name not in approved for name in requested):
        status = subprocess.run(
            ["supervisorctl", "status"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        # Supervisor also returns nonzero for stopped processes.
        for line in status.stdout.splitlines():
            fields = line.split()
            if len(fields) < 2 or fields[1] not in {
                "STOPPED",
                "STARTING",
                "RUNNING",
                "BACKOFF",
                "STOPPING",
                "EXITED",
                "FATAL",
                "UNKNOWN",
            }:
                continue
            name = fields[0]
            if syntax.fullmatch(name) and name.lower() != "all":
                approved[name] = name
                if ":" in name:
                    group = name.partition(":")[0] + ":*"
                    approved[group] = group
    if any(name not in approved for name in requested):
        raise ValueError("Unknown supervisor target")
    return [approved[name] for name in requested]


def _maybe_restart_supervisor(args: argparse.Namespace, report: str) -> str:
    targets = [str(t).strip() for t in args.restart_supervisor if str(t).strip()]
    if not targets:
        return ""
    state = _load_restart_state(args.restart_state)
    now = time.time()
    last = float(state.get("last_restart_ts", 0.0) or 0.0)
    cooldown = max(int(args.restart_cooldown_sec), 0)
    if last > 0 and now - last < cooldown:
        return (
            report
            + f"restart skipped: cooldown active ({int(now - last)}s/{cooldown}s)\n"
        )

    results: list[str] = []
    for target in _supervisor_targets(targets):
        cmd = ["supervisorctl", "restart", target]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=90, check=False
            )
            text = (proc.stdout or proc.stderr or "").strip()
            results.append(f"{' '.join(cmd)} exit={proc.returncode} {text}")
        except Exception as exc:
            results.append(f"{' '.join(cmd)} failed: {exc}")
    state["last_restart_ts"] = now
    _save_restart_state(args.restart_state, state)
    return report + "\n".join(results) + "\n"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Warn or act before RLIMIT_NPROC is exhausted."
    )
    p.add_argument("--warn-tasks", type=int, default=650)
    p.add_argument("--critical-tasks", type=int, default=850)
    p.add_argument("--warn-processes", type=int, default=0)
    p.add_argument("--critical-processes", type=int, default=0)
    p.add_argument("--top", type=int, default=12)
    p.add_argument("--log", default="")
    p.add_argument("--always-log", action="store_true")
    p.add_argument(
        "--restart-supervisor",
        action="append",
        default=[],
        help="Optional supervisor target to restart when critical, e.g. 'streams:*'.",
    )
    p.add_argument("--restart-cooldown-sec", type=int, default=900)
    p.add_argument("--restart-state", default="data/process_limit_guard_state.json")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    procs = collect_processes()
    total_tasks = sum(p.threads for p in procs)
    total_processes = len(procs)

    critical = total_tasks >= args.critical_tasks or (
        args.critical_processes > 0 and total_processes >= args.critical_processes
    )
    warning = (
        critical
        or total_tasks >= args.warn_tasks
        or (args.warn_processes > 0 and total_processes >= args.warn_processes)
    )

    if critical:
        report = _format_report(
            procs,
            level="CRITICAL",
            top=args.top,
            message="process/thread budget is near exhaustion",
        )
        restart_report = _maybe_restart_supervisor(args, report)
        _append_log(args.log, restart_report or report)
        if not args.log:
            print(restart_report or report, end="")
        return 2

    if warning or args.always_log:
        report = _format_report(
            procs,
            level="WARN" if warning else "OK",
            top=args.top,
            message="process/thread budget check",
        )
        _append_log(args.log, report)
        if not args.log:
            print(report, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
