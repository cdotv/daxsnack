"""Build and validate temporary history-free snapshots for the existing Git sync."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from contextlib import contextmanager

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.validate_public_export import (
    ROOT,
    _load_manifest,
    _validate_content,
    validate_boundary,
)
from tools.public_metadata import materialize_public_content

DEFAULT_DESTINATION = ROOT.parent / f"{ROOT.name}-public"


class ExportError(RuntimeError):
    """Raised when a public export cannot be built safely."""


def _write_reviewed_files(repository: Path, entries: list[dict]) -> None:
    for entry in entries:
        source = ROOT / entry["path"]
        source_content = source.read_bytes()
        content = materialize_public_content(entry, source_content)
        if _validate_content(entry["target"], content, entry):
            raise ExportError(f"source failed rescan: {entry['path']}")

        target = repository / entry["target"]
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open("xb") as target_file:
            target_file.write(content)
        target.chmod(0o600)


def _validate_export_tree(repository: Path, entries: list[dict]) -> None:
    expected = {entry["target"]: entry for entry in entries}
    actual = set()

    for candidate in repository.rglob("*"):
        relative_path = candidate.relative_to(repository)
        if relative_path.parts[0] == ".git":
            raise ExportError("Git metadata in export")
        if candidate.is_symlink():
            raise ExportError("export contains a symlink")
        if candidate.is_dir():
            continue
        if not candidate.is_file():
            raise ExportError("export contains a non-regular file")
        relative = relative_path.as_posix()
        actual.add(relative)

    if actual != set(expected):
        missing = sorted(set(expected) - actual)
        extra = sorted(actual - set(expected))
        raise ExportError(f"export file mismatch; missing={missing}, extra={extra}")

    for target, entry in expected.items():
        exported = repository / target
        content = exported.read_bytes()
        expected_content = materialize_public_content(
            entry, (ROOT / entry["path"]).read_bytes()
        )
        if content != expected_content:
            raise ExportError(f"source changed during export: {entry['path']}")
        findings = _validate_content(target, content, entry)
        if findings:
            raise ExportError("exported content failed the private-content scan")
        if exported.stat().st_mode & 0o111:
            raise ExportError(f"exported file is executable: {target}")


@contextmanager
def build_export():
    """Private preview only. Never initialize or write a Git repository."""
    errors = validate_boundary()
    if errors:
        raise ExportError(errors[0])
    entries = _load_manifest()["public_file"]
    with tempfile.TemporaryDirectory(prefix="release-review-") as directory:
        snapshot = Path(directory)
        _write_reviewed_files(snapshot, entries)
        _validate_export_tree(snapshot, entries)
        yield snapshot


def validate_existing_export(repository: Path) -> None:
    from tools import public_git_automation as sync

    if repository.is_symlink() or repository.resolve(
        strict=True
    ) != sync.PUBLIC_ROOT.resolve(strict=True):
        raise ExportError("Unexpected public checkout")
    sync._assert_repository()
    sync._ensure_worktree_fully_staged()
    targets = sync._manifest_targets()
    sync._ensure_approved_sources_committed(targets)
    with tempfile.TemporaryDirectory() as directory:
        snapshot = Path(directory)
        sync._materialize_snapshot(None, snapshot)
        _validate_export_tree(snapshot, _load_manifest()["public_file"])


if __name__ == "__main__":
    with build_export() as snapshot:
        print("Validated temporary export with no Git metadata.")
