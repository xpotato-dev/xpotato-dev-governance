"""A local pass is useful only for the observed candidate. It is not approval."""
from copy import deepcopy
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from devgov.core import Registry, canonical
from devgov.handoff import check_report, pre_push
from devgov.project import initialize_project
from devgov.verification import run_verification


@unittest.skipUnless(os.name in ("nt", "posix"), "supported local verification backend")
class HandoffTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve() / "consumer"
        initialize_project(self.root, "consumer", "Keep a passing example", "Exit successfully",
                           ["{python}", "-c", "print('ok')"])
        def git(*args):
            return subprocess.check_output(["git", "-C", str(self.root), *args], text=True).strip()

        self.git = git
        git("init", "-q")
        git("config", "core.autocrlf", "false")
        git("config", "user.name", "Receipt test")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "commit.gpgsign", "false")
        git("add", ".")
        git("commit", "-qm", "base")
        self.base = git("rev-parse", "HEAD")
        (self.root / "app.txt").write_text("feature")
        git("add", ".")
        git("commit", "-qm", "candidate")
        self.head = git("rev-parse", "HEAD")
        self.merge = git("commit-tree", "HEAD^{tree}", "-p", self.base, "-p", self.head, "-m", "test merge")
        git("checkout", "-q", "--detach", self.merge)
        self.registry = Registry(self.root)
        self.report = run_verification(self.registry, "pr", self.root / ".evidence")
        self.path = Path(self.report["report_path"])
        self.assertEqual(self.report["status"], "pass")

    def check(self):
        return check_report(self.registry, "pr", self.path, self.merge, self.base, self.head)

    def test_cli_matches_both_parents_and_refuses_missing_receipt_even_after_passing_tests(self):
        command = [sys.executable, "-m", "devgov", "--root", str(self.root), "verify", "--stage", "pr",
                   "--revision", self.merge, "--check-report", str(self.path), "--base", self.base, "--head", self.head]
        valid = json.loads(subprocess.check_output(command))
        self.assertEqual(valid["checks"], ["CHK-PROJECT"])
        self.assertFalse(any(valid[k] for k in ("program_completion_authorized", "overall_approval",
                                               "executed", "evidence_authenticated")))
        for index in (-1, -3, command.index(self.merge)):
            invalid = list(command)
            invalid[index] = "a" * 40
            self.assertNotEqual(subprocess.run(invalid, capture_output=True).returncode, 0)
        self.path.unlink()
        self.assertNotEqual(subprocess.run(command, capture_output=True).returncode, 0)
        self.assertFalse(self.path.exists())

    def test_no_fallback_to_green_status_or_another_run(self):
        for alter in [
            lambda r: r.pop("finished_at"), lambda r: r.update(duration_s=True),
            lambda r: r.update(self_approved=True), lambda r: r["checks"][0].update(effective_timeout_s=0),
            lambda r: r["checks"][0].pop("duration_s"),
            lambda r: r.update(stage="local"), lambda r: r.update(snapshot="0" * 64),
            lambda r: r.update(status="failed"), lambda r: r.update(executed=False),
            lambda r: r.update(evidence_authenticated=True), lambda r: r.update(program_completion_authorized=True),
            lambda r: r["source_before"].update(dirty=True), lambda r: r["checks"].clear(),
            lambda r: r["checks"].append(r["checks"][0]), lambda r: r["checks"][0].update(exit_code=1),
            lambda r: r["checks"][0].update(status="not_run"), lambda r: r["checks"][0].update(argv=["true"]),
            lambda r: r["checks"][0].update(declared_argv=["true"]), lambda r: r["checks"][0]["logs"].clear(),
            lambda r: r["checks"][0]["logs"]["stdout"].update(path="../unexpected"),
        ]:
            edited = deepcopy(self.report)
            alter(edited)
            self.path.write_bytes(canonical(edited) + b"\n")
            with self.assertRaises((ValueError, KeyError)):
                self.check()
        self.path.write_bytes(canonical(self.report) + b"\n")
        with patch("devgov.verification._execute", side_effect=AssertionError("must not rerun the project")):
            self.assertEqual(self.check()["status"], "pass")
        log = self.path.parent / "001.stdout.log"
        data = log.read_bytes()
        log.write_bytes(b"x" * len(data))
        with self.assertRaisesRegex(ValueError, "log"):
            self.check()

    def test_symlink_cannot_replace_log(self):
        log = self.path.parent / "001.stdout.log"
        data = log.read_bytes()
        log.unlink()
        alternate = self.path.parent / "elsewhere"
        alternate.write_bytes(data)
        try:
            log.symlink_to(alternate)
        except OSError as exc:
            if os.name == "nt" and getattr(exc, "winerror", None) == 1314:
                self.skipTest("file symlinks not permitted for this user")
            raise
        with self.assertRaises(ValueError):
            self.check()

    def test_relative_external_output_is_checked_but_directory_alias_is_not(self):
        report = run_verification(self.registry, "local", self.root.parent / "outside")
        path = Path(report["report_path"])
        relative = os.path.relpath(path, self.root)
        self.assertEqual(check_report(self.registry, "local", relative, self.merge)["status"], "pass")
        alias = path.parent.parent / "run-alias"
        if os.name == "nt":
            subprocess.run([str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"),
                            "/D", "/C", "mklink", "/J", str(alias), str(path.parent)],
                           check=True, capture_output=True)
        else:
            alias.symlink_to(path.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            check_report(self.registry, "local", alias / path.name, self.merge)

    def test_branch_guard_refuses_unsupported_updates_and_non_head_commits(self):
        report = run_verification(self.registry, "local", self.root / ".evidence")
        zeros = "0" * len(self.merge)
        target = f"refs/heads/feature {zeros}\n"
        update = f"HEAD {self.merge} {target}"
        cases = [
            ("", 0), (update, 0),
            (f"refs/heads/other {self.head} {target}", 1),
            (f"(delete) {zeros} refs/heads/feature {self.merge}\n", 1),
            (update.replace("refs/heads/", "refs/tags/"), 1),
            (update + update, 1), ("x" * 4097 + update, 1),
        ]
        with patch.dict(os.environ, XDG_REPORT=report["report_path"]), \
                patch("devgov.handoff.Registry", return_value=self.registry):
            for push, expected in cases:
                with self.subTest(push=push[:75]), patch("sys.stdin") as incoming, patch("sys.stderr"):
                    incoming.buffer = BytesIO(push.encode())
                    self.assertEqual(pre_push(), expected)

    def test_unflagged_local_difference_is_not_the_committed_tree(self):
        self.git("update-index", "--assume-unchanged", "app.txt")
        (self.root / "app.txt").write_text("local only")
        report = run_verification(self.registry, "local", self.root / ".evidence")
        self.assertEqual(report["status"], "pass")
        self.assertFalse(report["source_before"]["dirty"])
        with self.assertRaisesRegex(ValueError, "committed tree"):
            check_report(self.registry, "local", report["report_path"], self.merge)

    @unittest.skipUnless(os.name == "nt", "Windows checkout handoff")
    def test_fresh_native_clone_respects_project_bytes_without_changing_global_git(self):
        # .gitignore and JSON emitted by init are LF in the origin.
        # Test the actual CLI with a clone-time setting, not a global rewrite.
        for mode, expected in (("true", 2), ("false", 0)):
            with self.subTest(mode=mode):
                target = self.root.parent / ("clone-" + mode)
                subprocess.run(["git", "clone", "--no-local", "--config", "core.autocrlf=" + mode,
                                str(self.root), str(target)], check=True, capture_output=True)
                cli = [sys.executable, "-m", "devgov", "--root", str(target), "verify", "--stage", "local"]
                report = json.loads(subprocess.check_output(cli))
                self.assertEqual(report["status"], "pass")
                readback = subprocess.run([*cli, "--revision", self.merge,
                                           "--check-report", report["report_path"]], capture_output=True)
                self.assertEqual(readback.returncode, expected, readback.stderr)
                if expected:
                    self.assertIn(b"checkout and committed tree differ", readback.stderr)

    def test_changed_worktree_or_same_tree_at_another_revision_cannot_reuse_results(self):
        (self.root / "app.txt").write_text("changed")
        with self.assertRaisesRegex(ValueError, "clean"):
            self.check()
        (self.root / "app.txt").write_text("feature")
        self.git("checkout", "-q", "--detach", self.head)
        with self.assertRaises(ValueError):
            check_report(self.registry, "pr", self.path, self.head)
