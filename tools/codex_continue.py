"""Watch one open Codex chat and continue a turn stopped by a usage limit.

Run in a second tmux window. See ops/codex_continue.md for setup.
"""

import argparse
import fcntl
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

POLL_SECONDS = 30
RESET_GRACE = 60
RECHECK_SECONDS = 300


class WatchError(Exception):
    """A condition requiring the operator's attention."""


def timestamp(seconds):
    return time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(seconds))


def log(message):
    print(f"[{timestamp(time.time())}] {message}", flush=True)


def daemon_socket():
    result = subprocess.run(
        ["codex", "app-server", "daemon", "version"],
        capture_output=True,
        timeout=15,
    )
    if result.returncode:
        raise WatchError(
            "Start the shared server with 'codex app-server daemon start'."
        )
    return json.loads(result.stdout)["socketPath"]


@contextmanager
def connect(path):
    # Connect only to the local daemon. Never open a TCP port or read auth.json.
    try:
        import websocket
    except ImportError as exc:
        raise WatchError(
            "Install websocket-client as described in ops/codex_continue.md."
        ) from exc

    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(30)
        sock.connect(path)
        try:
            ws = websocket.create_connection(
                "ws://localhost", socket=sock, timeout=30, suppress_origin=True
            )
            sequence = 0

            def call(method, **params):
                nonlocal sequence
                sequence += 1
                ws.send(json.dumps(dict(id=sequence, method=method, params=params)))
                while True:
                    reply = json.loads(ws.recv())
                    # Ignore notifications. Never answer requests for approvals.
                    if "method" in reply or reply.get("id") != sequence:
                        continue
                    if "error" in reply:
                        if method == "account/rateLimits/read":
                            raise OSError("Could not refresh account limits.")
                        raise WatchError(
                            f"Codex rejected {method}. Check the Codex window."
                        )
                    return reply["result"]

            try:
                call(
                    "initialize",
                    clientInfo={"name": "codex_continue", "version": "1.0"},
                )
                ws.send('{"method":"initialized"}')
                yield call
            finally:
                ws.close()
        except websocket.WebSocketException as exc:
            raise OSError("Codex connection failed") from exc


def quota(call):
    account = call("account/read").get("account") or {}
    if account.get("type") != "chatgpt":
        raise WatchError("Sign in to Codex with ChatGPT first.")
    result = call("account/rateLimits/read")
    if not isinstance(result.get("ordinaryUsageAllowed"), bool):
        raise WatchError(
            "Included usage is unknown. Check /status and the Codex version."
        )
    limits = result["rateLimits"]
    if limits.get("limitId") != "codex":
        raise WatchError("Expected the standard Codex usage limits.")
    return result


def windows(snapshot):
    limits = snapshot["rateLimits"]
    return [limits[key] for key in ("primary", "secondary") if limits.get(key)]


def retry_at(snapshot, now):
    """Use reset times for scheduling only. Always recheck before sending."""
    limits = snapshot["rateLimits"]
    full = [w for w in windows(snapshot) if w["usedPercent"] >= 100]
    if (
        snapshot["ordinaryUsageAllowed"] is True
        and not full
        and not limits.get("rateLimitReachedType")
        and not limits.get("spendControlReached")
    ):
        return None
    reset = max((w.get("resetsAt") or 0 for w in full), default=0)
    if reset > now:
        return reset + RESET_GRACE
    return now + RECHECK_SECONDS


def latest(call, thread):
    info = call("thread/read", threadId=thread)["thread"]
    if info["id"] != thread or info["modelProvider"] != "openai":
        raise WatchError("Expected the specified OpenAI thread.")
    if Path(info["cwd"]).resolve() != Path.cwd():
        raise WatchError("Start the watcher in the same directory as the Codex chat.")
    status = info["status"]["type"]
    if status not in ("active", "idle", "systemError"):
        raise WatchError("Keep the chat open in Codex on this daemon.")
    turns = call(
        "thread/turns/list",
        threadId=thread,
        limit=1,
        itemsView="notLoaded",
        sortDirection="desc",
    )["data"]
    if not turns:
        raise WatchError("Submit your prompt in Codex before starting the watcher.")
    return status, turns[0]


def limited(turn):
    return (
        turn["status"] == "failed"
        and (turn.get("error") or {}).get("codexErrorInfo") == "usageLimitExceeded"
    )


def check(call, thread):
    snapshot = quota(call)
    for window in windows(snapshot):
        reset = window.get("resetsAt")
        when = timestamp(reset) if reset else "unknown"
        minutes = window.get("windowDurationMins")
        label = {300: "5-hour", 10080: "Weekly", None: "Usage"}.get(
            minutes, f"{minutes}-minute"
        )
        print(f'{label} limit, {window["usedPercent"]}% used, reset {when}')
    print(
        "Included usage available"
        if retry_at(snapshot, time.time()) is None
        else "Usage blocked"
    )
    if thread:
        status, turn = latest(call, thread)
        print(
            f'Chat {status}, latest turn {turn["status"]}, usage limit {limited(turn)}'
        )


@dataclass
class Watcher:
    thread: str
    maximum: int
    expected: str | None = None
    account_id: str | None = None
    sent: int = 0

    def poll(self, call):
        """Return seconds until the next check, or None when work is complete."""
        _, turn = latest(call, self.thread)
        if self.expected is not None and turn["id"] != self.expected:
            raise WatchError("The chat moved to another turn. Stopping.")
        if turn["status"] == "completed":
            log("Turn completed. Watcher stopped.")
            return None
        if turn["status"] == "inProgress":
            if self.expected is None:
                self.account_id = quota(call).get("accountId")
                self.expected = turn["id"]
                log("Turn running. Checking locally every 30 seconds.")
            return POLL_SECONDS
        if not limited(turn):
            raise WatchError("Turn stopped for another reason. Check Codex.")
        if self.sent >= self.maximum:
            raise WatchError("Reached --max-continues. Check Codex.")

        self.expected = turn["id"]
        snapshot = quota(call)
        if self.account_id is not None and snapshot.get("accountId") != self.account_id:
            raise WatchError("ChatGPT account changed. Stopping.")
        self.account_id = snapshot.get("accountId")
        now = time.time()
        wake = retry_at(snapshot, now)
        if wake is None:
            # Account status can lag behind a just-failed turn.
            wake = (turn.get("completedAt") or 0) + RESET_GRACE
        if wake > now:
            log(f"Usage limit. Rechecking at {timestamp(wake)}.")
            return wake - now

        # Re-read after the network round trip to avoid steering another turn.
        status, current = latest(call, self.thread)
        if status == "active" or current["id"] != self.expected or not limited(current):
            raise WatchError("Chat changed or busy. Stopping.")
        try:
            reply = call(
                "turn/start",
                threadId=self.thread,
                input=[{"type": "text", "text": "continue"}],
            )
            self.expected = reply["turn"]["id"]
        except (OSError, ValueError, TypeError, KeyError) as exc:
            # A lost acknowledgement is not proof the request failed.
            raise WatchError(
                "Delivery uncertain. Check Codex before restarting."
            ) from exc
        self.sent += 1
        log(f"Sent continue ({self.sent}/{self.maximum}).")
        return POLL_SECONDS

    def run(self, path):
        failures = 0
        while True:
            try:
                with connect(path) as call:
                    delay = self.poll(call)
                if delay is None:
                    return
                failures = 0
            except OSError as exc:
                failures += 1
                if failures >= 4:
                    raise WatchError(
                        "Could not read Codex status after four attempts."
                    ) from exc
                log("Codex unavailable. Retrying the status check in one minute.")
                delay = 60
            time.sleep(delay)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--thread", type=UUID, help="chat UUID shown by /status")
    parser.add_argument(
        "--check", action="store_true", help="show status and exit without sending"
    )
    parser.add_argument(
        "--max-continues", type=int, default=10, help="limit per run (default 10)"
    )
    args = parser.parse_args()
    if not args.check and not args.thread:
        parser.error("supply --thread UUID to watch a chat, or use --check")
    if args.max_continues < 1:
        parser.error("--max-continues must be positive")
    os.umask(0o077)
    thread = str(args.thread) if args.thread else None
    path = daemon_socket()
    if args.check:
        with connect(path) as call:
            check(call, thread)
        return
    directory = Path.home() / ".cache" / "codex-continue"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / f"{thread}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WatchError("Another watcher already owns this chat.") from exc
        log(f"Watching {thread}. Press Ctrl-C here to stop.")
        Watcher(thread, args.max_continues).run(path)


if __name__ == "__main__":
    try:
        main()
    except WatchError as error:
        sys.exit(str(error))
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError):
        sys.exit("Could not verify Codex state. Check the daemon and CLI version.")
    except KeyboardInterrupt:
        sys.exit(130)
