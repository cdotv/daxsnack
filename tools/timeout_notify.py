#!/usr/bin/env python3
"""Run a command with a hard timeout and email the owner when it is killed."""

from __future__ import annotations

import argparse
import os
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


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    started = datetime.now(timezone.utc)
    cwd = os.path.abspath(args.cwd or os.getcwd())
    command = [str(part) for part in args.command]
    command_text = " ".join(command)

    print(
        f"{started.isoformat()} START timeout_notify label={args.label} "
        f"limit={format_duration(args.limit)} command={command_text}",
        flush=True,
    )
    try:
        proc = subprocess.Popen(command, cwd=cwd, start_new_session=True)
    except Exception as exc:
        print(f"timeout_notify: failed to start command: {exc}", file=sys.stderr)
        return 127

    timed_out = False
    killed = False
    try:
        exit_code = proc.wait(timeout=float(args.limit))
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
    raise SystemExit(main())
