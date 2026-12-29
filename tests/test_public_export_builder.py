import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from tools.build_public_export import (
    ExportError,
    _validate_export_tree,
    _write_reviewed_files,
)
from tools.validate_public_export import ROOT, _load_manifest


class PublicExportBuilderTests(unittest.TestCase):
    def test_reviewed_snapshot_contains_no_git_metadata(self):
        entries = [{"path": "manage.py", "target": "manage.py"}]
        with tempfile.TemporaryDirectory() as name:
            tree = Path(name)
            _write_reviewed_files(tree, entries)
            _validate_export_tree(tree, entries)
            self.assertEqual([x.name for x in tree.iterdir()], ["manage.py"])
            with self.assertRaises(FileExistsError):
                _write_reviewed_files(tree, entries)
            (tree / ".git").mkdir()
            with self.assertRaises(ExportError):
                _validate_export_tree(tree, entries)

    def test_templates_render_with_attribution(self):
        from tools.public_metadata import materialize_public_content

        for e in _load_manifest()["public_file"]:
            if e["target"] not in {"README.md", "NOTICE"}:
                continue
            if (ROOT / "public_scaffold").is_dir():
                b = materialize_public_content(e, (ROOT / e["path"]).read_bytes())
            else:
                b = (ROOT / e["target"]).read_bytes()
            self.assertNotIn(b"{{", b)
            self.assertIn(b"daxsnack", b.lower())
            if e["target"] == "NOTICE":
                self.assertIn(b"Copyright 2026", b)
