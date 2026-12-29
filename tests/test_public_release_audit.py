import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools.audit_public_release import (
    AuditError,
    REVIEWED_LICENSES,
    _detect_finding_summary,
    _detect_findings,
    _license_review,
    _load_detect_secrets_baseline,
    _read_hashed_requirements,
    _read_requirements,
    _run_detect_secrets,
)


class PublicReleaseAuditTests(unittest.TestCase):
    def test_detect_findings_counts_every_result(self):
        scan = {
            "results": {
                "one.py": [
                    {
                        "type": "Keyword Detector",
                        "hashed_secret": "a" * 40,
                        "line_number": 1,
                    }
                ],
                "two.py": [
                    {
                        "type": "High Entropy",
                        "hashed_secret": "b" * 40,
                        "line_number": 2,
                    },
                    {
                        "type": "Token",
                        "hashed_secret": "c" * 40,
                        "line_number": 3,
                    },
                ],
            }
        }
        self.assertEqual(_detect_findings(scan), 3)

    def test_detect_findings_rejects_invalid_documents(self):
        with self.assertRaises(AuditError):
            _detect_findings({"results": []})

    def test_detect_finding_summary_is_order_independent(self):
        finding_one = {
            "type": "Keyword Detector",
            "hashed_secret": "a" * 40,
            "line_number": 2,
        }
        finding_two = {
            "type": "High Entropy",
            "hashed_secret": "b" * 40,
            "line_number": 1,
        }
        first = {
            "results": {
                "two.py": [finding_two],
                "one.py": [finding_one],
            }
        }
        second = {
            "results": {
                "one.py": [finding_one],
                "two.py": [finding_two],
            }
        }
        self.assertEqual(
            _detect_finding_summary(first), _detect_finding_summary(second)
        )

    def test_paranoid_baseline_is_strict(self):
        with TemporaryDirectory() as directory:
            baseline = Path(directory) / "baseline.json"
            baseline.write_text(
                json.dumps(
                    {
                        "finding_count": 0,
                        "findings_sha256": "a" * 64,
                        "scanner_version": "1.5.0",
                        "schema_version": 1,
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                _load_detect_secrets_baseline(baseline)["finding_count"],
                0,
            )
            baseline.write_text("{}", encoding="utf-8")
            with self.assertRaises(AuditError):
                _load_detect_secrets_baseline(baseline)

    @patch("tools.audit_public_release._run")
    def test_detect_secrets_scans_from_candidate_root(self, run):
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps({"results": {}, "plugins_used": []}),
            stderr="",
        )
        with TemporaryDirectory() as directory:
            repository = Path(directory).resolve()
            _run_detect_secrets(
                Path("/scanner/detect-secrets"),
                repository,
                environment={},
                paranoid=False,
            )
        arguments = run.call_args.args[0]
        self.assertEqual(arguments[-1], ".")
        self.assertEqual(run.call_args.kwargs["cwd"], repository)

    @patch("tools.audit_public_release._run")
    def test_paranoid_scan_requires_exact_reviewed_fingerprint(self, run):
        scan = {
            "filters_used": [
                {"path": "detect_secrets.filters.regex.should_exclude_file"}
            ],
            "plugins_used": [],
            "results": {
                "reviewed.py": [
                    {
                        "type": "High Entropy",
                        "hashed_secret": "a" * 40,
                        "line_number": 1,
                    }
                ]
            },
        }
        run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(scan),
            stderr="",
        )
        finding_count, findings_sha256 = _detect_finding_summary(scan)
        baseline = {
            "finding_count": finding_count,
            "findings_sha256": findings_sha256,
        }
        with TemporaryDirectory() as directory:
            repository = Path(directory).resolve()
            result = _run_detect_secrets(
                Path("/scanner/detect-secrets"),
                repository,
                environment={},
                paranoid=True,
                reviewed_baseline=baseline,
            )
            self.assertEqual(result["reviewed_false_positive_count"], 1)

            changed_baseline = {**baseline, "findings_sha256": "b" * 64}
            with self.assertRaises(AuditError):
                _run_detect_secrets(
                    Path("/scanner/detect-secrets"),
                    repository,
                    environment={},
                    paranoid=True,
                    reviewed_baseline=changed_baseline,
                )

    def test_requirements_must_be_exactly_pinned(self):
        with TemporaryDirectory() as directory:
            requirements = Path(directory) / "requirements.txt"
            requirements.write_text("example>=1\n", encoding="utf-8")
            with self.assertRaises(AuditError):
                _read_requirements(requirements)

    def test_nested_requirements_are_resolved(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "base.txt").write_text("Example_Pkg==1.2.3\n", encoding="utf-8")
            (root / "dev.txt").write_text(
                "-r base.txt\nOther==4.5.6\n",
                encoding="utf-8",
            )
            self.assertEqual(
                _read_requirements(root / "dev.txt"),
                {"example-pkg": "1.2.3", "other": "4.5.6"},
            )

    def test_hash_locked_requirements_are_strict(self):
        with TemporaryDirectory() as directory:
            requirements = Path(directory) / "requirements-ci.txt"
            requirements.write_text(
                "Example_Pkg==1.2.3 " "--hash=sha256:" + "a" * 64 + "\n",
                encoding="utf-8",
            )
            packages, hashes = _read_hashed_requirements(requirements)
            self.assertEqual(packages, {"example-pkg": "1.2.3"})
            self.assertEqual(hashes, {"a" * 64})

            requirements.write_text("Example_Pkg==1.2.3\n", encoding="utf-8")
            with self.assertRaises(AuditError):
                _read_hashed_requirements(requirements)

    def test_license_review_is_bound_to_public_package_versions(self):
        requirements = {
            name: reviewed_version for name, reviewed_version in REVIEWED_LICENSES
        }
        result = _license_review(requirements)
        self.assertEqual(result["status"], "compatible")
        self.assertEqual(len(result["packages"]), len(requirements))

        requirements["django"] = "0.0.0"
        with self.assertRaises(AuditError):
            _license_review(requirements)


if __name__ == "__main__":
    unittest.main()
