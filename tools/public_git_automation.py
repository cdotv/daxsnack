#!/usr/bin/env python3
"""Fail-closed local automation for routine pushes to the public repository."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
import threading
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.validate_public_export import (
    REQUIRED_POLICY,
    EXECUTABLE_SOURCES,
    _load_manifest,
    _validate_content,
    validate_boundary,
)
from tools.public_metadata import METADATA_PATH, materialize_public_content

PRIVATE_ROOT = Path(__file__).resolve().parents[1]
PUBLIC_ROOT = PRIVATE_ROOT.parent / "daxsnack-public"
SECURITY_TOOLS_ROOT = PRIVATE_ROOT.parent / ".daxsnack-security-tools"
AUTOMATION_ROOT = PRIVATE_ROOT.parent / ".daxsnack-public-automation"
AUTOMATION_VENV = AUTOMATION_ROOT / "venv"
HOOKS_ROOT = AUTOMATION_ROOT / "hooks"
SYSTEM_GIT = Path("/usr/bin/git")
GIT_LAUNCHER = Path.home() / ".local" / "bin" / "git"
GIT_LAUNCHER_MARKER = "# daxsnack-public-git-launcher-v1"
PRIVATE_BLACK_PYTHON = AUTOMATION_VENV / "bin" / "python"
PRIVATE_AUTOMATION_SCRIPT = PRIVATE_ROOT / "tools" / "private_git_automation.py"

PUBLIC_REMOTE = "origin"
PUBLIC_REMOTE_URL = "git@github.com:cdotv/daxsnack.git"
MAIN_REF = "refs/heads/main"
PREFLIGHT_REF = "refs/heads/automation/preflight"
ZERO_OID = "0" * 40

GITHUB_API_ROOT = "repos/cdotv/daxsnack/"
GITHUB_CHECKS_ROUTE = "commits/{oid}/check-runs?per_page=100"
CODEQL_REF_QUERY = "ref=refs%2Fheads%2Fautomation%2Fpreflight"

GITHUB_ACTIONS_APP_ID = 15368
EXPECTED_CHECKS = {
    ("Public checks", GITHUB_ACTIONS_APP_ID),
    ("Analyze (actions)", GITHUB_ACTIONS_APP_ID),
    ("Analyze (javascript-typescript)", GITHUB_ACTIONS_APP_ID),
    ("Analyze (python)", GITHUB_ACTIONS_APP_ID),
}

GITLEAKS = SECURITY_TOOLS_ROOT / "bin" / "gitleaks"
GITLEAKS_SHA256 = "88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509"
DETECT_SECRETS = SECURITY_TOOLS_ROOT / "venv" / "bin" / "detect-secrets"
VERIFY_PYTHON = AUTOMATION_VENV / "bin" / "python"
SYNC_GUARD_ENV = "DAXSNACK_PUBLIC_SYNC_ACTIVE"
MAX_WAIT_SECONDS = 15 * 60
POLL_SECONDS = 20


class AutomationError(RuntimeError):
    """Raised when the automated public Git workflow must stop."""


_STARTED = time.monotonic()


def _progress(message):
    print(f"[{time.monotonic()-_STARTED:.0f}s] {message}", flush=True)


def _timed(label, function, *args, **kwargs):
    started = time.monotonic()
    stop = threading.Event()

    def report():
        while not stop.wait(60):
            _progress(f"{label} still running ({time.monotonic()-started:.0f}s)")

    _progress(label)
    reporter = threading.Thread(target=report, daemon=True)
    reporter.start()
    try:
        result = function(*args, **kwargs)
    finally:
        stop.set()
        reporter.join()
    _progress(f"{label} passed in {time.monotonic()-started:.0f}s")
    return result


def _display_failure(result: subprocess.CompletedProcess) -> str:
    output = "\n".join(
        part.strip()
        for part in (result.stdout or "", result.stderr or "")
        if part.strip()
    )
    # Compiler and test errors may contain source lines or assertion payloads.
    return "\n".join(
        line[:160]
        for line in output.splitlines()
        if re.match(
            r"^(?:FAIL|ERROR): test_\w+ \(|^Ran [0-9]+ tests|^would reformat ", line
        )
    )


def _run(
    arguments: list[str],
    *,
    cwd: Path = PUBLIC_ROOT,
    environment: dict[str, str] | None = None,
    allowed_returncodes: tuple[int, ...] = (0,),
    timeout: int = 1800,
) -> subprocess.CompletedProcess:
    programs = {
        "git": str(SYSTEM_GIT),
        "/bin/sh": "/bin/sh",
        **{str(p): str(p) for p in (VERIFY_PYTHON, GITLEAKS, DETECT_SECRETS)},
    }
    if not arguments or arguments[0] not in programs:
        raise AutomationError("Unapproved automation executable")
    result = subprocess.run(
        [programs[arguments[0]], *arguments[1:]],
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode not in allowed_returncodes:
        command = Path(arguments[0]).name
        details = _display_failure(result)
        suffix = f"\n{details}" if details else ""
        raise AutomationError(
            f"{command} failed with exit code {result.returncode}{suffix}"
        )
    return result


def _git(*arguments: str, allowed_returncodes: tuple[int, ...] = (0,)) -> str:
    return _run(
        ["git", *arguments],
        allowed_returncodes=allowed_returncodes,
    ).stdout.strip()


def _git_bytes(*arguments: str) -> bytes:
    result = subprocess.run(
        ["git", *arguments],
        cwd=PUBLIC_ROOT,
        capture_output=True,
        timeout=300,
        check=False,
    )
    if result.returncode:
        raise AutomationError(f"git {arguments[0]} failed")
    return result.stdout


def _source_environment():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _private_git_bytes(*arguments: str) -> bytes:
    result = subprocess.run(
        ["git", *arguments],
        cwd=PRIVATE_ROOT,
        env=_source_environment(),
        capture_output=True,
        timeout=300,
        check=False,
    )
    if result.returncode:
        raise AutomationError(f"private git {arguments[0]} failed")
    return result.stdout


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _assert_repository() -> None:
    try:
        actual_root = Path(_git("rev-parse", "--show-toplevel")).resolve(strict=True)
        expected_root = PUBLIC_ROOT.resolve(strict=True)
    except FileNotFoundError as exc:
        raise AutomationError("public repository is missing") from exc
    if actual_root != expected_root:
        raise AutomationError("automation is running outside daxsnack-public")
    if _git("config", "--get", "commit.gpgsign") != "true" or _git(
        "config", "--get", "core.hooksPath"
    ) != str(HOOKS_ROOT):
        raise AutomationError("signed commits and reviewed hooks are required")
    for hook in ("pre-push", "pre-commit", "post-index-change"):
        path = HOOKS_ROOT / hook
        if not path.is_file() or path.is_symlink() or not os.access(path, os.X_OK):
            raise AutomationError("public Git hook unavailable")
    if _git("remote", "get-url", PUBLIC_REMOTE) != PUBLIC_REMOTE_URL:
        raise AutomationError("public origin URL is not the reviewed GitHub repository")


def _manifest_targets() -> dict[str, str]:
    return {target: entry["path"] for target, entry in _manifest_entries().items()}


def _manifest_entries() -> dict[str, dict]:
    errors = validate_boundary()
    if errors:
        raise AutomationError("private public-export boundary is invalid")
    manifest = _load_manifest()
    policy = manifest.get("policy")
    if not isinstance(policy, dict) or any(
        policy.get(key) != expected for key, expected in REQUIRED_POLICY.items()
    ):
        raise AutomationError("public-export policy changed unexpectedly")

    entries = {}
    for entry in manifest["public_file"]:
        target = entry["target"]
        if target in entries:
            raise AutomationError("public-export manifest contains duplicate targets")
        entries[target] = entry
    return entries


def _ensure_approved_sources_committed(targets: dict[str, str]) -> None:
    protected_paths = [
        "public_export.toml",
        "tools/public_git_automation.py",
        "tools/public_metadata.py",
        "security/private_indicators.json",
        "security/detect_secrets_standard_baseline.json",
        "tools/validate_public_export.py",
        METADATA_PATH.relative_to(PRIVATE_ROOT).as_posix(),
        *sorted(targets.values()),
    ]
    status = _run(
        [
            "git",
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--",
            *protected_paths,
        ],
        cwd=PRIVATE_ROOT,
        environment=_source_environment(),
    ).stdout.strip()
    if status:
        raise AutomationError(
            "commit approved source and public-policy changes in daxsnack first"
        )


def _decode_nul_paths(raw_paths: bytes) -> set[str]:
    paths = set()
    for raw_path in raw_paths.split(b"\0"):
        if not raw_path:
            continue
        try:
            path = raw_path.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AutomationError("Git returned a non-UTF-8 public path") from exc
        paths.add(path)
    return paths


def _parse_tree_records(
    raw_records: bytes,
    *,
    index: bool,
) -> dict[str, tuple[str, str]]:
    records = {}
    for raw_record in raw_records.split(b"\0"):
        if not raw_record:
            continue
        try:
            metadata, raw_path = raw_record.split(b"\t", 1)
            path = raw_path.decode("utf-8")
            fields = metadata.decode("ascii").split()
        except (UnicodeDecodeError, ValueError) as exc:
            raise AutomationError("Git returned an invalid tree record") from exc

        if index:
            if len(fields) != 3 or fields[2] != "0":
                raise AutomationError("public index contains an unresolved merge")
            mode, oid = fields[:2]
        else:
            if len(fields) != 3 or fields[1] != "blob":
                raise AutomationError("public commit contains a non-file entry")
            mode, _, oid = fields
        if path in records:
            raise AutomationError("Git returned a duplicate public path")
        records[path] = (mode, oid)
    return records


def _tree_records(treeish: str | None) -> dict[str, tuple[str, str]]:
    if treeish is None:
        return _parse_tree_records(
            _git_bytes("ls-files", "--stage", "-z"),
            index=True,
        )
    if not re.fullmatch(r"[0-9a-f]{40}", treeish):
        raise AutomationError("invalid public commit object ID")
    return _parse_tree_records(
        _git_bytes("ls-tree", "-r", "-z", treeish),
        index=False,
    )


def _materialize_snapshot(
    treeish: str | None, destination: Path, *, historical=False
) -> None:
    entries = _manifest_entries()
    targets = {target: entry["path"] for target, entry in entries.items()}
    records = _tree_records(treeish)
    if historical and treeish and set(records) < set(targets):
        # A signed intermediate commit can predate newly approved files.
        # Require its exact embedded inventory AND current path approval.
        prior = _record_content(records, "public_export.toml")
        try:
            inventory = tomllib.loads(prior.decode("utf-8"))["public_file"]
            previous = {entry["target"]: entry for entry in inventory}
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise AutomationError("Invalid signed historical inventory") from exc
        if len(inventory) != len(previous) or any(
            entries.get(path) != item for path, item in previous.items()
        ):
            raise AutomationError("Unapproved historical manifest")
        targets = {path: entry["path"] for path, entry in previous.items()}
    if set(records) != set(targets):
        missing = sorted(set(targets) - set(records))
        extra = sorted(set(records) - set(targets))
        raise AutomationError(
            f"public file boundary mismatch; missing={missing}, extra={extra}"
        )

    for target in sorted(targets):
        mode, oid = records[target]
        if mode != "100644":
            raise AutomationError(
                f"public file must be regular and non-executable: {target}"
            )
        content = _git_bytes("cat-file", "blob", oid)
        findings = _validate_content(target, content, entries[target])
        if findings:
            raise AutomationError(findings[0])

        output = destination / target
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        output.write_bytes(content)
        output.chmod(0o600)


def _materialize_source_snapshot(
    targets: dict[str, str],
    destination: Path,
) -> None:
    entries = _manifest_entries()
    private_records = _parse_tree_records(
        _private_git_bytes("ls-tree", "-r", "-z", "HEAD"),
        index=False,
    )
    for target in sorted(targets):
        source_name = targets[target]
        record = private_records.get(source_name)
        expected_mode = "100755" if source_name in EXECUTABLE_SOURCES else "100644"
        if record is None or record[0] != expected_mode:
            raise AutomationError(
                f"approved source is not a committed regular file: {source_name}"
            )
        content = _private_git_bytes("cat-file", "blob", record[1])
        # Sources may contain local paths and contact defaults. Only the
        # reviewed projection is eligible to reach the snapshot.
        if content != (PRIVATE_ROOT / source_name).read_bytes():
            raise AutomationError("source changed during synchronization")
        content = materialize_public_content(entries[target], content)
        findings = _validate_content(target, content, entries[target])
        if findings:
            raise AutomationError(findings[0])

        output = destination / target
        output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        output.write_bytes(content)
        output.chmod(0o600)


def _record_content(
    records: dict[str, tuple[str, str]],
    path: str,
) -> bytes | None:
    record = records.get(path)
    if record is None:
        return None
    mode, oid = record
    if mode != "100644":
        raise AutomationError(f"public Git entry has an unsafe mode: {path}")
    return _git_bytes("cat-file", "blob", oid)


def _worktree_content(path: str) -> bytes | None:
    candidate = PUBLIC_ROOT / path
    if not os.path.lexists(candidate):
        return None
    if candidate.is_symlink() or not candidate.is_file():
        raise AutomationError(f"public worktree path is not a regular file: {path}")
    return candidate.read_bytes()


def _worktree_requires_replacement(path: str, content: bytes) -> bool:
    candidate = PUBLIC_ROOT / path
    if _worktree_content(path) != content:
        return True
    return bool(candidate.stat().st_mode & 0o111)


def _public_edit_conflicts(
    source_content: bytes,
    worktree_content: bytes | None,
    index_content: bytes | None,
    head_content: bytes | None,
) -> bool:
    if index_content not in (head_content, source_content):
        return True
    if worktree_content == source_content:
        return False
    return worktree_content != head_content or index_content != head_content


def _ensure_sync_has_no_conflicts(
    targets: dict[str, str],
    source_snapshot: Path,
) -> None:
    index_records = _tree_records(None)
    extra_index_paths = sorted(set(index_records) - set(targets))
    if extra_index_paths:
        raise AutomationError(
            f"unapproved public paths are staged: {extra_index_paths}"
        )

    untracked_paths = _decode_nul_paths(
        _git_bytes("ls-files", "--others", "--exclude-standard", "-z")
    )
    extra_untracked_paths = sorted(untracked_paths - set(targets))
    if extra_untracked_paths:
        raise AutomationError(
            f"unapproved public paths are present: {extra_untracked_paths}"
        )

    head_oid = _git("rev-parse", "HEAD")
    head_records = _tree_records(head_oid)
    extra_head_paths = sorted(set(head_records) - set(targets))
    if extra_head_paths:
        raise AutomationError(
            f"remove de-approved public paths explicitly: {extra_head_paths}"
        )

    for target in sorted(targets):
        candidate = PUBLIC_ROOT / target
        if any(parent.is_symlink() for parent in candidate.parents):
            raise AutomationError("unsafe public parent")
        if candidate.exists() and candidate.stat().st_mode & 0o111:
            raise AutomationError("public-only mode change")
        source_content = (source_snapshot / target).read_bytes()
        if _public_edit_conflicts(
            source_content,
            _worktree_content(target),
            _record_content(index_records, target),
            _record_content(head_records, target),
        ):
            raise AutomationError(
                f"public-only edit conflicts with private source: {target}"
            )


def _replace_public_file(target: str, content: bytes) -> None:
    destination = PUBLIC_ROOT / target
    parent = PUBLIC_ROOT
    for part in Path(target).parts[:-1]:
        parent /= part
        if os.path.lexists(parent):
            if parent.is_symlink() or not parent.is_dir():
                raise AutomationError(f"unsafe public parent path: {target}")
        else:
            parent.mkdir(mode=0o700)

    if os.path.lexists(destination) and (
        destination.is_symlink() or not destination.is_file()
    ):
        raise AutomationError(f"unsafe public destination path: {target}")

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=destination.parent,
            prefix=f".{destination.name}.sync-",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        temporary_path.chmod(0o600)
        os.replace(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def sync_approved_sources(*, verify_before_copy: bool = True) -> int:
    _assert_repository()
    targets = _timed("Check export boundary", _manifest_targets)
    _ensure_approved_sources_committed(targets)
    _verify_tooling()
    AUTOMATION_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        prefix="sync-",
        dir=AUTOMATION_ROOT,
    ) as temporary_directory:
        temporary_root = Path(temporary_directory)
        temporary_root.chmod(0o700)
        source_snapshot = temporary_root / "snapshot"
        source_snapshot.mkdir(mode=0o700)
        _timed(
            "Render committed sources",
            _materialize_source_snapshot,
            targets,
            source_snapshot,
        )
        if verify_before_copy:
            _scan_snapshot(source_snapshot, temporary_root)
            _run_snapshot_checks(source_snapshot)
        from tools.build_public_export import _validate_export_tree

        _validate_export_tree(source_snapshot, list(_manifest_entries().values()))
        _timed(
            "Check public edits",
            _ensure_sync_has_no_conflicts,
            targets,
            source_snapshot,
        )

        changed = 0
        for target in sorted(targets):
            content = (source_snapshot / target).read_bytes()
            if _worktree_requires_replacement(target, content):
                changed += 1
                _replace_public_file(target, content)

    _run(
        ["git", "add", "--all", "--", *sorted(targets)],
        environment={**os.environ, SYNC_GUARD_ENV: "1"},
    )
    _load_entry = _manifest_entries()
    records = _tree_records(None)
    if set(records) != set(targets):
        raise AutomationError("staged paths do not match approved set")
    for target, source in targets.items():
        expected = materialize_public_content(
            _load_entry[target], (PRIVATE_ROOT / source).read_bytes()
        )
        if _record_content(records, target) != expected:
            raise AutomationError(
                f"staged blob does not match approved content: {target}"
            )
    print(f"Synchronized {changed} approved file(s) from committed private sources.")
    return changed


def _verify_tooling() -> None:
    if not GITLEAKS.is_file() or _sha256(GITLEAKS) != GITLEAKS_SHA256:
        raise AutomationError("verified Gitleaks binary is missing or changed")
    if not DETECT_SECRETS.is_file():
        raise AutomationError("detect-secrets is missing")
    version_result = _run([str(DETECT_SECRETS), "--version"], cwd=PRIVATE_ROOT)
    if version_result.stdout.strip() != "1.5.0":
        raise AutomationError("unexpected detect-secrets version")
    if not VERIFY_PYTHON.is_file():
        raise AutomationError("public verification environment is not installed")


def _scan_snapshot(snapshot: Path, temporary_root: Path) -> None:
    gitleaks_report = temporary_root / "gitleaks.json"
    gitleaks_result = _timed(
        "Gitleaks",
        _run,
        [
            str(GITLEAKS),
            "dir",
            ".",
            "--no-banner",
            "--no-color",
            "--redact=100",
            "--report-format=json",
            f"--report-path={gitleaks_report}",
            "--max-archive-depth=2",
            "--max-decode-depth=10",
            "--max-target-megabytes=5",
            "--ignore-gitleaks-allow",
            f"--gitleaks-ignore-path={os.devnull}",
            "--exit-code=2",
        ],
        cwd=snapshot,
        allowed_returncodes=(0, 2),
    )
    try:
        gitleaks_findings = json.loads(gitleaks_report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AutomationError("Gitleaks did not produce a valid report") from exc
    if gitleaks_result.returncode == 2 or gitleaks_findings:
        raise AutomationError("Gitleaks found possible credential material")

    from tools.audit_public_release import (
        _run_detect_secrets,
        _subprocess_environment,
        AuditError,
    )

    try:
        _timed(
            "detect-secrets",
            _run_detect_secrets,
            DETECT_SECRETS,
            snapshot,
            environment=_subprocess_environment(SECURITY_TOOLS_ROOT),
            paranoid=False,
        )
    except AuditError as exc:
        raise AutomationError(str(exc)) from exc


def _run_snapshot_checks(snapshot: Path) -> None:
    environment = {
        "HOME": str(snapshot.parent),
        "PATH": f"{VERIFY_PYTHON.parent}:/usr/bin:/bin",
        "OPENBLAS_NUM_THREADS": "1",
        "BLACK_NUM_WORKERS": "1",
        "PYTHONUTF8": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIP_NO_INPUT": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    commands = (
        [str(VERIFY_PYTHON), "-m", "pip", "check"],
        [str(VERIFY_PYTHON), "-m", "black", "--check", "."],
        [
            str(VERIFY_PYTHON),
            "tools/run_tests.py",
        ],
    )
    for label, command in zip(
        ("Dependencies", "Black formatting", "Offline tests"), commands, strict=True
    ):
        _timed(label, _run, command, cwd=snapshot, environment=environment)


def verify_public_tree(treeish: str | None) -> None:
    _assert_repository()
    _verify_tooling()
    AUTOMATION_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="verify-",
        dir=AUTOMATION_ROOT,
    ) as temporary_directory:
        temporary_root = Path(temporary_directory)
        temporary_root.chmod(0o700)
        snapshot = temporary_root / "snapshot"
        snapshot.mkdir(mode=0o700)
        _timed("Validate public tree", _materialize_snapshot, treeish, snapshot)
        from tools.build_public_export import _validate_export_tree

        _validate_export_tree(snapshot, list(_manifest_entries().values()))
        _scan_snapshot(snapshot, temporary_root)
        _run_snapshot_checks(snapshot)


def _ensure_worktree_fully_staged() -> None:
    unstaged = _run(
        ["git", "diff", "--quiet", "--"],
        allowed_returncodes=(0, 1),
    )
    untracked = _git_bytes(
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
    )
    if unstaged.returncode or untracked:
        raise AutomationError("run git add -A so every public edit is staged")


def _ensure_clean_worktree() -> None:
    status = _git("status", "--porcelain", "--untracked-files=normal")
    if status:
        raise AutomationError("public worktree must be clean before pushing")


def pre_commit() -> None:
    _assert_repository()
    if _git("symbolic-ref", "--quiet", "--short", "HEAD") != "main":
        raise AutomationError("routine public commits must be made on main")
    sync_approved_sources(verify_before_copy=False)
    _ensure_worktree_fully_staged()
    _run(["git", "diff", "--cached", "--check"])
    verify_public_tree(None)
    print(
        "Public staged snapshot passed boundary, secret, formatting, and test checks."
    )


def post_index_change(worktree_updated: str, skip_worktree_updated: str) -> None:
    if os.environ.get(SYNC_GUARD_ENV) == "1":
        return
    if (worktree_updated, skip_worktree_updated) not in {
        ("0", "0"),
        ("1", "0"),
        ("0", "1"),
    }:
        raise AutomationError("Git provided invalid post-index-change indicators")
    if not _parent_is_git_add_all():
        return
    sync_approved_sources()


def _parent_is_git_add_all() -> bool:
    try:
        raw_command = Path(f"/proc/{os.getppid()}/cmdline").read_bytes()
        arguments = [
            os.fsdecode(argument) for argument in raw_command.split(b"\0") if argument
        ]
    except OSError:
        return False
    if len(arguments) != 3 or Path(arguments[0]).name != "git":
        return False
    return arguments[1:] == ["add", "-A"]


def _parse_push_update(raw_line: str) -> tuple[str, str]:
    fields = raw_line.split()
    if len(fields) != 4:
        raise AutomationError("Git provided an invalid pre-push update")
    local_ref, local_oid, remote_ref, remote_oid = fields
    if local_ref != MAIN_REF or remote_ref != MAIN_REF:
        raise AutomationError("automatic public pushes support main only")
    if local_oid == ZERO_OID or not re.fullmatch(r"[0-9a-f]{40}", local_oid):
        raise AutomationError("automatic public branch deletion is forbidden")
    if not re.fullmatch(r"[0-9a-f]{40}", remote_oid):
        raise AutomationError("Git provided an invalid remote object ID")
    return local_oid, remote_oid


def _verify_history(local_oid: str, remote_oid: str) -> None:
    if _git("rev-parse", MAIN_REF) != local_oid:
        raise AutomationError("push does not reference the local main branch tip")
    if remote_oid == ZERO_OID:
        raise AutomationError("automatic creation of public main is forbidden")
    ancestor = _run(
        ["git", "merge-base", "--is-ancestor", remote_oid, local_oid],
        allowed_returncodes=(0, 1),
    )
    if ancestor.returncode:
        raise AutomationError("public main push is not a fast-forward")
    if _git("rev-list", "--merges", f"{remote_oid}..{local_oid}"):
        raise AutomationError("merge commits are forbidden on public main")

    commits = _git("rev-list", "--reverse", f"{remote_oid}..{local_oid}").splitlines()
    if not commits:
        raise AutomationError("public main is already up to date")
    for commit in commits:
        _run(["git", "verify-commit", commit])
        if commit != local_oid:
            with tempfile.TemporaryDirectory(dir=AUTOMATION_ROOT) as review:
                snapshot = Path(review) / "snapshot"
                snapshot.mkdir(mode=0o700)
                _timed(
                    "Check signed intermediate tree " + commit[:8],
                    _materialize_snapshot,
                    commit,
                    snapshot,
                    historical=True,
                )
                _verify_tooling()
                _scan_snapshot(snapshot, Path(review))


def _latest_checks(document: dict) -> dict[tuple[str, int], dict]:
    check_runs = document.get("check_runs")
    if not isinstance(check_runs, list):
        raise AutomationError("GitHub returned an invalid checks response")
    latest = {}
    for check in check_runs:
        try:
            key = (check["name"], int(check["app"]["id"]))
            check_id = int(check["id"])
        except (KeyError, TypeError, ValueError) as exc:
            raise AutomationError("GitHub returned an invalid check run") from exc
        if key not in EXPECTED_CHECKS:
            continue
        if key not in latest or check_id > int(latest[key]["id"]):
            latest[key] = check
    return latest


def _github_read(route: str) -> object:
    """Read only from the reviewed project, with the owner's local gh login."""
    cli = next(
        (
            p
            for p in (
                Path.home() / "bin/gh",
                Path("/usr/bin/gh"),
                Path("/usr/local/bin/gh"),
            )
            if p.is_file()
        ),
        None,
    )
    if not cli:
        raise AutomationError("GitHub CLI is required for code scanning")
    result = subprocess.run(
        [
            str(cli),
            "api",
            "--hostname",
            "github.com",
            "--method",
            "GET",
            "--header",
            "Cache-Control: no-cache",
            GITHUB_API_ROOT + route,
        ],
        cwd=PUBLIC_ROOT,
        env={
            **os.environ,
            "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
            "GH_PAGER": "cat",
        },
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise AutomationError(
            "GitHub API unavailable. Verify gh login and code scanning read access"
        )
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError) as exc:
        raise AutomationError("Invalid GitHub response") from exc


def _fetch_checks(local_oid: str) -> dict[tuple[str, int], dict]:
    if not re.fullmatch(r"[a-f0-9]{40}", local_oid):
        raise AutomationError("Invalid candidate revision")
    doc = _github_read(GITHUB_CHECKS_ROUTE.format(oid=local_oid))
    if not isinstance(doc, dict):
        raise AutomationError("Invalid check runs")
    return _latest_checks(doc)


def _require_candidate(local_oid):
    tip = _github_read("git/ref/heads/automation/preflight")
    if (
        not isinstance(tip, dict)
        or not isinstance(tip.get("object"), dict)
        or tip["object"].get("sha") != local_oid
    ):
        raise AutomationError("Preflight tip changed during review")


def _scan_evidence(local_oid, checks):
    """Match the latest successful jobs to their own CodeQL uploads.

    The server enforces all alert severities. A green check only proves
    the job completed. Do not approve stale, partial or failed uploads.
    """
    from datetime import datetime

    ref = CODEQL_REF_QUERY
    _require_candidate(local_oid)
    analyses = _github_read(f"code-scanning/analyses?{ref}&per_page=100")
    if not isinstance(analyses, list) or not all(
        isinstance(row, dict) for row in analyses
    ):
        raise AutomationError("Invalid code scanning response")
    evidence = []
    count = 0
    for name, app in sorted(EXPECTED_CHECKS):
        job = checks.get((name, app), {})
        if (
            job.get("head_sha") != local_oid
            or job.get("status") != "completed"
            or job.get("conclusion") != "success"
        ):
            return None
        evidence.append(int(job["id"]))
        if name == "Public checks":
            continue
        category = "/language:" + name.removeprefix("Analyze (").removesuffix(")")
        rows = [
            row
            for row in analyses
            if row.get("commit_sha") == local_oid
            and row.get("ref") == PREFLIGHT_REF
            and row.get("category") == category
            and (row.get("tool") or {}).get("name") == "CodeQL"
        ]
        if not rows:
            return None
        try:
            upload = max(rows, key=lambda x: int(x["id"]))
            started = datetime.fromisoformat(job["started_at"])
            created = datetime.fromisoformat(upload["created_at"])
            completed = datetime.fromisoformat(job["completed_at"])
            if not started <= created <= completed:
                return None
            if (
                upload.get("error")
                or upload.get("warning")
                or int(upload["rules_count"]) <= 0
                or type(upload["results_count"]) is not int
                or upload["results_count"] < 0
            ):
                raise AutomationError(
                    f"Incomplete or invalid CodeQL analysis for {name}"
                )
            count += upload["results_count"]
            evidence.append(int(upload["id"]))
        except (ValueError, TypeError, KeyError) as exc:
            raise AutomationError("Cannot verify CodeQL upload metadata") from exc
    alerts = _github_read(f"code-scanning/alerts?{ref}&state=open&per_page=100")
    if not isinstance(alerts, list):
        raise AutomationError("Invalid code scanning alert response")
    if count:
        raise AutomationError(
            f"CodeQL reported {count} findings for the candidate. Main push blocked"
        )
    if alerts:
        # The branch index may still show the preceding commit for a while.
        if any(
            isinstance(alert, dict)
            and (alert.get("most_recent_instance") or {}).get("commit_sha") == local_oid
            for alert in alerts
        ):
            raise AutomationError("Open code scanning alerts block the candidate")
        return None
    _require_candidate(local_oid)
    return tuple(evidence)


def _wait_for_checks(local_oid: str) -> None:
    deadline = time.monotonic() + MAX_WAIT_SECONDS
    previous_summary = None
    previous_evidence = None
    failed_conclusions = {
        "action_required",
        "cancelled",
        "failure",
        "stale",
        "startup_failure",
        "timed_out",
    }
    while time.monotonic() < deadline:
        checks = _fetch_checks(local_oid)
        summary = tuple(
            (
                name,
                checks.get((name, app_id), {}).get("status", "waiting"),
                checks.get((name, app_id), {}).get("conclusion"),
            )
            for name, app_id in sorted(EXPECTED_CHECKS)
        )
        if summary != previous_summary:
            _progress(
                "GitHub preflight: "
                + ", ".join(f"{name}={status}" for name, status, _ in summary)
            )
            previous_summary = summary

        for key, check in checks.items():
            if check.get("conclusion") in failed_conclusions:
                raise AutomationError(f"GitHub preflight failed: {key[0]}")
        if all(
            checks.get(key, {}).get("status") == "completed"
            and checks[key].get("conclusion") == "success"
            for key in EXPECTED_CHECKS
        ):
            evidence = _scan_evidence(local_oid, checks)
            if evidence and evidence == previous_evidence:
                _progress(
                    "Verified CI, three current CodeQL uploads and zero open alerts"
                )
                return
            previous_evidence = evidence
            _progress(
                "Confirm clean candidate again"
                if evidence
                else "Waiting for candidate CodeQL results"
            )
        else:
            previous_evidence = None
        time.sleep(POLL_SECONDS)
    raise AutomationError("GitHub preflight timed out after 15 minutes")


def _push_preflight(local_oid: str) -> None:
    result = _run(
        ["git", "ls-remote", "--heads", PUBLIC_REMOTE, PREFLIGHT_REF],
    )
    fields = result.stdout.split()
    if len(fields) != 2 or fields[1] != PREFLIGHT_REF:
        raise AutomationError("protected GitHub preflight branch is missing")
    remote_preflight_oid = fields[0]
    if not re.fullmatch(r"[0-9a-f]{40}", remote_preflight_oid):
        raise AutomationError("GitHub returned an invalid preflight branch tip")

    _run(
        [
            "git",
            "push",
            f"--force-with-lease={PREFLIGHT_REF}:{remote_preflight_oid}",
            PUBLIC_REMOTE,
            f"{local_oid}:{PREFLIGHT_REF}",
        ],
        environment={
            **os.environ,
            "DAXSNACK_VERIFIED_PREFLIGHT": f"{os.getpid()} {local_oid} {remote_preflight_oid}",
        },
        timeout=180,
    )


def _verified_preflight_child(line, marker):
    # Only the inner Git process launched by this still-running outer hook
    # may update preflight. The outer hook already verified the full snapshot.
    parts = marker.split()
    if len(parts) != 3:
        raise AutomationError("invalid preflight context")
    parent, oid, old = parts
    if not all(
        re.fullmatch(r"[a-f0-9]{40}", item) and item != ZERO_OID for item in (oid, old)
    ):
        raise AutomationError("invalid preflight revision")
    if (
        line.split() != [oid, oid, PREFLIGHT_REF, old]
        or _git("rev-parse", MAIN_REF) != oid
    ):
        raise AutomationError("unexpected nested preflight update")
    git_parent = (
        Path(f"/proc/{os.getppid()}/stat").read_text().rsplit(")", 1)[1].split()[1]
    )
    if not parent.isascii() or not parent.isdecimal() or parent != git_parent:
        raise AutomationError("unrecognized preflight parent")
    cmd = Path(f"/proc/{int(git_parent)}/cmdline").read_bytes().split(b"\0")
    if len(cmd) < 3 or cmd[1:3] != [os.fsencode(Path(__file__).resolve()), b"pre-push"]:
        raise AutomationError("unexpected preflight caller")
    _ensure_clean_worktree()
    _run(["git", "verify-commit", MAIN_REF])


def pre_push(remote_name: str, remote_location: str, updates: str) -> None:
    _assert_repository()
    if remote_name != PUBLIC_REMOTE or remote_location != PUBLIC_REMOTE_URL:
        raise AutomationError("automatic public pushes support reviewed origin only")
    lines = [line for line in updates.splitlines() if line.strip()]
    if not lines:
        print("Public main is already up to date.")
        return
    if len(lines) != 1:
        raise AutomationError("push exactly one main branch update at a time")
    marker = os.environ.get("DAXSNACK_VERIFIED_PREFLIGHT")
    if marker:
        _verified_preflight_child(lines[0], marker)
        return
    local_oid, remote_oid = _parse_push_update(lines[0])
    _ensure_clean_worktree()
    _progress("Check signed fast-forward history")
    _verify_history(local_oid, remote_oid)
    verify_public_tree(local_oid)
    print("Local committed-tree verification passed; starting GitHub preflight.")
    _timed("Update protected preflight", _push_preflight, local_oid)
    _timed("Verify GitHub checks and alerts", _wait_for_checks, local_oid)
    _ensure_clean_worktree()
    if _git("rev-parse", MAIN_REF) != local_oid:
        raise AutomationError("Local main changed during preflight")


def _git_launcher_content() -> str:
    real_git = shlex.quote(str(SYSTEM_GIT))
    public_root = shlex.quote(str(PUBLIC_ROOT.resolve(strict=True)))
    private_root = shlex.quote(str(PRIVATE_ROOT.resolve(strict=True)))
    verify_python = shlex.quote(str(VERIFY_PYTHON))
    automation_script = shlex.quote(str(Path(__file__).resolve()))
    private_black_python = shlex.quote(str(PRIVATE_BLACK_PYTHON))
    private_automation_script = shlex.quote(str(PRIVATE_AUTOMATION_SCRIPT))
    return (
        "#!/bin/sh\n"
        f"{GIT_LAUNCHER_MARKER}\n"
        "set -eu\n"
        f"REAL_GIT={real_git}\n"
        f"PUBLIC_ROOT={public_root}\n"
        f"PRIVATE_ROOT={private_root}\n"
        'if [ "$#" -eq 2 ] && [ "$1" = "add" ] '
        '&& [ "$2" = "-A" ]; then\n'
        '    root=$("$REAL_GIT" rev-parse --show-toplevel 2>/dev/null || :)\n'
        "    physical_root=\n"
        '    if [ -n "$root" ]; then\n'
        '        physical_root=$(CDPATH= cd -P "$root" 2>/dev/null && pwd -P) || :\n'
        "    fi\n"
        '    if [ "$physical_root" = "$PUBLIC_ROOT" ]; then\n'
        f"        {verify_python} {automation_script} sync-approved\n"
        f"        export {SYNC_GUARD_ENV}=1\n"
        '        exec "$REAL_GIT" "$@"\n'
        '    elif [ "$physical_root" = "$PRIVATE_ROOT" ]; then\n'
        '        "$REAL_GIT" "$@"\n'
        f"        {private_black_python} {private_automation_script} format-staged\n"
        "        exit 0\n"
        "    fi\n"
        "fi\n"
        'exec "$REAL_GIT" "$@"\n'
    )


def _install_git_launcher() -> None:
    if not SYSTEM_GIT.is_file() or not os.access(SYSTEM_GIT, os.X_OK):
        raise AutomationError("reviewed system Git executable is unavailable")
    if not VERIFY_PYTHON.is_file() or not os.access(VERIFY_PYTHON, os.X_OK):
        raise AutomationError("public verification environment is unavailable")
    if not PRIVATE_BLACK_PYTHON.is_file() or not os.access(
        PRIVATE_BLACK_PYTHON, os.X_OK
    ):
        raise AutomationError("private Black environment is unavailable")
    if (
        PRIVATE_AUTOMATION_SCRIPT.is_symlink()
        or not PRIVATE_AUTOMATION_SCRIPT.is_file()
    ):
        raise AutomationError("private Git automation is unavailable")

    launcher_parent = GIT_LAUNCHER.parent
    launcher_parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if launcher_parent.is_symlink() or not launcher_parent.is_dir():
        raise AutomationError("unsafe Git launcher directory")

    content = _git_launcher_content()
    if os.path.lexists(GIT_LAUNCHER):
        if GIT_LAUNCHER.is_symlink() or not GIT_LAUNCHER.is_file():
            raise AutomationError("refusing to replace an unsafe Git launcher")
        stat_result = GIT_LAUNCHER.stat()
        existing = GIT_LAUNCHER.read_text(encoding="utf-8")
        if stat_result.st_uid != os.getuid() or not existing.startswith(
            f"#!/bin/sh\n{GIT_LAUNCHER_MARKER}\n"
        ):
            raise AutomationError("refusing to replace an unrelated Git launcher")

    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=launcher_parent,
            prefix=".daxsnack-git-",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        temporary_path.chmod(0o700)
        os.replace(temporary_path, GIT_LAUNCHER)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    _run(["/bin/sh", "-n", str(GIT_LAUNCHER)], cwd=PRIVATE_ROOT)


def install_hooks() -> None:
    _assert_repository()
    HOOKS_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    wrappers = {
        "post-index-change": (
            "#!/bin/sh\n"
            f'if [ "${{{SYNC_GUARD_ENV}:-0}}" = "1" ]; then exit 0; fi\n'
            f'exec "{VERIFY_PYTHON}" "{Path(__file__).resolve()}" '
            'post-index-change "$@"\n'
        ),
        "pre-commit": (
            "#!/bin/sh\n"
            f'exec "{VERIFY_PYTHON}" "{Path(__file__).resolve()}" pre-commit\n'
        ),
        "pre-push": (
            "#!/bin/sh\n"
            f'exec "{VERIFY_PYTHON}" "{Path(__file__).resolve()}" pre-push "$@"\n'
        ),
    }
    for name, content in wrappers.items():
        path = HOOKS_ROOT / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o700)
    _git("config", "--local", "core.hooksPath", str(HOOKS_ROOT))
    _git("config", "--local", "commit.gpgsign", "true")
    _install_git_launcher()
    print(
        f"Installed owner-only public Git hooks in {HOOKS_ROOT} and scoped "
        f"launcher at {GIT_LAUNCHER}"
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser("pre-commit")
    post_index_parser = subparsers.add_parser("post-index-change")
    post_index_parser.add_argument("worktree_updated")
    post_index_parser.add_argument("skip_worktree_updated")
    pre_push_parser = subparsers.add_parser("pre-push")
    pre_push_parser.add_argument("remote_name")
    pre_push_parser.add_argument("remote_location")
    subparsers.add_parser("verify-index")
    subparsers.add_parser("sync-approved")
    subparsers.add_parser("install-hooks")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        if args.command == "pre-commit":
            pre_commit()
        elif args.command == "post-index-change":
            post_index_change(
                args.worktree_updated,
                args.skip_worktree_updated,
            )
        elif args.command == "pre-push":
            pre_push(
                args.remote_name,
                args.remote_location,
                sys.stdin.read(),
            )
        elif args.command == "verify-index":
            verify_public_tree(None)
        elif args.command == "sync-approved":
            sync_approved_sources()
        elif args.command == "install-hooks":
            install_hooks()
    except (AutomationError, OSError, subprocess.SubprocessError) as exc:
        print(f"public Git automation refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
