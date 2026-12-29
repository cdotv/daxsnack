import unittest
from pathlib import Path
from tools.validate_public_export import ROOT, _load_manifest
from unittest.mock import patch

from tools.public_git_automation import (
    AutomationError,
    EXPECTED_CHECKS,
    GITHUB_ACTIONS_APP_ID,
    MAIN_REF,
    SYNC_GUARD_ENV,
    _latest_checks,
    _git_launcher_content,
    _manifest_targets,
    _parse_push_update,
    _verified_preflight_child,
    PREFLIGHT_REF,
    _public_edit_conflicts,
    post_index_change,
)


class PublicGitAutomationTests(unittest.TestCase):
    def test_manifest_targets_accept_review_metadata_and_remain_exact(self):
        if (ROOT / "public_scaffold").is_dir():
            targets = _manifest_targets()
        else:
            targets = {
                entry["target"]: entry["path"]
                for entry in _load_manifest()["public_file"]
            }
        self.assertIn("backtest_all.py", targets)
        self.assertIn("core/strategies/volume_second_entry.py", targets)
        self.assertEqual(
            targets[".github/workflows/ci.yml"],
            "public_scaffold/github/workflows/ci.yml",
        )

    def test_push_update_accepts_main_fast_forward_shape(self):
        local_oid = "a" * 40
        remote_oid = "b" * 40
        self.assertEqual(
            _parse_push_update(f"{MAIN_REF} {local_oid} {MAIN_REF} {remote_oid}"),
            (local_oid, remote_oid),
        )

    def test_push_update_rejects_other_refs_and_deletion(self):
        with self.assertRaises(AutomationError):
            _parse_push_update(
                f"refs/heads/feature {'a' * 40} refs/heads/feature {'b' * 40}"
            )
        with self.assertRaises(AutomationError):
            _parse_push_update(f"{MAIN_REF} {'0' * 40} {MAIN_REF} {'b' * 40}")

    def test_clean_stale_public_file_can_be_replaced_from_private_source(self):
        self.assertFalse(_public_edit_conflicts(b"new", b"old", b"old", b"old"))

    def test_new_approved_path_can_be_created_by_sync(self):
        self.assertFalse(_public_edit_conflicts(b"new", None, None, None))

    def test_public_only_edits_are_never_overwritten(self):
        self.assertTrue(_public_edit_conflicts(b"private", b"public", b"old", b"old"))
        self.assertTrue(
            _public_edit_conflicts(b"private", b"public", b"public", b"old")
        )

    def test_distinct_index_is_preserved_when_worktree_matches(self):
        self.assertTrue(
            _public_edit_conflicts(b"same", b"same", b"only staged", b"old")
        )

    def test_matching_public_and_private_edit_can_be_staged(self):
        self.assertFalse(_public_edit_conflicts(b"same", b"same", b"old", b"old"))

    @patch("tools.public_git_automation.sync_approved_sources")
    def test_post_index_change_runs_sync_for_normal_index_write(self, sync):
        with patch(
            "tools.public_git_automation._parent_is_git_add_all",
            return_value=True,
        ):
            post_index_change("0", "0")
        sync.assert_called_once_with()

    @patch("tools.public_git_automation.sync_approved_sources")
    def test_post_index_change_skips_non_add_index_refresh(self, sync):
        with patch(
            "tools.public_git_automation._parent_is_git_add_all",
            return_value=False,
        ):
            post_index_change("0", "0")
        sync.assert_not_called()

    @patch("tools.public_git_automation.sync_approved_sources")
    def test_post_index_change_recursion_guard_skips_sync(self, sync):
        with patch.dict("os.environ", {SYNC_GUARD_ENV: "1"}):
            post_index_change("0", "0")
        sync.assert_not_called()

    def test_post_index_change_rejects_invalid_indicators(self):
        with self.assertRaises(AutomationError):
            post_index_change("1", "1")

    def test_git_launcher_is_narrowly_scoped_and_avoids_shell_eval(self):
        with patch("tools.public_git_automation.PUBLIC_ROOT", ROOT):
            launcher = _git_launcher_content()
        self.assertIn('[ "$#" -eq 2 ]', launcher)
        self.assertIn('[ "$1" = "add" ]', launcher)
        self.assertIn('[ "$2" = "-A" ]', launcher)
        self.assertIn('[ "$physical_root" = "$PRIVATE_ROOT" ]', launcher)
        self.assertIn("format-staged", launcher)
        self.assertIn('exec "$REAL_GIT" "$@"', launcher)
        self.assertNotIn("eval", launcher)

    def test_expected_checks_are_bound_to_reviewed_github_apps(self):
        self.assertEqual(
            EXPECTED_CHECKS,
            {
                ("Public checks", GITHUB_ACTIONS_APP_ID),
                ("Analyze (actions)", GITHUB_ACTIONS_APP_ID),
                ("Analyze (javascript-typescript)", GITHUB_ACTIONS_APP_ID),
                ("Analyze (python)", GITHUB_ACTIONS_APP_ID),
            },
        )

    def test_nested_preflight_is_bound_to_verified_tip(self):
        from tools import public_git_automation as automation

        oid, old = "a" * 40, "b" * 40
        line = f"{oid} {oid} {PREFLIGHT_REF} {old}"
        with (
            patch.object(automation, "_git", return_value=oid),
            patch.object(automation, "_ensure_clean_worktree"),
            patch.object(automation, "_run") as run,
            patch.object(Path, "read_text", return_value="23 (git) R 42 100"),
            patch.object(
                Path,
                "read_bytes",
                return_value=b"python\0"
                + str(Path(automation.__file__).resolve()).encode()
                + b"\0pre-push\0",
            ),
        ):
            _verified_preflight_child(line, f"42 {oid} {old}")
            run.assert_called_once_with(["git", "verify-commit", oid])
            for marker in [f"99 {oid} {old}", f"42 {old} {oid}", "bad"]:
                with self.assertRaises(AutomationError):
                    _verified_preflight_child(line, marker)

    def test_latest_checks_ignores_unreviewed_apps_and_uses_newest_run(self):
        document = {
            "check_runs": [
                {
                    "id": 1,
                    "name": "Public checks",
                    "app": {"id": GITHUB_ACTIONS_APP_ID},
                    "status": "completed",
                    "conclusion": "failure",
                },
                {
                    "id": 2,
                    "name": "Public checks",
                    "app": {"id": GITHUB_ACTIONS_APP_ID},
                    "status": "completed",
                    "conclusion": "success",
                },
                {
                    "id": 3,
                    "name": "Public checks",
                    "app": {"id": 999},
                    "status": "completed",
                    "conclusion": "success",
                },
            ]
        }
        checks = _latest_checks(document)
        self.assertEqual(
            checks[("Public checks", GITHUB_ACTIONS_APP_ID)]["id"],
            2,
        )


if __name__ == "__main__":
    unittest.main()
