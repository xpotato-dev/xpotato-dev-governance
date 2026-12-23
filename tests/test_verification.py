import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from devgov.verification import LOG_LIMIT_BYTES, run_verification, source_snapshot
from devgov.core import Registry


class FixtureRegistry:
    def __init__(self, root, checks, budget_s=10):
        self.root = root
        self.snapshot = "fixture-policy-snapshot"
        self.value = {"snapshot": self.snapshot, "stage": "local", "budget_s": budget_s, "checks": checks}

    def plan(self, stage):
        if stage != "local":
            raise ValueError("unknown stage")
        return copy.deepcopy(self.value)


def check(identifier, script, timeout_s=2):
    return {"id": identifier, "argv": ["{python}", "-c", script], "timeout_s": timeout_s,
            "layer": "unit", "covers": ["CON-fixture"]}


@unittest.skipUnless(os.name in ("nt", "posix"), "supported local executor")
class VerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "repo"
        self.output = Path(self.temp.name) / "evidence"
        self.root.mkdir()
        (self.root / "source.txt").write_text("original\n")
        (self.root / ".gitignore").write_text(".evidence/\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "fixture")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args], stderr=subprocess.PIPE)

    def run_checks(self, checks, *, budget_s=10, output=None):
        return run_verification(FixtureRegistry(self.root, checks, budget_s), "local", output or self.output)

    def test_same_size_same_second_edit_cannot_pass_using_stale_bytecode(self):
        module = self.root / "calculator.py"
        stamp = 1700000000
        (self.root / ".gitignore").write_text(".evidence/\n__pycache__/\n")
        module.write_text("value = 2 + 3\n")
        os.utime(module, (stamp, stamp))
        subprocess.run([sys.executable, "-I", "-c",
                        "import py_compile as p; p.compile('calculator.py', doraise=True, "
                        "invalidation_mode=p.PycInvalidationMode.TIMESTAMP)"], cwd=self.root, check=True)
        cache = next((self.root / "__pycache__").glob("calculator.*.pyc"))
        original = cache.read_bytes()
        module.write_text("value = 2 - 3\n")
        os.utime(module, (stamp, stamp))
        probe = ("import os,sys; sys.path.insert(0, os.getcwd()); import calculator; "
                 "print(calculator.value); sys.exit(0 if calculator.value == 5 else 7)")
        cases = []
        for label, flags in (("ordinary", []), ("isolated", ["-I", "-S"]), ("ignore-env", ["-E", "-B"])):
            item = check(label, probe)
            item["argv"][1:1] = flags
            cases.append(item)
        cases.append(check("child", f"import subprocess,sys; sys.exit(subprocess.call([sys.executable, '-c', {probe!r}]))"))
        result = self.run_checks(cases)
        self.assertTrue(result["source_unchanged"])
        self.assertEqual(result["status"], "failed")
        self.assertEqual([item["exit_code"] for item in result["checks"]], [7] * len(cases))
        for item, declared in zip(result["checks"], cases):
            self.assertEqual(item["declared_argv"], declared["argv"])
            self.assertEqual(item["argv"][1], "-X")
            self.assertTrue(item["argv"][2].startswith("pycache_prefix="))
        self.assertEqual(cache.read_bytes(), original)

    def test_each_check_has_a_private_temporary_python_cache(self):
        script = "import sys; print(sys.pycache_prefix)"
        before = os.environ.get("PYTHONPYCACHEPREFIX")
        result = self.run_checks([check("one", script), check("two", script)])
        self.assertEqual(result["status"], "pass")
        paths = [(Path(result["output_dir"]) / f"{i:03}.stdout.log").read_text().strip() for i in (1, 2)]
        self.assertNotEqual(paths[0], paths[1])
        for path in paths:
            self.assertTrue(Path(path).is_absolute())
            self.assertFalse(Path(path).exists())
        self.assertEqual(os.environ.get("PYTHONPYCACHEPREFIX"), before)

    def test_success_persists_actual_logs_bound_receipt_and_unique_runs(self):
        result = self.run_checks([check("one", "import sys; print('out'); print('err',file=sys.stderr)")])
        self.assertEqual(result["status"], "pass")
        self.assertTrue(result["source_unchanged"])
        self.assertEqual(result["source_before"]["revision"], self.git("rev-parse", "HEAD").decode().strip())
        self.assertEqual(json.loads(Path(result["report_path"]).read_text()), result)
        self.assertEqual((Path(result["output_dir"]) / result["checks"][0]["logs"]["stdout"]["path"]).read_text(), "out\n")
        self.assertFalse(result["overall_approval"])
        self.assertFalse(result["evidence_authenticated"])
        second = self.run_checks([check("one", "pass")])
        self.assertNotEqual(result["output_dir"], second["output_dir"])
        self.assertTrue(Path(result["report_path"]).exists())

    def test_nonzero_exit_is_failure_and_other_checks_continue(self):
        result = self.run_checks([check("one", "raise SystemExit(7)"), check("two", "print('second')")])
        self.assertEqual(result["status"], "failed")
        self.assertEqual([r["status"] for r in result["checks"]], ["failed", "pass"])
        self.assertEqual(result["checks"][0]["exit_code"], 7)

    def test_missing_executable_has_explicit_nonpass_receipt(self):
        bad = check("missing", "pass")
        bad["argv"] = [str(self.root / "not-an-executable")]
        result = self.run_checks([bad, check("two", "pass")])
        self.assertEqual(result["checks"][0]["status"], "error")
        self.assertEqual(result["checks"][0]["reason"], "start_failed")
        self.assertIsNone(result["checks"][0]["exit_code"])
        self.assertEqual(result["checks"][1]["status"], "pass")
        self.assertEqual(result["status"], "failed")

    def test_timeout_kills_descendants_and_is_not_success(self):
        child = "import time; from pathlib import Path; time.sleep(.4); Path('leaked.txt').write_text('leak')"
        script = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(10)"
        started = time.monotonic()
        result = self.run_checks([check("slow", script, .1)])
        self.assertEqual(result["checks"][0]["status"], "timeout")
        self.assertLess(time.monotonic() - started, 2)
        time.sleep(.45)
        self.assertFalse((self.root / "leaked.txt").exists())

    def test_successful_wrapper_with_live_child_is_not_success(self):
        script = ("import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(10)'],"
                  "stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)")
        result = self.run_checks([check("wrapper", script)])
        self.assertEqual(result["checks"][0]["exit_code"], 0)
        self.assertEqual(result["checks"][0]["reason"], "lingering_processes")
        self.assertEqual(result["status"], "failed")

    def test_stage_budget_exhaustion_records_unrun_checks(self):
        result = self.run_checks([check("slow", "import time; time.sleep(10)"), check("later", "pass")], budget_s=.08)
        self.assertEqual(result["checks"][0]["status"], "timeout")
        self.assertEqual(result["checks"][1]["status"], "not_run")
        self.assertEqual(result["checks"][1]["reason"], "stage_budget_exhausted")
        self.assertEqual(result["status"], "failed")

    def test_large_output_is_bounded_and_cannot_silently_pass(self):
        result = self.run_checks([check("loud", "import os; os.write(1,b'x'*(2*1024*1024))")])
        receipt = result["checks"][0]
        self.assertEqual(receipt["reason"], "output_limit")
        self.assertLessEqual(receipt["logs"]["stdout"]["captured_bytes"], LOG_LIMIT_BYTES)
        self.assertLessEqual((Path(result["output_dir"]) / receipt["logs"]["stdout"]["path"]).stat().st_size, LOG_LIMIT_BYTES)
        self.assertEqual(result["status"], "failed")

    def test_shell_metacharacters_are_literal_arguments(self):
        value = check("literal", "import sys; print(sys.argv[1])")
        value["argv"].append("$(touch should-not-exist) ; exit 5")
        result = self.run_checks([value])
        self.assertEqual(result["status"], "pass")
        self.assertFalse((self.root / "should-not-exist").exists())

    def test_dirty_worktree_is_bound_without_claiming_clean_commit(self):
        clean = source_snapshot(self.root)
        (self.root / "source.txt").write_text("edited\n")
        (self.root / "untracked.txt").write_text("new file\n")
        result = self.run_checks([check("one", "pass")])
        self.assertEqual(result["status"], "pass")
        self.assertTrue(result["source_before"]["dirty"])
        self.assertNotEqual(clean["source_sha256"], result["source_before"]["source_sha256"])
        self.assertEqual(clean["revision"], result["source_before"]["revision"])

    def test_deleted_tracked_file_changes_fingerprint(self):
        before = source_snapshot(self.root)
        (self.root / "source.txt").unlink()
        after = source_snapshot(self.root)
        self.assertNotEqual(before["source_sha256"], after["source_sha256"])
        self.assertEqual(before["file_count"], after["file_count"])

    def test_source_mutation_invalidates_otherwise_passing_checks(self):
        result = self.run_checks([check("edit", "from pathlib import Path; Path('source.txt').write_text('changed')")])
        self.assertEqual(result["checks"][0]["status"], "pass")
        self.assertFalse(result["source_unchanged"])
        self.assertEqual(result["status"], "failed")

    def test_source_change_stays_failed_when_later_check_restores_it(self):
        result = self.run_checks([
            check("replace", "from pathlib import Path; Path('source.txt').write_text('replacement\\n')"),
            check("restore", "from pathlib import Path; Path('source.txt').write_text('original\\n')"),
        ])
        self.assertEqual([c["status"] for c in result["checks"]], ["pass", "pass"])
        self.assertEqual(result["source_before"]["source_sha256"], result["source_after"]["source_sha256"])
        self.assertFalse(result["checks"][0]["source_unchanged"])
        self.assertTrue(result["checks"][1]["source_unchanged"])
        self.assertFalse(result["source_unchanged"])
        self.assertEqual(result["status"], "failed")

    def test_stale_registry_policy_is_rejected_before_execution(self):
        shutil.copytree(Path(__file__).resolve().parents[1] / "governance", self.root / "governance")
        registry = Registry(self.root)
        path = self.root / "governance" / "project.json"
        project = json.loads(path.read_text())
        project["budgets"]["max_reconcile_candidates"] += 1
        path.write_text(json.dumps(project))
        with self.assertRaisesRegex(ValueError, "stale registry"):
            run_verification(registry, "local", self.output)
        self.assertFalse(self.output.exists())

    def test_mutated_in_memory_plan_is_rejected_before_execution(self):
        shutil.copytree(Path(__file__).resolve().parents[1] / "governance", self.root / "governance")
        registry = Registry(self.root)
        registry.project["checks"]["CHK-001"]["argv"] = ["{python}", "-c", "print('replacement')"]
        with self.assertRaisesRegex(ValueError, "stale registry"):
            run_verification(registry, "local", self.output)
        self.assertFalse(self.output.exists())

    def test_revision_change_invalidates_receipt_even_with_identical_source(self):
        script = ("import subprocess; subprocess.run(['git','-c','user.name=Fixture','-c',"
                  "'user.email=fixture@example.invalid','commit','--allow-empty','-qm','new revision'],check=True)")
        result = self.run_checks([check("move-head", script)])
        self.assertEqual(result["checks"][0]["status"], "pass")
        self.assertEqual(result["source_before"]["source_sha256"], result["source_after"]["source_sha256"])
        self.assertNotEqual(result["source_before"]["revision"], result["source_after"]["revision"])
        self.assertFalse(result["source_unchanged"])
        self.assertEqual(result["status"], "failed")

    def test_ignored_output_directory_does_not_change_source(self):
        result = self.run_checks([check("one", "pass")], output=self.root / ".evidence" / "checks")
        self.assertEqual(result["status"], "pass")
        self.assertTrue(result["source_unchanged"])

    def test_unignored_output_is_rejected_before_commands_run(self):
        with self.assertRaisesRegex(ValueError, "Git-ignored"):
            self.run_checks([check("one", "from pathlib import Path; Path('ran').touch()")], output=self.root / "artifacts")
        self.assertFalse((self.root / "ran").exists())

    def test_tracked_output_is_rejected_even_if_ignore_rule_matches(self):
        path = self.root / ".evidence"
        path.mkdir()
        (path / "tracked.txt").write_text("source")
        self.git("add", "-f", ".evidence/tracked.txt")
        with self.assertRaisesRegex(ValueError, "tracked files"):
            self.run_checks([check("one", "pass")], output=path)

    def test_git_metadata_is_not_an_evidence_location(self):
        with self.assertRaisesRegex(ValueError, "Git metadata"):
            self.run_checks([check("one", "pass")], output=self.root / ".git" / "evidence")

    def test_unknown_stage_is_rejected_before_running(self):
        with self.assertRaisesRegex(ValueError, "unknown stage"):
            run_verification(FixtureRegistry(self.root, [check("one", "pass")]), "bad", self.output)


if __name__ == "__main__":
    unittest.main()
