"""Exercise only process trees launched as private test fixtures."""
import ctypes
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

L = 1024 * 1024


@unittest.skipUnless(os.name == "nt", "Windows local executor")
class WindowsExecutor(unittest.TestCase):
    def setUp(self):
        from devgov.winexec import execute
        self.execute = execute
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "PATH", "USERPROFILE")}
        self.env["PYTHONUTF8"] = "1"
        self.i = 0

    def check(self, argv, timeout=10):
        self.i += 1
        d = self.root / f"r{self.i}"
        d.mkdir()
        self.out, self.err = d / "out", d / "err"
        return self.execute(argv, self.root, self.out, self.err, timeout, env=self.env, log_limit=L)

    def test_success_argv_cwd_stdin_and_environment(self):
        args = ["", "with space", 'with"quote', "last\\", "\u65e5\u672c\u8a9e", "x&y|z"]
        c = "import sys,os,json;print(json.dumps([sys.argv[1:],os.getcwd(),sys.stdin.read(),os.environ['PYTHONUTF8']]))"
        r = self.check([sys.executable, "-c", c, *args])
        self.assertEqual((r["status"], r["reason"], r["exit_code"]), ("pass", None, 0))
        self.assertEqual(json.loads(self.out.read_bytes()), [args, str(self.root), "", "1"])

    def test_nonzero_and_start_failure(self):
        r = self.check([sys.executable, "-c", "import sys;sys.exit(7)"])
        self.assertEqual((r["status"], r["reason"], r["exit_code"]), ("failed", "nonzero_exit", 7))
        for name in ("nonexistent_xdg_test_executable", "test_fixture.cmd"):
            self.assertEqual(self.check([name])["reason"], "start_failed")

    def test_output_boundaries(self):
        for a, b, status in ((L, L, "pass"), (L + 1, 0, "error"), (0, L + 1, "error")):
            c = ("import sys,threading; f=lambda s,n:(s.buffer.write(b'x'*n),s.flush());"
                 f"t=threading.Thread(target=f,args=(sys.stderr,{b}));t.start();"
                 f"f(sys.stdout,{a});t.join()")
            r = self.check([sys.executable, "-c", c])
            self.assertEqual(r["status"], status, r)
            self.assertEqual((self.out.stat().st_size, self.err.stat().st_size), (min(a,L),min(b,L)))
            if status == "error":
                self.assertEqual(r["reason"], "output_limit")

    def test_timeout_tree_and_lingering_do_not_run_on(self):
        for mode, reason in (("timeout","timeout"),("parent_exit","lingering_processes")):
            marker = self.root / (mode+".unexpected")
            ready = self.root / (mode+".ready")
            worker = ("import pathlib,time;pathlib.Path("+repr(str(ready))+").touch();"
                      "time.sleep(1.8);pathlib.Path("+repr(str(marker))+").touch()")
            first = ("import subprocess,sys,time,pathlib;"
                     "p=subprocess.Popen([sys.executable,'-c',"+repr(worker)+"],"
                     "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
                     "\nwhile not pathlib.Path("+repr(str(ready))+").exists(): time.sleep(.01)\n"
                     + ("time.sleep(10)" if mode == "timeout" else ""))
            r = self.check([sys.executable, "-c", first], 1.0 if mode == "timeout" else 5)
            self.assertTrue(ready.is_file())
            self.assertEqual(r["reason"], reason, r)
            time.sleep(2)
            self.assertFalse(marker.exists())

    def test_supervisor_loss_leaves_no_tree_and_other_work_untouched(self):
        # The only processes we stop are our own private fixture processes.
        marker = self.root / "unexpected"
        ready = self.root / "ready"
        done = self.root / "independent"
        grand = ("import pathlib,time; pathlib.Path("+repr(str(ready))+").touch();"
                 "time.sleep(2); pathlib.Path("+repr(str(marker))+").touch()")
        child = ("import sys,subprocess,time;subprocess.Popen([sys.executable,'-c',"
                 +repr(grand)+"]);time.sleep(8)")
        run = ("import sys,os;from pathlib import Path as P;from devgov.winexec import execute;"
               "p=P(sys.argv[1]);execute([sys.executable,'-c',sys.argv[2]],p,p/'out',p/'err',10,"
               "env=os.environ.copy(),log_limit=1048576)")
        sibling = subprocess.Popen([sys.executable, "-c", "import pathlib,time;time.sleep(1.3);"
                                   "pathlib.Path("+repr(str(done))+").touch()"], env=self.env)
        with sibling, subprocess.Popen([sys.executable,"-c",run,str(self.root),child], env=self.env) as supervisor:
            try:
                until = time.monotonic() + 10
                while not ready.exists() and time.monotonic() < until and supervisor.poll() is None:
                    time.sleep(.02)
                self.assertTrue(ready.exists(), supervisor.poll())
            finally:
                if supervisor.poll() is None:
                    supervisor.terminate()
                supervisor.wait(5)
            sibling.wait(5)
            time.sleep(2.2)
        self.assertTrue(done.exists())
        self.assertFalse(marker.exists())

    def test_repeated_runs_do_not_accumulate_handles(self):
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        from ctypes import wintypes as w
        k.GetCurrentProcess.restype = w.HANDLE
        k.GetProcessHandleCount.argtypes = [w.HANDLE,ctypes.POINTER(w.DWORD)]
        def count():
            n=w.DWORD()
            self.assertTrue(k.GetProcessHandleCount(k.GetCurrentProcess(),ctypes.byref(n)))
            return n.value
        self.check([sys.executable,"-c","pass"])
        before=count()
        for _ in range(10):
            self.assertEqual(self.check([sys.executable,"-c","pass"])["status"],"pass")
            self.assertEqual(self.check(["not_a_windows_executable"])["reason"],"start_failed")
        self.assertLessEqual(count(),before+2)


    def test_junction_in_source_is_explicitly_unsupported(self):
        from devgov.verification import source_snapshot
        repo = self.root / "repo with spaces"
        repo.mkdir()
        def git(*args):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        git("init", "-q")
        nested = repo / "nested"
        nested.mkdir()
        (nested / "probe.txt").write_bytes(b"fixture\n")
        git("add", ".")
        git("-c","user.name=Smoke","-c","user.email=smoke@example.invalid",
            "-c","commit.gpgsign=false","commit","-qm","fixture")
        moved = self.root / "sibling"
        nested.rename(moved)
        cmd = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
        result = subprocess.run([str(cmd), "/D", "/C", "mklink", "/J", str(nested), str(moved)],
                                cwd=repo,capture_output=True)
        if result.returncode:
            self.skipTest("this test environment cannot create a fixture junction")
        self.addCleanup(os.rmdir, nested)
        with self.assertRaisesRegex(ValueError, "reparse-point"):
            source_snapshot(repo)
