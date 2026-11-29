"""SQLite persistence for approved circuit plans.

Admission is a read-modify-write cycle: load the effective plans, evaluate
the candidate against them and, only if it passes, replace/insert the plan.
The whole cycle runs inside a ``BEGIN IMMEDIATE`` transaction, so concurrent
applications are serialised and each commit is checked against all plans
approved before it.

Topology activation
-------------------
Approved plans are only meaningful against the topology they were admitted
for.  Every stored plan therefore carries the fingerprint of that topology,
and the database records which fingerprint is currently *active*.

On startup the service compares its own topology fingerprint with the active
one.  When they differ, all effective plans are re-evaluated against the new
topology without holding the write lock.  Only if every scenario (normal
operation plus each single-cable cut) is serviceable is the activation
committed, with a compare-and-swap on the state version so that approvals,
rejections or deletions made by another instance during the evaluation are
never silently lost: the snapshot is re-read and checked again.  If the
plans cannot be served, startup is refused and nothing in the database is
changed, so the previous topology stays in effect.

Once activation has been committed, any instance still running the old
topology sees ``applied_topology != its own fingerprint`` and refuses to
record decisions, which forces the caller to retry against the new
topology.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Tuple

from .engine import CircuitPlan, Evaluation, evaluate
from .topology import Topology
from .util import display_number

MAX_ACTIVATION_ATTEMPTS = 10


class RepositoryStateError(RuntimeError):
    """Base class for state-related failures."""


class TopologyActivationError(RepositoryStateError):
    """The configured topology cannot be activated against stored plans."""

    def __init__(self, message: str):
        self.message = message
        self.topology: Optional[Topology] = None
        self.evaluation: Optional[Evaluation] = None
        self.previous_fingerprint: Optional[str] = None
        self.previous_name: Optional[str] = None
        super().__init__(message)


def activation_failure(
    topology: Topology,
    evaluation: Optional[Evaluation] = None,
    previous_fingerprint: Optional[str] = None,
    previous_name: Optional[str] = None,
    detail: Optional[str] = None,
) -> TopologyActivationError:
    error = TopologyActivationError(
        describe_activation_failure(
            topology, evaluation, previous_fingerprint, previous_name, detail
        )
    )
    error.topology = topology
    error.evaluation = evaluation
    error.previous_fingerprint = previous_fingerprint
    error.previous_name = previous_name
    return error


def describe_activation_failure(
    topology: Topology,
    evaluation: Optional[Evaluation] = None,
    previous_fingerprint: Optional[str] = None,
    previous_name: Optional[str] = None,
    detail: Optional[str] = None,
) -> str:
    """Human-readable takeover failure, including every blocked link."""

    lines = [
        f'startup refused: topology "{topology.name}" '
        f"(fingerprint {topology.fingerprint[:16]}) cannot serve every "
        "effective circuit",
    ]
    if previous_fingerprint is None:
        lines.append("previously active topology: none (legacy database)")
    else:
        lines.append(
            "previously active topology: "
            f'"{previous_name or "unknown"}" '
            f"(fingerprint {previous_fingerprint[:16]})"
        )
    if detail:
        lines.append(detail)
    lines.append(
        "the previously active topology, effective plans and approval "
        "history are unchanged"
    )
    if evaluation is not None:
        lines.append(
            f"effective circuits checked: {evaluation.circuit_count}; "
            f"scenarios checked: {evaluation.scenarios_checked}"
        )
        lines.append(
            "failed scenarios: "
            + ", ".join(
                rejection.scenario_id for rejection in evaluation.rejections
            )
        )
        for rejection in evaluation.rejections:
            lines.append(
                f"  scenario {rejection.scenario_id}: {rejection.summary}"
            )
            for link in rejection.blocked_links:
                location = f"{link.get('from')}->{link.get('to')}"
                reason = link.get("reason")
                if reason == "overloaded":
                    extra = (
                        f"load {display_number(link.get('load'))}/"
                        f"{display_number(link.get('capacity'))}, "
                        f"circuits {', '.join(link.get('circuits') or [])}"
                    )
                elif reason == "cable_down":
                    extra = f"cable {link.get('cable')} is down"
                else:
                    extra = "link does not exist in the new topology"
                lines.append(f"    blocked link {location}: {reason} ({extra})")
    return "\n".join(lines)


class StateSupersededError(RepositoryStateError):
    """This instance's topology is no longer the active one."""

    def __init__(
        self,
        topology: Topology,
        active_fingerprint: Optional[str],
        active_name: Optional[str] = None,
    ):
        self.topology = topology
        self.active_fingerprint = active_fingerprint
        self.active_name = active_name
        super().__init__(
            "the active topology was replaced while this application was in "
            "flight; no decision was recorded. Retry the request against an "
            "instance using the active topology"
            + (
                f' ("{active_name}")'
                if active_name
                else ""
            )
        )


@dataclass
class ActivationOutcome:
    adopted: bool
    previous_fingerprint: Optional[str]
    evaluation: Optional[Evaluation]

    def to_dict(self) -> dict:
        return {
            "adopted": self.adopted,
            "previous_topology_fingerprint": self.previous_fingerprint,
            "scenarios_checked": (
                self.evaluation.scenarios_checked if self.evaluation else None
            ),
            "effective_circuits": (
                self.evaluation.circuit_count if self.evaluation else None
            ),
        }


class CircuitRepository:
    def __init__(self, database_path: str, topology: Topology):
        self.database_path = database_path
        self.topology = topology
        self.fingerprint = topology.fingerprint
        directory = os.path.dirname(os.path.abspath(database_path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        self._lock = threading.RLock()
        self.activation = ActivationOutcome(False, None, None)
        self._initialise()

    # ------------------------------------------------------------------ setup
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path, timeout=30.0, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=30000")
        return connection

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            yield connection
        finally:
            connection.close()

    @staticmethod
    def _table_columns(connection: sqlite3.Connection, table: str) -> set:
        return {
            row["name"]
            for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }

    def _create_schema(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS metadata (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS circuits (
                circuit_id   TEXT PRIMARY KEY,
                bandwidth    REAL NOT NULL CHECK (bandwidth > 0),
                primary_path TEXT NOT NULL,
                backup_path  TEXT NOT NULL,
                updated_at   TEXT NOT NULL DEFAULT (
                    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                )
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS decisions (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                circuit_id   TEXT NOT NULL,
                approved     INTEGER NOT NULL,
                bandwidth    REAL NOT NULL,
                primary_path TEXT NOT NULL,
                backup_path  TEXT NOT NULL,
                detail       TEXT,
                created_at   TEXT NOT NULL DEFAULT (
                    strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                )
            )
            """
        )
        # Databases created by earlier releases have no fingerprint columns;
        # their rows are treated as legacy and adopted once they have been
        # validated against the configured topology.
        if "topology_fingerprint" not in self._table_columns(
            connection, "circuits"
        ):
            connection.execute(
                "ALTER TABLE circuits ADD COLUMN topology_fingerprint TEXT"
            )
        if "topology_fingerprint" not in self._table_columns(
            connection, "decisions"
        ):
            connection.execute(
                "ALTER TABLE decisions ADD COLUMN topology_fingerprint TEXT"
            )
        connection.execute(
            "INSERT OR IGNORE INTO metadata (key, value) VALUES "
            "('state_version', '0')"
        )

    def _initialise(self) -> None:
        with self._lock, self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
        with self._transaction() as connection:
            self._create_schema(connection)
        self.activation = self._activate()

    # ------------------------------------------------------------- metadata
    @staticmethod
    def _meta(connection: sqlite3.Connection, key: str) -> Optional[str]:
        row = connection.execute(
            "SELECT value FROM metadata WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    @staticmethod
    def _set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
        connection.execute(
            "INSERT INTO metadata (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    @staticmethod
    def _version(connection: sqlite3.Connection) -> int:
        raw = CircuitRepository._meta(connection, "state_version")
        return int(raw) if raw is not None else 0

    @staticmethod
    def _bump_version(connection: sqlite3.Connection) -> None:
        connection.execute(
            "UPDATE metadata SET value = CAST(value AS INTEGER) + 1 "
            "WHERE key = 'state_version'"
        )

    def _applied_fingerprint(
        self, connection: sqlite3.Connection
    ) -> Optional[str]:
        return self._meta(connection, "applied_topology")

    def is_active(self) -> bool:
        with self._lock, self._connection() as connection:
            return self._applied_fingerprint(connection) == self.fingerprint

    def active_topology(self) -> Tuple[Optional[str], Optional[str]]:
        """Return ``(fingerprint, name)`` of the active topology."""

        with self._lock, self._connection() as connection:
            return (
                self._applied_fingerprint(connection),
                self._meta(connection, "applied_topology_name"),
            )

    def _assert_active(self, connection: sqlite3.Connection) -> None:
        applied = self._applied_fingerprint(connection)
        if applied != self.fingerprint:
            raise StateSupersededError(
                self.topology,
                applied,
                self._meta(connection, "applied_topology_name"),
            )

    # --------------------------------------------------------- activation
    def _read_snapshot(
        self,
    ) -> Tuple[List[CircuitPlan], Optional[str], Optional[str], int]:
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN")
            try:
                plans = [
                    self._row_to_plan(row)
                    for row in connection.execute(
                        "SELECT * FROM circuits ORDER BY circuit_id"
                    ).fetchall()
                ]
                applied = self._applied_fingerprint(connection)
                name = self._meta(connection, "applied_topology_name")
                version = self._version(connection)
            finally:
                connection.execute("COMMIT")
        return plans, applied, name, version

    def _commit_activation(
        self,
        expected_applied: Optional[str],
        expected_version: int,
    ) -> Tuple[bool, Optional[str], Optional[str]]:
        """Compare-and-swap the active topology.

        Returns ``(committed, previous_fingerprint, previous_name)``.
        ``committed`` is ``False`` when another writer changed the state
        since the snapshot was taken (the caller must re-read and
        re-evaluate).

        The swap happens in a single ``BEGIN IMMEDIATE`` transaction, so it
        is atomic across processes: either the new topology becomes active
        for everybody, or nothing at all changes.
        """

        with self._transaction() as connection:
            applied = self._applied_fingerprint(connection)
            version = self._version(connection)
            if applied == self.fingerprint:
                # Another instance activated the same topology meanwhile.
                return True, applied, self._meta(
                    connection, "applied_topology_name"
                )
            if applied != expected_applied or version != expected_version:
                return False, applied, self._meta(
                    connection, "applied_topology_name"
                )

            previous_name = self._meta(connection, "applied_topology_name")
            connection.execute(
                "UPDATE circuits SET topology_fingerprint = ? "
                "WHERE topology_fingerprint IS NULL OR topology_fingerprint <> ?",
                (self.fingerprint, self.fingerprint),
            )
            # Approval history is deliberately not rewritten: each decision
            # stays attributed to the topology it was actually taken under.
            # Only the effective plans have been re-validated against the new
            # topology and may carry its fingerprint.
            self._set_meta(connection, "applied_topology", self.fingerprint)
            self._set_meta(
                connection, "applied_topology_name", self.topology.name
            )
            self._bump_version(connection)
        return True, applied, previous_name

    def _read_state(self) -> Tuple[Optional[str], Optional[str], int]:
        with self._lock, self._connection() as connection:
            connection.execute("BEGIN")
            try:
                return (
                    self._applied_fingerprint(connection),
                    self._meta(connection, "applied_topology_name"),
                    self._version(connection),
                )
            finally:
                connection.execute("COMMIT")

    def _activate(self) -> ActivationOutcome:
        plans, applied, applied_name, version = self._read_snapshot()
        if applied == self.fingerprint:
            # Same topology as the last active one: nothing to re-validate,
            # so a restart never changes the effective plans or history.
            return ActivationOutcome(False, applied, None)

        previous = applied
        previous_name = applied_name
        last_evaluation: Optional[Evaluation] = None
        for _ in range(MAX_ACTIVATION_ATTEMPTS):
            if applied == self.fingerprint:
                return ActivationOutcome(True, previous, last_evaluation)

            evaluation = evaluate(self.topology, plans)
            last_evaluation = evaluation

            if evaluation.approved:
                committed, _, _ = self._commit_activation(applied, version)
                if committed:
                    return ActivationOutcome(True, previous, evaluation)
            else:
                # The evaluation may have rejected plans that another
                # instance removed or replaced meanwhile.  Only report
                # failure for the state that is still current.
                current_applied, current_name, current_version = self._read_state()
                if (
                    current_applied == applied
                    and current_version == version
                ):
                    raise activation_failure(
                        self.topology,
                        evaluation,
                        previous,
                        previous_name,
                    )
                applied_name = current_name

            # The effective set changed while it was being validated (an
            # approval, rejection or deletion by another instance).  Take a
            # fresh snapshot and validate that instead.
            plans, applied, applied_name, version = self._read_snapshot()
            if applied != self.fingerprint:
                previous = applied
                previous_name = applied_name

        raise activation_failure(
            self.topology,
            last_evaluation,
            previous,
            previous_name,
            detail=(
                "the effective plan set kept changing during takeover "
                f"({MAX_ACTIVATION_ATTEMPTS} attempts); retry the restart"
            ),
        )

    # ------------------------------------------------------------------ reads
    @staticmethod
    def _row_to_plan(row: sqlite3.Row) -> CircuitPlan:
        return CircuitPlan(
            circuit_id=row["circuit_id"],
            bandwidth=float(row["bandwidth"]),
            primary_path=tuple(json.loads(row["primary_path"])),
            backup_path=tuple(json.loads(row["backup_path"])),
        )

    def load_plans(self, connection: Optional[sqlite3.Connection] = None) -> List[CircuitPlan]:
        sql = "SELECT * FROM circuits ORDER BY circuit_id"
        if connection is not None:
            rows = connection.execute(sql).fetchall()
        else:
            with self._lock, self._connection() as own:
                rows = own.execute(sql).fetchall()
        return [self._row_to_plan(row) for row in rows]

    def get(self, circuit_id: str) -> Optional[CircuitPlan]:
        with self._lock, self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM circuits WHERE circuit_id = ?", (circuit_id,)
            ).fetchone()
        return self._row_to_plan(row) if row else None

    def list_decisions(self, circuit_id: Optional[str] = None) -> List[dict]:
        sql = "SELECT * FROM decisions"
        params: Tuple = ()
        if circuit_id is not None:
            sql += " WHERE circuit_id = ?"
            params = (circuit_id,)
        sql += " ORDER BY id"
        with self._lock, self._connection() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [
            {
                "id": row["id"],
                "circuit_id": row["circuit_id"],
                "approved": bool(row["approved"]),
                "bandwidth": row["bandwidth"],
                "primary_path": json.loads(row["primary_path"]),
                "backup_path": json.loads(row["backup_path"]),
                "detail": json.loads(row["detail"]) if row["detail"] else None,
                "topology_fingerprint": row["topology_fingerprint"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # ----------------------------------------------------------------- writes
    def delete(self, circuit_id: str) -> bool:
        with self._transaction() as connection:
            self._assert_active(connection)
            cursor = connection.execute(
                "DELETE FROM circuits WHERE circuit_id = ?", (circuit_id,)
            )
            if cursor.rowcount > 0:
                self._bump_version(connection)
            return cursor.rowcount > 0

    def preview(
        self, candidate: CircuitPlan
    ) -> Tuple[Evaluation, Optional[CircuitPlan]]:
        """Evaluate ``candidate`` without writing anything."""

        with self._lock, self._connection() as connection:
            self._assert_active(connection)
            rows = connection.execute("SELECT * FROM circuits").fetchall()
            existing: Dict[str, CircuitPlan] = {
                row["circuit_id"]: self._row_to_plan(row) for row in rows
            }
            previous = existing.get(candidate.circuit_id)
            existing[candidate.circuit_id] = candidate
            return evaluate(self.topology, list(existing.values())), previous

    def decide_and_store(
        self,
        candidate: CircuitPlan,
    ) -> Tuple[Evaluation, Optional[CircuitPlan]]:
        """Atomically evaluate ``candidate`` and commit it when approved.

        On rejection nothing is written to ``circuits``, so the previously
        approved plan (if any) remains effective.  If this instance's
        topology has been superseded (even if the request arrived before the
        takeover), ``StateSupersededError`` is raised without recording a
        decision.
        """

        with self._transaction() as connection:
            self._assert_active(connection)
            rows = connection.execute("SELECT * FROM circuits").fetchall()
            existing: Dict[str, CircuitPlan] = {
                row["circuit_id"]: self._row_to_plan(row) for row in rows
            }
            previous = existing.get(candidate.circuit_id)
            existing[candidate.circuit_id] = candidate
            evaluation = evaluate(self.topology, list(existing.values()))

            connection.execute(
                """
                INSERT INTO decisions
                    (circuit_id, approved, bandwidth, primary_path,
                     backup_path, detail, topology_fingerprint)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate.circuit_id,
                    1 if evaluation.approved else 0,
                    candidate.bandwidth,
                    json.dumps(list(candidate.primary_path)),
                    json.dumps(list(candidate.backup_path)),
                    json.dumps(evaluation.to_dict(), ensure_ascii=False),
                    self.fingerprint,
                ),
            )

            if evaluation.approved:
                connection.execute(
                    """
                    INSERT INTO circuits
                        (circuit_id, bandwidth, primary_path, backup_path,
                         updated_at, topology_fingerprint)
                    VALUES (?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?)
                    ON CONFLICT(circuit_id) DO UPDATE SET
                        bandwidth = excluded.bandwidth,
                        primary_path = excluded.primary_path,
                        backup_path = excluded.backup_path,
                        updated_at = excluded.updated_at,
                        topology_fingerprint = excluded.topology_fingerprint
                    """,
                    (
                        candidate.circuit_id,
                        candidate.bandwidth,
                        json.dumps(list(candidate.primary_path)),
                        json.dumps(list(candidate.backup_path)),
                        self.fingerprint,
                    ),
                )
            self._bump_version(connection)

        return evaluation, previous

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            finally:
                connection.close()
