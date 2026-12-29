#!/usr/bin/env python3
"""Run the fail-closed security audit for the reviewed public repository."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.build_public_export import validate_existing_export
from tools.validate_public_export import ROOT, _load_manifest

DEFAULT_PUBLIC_REPOSITORY = ROOT.parent / f"{ROOT.name}-public"
DEFAULT_TOOLS_ROOT = ROOT.parent / ".daxsnack-security-tools"
DEFAULT_REPORT = ROOT / "security" / "public_release_audit.json"
DETECT_SECRETS_PARANOID_BASELINE = (
    ROOT / "security" / "detect_secrets_paranoid_baseline.json"
)

GITLEAKS_VERSION = "8.30.1"
GITLEAKS_ARCHIVE_SHA256 = (
    "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb"
)
GITLEAKS_BINARY_SHA256 = (
    "88f91962aa2f93ac6ab281d553b9e125f5197bbbce38f9f2437f7299c32e5509"
)
DETECT_SECRETS_VERSION = "1.5.0"
PIP_AUDIT_VERSION = "2.10.1"

REVIEWED_LICENSES = {
    ("numpy", "2.2.6"): "BSD-3-Clause",
    ("pandas", "2.3.1"): "BSD-3-Clause",
    ("python-dateutil", "2.9.0.post0"): "Apache-2.0 OR BSD-3-Clause",
    ("pytz", "2025.2"): "MIT",
    ("ta", "0.11.0"): "MIT",
    ("gunicorn", "23.0.0"): "MIT",
    ("brotli", "1.2.1"): "MIT",
    ("wheel", "0.47.0"): "MIT",
    ("six", "1.17.0"): "MIT",
    ("setuptools", "84.1.0"): "MIT",
    ("asgiref", "3.10.0"): "BSD-3-Clause",
    ("black", "26.10.1"): "MIT",
    ("certifi", "2026.10.18"): "MPL-2.0",
    ("charset-normalizer", "3.4.4"): "MIT",
    ("click", "8.4.2"): "BSD-3-Clause",
    ("django", "5.2.20"): "BSD-3-Clause",
    ("django-ratelimit", "4.1.0"): "Apache-2.0",
    ("idna", "3.15"): "BSD-3-Clause",
    ("mypy-extensions", "1.1.0"): "MIT",
    ("packaging", "25.0"): "Apache-2.0 OR BSD-2-Clause",
    ("pathspec", "1.1.1"): "MPL-2.0",
    ("platformdirs", "4.10.0"): "MIT",
    ("psycopg2-binary", "2.9.11"): "LGPL-3.0-only",
    ("python-decouple", "3.8"): "MIT",
    ("pytokens", "0.4.1"): "MIT",
    ("redis", "7.1.0"): "MIT",
    ("requests", "2.33.0"): "Apache-2.0",
    ("sqlparse", "0.6.1"): "BSD-3-Clause",
    ("tzdata", "2025.2"): "Apache-2.0",
    ("urllib3", "2.8.0"): "MIT",
    ("websocket-client", "1.9.0"): "Apache-2.0",
    ("whitenoise", "6.11.0"): "MIT",
}

DETECT_DISABLED_FILTERS = (
    "detect_secrets.filters.allowlist.is_line_allowlisted",
    "detect_secrets.filters.heuristic.is_indirect_reference",
    "detect_secrets.filters.heuristic.is_likely_id_string",
    "detect_secrets.filters.heuristic.is_lock_file",
    "detect_secrets.filters.heuristic.is_not_alphanumeric_string",
    "detect_secrets.filters.heuristic.is_potential_uuid",
    "detect_secrets.filters.heuristic.is_prefixed_with_dollar_sign",
    "detect_secrets.filters.heuristic.is_sequential_string",
    "detect_secrets.filters.heuristic.is_swagger_file",
    "detect_secrets.filters.heuristic.is_templated_secret",
)


class AuditError(RuntimeError):
    """Raised when a public release audit check fails."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _subprocess_environment(tools_root: Path) -> dict[str, str]:
    return {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(tools_root),
        "LC_ALL": "C",
        "PATH": "/usr/bin:/bin",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PIPAPI_PYTHON_LOCATION": str(tools_root / "venv" / "bin" / "python"),
        "PYTHONUTF8": "1",
    }


def _run(
    arguments: list[str],
    *,
    environment: dict[str, str],
    cwd: Path,
    allowed_returncodes: tuple[int, ...] = (0,),
    timeout: int = 1800,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        arguments,
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode not in allowed_returncodes:
        command = Path(arguments[0]).name
        raise AuditError(f"{command} failed with exit code {result.returncode}")
    return result


def _tool_version(
    executable: Path,
    arguments: list[str],
    expected: str,
    *,
    environment: dict[str, str],
) -> str:
    result = _run(
        [str(executable), *arguments],
        environment=environment,
        cwd=ROOT,
    )
    output = (result.stdout or result.stderr).strip()
    if expected not in output:
        raise AuditError(f"unexpected {executable.name} version: {output!r}")
    return expected


def _verify_tool_environment_lock(
    tools_root: Path,
    *,
    environment: dict[str, str],
) -> dict:
    lock_path = ROOT / "security" / "audit-requirements.lock"
    expected = {
        line.strip()
        for line in lock_path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    result = _run(
        [
            str(tools_root / "venv" / "bin" / "python"),
            "-m",
            "pip",
            "freeze",
            "--all",
        ],
        environment=environment,
        cwd=ROOT,
    )
    actual = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise AuditError(f"audit tool lock mismatch: {missing=}, {extra=}")
    return {
        "package_count": len(actual),
        "lock_sha256": _sha256(lock_path),
    }


def _detect_findings(scan: dict) -> int:
    return len(_detect_finding_records(scan))


def _detect_finding_records(scan: dict) -> list[dict]:
    results = scan.get("results")
    if not isinstance(results, dict):
        raise AuditError("detect-secrets returned an invalid result document")

    records = []
    for filename, findings in results.items():
        if (
            not isinstance(filename, str)
            or filename.startswith("/")
            or "\\" in filename
            or any(part in {"", ".", ".."} for part in filename.split("/"))
            or not isinstance(findings, list)
        ):
            raise AuditError("detect-secrets returned an invalid finding path")
        for finding in findings:
            if not isinstance(finding, dict):
                raise AuditError("detect-secrets returned an invalid finding")
            finding_type = finding.get("type")
            hashed_secret = finding.get("hashed_secret")
            line_number = finding.get("line_number")
            if (
                not isinstance(finding_type, str)
                or not re.fullmatch(r"[0-9a-f]{40}", str(hashed_secret))
                or not isinstance(line_number, int)
                or isinstance(line_number, bool)
                or line_number < 1
            ):
                raise AuditError("detect-secrets returned an invalid finding")
            records.append(
                {
                    "filename": filename,
                    "hashed_secret": hashed_secret,
                    "line_number": line_number,
                    "type": finding_type,
                }
            )
    return sorted(
        records,
        key=lambda item: (
            item["filename"],
            item["line_number"],
            item["type"],
            item["hashed_secret"],
        ),
    )


def _detect_finding_summary(scan: dict) -> tuple[int, str]:
    records = _detect_finding_records(scan)
    payload = json.dumps(
        records,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return len(records), hashlib.sha256(payload).hexdigest()


def _load_detect_secrets_baseline(path: Path) -> dict:
    try:
        baseline = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError("invalid paranoid detect-secrets baseline") from exc

    required_keys = {
        "finding_count",
        "findings_sha256",
        "scanner_version",
        "schema_version",
    }
    if not isinstance(baseline, dict) or set(baseline) != required_keys:
        raise AuditError("invalid paranoid detect-secrets baseline")
    if (
        baseline["schema_version"] != 1
        or baseline["scanner_version"] != DETECT_SECRETS_VERSION
        or not isinstance(baseline["finding_count"], int)
        or isinstance(baseline["finding_count"], bool)
        or baseline["finding_count"] < 0
        or not re.fullmatch(r"[0-9a-f]{64}", str(baseline["findings_sha256"]))
    ):
        raise AuditError("invalid paranoid detect-secrets baseline")
    return baseline


def _run_detect_secrets(
    executable: Path,
    repository: Path,
    *,
    environment: dict[str, str],
    paranoid: bool,
    reviewed_baseline: dict | None = None,
) -> dict:
    arguments = [
        str(executable),
        "--cores",
        "1",
        "scan",
        "--all-files",
        "--force-use-all-plugins",
        "--no-verify",
        "--exclude-files",
        r"(^|/)\.git/",
    ]
    if paranoid:
        arguments.extend(["--base64-limit", "3.0", "--hex-limit", "2.5"])
        for filter_path in DETECT_DISABLED_FILTERS:
            arguments.extend(["--disable-filter", filter_path])
    arguments.append(".")

    result = _run(arguments, environment=environment, cwd=repository)
    try:
        scan = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AuditError("detect-secrets returned invalid JSON") from exc
    finding_count, findings_sha256 = _detect_finding_summary(scan)
    reviewed_false_positive_count = 0
    if paranoid:
        if reviewed_baseline is None:
            raise AuditError("paranoid detect-secrets baseline was not provided")
        expected = (
            reviewed_baseline["finding_count"],
            reviewed_baseline["findings_sha256"],
        )
        if (finding_count, findings_sha256) != expected:
            raise AuditError(
                "paranoid detect-secrets findings differ from the reviewed baseline"
            )
        reviewed_false_positive_count = finding_count
    elif finding_count:
        # Parameter fingerprints and pinned SHA-256s are public data. Permit
        # only reviewed digest records, never keyword or credential findings.
        records = _detect_finding_records(scan)
        if any(record["type"] != "Hex High Entropy String" for record in records):
            raise AuditError("detect-secrets found possible credentials")
        baseline = _load_detect_secrets_baseline(
            ROOT / "security/detect_secrets_standard_baseline.json"
        )
        if (finding_count, findings_sha256) != (
            baseline["finding_count"],
            baseline["findings_sha256"],
        ):
            raise AuditError("Unexpected detect-secrets digest findings")
        reviewed_false_positive_count = finding_count

    if paranoid:
        active_filters = {
            item.get("path")
            for item in scan.get("filters_used", [])
            if isinstance(item, dict)
        }
        expected_filters = {"detect_secrets.filters.regex.should_exclude_file"}
        if active_filters != expected_filters:
            raise AuditError(
                "paranoid detect-secrets scan retained suppression filters"
            )
    return {
        "finding_count": 0,
        "plugin_count": len(scan.get("plugins_used", [])),
        "reviewed_false_positive_count": reviewed_false_positive_count,
        "suppression_filters_disabled": paranoid,
    }


def _run_gitleaks(
    executable: Path,
    repository: Path,
    *,
    environment: dict[str, str],
    temporary_directory: Path,
) -> dict:
    report_path = temporary_directory / "gitleaks.json"
    result = _run(
        [
            str(executable),
            "dir",
            str(repository),
            "--no-banner",
            "--no-color",
            "--redact=100",
            "--report-format=json",
            f"--report-path={report_path}",
            "--max-archive-depth=2",
            "--max-decode-depth=10",
            "--max-target-megabytes=5",
            "--ignore-gitleaks-allow",
            f"--gitleaks-ignore-path={os.devnull}",
            "--exit-code=2",
        ],
        environment=environment,
        cwd=ROOT,
        allowed_returncodes=(0, 2),
    )
    try:
        findings = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AuditError("Gitleaks did not produce a valid JSON report") from exc
    if not isinstance(findings, list):
        raise AuditError("Gitleaks returned an invalid result document")
    if result.returncode == 2 or findings:
        raise AuditError(f"Gitleaks found {len(findings)} possible secrets")
    return {
        "finding_count": 0,
        "redaction_percent": 100,
        "source_allow_comments_ignored": True,
    }


def _read_requirements(path: Path, base_path: Path | None = None) -> dict[str, str]:
    base_path = base_path or path.parent
    requirements = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-r "):
            nested = (base_path / line[3:].strip()).resolve(strict=True)
            requirements.update(_read_requirements(nested, nested.parent))
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+)", line)
        if not match:
            raise AuditError(f"unreviewed requirement syntax in {path.name}")
        name = match.group(1).lower().replace("_", "-")
        requirements[name] = match.group(2)
    return requirements


def _read_hashed_requirements(path: Path) -> tuple[dict[str, str], set[str]]:
    requirements = {}
    hashes = set()
    pattern = re.compile(
        r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.+!-]+) " r"--hash=sha256:([0-9a-f]{64})"
    )

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = pattern.fullmatch(line)
        if not match:
            raise AuditError(f"invalid hash-locked requirement in {path.name}")
        name = match.group(1).lower().replace("_", "-")
        if name in requirements:
            raise AuditError(f"duplicate hash-locked requirement in {path.name}")
        digest = match.group(3)
        if digest in hashes:
            raise AuditError(f"duplicate distribution hash in {path.name}")
        requirements[name] = match.group(2)
        hashes.add(digest)

    if not requirements:
        raise AuditError(f"empty hash-locked requirements file: {path.name}")
    return requirements, hashes


def _run_pip_audit(
    executable: Path,
    requirements: Path,
    *,
    environment: dict[str, str],
) -> dict:
    result = _run(
        [
            str(executable),
            "--requirement",
            str(requirements),
            "--format=json",
            "--progress-spinner=off",
            "--strict",
        ],
        environment=environment,
        cwd=ROOT,
        allowed_returncodes=(0, 1),
    )
    try:
        audit = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AuditError("pip-audit returned invalid JSON") from exc
    dependencies = audit.get("dependencies")
    if not isinstance(dependencies, list):
        raise AuditError("pip-audit returned an invalid result document")
    vulnerabilities = sum(len(item.get("vulns", [])) for item in dependencies)
    if result.returncode == 1 or vulnerabilities:
        raise AuditError(f"pip-audit found {vulnerabilities} vulnerabilities")
    return {
        "dependency_count": len(dependencies),
        "vulnerability_count": 0,
    }


def _run_tool_environment_audit(
    executable: Path,
    *,
    environment: dict[str, str],
) -> dict:
    result = _run(
        [
            str(executable),
            "--local",
            "--format=json",
            "--progress-spinner=off",
            "--strict",
        ],
        environment=environment,
        cwd=ROOT,
        allowed_returncodes=(0, 1),
    )
    try:
        audit = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AuditError("tool-environment pip-audit returned invalid JSON") from exc
    dependencies = audit.get("dependencies")
    if not isinstance(dependencies, list):
        raise AuditError("tool-environment pip-audit returned invalid results")
    vulnerabilities = sum(len(item.get("vulns", [])) for item in dependencies)
    if result.returncode == 1 or vulnerabilities:
        raise AuditError(
            f"audit tool environment contains {vulnerabilities} vulnerabilities"
        )
    return {
        "dependency_count": len(dependencies),
        "vulnerability_count": 0,
    }


def _license_review(requirements: dict[str, str]) -> dict:
    selected = set(requirements.items())
    reviewed = set(REVIEWED_LICENSES)
    if selected != reviewed:
        unknown = sorted(selected - reviewed)
        missing = sorted(reviewed - selected)
        raise AuditError(f"dependency license review mismatch: {unknown=}, {missing=}")

    packages = []
    for name, reviewed_version in sorted(reviewed):
        packages.append(
            {
                "name": name,
                "version": reviewed_version,
                "license": REVIEWED_LICENSES[(name, reviewed_version)],
            }
        )
    return {
        "status": "compatible",
        "packages": packages,
        "bundled_dependency_code": False,
    }


def _git_state(
    repository: Path,
    *,
    environment: dict[str, str],
) -> dict:
    def git(*arguments: str) -> str:
        return _run(
            ["git", *arguments],
            environment=environment,
            cwd=repository,
        ).stdout.strip()

    if git("symbolic-ref", "--short", "HEAD") != "main":
        raise AuditError("public checkout must be on main")
    return {
        "branch": "main",
        "index_tree": git("write-tree"),
        "public_head": git("rev-parse", "HEAD"),
        "tracked_file_count": len(git("ls-files").splitlines()),
    }


def _write_report(path: Path, report: dict) -> str:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile(
        mode="wb",
        dir=path.parent,
        prefix=f".{path.name}.",
        delete=False,
    ) as temporary_file:
        temporary_path = Path(temporary_file.name)
        temporary_file.write(payload)
        temporary_file.flush()
        os.fsync(temporary_file.fileno())
    try:
        temporary_path.chmod(0o600)
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)
    return hashlib.sha256(payload).hexdigest()


def audit_public_release(
    repository: Path,
    tools_root: Path,
    report_path: Path,
    *,
    manual_review_confirmed: bool,
) -> tuple[dict, str]:
    if not manual_review_confirmed:
        raise AuditError("complete manual review must be explicitly confirmed")

    repository = repository.expanduser().resolve(strict=True)
    tools_root = tools_root.expanduser().resolve(strict=True)
    report_path = report_path.expanduser()
    environment = _subprocess_environment(tools_root)

    validate_existing_export(repository)
    manifest = _load_manifest()
    manifest_entries = manifest["public_file"]

    gitleaks = tools_root / "bin" / "gitleaks"
    gitleaks_archive = tools_root / "downloads" / "gitleaks_8.30.1_linux_x64.tar.gz"
    detect_secrets = tools_root / "venv" / "bin" / "detect-secrets"
    pip_audit = tools_root / "venv" / "bin" / "pip-audit"
    for executable in (gitleaks, detect_secrets, pip_audit):
        if executable.is_symlink() or not executable.is_file():
            raise AuditError(f"missing or invalid audit executable: {executable.name}")

    if not gitleaks_archive.is_file():
        raise AuditError("verified Gitleaks release archive is missing")
    if _sha256(gitleaks_archive) != GITLEAKS_ARCHIVE_SHA256:
        raise AuditError("Gitleaks release archive checksum mismatch")
    if _sha256(gitleaks) != GITLEAKS_BINARY_SHA256:
        raise AuditError("Gitleaks binary checksum mismatch")
    versions = {
        "gitleaks": _tool_version(
            gitleaks,
            ["version"],
            GITLEAKS_VERSION,
            environment=environment,
        ),
        "detect-secrets": _tool_version(
            detect_secrets,
            ["--version"],
            DETECT_SECRETS_VERSION,
            environment=environment,
        ),
        "pip-audit": _tool_version(
            pip_audit,
            ["--version"],
            PIP_AUDIT_VERSION,
            environment=environment,
        ),
    }
    tool_environment_lock = _verify_tool_environment_lock(
        tools_root,
        environment=environment,
    )
    paranoid_baseline = _load_detect_secrets_baseline(DETECT_SECRETS_PARANOID_BASELINE)

    runtime_requirements = _read_requirements(repository / "requirements.txt")
    development_requirements = _read_requirements(repository / "requirements-dev.txt")
    ci_requirements, ci_hashes = _read_hashed_requirements(
        repository / "requirements-ci.txt"
    )
    ta, ta_hashes = _read_hashed_requirements(repository / "requirements-ta.txt")
    if set(ta) != {"ta"} or ta_hashes & ci_hashes or "ta" in ci_requirements:
        raise AuditError("Invalid source-only dependency lock")
    ci_requirements.update(ta)
    ci_hashes.update(ta_hashes)
    if ci_requirements != development_requirements:
        raise AuditError("CI lock does not match reviewed development requirements")

    with tempfile.TemporaryDirectory(dir=tools_root) as temporary_directory:
        scans = {
            "gitleaks": _run_gitleaks(
                gitleaks,
                repository,
                environment=environment,
                temporary_directory=Path(temporary_directory),
            ),
            "detect_secrets_standard": _run_detect_secrets(
                detect_secrets,
                repository,
                environment=environment,
                paranoid=False,
            ),
            "detect_secrets_paranoid": _run_detect_secrets(
                detect_secrets,
                repository,
                environment=environment,
                paranoid=True,
                reviewed_baseline=paranoid_baseline,
            ),
        }

    dependency_audits = {
        "runtime": _run_pip_audit(
            pip_audit,
            repository / "requirements.txt",
            environment=environment,
        ),
        "development": _run_pip_audit(
            pip_audit,
            repository / "requirements-dev.txt",
            environment=environment,
        ),
        "ci": _run_pip_audit(
            pip_audit,
            repository / "requirements-ci.txt",
            environment=environment,
        ),
        "audit_tool_environment": _run_tool_environment_audit(
            pip_audit,
            environment=environment,
        ),
    }

    report = {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "result": "pass",
        "export": {
            "file_count": len(manifest_entries),
            "files": [
                {
                    "path": entry["target"],
                    "sha256": _sha256(repository / entry["target"]),
                }
                for entry in manifest_entries
            ],
            "manifest_sha256": _sha256(ROOT / "public_export.toml"),
            "git": _git_state(repository, environment=environment),
        },
        "scanner_versions": versions,
        "scanner_provenance": {
            "gitleaks_archive_sha256": GITLEAKS_ARCHIVE_SHA256,
            "gitleaks_binary_sha256": GITLEAKS_BINARY_SHA256,
            "detect_secrets_paranoid_baseline_sha256": _sha256(
                DETECT_SECRETS_PARANOID_BASELINE
            ),
            "python_tool_environment": tool_environment_lock,
        },
        "scanner_results": scans,
        "dependency_audits": dependency_audits,
        "ci_lock": {
            "package_count": len(ci_requirements),
            "unique_hash_count": len(ci_hashes),
        },
        "license_review": _license_review(development_requirements),
        "manual_review": {
            "status": "confirmed",
            "file_count": len(manifest_entries),
            "reviewed_complete_files": True,
        },
    }
    report_digest = _write_report(report_path, report)
    return report, report_digest


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository",
        type=Path,
        default=DEFAULT_PUBLIC_REPOSITORY,
    )
    parser.add_argument("--tools-root", type=Path, default=DEFAULT_TOOLS_ROOT)
    parser.add_argument("--report", type=Path, default=DEFAULT_REPORT)
    parser.add_argument("--manual-review-confirmed", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        report, report_digest = audit_public_release(
            args.repository,
            args.tools_root,
            args.report,
            manual_review_confirmed=args.manual_review_confirmed,
        )
    except (AuditError, OSError, subprocess.SubprocessError) as exc:
        print(f"public release audit failed: {exc}", file=sys.stderr)
        return 1

    print(
        "public release audit passed: "
        f"{report['export']['file_count']} files, "
        "0 secret findings, 0 known dependency vulnerabilities"
    )
    print(f"private report SHA-256: {report_digest}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
