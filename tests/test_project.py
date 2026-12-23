import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from devgov.core import Registry
from devgov.project import initialize_project


ROOT = Path(__file__).resolve().parents[1]


class ProjectTests(unittest.TestCase):
    def test_new_ignore_is_lf_and_existing_bytes_are_preserved(self):
        for original in (b"", b"old\r\n# comment\nlast", b"old\n.evidence/\n"):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                ignore = root / ".gitignore"
                if original:
                    ignore.write_bytes(original)
                initialize_project(root, "example", "Add numbers", "2+3=5", ["{python}", "-V"])
                value = ignore.read_bytes()
                self.assertTrue(value.startswith(original))
                self.assertEqual(value.splitlines().count(b".evidence/"), 1)
                if not original:
                    self.assertEqual(value, b".evidence/\n__pycache__/\n*.py[cod]\n")

    def test_initialization_preserves_explicit_scope_without_inheriting_delegation(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            result = initialize_project(root, "sample", "Export a valid CSV", "Export and re-import real UTF-8 rows", ["python3", "-m", "unittest"])
            registry = Registry(root)
            self.assertEqual(result["snapshot"], registry.snapshot)
            self.assertEqual(registry.continuity["obligations"][0]["criteria"][0]["statement"], "Export and re-import real UTF-8 rows")
            self.assertNotIn("ADR-003", registry.records)
            self.assertNotIn("ADR-004", registry.records)
            self.assertEqual(registry.framework["model_catalog"]["models"], [])
            self.assertEqual(registry.framework["model_catalog"]["sources"], {})
            self.assertEqual(registry.framework["model_catalog"]["resident_products"]["examples"], [])
            self.assertEqual(registry.model_candidates("worker", "T1")["candidate_ids"], [])
            self.assertEqual(registry.project["components"]["node_core"], [])
            self.assertNotIn("devgov/*", registry.project["protected_paths"])
            self.assertNotIn("packages/xdg-core/*", registry.project["protected_paths"])
            context = registry.context(["src/main.py"], [])
            self.assertIn("application", context["components"])
            self.assertEqual(context["checks"], ["CHK-PROJECT"])
            self.assertEqual(registry.project["checks"]["CHK-PROJECT"]["argv"], ["python3", "-m", "unittest"])
            with self.assertRaisesRegex(ValueError, "already exists"):
                initialize_project(root, "other", "new", "new", ["true"])
            self.assertEqual(Registry(root).snapshot, registry.snapshot)
            self.assertIn(".evidence/", (root / ".gitignore").read_text())

    def test_new_local_decision_is_not_inherited_without_export_intent(self):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            package = base / "package"
            templates = package / "templates" / "governance"
            shutil.copytree(ROOT / "governance", templates)
            local = {"id": "ADR-LOCAL", "kind": "decision", "status": "active",
                     "scope": ["*"], "depends_on": [],
                     "data": {"authorization": "Only the original project may publish"}}
            (templates / "records" / "ADR-LOCAL.json").write_text(json.dumps(local))
            with patch("devgov.project.resources.files", return_value=package):
                initialize_project(base / "consumer", "consumer", "Compute totals", "Totals match", ["true"])
            registry = Registry(base / "consumer")
            self.assertNotIn("ADR-LOCAL", registry.records)
            self.assertIn("CON-007", registry.records)
            self.assertEqual(registry.project["id"], "consumer")

    def test_missing_exported_dependency_does_not_leave_partial_governance(self):
        with tempfile.TemporaryDirectory() as path:
            base = Path(path)
            package = base / "package"
            templates = package / "templates" / "governance"
            shutil.copytree(ROOT / "governance", templates)
            row_path = templates / "records" / "POL-001.json"
            row = json.loads(row_path.read_text())
            row["bootstrap"] = False
            row_path.write_text(json.dumps(row))
            with patch("devgov.project.resources.files", return_value=package):
                with self.assertRaisesRegex(ValueError, "unknown dependency"):
                    initialize_project(base / "consumer", "consumer", "Compute totals", "Totals match", ["true"])
            self.assertFalse((base / "consumer" / "governance").exists())

    def test_actual_cli_initializes_new_root_without_existing_registry(self):
        with tempfile.TemporaryDirectory() as path:
            result = subprocess.run([sys.executable, "-m", "devgov", "--root", path, "init",
                "--project-id", "sample", "--goal", "Working exporter", "--criterion", "Real round trip",
                "--check-argv", json.dumps([sys.executable, "-c", "print('verified fixture')"])],
                cwd=ROOT, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "initialized")
            self.assertTrue((Path(path)/"governance/continuity.json").is_file())
