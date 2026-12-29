"""Durable per-demo-deal LIVE intent; an uncertain POST is never replayed.

Files are local runtime state, not strategy parameters. The journal is the
source of truth for the live leg even if a concurrent legacy trade-file writer
overwrites the denormalized broker_accounts field.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from core.capital_account import ExecutionDeferred

MIRROR_ENTRY_WINDOW_SECONDS = 30.0
MIRROR_RETRY_SECONDS = 1.0
MIRROR_RECONCILE_SECONDS = 30.0
UNCERTAIN_STATES = frozenset({"submitting", "unknown"})
TERMINAL_STATES = frozenset({"confirmed", "failed", "expired", "cancelled"})


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".mirror-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(value, output, indent=2, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def entry_window_open(signal, now=None):
    now = time.time() if now is None else now
    try:
        utc = datetime.fromtimestamp(now, timezone.utc)
        if (
            signal.get("next_day_touch")
            and signal.get("valid_date") != utc.date().isoformat()
        ):
            return False
        for key, start in (("valid_from_utc", True), ("valid_to_utc", False)):
            if signal.get(key):
                value = datetime.fromisoformat(str(signal[key]).replace("Z", "+00:00"))
                limit = value.replace(tzinfo=value.tzinfo or timezone.utc).timestamp()
                if (start and now < limit) or (not start and now >= limit):
                    return False
        return True
    except (ValueError, TypeError, OverflowError):
        return False


def check_entry_intent(job, quote=None):
    now = time.time()
    if now < job["created_at"] or now >= job["deadline"]:
        raise ExecutionDeferred("mirror_entry_deadline_expired")
    signal = job["context"]["best"]
    if not entry_window_open(signal, now):
        raise ExecutionDeferred("pre_exec_watch_inactive")
    if quote is None:
        return
    side = str(signal.get("side") or "").lower()
    stop = float(job["context"]["stop"])
    price = float(quote["price"])
    reference = float(job["context"]["entry"])
    if (
        side not in {"long", "short"}
        or not all(math.isfinite(v) and v > 0 for v in (stop, price, reference))
        or (side == "long" and stop >= reference)
        or (side == "short" and stop <= reference)
    ):
        raise ExecutionDeferred("mirror_invalid_entry_reference")
    if (side == "long" and quote["bid"] <= stop) or (
        side == "short" and quote["ofr"] >= stop
    ):
        raise ExecutionDeferred("pre_exec_stop_invalidated_before_entry")
    # Preserve the original entry opportunity, not a later catch-up trade.
    allowed = min(abs(reference - stop) * 0.10, reference * 0.0025)
    if not math.isfinite(price) or abs(price - reference) > allowed:
        raise ExecutionDeferred("mirror_entry_price_moved")


def retryable_preflight(reason):
    reason = str(reason or "").removeprefix("live_")
    return reason in {
        "pre_exec_stale_current_quote",
        "pre_exec_no_current_quote",
        "pre_exec_quote_stream_disconnected",
        "pre_exec_quote_session_mismatch",
        "pre_exec_quote_unavailable",
        "pre_exec_quote_invalid_response",
        "pre_exec_quote_epic_not_unique",
        "pre_exec_quote_invalid_snapshot",
        "pre_exec_quote_missing_timestamp",
        "pre_exec_quote_timezone_missing",
        "pre_exec_invalid_quote_timestamp",
        "pre_exec_invalid_current_quote",
        "pre_exec_market_not_tradeable",
        "pre_exec_market_details_unavailable",
        "pre_exec_size_rules_missing",
        "pre_exec_no_consensus",
        "pre_exec_quote_requires_resizing",
        "mirror_monitor_busy",
        "mirror_demo_not_persisted",
    } or reason.startswith(
        (
            "pre_exec_quote_http_",
            "pre_exec_demo_positions_",
            "pre_exec_live_positions_",
            "pre_exec_demo_login_failed_",
            "pre_submit_failed_",
            "pre_submit_journal_failed_",
            "account_",
            "login_failed",
            "open_http_401:",
            "open_http_429:",
        )
    )


class MirrorStore:
    def __init__(self, base_dir):
        self.base_dir = Path(base_dir)
        self.directory = self.base_dir / "data" / "live_mirror_intents"

    def path(self, demo_id):
        digest = hashlib.sha256(str(demo_id).encode()).hexdigest()
        return self.directory / (digest + ".json")

    @contextmanager
    def lock(self, demo_id):
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.path(demo_id).with_suffix(".lock").open("a+") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def load(self, demo_id):
        path = self.path(demo_id)
        if not path.exists():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        self.validate(value)
        if value.get("demo_id") != demo_id:
            raise ValueError("invalid mirror journal")
        return value

    @staticmethod
    def validate(job):
        try:
            valid = (
                isinstance(job, dict)
                and job["version"] == 1
                and isinstance(job["demo_id"], str)
                and bool(job["demo_id"])
                and job["state"] in TERMINAL_STATES | UNCERTAIN_STATES | {"pending"}
                and isinstance(job["context"]["best"]["instrument"]["epic"], str)
                and isinstance(job["attempts"], int)
                and job["attempts"] >= 0
                and all(
                    math.isfinite(job[k])
                    for k in ("created_at", "deadline", "next_attempt_at")
                )
                and 0
                < job["deadline"] - job["created_at"]
                <= MIRROR_ENTRY_WINDOW_SECONDS
            )
            if job["state"] == "confirmed":
                valid = (
                    valid
                    and isinstance(job["result"]["deal_id"], str)
                    and bool(job["result"]["deal_id"])
                )
            if not valid:
                raise ValueError("invalid journal")
        except (KeyError, TypeError, ValueError):
            raise ValueError("invalid mirror journal") from None

    def save(self, job):
        self.validate(job)
        job["updated_at"] = time.time()
        atomic_json(self.path(job["demo_id"]), job)

    def create(self, demo_id, context):
        existing = self.load(demo_id)
        if existing is not None:
            return existing
        now = time.time()
        job = {
            "version": 1,
            "demo_id": demo_id,
            "state": "pending",
            "created_at": now,
            "deadline": now + MIRROR_ENTRY_WINDOW_SECONDS,
            "next_attempt_at": now,
            "attempts": 0,
            "context": context,
        }
        self.save(job)
        return job

    def jobs(self):
        if not self.directory.exists():
            return []
        jobs = []
        for path in sorted(self.directory.glob("*.json")):
            job = json.loads(path.read_text(encoding="utf-8"))
            self.validate(job)
            if path != self.path(job["demo_id"]):
                raise ValueError("mirror journal filename mismatch")
            jobs.append(job)
        return jobs

    def due(self):
        due = []
        for job in self.jobs():
            needs_notice = job["state"] in {
                "failed",
                "expired",
                "cancelled",
            } and not job.get("notified")
            if (
                job["state"] not in TERMINAL_STATES
                or not job.get("published")
                or needs_notice
            ) and job.get("next_attempt_at", 0) <= time.time():
                due.append(job)
        return due


def live_metadata(job):
    state = job["state"]
    result = dict(job.get("result") or {})
    result.pop("ok", None)
    result.update(
        {
            "enabled": state == "confirmed" or state in UNCERTAIN_STATES,
            "execution_status": state,
            "attempts": job.get("attempts", 0),
            "error": job.get("error"),
            "mirror_intent_id": job["demo_id"],
        }
    )
    if state in UNCERTAIN_STATES:
        result["open_outcome_unknown"] = True
    return result


def journal_live_metadata(rec, base_dir):
    """Return authoritative metadata without silently ignoring corrupt journals."""
    demo_id = rec.get("demo_deal_id") or rec.get("id")
    if not demo_id or rec.get("dry_run"):
        return None
    try:
        job = MirrorStore(base_dir).load(demo_id)
    except (OSError, ValueError, TypeError):
        # Closing paths must not assume that corrupt metadata means no live leg.
        return {
            "enabled": True,
            "open_outcome_unknown": True,
            "error": "mirror_journal_unreadable",
        }
    if job is None:
        return None
    return live_metadata(job)
