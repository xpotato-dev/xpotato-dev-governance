"""Durable production invariants use real databases, contention and process death.

The trusted callbacks below are explicitly fixture authorities.  Separate host
integration tests authenticate real policy principals and receipt signatures;
no successful fixture worker exit is treated as product acceptance.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from devgov.production import ProductionStore
from devgov.production_schema import validate_problem
from devgov.scheduling import build_schedule


NOW = 1000
SOURCE = "a" * 64


def order(identifier="order"):
    return {"id": identifier, "target_id": identifier, "revision": "source-r1",
            "scope_version": "scope-1", "source_sha256": SOURCE, "required_ids": ["criterion"],
            "priority": 1, "due_at": NOW + 500, "created_at": NOW - 10,
            "released_at": None, "accepted_at": None, "implementers": ["worker"]}


def operation(identifier="work", *, owner="order", duration=5, phase="implement", resource="worker",
              actor="worker", depends=()):
    return {"id": identifier, "order_id": owner, "requirement_ids": ["criterion"],
            "phase": phase, "state": "pending", "task_family": phase, "not_before": NOW,
            "depends_on": [{"operation_id": predecessor, "event": event} for predecessor, event in depends],
            "produces": ["independent_acceptance" if phase in {"review", "audit", "release"} else
                         "check_pass" if phase == "verify" else "artifact_ready"],
            "events": {}, "modes": [{"id": "mode", "actor": actor, "kind": "machine", "profile_id": "deterministic",
                "estimate_key": identifier, "duration_s": duration, "setup_s": 0, "demands": {resource: 1},
                "cost": 1, "eligible": True, "valid_until": None, "qualification_ref": None,
                "writes": False, "workspace_resource": None}]}


def problem(operations=None, orders=None, wip=2):
    return {"schema_version": 1, "id": "production-fixture", "revision": "scope-r1", "policy_snapshot": "policy-1",
            "now": NOW, "horizon_end": NOW + 1000,
            "policy": {"wip_limit": wip, "freeze_until": NOW, "dispatch_grace_s": 10},
            "orders": orders or [order()], "operations": operations or [operation()],
            "resources": [{"id": "worker", "kind": "renewable", "capacity": 1, "calendar": []},
                          {"id": "reviewer", "kind": "renewable", "capacity": 1, "calendar": []}],
            "reservations": [], "planning_packages": []}


def authorize(operation, mode, bindings):
    return {"allowed": True, "authority": "trusted-test-host"}


def evidence(*, actor="worker", event="artifact_ready", at=NOW + 5, source=SOURCE, expires=None):
    result = {"source_sha256": source, "evidence_ref": "authenticated-test:" + event,
              "observed_at": at, "actor": actor, "test_proof": "trusted-test-oracle"}
    if expires is not None:
        result["expires_at"] = expires
    return result


def verify(event, observation, bindings):
    if observation.get("test_proof") != "trusted-test-oracle":
        raise ValueError("test authority rejected evidence")
    if observation["source_sha256"] != bindings["source_sha256"]:
        raise ValueError("test source differs")
    actor = observation["actor"]
    roles = {"reviewer": ["independent_reviewer"], "release": ["release_authority"]}.get(actor, [])
    return {"valid": True, "actor": actor, "roles": roles}


class ProductionStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "production.sqlite"
        self.store = ProductionStore(self.path)
        self.addCleanup(lambda: self.store.close() if self.store else None)

    def test_reopening_initialized_ledger_preserves_database_version(self):
        # An independent observer sees a commit on a real edit, not on opening a second writer.
        def version():
            return self.store.db.execute("PRAGMA data_version").fetchone()[0]
        before = version()
        with ProductionStore(self.path) as second:
            self.assertEqual(second.store_id, self.store.store_id)
            self.assertEqual(second.db.execute("PRAGMA synchronous").fetchone()[0], 2)
            self.assertEqual(version(), before)
            second.import_problem(problem())
            self.assertNotEqual(version(), before)

    def test_reopening_foreign_or_newer_ledger_does_not_change_its_header(self):
        app = self.store.db.execute("PRAGMA application_id").fetchone()[0]
        for name, app_id, version in [("foreign", 7, 1), ("future", app, 9), ("unclaimed", 0, 0)]:
            with self.subTest(name=name):
                path = Path(self.temp.name) / (name + ".sqlite")
                db = sqlite3.connect(path)
                try:
                    db.execute("CREATE TABLE unrelated (x)")
                    db.execute(f"PRAGMA application_id={app_id}")
                    db.execute(f"PRAGMA user_version={version}")
                    db.commit()
                finally:
                    db.close()
                prior = path.read_bytes()
                with self.assertRaises(ValueError):
                    ProductionStore(path)
                self.assertEqual(path.read_bytes(), prior)

    def test_empty_application_id_does_not_make_a_foreign_view_database_claimable(self):
        for name, ddl in [("view", "CREATE VIEW only_view AS SELECT 1"),
                          ("prefix", "CREATE TABLE sqliteExample (value)"),
                          ("version", "PRAGMA user_version=1")]:
            with self.subTest(name=name):
                path = Path(self.temp.name) / (name + ".db")
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute(ddl)
                before = path.read_bytes()
                with self.assertRaises(ValueError):
                    ProductionStore(path)
                self.assertEqual(path.read_bytes(), before)

    def test_first_writers_observe_one_complete_ledger(self):
        path = Path(self.temp.name) / "concurrent.sqlite"
        barrier = threading.Barrier(6, timeout=10)
        def open_one(_):
            barrier.wait()
            with ProductionStore(path) as store:
                mode = store.db.execute("PRAGMA journal_mode").fetchone()[0]
                self.assertEqual(mode, "wal")
                self.assertEqual(store.db.execute("PRAGMA synchronous").fetchone()[0], 2)
                self.assertEqual(store.db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                return store.store_id
        with ThreadPoolExecutor(max_workers=6) as pool:
            identities = list(pool.map(open_one, range(6)))
        self.assertEqual(len(set(identities)), 1)
        with ProductionStore(path, read_only=True) as store:
            self.assertEqual(store.store_id, identities[0])
            self.assertEqual(store.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_schema_initialization_rolls_back_as_a_unit(self):
        path = Path(self.temp.name) / "interrupted.sqlite"
        app = self.store.db.execute("PRAGMA application_id").fetchone()[0]
        # A malformed, explicitly marked older fixture will fail at metadata validation.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute(f"PRAGMA application_id={app}")
            db.execute("CREATE TABLE metadata (bad_column TEXT)")
        with self.assertRaises(sqlite3.DatabaseError):
            ProductionStore(path)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            objects = list(db.execute("SELECT name FROM sqlite_master WHERE type='table'"))
            self.assertEqual(objects, [("metadata",)])

    def test_external_monitor_uses_only_an_existing_ledger(self):
        self.install()
        def cli(action, *options, db=self.path, root=None):
            args = ["--root", str(root)] if root else []
            return subprocess.run([sys.executable, "-m", "devgov", *args, "production", action,
                                   "--program", "production-fixture", "--database", str(db), "--now", str(NOW), *options],
                                  cwd=self.temp.name, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
                                  capture_output=True, text=True, timeout=10)

        actions = ("status", "health", "snapshot", "events", "attempts", "outbox", "plans",
                   "forecasts", "commitments", "metrics", "basis")
        expected = {a: getattr(self.store, "planning_basis" if a == "basis" else a)(
            "production-fixture", **({"now": NOW} if a in ("status", "health") else {})) for a in actions}
        with self.store._transaction():  # A monitor must not need the writer lock.
            for action in actions:
                with self.subTest(action=action):
                    result = cli(action)
                    self.assertEqual(result.returncode, 1 if action == "health" else 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), expected[action])
        self.store.scan("production-fixture", NOW)
        self.assertEqual(cli("health").returncode, 0)
        path = self.path.parent / "absent" / "other.db"
        for action in ("status", "scan", "import", "run", "recover", "commit-plan", "commitment", "accept-order"):
            failure = cli(action, db=path)
            self.assertEqual(failure.returncode, 2, failure.stderr)
            self.assertIn("ledger" if action == "status" else "framework.json", failure.stderr)
        self.assertFalse(path.parent.exists())
        alias = self.path.with_suffix(".alias")
        alias.hardlink_to(self.path)
        result = cli("events", "--output", str(alias), root=Path(__file__).resolve().parents[1])
        self.assertEqual(result.returncode, 2)
        self.assertIn("overwrite production ledger", result.stderr)

    def install(self, p=None):
        self.store.import_problem(p or problem())
        return self.plan()

    def plan(self):
        p = self.store.snapshot("production-fixture")
        plan = build_schedule(p)
        self.store.commit_plan(p["id"], plan, expected_version=self.store.version(p["id"]))
        return plan

    def claim(self, identifier="work", actor="worker", now=NOW, request="request", lease=30):
        return self.store.claim("production-fixture", identifier, actor, now=now, lease_s=lease,
                                request_id=request, authorize=authorize)

    def finish(self, claim, *, at=NOW + 5, status="succeeded", stopped=True, events=None, verifier=verify):
        return self.store.finish(claim["attempt_id"], fence=claim["fence"], now=at,
            outcome={"status": status, "execution_stopped": stopped}, events=events, verify_evidence=verifier)

    def commitment_basis(self, *, commitment_id="baseline", existing=False, prepare=None):
        from devgov.forecast import forecast_completion
        if not existing:
            p = problem([operation("accept", phase="release", actor="release", resource="reviewer")])
            p["orders"][0]["acceptance_operation_id"] = "accept"
            if prepare is not None:
                prepare(p)
            self.store.import_problem(p)
        snapshot = self.store.snapshot("production-fixture")
        calibration = []
        for index in range(30):
            issued = 100 + index * 10
            calibration.append({"id": "previous-forecast-" + str(index), "outcome_id": "previous-delivery-" + str(index),
                "issued_at": issued, "observed_at": issued + 9, "actual_completion_at": issued + 6,
                "model_version": "fixture-model", "data_version": "fixture-observations", "scope_class": "small-release",
                "method": "sgs", "policy_snapshot": "policy-1", "task_families": ["release"],
                "profile_ids": ["deterministic"], "forecast_source_sha256": SOURCE, "outcome_source_sha256": SOURCE,
                "forecast_scope_version": "old-scope", "outcome_scope_version": "old-scope", "training_observation_ids": [],
                "training_cutoff_at": issued - 1, "quantiles": {"0.5": issued + 4, "0.9": issued + 10},
                "evidence_ref": "explicit-synthetic-held-out:" + str(index)})
        data = {"schema_version": 1, "model_version": "fixture-model", "data_version": "fixture-observations",
                "scope_class": "small-release", "observations": [{"id": "fixture-duration-" + str(i),
                    "estimate_key": "accept", "task_family": "release", "profile_id": "deterministic",
                    "scope_class": "small-release", "duration_s": 5, "outcome": "accepted", "observed_at": NOW - 1,
                    "evidence_ref": "explicit-synthetic-observation:" + str(i)} for i in range(30)],
                "scenarios": [], "shared_risks": [], "calibration_records": calibration}
        report = forecast_completion(snapshot, data, simulations=40, seed=3)
        plan = build_schedule(snapshot)
        self.store.commit_plan(snapshot["id"], plan, expected_version=self.store.version(snapshot["id"]))
        self.store.record_forecast(snapshot["id"], report)
        return {"id": commitment_id, "order_id": "order", "plan_id": plan["id"], "forecast_id": report["id"],
                "due_at": NOW + 100, "authorizer": "governance", "risk_rule": "synthetic-conditional-probability",
                "min_probability": 0.9, "revision": "source-r1", "scope_version": "scope-1",
                "source_sha256": SOURCE, "policy_snapshot": "policy-1"}

    def test_complete_backlog_survives_restart_without_display_limit(self):
        p = problem([operation("op-" + str(i), duration=1) for i in range(125)])
        self.install(p)
        before = self.store.status(p["id"])
        self.store.close()
        self.store = ProductionStore(self.path)
        after = self.store.status(p["id"])
        self.assertEqual(before, after)
        self.assertEqual(after["operation_count"], 125)
        self.assertEqual(len(after["backlog"]), 125)
        self.assertFalse(after["program_completion_authorized"])

    def test_registered_operation_and_required_scope_cannot_disappear(self):
        self.install(problem([operation("a"), operation("b")]))
        p = self.store.snapshot("production-fixture")
        p["operations"].pop()
        p["reservations"] = []
        with self.assertRaisesRegex(ValueError, "cannot disappear"):
            self.store.import_problem(p)
        self.assertEqual(self.store.status(p["id"])["operation_count"], 2)

    def test_plan_and_reservations_commit_atomically_and_cas_loser_refreshes(self):
        self.store.import_problem(problem())
        p = self.store.snapshot("production-fixture")
        plan = build_schedule(p)
        version = self.store.version(p["id"])
        def commit(_):
            with ProductionStore(self.path) as other:
                try:
                    return other.commit_plan(p["id"], plan, expected_version=version)["plan_id"]
                except ValueError as exc:
                    return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(commit, range(2)))
        self.assertEqual(results.count(plan["id"]), 1)
        self.assertEqual(len(self.store.plans(p["id"])), 1)
        self.assertEqual(len(self.store.snapshot(p["id"])["reservations"]), 1)
        self.assertTrue(any("stale" in result for result in results))

    def test_invalid_plan_leaves_no_partial_reservations(self):
        self.store.import_problem(problem())
        p = self.store.snapshot("production-fixture")
        plan = build_schedule(p)
        plan["reservations"][0]["actor"] = "intruder"
        with self.assertRaisesRegex(ValueError, "unverified"):
            self.store.commit_plan(p["id"], plan, expected_version=1)
        self.assertEqual(self.store.plans(p["id"]), [])
        self.assertEqual(self.store.snapshot(p["id"])["reservations"], [])
        self.assertEqual(self.store.version(p["id"]), 1)

    def test_exactly_one_contending_claim_persists_intent_before_external_send(self):
        self.install()
        def claim(index):
            with ProductionStore(self.path) as other:
                return other.claim("production-fixture", "work", "worker", now=NOW, lease_s=30,
                    request_id="request-" + str(index), authorize=authorize)
        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(claim, range(4)))
        self.assertEqual(sum(claim["claimed"] for claim in claims), 1)
        self.assertEqual(len(self.store.attempts("production-fixture")), 1)
        self.assertEqual(self.store.outbox("production-fixture")[0]["status"], "intent")

    def test_duplicate_request_never_authorizes_second_send(self):
        self.install()
        first = self.claim()
        replay = self.claim()
        self.assertEqual(first["attempt_id"], replay["attempt_id"])
        self.assertFalse(replay["claimed"])
        self.assertFalse(replay["dispatch_allowed"])
        with self.assertRaisesRegex(ValueError, "another execution"):
            self.claim(actor="other")

    def test_planning_eligibility_never_substitutes_for_authorization(self):
        self.install()
        with self.assertRaisesRegex(ValueError, "authorization callback"):
            self.store.claim("production-fixture", "work", "worker", now=NOW, lease_s=10, request_id="no-authority", authorize=None)
        denied = self.store.claim("production-fixture", "work", "worker", now=NOW, lease_s=10,
            request_id="denied", authorize=lambda *args: {"allowed": False, "reason": "expired grant"})
        self.assertEqual(denied["reason"], "expired grant")
        self.assertEqual(self.store.attempts("production-fixture"), [])

    def test_callback_bindings_include_complete_execution_identity_and_future_implementers(self):
        p = problem([operation(), operation("review", phase="review", resource="reviewer", actor="reviewer",
                                        depends=[("work", "artifact_ready")])])
        self.install(p)
        captured = []
        def inspect(op, mode, binding):
            captured.append(binding)
            binding["source_sha256"] = "0" * 64
            return {"allowed": True}
        claim = self.store.claim(p["id"], "work", "worker", now=NOW, lease_s=10, request_id="bound", authorize=inspect)
        self.assertEqual(claim["source_sha256"], SOURCE)
        self.assertTrue({"source_sha256", "revision", "scope_version", "target_id", "policy_snapshot", "attempt_id",
                         "request_id", "fence", "plan_id", "mode_id", "demands", "implementers"} <= captured[0].keys())
        self.assertIn("worker", claim["bindings"]["implementers"])

    def test_review_dependency_releases_on_artifact_not_its_future_acceptance(self):
        self.install(problem([operation(), operation("review", phase="review", resource="reviewer", actor="reviewer",
            depends=[("work", "artifact_ready")])]))
        early = self.claim("review", "reviewer", now=NOW + 5, request="review-early")
        self.assertIn("artifact_ready", early["reason"])
        claim = self.claim()
        self.finish(claim, events={"artifact_ready": evidence()})
        review = self.claim("review", "reviewer", now=NOW + 5, request="review")
        self.assertTrue(review["claimed"])
        self.assertEqual(review["operation"]["depends_on"][0]["event"], "artifact_ready")

    def test_worker_success_without_authenticated_outputs_remains_open(self):
        self.install()
        claim = self.claim()
        result = self.finish(claim)
        self.assertEqual(result["operation_state"], "blocked")
        self.assertEqual(self.store.snapshot("production-fixture")["operations"][0]["events"], {})
        self.assertFalse(result["program_completion_authorized"])

    def test_false_or_forged_evidence_cannot_become_acceptance(self):
        self.install()
        claim = self.claim()
        forged = evidence(actor="reviewer")
        result = self.finish(claim, events={"artifact_ready": forged})
        self.assertEqual(result["operation_state"], "blocked")
        self.assertIn("actor differs", result["evidence_errors"][0]["reason"])
        self.assertEqual(self.store.metrics("production-fixture")["accepted_orders"], 0)

    def test_foreign_source_evidence_is_retained_as_rejected_and_stopped_capacity_released(self):
        self.install()
        claim = self.claim()
        result = self.finish(claim, events={"artifact_ready": evidence(source="b" * 64)})
        self.assertEqual(result["operation_state"], "blocked")
        self.assertEqual(result["evidence"]["submitted"]["artifact_ready"]["source_sha256"], "b" * 64)
        self.assertEqual(self.store.snapshot("production-fixture")["reservations"], [])

    def test_lease_expiry_holds_capacity_and_old_fence_cannot_finish(self):
        self.install(problem([operation("a"), operation("b")]))
        claim = self.claim("a", lease=2)
        self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW)
        self.store.scan("production-fixture", NOW + 10)
        status = self.store.status("production-fixture")
        self.assertEqual(status["state_counts"]["uncertain_execution"], 1)
        denied = self.claim("b", now=NOW + 10, request="b")
        self.assertFalse(denied["claimed"])
        self.assertIn("live capacity", denied["reason"])
        self.assertGreater(denied["next_wakeup_at"], NOW + 10)
        with self.assertRaisesRegex(ValueError, "fenced"):
            self.store.finish(claim["attempt_id"], fence=claim["fence"] + 1, now=NOW + 10,
                outcome={"status": "succeeded", "execution_stopped": True})
        self.assertTrue(self.store.health("production-fixture", NOW + 10)["uncertain_execution"])

    def test_running_work_overrun_keeps_capacity_before_lease_expires(self):
        self.install(problem([operation("a", duration=1), operation("b", duration=1)]))
        claim = self.claim("a", lease=100)
        self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW)
        self.store.acknowledge(claim["attempt_id"], fence=claim["fence"], now=NOW, executor_ref="process:1")
        denied = self.claim("b", now=NOW + 2, request="b")
        self.assertFalse(denied["claimed"])
        self.assertIn("live capacity", denied["reason"])
        snapshot = self.store.snapshot("production-fixture")
        self.assertEqual(next(item for item in snapshot["reservations"] if item["operation_id"] == "a")["end"], snapshot["horizon_end"])

    def test_late_nonpreemptible_start_cannot_break_future_reservation(self):
        self.install(problem([operation("a", duration=4), operation("b", duration=1)]))
        plan = self.store.plans("production-fixture")[-1]
        first = min(plan["reservations"], key=lambda row: row["start"])
        denied = self.claim(first["operation_id"], now=first["start"] + 1)
        self.assertFalse(denied["claimed"])
        self.assertIn("protected reservation", denied["reason"])
        stored = next(item for item in self.store.status("production-fixture")["backlog"]
                      if item["operation_id"] == first["operation_id"])
        self.assertEqual(stored["reason"], denied["reason"])

    def test_delayed_claim_cannot_outlive_its_qualification(self):
        p = problem()
        p["operations"][0]["modes"][0]["valid_until"] = NOW + 5
        self.install(p)
        result = self.claim(now=NOW + 1)
        self.assertFalse(result["claimed"])
        self.assertIn("qualification expires", result["reason"])
        self.assertEqual(self.store.attempts(p["id"]), [])

    def test_delayed_submission_rechecks_future_frozen_reservation(self):
        p = problem([operation("a", duration=4), operation("b", duration=1)])
        p["policy"]["freeze_until"] = NOW + 10
        self.install(p)
        claim = self.claim("a")
        with self.assertRaisesRegex(ValueError, "protected reservation"):
            self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 2)
        self.assertEqual(self.store.outbox(p["id"])[0]["status"], "intent")
        self.assertIsNone(self.store.attempts(p["id"])[0]["sent_at"])

    def test_submission_clock_boundary_replans_dependent_work_and_advances_source(self):
        p = problem([operation(duration=1),
                     operation("a", duration=1, phase="verify", depends=[("work", "artifact_ready")]),
                     operation("b", duration=1, phase="verify", depends=[("work", "artifact_ready")]),
                     operation("review", duration=1, phase="review", resource="reviewer", actor="reviewer",
                               depends=[("a", "check_pass"), ("b", "check_pass")]),
                     operation("unrelated", duration=1, resource="reviewer")])
        p["resources"][0]["capacity"] = 2
        p["resources"].append({"id": "workspace", "kind": "renewable", "capacity": 1})
        p["operations"][0]["modes"][0].update(writes=True, workspace_resource="workspace")
        p["operations"][0]["modes"][0]["demands"]["workspace"] = 1
        plan = self.install(p)
        claim = self.claim()
        before = {row["operation_id"]: dict(row) for row in self.store._reservations(p["id"])}
        submitted = self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 1)
        self.assertEqual((submitted["attempt_id"], submitted["fence"], submitted["sent_at"]),
                         (claim["attempt_id"], claim["fence"], NOW + 1))
        self.assertEqual(len(self.store.attempts(p["id"])), 1)
        self.assertIsNone(self.store.status(p["id"])["active_plan_id"])
        retained = {row["operation_id"]: dict(row) for row in self.store._reservations(p["id"])}
        self.assertEqual(set(retained), {"work", "unrelated"})
        self.assertEqual(retained["unrelated"], before["unrelated"])
        disruption = next(event for event in self.store.events(p["id"])
                          if event["kind"] == "dependent_reservations_released_before_submission")
        self.assertEqual(disruption["payload"]["operation_ids"], ["a", "b", "review"])
        self.assertEqual(disruption["payload"]["reservation_ids"],
                         [before[identifier]["id"] for identifier in ["a", "b", "review"]])
        self.assertEqual(disruption["payload"]["invalidated_plan_id"], plan["id"])
        self.assertEqual(self.claim("unrelated", now=NOW + 1, request="unrelated")["reason"],
                         "stale_plan_requires_replan")
        result = self.store.finish(claim["attempt_id"], fence=claim["fence"], now=NOW + 2,
            outcome={"status": "succeeded", "execution_stopped": True, "source_after": "b" * 64},
            events={"artifact_ready": evidence(source="b" * 64, at=NOW + 2)}, verify_evidence=verify)
        self.assertEqual(result["operation_state"], "done")
        self.assertEqual(self.store.snapshot(p["id"])["orders"][0]["source_sha256"], "b" * 64)
        self.assertEqual(self.claim("a", now=NOW + 2, request="before-replan")["reason"],
                         "no_committed_reservation")
        self.plan()
        followup = self.claim("a", now=NOW + 2, request="after-replan")
        self.assertTrue(followup["claimed"])
        self.assertEqual(followup["source_sha256"], "b" * 64)
        self.assertIsNone(self.store.snapshot(p["id"])["orders"][0]["accepted_at"])
        self.assertEqual(len(self.store.attempts(p["id"], operation_id="work")), 1)

    def test_dependent_retirement_rolls_back_when_foreign_capacity_still_conflicts(self):
        p = problem([operation(duration=2),
                     operation("dependent", duration=1, depends=[("work", "artifact_ready")])])
        p["resources"].append({"id": "shared", "kind": "renewable", "capacity": 1})
        p["operations"][0]["modes"][0]["demands"]["shared"] = 1
        self.install(p)
        foreign = problem([operation("foreign", duration=2, resource="shared")])
        foreign["id"] = "another-program"
        foreign["orders"][0]["target_id"] = "another-target"
        foreign["operations"][0]["not_before"] = NOW + 2
        foreign["resources"].append({"id": "shared", "kind": "renewable", "capacity": 1})
        self.store.import_problem(foreign)
        snapshot = self.store.snapshot(foreign["id"])
        self.store.commit_plan(foreign["id"], build_schedule(snapshot),
                               expected_version=self.store.version(foreign["id"]))
        claim = self.claim()
        before = [dict(row) for row in self.store._reservations()]
        status = self.store.status(p["id"])
        events = self.store.events(p["id"])
        foreign_status = self.store.status(foreign["id"])
        with self.assertRaisesRegex(ValueError, "protected reservation conflict: shared"):
            self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 1)
        self.assertEqual([dict(row) for row in self.store._reservations()], before)
        self.assertEqual(self.store.status(p["id"]), status)
        self.assertEqual(self.store.status(foreign["id"]), foreign_status)
        self.assertEqual(self.store.events(p["id"]), events)
        self.assertEqual(self.store.outbox(p["id"])[0]["status"], "intent")
        self.assertIsNone(self.store.attempts(p["id"])[0]["sent_at"])

    def test_imported_scope_needs_new_verified_plan_even_when_frozen_hold_survives(self):
        p = problem()
        p["policy"]["freeze_until"] = NOW + 10
        self.install(p)
        changed = self.store.snapshot(p["id"])
        changed["revision"] = "new-input-version"
        self.store.import_problem(changed)
        self.assertEqual(len(self.store.snapshot(p["id"])["reservations"]), 1)
        self.assertIsNone(self.store.status(p["id"])["active_plan_id"])
        claim = self.claim()
        self.assertFalse(claim["claimed"])
        self.assertEqual(claim["reason"], "stale_plan_requires_replan")

    def test_resubmission_rechecks_current_implementer_set(self):
        p = problem([operation("review", phase="review", actor="reviewer", resource="reviewer")])
        self.install(p)
        claim = self.claim("review", "reviewer")
        self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW)
        changed = self.store.snapshot(p["id"])
        changed["orders"][0]["implementers"].append("reviewer")
        self.store.import_problem(changed)
        result = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 1,
            observation={"state": "not_found"}, idempotent=True, authorize=authorize)
        self.assertEqual(result["action"], "quarantine")

    def test_delayed_send_and_resubmission_keep_actual_rolling_window_charges(self):
        p = problem([operation(duration=1)])
        p["resources"].append({"id": "api", "kind": "quota", "capacity": 1, "window_s": 10})
        p["operations"][0]["modes"][0]["demands"]["api"] = 1
        self.install(p)
        claim = self.claim()
        self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 1)
        claim = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 10,
            observation={"state": "not_found"}, idempotent=True, authorize=authorize)
        with self.assertRaisesRegex(ValueError, "quota exhausted"):
            self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 10)
        self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 11)
        self.finish(claim, at=NOW + 12, events={"artifact_ready": evidence(at=NOW + 12)})
        resource = next(item for item in self.store.snapshot(p["id"])["resources"] if item["id"] == "api")
        self.assertEqual(resource["charges"], [{"at": NOW + 1, "amount": 1}, {"at": NOW + 11, "amount": 1}])

    def test_delayed_send_checks_quota_calendar_reduction_between_request_times(self):
        p = problem([operation(duration=1)])
        p["resources"].append({"id": "api", "kind": "quota", "capacity": 1, "window_s": 10,
            "calendar": [{"start": NOW + 12, "end": NOW + 13, "capacity": 0}]})
        p["operations"][0]["modes"][0]["demands"]["api"] = 1
        self.install(p)
        claim = self.claim()
        with self.assertRaisesRegex(ValueError, "rolling quota"):
            self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 3)

    def test_frozen_recovery_is_authorized_atomic_and_cannot_release_live_execution(self):
        p = problem([operation("a"), operation("b", resource="reviewer")])
        p["policy"]["freeze_until"] = NOW + 10
        self.install(p)
        self.claim("a")
        with self.assertRaisesRegex(ValueError, "live execution"):
            self.store.release_reservations(p["id"], ["b", "a"], now=NOW,
                reason="provider capacity loss", authorize=authorize)
        self.assertEqual(len(self.store.snapshot(p["id"])["reservations"]), 2)
        with self.assertRaisesRegex(ValueError, "authority denied"):
            self.store.release_reservations(p["id"], ["b"], now=NOW,
                reason="provider capacity loss", authorize=lambda *args: False)
        self.assertEqual(len(self.store.snapshot(p["id"])["reservations"]), 2)
        result = self.store.release_reservations(p["id"], ["b"], now=NOW,
            reason="provider capacity loss", authorize=authorize)
        self.assertTrue(result["replan_required"])
        self.assertEqual([item["operation_id"] for item in self.store.snapshot(p["id"])["reservations"]], ["a"])
        self.assertEqual(self.store.events(p["id"])[-1]["payload"]["reason"], "provider capacity loss")

    def test_minor_estimate_change_cannot_silently_move_frozen_reservation(self):
        p = problem()
        p["policy"]["freeze_until"] = NOW + 10
        self.install(p)
        changed = self.store.snapshot(p["id"])
        changed["operations"][0]["modes"][0]["duration_s"] += 1
        with self.assertRaisesRegex(ValueError, "frozen reservation"):
            self.store.import_problem(changed)
        self.assertEqual(self.store.snapshot(p["id"])["operations"][0]["modes"][0]["duration_s"], 5)

    def test_success_and_timeout_without_confirmed_stop_stay_uncertain(self):
        self.install()
        claim = self.claim()
        result = self.finish(claim, stopped=False)
        self.assertEqual(result["status"], "uncertain_execution")
        self.assertEqual(self.store.snapshot("production-fixture")["reservations"][0]["state"], "uncertain_execution")
        result = self.finish(claim, status="timed_out", stopped=False)
        self.assertEqual(result["status"], "uncertain_execution")
        result = self.finish(claim, status="timed_out", stopped=True)
        self.assertEqual(result["status"], "finished")
        self.assertEqual(self.store.snapshot("production-fixture")["reservations"], [])

    def test_recovery_not_found_is_not_proof_of_nonexecution(self):
        self.install()
        claim = self.claim()
        self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW)
        recovered = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 1, observation={"state": "not_found"})
        self.assertEqual(recovered["action"], "quarantine")
        with self.assertRaisesRegex(ValueError, "cannot be submitted"):
            self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 1)
        partial = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 2,
            observation={"state": "not_executed", "definitive": True})
        self.assertEqual(partial["action"], "quarantine")
        safe = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 3,
            observation={"state": "not_executed", "definitive": True, "prevents_late_execution": True}, authorize=authorize)
        self.assertEqual(safe["action"], "resubmit")
        self.assertEqual(safe["request_id"], claim["request_id"])

    def test_idempotent_recovery_reuses_stable_request_and_attempt(self):
        self.install()
        claim = self.claim()
        self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW)
        recovered = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 10,
            observation={"state": "not_found"}, idempotent=True, authorize=authorize)
        self.assertEqual(recovered["action"], "resubmit")
        self.assertEqual((recovered["request_id"], recovered["attempt_id"]), (claim["request_id"], claim["attempt_id"]))
        self.assertGreater(recovered["fence"], claim["fence"])
        self.store.mark_dispatched(claim["attempt_id"], fence=recovered["fence"], now=NOW + 10)
        self.assertEqual(len(self.store.attempts("production-fixture")), 1)

    def test_recovered_submission_rejects_old_callbacks_and_binds_new_executor(self):
        self.install()
        original = self.claim()
        self.store.mark_dispatched(original["attempt_id"], fence=original["fence"], now=NOW)
        self.store.acknowledge(original["attempt_id"], fence=original["fence"], now=NOW,
                               executor_ref="process:original")
        approved_bindings = []
        def authorize_recovery(op, mode, binding):
            approved_bindings.append(binding)
            return {"allowed": True, "grant_ref": "new-submission-authorization"}
        recovered = self.store.recover_execution(original["attempt_id"], fence=original["fence"], now=NOW + 1,
            observation={"state": "terminated", "definitive": True, "prevents_late_execution": True,
                         "executor_ref": "process:original"}, authorize=authorize_recovery)
        self.assertEqual(recovered["action"], "resubmit")
        self.assertGreater(recovered["fence"], original["fence"])
        self.assertEqual(recovered["bindings"]["fence"], recovered["fence"])
        self.assertEqual(approved_bindings[0]["fence"], recovered["fence"])
        self.assertIsNone(recovered["executor_ref"])
        self.assertIsNone(recovered["started_at"])
        self.assertIsNone(recovered["sent_at"])
        self.assertIsNone(self.store.outbox("production-fixture")[0]["acknowledged_at"])
        self.store.close()
        self.store = ProductionStore(self.path)
        self.store.mark_dispatched(recovered["attempt_id"], fence=recovered["fence"], now=NOW + 2)
        stale_calls = [
            lambda: self.store.finish(original["attempt_id"], fence=original["fence"], now=NOW + 3,
                outcome={"status": "failed", "execution_stopped": True, "observation_ref": "termination-of-process:original"}),
            lambda: self.store.acknowledge(original["attempt_id"], fence=original["fence"], now=NOW + 3,
                executor_ref="process:original"),
            lambda: self.store.heartbeat(original["attempt_id"], fence=original["fence"], now=NOW + 3, lease_s=30)]
        for call in stale_calls:
            with self.assertRaisesRegex(ValueError, "fenced"):
                call()
        for state in ("running", "complete", "not_found", "not_executed", "terminated"):
            with self.subTest(stale_observation=state), self.assertRaisesRegex(ValueError, "fenced"):
                self.store.recover_execution(original["attempt_id"], fence=original["fence"], now=NOW + 3,
                    observation={"state": state, "executor_ref": "process:original", "definitive": True,
                        "prevents_late_execution": True, "outcome": {"status": "failed", "execution_stopped": True}},
                    idempotent=True, authorize=authorize)
        self.assertEqual(len(self.store.snapshot("production-fixture")["reservations"]), 1)
        self.assertEqual(self.store.attempts("production-fixture")[0]["status"], "sending")
        current = self.store.acknowledge(recovered["attempt_id"], fence=recovered["fence"], now=NOW + 3,
                                         executor_ref="process:replacement")
        reattached = self.store.recover_execution(current["attempt_id"], fence=current["fence"], now=NOW + 4,
            observation={"state": "running", "executor_ref": "process:replacement"})
        self.assertEqual(reattached["action"], "reattach")
        self.assertEqual((reattached["fence"], reattached["executor_ref"]),
                         (current["fence"], "process:replacement"))
        result = self.finish(current, at=NOW + 5, events={"artifact_ready": evidence()})
        self.assertEqual(result["operation_state"], "done")
        self.assertEqual(self.store.snapshot("production-fixture")["reservations"], [])
        history = [event for event in self.store.events("production-fixture")
                   if event["kind"] == "execution_submission_superseded"]
        self.assertEqual(history[0]["payload"]["previous_submission"]["executor_ref"], "process:original")
        self.assertEqual(history[0]["payload"]["previous_submission"]["fence"], original["fence"])

    def test_concurrent_recovery_observations_can_only_create_one_new_submission(self):
        self.install()
        original = self.claim()
        self.store.mark_dispatched(original["attempt_id"], fence=original["fence"], now=NOW)
        def recover(_):
            with ProductionStore(self.path) as other:
                try:
                    return other.recover_execution(original["attempt_id"], fence=original["fence"], now=NOW + 1,
                        observation={"state": "not_found"}, idempotent=True, authorize=authorize)
                except ValueError as exc:
                    return {"error": str(exc)}
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(recover, range(2)))
        self.assertEqual(sum(result.get("action") == "resubmit" for result in results), 1)
        self.assertEqual(sum("fenced" in result.get("error", "") for result in results), 1)
        self.assertEqual(self.store.attempts("production-fixture")[0]["fence"], original["fence"] + 1)

    def test_resubmission_needs_current_authority_and_submission_rechecks_source(self):
        self.install()
        claim = self.claim()
        no_permission = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 1,
            observation={"state": "not_found"}, idempotent=True)
        self.assertEqual(no_permission["action"], "quarantine")
        permitted = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 2,
            observation={"state": "not_found"}, idempotent=True, authorize=authorize)
        self.assertEqual(permitted["action"], "resubmit")
        claim = permitted
        changed = self.store.snapshot("production-fixture")
        changed["orders"][0]["source_sha256"] = "b" * 64
        self.store.import_problem(changed)
        with self.assertRaisesRegex(ValueError, "binding changed"):
            self.store.mark_dispatched(claim["attempt_id"], fence=claim["fence"], now=NOW + 2)
        stale = self.store.recover_execution(claim["attempt_id"], fence=claim["fence"], now=NOW + 3,
            observation={"state": "not_found"}, idempotent=True, authorize=authorize)
        self.assertEqual(stale["action"], "quarantine")

    def test_real_crash_after_external_effect_before_ack_keeps_one_effect(self):
        self.install()
        effect = Path(self.temp.name) / "external-effect.txt"
        script = "\n".join([
            "import os,sys", "from pathlib import Path", "from devgov.production import ProductionStore",
            "store=ProductionStore(sys.argv[1])",
            "claim=store.claim('production-fixture','work','worker',now=1000,lease_s=10,request_id='crash-request',authorize=lambda *args: True)",
            "store.mark_dispatched(claim['attempt_id'],fence=claim['fence'],now=1000)",
            "Path(sys.argv[2]).write_text(claim['request_id'])", "os._exit(73)"])
        process = subprocess.run([sys.executable, "-c", script, str(self.path), str(effect)], capture_output=True, timeout=10)
        self.assertEqual(process.returncode, 73, process.stderr.decode())
        self.store.close()
        self.store = ProductionStore(self.path)
        attempt = self.store.attempts("production-fixture")[0]
        self.assertEqual(attempt["status"], "sending")
        self.assertEqual(effect.read_text(), "crash-request")
        replay = self.claim(request="crash-request")
        self.assertFalse(replay["dispatch_allowed"])
        known = self.store.recover_execution(attempt["attempt_id"], fence=attempt["fence"], now=NOW + 1,
            observation={"state": "running", "executor_ref": "external:crash-request"})
        self.assertEqual(known["action"], "reattach")
        self.assertEqual(len(self.store.attempts("production-fixture")), 1)
        result = self.store.recover_execution(attempt["attempt_id"], fence=attempt["fence"], now=NOW + 5,
            observation={"state": "complete", "outcome": {"status": "succeeded", "execution_stopped": True},
                         "events": {"artifact_ready": evidence()}}, verify_evidence=verify)
        self.assertEqual(result["action"], "finished")
        self.assertEqual(effect.read_text(), "crash-request")

    def test_failed_attempts_keep_consumable_usage_across_retry_restart_and_reimport(self):
        p = problem()
        p["resources"].append({"id": "budget", "kind": "consumable", "capacity": 2})
        p["operations"][0]["modes"][0]["demands"]["budget"] = 1
        self.install(p)
        first = self.claim()
        self.finish(first, status="failed")
        self.store.retry_operation(p["id"], "work", now=NOW + 5, authorize=authorize, reason="transient fixture failure")
        self.plan()
        second = self.claim(now=NOW + 5, request="retry")
        self.finish(second, at=NOW + 10, status="timed_out")
        snapshot = self.store.snapshot(p["id"])
        budget = next(resource for resource in snapshot["resources"] if resource["id"] == "budget")
        self.assertEqual(budget["consumed"], 2)
        self.store.import_problem(snapshot)
        self.assertEqual(next(resource for resource in self.store.snapshot(p["id"])["resources"] if resource["id"] == "budget")["consumed"], 2)
        with self.assertRaisesRegex(ValueError, "retry limit"):
            self.store.retry_operation(p["id"], "work", now=NOW + 11, authorize=authorize, reason="too many")
        self.assertEqual(len(self.store.attempts(p["id"])), 2)
        self.assertEqual(self.store.metrics(p["id"])["failed_attempts"], 2)

    def test_completed_quota_charge_survives_replan_until_rolling_window_expires(self):
        p = problem([operation("a", duration=1), operation("b", duration=1)])
        p["resources"].append({"id": "api", "kind": "quota", "capacity": 1, "window_s": 10})
        for op in p["operations"]:
            op["modes"][0]["demands"]["api"] = 1
        self.install(p)
        claim = self.claim("a")
        self.finish(claim, at=NOW + 1, events={"artifact_ready": evidence(at=NOW + 1)})
        snapshot = self.store.snapshot(p["id"])
        self.assertEqual(next(resource for resource in snapshot["resources"] if resource["id"] == "api")["charges"], [{"at": NOW, "amount": 1}])
        planned = self.plan()
        self.assertEqual(planned["reservations"][0]["start"], NOW + 10)
        self.assertTrue(self.claim("b", now=NOW + 10, request="b")["claimed"])

    def test_source_change_reopens_verification_and_keeps_attempt_history(self):
        self.install(problem([operation(phase="verify")]))
        claim = self.claim()
        self.finish(claim, events={"check_pass": evidence(event="check_pass")})
        p = self.store.snapshot("production-fixture")
        p["orders"][0].update(source_sha256="b" * 64, revision="source-r2")
        self.store.import_problem(p)
        snapshot = self.store.snapshot(p["id"])
        self.assertEqual(snapshot["operations"][0]["state"], "pending")
        self.assertEqual(snapshot["operations"][0]["events"], {})
        self.assertEqual(self.store.attempts(p["id"])[0]["evidence"]["accepted"]["check_pass"]["source_sha256"], SOURCE)

    def test_stopped_authenticated_writer_advances_source_and_releases_followup_verification(self):
        p = problem([operation(), operation("verify", phase="verify", depends=[("work", "artifact_ready")])])
        p["resources"].append({"id": "workspace", "kind": "renewable", "capacity": 1})
        p["operations"][0]["modes"][0].update(writes=True, workspace_resource="workspace")
        p["operations"][0]["modes"][0]["demands"]["workspace"] = 1
        self.install(p)
        claim = self.claim()
        result = self.store.finish(claim["attempt_id"], fence=claim["fence"], now=NOW + 5,
            outcome={"status": "succeeded", "execution_stopped": True, "source_after": "b" * 64, "revision_after": "source-r2"},
            events={"artifact_ready": evidence(source="b" * 64)}, verify_evidence=verify)
        self.assertEqual(result["operation_state"], "done")
        snapshot = self.store.snapshot(p["id"])
        self.assertEqual(snapshot["orders"][0]["source_sha256"], "b" * 64)
        by_id = {op["id"]: op for op in snapshot["operations"]}
        self.assertEqual(by_id["work"]["events"]["artifact_ready"]["source_sha256"], "b" * 64)
        self.assertEqual(by_id["verify"]["state"], "pending")
        self.plan()
        followup = self.claim("verify", now=NOW + 5, request="verify")
        self.assertTrue(followup["claimed"])
        self.assertEqual(followup["source_sha256"], "b" * 64)

    def test_stopped_writer_with_invalid_transition_evidence_retains_stop_and_blocks_stale_source(self):
        p = problem()
        p["resources"].append({"id": "workspace", "kind": "renewable", "capacity": 1})
        p["operations"][0]["modes"][0].update(writes=True, workspace_resource="workspace")
        p["operations"][0]["modes"][0]["demands"]["workspace"] = 1
        self.install(p)
        claim = self.claim()
        result = self.store.finish(claim["attempt_id"], fence=claim["fence"], now=NOW + 5,
            outcome={"status": "succeeded", "execution_stopped": True, "source_after": "b" * 64},
            events={"artifact_ready": evidence(source="b" * 64)}, verify_evidence=lambda *args: {"valid": False})
        self.assertEqual(result["status"], "finished")
        self.assertEqual(result["operation_state"], "blocked")
        self.assertTrue(result["outcome"]["execution_stopped"])
        self.assertEqual(result["evidence"]["submitted"]["artifact_ready"]["source_sha256"], "b" * 64)
        self.assertIn("source_transition_rejected", result["evidence_errors"][0]["reason"])
        snapshot = self.store.snapshot(p["id"])
        self.assertEqual(snapshot["reservations"], [])
        self.assertEqual(snapshot["orders"][0]["source_sha256"], SOURCE)
        self.assertTrue(snapshot["orders"][0]["source_observation_required"])

    def test_two_sequential_writers_preserve_artifact_lineage_and_reopen_only_current_quality_gates(self):
        p = problem([operation("first"), operation("first-check", phase="verify", duration=1,
                depends=[("first", "artifact_ready")]), operation("second", depends=[("first-check", "check_pass")]),
                operation("final-check", phase="verify", depends=[("second", "artifact_ready")])])
        p["resources"].append({"id": "workspace", "kind": "renewable", "capacity": 1})
        for op in p["operations"]:
            if op["phase"] == "implement":
                op["modes"][0].update(writes=True, workspace_resource="workspace")
                op["modes"][0]["demands"]["workspace"] = 1
        self.install(p)
        first = self.claim("first")
        self.store.finish(first["attempt_id"], fence=first["fence"], now=NOW + 5,
            outcome={"status": "succeeded", "execution_stopped": True, "source_after": "b" * 64},
            events={"artifact_ready": evidence(source="b" * 64)}, verify_evidence=verify)
        self.plan()
        checked = self.claim("first-check", now=NOW + 5, request="check")
        self.finish(checked, at=NOW + 6, events={"check_pass": evidence(event="check_pass", at=NOW + 6, source="b" * 64)})
        second = self.claim("second", now=NOW + 6, request="second")
        self.assertTrue(second["claimed"])
        self.store.finish(second["attempt_id"], fence=second["fence"], now=NOW + 11,
            outcome={"status": "succeeded", "execution_stopped": True, "source_after": "c" * 64},
            events={"artifact_ready": evidence(source="c" * 64, at=NOW + 11)}, verify_evidence=verify)
        snapshot = self.store.snapshot(p["id"])
        operations = {op["id"]: op for op in snapshot["operations"]}
        self.assertEqual(operations["first"]["state"], "done")
        self.assertEqual(operations["second"]["state"], "done")
        artifact = operations["first"]["events"]["artifact_ready"]
        self.assertEqual(artifact["source_sha256"], "b" * 64)
        self.assertEqual(artifact["carried_to_source_sha256"], "c" * 64)
        self.assertEqual(artifact["source_transition_ref"], second["attempt_id"])
        self.assertEqual(operations["first-check"]["state"], "pending")
        self.assertEqual(operations["first-check"]["events"], {})
        next_plan = self.plan()
        self.assertFalse({"first", "second"} & {item["operation_id"] for item in next_plan["reservations"]})
        self.assertEqual(len(self.store.attempts(p["id"], operation_id="first")), 1)

    def test_evidence_expiry_reopens_accepted_work_and_health_checks_all_ready_operations(self):
        self.install(problem([operation(phase="verify")]))
        claim = self.claim()
        self.finish(claim, events={"check_pass": evidence(event="check_pass", expires=NOW + 6)})
        self.store.scan("production-fixture", NOW + 6)
        self.assertEqual(self.store.snapshot("production-fixture")["operations"][0]["state"], "pending")
        self.plan()
        health = self.store.health("production-fixture", NOW + 30)
        self.assertTrue(health["scan_overdue"])
        self.assertEqual(health["overdue_ready"][0]["operation_id"], "work")

    def test_authenticated_receipt_expiry_is_retained_even_when_caller_omits_it(self):
        p = problem([operation("release", phase="release", actor="release", resource="reviewer")])
        p["orders"][0]["acceptance_operation_id"] = "release"
        self.install(p)
        claim = self.claim("release", "release")
        def expiring(event, observation, bindings):
            return {**verify(event, observation, bindings), "expires_at": NOW + 6}
        result = self.finish(claim, events={"independent_acceptance": evidence(actor="release", event="independent_acceptance")}, verifier=expiring)
        self.assertTrue(result["order_accepted"])
        event = self.store.snapshot(p["id"])["operations"][0]["events"]["independent_acceptance"]
        self.assertEqual(event["expires_at"], NOW + 6)
        self.store.scan(p["id"], NOW + 6)
        snapshot = self.store.snapshot(p["id"])
        self.assertEqual(snapshot["operations"][0]["state"], "pending")
        self.assertIsNone(snapshot["orders"][0]["accepted_at"])

    def test_expired_artifact_observation_never_replays_completed_writer(self):
        self.install()
        claim = self.claim()
        self.finish(claim, events={"artifact_ready": evidence(expires=NOW + 6)})
        self.store.scan("production-fixture", NOW + 6)
        op = self.store.snapshot("production-fixture")["operations"][0]
        self.assertEqual(op["state"], "blocked")
        self.assertEqual(op["blocker"], "artifact_reobservation_required")
        self.assertEqual(len(self.store.attempts("production-fixture")), 1)

    def test_watchdog_uses_its_own_wall_clock_when_scheduler_stops(self):
        self.install()
        self.store.scan("production-fixture", NOW)
        with patch("devgov.production.time.time", return_value=NOW + 100):
            health = self.store.health("production-fixture")
        self.assertFalse(health["healthy"])
        self.assertTrue(health["scan_overdue"])
        self.assertEqual(health["last_scan"], NOW)
        self.assertEqual(health["overdue_ready"][0]["operation_id"], "work")
        self.assertEqual(self.store.status("production-fixture")["last_scan"], NOW)

    def test_wip_token_is_reused_for_review_and_released_only_by_independent_order_acceptance(self):
        p = problem([operation(), operation("review", phase="review", resource="reviewer", actor="reviewer",
                        depends=[("work", "artifact_ready")]), operation("other", owner="other")],
                    [order(), order("other")], wip=1)
        self.install(p)
        first = self.claim()
        self.finish(first, events={"artifact_ready": evidence()})
        review = self.claim("review", "reviewer", now=NOW + 5, request="review")
        self.assertTrue(review["claimed"])
        self.finish(review, at=NOW + 10, events={"independent_acceptance": evidence(actor="reviewer", event="independent_acceptance", at=NOW + 10)})
        held = self.claim("other", now=NOW + 10, request="other-too-soon")
        self.assertEqual(held["reason"], "order_wip_limit")
        self.assertEqual(self.store.metrics(p["id"])["accepted_orders"], 0)
        accepted = self.store.accept_order(p["id"], "order", now=NOW + 10,
            evidence=evidence(actor="release", event="order_acceptance", at=NOW + 10), verify_evidence=verify)
        self.assertTrue(accepted["accepted"])
        self.assertFalse(accepted["program_completion_authorized"])
        self.assertTrue(self.claim("other", now=NOW + 10, request="other")["claimed"])
        metrics = self.store.metrics(p["id"], now=NOW + 10)
        self.assertEqual(metrics["accepted_orders"], 1)
        self.assertEqual(metrics["attempt_count"], 3)

    def test_task_only_scope_and_unsigned_order_acceptance_cannot_release_wip(self):
        self.install()
        claim = self.claim()
        self.finish(claim, events={"artifact_ready": evidence()})
        with self.assertRaisesRegex(ValueError, "independent acceptance"):
            self.store.accept_order("production-fixture", "order", now=NOW + 5,
                evidence=evidence(actor="release"), verify_evidence=verify)
        self.assertEqual(self.store.metrics("production-fixture")["admitted_wip"], 1)

    def test_explicit_terminal_release_finishes_order_atomically_without_product_completion(self):
        p = problem([operation(), operation("release", phase="release", resource="reviewer", actor="release",
                    depends=[("work", "artifact_ready")])])
        p["orders"][0]["acceptance_operation_id"] = "release"
        self.install(p)
        claim = self.claim()
        self.finish(claim, events={"artifact_ready": evidence()})
        release = self.claim("release", "release", now=NOW + 5, request="release")
        result = self.finish(release, at=NOW + 10, events={"independent_acceptance": evidence(
            actor="release", event="independent_acceptance", at=NOW + 10)})
        self.assertTrue(result["order_accepted"])
        self.assertFalse(result["program_completion_authorized"])
        self.assertEqual(self.store.snapshot(p["id"])["orders"][0]["accepted_at"], NOW + 10)
        self.assertEqual(self.store.metrics(p["id"])["admitted_wip"], 0)

    def test_multiple_programs_cannot_reserve_same_physical_resource(self):
        self.install()
        p = problem()
        p["id"] = "another-program"
        p["orders"][0]["target_id"] = "another-target"
        self.store.import_problem(p)
        snapshot = self.store.snapshot(p["id"])
        plan = build_schedule(snapshot)
        with self.assertRaisesRegex(ValueError, "shared resource reservation conflict"):
            self.store.commit_plan(p["id"], plan, expected_version=self.store.version(p["id"]))
        self.assertEqual(self.store.plans(p["id"]), [])

    def test_one_source_target_cannot_be_split_across_production_programs(self):
        self.install()
        before = self.store.status("production-fixture")
        duplicate = problem()
        duplicate["id"] = "another-program"
        with self.assertRaisesRegex(ValueError, "target must belong to one"):
            self.store.import_problem(duplicate)
        self.assertEqual(self.store.status("production-fixture"), before)
        with self.assertRaisesRegex(ValueError, "unknown production program"):
            self.store.snapshot(duplicate["id"])

    def test_multiple_orders_for_one_target_share_the_same_program(self):
        second = order("second")
        second["target_id"] = "order"
        p = problem([operation(), operation("second", owner="second")], [order(), second])
        self.install(p)
        self.assertEqual(len(self.store.snapshot(p["id"])["orders"]), 2)

    def test_unrelated_work_continues_while_one_execution_is_uncertain(self):
        p = problem([operation("a"), operation("b", resource="reviewer")])
        self.install(p)
        first = self.claim("a")
        self.store.mark_dispatched(first["attempt_id"], fence=first["fence"], now=NOW)
        self.store.recover_execution(first["attempt_id"], fence=first["fence"], now=NOW + 1, observation={"state": "not_found"})
        self.assertTrue(self.claim("b", now=NOW + 1, request="independent")["claimed"])

    def test_forecast_history_is_append_only_and_stale_input_is_rejected(self):
        from devgov.forecast import forecast_completion
        p = self.store.import_problem(problem())
        snapshot = self.store.snapshot(p["program_id"])
        data = {"schema_version": 1, "model_version": "fixture", "data_version": "v1", "scope_class": "small",
                "observations": [], "scenarios": [], "shared_risks": [], "calibration_records": []}
        report = forecast_completion(snapshot, data, simulations=10)
        self.store.record_forecast(p["program_id"], report)
        self.store.record_forecast(p["program_id"], report)
        changed = deepcopy(report)
        changed["status"] = "fabricated"
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.store.record_forecast(p["program_id"], changed)
        self.assertEqual(len(self.store.forecasts(p["program_id"])), 1)
        changed = deepcopy(report)
        changed["revision"] = "stale"
        with self.assertRaisesRegex(ValueError, "stale"):
            self.store.record_forecast(p["program_id"], changed)

    def test_commitment_baselines_need_separate_authority_and_preserve_original_promise(self):
        commitment = self.commitment_basis()
        with self.assertRaisesRegex(ValueError, "authority denied"):
            self.store.record_commitment("production-fixture", commitment,
                now=NOW, authorize=lambda record, bindings: {"allowed": False, "actor": "governance"})
        permitted = lambda record, bindings: {"allowed": True, "actor": "governance", "grant_ref": "trusted-fixture-grant"}
        result = self.store.record_commitment("production-fixture", commitment, authorize=permitted, now=NOW)
        self.assertTrue(result["authorized"])
        self.assertFalse(result["program_completion_authorized"])
        repeated = self.store.record_commitment("production-fixture", commitment, authorize=None, now=NOW + 1)
        self.assertTrue(repeated["already_recorded"])
        changed = {**commitment, "due_at": NOW + 200}
        with self.assertRaisesRegex(ValueError, "immutable"):
            self.store.record_commitment("production-fixture", changed, authorize=permitted)
        second = self.commitment_basis(commitment_id="revised-baseline", existing=True)
        second.update(supersedes="baseline", due_at=NOW + 200)
        self.store.record_commitment("production-fixture", second, authorize=permitted, now=NOW)
        history = self.store.commitments("production-fixture")
        self.assertEqual([record["due_at"] for record in history], [NOW + 100, NOW + 200])
        self.assertEqual(self.store.snapshot("production-fixture")["policy"]["commitments"],
                         [{"order_id": "order", "due_at": NOW + 200, "authorization_ref": "revised-baseline"}])

    def test_current_resource_loss_invalidates_commitment_even_when_source_and_revision_match(self):
        commitment = self.commitment_basis()
        changed = self.store.snapshot("production-fixture")
        next(resource for resource in changed["resources"] if resource["id"] == "reviewer")["capacity"] = 0
        self.store.import_problem(changed)
        with self.assertRaisesRegex(ValueError, "planning input is stale"):
            self.store.record_commitment("production-fixture", commitment,
                authorize=lambda record, bindings: {"allowed": True, "actor": "governance"})
        self.assertEqual(self.store.commitments("production-fixture"), [])

    def test_new_commitment_uses_wallclock_and_rejects_past_due_before_authorization(self):
        commitment = self.commitment_basis()
        called = []
        def permission(record, binding):
            called.append(binding)
            return {"allowed": True, "actor": "governance"}
        with patch("devgov.production.time.time", return_value=NOW + 1000):
            with self.assertRaisesRegex(ValueError, "past due date"):
                self.store.record_commitment("production-fixture", commitment, authorize=permission)
        self.assertEqual(called, [])
        self.assertEqual(self.store.commitments("production-fixture"), [])
        self.assertEqual(self.store.snapshot("production-fixture")["now"], NOW)

    def test_unstarted_commitment_cannot_ignore_elapsed_time_even_when_due_date_is_future(self):
        commitment = self.commitment_basis()
        with self.assertRaisesRegex(ValueError, "scheduled start passed"):
            self.store.record_commitment("production-fixture", commitment, now=NOW + 1,
                authorize=lambda *args: self.fail("expired planning clock reached authorizer"))
        self.assertEqual(self.store.commitments("production-fixture"), [])

    def test_future_start_window_allows_processing_time_without_shifting_resource_calendars(self):
        def prepare(p):
            p["operations"][0]["not_before"] = NOW + 20
            p["operations"][0]["modes"][0]["valid_until"] = NOW + 25
            next(resource for resource in p["resources"] if resource["id"] == "reviewer")["calendar"] = [
                {"start": NOW + 5, "end": NOW + 10, "capacity": 0}]
        commitment = self.commitment_basis(prepare=prepare)
        with patch("devgov.production.time.time", return_value=NOW + 7):
            result = self.store.record_commitment("production-fixture", commitment,
                authorize=lambda record, binding: {"allowed": True, "actor": "governance"})
        self.assertTrue(result["authorized"])
        self.assertEqual(result["time_basis"], {"planning_at": NOW, "assessed_at": NOW + 7,
                                              "latest_prestart_adoption_at": NOW + 20})
        snapshot = self.store.snapshot("production-fixture")
        self.assertEqual(snapshot["now"], NOW + 7)
        self.assertEqual(snapshot["reservations"][0]["start"], NOW + 20)
        self.assertEqual(snapshot["reservations"][0]["end"], NOW + 25)
        self.assertEqual(self.store.events("production-fixture")[-1]["at"], NOW + 7)

    def test_delayed_commitment_requires_refresh_for_admitted_unfinished_order(self):
        def prepare(p):
            p["operations"][0]["not_before"] = NOW + 20
            p["orders"][0]["released_at"] = NOW - 1
        commitment = self.commitment_basis(prepare=prepare)
        with self.assertRaisesRegex(ValueError, "admitted unfinished"):
            self.store.record_commitment("production-fixture", commitment, now=NOW + 1,
                authorize=lambda *args: self.fail("unmodeled elapsed WIP reached authorizer"))

    def test_future_start_commitment_rechecks_retained_receipt_at_adoption(self):
        def prepare(p):
            verification = operation("verified", phase="verify", duration=1)
            verification["state"] = "done"
            verification["events"] = {"check_pass": evidence(event="check_pass", at=NOW - 1, expires=NOW + 26)}
            p["operations"].append(verification)
            p["operations"][0]["not_before"] = NOW + 20
            p["operations"][0]["depends_on"] = [{"operation_id": "verified", "event": "check_pass"}]
        commitment = self.commitment_basis(prepare=prepare)
        with self.assertRaisesRegex(ValueError, "evidence expired before adoption"):
            self.store.record_commitment("production-fixture", commitment, now=NOW + 27,
                authorize=lambda *args: self.fail("expired dependency reached authorizer"))

    def test_new_commitment_cannot_backdate_adoption(self):
        commitment = self.commitment_basis()
        with self.assertRaisesRegex(ValueError, "cannot predate"):
            self.store.record_commitment("production-fixture", commitment, now=NOW - 1,
                authorize=lambda *args: self.fail("backdated commitment reached authorizer"))

    def test_new_required_operation_invalidates_commitment_without_relabeling_scope_version(self):
        commitment = self.commitment_basis()
        changed = self.store.snapshot("production-fixture")
        changed["operations"].append(operation("new-verification", phase="verify"))
        self.store.import_problem(changed)
        with self.assertRaisesRegex(ValueError, "planning input is stale"):
            self.store.record_commitment("production-fixture", commitment,
                authorize=lambda record, bindings: {"allowed": True, "actor": "governance"})
        self.assertEqual(self.store.commitments("production-fixture"), [])

    def test_planning_basis_returns_the_retained_forecast_input_after_commit(self):
        commitment = self.commitment_basis()
        basis = self.store.planning_basis("production-fixture", commitment["plan_id"])
        self.assertEqual(basis["plan"]["id"], commitment["plan_id"])
        self.assertEqual(basis["problem"]["runtime_state"]["version"], basis["input_version"])
        self.assertEqual(basis["input_version"] + 1, self.store.version("production-fixture"))

    def test_foreign_database_and_future_schema_are_not_modified(self):
        other = Path(self.temp.name) / "unrelated.sqlite"
        with closing(sqlite3.connect(other)) as db, db:
            db.execute("CREATE TABLE retain (value TEXT)")
            db.execute("INSERT INTO retain VALUES ('preserve')")
            before = list(db.iterdump())
        with self.assertRaisesRegex(ValueError, "not a production"):
            ProductionStore(other)
        with closing(sqlite3.connect(other)) as db, db:
            self.assertEqual(list(db.iterdump()), before)
        self.store.close()
        self.store = None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("PRAGMA user_version=2")
            before = list(db.iterdump())
        with self.assertRaisesRegex(ValueError, "unsupported production"):
            ProductionStore(self.path)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(list(db.iterdump()), before)


if __name__ == "__main__":
    unittest.main()
