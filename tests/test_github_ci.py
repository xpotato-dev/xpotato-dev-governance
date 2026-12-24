"""Local Git objects and synthetic API responses; no real receipts or writes."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import base64
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import zipfile

from devgov.github_ci import GitHubCIObserver, GitHubCIScope, GhGetTransport, ObservationHeld
from devgov.publication import merge_candidate, _validate_expected


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def run(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=CI fixture",
                                    "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgSign=false",
                                    *args], stderr=subprocess.DEVNULL).decode().strip()


def archive(capture, extra=None):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as out:
        out.writestr("pr-merge.json", json.dumps(capture))
        if extra is not None:
            out.writestr(extra, b"synthetic")
    return stream.getvalue()


def fixture(root, soft=False):
    repo = Path(root) / ("soft" if soft else "repo")
    repo.mkdir()
    run(repo, "init", "--initial-branch=main")
    path = repo / ".github" / "workflows" / "ci.yml"
    path.parent.mkdir(parents=True)
    raw = (b"name: CI\non: pull_request\njobs:\n  test:\n    steps:\n"
           b"      - name: Record the checked-out test merge\n        run: echo fixture\n"
           b"      - name: Upload test merge evidence\n        run: echo fixture\n"
           b"      - name: Require checks\n        run: echo fixture\n"
           + (b"    continue-on-error: true\n" if soft else b""))
    path.write_bytes(raw)
    (repo / "fixture.txt").write_bytes(b"base\n")
    run(repo, "add", ".")
    run(repo, "commit", "-m", "Base")
    base = run(repo, "rev-parse", "HEAD")
    run(repo, "checkout", "-b", "work/fixture")
    (repo / "fixture.txt").write_bytes(b"head\n")
    run(repo, "add", ".")
    run(repo, "commit", "-m", "Head")
    head = run(repo, "rev-parse", "HEAD")
    run(repo, "checkout", "main")
    run(repo, "merge", "--no-ff", "--no-edit", "work/fixture")
    tested = run(repo, "rev-parse", "HEAD")
    digest = merge_candidate(repo, base_sha=base, head_sha=head, tested_sha=tested)["source_sha256"]
    blob = run(repo, "rev-parse", tested + ":.github/workflows/ci.yml")
    scope = GitHubCIScope(repository="fixture/project", repository_id=101, owner_id=102,
                          pull_number=3, pull_id=103, base_ref="main", head_ref="work/fixture",
                          base_sha=base, head_sha=head, tested_sha=tested, source_sha256=digest,
                          workflow_id=104, workflow_path=".github/workflows/ci.yml",
                          workflow_blob=blob, workflow_sha256=sha(raw), run_id=105, run_attempt=2,
                          job_key="test", job_name="required-ci",
                          required_steps=("Record the checked-out test merge", "Upload test merge evidence",
                                          "Require checks"), project_id="fixture-project", target_id="product",
                          stage="pr", snapshot="1" * 64, gate_id="github-pr-ci", selected_issuer="observer")
    meta = {"id": 101, "full_name": "fixture/project", "owner": {"id": 102}}
    prefix = "repos/fixture/project"
    record = {"schema": "xdg.github-ci-capture.v1", "repository": scope.repository,
              "repository_id": 101, "repository_owner_id": 102, "pull_number": 3, "pull_id": 103,
              "tested_sha": tested, "parents": [base, head], "base_sha": base, "head_sha": head,
              "run_id": 105, "run_attempt": 2,
              "workflow_ref": "fixture/project/.github/workflows/ci.yml@refs/pull/3/merge",
              "workflow_sha": tested, "job": "test", "runner_os": "Linux", "runner_environment": "github-hosted"}
    blob_zip = archive(record)
    runmeta = {"id": 105, "run_attempt": 2, "workflow_id": 104, "event": "pull_request",
               "status": "completed", "conclusion": "success", "head_sha": head, "head_branch": "work/fixture", "path": scope.workflow_path,
               "repository": meta, "head_repository": meta, "pull_requests": [{"id": 103, "number": 3}],
               "run_started_at": "2026-01-01T12:00:00Z", "updated_at": "2026-01-01T12:05:00Z"}
    steps = [{"name": name, "number": i + 2, "status": "completed", "conclusion": "success",
              "started_at": start, "completed_at": end} for i, (name, start, end) in enumerate(zip(
              scope.required_steps, ["2026-01-01T12:00:05Z", "2026-01-01T12:00:07Z", "2026-01-01T12:00:10Z"],
              ["2026-01-01T12:00:06Z", "2026-01-01T12:00:08Z", "2026-01-01T12:04:00Z"]))]
    responses = {
        "repositories/101": meta,
        prefix: meta,
        prefix + "/pulls/3": {"id": 103, "number": 3, "state": "open", "draft": True,
                               "mergeable": True, "merge_commit_sha": tested,
                               "base": {"ref": "main", "sha": base, "repo": meta},
                               "head": {"ref": "work/fixture", "sha": head, "repo": meta}},
        prefix + "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": base}},
        prefix + "/git/ref/heads/work/fixture": {"ref": "refs/heads/work/fixture", "object": {"type": "commit", "sha": head}},
        prefix + "/actions/runs/105": runmeta,
        prefix + "/actions/runs/105/attempts/2": deepcopy(runmeta),
        prefix + "/actions/workflows/104": {"id": 104, "path": scope.workflow_path, "state": "active"},
        prefix + "/actions/runs/105/attempts/2/jobs?per_page=100&page=1":
            {"total_count": 1, "jobs": [{"id": 106, "run_id": 105, "run_attempt": 2, "head_sha": head,
                                          "name": scope.job_name, "status": "completed", "conclusion": "success",
                                          "steps": steps}]},
        prefix + "/actions/runs/105/artifacts?per_page=100&page=1":
            {"total_count": 1, "artifacts": [{"id": 107, "name": "pr-merge-105-2", "expired": False,
                                               "size_in_bytes": len(blob_zip), "digest": "sha256:" + sha(blob_zip),
                                               "created_at": "2026-01-01T12:00:07Z",
                                               "updated_at": "2026-01-01T12:00:08Z",
                                               "expires_at": "2026-01-02T00:00:00Z",
                                               "workflow_run": {"id": 105, "repository_id": 101,
                                                                "head_repository_id": 101, "head_sha": head,
                                                                "head_branch": "work/fixture"}}]},
        prefix + "/actions/artifacts/107/zip": blob_zip,
        prefix + "/contents/" + scope.workflow_path + "?ref=" + tested:
            {"type": "file", "path": scope.workflow_path, "sha": blob, "encoding": "base64",
             "size": len(raw), "content": base64.b64encode(raw).decode()},
    }
    return repo, scope, record, responses


class FakeGet:
    def __init__(self, responses, race=None):
        self.responses, self.calls, self.race = deepcopy(responses), [], race

    def get(self, endpoint, limit):
        self.calls.append(endpoint)
        if self.race and endpoint == self.race and self.calls.count(endpoint) > 1:
            value = deepcopy(self.responses[endpoint])
            value["state"] = "closed"
        else:
            value = self.responses[endpoint]
        raw = value if type(value) is bytes else json.dumps(value).encode()
        assert len(raw) <= limit
        return raw


class GitHubCIObserverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.area = tempfile.TemporaryDirectory()
        cls.repo, cls.scope, cls.capture, cls.responses = fixture(cls.area.name)
        cls.now = datetime(2026, 1, 1, 12, 6, tzinfo=timezone.utc)
        cls.prefix = "repos/fixture/project"
        cls.pr = cls.prefix + "/pulls/3"
        cls.run_url = cls.prefix + "/actions/runs/105"
        cls.attempt = cls.run_url + "/attempts/2"
        cls.jobs = cls.attempt + "/jobs?per_page=100&page=1"
        cls.artifacts = cls.run_url + "/artifacts?per_page=100&page=1"
        cls.zip_path = cls.prefix + "/actions/artifacts/107/zip"
        cls.contents = cls.prefix + "/contents/" + cls.scope.workflow_path + "?ref=" + cls.scope.tested_sha

    @classmethod
    def tearDownClass(cls):
        cls.area.cleanup()

    def observe(self, responses=None, scope=None, now=None, race=None):
        reader = FakeGet(responses if responses is not None else self.responses, race=race)
        result = GitHubCIObserver(self.repo, reader).observe(scope or self.scope, now=now or self.now)
        return result, reader.calls

    def test_observed_only_exact_existing_publication_shape(self):
        before = run(self.repo, "rev-parse", "HEAD")
        result, calls = self.observe()
        _validate_expected(result.publication)
        self.assertEqual(result.publication["ci"]["source_sha256"], self.scope.source_sha256)
        self.assertEqual(result.publication["ci"]["tested_sha"], self.scope.tested_sha)
        self.assertEqual(result.publication["head_sha"], self.scope.head_sha)
        self.assertEqual(result.evidence_sha256, sha(result.evidence_json))
        self.assertEqual(result.capture_archive, self.responses[self.zip_path])
        facts = json.loads(result.evidence_json)
        self.assertEqual(facts["selected_issuer"], "observer")
        self.assertEqual(facts["changed_paths"], ["fixture.txt"])
        self.assertFalse(result.receipt_issued)
        self.assertFalse(result.overall_approval)
        self.assertFalse(result.evidence_authenticated)
        self.assertEqual(calls.count(self.pr), 2)
        self.assertEqual(calls.count(self.attempt), 2)
        self.assertEqual(calls.count(self.zip_path), 1)
        self.assertEqual(run(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(run(self.repo, "status", "--porcelain"), "")

    def test_independent_identity_and_freshness_negatives(self):
        mutations = [
            ("repository ID", lambda r: r["repositories/101"].update(id=999)),
            ("owner ID", lambda r: r["repositories/101"]["owner"].update(id=999)),
            ("PR ID", lambda r: r[self.pr].update(id=997)),
            ("closed PR", lambda r: r[self.pr].update(state="closed")),
            ("fork", lambda r: r[self.pr]["head"].update(repo={"id": 998})),
            ("stale base tip", lambda r: r[self.prefix + "/git/ref/heads/main"]["object"].update(sha="0" * 40)),
            ("stale tested merge", lambda r: r[self.pr].update(merge_commit_sha="0" * 40)),
            ("latest attempt changed", lambda r: r[self.run_url].update(run_attempt=3)),
            ("attempt not successful", lambda r: r[self.attempt].update(conclusion="failure")),
            ("foreign run repo", lambda r: r[self.attempt].update(repository={"id": 998})),
            ("wrong workflow", lambda r: r[self.attempt].update(workflow_id=999)),
            ("workflow path", lambda r: r[self.prefix + "/actions/workflows/104"].update(path=".github/workflows/other.yml")),
            ("wrong PR run", lambda r: r[self.attempt].update(pull_requests=[{"id": 999, "number": 3}])),
            ("wrong workflow content", lambda r: r[self.contents].update(content=base64.b64encode(b"wrong").decode())),
            ("job failed", lambda r: r[self.jobs]["jobs"][0].update(conclusion="failure")),
            ("job wrong attempt", lambda r: r[self.jobs]["jobs"][0].update(run_attempt=1)),
            ("step skipped", lambda r: r[self.jobs]["jobs"][0]["steps"][2].update(conclusion="skipped")),
            ("step missing", lambda r: r[self.jobs]["jobs"][0]["steps"].pop()),
            ("step out of order", lambda r: r[self.jobs]["jobs"][0]["steps"][2].update(number=1)),
            ("incomplete pagination", lambda r: r[self.jobs].update(total_count=2)),
            ("artifact expired", lambda r: r[self.artifacts]["artifacts"][0].update(expired=True)),
            ("wrong artifact attempt", lambda r: r[self.artifacts]["artifacts"][0].update(name="pr-merge-105-1")),
            ("absent digest", lambda r: r[self.artifacts]["artifacts"][0].pop("digest")),
            ("foreign artifact", lambda r: r[self.artifacts]["artifacts"][0]["workflow_run"].update(repository_id=999)),
            ("late capture", lambda r: r[self.artifacts]["artifacts"][0].update(updated_at="2026-01-01T12:03:00Z")),
            ("archive mismatch", lambda r: r.update({self.zip_path: b"spoofed"})),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label):
                r = deepcopy(self.responses)
                mutate(r)
                with self.assertRaises(ObservationHeld):
                    self.observe(r)

    def altered_archive(self, capture, extra=None):
        r = deepcopy(self.responses)
        raw = archive(capture, extra)
        r[self.zip_path] = raw
        r[self.artifacts]["artifacts"][0].update(size_in_bytes=len(raw), digest="sha256:" + sha(raw))
        return r

    def test_capture_identity_and_zip_negatives_even_with_matching_provider_digest(self):
        for field, value in [("parents", list(reversed(self.capture["parents"]))),
                             ("run_attempt", 1), ("pull_id", 999), ("repository_id", 999),
                             ("tested_sha", "0" * 40), ("job", "other"), ("workflow_sha", "0" * 40), ("runner_os", "Windows"), ("runner_environment", "self-hosted")]:
            with self.subTest(field=field):
                changed = deepcopy(self.capture)
                changed[field] = value
                with self.assertRaisesRegex(ObservationHeld, "capture differs"):
                    self.observe(self.altered_archive(changed))
        for name in ["../outside", "surplus.txt", "pr-merge.json"]:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ObservationHeld, "capture archive"):
                    self.observe(self.altered_archive(self.capture, name))

    def test_real_ordered_git_parent_and_digest_negatives(self):
        for scope in [replace(self.scope, base_sha=self.scope.head_sha, head_sha=self.scope.base_sha),
                      replace(self.scope, source_sha256="0" * 64)]:
            reader = FakeGet(self.responses)
            with self.assertRaises(ObservationHeld):
                GitHubCIObserver(self.repo, reader).observe(scope, now=self.now)
            self.assertEqual(reader.calls, [])

    def test_rerun_and_ref_race_rejected_before_observation_return(self):
        with self.assertRaises(ObservationHeld):
            self.observe(race=self.pr)
        with self.assertRaises(ObservationHeld):
            self.observe(now=datetime(2026, 1, 3, 12, 6, tzinfo=timezone.utc))

    def test_stage_and_ref_downgrade_rejected_in_host_scope(self):
        for changes in ({"stage": "release"}, {"head_ref": "work/../main"},
                        {"required_steps": ("Require checks", "Upload test merge evidence", "Record the checked-out test merge")}):
            with self.subTest(changes=changes):
                with self.assertRaises(ObservationHeld):
                    replace(self.scope, **changes)

    def test_native_actual_soft_fail_workflow_is_not_supported(self):
        repo, scope, _, data = fixture(self.area.name, soft=True)
        with self.assertRaisesRegex(ObservationHeld, "soft-failing workflow"):
            GitHubCIObserver(repo, FakeGet(data)).observe(scope, now=self.now)

    def test_all_pages_are_required_and_duplicate_rows_rejected(self):
        r = deepcopy(self.responses)
        row = deepcopy(r[self.jobs]["jobs"][0])
        row.update(id=209, name="other-not-selected")
        r[self.jobs]["total_count"] = 2
        next_page = self.jobs.replace("&page=1", "&page=2")
        r[next_page] = {"total_count": 2, "jobs": [row]}
        reader = FakeGet(r)
        with self.assertRaisesRegex(ObservationHeld, "exactly one actual job"):
            GitHubCIObserver(self.repo, reader).observe(self.scope, now=self.now)
        self.assertEqual(reader.calls.count(next_page), 1)
        self.assertNotIn(self.zip_path, reader.calls)
        row["id"] = 106
        with self.assertRaisesRegex(ObservationHeld, "duplicate"):
            self.observe(r)

    def test_other_job_on_same_page_cannot_supply_capture(self):
        for conclusion in ("success", "skipped", "failure"):
            with self.subTest(conclusion=conclusion):
                r = deepcopy(self.responses)
                row = deepcopy(r[self.jobs]["jobs"][0])
                row.update(id=209, name="unselected-producer", conclusion=conclusion)
                r[self.jobs]["jobs"].append(row)
                r[self.jobs]["total_count"] = 2
                reader = FakeGet(r)
                with self.assertRaisesRegex(ObservationHeld, "exactly one actual job"):
                    GitHubCIObserver(self.repo, reader).observe(self.scope, now=self.now)
                self.assertNotIn(self.zip_path, reader.calls)

    def test_job_appearing_on_second_live_read_is_held(self):
        class ChangedJobsGet(FakeGet):
            def get(inner, endpoint, limit):
                if endpoint == self.jobs and inner.calls.count(endpoint) == 1:
                    r = inner.responses[endpoint]
                    row = deepcopy(r["jobs"][0])
                    row.update(id=209, name="unselected-late-job")
                    r["jobs"].append(row)
                    r["total_count"] = 2
                return super().get(endpoint, limit)
        reader = ChangedJobsGet(self.responses)
        with self.assertRaisesRegex(ObservationHeld, "exactly one actual job"):
            GitHubCIObserver(self.repo, reader).observe(self.scope, now=self.now)
        self.assertEqual(reader.calls.count(self.jobs), 2)

    def test_duplicate_capture_json_field_rejected_with_matching_archive_digest(self):
        output = io.BytesIO()
        captured = json.dumps(self.capture)
        with zipfile.ZipFile(output, "w") as z:
            z.writestr("pr-merge.json", captured[:-1] + ',"run_id":105}')
        raw = output.getvalue()
        r = deepcopy(self.responses)
        r[self.zip_path] = raw
        r[self.artifacts]["artifacts"][0].update(size_in_bytes=len(raw), digest="sha256:" + sha(raw))
        with self.assertRaisesRegex(ObservationHeld, "invalid evidence JSON"):
            self.observe(r)


    def test_transport_rejects_non_selected_network_descriptors_before_process(self):
        with tempfile.TemporaryDirectory() as d:
            dummy = Path(d).resolve() / "placeholder.exe"
            dummy.write_bytes(b"not executable")
            transport = GhGetTransport(dummy, "0" * 64)
            for path in ("https://example.invalid", "repos/fixture/project/../other", "repos/fixture/project#fragment"):
                with self.subTest(path=path):
                    with self.assertRaisesRegex(ObservationHeld, "GET descriptor"):
                        transport.get(path, 10)
            with self.assertRaisesRegex(ObservationHeld, "GET unavailable"):
                transport.get("repositories/101", 10)


if __name__ == "__main__":
    unittest.main()
