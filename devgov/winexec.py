"""Windows backend for trusted local checks; a Job bounds lifetime, not access.

Use Windows 10+ creation-time job assignment, never post-launch process discovery.
Disabled for persistent host workers; these functions only own a single check tree.
"""
import contextlib
import ctypes as C
from ctypes import wintypes as W
import msvcrt
import os
from pathlib import Path
import subprocess
import time

K = C.WinDLL("kernel32", use_last_error=True)
P = C.c_void_p
Z = C.c_size_t
D = W.DWORD
H = W.HANDLE
S = W.LPCWSTR


def api(name, result, *args):
    f = getattr(K, name)
    f.restype, f.argtypes = result, list(args)
    return f


def ok(result):
    if not result:
        raise C.WinError(C.get_last_error())
    return result


class BasicLimit(C.Structure):
    _fields_ = [
        ("per_process", C.c_longlong), ("per_job", C.c_longlong), ("flags", D),
        ("min_ws", Z), ("max_ws", Z), ("active", D), ("affinity", Z),
        ("priority", D), ("scheduling", D)]


class Limits(C.Structure):
    _fields_ = [("basic", BasicLimit), ("io_counters", C.c_ulonglong * 6),
                ("memory", Z * 4)]


class Accounting(C.Structure):
    _fields_ = [("times", C.c_longlong * 4), ("page_faults", D), ("total", D),
                ("active", D), ("terminated", D)]


class Startup(C.Structure):
    _fields_ = [("cb", D), ("reserved", S), ("desktop", S), ("title", S),
                ("x", D), ("y", D), ("x_size", D), ("y_size", D), ("x_chars", D),
                ("y_chars", D), ("fill", D), ("flags", D), ("show", W.WORD),
                ("reserved2_size", W.WORD), ("reserved2", P), ("stdin", H),
                ("stdout", H), ("stderr", H), ("attributes", P)]


class ProcessInfo(C.Structure):
    _fields_ = [("process", H), ("thread", H), ("pid", D), ("tid", D)]


new_job = api("CreateJobObjectW", H, P, S)
close = api("CloseHandle", W.BOOL, H)
set_limits = api("SetInformationJobObject", W.BOOL, H, C.c_int, P, D)
get_accounting = api("QueryInformationJobObject", W.BOOL, H, C.c_int, P, D, P)
terminate_job = api("TerminateJobObject", W.BOOL, H, W.UINT)
init_attrs = api("InitializeProcThreadAttributeList", W.BOOL, P, D, D, C.POINTER(Z))
put_attr = api("UpdateProcThreadAttribute", W.BOOL, P, D, Z, P, Z, P, P)
del_attrs = api("DeleteProcThreadAttributeList", None, P)
create = api("CreateProcessW", W.BOOL, S, W.LPWSTR, P, P, W.BOOL, D, P, S,
             C.POINTER(Startup), C.POINTER(ProcessInfo))
wait = api("WaitForSingleObject", D, H, D)
get_code = api("GetExitCodeProcess", W.BOOL, H, C.POINTER(D))
peek = api("PeekNamedPipe", W.BOOL, H, P, D, P, C.POINTER(D), P)

HANDLE_LIST, JOB_LIST = 0x20002, 0x2000D
KILL_ON_JOB_CLOSE = 0x2000
BROKEN_PIPE = 109


def _exe(name, cwd, env):
    if not name or "\x00" in name:
        raise OSError("invalid check executable")
    path = Path(name)
    if path.suffix.lower() not in ("", ".exe"):
        raise OSError("Windows checks require native .exe files; batch files are not supported")
    if not path.suffix:
        path = path.with_suffix(".exe")
    if path.is_absolute():
        candidates = [path]
    elif path.drive:
        raise OSError("drive-relative executable paths are not supported")
    elif os.path.dirname(name):
        candidates = [Path(cwd) / path]
    else:
        # Do not add cwd implicitly or consult relative PATH components.
        candidates = [Path(d) / path for d in env.get("PATH", "").split(os.pathsep)
                      if Path(d).is_absolute()]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate.resolve())
    raise FileNotFoundError(f"check executable not found: {name}")


def _active(job):
    stats = Accounting()
    ok(get_accounting(job, 1, C.byref(stats), C.sizeof(stats), None))
    return stats.active


def _spawn(argv, cwd, env, job, handles):
    exe = _exe(argv[0], cwd, env)
    if any("\x00" in a for a in argv) or any(
            "\x00" in k or "\x00" in v or "=" in k[1:] for k, v in env.items()):
        raise ValueError("invalid Windows argv or environment")
    block = C.create_unicode_buffer("\x00".join(
        f"{k}={v}" for k, v in sorted(env.items(), key=lambda kv: kv[0].upper())) + "\x00")
    cmd = C.create_unicode_buffer(subprocess.list2cmdline(argv))
    n = Z()
    init_attrs(None, 2, 0, C.byref(n))
    if not n.value:
        raise C.WinError(C.get_last_error())
    attrs = C.create_string_buffer(n.value)
    ok(init_attrs(attrs, 2, 0, C.byref(n)))
    try:
        house = (H * 1)(job)
        inherited = (H * 3)(*handles)
        ok(put_attr(attrs, 0, JOB_LIST, house, C.sizeof(house), None, None))
        ok(put_attr(attrs, 0, HANDLE_LIST, inherited, C.sizeof(inherited), None, None))
        si = Startup(cb=C.sizeof(Startup), flags=0x100, stdin=handles[0], stdout=handles[1],
                     stderr=handles[2], attributes=C.cast(attrs, P))
        pi = ProcessInfo()
        # EXTENDED_STARTUPINFO_PRESENT, CREATE_UNICODE_ENVIRONMENT, CREATE_NO_WINDOW
        ok(create(exe, cmd, None, None, True, 0x00080000 | 0x400 | 0x08000000,
                  block, str(cwd), C.byref(si), C.byref(pi)))
        close(pi.thread)
        return pi.process
    finally:
        del_attrs(attrs)


def execute(argv, root, stdout_path, stderr_path, timeout_s, *, env, log_limit):
    started = time.monotonic()
    observed = {"stdout": 0, "stderr": 0}
    captured = {"stdout": 0, "stderr": 0}
    reason = None
    code = None
    error = None
    with contextlib.ExitStack() as cleanup:
        streams = {name: cleanup.enter_context(path.open("xb")) for name, path in
                   (("stdout", stdout_path), ("stderr", stderr_path))}
        try:
            job = ok(new_job(None, None))  # noninheritable, unnamed
            cleanup.callback(close, job)
            limits = Limits()
            limits.basic.flags = KILL_ON_JOB_CLOSE
            ok(set_limits(job, 9, C.byref(limits), C.sizeof(limits)))
            readers = {}
            with contextlib.ExitStack() as child_handles:
                stdin = child_handles.enter_context(open(os.devnull, "rb"))
                passed = [msvcrt.get_osfhandle(stdin.fileno())]
                for name in streams:
                    read_fd, write_fd = os.pipe()
                    cleanup.callback(os.close, read_fd)
                    child_handles.callback(os.close, write_fd)
                    readers[name] = (read_fd, msvcrt.get_osfhandle(read_fd))
                    passed.append(msvcrt.get_osfhandle(write_fd))
                for handle in passed:
                    os.set_handle_inheritable(handle, True)
                process = _spawn(argv, root, env, job, passed)
                cleanup.callback(close, process)
        except (OSError, ValueError) as exc:
            reason, error = "start_failed", str(exc)
        if reason is None:
            deadline = started + timeout_s
            cleanup_deadline = None
            tree_drain = None
            while True:
                progress = False
                for name, (fd, handle) in list(readers.items()):
                    available = D()
                    if not peek(handle, None, 0, None, C.byref(available), None):
                        if C.get_last_error() == BROKEN_PIPE:
                            del readers[name]
                            continue
                        raise C.WinError(C.get_last_error())
                    if not available.value:
                        continue
                    chunk = os.read(fd, min(65536, available.value))
                    observed[name] += len(chunk)
                    room = max(0, log_limit - captured[name])
                    streams[name].write(chunk[:room])
                    captured[name] += min(room, len(chunk))
                    progress = True
                state = wait(process, 0)
                if state not in (0, 258):
                    raise C.WinError(C.get_last_error())
                now = time.monotonic()
                if reason is None:
                    if max(observed.values()) > log_limit:
                        reason = "output_limit"
                    elif now >= deadline:
                        reason = "timeout"
                    elif not readers and state == 0:
                        active = _active(job)
                        # The final Job observation can itself cross the deadline.
                        # A clean exit is not evidence of timely completion unless
                        # the entire bounded tree was observed before the deadline.
                        now = time.monotonic()
                        if now >= deadline:
                            reason = "timeout"
                        elif not active:
                            break
                        else:
                            # Windows job accounting can lag a signaled root
                            # (notably the Python venv launcher) by a scheduler tick.
                            if tree_drain is None:
                                tree_drain = now + 0.08
                            if now >= tree_drain:
                                reason = "lingering_processes"
                    if reason:
                        ok(terminate_job(job, 1))
                        cleanup_deadline = now + 2
                if reason and not readers and state == 0 and not _active(job):
                    break
                if cleanup_deadline is not None and now >= cleanup_deadline:
                    raise OSError("Windows check cleanup did not finish")
                if not progress:
                    time.sleep(0.003)
            result_code = D()
            ok(get_code(process, C.byref(result_code)))
            code = result_code.value
    status = ("error" if reason in ("start_failed", "output_limit", "lingering_processes")
              else "timeout" if reason == "timeout" else "pass" if code == 0 else "failed")
    result = dict(status=status, reason=reason or ("nonzero_exit" if code else None), exit_code=code,
                  duration_s=time.monotonic() - started, observed_bytes=observed, captured_bytes=captured)
    if error:
        result["error"] = error
    return result
