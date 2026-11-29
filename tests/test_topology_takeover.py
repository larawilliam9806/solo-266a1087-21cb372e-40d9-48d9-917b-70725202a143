"""Topology replacement / restart takeover behaviour."""

import json
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import storage
from app.main import create_app
from app.storage import TopologyActivationError
from app.topology import load_topology, parse_topology

TOPOLOGY_PATH = Path(__file__).resolve().parent.parent / "topology.json"
BASE_TOPOLOGY = load_topology(str(TOPOLOGY_PATH))
BASE_CLIENT_PLAN = {
    "circuit_id": "C-1",
    "bandwidth": 10,
    "primary_path": ["PE-1", "PE-2", "PE-3"],
    "backup_path": ["PE-1", "PE-5", "PE-4", "PE-3"],
}


def post(client, payload):
    return client.post("/circuits/approve", json=payload)


def database_snapshot(path):
    """Content of the tables that matter for takeover decisions.

    Fingerprint columns are included when the schema has them.  For a
    pre-migration database they do not exist yet, so comparisons are made
    against the same column set on both sides.
    """

    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        tables = {}
        for table in ("circuits", "decisions", "metadata"):
            exists = connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if not exists:
                tables[table] = None
                continue
            columns = [
                row["name"]
                for row in connection.execute(
                    f"PRAGMA table_info({table})"
                ).fetchall()
                if row["name"] != "topology_fingerprint"
            ]
            projection = ", ".join(columns)
            tables[table] = [
                dict(row)
                for row in connection.execute(
                    f"SELECT {projection} FROM {table} ORDER BY 1"
                ).fetchall()
            ]
        return tables


def changed_topology(**overrides):
    document = json.loads(TOPOLOGY_PATH.read_text(encoding="utf-8"))
    document.update(overrides)
    return parse_topology(document)


def topology_without_link(source, target):
    document = json.loads(TOPOLOGY_PATH.read_text(encoding="utf-8"))
    document["links"] = [
        link
        for link in document["links"]
        if not (link["from"] == source and link["to"] == target)
    ]
    return parse_topology(document)


def topology_with_capacity(source, target, capacity):
    document = json.loads(TOPOLOGY_PATH.read_text(encoding="utf-8"))
    for link in document["links"]:
        if link["from"] == source and link["to"] == target:
            link["capacity"] = capacity
    return parse_topology(document)


LEGACY_SCHEMA = """
CREATE TABLE circuits (
    circuit_id   TEXT PRIMARY KEY,
    bandwidth    REAL NOT NULL CHECK (bandwidth > 0),
    primary_path TEXT NOT NULL,
    backup_path  TEXT NOT NULL,
    updated_at   TEXT NOT NULL DEFAULT (
        strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
    )
);
CREATE TABLE decisions (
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
);
"""


def make_legacy_database(path, plans, decisions):
    connection = sqlite3.connect(path)
    connection.executescript(LEGACY_SCHEMA)
    for plan in plans:
        connection.execute(
            "INSERT INTO circuits (circuit_id, bandwidth, primary_path, "
            "backup_path) VALUES (?, ?, ?, ?)",
            (
                plan["circuit_id"],
                plan["bandwidth"],
                json.dumps(plan["primary_path"]),
                json.dumps(plan["backup_path"]),
            ),
        )
    for decision in decisions:
        connection.execute(
            "INSERT INTO decisions (circuit_id, approved, bandwidth, "
            "primary_path, backup_path, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (
                decision["circuit_id"],
                decision["approved"],
                decision["bandwidth"],
                json.dumps(decision["primary_path"]),
                json.dumps(decision["backup_path"]),
                json.dumps({"status": "approved"}),
            ),
        )
    connection.commit()
    connection.close()


# --------------------------------------------------------------------------- #
# Legacy databases
# --------------------------------------------------------------------------- #
def test_legacy_database_is_adopted_without_manual_conversion(tmp_path):
    database = str(tmp_path / "legacy.sqlite3")
    make_legacy_database(
        database,
        plans=[BASE_CLIENT_PLAN],
        decisions=[{**BASE_CLIENT_PLAN, "approved": 1}],
    )
    legacy_before = database_snapshot(database)
    assert legacy_before["metadata"] is None

    app = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(app) as client:
        assert client.get("/health").json()["status"] == "ok"
        listing = client.get("/circuits").json()
        assert listing["count"] == 1
        assert listing["circuits"][0]["circuit_id"] == "C-1"
        decisions = client.get("/circuits/C-1/decisions").json()
        assert decisions["count"] == 1
        assert decisions["decisions"][0]["approved"] is True
        assert client.get("/network/state").json()["feasible"] is True

    after = database_snapshot(database)
    # Plans and history keep their values; only the fingerprint is attached.
    assert [row["circuit_id"] for row in after["circuits"]] == ["C-1"]
    assert after["decisions"][0]["approved"] == 1
    assert after["decisions"][0]["detail"] == json.dumps({"status": "approved"})


def test_legacy_database_not_satisfying_new_topology_is_refused(tmp_path):
    database = str(tmp_path / "legacy-bad.sqlite3")
    make_legacy_database(
        database,
        plans=[BASE_CLIENT_PLAN],
        decisions=[{**BASE_CLIENT_PLAN, "approved": 1}],
    )
    before = database_snapshot(database)
    new_topology = topology_without_link("PE-1", "PE-2")

    with pytest.raises(TopologyActivationError) as excinfo:
        create_app(topology=new_topology, database_path=database)

    message = str(excinfo.value)
    assert "PE-1->PE-2" in message
    assert "normal" in message
    after = database_snapshot(database)
    assert after["circuits"] == before["circuits"]
    assert after["decisions"] == before["decisions"]


# --------------------------------------------------------------------------- #
# Compatible replacement
# --------------------------------------------------------------------------- #
def test_restart_with_same_topology_is_a_noop(tmp_path):
    database = str(tmp_path / "same.sqlite3")
    first = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(first) as client:
        assert post(client, BASE_CLIENT_PLAN).status_code == 200
        first_state = database_snapshot(database)

    second = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(second) as client:
        assert client.get("/health").json()["status"] == "ok"
        assert client.get("/circuits").json()["count"] == 1
        assert client.get("/network/state").json()["feasible"] is True
        second_state = database_snapshot(database)

    assert second_state["circuits"] == first_state["circuits"]
    assert second_state["decisions"] == first_state["decisions"]
    assert second_state["metadata"] == first_state["metadata"]


def test_compatible_new_topology_is_activated_and_plans_kept(tmp_path):
    database = str(tmp_path / "compatible.sqlite3")
    first = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(first) as client:
        assert post(client, BASE_CLIENT_PLAN).status_code == 200

    new_topology = changed_topology(name="sample-park-ring-v2")
    assert new_topology.fingerprint != BASE_TOPOLOGY.fingerprint
    second = create_app(topology=new_topology, database_path=database)
    with TestClient(second) as client:
        health = client.get("/health").json()
        assert health["status"] == "ok"
        assert health["topology"] == "sample-park-ring-v2"
        assert health["active_topology_fingerprint"] == new_topology.fingerprint
        assert client.get("/circuits").json()["count"] == 1
        state = client.get("/network/state").json()
        assert state["feasible"] is True
        assert len(state["scenarios"]) == 1 + len(new_topology.cables)
        for scenario in state["scenarios"]:
            assert scenario["feasible"]
            assert scenario["blocked"] == []
            for link in scenario["link_loads"]:
                assert link["load"] <= link["capacity"] + 1e-9


# --------------------------------------------------------------------------- #
# Refused replacement
# --------------------------------------------------------------------------- #
def test_new_topology_with_missing_link_refuses_startup(tmp_path):
    database = str(tmp_path / "missing-link.sqlite3")
    first = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(first) as client:
        assert post(client, BASE_CLIENT_PLAN).status_code == 200
    before = database_snapshot(database)

    new_topology = topology_without_link("PE-1", "PE-2")
    with pytest.raises(TopologyActivationError) as excinfo:
        create_app(topology=new_topology, database_path=database)

    message = str(excinfo.value)
    assert "normal" in message
    assert "PE-1->PE-2" in message
    assert "link_missing" in message
    # Nothing about the effective plans or the approval history changed,
    # and the old topology is still the active one.
    after = database_snapshot(database)
    assert after["circuits"] == before["circuits"]
    assert after["decisions"] == before["decisions"]
    assert after["metadata"] == before["metadata"]
    assert next(
        row["value"]
        for row in after["metadata"]
        if row["key"] == "applied_topology"
    ) == BASE_TOPOLOGY.fingerprint


def test_new_topology_with_reduced_capacity_reports_overload(tmp_path):
    database = str(tmp_path / "capacity.sqlite3")
    first = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(first) as client:
        assert post(client, {**BASE_CLIENT_PLAN, "bandwidth": 40}).status_code == 200
    before = database_snapshot(database)

    new_topology = topology_with_capacity("PE-2", "PE-3", 20)
    with pytest.raises(TopologyActivationError) as excinfo:
        create_app(topology=new_topology, database_path=database)

    message = str(excinfo.value)
    assert "normal" in message
    assert "PE-2->PE-3" in message
    assert "overloaded" in message
    assert "40/20" in message
    after = database_snapshot(database)
    assert after["circuits"] == before["circuits"]
    assert after["decisions"] == before["decisions"]


def test_new_topology_failing_only_a_cable_cut_scenario_is_refused(tmp_path):
    database = str(tmp_path / "cut-only.sqlite3")
    first = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(first) as client:
        assert post(client, BASE_CLIENT_PLAN).status_code == 200

    # Remove the backup detour link: normal operation still works, but a C1
    # cut forces the circuit onto a backup path that no longer exists.
    new_topology = topology_without_link("PE-5", "PE-4")
    with pytest.raises(TopologyActivationError) as excinfo:
        create_app(topology=new_topology, database_path=database)

    message = str(excinfo.value)
    assert "cable_cut:C1" in message
    assert "PE-5->PE-4" in message


# --------------------------------------------------------------------------- #
# Rotation with a shared database
# --------------------------------------------------------------------------- #
def test_old_instance_can_approve_and_revoke_while_new_instance_validates(
    tmp_path, monkeypatch
):
    database = str(tmp_path / "rotation.sqlite3")
    old_app = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(old_app) as old_client:
        assert post(old_client, BASE_CLIENT_PLAN).status_code == 200

        real_evaluate = storage.evaluate
        calls = {"count": 0}

        def evaluate_with_old_instance_activity(topology, plans):
            calls["count"] += 1
            if calls["count"] == 1:
                # The old instance keeps serving during the takeover check:
                # one new approval and one revocation.
                assert post(
                    old_client,
                    {
                        "circuit_id": "C-2",
                        "bandwidth": 10,
                        "primary_path": ["PE-2", "PE-3", "PE-4"],
                        "backup_path": ["PE-2", "PE-1", "PE-5", "PE-4"],
                    },
                ).status_code == 200
                assert old_client.delete("/circuits/C-1").status_code == 200
            return real_evaluate(topology, plans)

        monkeypatch.setattr(
            storage, "evaluate", evaluate_with_old_instance_activity
        )
        new_app = create_app(
            topology=changed_topology(name="sample-park-ring-v2"),
            database_path=database,
        )

    assert calls["count"] >= 2  # the first snapshot was stale, so it retried

    with TestClient(new_app) as new_client:
        circuits = new_client.get("/circuits").json()
        assert [item["circuit_id"] for item in circuits["circuits"]] == ["C-2"]
        state = new_client.get("/network/state").json()
        assert state["feasible"] is True

    # The old instance can no longer record decisions, and the approval that
    # arrived before the takeover never took effect.
    with TestClient(old_app) as old_client:
        response = post(old_client, BASE_CLIENT_PLAN)
        assert response.status_code == 409
        body = response.json()
        assert body["status"] == "retry_required"
        assert body["committed"] is False
        assert body["reason"] == "topology_superseded"
        assert old_client.delete("/circuits/C-2").status_code == 409
        check = old_client.post("/circuits/check", json=BASE_CLIENT_PLAN)
        assert check.status_code == 409
        assert check.json()["status"] == "retry_required"
        assert old_client.get("/health").status_code == 503
        # Read-only views remain available for diagnosis.
        assert old_client.get("/circuits").json()["count"] == 1

    with TestClient(new_app) as new_client:
        decisions = new_client.get("/circuits/C-1/decisions").json()
        assert all(item["approved"] for item in decisions["decisions"])
        assert new_client.get("/circuits/C-1").status_code == 404


def test_deletions_and_approvals_during_validation_are_not_overwritten(
    tmp_path, monkeypatch
):
    """A continuously busy old instance cannot be lost to a stale takeover."""

    database = str(tmp_path / "busy.sqlite3")
    old_app = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(old_app) as old_client:
        assert post(old_client, BASE_CLIENT_PLAN).status_code == 200

        real_evaluate = storage.evaluate
        calls = {"count": 0}

        def evaluate_while_busy(topology, plans):
            if topology.fingerprint != BASE_TOPOLOGY.fingerprint:
                # Only the takeover check (new topology) perturbs the old
                # instance; the old instance's own requests must not re-enter
                # its repository while it holds its write transaction.
                calls["count"] += 1
                if calls["count"] == 1:
                    # Round 1: revoke and approve while the new instance is
                    # checking the first snapshot.
                    assert old_client.delete("/circuits/C-1").status_code == 200
                    assert post(
                        old_client,
                        {
                            "circuit_id": "C-2",
                            "bandwidth": 10,
                            "primary_path": ["PE-2", "PE-3", "PE-4"],
                            "backup_path": ["PE-2", "PE-1", "PE-5", "PE-4"],
                        },
                    ).status_code == 200
                elif calls["count"] == 2:
                    # Round 2: the check must be repeated on the fresh
                    # snapshot; another old-instance change lands here too.
                    assert old_client.delete("/circuits/C-2").status_code == 200
                    assert post(
                        old_client,
                        {
                            "circuit_id": "C-3",
                            "bandwidth": 5,
                            "primary_path": ["PE-1", "PE-2", "PE-3"],
                            "backup_path": ["PE-1", "PE-5", "PE-4", "PE-3"],
                        },
                    ).status_code == 200
            return real_evaluate(topology, plans)

        monkeypatch.setattr(storage, "evaluate", evaluate_while_busy)
        new_app = create_app(
            topology=changed_topology(name="sample-park-ring-v2"),
            database_path=database,
        )

    assert calls["count"] == 3

    with TestClient(new_app) as new_client:
        circuits = new_client.get("/circuits").json()
        assert [item["circuit_id"] for item in circuits["circuits"]] == ["C-3"]
        state = new_client.get("/network/state").json()
        assert state["feasible"] is True

    with TestClient(old_app) as old_client:
        assert post(old_client, BASE_CLIENT_PLAN).status_code == 409
        assert old_client.get("/circuits").json()["count"] == 1


def test_revocation_during_takeover_makes_new_topology_admissible(
    tmp_path, monkeypatch
):
    database = str(tmp_path / "revoke.sqlite3")
    old_app = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(old_app) as old_client:
        assert post(old_client, BASE_CLIENT_PLAN).status_code == 200

        real_evaluate = storage.evaluate
        calls = {"count": 0}

        def evaluate_after_revocation(topology, plans):
            if topology.fingerprint != BASE_TOPOLOGY.fingerprint:
                calls["count"] += 1
                if calls["count"] == 1:
                    # The old instance revokes the plan while the new
                    # topology is being checked; the first verdict is void.
                    assert old_client.delete("/circuits/C-1").status_code == 200
            return real_evaluate(topology, plans)

        monkeypatch.setattr(storage, "evaluate", evaluate_after_revocation)
        new_app = create_app(
            topology=topology_without_link("PE-1", "PE-2"),
            database_path=database,
        )

    with TestClient(new_app) as new_client:
        assert new_client.get("/health").json()["status"] == "ok"
        assert new_client.get("/circuits").json()["count"] == 0


def test_superseded_instance_cannot_commit_a_request_received_before_takeover(
    tmp_path, monkeypatch
):
    database = str(tmp_path / "late-request.sqlite3")
    old_app = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(old_app) as old_client:
        # Take over while the old instance is up.
        new_app = create_app(
            topology=changed_topology(name="sample-park-ring-v2"),
            database_path=database,
        )

        # Simulate a request that passed the early "am I current?" check just
        # before the takeover committed: the transaction itself must still
        # refuse to record it.
        old_repository = old_app.state.repository
        monkeypatch.setattr(old_repository, "is_active", lambda: True)

        response = post(old_client, BASE_CLIENT_PLAN)
        assert response.status_code == 409
        assert response.json()["status"] == "retry_required"

        decisions = old_client.get("/circuits/C-1/decisions").json()
        assert decisions["count"] == 0
        assert old_client.get("/circuits").json()["count"] == 0

    with TestClient(new_app) as new_client:
        assert new_client.get("/circuits").json()["count"] == 0
        assert new_client.get("/circuits/C-1/decisions").json()["count"] == 0


def test_two_instances_can_activate_the_same_new_topology(tmp_path):
    database = str(tmp_path / "both.sqlite3")
    first = create_app(topology=BASE_TOPOLOGY, database_path=database)
    with TestClient(first) as client:
        assert post(client, BASE_CLIENT_PLAN).status_code == 200

    new_topology = changed_topology(name="sample-park-ring-v2")
    errors = []
    apps = []
    barrier = threading.Barrier(2)

    def start():
        barrier.wait()
        try:
            apps.append(create_app(topology=new_topology, database_path=database))
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(apps) == 2
    for app in apps:
        with TestClient(app) as client:
            assert client.get("/health").json()["status"] == "ok"
            assert client.get("/circuits").json()["count"] == 1
