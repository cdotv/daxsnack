"""Validation at the boundary between CLI/broker input and local resources."""

from __future__ import annotations

import os
import re
import stat
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def instrument_code(value: str) -> str:
    """One broker instrument or resolution, safe as a filename component."""
    if not isinstance(value, str) or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", value
    ):
        raise ValueError("Invalid instrument or resolution")
    return value


def portfolio_universe(value: str) -> str:
    """A portfolio filter can contain multiple terms but never CLI options."""
    if value and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.,| +:-]{0,4095}", value):
        raise ValueError("Invalid portfolio universe")
    return value


def _safe_components(path: Path) -> None:
    for component in path.parts[1:]:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._ +()-]{0,254}", component):
            raise ValueError("Unsafe path component")


def _configured_roots(variable: str):
    for entry in os.environ.get(variable, "").split(os.pathsep):
        if entry and os.path.isabs(entry) and ".." not in Path(entry).parts:
            root = Path(os.path.realpath(entry))
            if root.parent != root and root != Path.home():
                yield root


def _checked_under(candidate: str, root: Path) -> str:
    # Normalize first, then compare complete directory components. Never
    # accept links out of the selected root, including dangling links.
    base = os.path.realpath(root)
    resolved = os.path.realpath(candidate)
    if not resolved.startswith(base + os.sep) or resolved != candidate:
        raise ValueError("Path leaves the selected directory or follows a link")
    if os.path.exists(resolved):
        info = os.stat(resolved, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected an unlinked regular file")
    return resolved


def data_file(value: str | Path, *suffixes: str, candle_roots=()) -> str:
    """Return a confined filename, never a caller-controlled base directory.

    Deployment-specific external data directories require prior operator
    configuration. Temporary inputs must belong to this uid and be private.
    """
    raw = os.fspath(value)
    if not raw or ".." in Path(raw).parts or "\x00" in raw or "\\" in raw:
        raise ValueError("Invalid data path")
    path = Path(os.path.abspath(raw))
    if path.suffix.lower() not in (suffixes or (".json",)):
        raise ValueError("Unexpected data file type")
    roots = [ROOT, *_configured_roots("DAXSNACK_DATA_ROOTS")]
    if ".log" in suffixes:
        roots += [Path.home() / "logs", Path("/srv/logs")]
    if candle_roots:
        roots += [Path(root) / "data" / "candles" for root in candle_roots]
    for base in roots:
        if path.is_relative_to(base):
            _safe_components(Path("/") / path.relative_to(base))
            if base == ROOT and path.parts[len(base.parts) :][:1] in (
                ("security",),
                ("public_scaffold",),
            ):
                raise ValueError("Reserved project directory")
            return _checked_under(str(path), base)
    # NamedTemporaryFile and TemporaryDirectory are also used by the
    # optimizer. Never allow creation of a predictable name in shared /tmp.
    temp = Path(tempfile.gettempdir()).resolve()
    if path.is_relative_to(temp):
        rel = path.relative_to(temp)
        _safe_components(Path("/") / rel)
        if not rel.parts:
            raise ValueError("Missing temporary filename")
        first = temp / rel.parts[0]
        if first.is_symlink() or not first.exists():
            raise ValueError("Missing private temporary location")
        info = first.stat()
        if info.st_uid == os.getuid() and not info.st_mode & 0o077:
            return _checked_under(str(path), temp)
    raise ValueError("Data path outside configured roots")


def candle_root(value: str) -> str:
    """Check a configured repository before inspecting its candle cache."""
    if not os.path.isabs(value) or ".." in Path(value).parts:
        raise ValueError("Expected an absolute candle repository path")
    root = os.path.realpath(value)
    if root == os.path.abspath(os.sep) or root == str(Path.home()):
        raise ValueError("Unsafe candle repository root")
    directory = os.path.realpath(os.path.join(root, "data", "candles"))
    if not directory.startswith(root + os.sep) or directory != os.path.join(
        root, "data", "candles"
    ):
        raise ValueError("Linked candle directory")
    if not os.path.isdir(directory):
        raise ValueError("Missing candle directory")
    return root
