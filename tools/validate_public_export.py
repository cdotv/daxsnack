#!/usr/bin/env python3
"""Validate paths, modes, pins and projected public content."""

from __future__ import annotations

import ipaddress
import json
import os
from functools import lru_cache
import hashlib
import re
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.public_metadata import PublicMetadataError, materialize_public_content

ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = ROOT / "public_export.toml"

REQUIRED_POLICY = {
    "default": "tracked-source",
    "git_history": "exclude",
    "unlisted_files": "classify",
    "symlinks": "exclude",
    "binary_files": "sha256-pinned",
    "max_file_size_bytes": 4194304,
    "approved_path_updates": "rescan",
}

ALLOWED_HIDDEN_TARGETS = {".env.example", ".github/workflows/ci.yml", ".gitignore"}
EXECUTABLE_SOURCES = {
    "test.sh",
    "ops/cron_env.sh",
    "ops/harden_permissions.sh",
    "ops/backfill_sp35_nl25.sh",
}
PRIVATE_PATHS = {
    ".codex",
    ".gitignore",
    "OPEN_SOURCE_PROGRESS.md",
    "config/settings.py",
    "config/devsettings.py",
    "requirements.txt",
    "data/live_account_monte_carlo_full.json",
    "data/live_account_monte_carlo_full.svg",
    "security/public_release_audit.json",
    "security/detect_secrets_paranoid_baseline.json",
    "security/detect_secrets_standard_baseline.json",
    "security/private_indicators.json",
}
# New ordinary source files use an identity mapping. New datasets and binary
# assets require an explicit entry so runtime captures cannot be mistaken for research.
SOURCE_SUFFIXES = {
    ".py",
    ".sh",
    ".md",
    ".js",
    ".css",
    ".html",
    ".rst",
    ".ts",
    ".tsx",
    ".jsx",
    ".scss",
    ".sql",
}
FORBIDDEN_PATH_TERMS = re.compile(
    r"(?:^|/)(?:secrets?|credentials?|session[s]?|cookies?|id_rsa|id_ed25519|private_key|live_mirror_intents|candles|stream_health|__pycache__)(?:[./_-]|$)"
    r"|(?:^|/)data/(?:account_|open_trades|closed_trades|home_payload|setup_of_the_day|live_account|runtime|positions|trades|logs/)"
    r"|\.(?:pem|pfx|p12|key|log|bak|sqlite3?|db|dump|pyc|tar|gz|zip)$",
    re.I,
)
OPERATIONAL_PATTERNS = (re.compile(r"(?:/ho" r"me/|/Us" r"ers/|[A-Za-z]:\\Users\\)"),)

SECRET_PATTERNS = (
    re.compile(
        r"""(?ix)(?:^|[^\w])(?:[\w-]{0,40}[_-])?(?:access[_-]?token|api[_-]?key|client[_-]?secret|secret[_-]?key|password|passwd|refresh[_-]?token|sessionid|authorization|cookie|x-security-token|cst|account[_-]?id)["']?\s*[:=]\s*(?:["'][^"'\r\n]{8,}["']|[\w+/-]{12,}(?=[ \t]*(?:$|[;#])))""",
        re.M,
    ),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bgh[opsu]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}\b", re.IGNORECASE),
    re.compile(
        r"\b(?:access[_-]?token|api[_-]?key|client[_-]?secret|password|passwd|"
        r"refresh[_-]?token)\b\s*[:=]\s*['\"][^'\"\r\n]{8,}['\"]",
        re.IGNORECASE,
    ),
    re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@", re.IGNORECASE),
)

EMAIL_PATTERN = re.compile(
    r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})"
)
IPV4_PATTERN = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
ALLOWED_EMAIL_DOMAINS = {
    "example.com",
    "example.net",
    "example.org",
}

THIRD_PARTY_ATTRIBUTION_PATHS = {
    "static/images/tech/javascript-community.svg",
}

FORBIDDEN_PUBLIC_IDENTITIES = re.compile(r"christopher\s+vogt", re.IGNORECASE)


def _load_manifest() -> dict:
    with MANIFEST_PATH.open("rb") as manifest_file:
        manifest = tomllib.load(manifest_file)
    entries = manifest.get("public_file")
    if not isinstance(entries, list) or not all(
        isinstance(e, dict) and isinstance(e.get("path"), str) for e in entries
    ):
        return manifest
    if not (ROOT / "public_scaffold").is_dir():
        return manifest
    named = {e["path"] for e in entries}
    for path in sorted(_tracked_file_modes().keys() - named - PRIVATE_PATHS):
        if (
            path.startswith(("data/", "public_scaffold/"))
            or Path(path).suffix not in SOURCE_SUFFIXES
        ):
            raise ValueError(f"unclassified tracked path requires review: {path}")
        entries.append({"path": path, "target": path})
    manifest["public_file"] = sorted(entries, key=lambda e: e["path"])
    return manifest


def _tracked_file_modes() -> dict[str, str]:
    result = subprocess.run(
        ["git", "ls-files", "-s", "-z"],
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        check=True,
        capture_output=True,
    )
    tracked = {}
    for record in result.stdout.split(b"\0"):
        if not record:
            continue
        metadata, raw_path = record.split(b"\t", 1)
        mode = metadata.split(b" ", 1)[0].decode("ascii")
        tracked[raw_path.decode("utf-8")] = mode
    return tracked


def _validate_source_path(raw_path: object) -> tuple[str | None, list[str]]:
    errors = []
    if not isinstance(raw_path, str) or not raw_path:
        return None, ["public file path must be a non-empty string"]
    if "\\" in raw_path or any(character in raw_path for character in "*?[]{}"):
        errors.append(f"non-literal public path is forbidden: {raw_path!r}")

    path = PurePosixPath(raw_path)
    if path.is_absolute() or raw_path != path.as_posix():
        errors.append(f"public path must be normalized and relative: {raw_path!r}")
    if any(part in {"", ".", ".."} for part in path.parts):
        errors.append(f"public path traversal is forbidden: {raw_path!r}")
    if any(part.startswith(".") for part in path.parts):
        errors.append(f"hidden public paths are forbidden: {raw_path!r}")
    if raw_path in PRIVATE_PATHS or FORBIDDEN_PATH_TERMS.search(raw_path):
        errors.append(f"private path category cannot be approved: {raw_path!r}")
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", raw_path):
        errors.append("unsafe source path")
    return raw_path, errors


def _validate_target_path(raw_path: object) -> tuple[str | None, list[str]]:
    errors = []
    if not isinstance(raw_path, str) or not raw_path:
        return None, ["public target path must be a non-empty string"]
    if "\\" in raw_path or any(character in raw_path for character in "*?[]{}"):
        errors.append(f"non-literal public target is forbidden: {raw_path!r}")

    path = PurePosixPath(raw_path)
    if path.is_absolute() or raw_path != path.as_posix():
        errors.append(f"public target must be normalized and relative: {raw_path!r}")
    if any(part in {"", ".", ".."} for part in path.parts):
        errors.append(f"public target traversal is forbidden: {raw_path!r}")
    hidden_parts = [part for part in path.parts if part.startswith(".")]
    if hidden_parts and raw_path not in ALLOWED_HIDDEN_TARGETS:
        errors.append(f"hidden public targets are forbidden: {raw_path!r}")
    if FORBIDDEN_PATH_TERMS.search(raw_path) or (
        raw_path not in ALLOWED_HIDDEN_TARGETS
        and not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_./-]*", raw_path)
    ):
        errors.append(f"unsafe public target: {raw_path!r}")
    return raw_path, errors


@lru_cache(maxsize=1)
def _private_indicators():
    if not (ROOT / "public_scaffold").is_dir():
        return ()
    indicators = json.loads((ROOT / "security/private_indicators.json").read_text())
    if (ROOT / ".env").is_file():
        from decouple import RepositoryEnv

        for key, value in RepositoryEnv(str(ROOT / ".env")).data.items():
            if len(value) >= 5 and re.search(
                r"PASSWORD|SECRET|TOKEN|API_KEY|EMAIL_HOST|EMAIL_HOST_USER|NOTIFY_EMAIL|CAPITAL_ID|CAPITAL_USERNAME|DB_HOST|DB_USER|DB_NAME",
                key,
            ):
                indicators.append(value)
    return tuple(x.casefold() for x in indicators)


def _scan_text(path: str, text: str) -> list[str]:
    errors = []
    identity_targets = {"NOTICE", "README.md", "public_metadata.toml"}
    if path not in identity_targets and FORBIDDEN_PUBLIC_IDENTITIES.search(text):
        errors.append(f"private project identity in {path}")
    text_lower = text.casefold()
    # Literal values only. Keep the synthetic transport fixtures narrow and
    # continue checking every other string on those lines.
    candidate = text
    if path.startswith("tests/"):
        candidate = re.sub(
            r"""(["'](?:accountId|X-CAP-ACCOUNT-ID|CST|X-SECURITY-TOKEN|cookie)["']:\s*)["'](?:demo-account|live-account|account-example|test-demo|test-live|private demo|private live|security|lang=en; theme=|theme=(?:light|dark|invalid))["']""",
            r"\1None",
            candidate,
        )
    candidate = candidate.replace(
        "document.cookie = 'dax_disclaimer_closed=1; max-age=31536000; path=/';", ""
    )
    for pattern in SECRET_PATTERNS:
        if pattern.search(candidate):
            errors.append(f"possible credential material in {path}")
            break
    if any(value in text_lower for value in _private_indicators()):
        errors.append(f"private deployment or contact value in {path}")
    for pattern in OPERATIONAL_PATTERNS:
        if pattern.search(text):
            errors.append(f"operational environment indicator in {path}")
            break

    if path == "tools/public_git_automation.py":
        text = text.replace("git" + "@github.com:cdotv/daxsnack.git", "")
    if "@" in text and path not in THIRD_PARTY_ATTRIBUTION_PATHS:
        for match in EMAIL_PATTERN.finditer(text):
            if match.group(2).lower() not in ALLOWED_EMAIL_DOMAINS:
                errors.append(f"non-public email address in {path}")
                break

    for candidate in IPV4_PATTERN.findall(text):
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.is_global:
            errors.append(f"public IP address in {path}")
            break
    return errors


def _entry_is_binary(entry: dict) -> bool:
    return "sha256" in entry


def _validate_content(path: str, content: bytes, entry: dict) -> list[str]:
    return list(_checked_content(path, content, entry.get("sha256")))


@lru_cache(maxsize=512)
def _checked_content(path, content, digest):
    entry = {"sha256": digest} if digest is not None else {}
    errors = []
    if len(content) > REQUIRED_POLICY["max_file_size_bytes"]:
        return [
            f"public file exceeds {REQUIRED_POLICY['max_file_size_bytes']} bytes: {path}"
        ]

    if _entry_is_binary(entry):
        expected = entry.get("sha256")
        if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
            return [f"binary public file requires a SHA-256 digest: {path}"]
        actual = hashlib.sha256(content).hexdigest()
        if actual != expected:
            errors.append(f"binary public file digest changed: {path}")
        if Path(path).suffix.lower() not in {".gif", ".ico", ".png", ".webp", ".woff2"}:
            errors.append(f"unreviewed binary file type: {path}")
        return errors

    if b"\0" in content:
        return [f"binary content requires a pinned digest: {path}"]
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return [f"public text file is not UTF-8: {path}"]
    if path.endswith((".json", ".jsonl")):
        try:

            def check_keys(pairs):
                result = {}
                for name, value in pairs:
                    if name in result or re.search(
                        r"(?:^|[_-])(?:password|passwd|token|secret|cookie|api[_-]?key|credentials?|session|account[_-]?id|deal[_-]?id|email|address|authorization|cst|identifier)$",
                        name,
                        re.I,
                    ):
                        raise ValueError
                    result[name] = value
                return result

            for record in text.splitlines() if path.endswith(".jsonl") else [text]:
                parsed = json.loads(record, object_pairs_hook=check_keys)
                if "\\u" in record or "\\/" in record:
                    if _scan_text(path, json.dumps(parsed, ensure_ascii=False)):
                        raise ValueError
        except ValueError:
            return [f"invalid or sensitive structured data in {path}"]
    return _scan_text(path, text)


def validate_boundary() -> list[str]:
    errors = []
    try:
        manifest = _load_manifest()
    except (OSError, ValueError) as exc:
        return [f"cannot read public export manifest: {exc}"]

    if manifest.get("schema_version") != 6:
        errors.append("unsupported or missing manifest schema_version")

    policy = manifest.get("policy")
    if not isinstance(policy, dict):
        errors.append("manifest policy must be a table")
        policy = {}
    for key, expected in REQUIRED_POLICY.items():
        if policy.get(key) != expected:
            errors.append(f"policy {key!r} must remain {expected!r}")

    public_files = manifest.get("public_file")
    if not isinstance(public_files, list) or not public_files:
        errors.append("manifest must contain at least one reviewed public_file")
        return errors

    tracked_modes = _tracked_file_modes()
    seen_paths = set()
    seen_targets = set()
    ordered_paths = []
    for entry in public_files:
        if not isinstance(entry, dict) or set(entry) not in (
            {"path", "target"},
            {"path", "target", "sha256"},
            {"path", "target", "template"},
        ):
            errors.append(
                "each public_file must contain path and target, plus sha256 for binary files"
            )
            continue
        if "template" in entry and entry["template"] is not True:
            errors.append("public_file template must be true when present")
            continue

        path, path_errors = _validate_source_path(entry.get("path"))
        errors.extend(path_errors)
        if path is None:
            continue
        ordered_paths.append(path)
        if path in seen_paths:
            errors.append(f"duplicate public path: {path}")
            continue
        seen_paths.add(path)

        target, target_errors = _validate_target_path(entry.get("target"))
        errors.extend(target_errors)
        if target is None:
            continue
        if target in seen_targets:
            errors.append(f"duplicate public target: {target}")
            continue
        seen_targets.add(target)

        source = ROOT / path
        try:
            source.resolve(strict=True).relative_to(ROOT.resolve(strict=True))
        except (FileNotFoundError, ValueError):
            errors.append(f"public path is missing or escapes the repository: {path}")
            continue
        if source.is_symlink() or not source.is_file():
            errors.append(f"public path must be a regular non-symlink file: {path}")
            continue
        if source.stat().st_mode & 0o111 and path not in EXECUTABLE_SOURCES:
            errors.append(f"public source must be non-executable: {path}")
            continue
        tracked_mode = tracked_modes.get(path)
        if tracked_mode != ("100755" if path in EXECUTABLE_SOURCES else "100644"):
            errors.append(
                f"public source must be tracked, regular, and non-executable: {path}"
            )
            continue

        if any(parent.is_symlink() for parent in source.parents if parent != ROOT):
            errors.append(f"symlink in source path: {path}")
            continue
        if entry.get("sha256") and (path != target or not path.startswith("static/")):
            errors.append(f"binary must be a same-path static asset: {path}")
            continue
        try:
            content = source.read_bytes()
            if len(content) > REQUIRED_POLICY["max_file_size_bytes"]:
                errors.append(f"oversized source: {path}")
                continue
            rendered = materialize_public_content(entry, content)
            errors.extend(_validate_content(target, rendered, entry))
        except (PublicMetadataError, UnicodeError, ValueError):
            errors.append(f"cannot render approved source: {path}")

    if ordered_paths != sorted(ordered_paths):
        errors.append("public_file entries must be sorted by path")
    return errors


def main() -> int:
    try:
        errors = validate_boundary()
    except subprocess.CalledProcessError as exc:
        print(f"public boundary validation failed: git inspection failed: {exc}")
        return 1

    if errors:
        print("public boundary validation failed:")
        for error in errors:
            print(f"- {error}")
        return 1

    manifest = _load_manifest()
    print(f"public boundary valid: {len(manifest['public_file'])} path-approved files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
