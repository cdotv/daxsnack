import re
import unittest
from pathlib import Path

from tools.audit_public_release import (
    _read_hashed_requirements,
    _read_requirements,
)

ROOT = Path(__file__).resolve().parents[1]
SCAFFOLD = ROOT / "public_scaffold"
WORKFLOW = (
    SCAFFOLD / "github/workflows/ci.yml"
    if SCAFFOLD.is_dir()
    else ROOT / ".github/workflows/ci.yml"
)
DEPS = SCAFFOLD if SCAFFOLD.is_dir() else ROOT


class PublicCiPolicyTests(unittest.TestCase):
    def test_workflow_uses_only_full_sha_pinned_reviewed_actions(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        actions = re.findall(r"^\s*uses:\s*([^\s#]+)", workflow, re.MULTILINE)
        self.assertEqual(
            actions,
            [
                "actions/checkout@9c091bb21b7c1c1d1991bb908d89e4e9dddfe3e0",
                "actions/setup-python@ece7cb06caefa5fff74198d8649806c4678c61a1",
            ],
        )
        self.assertTrue(
            all(
                re.fullmatch(r"actions/[a-z-]+@[0-9a-f]{40}", action)
                for action in actions
            )
        )

    def test_workflow_is_read_only_and_avoids_privileged_inputs(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read\n", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertNotIn("pull_request_target", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotRegex(workflow, r"permissions:\s*(?:write-all|{})")

    def test_workflow_installs_the_complete_hash_lock(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("--require-hashes", workflow)
        self.assertIn("--only-binary=:all:", workflow)
        self.assertIn("--requirement requirements-ci.txt", workflow)

        development = _read_requirements(DEPS / "requirements-dev.txt")
        locked, hashes = _read_hashed_requirements(DEPS / "requirements-ci.txt")
        indicator, extra = _read_hashed_requirements(DEPS / "requirements-ta.txt")
        self.assertEqual(set(indicator), {"ta"})
        self.assertIn("--no-build-isolation", workflow)
        self.assertIn("--require-hashes --requirement requirements-ta.txt", workflow)
        locked.update(indicator)
        hashes.update(extra)
        self.assertEqual(locked, development)
        self.assertEqual(len(hashes), len(locked))

    def test_workflow_runs_on_the_protected_preflight_branch(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("      - automation/preflight\n", workflow)


if __name__ == "__main__":
    unittest.main()
