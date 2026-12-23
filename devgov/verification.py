"""Bounded local check execution and receipts; no sandbox or approval authority.

Only declared argv are executed. Callers must trust their selected project and
checks: this adapter runs code with the current user's permissions. Receipts bind
the observed Git worktree, not ignored dependencies or an attested environment.
"""
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import platform
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time

from .core import Registry, canonical, require


LOG_LIMIT_BYTES = 1024 * 1024
SOURCE_SCOPE = "git-tracked-and-nonignored-untracked-v1"


def _git(root, *args):
    try:
        return subprocess.check_output(
            ["git", "-C", str(root), *args], stderr=subprocess.PIPE, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("verification requires an accessible Git worktree") from exc


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def source_snapshot(root):
    """Hash observed source bytes, names, file kinds and executable modes.

    Tracked deletions are represented explicitly. Symlinks bind their link text,
    not external targets; submodules and special files require a future adapter.
    """
    root = Path(root).resolve()
    require(Path(os.fsdecode(_git(root, "rev-parse", "--show-toplevel").strip())).resolve() == root,
            "verification root must be the Git worktree root")
    revision = _git(root, "rev-parse", "HEAD").decode("ascii").strip()
    paths = sorted(set(_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")) - {b""})
    digest = hashlib.sha256()
    checked_parents = set()
    for raw_path in paths:
        path = root / os.fsdecode(raw_path)
        if os.name == "nt":
            # Refuse entries whose semantics this first native adapter cannot
            # bind to a Git tree; never follow a junction to hash its target.
            for ancestor in reversed(path.relative_to(root).parents):
                parent = root / ancestor
                if parent in checked_parents:
                    continue
                try:
                    parent_info = parent.lstat()
                except FileNotFoundError:
                    continue
                else:
                    require(not parent_info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                            "Windows reparse-point source directories are not supported")
                checked_parents.add(parent)
        try:
            info = path.lstat()
            if os.name == "nt":
                require(not info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                        "Windows reparse-point source files are not supported")
        except FileNotFoundError:
            entry = ["missing", raw_path.hex()]
        else:
            if stat.S_ISLNK(info.st_mode):
                entry = ["symlink", raw_path.hex(), os.fsencode(os.readlink(path)).hex()]
            elif stat.S_ISREG(info.st_mode):
                entry = ["file", raw_path.hex(), bool(info.st_mode & 0o111), _sha256(path)]
            else:
                raise ValueError("submodules and special source files are not supported: " + os.fsdecode(raw_path))
        digest.update(canonical(entry) + b"\n")
    dirty = bool(_git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
    return {"revision": revision, "source_sha256": digest.hexdigest(),
            "source_scope": SOURCE_SCOPE, "file_count": len(paths), "dirty": dirty}


def _output_base(root, output_dir):
    output = Path(output_dir).expanduser().resolve()
    if output.is_relative_to(root):
        relative = output.relative_to(root)
        require(relative.parts and relative.parts[0] != ".git", "evidence directory must not be Git metadata or repository root")
        probe = (relative / ".xdg-output-probe").as_posix()
        ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", "--no-index", "--", probe],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=10)
        require(ignored.returncode == 0, "evidence directory inside the repository must be Git-ignored")
        tracked = _git(root, "ls-files", "-z", "--", relative.as_posix())
        require(not tracked, "evidence directory must not contain tracked files")
    output.mkdir(parents=True, exist_ok=True)
    return output


def _kill_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
        return True
    except ProcessLookupError:
        return False


def _execute(argv, root, stdout_path, stderr_path, timeout_s, *, on_start=None, env=None):
    started = time.monotonic()
    reason = None
    observed = {"stdout": 0, "stderr": 0}
    captured = {"stdout": 0, "stderr": 0}
    process = None
    with stdout_path.open("xb") as stdout, stderr_path.open("xb") as stderr:
        streams = {"stdout": stdout, "stderr": stderr}
        try:
            process = subprocess.Popen(argv, cwd=root, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       shell=False, start_new_session=True, env=env)
        except OSError as exc:
            return {"status": "error", "reason": "start_failed", "error": str(exc),
                    "exit_code": None, "duration_s": time.monotonic() - started,
                    "observed_bytes": observed, "captured_bytes": captured}
        deadline = started + timeout_s
        cleanup_deadline = None
        try:
            if on_start is not None:
                on_start(process.pid)
            with selectors.DefaultSelector() as selector:
                for name, pipe in (("stdout", process.stdout), ("stderr", process.stderr)):
                    os.set_blocking(pipe.fileno(), False)
                    selector.register(pipe, selectors.EVENT_READ, name)
                while selector.get_map() or process.poll() is None:
                    now = time.monotonic()
                    if reason is None and now >= deadline:
                        reason = "timeout"
                        _kill_group(process)
                        cleanup_deadline = now + 1
                    if cleanup_deadline is not None and now >= cleanup_deadline:
                        break
                    for key, _ in selector.select(0.02):
                        chunk = os.read(key.fileobj.fileno(), 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        name = key.data
                        observed[name] += len(chunk)
                        room = max(0, LOG_LIMIT_BYTES - captured[name])
                        streams[name].write(chunk[:room])
                        captured[name] += min(room, len(chunk))
                        if observed[name] > LOG_LIMIT_BYTES and reason is None:
                            reason = "output_limit"
                            _kill_group(process)
                            cleanup_deadline = time.monotonic() + 1
                process.wait(timeout=1)
                # A wrapper must not leave background children alive after exit.
                if _kill_group(process) and reason is None:
                    reason = "lingering_processes"
        except BaseException:
            _kill_group(process)
            process.wait(timeout=1)
            raise
        finally:
            process.stdout.close()
            process.stderr.close()
    status = "pass" if reason is None and process.returncode == 0 else "failed"
    if reason == "timeout":
        status = "timeout"
    elif reason in {"output_limit", "lingering_processes"}:
        status = "error"
    return {"status": status, "reason": reason or (None if status == "pass" else "nonzero_exit"),
            "exit_code": process.returncode, "duration_s": time.monotonic() - started,
            "observed_bytes": observed, "captured_bytes": captured}


def run_verification(registry, stage, output_dir):
    """Execute one declared stage and atomically persist its local receipt.

    Raises ValueError for invalid preflight; check failures are returned as
    status=failed. output_dir is a base; every call creates a new run directory.
    Each supported backend must enforce a bounded process tree.
    """
    require(os.name in ("nt", "posix"), "unsupported local verification platform")
    execute = _execute
    if os.name == "nt":
        from functools import partial
        from .winexec import execute as execute_win
        execute = partial(execute_win, log_limit=LOG_LIMIT_BYTES)
    plan = registry.plan(stage)
    require(isinstance(plan["checks"], list) and plan["checks"], "verification stage has no checks")
    require(isinstance(plan["budget_s"], (int, float)) and not isinstance(plan["budget_s"], bool)
            and plan["budget_s"] > 0, "invalid stage budget")
    root = Path(registry.root).resolve()
    before = source_snapshot(root)
    if isinstance(registry, Registry):
        current_registry = Registry(root)
        require(current_registry.snapshot == registry.snapshot
                and canonical(current_registry.plan(stage)) == canonical(plan),
                "stale registry or verification plan; reload policy before verification")
    output = _output_base(root, output_dir)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=output))
    started_at = datetime.now(timezone.utc).isoformat()
    started = time.monotonic()
    checks = []
    observed_source_change = False
    for index, declared in enumerate(plan["checks"], 1):
        argv = [sys.executable if value == "{python}" else value for value in declared["argv"]]
        receipt = {"id": declared["id"], "declared_argv": declared["argv"], "argv": argv, "layer": declared["layer"],
                   "covers": declared["covers"], "declared_timeout_s": declared["timeout_s"]}
        remaining = plan["budget_s"] - (time.monotonic() - started)
        if remaining <= 0:
            checks.append({**receipt, "status": "not_run", "reason": "stage_budget_exhausted",
                           "exit_code": None, "duration_s": 0, "logs": {}})
            continue
        timeout = min(declared["timeout_s"], remaining)
        stdout_path, stderr_path = run_dir / f"{index:03}.stdout.log", run_dir / f"{index:03}.stderr.log"
        # A same-size edit in one second can leave a timestamp-based .pyc
        # looking current. -B alone stops writes but still reads stale code.
        with tempfile.TemporaryDirectory(dir=run_dir, prefix="pycache-") as cache:
            env = {**os.environ, "PYTHONPYCACHEPREFIX": cache}
            if argv[0] == sys.executable:
                # -I and -E ignore the environment on direct Python checks.
                argv = [argv[0], "-X", f"pycache_prefix={cache}", *argv[1:]]
            receipt["argv"] = argv
            result = execute(argv, root, stdout_path, stderr_path, timeout, env=env)
        logs = {name: {"path": path.name, "sha256": _sha256(path),
                       "captured_bytes": result["captured_bytes"][name],
                       "observed_bytes": result["observed_bytes"][name]}
                for name, path in (("stdout", stdout_path), ("stderr", stderr_path))}
        result.pop("captured_bytes")
        result.pop("observed_bytes")
        try:
            check_source = source_snapshot(root)
            check_unchanged = all(before[key] == check_source[key] for key in ("revision", "source_sha256"))
            check_source_error = None
        except (ValueError, OSError) as exc:
            check_source, check_unchanged, check_source_error = None, False, str(exc)
        observed_source_change = observed_source_change or not check_unchanged
        checks.append({**receipt, **result, "effective_timeout_s": timeout, "logs": logs,
                       "source_after": check_source, "source_unchanged": check_unchanged,
                       "source_error": check_source_error})
    source_error = None
    try:
        after = source_snapshot(root)
        unchanged = (not observed_source_change
                     and all(before[key] == after[key] for key in ("revision", "source_sha256")))
    except (ValueError, OSError) as exc:
        after, unchanged, source_error = None, False, str(exc)
    result = {"schema_version": 1, "kind": "local_verification", "stage": stage,
              "snapshot": registry.snapshot, "started_at": started_at,
              "finished_at": datetime.now(timezone.utc).isoformat(),
              "duration_s": time.monotonic() - started, "budget_s": plan["budget_s"],
              "source_before": before, "source_after": after, "source_unchanged": unchanged,
              "source_error": source_error, "checks": checks,
              "status": "pass" if unchanged and all(c["status"] == "pass" for c in checks) else "failed",
              "output_dir": str(run_dir), "report_path": str(run_dir / "result.json"),
              "log_limit_bytes_per_stream": LOG_LIMIT_BYTES,
              "environment": {"platform": platform.system(), "python": platform.python_version(),
                              "python_executable": sys.executable, "cwd": str(root)},
              "executed": True, "overall_approval": False,
              "program_completion_authorized": False, "evidence_authenticated": False,
              "note": "Local check execution only; no sandbox, semantic acceptance, evidence attestation or release authority. Source is observed before the stage and after each check; changes restored within a single check are not detected. Ignored dependencies and external symlink targets are not hashed."}
    temporary = run_dir / "result.json.tmp"
    with temporary.open("xb") as stream:
        stream.write(canonical(result) + b"\n")
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(run_dir / "result.json")
    return result
