"""Simulate Codex responses without a login, network, or real wait."""

import io
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from tools import codex_continue as runner


class CodexContinueTests(unittest.TestCase):
    def setUp(self):
        self.watcher = runner.Watcher("one-chat", 2)
        self.thread = {
            "id": "one-chat",
            "modelProvider": "openai",
            "cwd": str(Path.cwd()),
            "status": {"type": "systemError"},
        }
        self.turn = {
            "id": "first",
            "status": "failed",
            "completedAt": 800,
            "error": {"codexErrorInfo": "usageLimitExceeded"},
        }
        self.short = {"usedPercent": 0, "resetsAt": 2000, "windowDurationMins": 300}
        self.week = {"usedPercent": 10, "resetsAt": 9000, "windowDurationMins": 10080}
        self.quota = {
            "ordinaryUsageAllowed": True,
            "accountId": "account",
            "rateLimits": {
                "limitId": "codex",
                "primary": self.short,
                "secondary": self.week,
            },
        }
        self.sent = []
        self.now = self.enterContext(
            patch.object(runner.time, "time", return_value=1000)
        )
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def call(self, method, **params):
        if method == "account/read":
            return {"account": {"type": "chatgpt", "email": "operator@example.org"}}
        if method == "account/rateLimits/read":
            return self.quota
        self.assertEqual(params["threadId"], "one-chat")
        if method == "thread/read":
            return {"thread": self.thread}
        if method == "thread/turns/list":
            self.assertEqual(params["itemsView"], "notLoaded")
            self.assertEqual(params["limit"], 1)
            return {"data": [self.turn.copy()]}
        self.assertEqual(method, "turn/start")
        self.assertEqual(params["input"], [{"type": "text", "text": "continue"}])
        self.sent.append(self.turn["id"])
        self.turn = {"id": f"next-{len(self.sent)}", "status": "inProgress"}
        return {"turn": self.turn}

    def test_running_then_two_limits_then_done(self):
        failure = self.turn.copy()
        self.turn["status"] = "inProgress"
        self.assertEqual(self.watcher.poll(self.call), runner.POLL_SECONDS)
        for reset in (2000, 4000):
            self.turn.update(failure, id=self.turn["id"])
            self.short.update(usedPercent=100, resetsAt=reset)
            self.quota["ordinaryUsageAllowed"] = False
            wait = self.watcher.poll(self.call)
            self.assertEqual(wait, reset + 60 - self.now.return_value)
            self.now.return_value += wait
            self.short["usedPercent"] = 0
            self.quota["ordinaryUsageAllowed"] = True
            self.watcher.poll(self.call)
        self.turn["status"] = "completed"
        self.assertIsNone(self.watcher.poll(self.call))
        self.assertEqual(self.sent, ["first", "next-1"])

    def test_wait_for_later_full_window_and_recheck(self):
        self.week["usedPercent"] = self.short["usedPercent"] = 100
        self.assertEqual(self.watcher.poll(self.call), 8060)
        self.now.return_value = 9060
        self.assertEqual(self.watcher.poll(self.call), runner.RECHECK_SECONDS)
        self.assertEqual(self.sent, [])

    def test_missing_reset_and_explicit_denial_both_wait(self):
        self.short.update(usedPercent=100, resetsAt=None)
        self.assertEqual(self.watcher.poll(self.call), runner.RECHECK_SECONDS)
        self.short["usedPercent"] = 0
        self.quota["ordinaryUsageAllowed"] = False
        self.assertEqual(self.watcher.poll(self.call), runner.RECHECK_SECONDS)
        self.assertEqual(self.sent, [])

    def test_fresh_limit_with_stale_account_response_waits(self):
        self.turn["completedAt"] = 995
        self.assertEqual(self.watcher.poll(self.call), 55)
        self.assertEqual(self.sent, [])

    def test_unknown_allowance_stops(self):
        self.quota["ordinaryUsageAllowed"] = None
        with self.assertRaises(runner.WatchError):
            self.watcher.poll(self.call)
        self.assertEqual(self.sent, [])

    def test_no_retry_for_interrupt_errors_or_limit_text(self):
        for status, code in [
            ("interrupted", "usageLimitExceeded"),
            ("failed", "contextWindowExceeded"),
            ("failed", "rateLimitExceeded"),
            ("failed", "unauthorized"),
            ("failed", None),
        ]:
            with self.subTest(status=status, code=code):
                self.turn.update(
                    status=status,
                    error={
                        "codexErrorInfo": code,
                        "message": "You've hit your usage limit.",
                    },
                )
                with self.assertRaises(runner.WatchError):
                    self.watcher.poll(self.call)
        self.assertEqual(self.sent, [])

    def test_manual_turn_during_quota_check(self):
        def changed(method, **params):
            if method == "account/rateLimits/read":
                self.turn["id"] = "manual"
            return self.call(method, **params)

        with self.assertRaisesRegex(runner.WatchError, "changed"):
            self.watcher.poll(changed)
        self.assertEqual(self.sent, [])

    def test_changed_account_stops(self):
        self.short["usedPercent"] = 100
        self.watcher.poll(self.call)
        self.short["usedPercent"] = 0
        self.quota["accountId"] = "different"
        with self.assertRaisesRegex(runner.WatchError, "account changed"):
            self.watcher.poll(self.call)
        self.assertEqual(self.sent, [])

    def test_busy_unloaded_and_wrong_workspace_stop(self):
        for status in ("active", "notLoaded"):
            self.thread["status"]["type"] = status
            with self.assertRaises(runner.WatchError):
                self.watcher.poll(self.call)
        self.thread.update(status={"type": "idle"}, cwd="/different-workspace")
        with self.assertRaises(runner.WatchError):
            self.watcher.poll(self.call)
        self.assertEqual(self.sent, [])

    def test_limit_on_automatic_sends(self):
        self.watcher.sent = self.watcher.maximum
        with self.assertRaisesRegex(runner.WatchError, "max-continues"):
            self.watcher.poll(self.call)
        self.assertEqual(self.sent, [])

    def test_check_does_not_send_or_disclose_account(self):
        runner.check(self.call, "one-chat")
        self.assertNotIn("operator@example.org", self.output.getvalue())
        self.assertEqual(self.sent, [])

    def test_retry_status_but_never_retry_uncertain_send(self):
        def lose_reply(method, **params):
            result = self.call(method, **params)
            if method == "turn/start":
                raise OSError("connection lost")
            return result

        with (
            patch.object(
                runner, "connect", side_effect=[OSError(), nullcontext(lose_reply)]
            ),
            patch.object(runner.time, "sleep") as sleep,
            self.assertRaisesRegex(runner.WatchError, "Delivery uncertain"),
        ):
            self.watcher.run("socket")
        sleep.assert_called_once_with(60)
        self.assertEqual(self.sent, ["first"])
