import os
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import private_git_automation
from tools.private_git_automation import AutomationError, _decode_paths


class PrivateGitAutomationTests(unittest.TestCase):
    def test_decode_paths_rejects_unsafe_and_non_python_paths(self):
        with self.assertRaises(AutomationError):
            _decode_paths(b"../outside.py\0")
        with self.assertRaises(AutomationError):
            _decode_paths(b"README.md\0")
        with self.assertRaises(AutomationError):
            _decode_paths(b"bad-\xff.py\0")

    def test_format_and_check_touch_only_staged_python_files(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            automation_root = root / ".automation"
            config = root / "pyproject.toml"
            changed = root / "changed.py"
            untouched = root / "untouched.py"
            config.write_text(
                '[tool.black]\nline-length = 88\ntarget-version = ["py311"]\n',
                encoding="utf-8",
            )
            changed.write_text("value=  1\n", encoding="utf-8")
            untouched.write_text("other=  2\n", encoding="utf-8")
            self._git(root, "init", "--quiet")
            self._git(root, "add", "pyproject.toml", "changed.py")

            with (
                patch.object(private_git_automation, "PRIVATE_ROOT", root),
                patch.object(
                    private_git_automation,
                    "AUTOMATION_ROOT",
                    automation_root,
                ),
                patch.object(private_git_automation, "BLACK_CONFIG", config),
                patch.object(
                    private_git_automation,
                    "BLACK_PYTHON",
                    Path(sys.executable),
                ),
            ):
                private_git_automation.format_staged()
                private_git_automation.pre_commit()

            self.assertEqual(changed.read_text(encoding="utf-8"), "value = 1\n")
            self.assertEqual(untouched.read_text(encoding="utf-8"), "other=  2\n")
            staged = self._git(root, "show", ":changed.py")
            self.assertEqual(staged.stdout, "value = 1\n")

    def test_pre_commit_rejects_unformatted_staged_python(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            automation_root = root / ".automation"
            config = root / "pyproject.toml"
            unformatted = root / "unformatted.py"
            config.write_text(
                '[tool.black]\nline-length = 88\ntarget-version = ["py311"]\n',
                encoding="utf-8",
            )
            unformatted.write_text("value=  1\n", encoding="utf-8")
            self._git(root, "init", "--quiet")
            self._git(root, "add", "pyproject.toml", "unformatted.py")

            with (
                patch.object(private_git_automation, "PRIVATE_ROOT", root),
                patch.object(
                    private_git_automation,
                    "AUTOMATION_ROOT",
                    automation_root,
                ),
                patch.object(private_git_automation, "BLACK_CONFIG", config),
                patch.object(
                    private_git_automation,
                    "BLACK_PYTHON",
                    Path(sys.executable),
                ),
            ):
                with self.assertRaises(AutomationError):
                    private_git_automation.pre_commit()

    def test_format_staged_ignores_cache_from_partial_black_run(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            config = root / "pyproject.toml"
            changed = root / "changed.py"
            config.write_text(
                '[tool.black]\nline-length = 88\ntarget-version = ["py311"]\n',
                encoding="utf-8",
            )
            changed.write_text("first=  1\n\nsecond=  2\n", encoding="utf-8")
            self._git(root, "init", "--quiet")

            with (
                patch.dict(os.environ, {"BLACK_CACHE_DIR": str(root / ".black-cache")}),
                patch.object(private_git_automation, "PRIVATE_ROOT", root),
                patch.object(
                    private_git_automation, "AUTOMATION_ROOT", root / ".automation"
                ),
                patch.object(private_git_automation, "BLACK_CONFIG", config),
                patch.object(
                    private_git_automation,
                    "BLACK_PYTHON",
                    Path(sys.executable),
                ),
            ):
                # Partial formatting caches the path even though another line
                # still needs formatting. Reproduce the add/commit disagreement.
                subprocess.run(
                    [
                        str(private_git_automation.BLACK_PYTHON),
                        "-m",
                        "black",
                        "--config",
                        str(config),
                        "--line-ranges",
                        "1-1",
                        str(changed),
                    ],
                    cwd=root,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.assertEqual(
                    changed.read_text(encoding="utf-8"),
                    "first = 1\n\nsecond=  2\n",
                )
                self._git(root, "add", "pyproject.toml", "changed.py")
                private_git_automation.format_staged()
                private_git_automation.pre_commit()

            expected = "first = 1\n\nsecond = 2\n"
            self.assertEqual(changed.read_text(encoding="utf-8"), expected)
            self.assertEqual(self._git(root, "show", ":changed.py").stdout, expected)

    def _git(self, root, *arguments):
        # Exercise the real formatter and staged snapshot checker with an
        # in-memory index. Never initialize another Git repository.
        if arguments[0] == "init":
            self.index = {}
            original = private_git_automation._run

            def git_bytes(*args):
                if args[0] == "diff":
                    return b"".join(
                        k.encode() + b"\0" for k in self.index if k.endswith(".py")
                    )
                if args[0] == "ls-files":
                    return b"".join(
                        f"100644 {k} 0\t{k}\0".encode()
                        for k in args[args.index("--") + 1 :]
                    )
                if args[0] == "cat-file":
                    return self.index[args[-1]]
                raise AssertionError(args[0])

            def run(args, **kwargs):
                if args[0] == "/usr/bin/git":
                    if args[1] == "rev-parse":
                        return subprocess.CompletedProcess(args, 0, stdout=str(root))
                    self.assertEqual(args[1], "add")
                    self._git(root, "add", *args[3:])
                    return subprocess.CompletedProcess(args, 0, stdout="")
                return original(args, **kwargs)

            self.enterContext(
                patch.object(private_git_automation, "_run", side_effect=run)
            )
            self.enterContext(
                patch.object(
                    private_git_automation, "_git_bytes", side_effect=git_bytes
                )
            )
        elif arguments[0] == "add":
            for name in arguments[1:]:
                self.index[name] = (root / name).read_bytes()
        elif arguments[0] == "show":
            return subprocess.CompletedProcess(
                arguments, 0, stdout=self.index[arguments[1][1:]].decode()
            )
