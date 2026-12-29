#!/usr/bin/env python3
"""Black formatting and verification for the private Git workflow."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

PRIVATE_ROOT = Path(__file__).resolve().parents[1]
AUTOMATION_ROOT = PRIVATE_ROOT.parent / ".daxsnack-private-automation"
HOOKS_ROOT = AUTOMATION_ROOT / "hooks"
BLACK_PYTHON = (
    PRIVATE_ROOT.parent / ".daxsnack-public-automation" / "venv" / "bin" / "python"
)
BLACK_CONFIG = PRIVATE_ROOT / "pyproject.toml"
SYSTEM_GIT = Path("/usr/bin/git")
BLACK_VERSION = "26.10.1"


class AutomationError(RuntimeError):
    """Raised when the private Git workflow must stop."""


def _display_failure(result: subprocess.CompletedProcess) -> str:
    output = "\n".join(
        part.strip()
        for part in (result.stdout or "", result.stderr or "")
        if part.strip()
    )
    return "\n".join(output.splitlines()[-40:])


def _run(
    arguments: list[str],
    *,
    cwd: Path | None = None,
    allowed_returncodes: tuple[int, ...] = (0,),
) -> subprocess.CompletedProcess:
    result = subprocess.run(
        arguments,
        cwd=cwd or PRIVATE_ROOT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode not in allowed_returncodes:
        details = _display_failure(result)
        suffix = f"\n{details}" if details else ""
        raise AutomationError(
            f"{Path(arguments[0]).name} failed with exit code "
            f"{result.returncode}{suffix}"
        )
    return result


def _git_bytes(*arguments: str) -> bytes:
    result = subprocess.run(
        [str(SYSTEM_GIT), *arguments],
        cwd=PRIVATE_ROOT,
        capture_output=True,
        timeout=300,
        check=False,
    )
    if result.returncode:
        raise AutomationError(f"git {arguments[0]} failed")
    return result.stdout


def _assert_repository() -> None:
    if not SYSTEM_GIT.is_file() or not os.access(SYSTEM_GIT, os.X_OK):
        raise AutomationError("reviewed system Git executable is unavailable")
    result = _run([str(SYSTEM_GIT), "rev-parse", "--show-toplevel"])
    try:
        actual_root = Path(result.stdout.strip()).resolve(strict=True)
        expected_root = PRIVATE_ROOT.resolve(strict=True)
    except FileNotFoundError as exc:
        raise AutomationError("private repository is missing") from exc
    if actual_root != expected_root:
        raise AutomationError("automation is running outside daxsnack")


def _assert_black() -> None:
    if not BLACK_PYTHON.is_file() or not os.access(BLACK_PYTHON, os.X_OK):
        raise AutomationError("private Black environment is unavailable")
    if BLACK_CONFIG.is_symlink() or not BLACK_CONFIG.is_file():
        raise AutomationError("private Black configuration is unavailable")
    result = _run([str(BLACK_PYTHON), "-m", "black", "--version"])
    if f"black, {BLACK_VERSION}" not in result.stdout:
        raise AutomationError("unexpected Black version")


def _decode_paths(raw_paths: bytes) -> list[str]:
    paths = []
    for raw_path in raw_paths.split(b"\0"):
        if not raw_path:
            continue
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AutomationError("Git returned a non-UTF-8 Python path") from exc
        candidate = Path(path)
        if candidate.is_absolute() or ".." in candidate.parts:
            raise AutomationError("Git returned an unsafe Python path")
        if candidate.suffix not in {".py", ".pyi"}:
            raise AutomationError("Git returned a non-Python path")
        paths.append(path)
    if len(paths) != len(set(paths)):
        raise AutomationError("Git returned a duplicate Python path")
    return sorted(paths)


def _staged_python_paths() -> list[str]:
    return _decode_paths(
        _git_bytes(
            "diff",
            "--cached",
            "--name-only",
            "--diff-filter=ACMR",
            "-z",
            "--",
            "*.py",
            "*.pyi",
        )
    )


def _index_records(paths: list[str]) -> dict[str, tuple[str, str]]:
    if not paths:
        return {}
    records = {}
    raw_records = _git_bytes("ls-files", "--stage", "-z", "--", *paths)
    for raw_record in raw_records.split(b"\0"):
        if not raw_record:
            continue
        try:
            raw_metadata, raw_path = raw_record.split(b"\t", 1)
            mode, object_id, stage = raw_metadata.decode("ascii").split()
            path = raw_path.decode("utf-8")
        except (UnicodeDecodeError, ValueError) as exc:
            raise AutomationError("Git returned an invalid index record") from exc
        if stage != "0" or mode not in {"100644", "100755"}:
            raise AutomationError(f"staged Python path is not a regular file: {path}")
        if path in records:
            raise AutomationError("Git returned a duplicate index record")
        records[path] = (mode, object_id)
    if set(records) != set(paths):
        raise AutomationError("staged Python paths changed during verification")
    return records


def _safe_worktree_files(paths: list[str]) -> list[Path]:
    root = PRIVATE_ROOT.resolve(strict=True)
    files = []
    for path in paths:
        candidate = PRIVATE_ROOT / path
        if candidate.is_symlink() or not candidate.is_file():
            raise AutomationError(f"unsafe staged Python worktree path: {path}")
        try:
            candidate.resolve(strict=True).relative_to(root)
        except ValueError as exc:
            raise AutomationError(
                f"staged Python path escapes repository: {path}"
            ) from exc
        files.append(candidate)
    return files


def _index_blob(path: str, object_id: str) -> bytes:
    content = _git_bytes("cat-file", "blob", object_id)
    if b"\0" in content:
        raise AutomationError(f"staged Python file is binary: {path}")
    try:
        content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AutomationError(f"staged Python file is not UTF-8: {path}") from exc
    return content


def format_staged() -> None:
    _assert_repository()
    _assert_black()
    paths = _staged_python_paths()
    if not paths:
        print("Black: no staged Python files to format.")
        return
    _index_records(paths)
    worktree_files = _safe_worktree_files(paths)
    # Partial Black runs can cache files that still need whole-file formatting.
    # Git automation must always inspect the contents before staging them.
    result = _run(
        [
            str(BLACK_PYTHON),
            "-m",
            "black",
            "--no-cache",
            "--workers",
            "1",
            "--config",
            str(BLACK_CONFIG),
            "--",
            *(str(path) for path in worktree_files),
        ]
    )
    _run([str(SYSTEM_GIT), "add", "--", *paths])
    if result.stdout.strip():
        print(result.stdout.strip())
    if result.stderr.strip():
        print(result.stderr.strip())
    print(f"Black formatted/checked {len(paths)} staged Python file(s).")


def _materialize_index_snapshot(
    paths: list[str],
    records: dict[str, tuple[str, str]],
    destination: Path,
) -> list[Path]:
    snapshot_paths = []
    for path in paths:
        snapshot_path = destination / path
        snapshot_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        snapshot_path.write_bytes(_index_blob(path, records[path][1]))
        snapshot_path.chmod(0o600)
        snapshot_paths.append(snapshot_path)
    return snapshot_paths


def pre_commit() -> None:
    _assert_repository()
    _assert_black()
    paths = _staged_python_paths()
    if not paths:
        print("Black: no staged Python files to verify.")
        return
    records = _index_records(paths)
    config_relative = BLACK_CONFIG.relative_to(PRIVATE_ROOT).as_posix()
    config_record = _index_records([config_relative])[config_relative]
    AUTOMATION_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="black-index-",
        dir=AUTOMATION_ROOT,
    ) as temporary_directory:
        snapshot = Path(temporary_directory)
        snapshot.chmod(0o700)
        snapshot_config = snapshot / config_relative
        snapshot_config.write_bytes(_index_blob(config_relative, config_record[1]))
        snapshot_config.chmod(0o600)
        snapshot_paths = _materialize_index_snapshot(paths, records, snapshot)
        _run(
            [
                str(BLACK_PYTHON),
                "-m",
                "black",
                "--check",
                "--no-cache",
                "--workers",
                "1",
                "--config",
                str(snapshot_config),
                "--",
                *(str(path) for path in snapshot_paths),
            ]
        )
    print(f"Black verified {len(paths)} staged Python file(s).")


def _write_hook(path: Path, content: str) -> None:
    if os.path.lexists(path) and (path.is_symlink() or not path.is_file()):
        raise AutomationError(f"unsafe private Git hook path: {path.name}")
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        temporary_path.chmod(0o700)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def install_hooks() -> None:
    _assert_repository()
    _assert_black()
    HOOKS_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    if HOOKS_ROOT.is_symlink() or not HOOKS_ROOT.is_dir():
        raise AutomationError("unsafe private Git hooks directory")
    wrapper = (
        "#!/bin/sh\n" f'exec "{BLACK_PYTHON}" "{Path(__file__).resolve()}" pre-commit\n'
    )
    _write_hook(HOOKS_ROOT / "pre-commit", wrapper)
    _run(
        [
            str(SYSTEM_GIT),
            "config",
            "--local",
            "core.hooksPath",
            str(HOOKS_ROOT),
        ]
    )
    print(f"Installed owner-only private Git hook in {HOOKS_ROOT}.")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("format-staged", "pre-commit", "install-hooks"),
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        if args.command == "format-staged":
            format_staged()
        elif args.command == "pre-commit":
            pre_commit()
        else:
            install_hooks()
    except (AutomationError, OSError, subprocess.SubprocessError) as exc:
        print(f"private Git automation blocked: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
