import unittest

from tools.validate_public_export import (
    REQUIRED_POLICY,
    ROOT,
    _validate_content,
    _load_manifest,
    _scan_text,
    _validate_source_path,
    _validate_target_path,
    validate_boundary,
)


class PublicExportBoundaryTests(unittest.TestCase):
    def test_current_boundary_is_valid(self):
        if (ROOT / "public_scaffold").is_dir():
            self.assertEqual(validate_boundary(), [])
        else:
            for entry in _load_manifest()["public_file"]:
                path = entry["target"]
                self.assertEqual(
                    _validate_content(path, (ROOT / path).read_bytes(), entry), []
                )

    def test_manifest_approves_exact_paths_with_mandatory_rescans(self):
        manifest = _load_manifest()
        self.assertEqual(manifest["schema_version"], 6)
        self.assertEqual(manifest["policy"]["approved_path_updates"], "rescan")
        self.assertEqual(
            set(manifest["policy"]) & set(REQUIRED_POLICY),
            set(REQUIRED_POLICY),
        )
        self.assertTrue(
            all(
                set(entry)
                in (
                    {"path", "target"},
                    {"path", "target", "sha256"},
                    {"path", "target", "template"},
                )
                for entry in manifest["public_file"]
            )
        )

    def test_scanner_allows_production_strategy_markers(self):
        findings = _scan_text("candidate.py", "Volume Second Entry instrument gate")
        self.assertEqual(findings, [])

    def test_scanner_allows_generic_strategy_documentation(self):
        findings = _scan_text(
            "README.md", "Develop and backtest your own strategy before use."
        )
        self.assertEqual(findings, [])

    def test_scanner_rejects_credentials(self):
        findings = _scan_text(
            "candidate.py",
            "client_" + 'secret = "' + ("x" * 32) + '"',
        )
        self.assertTrue(findings)

    def test_scanner_rejects_private_contact_details(self):
        findings = _scan_text("candidate.py", "contact: person@" + "private.invalid")
        self.assertTrue(findings)

    def test_project_identity_is_public(self):
        self.assertFalse(_scan_text("candidate.txt", "Daxsnack"))

    def test_structured_credentials_and_unquoted_secrets_fail(self):
        for key in [
            "password",
            "accountId",
            "api_key",
            "dealId",
            "token",
            "CST",
            "cookie",
        ]:
            self.assertTrue(
                _validate_content("sample.json", ('{"' + key + '":"x"}').encode(), {})
            )
        self.assertTrue(_scan_text("file.txt", "CAPITAL_" + "PASSWORD=" + "x" * 30))

    def test_pin_mismatch_and_unreviewed_binary_fail(self):
        self.assertTrue(_validate_content("a.png", b"blob", {"sha256": "0" * 64}))
        self.assertTrue(_validate_content("a.py", b"\0", {}))

    def test_only_reviewed_hidden_targets_are_allowed(self):
        _, ci_errors = _validate_target_path(".github/workflows/ci.yml")
        _, other_errors = _validate_target_path(".github/workflows/release.yml")
        self.assertEqual(ci_errors, [])
        self.assertTrue(other_errors)

    def test_research_is_eligible(self):
        for source in (
            "backtest_all.py",
            "core/strategies/example.py",
            "data/example.json",
        ):
            with self.subTest(source=source):
                _, errors = _validate_source_path(source)
                self.assertEqual(errors, [])

    def test_sensitive_source_areas_remain_unapprovable(self):
        for path in [
            ".env",
            ".git/config",
            "data/account_history.json",
            "data/open_trades.json",
            "data/candles/a.csv",
            "data/.capital_token.json",
            "ops/personal.pem",
            "../test.py",
            "runtime.log",
        ]:
            self.assertTrue(_validate_source_path(path)[1], path)


if __name__ == "__main__":
    unittest.main()
