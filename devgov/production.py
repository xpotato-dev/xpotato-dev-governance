"""Optional durable production host ledger; scheduling never grants authority.

The database, input importer and callbacks belong to an independently controlled
host.  This is a SQLite transaction boundary, not a process sandbox or a receipt
authority.  Persist an intent, call ``mark_dispatched`` *before* sending its stable
request ID, and reconcile that ID after an ambiguous send.  A lease timeout never
proves execution stopped.  Physical execution and authenticated observations are
provided by the host adapter.
"""
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time
import uuid

from .production_schema import (EVENTS, IMPLEMENTER_PHASES, INDEPENDENT_PHASES,
                                canonical_json, capacity_at, event_is_current, problem_digest, validate_problem)


_APPLICATION_ID = 0x58444750
_LIVE = ("intent", "sending", "running", "uncertain_execution")
_OUTCOMES = {"succeeded", "failed", "timed_out", "rejected", "cancelled"}


def _need(condition, message):
    if not condition:
        raise ValueError(message)


def _int(value, name, minimum=None):
    _need(type(value) is int and abs(value) <= 2 ** 53, name + " must be an integer")
    _need(minimum is None or value >= minimum, name + " is below its minimum")
    return value


def _text(value, name):
    _need(isinstance(value, str) and bool(value.strip()), name + " must be nonblank")
    return value


def _json(value):
    return canonical_json(value).decode("utf-8")


def _now(value):
    return _int(int(time.time()) if value is None else value, "now")


def _allowed(response, key="allowed"):
    return response is True or isinstance(response, dict) and response.get(key) is True


def _advance_clock(problem, now):
    """Move the observation window, without moving requested or promised dates."""
    if now > problem["now"]:
        span = problem["horizon_end"] - problem["now"]
        problem["now"] = now
        if now >= problem["horizon_end"]:
            problem["horizon_end"] = now + max(span, problem["policy"]["dispatch_grace_s"])
        problem["policy"]["freeze_until"] = max(now, problem["policy"]["freeze_until"])


class ProductionStore:
    """External, append-preserving production ledger on one SQLite database.

    ``authorize(operation, mode, bindings)`` must independently authenticate the
    actor and exact qualified profile at dispatch.  It returns ``True`` or an
    object with ``allowed: true``.  Planning's ``eligible`` flag is insufficient.

    ``verify_evidence(event, evidence, bindings)`` returns an authenticated object
    with ``valid: true``, ``actor`` and ``roles``.  Independent acceptance requires
    the relevant independent role and excludes all target implementers.  Receipt
    verification, source observation, process termination and retry safety are
    host responsibilities; an untrusted JSON file cannot supply these callbacks.
    """

    def __init__(self, path, *, read_only=False):
        self.path = Path(path).expanduser().resolve()
        self.read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        location = self.path.as_uri() + "?mode=ro" if read_only else str(self.path)
        self.db = sqlite3.connect(location, uri=read_only, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        try:
            if read_only:
                # One consistent snapshot across all queries in a monitoring command.
                self.db.execute("BEGIN")
            else:
                self.db.execute("PRAGMA foreign_keys=ON")
                self.db.execute("PRAGMA synchronous=FULL")
                # Serialise identification and initialization, before changing a file's journal mode.
                self.db.execute("BEGIN IMMEDIATE")
            application = self.db.execute("PRAGMA application_id").fetchone()[0]
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if read_only:
                _need(application == _APPLICATION_ID, "database is not a production ledger")
                _need(version == 1, "unsupported production database version")
                row = self.db.execute("SELECT value FROM metadata WHERE key='store_id'").fetchone()
                _need(row is not None and isinstance(row[0], str) and row[0].strip(), "missing production store identity")
                self.store_id = row[0]
                return
            any_user_object = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE lower(name) NOT GLOB 'sqlite_*' LIMIT 1"
            ).fetchone()
            _need(application == _APPLICATION_ID or (application == 0 and version == 0 and any_user_object is None),
                  "database is not a production ledger")
            _need(version in (0, 1), "unsupported production database version")
            schema = """
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS programs (
                    id TEXT PRIMARY KEY, version INTEGER NOT NULL, problem TEXT NOT NULL,
                    active_plan TEXT, created_at INTEGER NOT NULL, last_scan INTEGER,
                    last_scheduler_heartbeat INTEGER
                );
                CREATE TABLE IF NOT EXISTS plans (
                    id TEXT PRIMARY KEY, program_id TEXT NOT NULL REFERENCES programs(id),
                    input_version INTEGER NOT NULL, input_problem TEXT NOT NULL,
                    plan TEXT NOT NULL, digest TEXT NOT NULL, verification TEXT NOT NULL,
                    committed_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS reservations (
                    id TEXT PRIMARY KEY, program_id TEXT NOT NULL REFERENCES programs(id),
                    plan_id TEXT NOT NULL, operation_id TEXT NOT NULL, mode_id TEXT NOT NULL,
                    actor TEXT NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
                    state TEXT NOT NULL, frozen INTEGER NOT NULL, active INTEGER NOT NULL,
                    attempt_id TEXT, mode TEXT NOT NULL, source_sha256 TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_live_reservation
                    ON reservations(program_id,operation_id) WHERE active=1;
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY, program_id TEXT NOT NULL REFERENCES programs(id),
                    operation_id TEXT NOT NULL, order_id TEXT NOT NULL, plan_id TEXT NOT NULL,
                    request_id TEXT NOT NULL, fence INTEGER NOT NULL, actor TEXT NOT NULL,
                    status TEXT NOT NULL, operation TEXT NOT NULL, mode TEXT NOT NULL,
                    bindings TEXT NOT NULL, authorization TEXT NOT NULL,
                    created_at INTEGER NOT NULL, sent_at INTEGER, started_at INTEGER,
                    ended_at INTEGER, lease_until INTEGER NOT NULL, executor_ref TEXT,
                    outcome TEXT, evidence TEXT, cost REAL,
                    UNIQUE(program_id,request_id)
                );
                CREATE INDEX IF NOT EXISTS attempts_operation ON attempts(program_id,operation_id);
                CREATE TABLE IF NOT EXISTS outbox (
                    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id), request_id TEXT NOT NULL,
                    status TEXT NOT NULL, created_at INTEGER NOT NULL, sent_at INTEGER,
                    acknowledged_at INTEGER, last_error TEXT
                );
                CREATE TABLE IF NOT EXISTS usage (
                    attempt_id TEXT NOT NULL REFERENCES attempts(id), resource_id TEXT NOT NULL,
                    kind TEXT NOT NULL, at INTEGER NOT NULL, amount INTEGER NOT NULL,
                    PRIMARY KEY(attempt_id,resource_id)
                );
                CREATE TABLE IF NOT EXISTS submission_usage_history (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, attempt_id TEXT NOT NULL REFERENCES attempts(id),
                    resource_id TEXT NOT NULL, kind TEXT NOT NULL, at INTEGER NOT NULL, amount INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, program_id TEXT NOT NULL,
                    at INTEGER NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS forecasts (
                    id TEXT PRIMARY KEY, program_id TEXT NOT NULL REFERENCES programs(id),
                    created_at INTEGER NOT NULL, report TEXT NOT NULL, digest TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS problem_history (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, program_id TEXT NOT NULL,
                    at INTEGER NOT NULL, problem TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS commitments (
                    id TEXT PRIMARY KEY, program_id TEXT NOT NULL REFERENCES programs(id),
                    order_id TEXT NOT NULL, created_at INTEGER NOT NULL,
                    commitment TEXT NOT NULL, authorization TEXT NOT NULL, digest TEXT NOT NULL
                );
            """
            # executescript implicitly commits first. Execute each static DDL statement
            # on the transaction that checked identity; failures roll everything back.
            statement = ""
            for line in schema.splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    self.db.execute(statement)
                    statement = ""
            _need(not statement.strip(), "incomplete production schema")
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES ('store_id',?)", (uuid.uuid4().hex,))
            # Rewriting existing header values commits to the WAL even when nothing changed.
            if application != _APPLICATION_ID:
                self.db.execute("PRAGMA application_id=" + str(_APPLICATION_ID))
            if version != 1:
                self.db.execute("PRAGMA user_version=1")
            self.store_id = self.db.execute("SELECT value FROM metadata WHERE key='store_id'").fetchone()[0]
            self.db.execute("COMMIT")
            # SQLite only allows switching to WAL outside a transaction. Another
            # successful opener may hold the transition lock. Retry only lock errors.
            until = time.monotonic() + 15
            while True:
                try:
                    mode = self.db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                    _need(mode == "wal", "production ledger requires WAL")
                    break
                except sqlite3.OperationalError as exc:
                    code = getattr(exc, "sqlite_errorcode", None)
                    busy = (code & 255) in (5, 6) if isinstance(code, int) else str(exc) in (
                        "database is locked", "database table is locked")
                    if not busy or time.monotonic() >= until:
                        raise
                    time.sleep(0.01)
        except BaseException:
            self.db.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.db.close()

    @contextmanager
    def _transaction(self):
        if self.read_only:
            yield  # The read transaction lives until this connection is closed.
            return
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        else:
            self.db.execute("COMMIT")

    def _program(self, program_id):
        row = self.db.execute("SELECT * FROM programs WHERE id=?", (program_id,)).fetchone()
        _need(row is not None, "unknown production program")
        return row, json.loads(row["problem"])

    def version(self, program_id):
        return self._program(program_id)[0]["version"]

    def _save(self, program_id, problem, *, active_plan=None):
        problem.pop("runtime_state", None)
        if active_plan is None:
            self.db.execute("UPDATE programs SET version=version+1,problem=? WHERE id=?",
                            (_json(problem), program_id))
        else:
            self.db.execute("UPDATE programs SET version=version+1,problem=?,active_plan=? WHERE id=?",
                            (_json(problem), active_plan, program_id))

    def _event(self, program_id, kind, payload, now):
        self.db.execute("INSERT INTO events(program_id,at,kind,payload) VALUES(?,?,?,?)",
                        (program_id, now, kind, _json(payload)))

    def _reservations(self, program_id=None):
        if program_id is None:
            return self.db.execute("SELECT * FROM reservations WHERE active=1 ORDER BY program_id,operation_id").fetchall()
        return self.db.execute("SELECT * FROM reservations WHERE program_id=? AND active=1 ORDER BY operation_id", (program_id,)).fetchall()

    def _history(self, program_id, resource_id):
        # Local live attempts are accounted exactly once by their reservations.
        return self.db.execute("""SELECT u.* FROM usage u JOIN attempts a ON a.id=u.attempt_id
            WHERE u.resource_id=? AND (a.program_id!=? OR a.status NOT IN ('intent','sending','running','uncertain_execution'))
            UNION ALL SELECT attempt_id,resource_id,kind,at,amount FROM submission_usage_history WHERE resource_id=?
            ORDER BY at,attempt_id""", (resource_id, program_id, resource_id)).fetchall()

    def _usage(self, resource_id, exclude_current=None):
        return self.db.execute("""SELECT at,amount FROM usage WHERE resource_id=? AND (? IS NULL OR attempt_id!=?)
            UNION ALL SELECT at,amount FROM submission_usage_history WHERE resource_id=?""",
            (resource_id, exclude_current, exclude_current, resource_id)).fetchall()

    def _snapshot(self, row, problem):
        p = deepcopy(problem)
        p["reservations"] = []
        for reservation in self._reservations(row["id"]):
            end = p["horizon_end"] if reservation["state"] in {"running", "uncertain_execution"} else reservation["end"]
            p["reservations"].append({"operation_id": reservation["operation_id"],
                "mode_id": reservation["mode_id"], "start": reservation["start"],
                "end": max(end, reservation["start"] + 1), "state": reservation["state"],
                "frozen": bool(reservation["frozen"])})
        for resource in p["resources"]:
            history = self._history(row["id"], resource["id"])
            if resource["kind"] == "consumable":
                resource["consumed"] += sum(item["amount"] for item in history)
            elif resource["kind"] == "quota":
                resource["charges"].extend({"at": item["at"], "amount": item["amount"]}
                                            for item in history if item["at"] <= p["now"])
                resource["charges"].sort(key=lambda item: (item["at"], item["amount"]))
        commitments = {entry["order_id"]: deepcopy(entry) for entry in p["policy"].get("commitments", [])}
        for value in self.db.execute("SELECT commitment FROM commitments WHERE program_id=? ORDER BY rowid", (row["id"],)):
            baseline = json.loads(value[0])
            commitments[baseline["order_id"]] = {"order_id": baseline["order_id"],
                "due_at": baseline["due_at"], "authorization_ref": baseline["id"]}
        if commitments:
            p["policy"]["commitments"] = [commitments[key] for key in sorted(commitments)]
        p["runtime_state"] = {"store_id": self.store_id, "version": row["version"],
                              "historical_usage_included": True}
        return validate_problem(p)

    def snapshot(self, program_id):
        """Complete current graph, source-bound observations and held resources."""
        with self._transaction():
            return self._snapshot(*self._program(program_id))

    def import_problem(self, problem, *, expected_version=None):
        """Import a trusted host's complete scope; never silently drop old work.

        An updated source or policy reopens previous evidence.  Existing attempts,
        execution holds, original commitments and all audit history are retained.
        """
        p = validate_problem(problem)
        with self._transaction():
            targets = {order["target_id"] for order in p["orders"]}
            for other in self.db.execute("SELECT problem FROM programs WHERE id!=?", (p["id"],)):
                other_problem = json.loads(other[0])
                _need(not targets.intersection(order["target_id"] for order in other_problem["orders"]),
                      "a source target must belong to one production program; combine its orders in that program")
                definitions = {resource["id"]: resource for resource in other_problem["resources"]}
                for resource in p["resources"]:
                    shared = definitions.get(resource["id"])
                    if shared is not None:
                        observed = deepcopy(resource)
                        marker = p.get("runtime_state", {})
                        if marker.get("store_id") == self.store_id and marker.get("historical_usage_included") is True:
                            history = self._history(p["id"], resource["id"])
                            if resource["kind"] == "consumable":
                                observed["consumed"] -= sum(item["amount"] for item in history)
                            elif resource["kind"] == "quota":
                                for item in history:
                                    charge = {"at": item["at"], "amount": item["amount"]}
                                    if item["at"] <= p["now"] and charge in observed["charges"]:
                                        observed["charges"].remove(charge)
                        _need(all(shared.get(key) == observed.get(key) for key in ("kind", "capacity", "calendar", "window_s", "consumed", "charges")),
                              "shared resource definitions conflict: " + resource["id"])
            old_row = self.db.execute("SELECT * FROM programs WHERE id=?", (p["id"],)).fetchone()
            _need(expected_version is None or expected_version == (old_row["version"] if old_row else 0),
                  "stale production input version")
            if old_row:
                old = json.loads(old_row["problem"])
                old_ops = {op["id"]: op for op in old["operations"]}
                new_ops = {op["id"]: op for op in p["operations"]}
                old_orders = {order["id"]: order for order in old["orders"]}
                new_orders = {order["id"]: order for order in p["orders"]}
                changed_orders = set()
                _need(set(old_ops) <= set(new_ops), "registered operations cannot disappear from the ledger")
                _need(set(old_orders) <= set(new_orders), "registered orders cannot disappear from the ledger")
                for oid, old_order in old_orders.items():
                    order = new_orders[oid]
                    order.pop("source_observation_required", None)
                    _need(set(old_order["required_ids"]) <= set(order["required_ids"]),
                          "required scope cannot be dropped by importing a plan")
                    changed = any(old_order[key] != order[key] for key in
                                  ("source_sha256", "revision", "scope_version", "target_id")) or old["policy_snapshot"] != p["policy_snapshot"]
                    order["implementers"] = sorted(set(order["implementers"]) | set(old_order["implementers"]))
                    if old_order["released_at"] is not None:
                        order["released_at"] = old_order["released_at"]
                    if changed:
                        changed_orders.add(oid)
                        order["accepted_at"] = None
                        for op in new_ops.values():
                            if op["order_id"] == oid:
                                op["events"] = {}
                                if op["state"] == "done":
                                    op["state"] = "blocked" if op["phase"] in IMPLEMENTER_PHASES else "pending"
                                    if op["state"] == "blocked":
                                        op["blocker"] = "artifact_reobservation_required"
                        self._event(p["id"], "source_or_scope_changed", {"order_id": oid,
                            "previous_source_sha256": old_order["source_sha256"],
                            "source_sha256": order["source_sha256"]}, p["now"])
                for live in self._reservations(p["id"]):
                    if live["state"] in {"running", "uncertain_execution"}:
                        op = new_ops[live["operation_id"]]
                        previous = old_ops[op["id"]]
                        _need(op["order_id"] == previous["order_id"], "running operation cannot change owner")
                        mode = next((mode for mode in op["modes"] if mode["id"] == live["mode_id"]), None)
                        _need(mode is not None and mode == json.loads(live["mode"]),
                              "running execution mode cannot change while capacity is held")
                        op["state"] = live["state"]
                marker = p.pop("runtime_state", {})
                if marker.get("store_id") == self.store_id and marker.get("historical_usage_included") is True:
                    for resource in p["resources"]:
                        history = self._history(p["id"], resource["id"])
                        if resource["kind"] == "consumable":
                            resource["consumed"] -= sum(item["amount"] for item in history)
                            _need(resource["consumed"] >= 0, "historical resource usage cannot be erased")
                        elif resource["kind"] == "quota":
                            for item in history:
                                charge = {"at": item["at"], "amount": item["amount"]}
                                if item["at"] <= p["now"]:
                                    _need(charge in resource["charges"], "historical quota usage cannot be erased")
                                    resource["charges"].remove(charge)
                for live in self._reservations(p["id"]):
                    if live["state"] != "reserved":
                        continue
                    op = new_ops[live["operation_id"]]
                    frozen = live["frozen"] or live["start"] < old["policy"]["freeze_until"]
                    if op["order_id"] in changed_orders or not frozen:
                        self.db.execute("UPDATE reservations SET active=0 WHERE id=?", (live["id"],))
                    else:
                        mode = next((mode for mode in op["modes"] if mode["id"] == live["mode_id"]), None)
                        _need(mode is not None and mode == json.loads(live["mode"]),
                              "frozen reservation requires explicit recovery before changing its mode")
                p["reservations"] = []
                self._save(p["id"], validate_problem(p))
                self.db.execute("UPDATE programs SET active_plan=NULL WHERE id=?", (p["id"],))
            else:
                p.pop("runtime_state", None)
                self.db.execute("INSERT INTO programs(id,version,problem,created_at) VALUES(?,1,?,?)",
                                (p["id"], _json(p), p["now"]))
                operations = {op["id"]: op for op in p["operations"]}
                orders = {order["id"]: order for order in p["orders"]}
                for reservation in p["reservations"]:
                    op = operations[reservation["operation_id"]]
                    mode = next(mode for mode in op["modes"] if mode["id"] == reservation["mode_id"])
                    self._insert_reservation(p["id"], "import", reservation, mode,
                                             orders[op["order_id"]]["source_sha256"])
            self._event(p["id"], "problem_imported", {"revision": p["revision"]}, p["now"])
            self.db.execute("INSERT INTO problem_history(program_id,at,problem) VALUES(?,?,?)", (p["id"], p["now"], _json(p)))
            row, saved = self._program(p["id"])
            return {"program_id": p["id"], "version": row["version"],
                    "input_digest": problem_digest(self._snapshot(row, saved))}

    def _insert_reservation(self, program_id, plan_id, reservation, mode, source):
        self.db.execute("""INSERT INTO reservations(id,program_id,plan_id,operation_id,mode_id,actor,
            start,end,state,frozen,active,mode,source_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,1,?,?)""",
            (uuid.uuid4().hex, program_id, plan_id, reservation["operation_id"], reservation["mode_id"],
             mode["actor"], reservation["start"], reservation["end"], reservation.get("state", "reserved"),
             int(reservation.get("frozen", False)), _json(mode), source))

    def commit_plan(self, program_id, plan, *, expected_version):
        """Verify, compare-and-swap and reserve the complete plan atomically."""
        from .schedule_verify import verify_schedule
        candidate = json.loads(_json(plan))
        _text(candidate.get("id"), "plan ID")
        with self._transaction():
            row, stored = self._program(program_id)
            _need(type(expected_version) is int and row["version"] == expected_version,
                  "stale production input version")
            problem = self._snapshot(row, stored)
            verification = verify_schedule(problem, candidate)
            _need(verification.get("valid") is True, "unverified production plan: " + "; ".join(verification.get("errors", [])))
            _need(candidate.get("permission_granted") is False and candidate.get("program_completion_authorized") is False,
                  "a plan cannot grant execution or completion authority")
            _need(self.db.execute("SELECT 1 FROM plans WHERE id=?", (candidate["id"],)).fetchone() is None,
                  "plan IDs are immutable; create a new plan")
            operations = {op["id"]: op for op in problem["operations"]}
            orders = {order["id"]: order for order in problem["orders"]}
            live = {reservation["operation_id"]: reservation for reservation in self._reservations(program_id)}
            proposed = []
            for reservation in candidate["reservations"]:
                op = operations[reservation["operation_id"]]
                mode = next(mode for mode in op["modes"] if mode["id"] == reservation["mode_id"])
                proposed.append({**reservation, "mode": mode})
            self._check_foreign_reservations(problem, proposed)
            digest = hashlib.sha256(canonical_json(candidate)).hexdigest()
            self.db.execute("INSERT INTO plans VALUES(?,?,?,?,?,?,?,?)", (candidate["id"], program_id,
                expected_version, _json(problem), _json(candidate), digest, _json(verification), problem["now"]))
            self.db.execute("UPDATE reservations SET active=0 WHERE program_id=? AND state='reserved'", (program_id,))
            for reservation in candidate["reservations"]:
                previous = live.get(reservation["operation_id"])
                if previous is not None and previous["state"] in {"running", "uncertain_execution"}:
                    continue
                op = operations[reservation["operation_id"]]
                mode = next(mode for mode in op["modes"] if mode["id"] == reservation["mode_id"])
                value = {**reservation, "frozen": bool(previous and previous["frozen"]) or reservation["start"] < problem["policy"]["freeze_until"]}
                self._insert_reservation(program_id, candidate["id"], value, mode, orders[op["order_id"]]["source_sha256"])
            self._save(program_id, stored, active_plan=candidate["id"])
            self._event(program_id, "plan_committed", {"plan_id": candidate["id"], "input_version": expected_version,
                "plan_sha256": digest, "reservation_count": len(candidate["reservations"])}, problem["now"])
            return {"plan_id": candidate["id"], "version": self.version(program_id),
                    "verification": verification, "permission_granted": False, "program_completion_authorized": False}

    def _check_foreign_reservations(self, problem, proposed):
        foreign = [row for row in self._reservations() if row["program_id"] != problem["id"]]
        if not foreign:
            return
        resources = {resource["id"]: resource for resource in problem["resources"]}
        for rid, resource in resources.items():
            spans = [(item["start"], item["end"], item["mode"]["demands"].get(rid, 0)) for item in proposed]
            for row in foreign:
                amount = json.loads(row["mode"])["demands"].get(rid, 0)
                if amount:
                    _, other = self._program(row["program_id"])
                    match = next(item for item in other["resources"] if item["id"] == rid)
                    for key in ("kind", "capacity", "calendar", "window_s"):
                        _need(match.get(key) == resource.get(key), "shared resource definitions conflict: " + rid)
                    end = problem["horizon_end"] if row["state"] != "reserved" else row["end"]
                    spans.append((row["start"], end, amount))
            if resource["kind"] == "renewable":
                points = {value for start, end, amount in spans if amount for value in (start, end)}
                points.update(value for span in resource["calendar"] for value in (span["start"], span["end"]))
                for at in points:
                    _need(sum(amount for start, end, amount in spans if start <= at < end) <= capacity_at(resource, at),
                          "shared resource reservation conflict: " + rid)
            elif resource["kind"] == "consumable":
                # Foreign live usage is already included in snapshot consumed.
                future_foreign = sum(json.loads(row["mode"])["demands"].get(rid, 0) for row in foreign if not row["attempt_id"])
                _need(resource["consumed"] + sum(item["mode"]["demands"].get(rid, 0) for item in proposed) + future_foreign <= resource["capacity"],
                      "shared consumable reservation conflict: " + rid)
            else:
                charges = [(item["at"], item["amount"]) for item in resource["charges"]]
                charges.extend((item["start"], item["mode"]["demands"].get(rid, 0)) for item in proposed)
                charges.extend((row["start"], json.loads(row["mode"])["demands"].get(rid, 0)) for row in foreign if not row["attempt_id"])
                points = {at for at, amount in charges if amount}
                points.update(boundary for span in resource["calendar"] for boundary in (span["start"], span["end"]))
                for at in points:
                    _need(sum(amount for when, amount in charges if at - resource["window_s"] < when <= at) <= capacity_at(resource, at),
                          "shared quota reservation conflict: " + rid)

    def _event_current(self, problem, operation, event, now):
        evidence = operation["events"].get(event)
        order = next(order for order in problem["orders"] if order["id"] == operation["order_id"])
        observed_problem = {**problem, "now": now}
        return bool(not order.get("source_observation_required") and isinstance(evidence, dict) and event_is_current(observed_problem, operation, event)
                    and isinstance(evidence.get("evidence_ref"), str) and evidence["evidence_ref"].strip()
                    and type(evidence.get("observed_at")) is int and evidence["observed_at"] <= now
                    and (evidence.get("expires_at") is None or type(evidence["expires_at"]) is int and now < evidence["expires_at"]))

    def _implementers(self, problem, target_id):
        actors = {actor for order in problem["orders"] if order["target_id"] == target_id for actor in order["implementers"]}
        orders = {order["id"]: order for order in problem["orders"]}
        operations = {op["id"]: op for op in problem["operations"]}
        for reservation in self._reservations(problem["id"]):
            op = operations[reservation["operation_id"]]
            if orders[op["order_id"]]["target_id"] == target_id and op["phase"] in IMPLEMENTER_PHASES:
                actors.add(reservation["actor"])
        for attempt in self.db.execute("SELECT bindings,operation,actor FROM attempts"):
            binding = json.loads(attempt["bindings"])
            if binding["target_id"] == target_id and json.loads(attempt["operation"])["phase"] in IMPLEMENTER_PHASES:
                actors.add(attempt["actor"])
        return sorted(actors)

    def _binding(self, problem, operation, mode, **extra):
        order = next(order for order in problem["orders"] if order["id"] == operation["order_id"])
        return {"program_id": problem["id"], "program_revision": problem["revision"],
                "order_id": order["id"], "target_id": order["target_id"], "revision": order["revision"],
                "scope_version": order["scope_version"], "source_sha256": order["source_sha256"],
                "policy_snapshot": problem["policy_snapshot"], "implementers": self._implementers(problem, order["target_id"]),
                "operation_id": operation["id"], "phase": operation["phase"],
                "requirement_ids": operation["requirement_ids"], "actor": mode["actor"],
                "mode_id": mode["id"], "profile_id": mode["profile_id"],
                "qualification_ref": mode["qualification_ref"], "demands": mode["demands"], **extra}

    def _ready_reason(self, problem, operation, reservation, now):
        if operation["state"] in {"running", "uncertain_execution"}:
            return operation["state"], now + problem["policy"]["dispatch_grace_s"]
        order = next(order for order in problem["orders"] if order["id"] == operation["order_id"])
        if order.get("source_observation_required"):
            return "source_observation_required", now + problem["policy"]["dispatch_grace_s"]
        if operation["state"] == "done" and all(self._event_current(problem, operation, event, now) for event in operation["produces"]):
            return "done", None
        if operation["state"] == "blocked":
            return operation.get("blocker", "blocked_requires_replan"), operation.get("next_evaluation_at", now + problem["policy"]["dispatch_grace_s"])
        if operation.get("dispatch_blocker") and operation.get("dispatch_retry_at", now) > now:
            return operation["dispatch_blocker"], operation["dispatch_retry_at"]
        if operation["not_before"] > now:
            return "not_before", operation["not_before"]
        operations = {op["id"]: op for op in problem["operations"]}
        for edge in operation["depends_on"]:
            producer = operations[edge["operation_id"]]
            if not self._event_current(problem, producer, edge["event"], now):
                return "dependency:" + edge["operation_id"] + ":" + edge["event"], now + problem["policy"]["dispatch_grace_s"]
            if edge.get("source_sha256") and producer["events"][edge["event"]]["source_sha256"] != edge["source_sha256"]:
                return "dependency_source_mismatch", now + problem["policy"]["dispatch_grace_s"]
        if reservation is None:
            return "no_committed_reservation", now + problem["policy"]["dispatch_grace_s"]
        if reservation["start"] > now:
            return "reservation_time", reservation["start"]
        order = next(order for order in problem["orders"] if order["id"] == operation["order_id"])
        admitted = sum(order["released_at"] is not None and order["accepted_at"] is None for order in problem["orders"])
        if order["released_at"] is None and admitted >= problem["policy"]["wip_limit"]:
            return "order_wip_limit", now + problem["policy"]["dispatch_grace_s"]
        return None, now

    def _claim_capacity(self, problem, mode, reservation, now, *, exclude_current_usage=None):
        end = now + mode["duration_s"] + mode["setup_s"]
        _need(end <= problem["horizon_end"], "execution exceeds planning horizon; replan")
        _need(mode["valid_until"] is None or end <= mode["valid_until"],
              "execution qualification expires before the modeled end")
        others = [row for row in self._reservations() if row["id"] != reservation["id"]]
        for resource in problem["resources"]:
            rid = resource["id"]
            demand = mode["demands"].get(rid, 0)
            if not demand:
                continue
            if resource["kind"] == "renewable":
                spans = [(now, end, demand)]
                for other in others:
                    amount = json.loads(other["mode"])["demands"].get(rid, 0)
                    if amount:
                        stop = max(end, problem["horizon_end"]) if other["state"] != "reserved" else other["end"]
                        spans.append((other["start"], stop, amount))
                points = {now, end}
                points.update(value for start, stop, amount in spans for value in (start, stop) if now <= value < end)
                points.update(value for span in resource["calendar"] for value in (span["start"], span["end"]) if now <= value < end)
                for at in points:
                    if at < end:
                        _need(sum(amount for start, stop, amount in spans if start <= at < stop) <= capacity_at(resource, at),
                              "live capacity or protected reservation conflict: " + rid)
            elif resource["kind"] == "consumable":
                spent = sum(item["amount"] for item in self._usage(rid, exclude_current_usage))
                reserved = sum(json.loads(row["mode"])["demands"].get(rid, 0) for row in others if not row["attempt_id"])
                _need(resource["consumed"] + spent + reserved + demand <= resource["capacity"], "consumable exhausted: " + rid)
            else:
                charges = [(item["at"], item["amount"]) for item in resource["charges"]]
                charges.extend((row["at"], row["amount"]) for row in self._usage(rid, exclude_current_usage))
                charges.extend((row["start"], json.loads(row["mode"])["demands"].get(rid, 0)) for row in others if not row["attempt_id"])
                charges.append((now, demand))
                points = {at for at, amount in charges if amount}
                points.update(boundary for span in resource["calendar"] for boundary in (span["start"], span["end"]))
                for at in points:
                    if now <= at < now + resource["window_s"]:
                        _need(sum(quantity for when, quantity in charges if at - resource["window_s"] < when <= at) <= capacity_at(resource, at),
                              "rolling quota exhausted or protected: " + rid)
        return end

    def claim(self, program_id, operation_id, actor, *, now, lease_s, request_id, authorize):
        now = _now(now)
        _int(lease_s, "lease_s", 1)
        _text(request_id, "request_id")
        _text(actor, "actor")
        with self._transaction():
            row, problem = self._program(program_id)
            _need(now >= problem["now"], "dispatch time cannot move backwards")
            existing = self.db.execute("SELECT * FROM attempts WHERE program_id=? AND request_id=?", (program_id, request_id)).fetchone()
            if existing:
                _need(existing["operation_id"] == operation_id and existing["actor"] == actor, "request ID already belongs to another execution")
                return {**self._claim_view(existing), "claimed": False, "replayed": True,
                        "dispatch_allowed": False, "reason": "request_already_recorded"}
            operation = next((op for op in problem["operations"] if op["id"] == operation_id), None)
            _need(operation is not None, "unknown operation")
            reservation = self.db.execute("SELECT * FROM reservations WHERE program_id=? AND operation_id=? AND active=1", (program_id, operation_id)).fetchone()
            reason, wakeup = self._ready_reason(problem, operation, reservation, now)
            if reason:
                return {"claimed": False, "reason": reason, "next_wakeup_at": wakeup}
            if row["active_plan"] != reservation["plan_id"]:
                return {"claimed": False, "reason": "stale_plan_requires_replan",
                        "next_wakeup_at": now + problem["policy"]["dispatch_grace_s"]}
            _need(callable(authorize), "dispatch authorization callback is required")
            _need(reservation["plan_id"] != "import", "an imported reservation needs a verified committed plan")
            mode = next(mode for mode in operation["modes"] if mode["id"] == reservation["mode_id"])
            _need(mode["actor"] == actor, "actor does not match reserved execution mode")
            _need(mode["eligible"] is True and mode["duration_s"] is not None, "execution mode is not schedulable")
            _need(mode["kind"] != "model" or mode["qualification_ref"], "exact model qualification is required")
            _need(mode["valid_until"] is None or now < mode["valid_until"], "execution qualification expired")
            _need(operation["phase"] not in INDEPENDENT_PHASES or actor not in self._implementers(problem,
                next(order for order in problem["orders"] if order["id"] == operation["order_id"])["target_id"]),
                "implementation cannot perform independent acceptance")
            try:
                end = self._claim_capacity(problem, mode, reservation, now)
            except ValueError as exc:
                reason = str(exc)
                operation.update(dispatch_blocker=reason, dispatch_retry_at=now + problem["policy"]["dispatch_grace_s"])
                _advance_clock(problem, now)
                self._save(program_id, problem)
                self._event(program_id, "dispatch_deferred", {"operation_id": operation_id, "reason": reason,
                    "next_wakeup_at": operation["dispatch_retry_at"]}, now)
                return {"claimed": False, "reason": reason, "next_wakeup_at": operation["dispatch_retry_at"]}
            fence = self.db.execute("SELECT COALESCE(MAX(fence),0)+1 FROM attempts WHERE program_id=? AND operation_id=?", (program_id, operation_id)).fetchone()[0]
            attempt_id = uuid.uuid4().hex
            bindings = self._binding(problem, operation, mode, attempt_id=attempt_id, request_id=request_id,
                fence=fence, plan_id=reservation["plan_id"], reserved_start=reservation["start"],
                reserved_end=reservation["end"], claimed_at=now, lease_until=now + lease_s)
            decision = authorize(deepcopy(operation), deepcopy(mode), deepcopy(bindings))
            if not _allowed(decision):
                reason = decision.get("reason", "authorization_denied") if isinstance(decision, dict) else "authorization_denied"
                operation.update(dispatch_blocker=reason, dispatch_retry_at=now + problem["policy"]["dispatch_grace_s"])
                _advance_clock(problem, now)
                self._save(program_id, problem)
                self._event(program_id, "dispatch_denied", {"operation_id": operation_id, "reason": reason}, now)
                return {"claimed": False, "reason": reason, "next_wakeup_at": now + problem["policy"]["dispatch_grace_s"]}
            self.db.execute("""INSERT INTO attempts(id,program_id,operation_id,order_id,plan_id,request_id,fence,actor,
                status,operation,mode,bindings,authorization,created_at,lease_until) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (attempt_id, program_id, operation_id, operation["order_id"], reservation["plan_id"], request_id,
                 fence, actor, "intent", _json(operation), _json(mode), _json(bindings), _json(decision), now, now + lease_s))
            self.db.execute("INSERT INTO outbox(attempt_id,request_id,status,created_at) VALUES(?,?,'intent',?)", (attempt_id, request_id, now))
            self.db.execute("UPDATE reservations SET state='running',attempt_id=?,start=?,end=? WHERE id=?", (attempt_id, now, end, reservation["id"]))
            for resource in problem["resources"]:
                if resource["kind"] != "renewable" and mode["demands"].get(resource["id"]):
                    self.db.execute("INSERT INTO usage VALUES(?,?,?,?,?)", (attempt_id, resource["id"], resource["kind"], now, mode["demands"][resource["id"]]))
            operation["state"] = "running"
            operation.pop("blocker", None)
            operation.pop("dispatch_blocker", None)
            operation.pop("dispatch_retry_at", None)
            order = next(order for order in problem["orders"] if order["id"] == operation["order_id"])
            if order["released_at"] is None:
                order["released_at"] = now
            if operation["phase"] in IMPLEMENTER_PHASES:
                order["implementers"] = sorted(set(order["implementers"]) | {actor})
            _advance_clock(problem, now)
            self._save(program_id, problem)
            self._event(program_id, "dispatch_intent", {"attempt_id": attempt_id, "request_id": request_id,
                "operation_id": operation_id, "fence": fence, "planned_start": reservation["start"], "actual_claim_at": now}, now)
            return {**self._claim_view(self._attempt(attempt_id)), "claimed": True, "dispatch_allowed": True, "replayed": False}

    def _attempt(self, attempt_id, fence=None):
        row = self.db.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        _need(row is not None, "unknown execution attempt")
        _need(fence is None or type(fence) is int and row["fence"] == fence, "execution attempt is fenced")
        return row

    def _claim_view(self, row):
        result = {"attempt_id": row["id"], "program_id": row["program_id"], "operation_id": row["operation_id"],
                  "order_id": row["order_id"], "plan_id": row["plan_id"], "request_id": row["request_id"],
                  "fence": row["fence"], "actor": row["actor"], "status": row["status"],
                  "lease_until": row["lease_until"], "executor_ref": row["executor_ref"],
                  "created_at": row["created_at"], "sent_at": row["sent_at"], "started_at": row["started_at"],
                  "ended_at": row["ended_at"], "cost": row["cost"], "permission_granted": False,
                  "program_completion_authorized": False}
        for key in ("operation", "mode", "bindings", "authorization", "outcome", "evidence"):
            result[key] = json.loads(row[key]) if row[key] is not None else None
        result["source_sha256"] = result["bindings"]["source_sha256"]
        return result

    def _movable_dependent_reservations(self, problem, operation_id, now):
        """Find future work that cannot run before this intent supplies evidence."""
        operations = {op["id"]: op for op in problem["operations"]}
        dependent = {operation_id}
        def unsatisfied(edge):
            producer = operations[edge["operation_id"]]
            return (not self._event_current(problem, producer, edge["event"], now)
                    or edge.get("source_sha256", producer["events"][edge["event"]]["source_sha256"])
                    != producer["events"][edge["event"]]["source_sha256"])
        while True:
            following = {op["id"] for op in operations.values() if op["id"] not in dependent
                         and any(edge["operation_id"] in dependent and unsatisfied(edge)
                                 for edge in op["depends_on"])}
            if not following:
                break
            dependent.update(following)
        return [row for row in self._reservations(problem["id"])
                if row["operation_id"] in dependent and row["state"] == "reserved"
                and row["attempt_id"] is None and not row["frozen"]
                and row["start"] >= max(now, problem["policy"]["freeze_until"])]

    def mark_dispatched(self, attempt_id, *, fence, now):
        """Durably enter ambiguous-send state before the first external effect."""
        now = _now(now)
        with self._transaction():
            attempt = self._attempt(attempt_id, fence)
            _need(attempt["status"] == "intent" and now < attempt["lease_until"],
                  "attempt cannot be submitted; reconcile existing execution")
            _need(now >= attempt["created_at"], "submission predates its intent")
            program, problem = self._program(attempt["program_id"])
            op = next(op for op in problem["operations"] if op["id"] == attempt["operation_id"])
            mode = json.loads(attempt["mode"])
            bound = json.loads(attempt["bindings"])
            current = self._binding(problem, op, mode)
            _need(all(bound[key] == current[key] for key in ("source_sha256", "revision", "scope_version", "policy_snapshot", "target_id")),
                  "submission binding changed; reconcile without sending")
            _need(mode["valid_until"] is None or now < mode["valid_until"], "submission qualification expired")
            _need(op["phase"] not in INDEPENDENT_PHASES or mode["actor"] not in current["implementers"],
                  "current implementation set conflicts with independent submission")
            reservation = self.db.execute("SELECT * FROM reservations WHERE attempt_id=? AND active=1", (attempt_id,)).fetchone()
            _need(reservation is not None, "execution reservation is missing")
            previously_submitted = attempt["sent_at"] is not None or bound.get("previous_submission_sent_at") is not None
            try:
                end = self._claim_capacity(problem, mode, reservation, now,
                    exclude_current_usage=None if previously_submitted else attempt_id)
            except ValueError as exc:
                if previously_submitted or now <= attempt["created_at"]:
                    raise
                movable = self._movable_dependent_reservations(problem, op["id"], now)
                if not movable:
                    raise
                # A later submission may overlap its own unstarted dependents.
                # Their evidence is still unavailable, so retire only movable
                # future rows. Any remaining conflict rolls back this transaction.
                for row in movable:
                    self.db.execute("UPDATE reservations SET active=0 WHERE id=?", (row["id"],))
                end = self._claim_capacity(problem, mode, reservation, now, exclude_current_usage=attempt_id)
                self.db.execute("UPDATE programs SET active_plan=NULL WHERE id=?", (problem["id"],))
                self._event(problem["id"], "dependent_reservations_released_before_submission", {
                    "attempt_id": attempt_id, "operation_ids": [row["operation_id"] for row in movable],
                    "reservation_ids": [row["id"] for row in movable],
                    "invalidated_plan_id": program["active_plan"], "reason": str(exc)}, now)
            if previously_submitted:
                self.db.execute("""INSERT INTO submission_usage_history(attempt_id,resource_id,kind,at,amount)
                    SELECT attempt_id,resource_id,kind,at,amount FROM usage WHERE attempt_id=?""", (attempt_id,))
            self.db.execute("UPDATE usage SET at=? WHERE attempt_id=?", (now, attempt_id))
            self.db.execute("UPDATE reservations SET start=?,end=? WHERE id=?", (now, end, reservation["id"]))
            self.db.execute("UPDATE attempts SET status='sending',sent_at=? WHERE id=?", (now, attempt_id))
            self.db.execute("UPDATE outbox SET status='sending',sent_at=? WHERE attempt_id=?", (now, attempt_id))
            _advance_clock(problem, now)
            self._save(problem["id"], problem)
            self._event(attempt["program_id"], "execution_submitting", {"attempt_id": attempt_id, "request_id": attempt["request_id"]}, now)
            return self._claim_view(self._attempt(attempt_id))

    def acknowledge(self, attempt_id, *, fence, now, executor_ref):
        now = _now(now)
        _text(executor_ref, "executor_ref")
        with self._transaction():
            attempt = self._attempt(attempt_id, fence)
            _need(now >= attempt["created_at"], "acknowledgment predates its intent")
            _need(attempt["status"] in {"sending", "running", "uncertain_execution"}, "attempt is not awaiting an executor")
            _need(attempt["executor_ref"] is None or attempt["executor_ref"] == executor_ref, "executor identity changed")
            self.db.execute("UPDATE attempts SET status='running',started_at=COALESCE(started_at,?),executor_ref=? WHERE id=?", (now, executor_ref, attempt_id))
            self.db.execute("UPDATE outbox SET status='acknowledged',acknowledged_at=? WHERE attempt_id=?", (now, attempt_id))
            self._set_execution_state(attempt, "running")
            self._event(attempt["program_id"], "execution_acknowledged", {"attempt_id": attempt_id, "executor_ref": executor_ref}, now)
            return self._claim_view(self._attempt(attempt_id))

    def _set_execution_state(self, attempt, state):
        _, problem = self._program(attempt["program_id"])
        op = next(op for op in problem["operations"] if op["id"] == attempt["operation_id"])
        op["state"] = state
        self.db.execute("UPDATE reservations SET state=? WHERE attempt_id=? AND active=1", (state, attempt["id"]))
        self._save(attempt["program_id"], problem)

    def heartbeat(self, attempt_id, *, fence, now, lease_s):
        now = _now(now)
        _int(lease_s, "lease_s", 1)
        with self._transaction():
            attempt = self._attempt(attempt_id, fence)
            _need(now >= attempt["created_at"], "heartbeat predates its intent")
            _need(attempt["status"] in _LIVE and now < attempt["lease_until"], "lease expired; reconcile executor before renewal")
            self.db.execute("UPDATE attempts SET lease_until=? WHERE id=?", (now + lease_s, attempt_id))
            return self._claim_view(self._attempt(attempt_id))

    def _verify_event(self, event, evidence, bindings, mode, now, verify_evidence):
        _need(event in EVENTS or event == "order_acceptance", "unknown evidence event")
        _need(isinstance(evidence, dict), "event evidence must be an object")
        _need(evidence.get("source_sha256") == bindings["source_sha256"], "evidence is bound to another source")
        _text(evidence.get("evidence_ref"), "evidence_ref")
        _int(evidence.get("observed_at"), "evidence.observed_at")
        _need(evidence["observed_at"] <= now, "evidence cannot come from the future")
        _need(evidence.get("expires_at") is None or type(evidence["expires_at"]) is int and now < evidence["expires_at"], "evidence expired")
        _need(callable(verify_evidence), "authenticated evidence verifier is required")
        role = "release_authority" if bindings.get("phase") == "release" or event == "order_acceptance" else "independent_reviewer"
        expected = {**bindings, "event": event, "now": now,
                    "required_role": role if event in {"independent_acceptance", "order_acceptance"} else None}
        checked = verify_evidence(event, deepcopy(evidence), deepcopy(expected))
        _need(isinstance(checked, dict) and checked.get("valid") is True, "evidence authentication failed")
        _need(isinstance(checked.get("roles", []), list) and all(isinstance(role, str) for role in checked.get("roles", [])),
              "authenticated roles must be an array")
        actor = _text(checked.get("actor"), "authenticated evidence actor")
        if mode is not None:
            _need(actor == mode["actor"], "evidence actor differs from dispatched actor")
        if event in {"independent_acceptance", "order_acceptance"}:
            _need(actor not in bindings["implementers"], "implementation cannot accept itself")
            _need(role in checked.get("roles", []), "authenticated acceptance role is required")
        recorded = {**deepcopy(evidence), "authenticated_actor": actor,
                    "authenticated_roles": list(checked.get("roles", []))}
        if checked.get("expires_at") is not None:
            deadline = _int(checked["expires_at"], "authenticated evidence expiry")
            _need(now < deadline, "authenticated evidence expired")
            recorded["expires_at"] = min(deadline, recorded.get("expires_at", deadline))
        return recorded

    def _source_orders(self, problem, mode, bindings):
        affected = {order["id"] for order in problem["orders"] if order["target_id"] == bindings["target_id"]}
        workspace = mode["workspace_resource"]
        if workspace:
            affected.update(op["order_id"] for op in problem["operations"]
                            if any(candidate["workspace_resource"] == workspace for candidate in op["modes"]))
        return affected

    def _invalidate_source_orders(self, problem, affected, *, observation_required=False, carried_artifacts=None):
        carried_artifacts = {} if carried_artifacts is None else carried_artifacts
        invalidated = {}
        for order in problem["orders"]:
            if order["id"] in affected:
                order["accepted_at"] = None
                if observation_required:
                    order["source_observation_required"] = True
        for op in problem["operations"]:
            if op["order_id"] in affected:
                if op["events"]:
                    invalidated[op["id"]] = deepcopy(op["events"])
                op["events"] = {}
                if op["state"] == "done":
                    if op["id"] in carried_artifacts:
                        op["events"]["artifact_ready"] = carried_artifacts[op["id"]]
                        if set(op["produces"]) != {"artifact_ready"}:
                            op["state"] = "blocked"
                            op["blocker"] = "artifact_reobservation_required"
                    elif op["phase"] in IMPLEMENTER_PHASES:
                        op["state"] = "blocked"
                        op["blocker"] = "artifact_reobservation_required"
                    else:
                        op["state"] = "pending"
                        op["blocker"] = "source_changed_reverification_required"
                self.db.execute("UPDATE reservations SET active=0 WHERE program_id=? AND operation_id=? AND state='reserved'",
                                (problem["id"], op["id"]))
        return invalidated

    def _authenticated_source_transition(self, problem, operation, mode, bindings, current, outcome, events,
                                         now, attempt_id, current_binding, verify_evidence):
        source_after = outcome["source_after"]
        _need(isinstance(source_after, str) and len(source_after) == 64 and all(char in "0123456789abcdef" for char in source_after),
              "source_after must be a lowercase SHA-256 digest")
        _need(mode["writes"] is True and outcome["status"] == "succeeded" and current_binding,
              "only a stopped authorized writer may advance its source")
        _need("artifact_ready" in events and "artifact_ready" in operation["produces"],
              "source transition requires authenticated artifact readiness")
        transition = {**bindings, "source_sha256": source_after,
            "previous_source_sha256": bindings["source_sha256"], "source_transition": True,
            "implementers": current["implementers"]}
        if outcome.get("revision_after") is not None:
            transition["revision"] = _text(outcome["revision_after"], "revision_after")
        artifact = self._verify_event("artifact_ready", events["artifact_ready"], transition, mode, now, verify_evidence)
        affected = self._source_orders(problem, mode, bindings)
        orders = {order["id"]: order for order in problem["orders"]}
        carried = {}
        for op in problem["operations"]:
            if (op["order_id"] in affected and op["state"] == "done" and op["phase"] in IMPLEMENTER_PHASES
                    and self._event_current(problem, op, "artifact_ready", now)):
                old_order = orders[op["order_id"]]
                if old_order["source_sha256"] != bindings["source_sha256"]:
                    # This transition proves only the actually observed old
                    # source -> new source, not a missing intermediate lineage.
                    continue
                previous = deepcopy(op["events"]["artifact_ready"])
                chain = previous.setdefault("source_transitions", [])
                chain.append({"from_source_sha256": old_order["source_sha256"], "source_sha256": source_after,
                    "scope_version": old_order["scope_version"], "attempt_id": attempt_id,
                    "evidence_ref": artifact["evidence_ref"], "observed_at": now})
                previous.update(carried_to_source_sha256=source_after,
                    carried_scope_version=old_order["scope_version"], source_transition_ref=attempt_id)
                carried[op["id"]] = previous
        invalidated = self._invalidate_source_orders(problem, affected, carried_artifacts=carried)
        for order in problem["orders"]:
            if order["id"] in affected:
                order["source_sha256"] = source_after
                order.pop("source_observation_required", None)
                if outcome.get("revision_after") is not None:
                    order["revision"] = outcome["revision_after"]
        self._event(problem["id"], "source_advanced_by_authenticated_writer", {"attempt_id": attempt_id,
            "previous_source_sha256": bindings["source_sha256"], "source_sha256": source_after,
            "affected_orders": sorted(affected), "invalidated_evidence": invalidated,
            "carried_artifact_operations": sorted(carried)}, now)
        return transition, artifact

    def finish(self, attempt_id, *, fence, now, outcome, events=None, verify_evidence=None, cost=None):
        """Record observed termination and authenticated typed events.

        ``outcome`` is ``{status, execution_stopped, ...}``.  The status is one of
        succeeded/failed/timed_out/rejected/cancelled.  Unless the trusted executor
        confirms ``execution_stopped: true``, capacity remains quarantined.  A
        successful worker exit alone never creates accepted evidence or delivery.
        """
        now = _now(now)
        _need(isinstance(outcome, dict) and outcome.get("status") in _OUTCOMES, "invalid execution outcome")
        _need(type(outcome.get("execution_stopped")) is bool, "authoritative execution_stopped observation is required")
        _need(cost is None or type(cost) in (int, float) and math.isfinite(cost) and cost >= 0, "invalid actual cost")
        events = {} if events is None else events
        _need(isinstance(events, dict), "events must be an object")
        canonical_json(outcome)
        canonical_json(events)
        with self._transaction():
            attempt = self._attempt(attempt_id, fence)
            _need(now >= attempt["created_at"], "completion predates its intent")
            if attempt["status"] == "finished":
                _need(json.loads(attempt["outcome"]) == outcome, "completed attempt is immutable")
                return self._claim_view(attempt)
            _need(attempt["status"] in _LIVE, "attempt is not live")
            if not outcome["execution_stopped"]:
                self.db.execute("UPDATE attempts SET status='uncertain_execution',outcome=?,cost=? WHERE id=?", (_json(outcome), cost, attempt_id))
                self.db.execute("UPDATE outbox SET status='uncertain_execution' WHERE attempt_id=?", (attempt_id,))
                self._set_execution_state(attempt, "uncertain_execution")
                self._event(attempt["program_id"], "execution_uncertain", {"attempt_id": attempt_id, "outcome": outcome}, now)
                return self._claim_view(self._attempt(attempt_id))
            _, problem = self._program(attempt["program_id"])
            operation = next(op for op in problem["operations"] if op["id"] == attempt["operation_id"])
            mode = json.loads(attempt["mode"])
            bindings = json.loads(attempt["bindings"])
            current = self._binding(problem, operation, mode)
            current_binding = all(bindings[key] == current[key] for key in ("source_sha256", "revision", "scope_version", "policy_snapshot", "target_id"))
            authenticated = {}
            evidence_errors = []
            for event in set(events) - set(operation["produces"]):
                evidence_errors.append({"event": event, "reason": "attempt cannot produce undeclared evidence events"})
            if outcome.get("source_after") is not None and outcome["source_after"] != bindings["source_sha256"]:
                try:
                    bindings, artifact = self._authenticated_source_transition(problem, operation, mode,
                        bindings, current, outcome, events, now, attempt_id, current_binding, verify_evidence)
                    authenticated["artifact_ready"] = artifact
                    current_binding = True
                except (ValueError, TypeError, KeyError) as exc:
                    evidence_errors.append({"event": "artifact_ready", "reason": "source_transition_rejected: " + str(exc)})
                    affected = self._source_orders(problem, mode, bindings)
                    invalidated = self._invalidate_source_orders(problem, affected, observation_required=True)
                    self._event(problem["id"], "source_observation_required", {"attempt_id": attempt_id,
                        "reported_source_sha256": outcome["source_after"], "affected_orders": sorted(affected),
                        "invalidated_evidence": invalidated}, now)
                    current_binding = False
            if outcome["status"] == "succeeded" and current_binding:
                for event, evidence in events.items():
                    if event in authenticated or event not in operation["produces"]:
                        continue
                    try:
                        authenticated[event] = self._verify_event(event, evidence, {**bindings,
                            "implementers": current["implementers"]}, mode, now, verify_evidence)
                    except (ValueError, TypeError, KeyError) as exc:
                        evidence_errors.append({"event": event, "reason": str(exc)})
            elif events:
                evidence_errors.append({"event": "*", "reason": "execution failed or source/policy binding changed"})
            operation["events"].update(authenticated)
            complete = current_binding and outcome["status"] == "succeeded" and all(
                self._event_current(problem, operation, event, now) for event in operation["produces"])
            operation["state"] = "done" if complete else "pending" if not current_binding else "blocked"
            operation["blocker"] = "" if complete else "source_changed_reverification_required" if not current_binding else "missing_authenticated_events" if outcome["status"] == "succeeded" else outcome["status"]
            operation["next_evaluation_at"] = now + problem["policy"]["dispatch_grace_s"]
            order = next(order for order in problem["orders"] if order["id"] == operation["order_id"])
            if order.get("source_observation_required"):
                operation["state"] = "blocked"
                operation["blocker"] = "source_observation_required"
            terminal_acceptance = False
            if (complete and order.get("acceptance_operation_id") == operation["id"]
                    and operation["phase"] == "release" and "independent_acceptance" in authenticated
                    and set(order["required_ids"]) <= set(operation["requirement_ids"])):
                members = [op for op in problem["operations"] if op["order_id"] == order["id"]]
                terminal_acceptance = (not any(package["order_id"] == order["id"] for package in problem["planning_packages"])
                    and all(op["state"] == "done" and all(self._event_current(problem, op, event, now) for event in op["produces"])
                            for op in members))
                if terminal_acceptance:
                    order["accepted_at"] = now
                    self._event(problem["id"], "order_accepted", {"order_id": order["id"],
                        "terminal_operation_id": operation["id"], "evidence": authenticated["independent_acceptance"]}, now)
            self.db.execute("UPDATE attempts SET status='finished',ended_at=?,outcome=?,evidence=?,cost=? WHERE id=?",
                            (now, _json(outcome), _json({"accepted": authenticated, "rejected": evidence_errors, "submitted": events}), cost, attempt_id))
            self.db.execute("UPDATE reservations SET active=0 WHERE attempt_id=? AND active=1", (attempt_id,))
            self.db.execute("UPDATE outbox SET status='complete' WHERE attempt_id=?", (attempt_id,))
            _advance_clock(problem, now)
            self._save(attempt["program_id"], problem)
            self._event(attempt["program_id"], "execution_finished", {"attempt_id": attempt_id, "outcome": outcome,
                "operation_state": operation["state"], "authenticated_events": sorted(authenticated), "evidence_errors": evidence_errors}, now)
            return {**self._claim_view(self._attempt(attempt_id)), "operation_state": operation["state"],
                    "order_accepted": terminal_acceptance, "evidence_errors": evidence_errors}

    def recover_execution(self, attempt_id, *, fence, now, observation, executor_ref=None, idempotent=False, verify_evidence=None, authorize=None):
        """Reconcile a stable executor request without assuming not-found is final.

        An executor-confirmed idempotency contract may resubmit the *same* request.
        Otherwise retry requires both ``definitive`` and ``prevents_late_execution``
        on ``not_executed``/``terminated``.  A provisional miss stays quarantined.
        Every observation names the submission fence that was queried. A new
        send receives a new fence; delayed callbacks cannot retire its capacity.
        """
        now = _now(now)
        _need(isinstance(observation, dict), "executor observation must be an object")
        state = observation.get("state")
        _need(state in {"running", "complete", "not_found", "not_executed", "terminated"}, "unknown executor observation")
        _int(fence, "recovery fence", 1)
        _need(observation.get("fence", fence) == fence, "executor observation is fenced")
        attempt = self._attempt(attempt_id, fence)
        reference = executor_ref or observation.get("executor_ref")
        if reference is not None:
            _text(reference, "executor_ref")
            _need(attempt["executor_ref"] is None or attempt["executor_ref"] == reference,
                  "executor observation identity changed")
        if state == "complete":
            result = self.finish(attempt_id, fence=fence, now=now,
                outcome=observation.get("outcome"), events=observation.get("events"),
                verify_evidence=verify_evidence, cost=observation.get("cost"))
            return {"action": "finished" if result["status"] == "finished" else "quarantine", **result}
        with self._transaction():
            attempt = self._attempt(attempt_id, fence)
            if reference is not None:
                _need(attempt["executor_ref"] is None or attempt["executor_ref"] == reference,
                      "executor observation identity changed")
            _need(now >= attempt["created_at"], "recovery predates its intent")
            if attempt["status"] == "finished":
                return {"action": "finished", **self._claim_view(attempt)}
            if state == "running":
                reference = executor_ref or observation.get("executor_ref")
                _text(reference, "executor_ref")
                _need(attempt["executor_ref"] is None or attempt["executor_ref"] == reference, "executor identity changed")
                _, problem = self._program(attempt["program_id"])
                self.db.execute("UPDATE attempts SET status='running',executor_ref=?,started_at=COALESCE(started_at,?),lease_until=? WHERE id=?",
                    (reference, now, now + problem["policy"]["dispatch_grace_s"], attempt_id))
                self.db.execute("UPDATE outbox SET status='acknowledged',acknowledged_at=? WHERE attempt_id=?", (now, attempt_id))
                self._set_execution_state(attempt, "running")
                action = "reattach"
            elif idempotent is True or state in {"not_executed", "terminated"} and observation.get("definitive") is True and observation.get("prevents_late_execution") is True:
                _, problem = self._program(attempt["program_id"])
                op = next(op for op in problem["operations"] if op["id"] == attempt["operation_id"])
                mode, original = json.loads(attempt["mode"]), json.loads(attempt["bindings"])
                current = self._binding(problem, op, mode)
                binding_current = all(current[key] == original[key] for key in ("source_sha256", "revision", "scope_version", "policy_snapshot", "target_id"))
                qualification_current = mode["valid_until"] is None or now < mode["valid_until"]
                independent = op["phase"] not in INDEPENDENT_PHASES or mode["actor"] not in current["implementers"]
                new_fence = self.db.execute("SELECT COALESCE(MAX(fence),0)+1 FROM attempts WHERE program_id=? AND operation_id=?",
                                            (attempt["program_id"], attempt["operation_id"])).fetchone()[0]
                new_binding = {**deepcopy(original), **deepcopy(current), "fence": new_fence,
                    "submission_generation": original.get("submission_generation", 1) + 1,
                    "previous_fence": attempt["fence"], "now": now, "recovery": True,
                    "lease_until": now + problem["policy"]["dispatch_grace_s"],
                    "previous_submission_sent_at": attempt["sent_at"] if attempt["sent_at"] is not None
                        else original.get("previous_submission_sent_at")}
                permission = None
                if binding_current and qualification_current and independent and callable(authorize):
                    permission = authorize(deepcopy(op), deepcopy(mode), deepcopy(new_binding))
                permitted = _allowed(permission)
                if permitted:
                    self._event(attempt["program_id"], "execution_submission_superseded", {
                        "attempt_id": attempt_id, "previous_fence": attempt["fence"], "new_fence": new_fence,
                        "previous_submission": self._claim_view(attempt), "observation": observation}, now)
                    self.db.execute("""UPDATE attempts SET status='intent',fence=?,bindings=?,authorization=?,lease_until=?,
                        executor_ref=NULL,sent_at=NULL,started_at=NULL,ended_at=NULL,outcome=NULL,evidence=NULL,cost=NULL WHERE id=?""",
                        (new_fence, _json(new_binding), _json(permission), new_binding["lease_until"], attempt_id))
                    self.db.execute("UPDATE outbox SET status='intent',sent_at=NULL,acknowledged_at=NULL,last_error=NULL WHERE attempt_id=?", (attempt_id,))
                    self._set_execution_state(attempt, "running")
                    action = "resubmit"
                else:
                    self.db.execute("UPDATE attempts SET status='uncertain_execution' WHERE id=?", (attempt_id,))
                    self.db.execute("UPDATE outbox SET status='uncertain_execution',last_error='resubmission_requires_current_authorization' WHERE attempt_id=?", (attempt_id,))
                    self._set_execution_state(attempt, "uncertain_execution")
                    action = "quarantine"
            else:
                self.db.execute("UPDATE attempts SET status='uncertain_execution' WHERE id=?", (attempt_id,))
                self.db.execute("UPDATE outbox SET status='uncertain_execution',last_error=? WHERE attempt_id=?", (_json(observation), attempt_id))
                self._set_execution_state(attempt, "uncertain_execution")
                action = "quarantine"
            self._event(attempt["program_id"], "execution_reconciled", {"attempt_id": attempt_id,
                "observation": observation, "action": action, "idempotent_executor": idempotent is True}, now)
            return {"action": action, **self._claim_view(self._attempt(attempt_id))}

    def retry_operation(self, program_id, operation_id, *, now, authorize, reason):
        now = _now(now)
        _text(reason, "retry reason")
        with self._transaction():
            _, problem = self._program(program_id)
            op = next((op for op in problem["operations"] if op["id"] == operation_id), None)
            _need(op is not None and op["state"] == "blocked", "only stopped blocked work can be retried")
            _need(not self.db.execute("SELECT 1 FROM reservations WHERE program_id=? AND operation_id=? AND active=1", (program_id, operation_id)).fetchone(), "execution resources are still held")
            count = self.db.execute("SELECT COUNT(*) FROM attempts WHERE program_id=? AND operation_id=?", (program_id, operation_id)).fetchone()[0]
            maximum = problem["policy"].get("max_attempts", 2)
            _int(maximum, "max_attempts", 1)
            _need(count < maximum, "retry limit exhausted; register investigation or rework")
            _need(callable(authorize) and _allowed(authorize(deepcopy(op), None, {"program_id": program_id,
                "operation_id": operation_id, "action": "retry", "reason": reason, "attempt_count": count})), "retry authorization denied")
            op["state"] = "pending"
            op["not_before"] = now
            op.pop("blocker", None)
            _advance_clock(problem, now)
            self._save(program_id, problem)
            self._event(program_id, "retry_authorized", {"operation_id": operation_id, "reason": reason}, now)
            return {"operation_id": operation_id, "state": "pending", "version": self.version(program_id)}

    def release_reservations(self, program_id, operation_ids, *, now, reason, authorize):
        """Authorized recovery may retire frozen future work, never live holds.

        This records a disruption rather than silently moving a promise.  A new
        complete verified plan is required before any further unstarted dispatch.
        """
        now = _now(now)
        _text(reason, "reservation recovery reason")
        _need(isinstance(operation_ids, list) and operation_ids and all(isinstance(value, str) for value in operation_ids)
              and len(set(operation_ids)) == len(operation_ids), "operation_ids must be a nonempty unique list")
        _need(callable(authorize), "reservation recovery authorization is required")
        with self._transaction():
            _, problem = self._program(program_id)
            _need(now >= problem["now"], "reservation recovery time cannot move backwards")
            operations = {op["id"]: op for op in problem["operations"]}
            decisions = []
            for identifier in operation_ids:
                op = operations.get(identifier)
                _need(op is not None, "unknown recovery operation")
                reservation = self.db.execute("SELECT * FROM reservations WHERE program_id=? AND operation_id=? AND active=1", (program_id, identifier)).fetchone()
                _need(reservation is not None and reservation["state"] == "reserved" and reservation["attempt_id"] is None,
                      "only unstarted future reservations can be released; live execution must be reconciled")
                mode = json.loads(reservation["mode"])
                bindings = self._binding(problem, op, mode, plan_id=reservation["plan_id"],
                    action="release_future_reservation", reason=reason, now=now,
                    reserved_start=reservation["start"], reserved_end=reservation["end"])
                decision = authorize(deepcopy(op), deepcopy(mode), deepcopy(bindings))
                _need(_allowed(decision), "reservation recovery authority denied")
                decisions.append({"operation_id": identifier, "authorization": decision})
                self.db.execute("UPDATE reservations SET active=0 WHERE id=?", (reservation["id"],))
                op.pop("dispatch_blocker", None)
                op.pop("dispatch_retry_at", None)
            _advance_clock(problem, now)
            self._save(program_id, problem)
            self.db.execute("UPDATE programs SET active_plan=NULL WHERE id=?", (program_id,))
            self._event(program_id, "future_reservations_released_for_recovery", {"operation_ids": operation_ids,
                "reason": reason, "decisions": decisions}, now)
            return {"released": list(operation_ids), "replan_required": True, "version": self.version(program_id),
                    "permission_granted": False, "program_completion_authorized": False}

    def accept_order(self, program_id, order_id, *, now, evidence, verify_evidence):
        """Release one WIP token after independent coverage and signed acceptance."""
        now = _now(now)
        with self._transaction():
            _, problem = self._program(program_id)
            order = next((order for order in problem["orders"] if order["id"] == order_id), None)
            _need(order is not None, "unknown order")
            operations = [op for op in problem["operations"] if op["order_id"] == order_id]
            _need(not any(package["order_id"] == order_id for package in problem["planning_packages"]), "unresolved planning package prevents acceptance")
            _need(order["released_at"] is not None, "unreleased order cannot be accepted")
            _need(all(op["state"] == "done" and all(self._event_current(problem, op, event, now) for event in op["produces"]) for op in operations), "required operations lack current authenticated evidence")
            covered = {rid for op in operations if self._event_current(problem, op, "independent_acceptance", now) for rid in op["requirement_ids"]}
            _need(set(order["required_ids"]) <= covered, "independent acceptance does not cover required scope")
            bindings = {"program_id": program_id, "program_revision": problem["revision"], "order_id": order_id,
                "target_id": order["target_id"], "revision": order["revision"], "scope_version": order["scope_version"],
                "source_sha256": order["source_sha256"], "policy_snapshot": problem["policy_snapshot"],
                "required_ids": order["required_ids"], "implementers": self._implementers(problem, order["target_id"])}
            verified = self._verify_event("order_acceptance", evidence, bindings, None, now, verify_evidence)
            if order["accepted_at"] is None:
                order["accepted_at"] = now
                order["acceptance_evidence"] = verified
                order.pop("acceptance_blocker", None)
                _advance_clock(problem, now)
                self._save(program_id, problem)
                self._event(program_id, "order_accepted", {"order_id": order_id, "evidence": verified}, now)
            elif order.get("acceptance_evidence") != verified:
                order["acceptance_evidence"] = verified
                _advance_clock(problem, now)
                self._save(program_id, problem)
                self._event(program_id, "order_acceptance_evidence_refreshed", {"order_id": order_id, "evidence": verified}, now)
            return {"accepted": True, "order_id": order_id, "accepted_at": order["accepted_at"],
                    "program_completion_authorized": False, "permission_granted": False}

    def scan(self, program_id, now=None):
        """Full periodic reconciliation; retains all work and quarantines leases."""
        now = _now(now)
        with self._transaction():
            _, problem = self._program(program_id)
            _need(now >= problem["now"], "scheduler time cannot move backwards")
            changed = now != problem["now"]
            span = problem["horizon_end"] - problem["now"]
            problem["now"] = now
            if now >= problem["horizon_end"]:
                problem["horizon_end"] = now + max(span, problem["policy"]["dispatch_grace_s"])
            problem["policy"]["freeze_until"] = max(now, problem["policy"]["freeze_until"])
            for attempt in self.db.execute("SELECT * FROM attempts WHERE program_id=? AND status IN ('intent','sending','running') AND lease_until<=?", (program_id, now)).fetchall():
                self.db.execute("UPDATE attempts SET status='uncertain_execution' WHERE id=?", (attempt["id"],))
                self.db.execute("UPDATE outbox SET status='uncertain_execution',last_error='lease expired; execution unconfirmed' WHERE attempt_id=?", (attempt["id"],))
                self.db.execute("UPDATE reservations SET state='uncertain_execution' WHERE attempt_id=? AND active=1", (attempt["id"],))
                next(op for op in problem["operations"] if op["id"] == attempt["operation_id"])["state"] = "uncertain_execution"
                self._event(program_id, "lease_expired_execution_held", {"attempt_id": attempt["id"]}, now)
                changed = True
            orders = {order["id"]: order for order in problem["orders"]}
            for op in problem["operations"]:
                if op["state"] == "done" and not all(self._event_current(problem, op, event, now) for event in op["produces"]):
                    op["state"] = "blocked" if op["phase"] in IMPLEMENTER_PHASES else "pending"
                    if op["state"] == "blocked":
                        op["blocker"] = "artifact_reobservation_required"
                    orders[op["order_id"]]["accepted_at"] = None
                    self._event(program_id, "evidence_expired_reverification_required", {"operation_id": op["id"]}, now)
                    changed = True
            for order in orders.values():
                accepted = order.get("acceptance_evidence")
                if order["accepted_at"] is not None and isinstance(accepted, dict) and accepted.get("expires_at") is not None and now >= accepted["expires_at"]:
                    order["accepted_at"] = None
                    order["acceptance_blocker"] = "order_acceptance_receipt_expired"
                    self._event(program_id, "order_acceptance_receipt_expired", {"order_id": order["id"]}, now)
                    changed = True
            if changed:
                self._save(program_id, problem)
            self.db.execute("UPDATE programs SET last_scan=?,last_scheduler_heartbeat=? WHERE id=?", (now, now, program_id))
            self._event(program_id, "ledger_scanned", {"operation_count": len(problem["operations"])}, now)
        return self.status(program_id, now)

    def status(self, program_id, now=None):
        with self._transaction():
            row, stored = self._program(program_id)
            now = stored["now"] if now is None else _now(now)
            problem = self._snapshot(row, stored)
            reservations = {item["operation_id"]: item for item in self._reservations(program_id)}
            backlog, counts = [], {}
            for op in problem["operations"]:
                reason, wakeup = self._ready_reason(problem, op, reservations.get(op["id"]), now)
                if reason is None and row["active_plan"] != reservations[op["id"]]["plan_id"]:
                    reason, wakeup = "stale_plan_requires_replan", now + problem["policy"]["dispatch_grace_s"]
                counts[op["state"]] = counts.get(op["state"], 0) + 1
                backlog.append({"operation_id": op["id"], "order_id": op["order_id"], "state": op["state"],
                    "structurally_ready": reason is None, "reason": reason, "next_wakeup_at": wakeup,
                    "phase": op["phase"], "requirement_ids": op["requirement_ids"]})
            return {"program_id": program_id, "version": row["version"], "input_digest": problem_digest(problem),
                "active_plan_id": row["active_plan"], "last_scan": row["last_scan"], "now": now,
                "operation_count": len(backlog), "state_counts": counts, "backlog": backlog,
                "ready": [item["operation_id"] for item in backlog if item["structurally_ready"]],
                "orders": problem["orders"], "reservations": problem["reservations"],
                "planning_packages": problem["planning_packages"],
                "next_wakeup_at": min((item["next_wakeup_at"] for item in backlog if item["next_wakeup_at"] is not None), default=None),
                "permission_granted": False, "program_completion_authorized": False}

    def health(self, program_id, now=None):
        # A separate watchdog must advance independently of a stopped scheduler.
        report = self.status(program_id, _now(now))
        row, problem = self._program(program_id)
        now = report["now"]
        grace = problem["policy"]["dispatch_grace_s"]
        operations = {op["id"]: op for op in problem["operations"]}
        reservations = {item["operation_id"]: item for item in self._reservations(program_id)}
        overdue = []
        overdue_evaluations = []
        for item in report["backlog"]:
            if item["structurally_ready"]:
                op = operations[item["operation_id"]]
                eligible_at = max(op["not_before"], reservations[op["id"]]["start"])
                if now - eligible_at > grace:
                    overdue.append({"operation_id": op["id"], "eligible_since": eligible_at,
                                    "overdue_by_s": now - eligible_at - grace})
            elif item["state"] in {"blocked", "pending"}:
                op = operations[item["operation_id"]]
                evaluation = op.get("dispatch_retry_at", op.get("next_evaluation_at"))
                if evaluation is not None and now > evaluation:
                    overdue_evaluations.append({"operation_id": op["id"], "reason": item["reason"],
                                                "next_evaluation_at": evaluation, "overdue_by_s": now - evaluation})
        stale_scan = row["last_scan"] is None or now - row["last_scan"] > problem["policy"].get("watchdog_s", 2 * grace)
        uncertain = [item["operation_id"] for item in report["backlog"] if item["state"] == "uncertain_execution"]
        return {"program_id": program_id, "healthy": not stale_scan and not overdue and not uncertain and not overdue_evaluations,
                "last_scan": row["last_scan"], "scan_overdue": stale_scan, "overdue_ready": overdue,
                "overdue_evaluations": overdue_evaluations,
                "uncertain_execution": uncertain, "operation_count": report["operation_count"],
                "watchdog_required": True, "program_completion_authorized": False}

    def attempts(self, program_id, *, operation_id=None):
        self._program(program_id)
        rows = self.db.execute("SELECT * FROM attempts WHERE program_id=? ORDER BY created_at,id", (program_id,)).fetchall()
        return [self._claim_view(row) for row in rows if operation_id is None or row["operation_id"] == operation_id]

    def outbox(self, program_id):
        self._program(program_id)
        return [dict(row) for row in self.db.execute("SELECT o.* FROM outbox o JOIN attempts a ON a.id=o.attempt_id WHERE a.program_id=? ORDER BY o.created_at,o.attempt_id", (program_id,))]

    def events(self, program_id, *, after=0):
        self._program(program_id)
        _int(after, "after", 0)
        return [{**dict(row), "payload": json.loads(row["payload"])} for row in self.db.execute("SELECT * FROM events WHERE program_id=? AND seq>? ORDER BY seq", (program_id, after))]

    def plans(self, program_id):
        self._program(program_id)
        return [json.loads(row["plan"]) for row in self.db.execute("SELECT plan FROM plans WHERE program_id=? ORDER BY committed_at,rowid", (program_id,))]

    def planning_basis(self, program_id, plan_id=None):
        """Retrieve the immutable input used by a committed plan and forecast."""
        row, _ = self._program(program_id)
        plan_id = row["active_plan"] if plan_id is None else plan_id
        plan = self.db.execute("SELECT * FROM plans WHERE program_id=? AND id=?", (program_id, plan_id)).fetchone()
        _need(plan is not None, "unknown committed plan")
        return {"problem": json.loads(plan["input_problem"]), "plan": json.loads(plan["plan"]),
                "input_version": plan["input_version"]}

    def record_forecast(self, program_id, forecast, *, expected_version=None):
        report = json.loads(_json(forecast))
        _text(report.get("id"), "forecast ID")
        with self._transaction():
            row, problem = self._program(program_id)
            _need(expected_version is None or expected_version == row["version"], "stale forecast input version")
            _need(report.get("problem_id") == program_id and report.get("revision") == problem["revision"]
                  and report.get("policy_snapshot") == problem["policy_snapshot"], "forecast binding is stale")
            known = {problem_digest(self._snapshot(row, problem))}
            known.update(json.loads(item[0])["input_digest"] for item in self.db.execute("SELECT plan FROM plans WHERE program_id=?", (program_id,)))
            _need(report.get("input_digest") in known, "forecast must bind a recorded planning input")
            digest = hashlib.sha256(canonical_json(report)).hexdigest()
            existing = self.db.execute("SELECT * FROM forecasts WHERE id=?", (report["id"],)).fetchone()
            if existing:
                _need(existing["program_id"] == program_id and existing["digest"] == digest, "forecast history is immutable")
            else:
                self.db.execute("INSERT INTO forecasts VALUES(?,?,?,?,?)", (report["id"], program_id, problem["now"], _json(report), digest))
                self._event(program_id, "forecast_recorded", {"forecast_id": report["id"], "sha256": digest}, problem["now"])
            return {"forecast_id": report["id"], "sha256": digest, "permission_granted": False}

    def forecasts(self, program_id):
        self._program(program_id)
        return [json.loads(row[0]) for row in self.db.execute("SELECT report FROM forecasts WHERE program_id=? ORDER BY created_at,rowid", (program_id,))]

    def _commitment_time_basis(self, problem, plan, recorded_at, due_at):
        """Prove elapsed time did not omit work assumed to have already begun.

        Sealed forecasts replay every reserved start as a floor.  A pending-only
        plan therefore has a safe adoption window before its first reservation.
        Once that start has passed, or work is in flight, a new input/forecast is
        required; no probability or duration distribution is shifted implicitly.
        """
        _need(recorded_at >= problem["now"], "commitment adoption cannot predate its planning input")
        _need(due_at >= recorded_at, "cannot adopt a new commitment with a past due date")
        _need(not any(order.get("source_observation_required") for order in problem["orders"]),
              "commitment needs a current trusted source observation")
        operations = {op["id"]: op for op in problem["operations"]}
        reservations = {row["operation_id"]: row for row in plan["reservations"]}
        remaining = []
        for op in operations.values():
            if op["state"] == "done":
                _need(all(self._event_current(problem, op, event, recorded_at) for event in op["produces"]),
                      "commitment evidence expired before adoption; reverify and forecast")
            else:
                remaining.append(op)
        if recorded_at > problem["now"]:
            _need(not problem["planning_packages"] and remaining
                  and all(op["state"] == "pending" and op["id"] in reservations for op in remaining),
                  "elapsed commitment time requires a complete pending-only future plan")
            _need(not any(order["released_at"] is not None and order["accepted_at"] is None for order in problem["orders"]),
                  "elapsed time for admitted unfinished work requires a fresh forecast")
            _need(all(recorded_at <= reservations[op["id"]]["start"] for op in remaining),
                  "commitment planning clock is stale; a scheduled start passed before adoption")
        for identifier, reservation in reservations.items():
            op = operations[identifier]
            mode = next(mode for mode in op["modes"] if mode["id"] == reservation["mode_id"])
            _need(mode["valid_until"] is None or mode["valid_until"] >= reservation["end"],
                  "commitment qualification expires before reserved completion")
            for edge in op["depends_on"]:
                producer = operations[edge["operation_id"]]
                if producer["id"] not in reservations:
                    _need(self._event_current(problem, producer, edge["event"], max(recorded_at, reservation["start"])),
                          "commitment dependency evidence expires before its scheduled use")
        for order in problem["orders"]:
            evidence = order.get("acceptance_evidence")
            if order["accepted_at"] is not None and isinstance(evidence, dict) and evidence.get("expires_at") is not None:
                _need(evidence["expires_at"] > recorded_at, "retained order acceptance expired before commitment adoption")
        return {"planning_at": problem["now"], "assessed_at": recorded_at,
                "latest_prestart_adoption_at": min((reservations[op["id"]]["start"] for op in remaining
                    if op["id"] in reservations), default=problem["now"])}

    def record_commitment(self, program_id, commitment, *, authorize, now=None):
        """Append an authorized baseline/change; never rewrite an earlier promise."""
        from .forecast import assess_commitment
        value = json.loads(_json(commitment))
        for key in ("id", "order_id", "forecast_id", "plan_id", "authorizer", "risk_rule"):
            _text(value.get(key), "commitment." + key)
        _int(value.get("due_at"), "commitment.due_at")
        _need(type(value.get("min_probability")) in (int, float) and 0 < value["min_probability"] <= 1,
              "commitment requires an explicit probability risk threshold")
        with self._transaction():
            program_row, problem = self._program(program_id)
            recorded_at = _now(now)
            digest = hashlib.sha256(canonical_json(value)).hexdigest()
            existing = self.db.execute("SELECT * FROM commitments WHERE id=?", (value["id"],)).fetchone()
            if existing:
                _need(existing["program_id"] == program_id and existing["digest"] == digest, "commitment baseline is immutable")
                return {"commitment_id": value["id"], "sha256": digest, "authorized": True,
                        "already_recorded": True, "program_completion_authorized": False}
            order = next((item for item in problem["orders"] if item["id"] == value["order_id"]), None)
            _need(order is not None, "unknown commitment order")
            for key in ("scope_version", "source_sha256", "revision"):
                _need(value.get(key) == order[key], "commitment binding is stale: " + key)
            _need(value.get("policy_snapshot") == problem["policy_snapshot"], "commitment policy is stale")
            forecast_row = self.db.execute("SELECT * FROM forecasts WHERE id=? AND program_id=?", (value["forecast_id"], program_id)).fetchone()
            plan_row = self.db.execute("SELECT * FROM plans WHERE id=? AND program_id=?", (value["plan_id"], program_id)).fetchone()
            _need(forecast_row is not None and plan_row is not None, "commitment must refer to retained forecast and verified plan")
            _need(program_row["active_plan"] == value["plan_id"] and program_row["version"] == plan_row["input_version"] + 1,
                  "commitment planning input is stale; replan and forecast the current complete ledger")
            input_problem = json.loads(plan_row["input_problem"])
            input_orders = {item["id"]: item for item in input_problem["orders"]}
            _need(input_problem["revision"] == problem["revision"] and input_problem["policy_snapshot"] == problem["policy_snapshot"]
                  and input_orders[value["order_id"]]["source_sha256"] == order["source_sha256"], "commitment planning basis is stale")
            plan = json.loads(plan_row["plan"])
            time_basis = self._commitment_time_basis(input_problem, plan, recorded_at, value["due_at"])
            decision = assess_commitment(input_problem, plan, json.loads(forecast_row["report"]),
                value["order_id"], value["due_at"], min_probability=value["min_probability"])
            _need(decision.get("supported") is True or decision.get("eligible") is True,
                  "forecast does not support the stated commitment policy")
            _need(callable(authorize), "commitment authorization callback is required")
            permission = authorize(deepcopy(value), {"program_id": program_id, "order": deepcopy(order),
                "decision": deepcopy(decision), "policy_snapshot": problem["policy_snapshot"],
                "time_basis": deepcopy(time_basis)})
            _need(isinstance(permission, dict) and permission.get("allowed") is True
                  and permission.get("actor") == value["authorizer"], "commitment authority denied or unbound")
            if existing is None:
                previous = self.db.execute("SELECT id FROM commitments WHERE program_id=? AND order_id=? ORDER BY rowid DESC LIMIT 1", (program_id, value["order_id"])).fetchone()
                _need(previous is None or value.get("supersedes") == previous["id"], "commitment change must explicitly reference the previous baseline")
                self.db.execute("INSERT INTO commitments VALUES(?,?,?,?,?,?,?)", (value["id"], program_id,
                    value["order_id"], recorded_at, _json(value), _json(permission), digest))
                _advance_clock(problem, recorded_at)
                self._save(program_id, problem)
                self._event(program_id, "commitment_recorded", {"commitment_id": value["id"],
                    "order_id": value["order_id"], "due_at": value["due_at"], "supersedes": value.get("supersedes"),
                    "time_basis": time_basis}, recorded_at)
            return {"commitment_id": value["id"], "sha256": digest, "authorized": True,
                    "program_completion_authorized": False, "time_basis": time_basis}

    def commitments(self, program_id):
        self._program(program_id)
        return [json.loads(row[0]) for row in self.db.execute("SELECT commitment FROM commitments WHERE program_id=? ORDER BY created_at,rowid", (program_id,))]

    def metrics(self, program_id, *, now=None, since=None):
        """Count accepted orders, attempts and censored work in distinct units."""
        _, problem = self._program(program_id)
        now = problem["now"] if now is None else _now(now)
        since = min((order["created_at"] for order in problem["orders"]), default=now) if since is None else _now(since)
        _need(since <= now, "metric window starts after its end")
        orders = problem["orders"]
        accepted = [order for order in orders if order["accepted_at"] is not None and since <= order["accepted_at"] <= now]
        attempts = [attempt for attempt in self.attempts(program_id) if attempt["created_at"] <= now and (attempt["ended_at"] is None or attempt["ended_at"] >= since)]
        occupancy = sum(max(0, min(order["accepted_at"] if order["accepted_at"] is not None else now, now)
                            - max(order["released_at"], since)) for order in orders if order["released_at"] is not None)
        elapsed = now - since
        return {"program_id": program_id, "window": {"since": since, "until": now},
            "accepted_orders": len(accepted), "attempt_count": len(attempts),
            "unfinished_orders": sum(order["accepted_at"] is None for order in orders),
            "admitted_wip": sum(order["released_at"] is not None and order["accepted_at"] is None for order in orders),
            "wip_time_s": occupancy, "mean_wip": occupancy / elapsed if elapsed else None,
            "throughput_orders_per_s": len(accepted) / elapsed if elapsed else None,
            "order_lead_times_s": [order["accepted_at"] - order["created_at"] for order in accepted],
            "release_to_acceptance_s": [order["accepted_at"] - order["released_at"] for order in accepted],
            "failed_attempts": sum(attempt["outcome"] is not None and attempt["outcome"]["status"] != "succeeded" for attempt in attempts),
            "censored_attempts": sum(attempt["status"] != "finished" for attempt in attempts),
            "actual_cost": sum(attempt["cost"] or 0 for attempt in attempts),
            "window_boundary_censoring_included": True, "predicts_individual_due_date": False,
            "program_completion_authorized": False}
