"""Optional trusted-host GitHub CI observation, not authorization or publication.

This adapter is for an independently controlled observer. It does not register
credentials, sign receipts, run candidate code, modify GitHub, or merge. An
observation is only input for a separately authorized evidence issuer.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from threading import Thread
from urllib.parse import quote
import zipfile

from .core import canonical
from .publication import _git, merge_candidate

_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}\Z")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,239}\Z")
_WORKFLOW = re.compile(r"\.github/workflows/[A-Za-z0-9_.-]+\.ya?ml\Z")
_SHA1 = re.compile(r"[0-9a-f]{40}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_CAPTURE_STEP = "Record the checked-out test merge"
_UPLOAD_STEP = "Upload test merge evidence"
_CAPTURE_LIMIT = 1024 * 1024
_JSON_LIMIT = 4 * 1024 * 1024
_MAX_PAGES = 10


class ObservationHeld(ValueError):
    """A bounded acquisition or identity check failed; no evidence was issued."""


def _need(ok, reason):
    if not ok:
        raise ObservationHeld(reason)


def _id(value):
    return type(value) is int and value > 0


def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _ref(value):
    return (_matches(_REF, value) and ".." not in value and "//" not in value
            and not value.endswith(("/", ".", ".lock"))
            and all(part and not part.startswith(".") and not part.endswith(".lock") for part in value.split("/")))


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _exe_sha(path):
    info = path.lstat()
    _need(stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 256 * 1024 * 1024,
          "unsupported gh executable")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def _pair_dict(rows):
    out = {}
    for key, value in rows:
        _need(key not in out, "duplicate JSON field")
        out[key] = value
    return out


def _parse(raw, limit):
    _need(type(raw) is bytes and 0 < len(raw) <= limit, "bounded evidence bytes required")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pair_dict,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeError, ValueError, TypeError) as exc:
        raise ObservationHeld("invalid evidence JSON") from exc
    _need(type(value) is dict, "evidence JSON object required")
    return value


def _when(value):
    try:
        _need(isinstance(value, str), "missing observation timestamp")
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        _need(stamp.tzinfo is not None, "observation timestamp lacks offset")
        return stamp.astimezone(timezone.utc)
    except (ValueError, OverflowError, AttributeError) as exc:
        raise ObservationHeld("invalid observation timestamp") from exc


@dataclass(frozen=True)
class GitHubCIScope:
    """Host-selected exact scope; never construct from candidate receipt input.

    Initial adapter intentionally supports one same-repository PR workflow
    with exactly one actual job in the entire run attempt. The artifact REST
    response does not identify its producer job, so multi-job attempts are
    held even when one selected job passed. Separate workflows require
    separate observations, not a fabricated aggregate pass.
    """
    repository: str
    repository_id: int
    owner_id: int
    pull_number: int
    pull_id: int
    base_ref: str
    head_ref: str
    base_sha: str
    head_sha: str
    tested_sha: str
    source_sha256: str
    workflow_id: int
    workflow_path: str
    workflow_blob: str
    workflow_sha256: str
    run_id: int
    run_attempt: int
    job_key: str
    job_name: str
    required_steps: tuple
    project_id: str
    target_id: str
    stage: str
    snapshot: str
    gate_id: str
    selected_issuer: str
    profile: str = "standard"
    runner_os: str = "Linux"
    max_age_s: int = 86400

    def __post_init__(self):
        _need(_matches(_REPO, self.repository) and self.repository.split("/")[1] not in (".", ".."),
              "invalid selected repository")
        _need(all(_id(x) for x in (self.repository_id, self.owner_id, self.pull_number, self.pull_id,
                                    self.workflow_id, self.run_id, self.run_attempt)), "exact provider IDs required")
        _need(_ref(self.base_ref) and _ref(self.head_ref) and self.base_ref != self.head_ref,
              "exact same-repository refs required")
        _need(all(_matches(_SHA1, x) for x in (self.base_sha, self.head_sha, self.tested_sha, self.workflow_blob))
              and len({self.base_sha, self.head_sha, self.tested_sha}) == 3, "exact GitHub SHA-1 objects required")
        _need(_matches(_SHA256, self.source_sha256) and _matches(_SHA256, self.workflow_sha256),
              "exact source and workflow digests required")
        _need(_matches(_WORKFLOW, self.workflow_path) and _matches(_NAME, self.job_key),
              "exact workflow path and job key required")
        _need(isinstance(self.job_name, str) and 0 < len(self.job_name) <= 160,
              "exact selected job name required")
        steps = self.required_steps
        _need(type(steps) is tuple and 3 <= len(steps) <= 64 and
              all(isinstance(x, str) and 0 < len(x) <= 256 and "\n" not in x and "\r" not in x for x in steps)
              and len(set(steps)) == len(steps)
              and steps[:2] == (_CAPTURE_STEP, _UPLOAD_STEP), "ordered capture/upload and required steps needed")
        _need(all(_matches(_NAME, x) for x in (self.project_id, self.target_id, self.gate_id, self.selected_issuer, self.profile))
              and self.stage in ("pr", "merge") and _matches(_SHA256, self.snapshot),
              "host-selected PR gate binding required")
        _need(self.runner_os in ("Linux", "Windows", "macOS"), "explicit GitHub-hosted runner OS required")
        _need(type(self.max_age_s) is int and 1 <= self.max_age_s <= 7 * 86400, "bounded observation freshness required")


class GhGetTransport:
    """Optional concrete GET-only transport using the host's existing gh login.

    The host supplies a trusted absolute executable and expected hash. This
    class never runs auth commands, exposes tokens, or accepts a URL. Its
    caller must protect the executable, credentials and instance from workers.
    """
    def __init__(self, executable, sha256, *, timeout_s=30):
        p = Path(executable)
        _need(p.is_absolute() and p.is_file() and not p.is_symlink() and p.resolve() == p,
              "explicit trusted gh executable required")
        _need(_matches(_SHA256, sha256) and type(timeout_s) is int and 1 <= timeout_s <= 60,
              "explicit gh integrity and timeout required")
        self.executable, self.expected_sha, self.timeout_s = p, sha256, timeout_s

    def get(self, endpoint, limit):
        _need(isinstance(endpoint, str) and endpoint.startswith(("repos/", "repositories/")) and
              not re.search(r"[\x00-\x20\x7f\\#]", endpoint) and "://" not in endpoint
              and all(x not in (".", "..") for x in endpoint.split("?", 1)[0].split("/")),
              "invalid GitHub GET descriptor")
        _need(type(limit) is int and 0 < limit <= _JSON_LIMIT, "invalid download bound")
        try:
            _need(self.executable.resolve() == self.executable and not self.executable.is_symlink()
                  and _exe_sha(self.executable) == self.expected_sha, "gh executable changed")
            env = os.environ.copy()
            env.update(GH_PROMPT_DISABLED="1", GH_HOST="github.com", GH_PAGER="",
                       GH_NO_UPDATE_NOTIFIER="1", GH_NO_EXTENSION_UPDATE_NOTIFIER="1")
            child = subprocess.Popen([str(self.executable), "api", "--hostname", "github.com",
                                      "--method", "GET", "-H", "Accept: application/vnd.github+json",
                                      "-H", "X-GitHub-Api-Version: 2022-11-28", endpoint],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     shell=False, env=env,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, ValueError) as exc:
            raise ObservationHeld("authenticated GitHub GET unavailable") from exc
        data = []
        def read():
            try:
                data.append(child.stdout.read(limit + 1))
            except OSError:
                pass
        reader = Thread(target=read, daemon=True)
        reader.start()
        try:
            reader.join(self.timeout_s)
            _need(not reader.is_alive() and len(data) == 1 and len(data[0]) <= limit,
                  "GitHub GET timed out or exceeded bound")
            _need(child.wait(timeout=2) == 0, "GitHub GET failed")
            return data[0]
        except (subprocess.SubprocessError, OSError) as exc:
            raise ObservationHeld("GitHub GET failed") from exc
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            reader.join(2)
            child.stdout.close()


@dataclass(frozen=True)
class GitHubCIObservation:
    """Immutable factual bytes only, not signed or accepted evidence."""
    publication_json: bytes
    evidence_json: bytes = field(repr=False)
    capture_archive: bytes = field(repr=False)
    evidence_sha256: str
    receipt_issued: bool = False
    overall_approval: bool = False
    evidence_authenticated: bool = False

    @property
    def publication(self):
        return json.loads(self.publication_json)


class GitHubCIObserver:
    """Acquire a selected run through a trusted GET transport and Git store."""
    def __init__(self, git_root, transport):
        _need(callable(getattr(transport, "get", None)), "trusted read-only transport required")
        root = Path(git_root)
        _need(root.is_absolute() and root.resolve() == root and root.is_dir(), "explicit trusted Git object worktree root required")
        self.repo, self.transport = root, transport

    def _bytes(self, path, limit):
        try:
            raw = self.transport.get(path, limit)
            _need(type(raw) is bytes and 0 < len(raw) <= limit, "bounded GitHub evidence required")
            return raw
        except ObservationHeld:
            raise
        except Exception:
            raise ObservationHeld("GitHub GET unavailable") from None

    def _json(self, path):
        return _parse(self._bytes(path, _JSON_LIMIT), _JSON_LIMIT)

    def _pages(self, path, field):
        found, ids, total = [], set(), None
        for page in range(1, _MAX_PAGES + 1):
            obj = self._json(path + "?per_page=100&page=" + str(page))
            size, rows = obj.get("total_count"), obj.get(field)
            _need(type(size) is int and 0 <= size <= 100 * _MAX_PAGES and type(rows) is list and len(rows) <= 100,
                  "invalid bounded GitHub page")
            _need(total is None or total == size, "GitHub listing changed")
            total = size
            for row in rows:
                _need(type(row) is dict and _id(row.get("id")) and row["id"] not in ids, "duplicate or invalid provider row")
                ids.add(row["id"])
                found.append(row)
            _need(len(found) <= total, "inconsistent provider count")
            if len(found) == total:
                return found
            _need(bool(rows), "incomplete provider page")
        raise ObservationHeld("GitHub listing exceeds bound")

    @staticmethod
    def _repo_identity(obj, s):
        _need(type(obj) is dict and obj.get("id") == s.repository_id
              and type(obj.get("id")) is int and obj.get("full_name") == s.repository
              and isinstance(obj.get("owner"), dict) and _id(obj["owner"].get("id")) and obj["owner"].get("id") == s.owner_id,
              "repository or owner identity mismatch")

    @staticmethod
    def _run(obj, s):
        _need(all(_id(obj.get(k)) for k in ("id", "run_attempt", "workflow_id"))
              and obj.get("id") == s.run_id and obj.get("run_attempt") == s.run_attempt
              and obj.get("workflow_id") == s.workflow_id and obj.get("event") == "pull_request"
              and obj.get("status") == "completed" and obj.get("conclusion") == "success"
              and obj.get("head_sha") == s.head_sha and obj.get("head_branch") == s.head_ref
              and obj.get("path") == s.workflow_path,
              "workflow execution or attempt mismatch")
        _need(type(obj.get("repository")) is dict and _id(obj["repository"].get("id")) and obj["repository"].get("id") == s.repository_id
              and type(obj.get("head_repository")) is dict and _id(obj["head_repository"].get("id")) and obj["head_repository"].get("id") == s.repository_id,
              "workflow repository identity mismatch")
        pulls = obj.get("pull_requests", [])
        _need(type(pulls) is list and (not pulls or
              (len(pulls) == 1 and type(pulls[0]) is dict and pulls[0].get("id") == s.pull_id
               and pulls[0].get("number") == s.pull_number)), "workflow PR association mismatch")

    def _live(self, s, now):
        prefix = "repos/" + s.repository
        self._repo_identity(self._json("repositories/" + str(s.repository_id)), s)
        self._repo_identity(self._json(prefix), s)
        pr = self._json(prefix + "/pulls/" + str(s.pull_number))
        _need(_id(pr.get("id")) and _id(pr.get("number")) and pr.get("id") == s.pull_id and pr.get("number") == s.pull_number and pr.get("state") == "open"
              and type(pr.get("draft")) is bool and pr.get("mergeable") is True
              and pr.get("merge_commit_sha") == s.tested_sha, "live PR state or tested merge mismatch")
        for side, ref, sha in (("base", s.base_ref, s.base_sha), ("head", s.head_ref, s.head_sha)):
            tip = pr.get(side)
            _need(type(tip) is dict and tip.get("ref") == ref and tip.get("sha") == sha
                  and type(tip.get("repo")) is dict and tip["repo"].get("id") == s.repository_id,
                  "PR ref or repository mismatch")
            live = self._json(prefix + "/git/ref/heads/" + quote(ref, safe="/"))
            _need(live.get("ref") == "refs/heads/" + ref and type(live.get("object")) is dict
                  and live["object"].get("type") == "commit" and live["object"].get("sha") == sha,
                  "live branch tip changed")
        runpath = prefix + "/actions/runs/" + str(s.run_id)
        self._run(self._json(runpath), s)
        attempt_path = runpath + "/attempts/" + str(s.run_attempt)
        attempt = self._json(attempt_path)
        self._run(attempt, s)
        started, ended = _when(attempt.get("run_started_at")), _when(attempt.get("updated_at"))
        _need(started <= ended <= now and (now - ended).total_seconds() <= s.max_age_s,
              "workflow attempt not fresh")
        workflow = self._json(prefix + "/actions/workflows/" + str(s.workflow_id))
        _need(workflow.get("id") == s.workflow_id and workflow.get("path") == s.workflow_path
              and workflow.get("state") == "active", "selected workflow identity changed")
        jobs = self._pages(attempt_path + "/jobs", "jobs")
        # Artifact metadata binds the run but not a producer job ID. Restrict
        # the entire attempt to one actual job, including all paginated rows.
        _need(len(jobs) == 1, "exactly one actual job in selected attempt required")
        job = jobs[0]
        _need(job.get("name") == s.job_name, "selected job absent or ambiguous")
        _need(_id(job.get("run_id")) and _id(job.get("run_attempt")) and job.get("run_id") == s.run_id and job.get("run_attempt") == s.run_attempt
              and job.get("head_sha") == s.head_sha and job.get("status") == "completed"
              and job.get("conclusion") == "success", "selected job did not pass")
        steps = job.get("steps")
        _need(type(steps) is list and all(type(x) is dict and _id(x.get("number")) for x in steps),
              "invalid workflow step data")
        _need(len({x["number"] for x in steps}) == len(steps), "duplicate step identity")
        facts = []
        for name in s.required_steps:
            matches = [x for x in steps if x.get("name") == name]
            _need(len(matches) == 1, "required step absent or ambiguous")
            row = matches[0]
            begin, end = _when(row.get("started_at")), _when(row.get("completed_at"))
            _need(row.get("status") == "completed" and row.get("conclusion") == "success"
                  and started <= begin <= end <= ended, "required step did not pass")
            facts.append({"name": name, "number": row["number"], "started_at": begin.isoformat(),
                          "completed_at": end.isoformat(), "status": "completed", "conclusion": "success"})
        _need(all(a["number"] < b["number"] and _when(a["completed_at"]) <= _when(b["started_at"])
                  for a, b in zip(facts, facts[1:])), "required steps executed out of order")
        name = "pr-merge-" + str(s.run_id) + "-" + str(s.run_attempt)
        artifacts = self._pages(runpath + "/artifacts", "artifacts")
        selected = [x for x in artifacts if x.get("name") == name]
        _need(len(selected) == 1, "attempt-specific capture absent or ambiguous")
        artifact = selected[0]
        meta = artifact.get("workflow_run")
        created, modified, expires = (_when(artifact.get(k)) for k in ("created_at", "updated_at", "expires_at"))
        _need(type(meta) is dict and meta.get("id") == s.run_id
              and meta.get("repository_id") == s.repository_id and meta.get("head_repository_id") == s.repository_id
              and meta.get("head_sha") == s.head_sha and meta.get("head_branch") == s.head_ref and artifact.get("expired") is False
              and _id(artifact.get("size_in_bytes")) and artifact["size_in_bytes"] <= _CAPTURE_LIMIT
              and isinstance(artifact.get("digest"), str) and artifact["digest"].startswith("sha256:")
              and _matches(_SHA256, artifact["digest"][7:]), "capture artifact identity or digest missing")
        _need(started <= created <= modified <= ended and _when(facts[0]["started_at"]) <= created <= modified <= _when(facts[2]["started_at"])
              and now < expires, "capture artifact not fresh or not before required checks")
        return {"draft": pr["draft"], "attempt_started_at": started.isoformat(), "attempt_completed_at": ended.isoformat(),
                "job_id": job["id"], "job_name": s.job_name, "steps": facts,
                "artifact": {"id": artifact["id"], "name": name, "size": artifact["size_in_bytes"],
                             "sha256": artifact["digest"][7:], "created_at": created.isoformat(),
                             "updated_at": modified.isoformat(), "expires_at": expires.isoformat()}}

    def _workflow(self, s):
        path = "repos/" + s.repository + "/contents/" + s.workflow_path + "?ref=" + s.tested_sha
        obj = self._json(path)
        _need(obj.get("type") == "file" and obj.get("path") == s.workflow_path and obj.get("sha") == s.workflow_blob
              and obj.get("encoding") == "base64" and isinstance(obj.get("content"), str), "reviewed workflow object mismatch")
        try:
            remote = base64.b64decode(obj["content"].replace("\n", "").replace("\r", ""), validate=True)
            local_id = _git(self.repo, "rev-parse", s.tested_sha + ":" + s.workflow_path).decode("ascii").strip()
            local = _git(self.repo, "cat-file", "blob", local_id)
        except (ValueError, OSError, UnicodeError) as exc:
            raise ObservationHeld("approved workflow bytes unavailable") from exc
        _need(local_id == s.workflow_blob and local == remote and len(remote) == obj.get("size")
              and 0 < len(remote) <= 128 * 1024 and _sha(remote) == s.workflow_sha256,
              "approved workflow bytes differ")
        # Initial supported scope is a hard-failing, direct workflow. An
        # approved soft-failing GUI step needs a separate evidence contract.
        _need(b"continue-on-error" not in remote, "soft-failing workflow is unsupported")

    @staticmethod
    def _capture(raw, s, artifact):
        _need(len(raw) == artifact["size"] and _sha(raw) == artifact["sha256"], "downloaded capture digest or size mismatch")
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                rows = archive.infolist()
                _need(len(rows) == 1 and rows[0].filename == "pr-merge.json" and not rows[0].is_dir()
                      and stat.S_IFMT(rows[0].external_attr >> 16) in (0, stat.S_IFREG)
                      and 0 < rows[0].file_size <= 16384 and not rows[0].flag_bits & 1,
                      "capture archive must contain only bounded regular pr-merge.json")
                captured = archive.read(rows[0])
        except (zipfile.BadZipFile, RuntimeError, OSError, NotImplementedError) as exc:
            raise ObservationHeld("invalid capture archive") from exc
        obj = _parse(captured, 16384)
        expected = {"schema": "xdg.github-ci-capture.v1", "repository": s.repository,
                    "repository_id": s.repository_id, "repository_owner_id": s.owner_id,
                    "pull_number": s.pull_number, "pull_id": s.pull_id, "tested_sha": s.tested_sha,
                    "parents": [s.base_sha, s.head_sha], "base_sha": s.base_sha, "head_sha": s.head_sha,
                    "run_id": s.run_id, "run_attempt": s.run_attempt,
                    "workflow_ref": s.repository + "/" + s.workflow_path + "@refs/pull/" + str(s.pull_number) + "/merge",
                    "workflow_sha": s.tested_sha, "job": s.job_key, "runner_os": s.runner_os, "runner_environment": "github-hosted"}
        _need(canonical(obj) == canonical(expected), "capture differs from selected PR, workflow or attempt")
        return _sha(captured)

    def observe(self, scope, *, now=None):
        """Return factual observation after two current reads, never a receipt."""
        _need(type(scope) is GitHubCIScope, "host-selected immutable CI scope required")
        s = scope
        clock = now or datetime.now(timezone.utc)
        _need(isinstance(clock, datetime) and clock.tzinfo is not None, "trusted observation clock required")
        clock = clock.astimezone(timezone.utc)
        try:
            obj = merge_candidate(self.repo, base_sha=s.base_sha, head_sha=s.head_sha, tested_sha=s.tested_sha)
        except (OSError, ValueError, UnicodeError) as exc:
            raise ObservationHeld("tested merge objects or ordered parents unavailable") from exc
        _need(obj["source_sha256"] == s.source_sha256, "actual tested source digest mismatch")
        live = self._live(s, clock)
        self._workflow(s)
        prefix = "repos/" + s.repository + "/actions/artifacts/" + str(live["artifact"]["id"]) + "/zip"
        raw = self._bytes(prefix, _CAPTURE_LIMIT)
        capture_sha = self._capture(raw, s, live["artifact"])
        again = self._live(s, now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc))
        _need(canonical(live) == canonical(again), "live GitHub observation changed during capture")
        publication = {"repository": s.repository, "pull_number": s.pull_number, "base_ref": s.base_ref,
                       "base_sha": s.base_sha, "head_sha": s.head_sha, "tested_sha": s.tested_sha, "state": "open",
                       "ci": {"run_id": s.run_id, "run_attempt": s.run_attempt, "workflow_id": s.workflow_id,
                              "event": "pull_request", "status": "completed", "conclusion": "success",
                              "head_sha": s.head_sha, "tested_sha": s.tested_sha, "source_sha256": s.source_sha256}}
        evidence = {"schema": "xdg.github-ci-observation.v1", "publication": publication,
                    "repository_id": s.repository_id, "owner_id": s.owner_id, "pull_id": s.pull_id,
                    "head_ref": s.head_ref, "workflow_path": s.workflow_path, "workflow_blob": s.workflow_blob,
                    "workflow_sha256": s.workflow_sha256, "workflow_sha": s.tested_sha,
                    "capture_sha256": capture_sha, "changed_paths": obj["paths"], "live": live,
                    "project_id": s.project_id, "target_id": s.target_id, "stage": s.stage, "snapshot": s.snapshot,
                    "gate_id": s.gate_id, "selected_issuer": s.selected_issuer, "profile": s.profile, "runner_os": s.runner_os, "runner_environment": "github-hosted", "observed_at": clock.isoformat(),
                    "receipt_issued": False, "overall_approval": False, "evidence_authenticated": False}
        document = canonical(evidence)
        return GitHubCIObservation(canonical(publication), document, raw, _sha(document))
