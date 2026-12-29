#!/usr/bin/env python3
"""Run a command with a hard timeout and email the owner when it is killed."""

from __future__ import annotations

import argparse
import os
import json
import re
import stat
from pathlib import Path
import signal
import socket
import subprocess
import sys
from datetime import datetime, timezone
from typing import Sequence

HERE = os.path.abspath(os.path.dirname(__file__))
ROOT = os.path.abspath(os.path.join(HERE, os.pardir))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def parse_duration(text: str) -> float:
    raw = str(text or "").strip().lower()
    if not raw:
        raise argparse.ArgumentTypeError("duration must not be empty")
    units = {
        "s": 1.0,
        "sec": 1.0,
        "secs": 1.0,
        "second": 1.0,
        "seconds": 1.0,
        "m": 60.0,
        "min": 60.0,
        "mins": 60.0,
        "minute": 60.0,
        "minutes": 60.0,
        "h": 3600.0,
        "hr": 3600.0,
        "hrs": 3600.0,
        "hour": 3600.0,
        "hours": 3600.0,
    }
    for suffix, mult in sorted(units.items(), key=lambda item: -len(item[0])):
        if raw.endswith(suffix):
            num = raw[: -len(suffix)].strip()
            break
    else:
        num = raw
        mult = 1.0
    try:
        value = float(num)
    except Exception as exc:
        raise argparse.ArgumentTypeError(f"invalid duration: {text!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError("duration must be positive")
    return value * mult


def format_duration(seconds: float) -> str:
    seconds = float(seconds)
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{int(seconds / 3600)}h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds / 60)}m"
    return f"{seconds:.0f}s" if seconds.is_integer() else f"{seconds:.2f}s"


def normalize_exit_code(exit_code: int | None) -> int:
    if exit_code is None:
        return 1
    if exit_code < 0:
        return 128 + abs(int(exit_code))
    return int(exit_code)


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a command with timeout and owner email on timeout.",
        usage="timeout_notify.py --label LABEL --limit 10m [--kill-after 30s] -- command ...",
    )
    parser.add_argument(
        "--label", required=True, help="Human-readable job label for logs/email."
    )
    parser.add_argument(
        "--limit",
        required=True,
        type=parse_duration,
        help="Timeout, e.g. 90s, 10m, 6h.",
    )
    parser.add_argument(
        "--kill-after",
        default=30.0,
        type=parse_duration,
        help="Grace period after SIGTERM before SIGKILL.",
    )
    parser.add_argument(
        "--cwd", default=None, help="Optional working directory for the child command."
    )
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if args.command and args.command[0] == "--":
        args.command = args.command[1:]
    if not args.command:
        parser.error("missing command after --")
    return args


def _send_owner_email(subject: str, body: str) -> bool:
    try:
        os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
        import django

        django.setup()
        from django.conf import settings
        from django.core.mail import send_mail

        owner = getattr(settings, "NOTIFY_EMAIL", None) or getattr(
            settings, "DEFAULT_FROM_EMAIL", None
        )
        if not owner:
            print(
                "timeout_notify: owner email skipped because NOTIFY_EMAIL is not configured",
                file=sys.stderr,
            )
            return False
        send_mail(subject, body, None, [owner], fail_silently=False)
        return True
    except Exception as exc:
        print(f"timeout_notify: owner email failed: {exc}", file=sys.stderr)
        return False


def _terminate_process_group(
    proc: subprocess.Popen[object], grace_seconds: float
) -> tuple[int | None, bool]:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except Exception as exc:
        print(
            f"timeout_notify: SIGTERM failed for pid={proc.pid}: {exc}", file=sys.stderr
        )

    killed = False
    try:
        return proc.wait(timeout=max(float(grace_seconds), 0.0)), killed
    except subprocess.TimeoutExpired:
        killed = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except Exception as exc:
            print(
                f"timeout_notify: SIGKILL failed for pid={proc.pid}: {exc}",
                file=sys.stderr,
            )
        return proc.wait(), killed


def _configured_job(argv):
    """Custom jobs must match complete, operator-maintained argv entries."""
    config = Path.home() / ".config" / "daxsnack" / "timeout-jobs.json"
    if not config.exists():
        return None
    with os.fdopen(os.open(config, os.O_RDONLY | os.O_NOFOLLOW)) as handle:
        metadata = os.fstat(handle.fileno())
        if (
            metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
            or not stat.S_ISREG(metadata.st_mode)
        ):
            raise ValueError("Expected owner-only timeout configuration")
        jobs = json.load(handle)
    if not isinstance(jobs, list):
        raise ValueError("Expected an array of allowed argument lists")
    for approved in jobs:
        if (
            isinstance(approved, list)
            and approved
            and approved == argv
            and os.path.isabs(approved[0])
        ):
            return approved
    return None


def _project_job(args: list[str]) -> list[str]:
    """Build the arguments for one of the project's two Python entry points."""
    if not isinstance(args, list) or not all(isinstance(part, str) for part in args):
        raise ValueError("Expected a list of scheduler arguments")
    if len(args) < 2 or args[0] not in {
        sys.executable,
        "python",
        "python3",
        "python3.11",
    }:
        raise ValueError("Expected the scheduler's Python interpreter")
    script = args[1]
    result = [sys.executable]
    if script in {"backtest_all.py", os.path.join(ROOT, "backtest_all.py")}:
        result.append(os.path.join(ROOT, "backtest_all.py"))
        tail = args[2:]
    elif script in {"manage.py", os.path.join(ROOT, "manage.py")} and len(args) >= 3:
        commands = (
            "account_snapshot",
            "auto_execute_setup",
            "build_home_payload",
            "close_position",
            "daily_trade",
            "execute_setup",
            "fetch_candles",
            "monitor_vse_exits",
            "place_extreme_stop",
            "setup_of_the_day",
            "stream_benchmarks",
            "stream_open_trades",
            "stream_vse_entries",
            "stream_vse_stops",
            "stream_vse_trail_touch",
            "update_epics",
            "update_stop",
            "update_version",
            "vse_exit_color_test",
            "vse_gslo_compat",
        )
        job = next((name for name in commands if name == args[2]), None)
        if not job:
            raise ValueError("Unapproved management command")
        result.extend([os.path.join(ROOT, "manage.py"), job])
        tail = args[3:]
    else:
        raise ValueError("Unapproved scheduled program")
    for part in tail:
        if (
            not re.fullmatch(r"[a-zA-Z0-9_.,:/ |+=@%~-]{1,8192}", part)
            or ".." in part.split("/")
            or (
                part.startswith("--")
                and any(
                    flag.startswith(part.partition("=")[0])
                    for flag in ("--settings", "--pythonpath")
                )
            )
        ):
            raise ValueError("Unsafe scheduler argument")
        result.append(part)
    return result


def _run_project_job() -> int:
    """Parse the job again in the child. Never interpret a script path or shell text."""
    command = _project_job(json.load(sys.stdin))
    if command[1] == os.path.join(ROOT, "manage.py"):
        from manage import main as entry
    else:
        from backtest_all import main as entry

    sys.argv = command[1:]
    return entry() or 0


def _start_job(command: Sequence[str], cwd: str) -> tuple[subprocess.Popen, str | None]:
    if os.path.realpath(cwd) != os.path.realpath(ROOT):
        raise ValueError("Start scheduled tasks from the project directory")
    args = list(command)
    custom = _configured_job(args)
    if custom:
        # Only the owner's exact configured vector may start an external program.
        return subprocess.Popen(custom, cwd=ROOT, start_new_session=True), None
    payload = json.dumps(_project_job(args))
    proc = subprocess.Popen(
        [
            sys.executable,
            "-I",
            os.path.join(HERE, "timeout_notify.py"),
            "--run-project-job",
        ],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    return proc, payload


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    started = datetime.now(timezone.utc)
    cwd = os.path.abspath(args.cwd or os.getcwd())
    command_text = os.path.basename(args.command[0])

    print(
        f"{started.isoformat()} START timeout_notify label={args.label} "
        f"limit={format_duration(args.limit)} command={command_text}",
        flush=True,
    )
    try:
        proc, payload = _start_job(args.command, cwd)
    except Exception as exc:
        print(f"timeout_notify: failed to start command: {exc}", file=sys.stderr)
        return 127

    timed_out = False
    killed = False
    try:
        if payload is None:
            exit_code = proc.wait(timeout=float(args.limit))
        else:
            proc.communicate(input=payload, timeout=float(args.limit))
            exit_code = proc.returncode
    except subprocess.TimeoutExpired:
        timed_out = True
        timeout_at = datetime.now(timezone.utc)
        print(
            f"{timeout_at.isoformat()} TIMEOUT timeout_notify label={args.label} "
            f"pid={proc.pid} limit={format_duration(args.limit)} sending SIGTERM",
            file=sys.stderr,
            flush=True,
        )
        exit_code, killed = _terminate_process_group(proc, float(args.kill_after))
        if proc.stdin is not None:
            proc.stdin.close()
        finished = datetime.now(timezone.utc)
        runtime = (finished - started).total_seconds()
        body = "\n".join(
            [
                "A scheduled daxsnack command exceeded its timeout and was killed.",
                "",
                f"Label: {args.label}",
                f"Host: {socket.gethostname()}",
                f"Working directory: {cwd}",
                f"PID: {proc.pid}",
                f"Timeout: {format_duration(args.limit)}",
                f"SIGTERM grace: {format_duration(args.kill_after)}",
                f"SIGKILL used: {'yes' if killed else 'no'}",
                f"Child exit after termination: {exit_code}",
                f"Started UTC: {started.isoformat()}",
                f"Finished UTC: {finished.isoformat()}",
                f"Runtime seconds: {runtime:.2f}",
                "",
                "Command:",
                command_text,
            ]
        )
        subject = f"Timeout killed scheduled job: {args.label}"
        sent = _send_owner_email(subject, body)
        print(
            f"{finished.isoformat()} END timeout_notify label={args.label} "
            f"timeout=yes email_sent={'yes' if sent else 'no'} exit=124",
            file=sys.stderr,
            flush=True,
        )
        return 124

    finished = datetime.now(timezone.utc)
    print(
        f"{finished.isoformat()} END timeout_notify label={args.label} "
        f"timeout={'yes' if timed_out else 'no'} exit={exit_code}",
        flush=True,
    )
    return normalize_exit_code(exit_code)


if __name__ == "__main__":
    if sys.argv[1:] == ["--run-project-job"]:
        raise SystemExit(_run_project_job())
    raise SystemExit(main())
