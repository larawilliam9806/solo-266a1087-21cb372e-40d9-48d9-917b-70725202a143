"""FastAPI application for approving leased-line (专线) protection plans."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Response, status
from fastapi.responses import JSONResponse
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from . import __version__
from .engine import CircuitPlan, Evaluation, evaluate
from .storage import CircuitRepository, StateSupersededError
from .topology import Topology, TopologyError, load_topology
from .util import display_number

DEFAULT_TOPOLOGY_PATH = Path(__file__).resolve().parent.parent / "topology.json"
DEFAULT_DATABASE_PATH = Path("data") / "circuits.sqlite3"


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    circuit_id: str = Field(
        validation_alias=AliasChoices(
            "circuit_id", "circuit_no", "circuitId", "id", "circuit"
        )
    )
    bandwidth: float = Field(
        gt=0,
        validation_alias=AliasChoices(
            "bandwidth", "bandwidth_mbps", "capacity", "bandwidthMbps"
        ),
    )
    primary_path: List[str] = Field(
        min_length=2,
        validation_alias=AliasChoices(
            "primary_path", "primary", "main_path", "primaryPath"
        ),
    )
    backup_path: List[str] = Field(
        min_length=2,
        validation_alias=AliasChoices(
            "backup_path", "backup", "protect_path", "backupPath"
        ),
    )

    @field_validator("circuit_id")
    @classmethod
    def _clean_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("circuit_id must not be blank")
        return cleaned

    @field_validator("primary_path", "backup_path")
    @classmethod
    def _clean_path(cls, value: List[str]) -> List[str]:
        cleaned = [node.strip() if isinstance(node, str) else node for node in value]
        for node in cleaned:
            if not isinstance(node, str) or not node:
                raise ValueError("path nodes must be non-empty strings")
        return cleaned

    def to_plan(self) -> CircuitPlan:
        return CircuitPlan(
            circuit_id=self.circuit_id,
            bandwidth=float(self.bandwidth),
            primary_path=tuple(self.primary_path),
            backup_path=tuple(self.backup_path),
        )


def create_app(
    topology: Optional[Topology] = None,
    database_path: Optional[str] = None,
) -> FastAPI:
    if topology is None:
        topology_path = os.environ.get("TOPOLOGY_FILE")
        path = Path(topology_path) if topology_path else DEFAULT_TOPOLOGY_PATH
        try:
            topology = load_topology(str(path))
        except TopologyError as exc:  # pragma: no cover - startup failure
            raise RuntimeError(f"failed to load topology: {exc}") from exc

    if database_path is None:
        database_path = os.environ.get("DATABASE_PATH", str(DEFAULT_DATABASE_PATH))
    # Topology takeover happens here, before the app starts serving: the
    # repository either activates the topology (committing the decision to
    # the database) or raises TopologyActivationError.  The caller (uvicorn,
    # docker compose) then refuses to start the service; because activation
    # is atomic, the previously active topology, the effective plans and the
    # approval history are left exactly as they were.
    repository = CircuitRepository(database_path, topology)

    app = FastAPI(
        title="Leased Line Protection Approval API",
        description=(
            "Admission control for leased lines: every approval is checked "
            "against normal operation and every single-cable failure, with "
            "primary-to-backup rerouting and per-link capacity limits."
        ),
        version=__version__,
    )
    app.state.topology = topology
    app.state.repository = repository

    @app.exception_handler(StateSupersededError)
    async def _superseded(_request, exc: StateSupersededError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "status": "retry_required",
                "approved": False,
                "committed": False,
                "reason": "topology_superseded",
                "active_topology_fingerprint": exc.active_fingerprint,
                "active_topology_name": exc.active_name,
                "message": str(exc),
            },
        )

    # ------------------------------------------------------------------ meta
    @app.get("/", tags=["meta"])
    def index() -> dict:
        return {
            "service": "leased-line-protection-approval",
            "version": __version__,
            "docs": "/docs",
            "endpoints": [
                "POST /circuits/approve",
                "POST /circuits/check",
                "GET /circuits",
                "GET /circuits/{circuit_id}",
                "DELETE /circuits/{circuit_id}",
                "GET /circuits/{circuit_id}/decisions",
                "GET /topology",
                "GET /scenarios",
                "GET /network/state",
                "GET /health",
            ],
        }

    @app.get("/health", tags=["meta"])
    def health(response: Response) -> dict:
        active, active_name = repository.active_topology()
        is_active = active == repository.fingerprint
        if not is_active:
            # A superseded instance must not be reported healthy: the
            # orchestrator should replace it with one running the active
            # topology.  It still serves reads, but refuses decisions.
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "ok" if is_active else "superseded",
            "topology": topology.name,
            "topology_fingerprint": topology.fingerprint,
            "active_topology": active_name,
            "active_topology_fingerprint": active,
            "topology_active": is_active,
            "cables": len(topology.cables),
            "links": len(topology.links),
            "effective_circuits": len(repository.load_plans()),
        }

    @app.get("/topology", tags=["meta"])
    def get_topology() -> dict:
        return {**topology.to_dict(), "fingerprint": topology.fingerprint}

    @app.get("/scenarios", tags=["meta"])
    def list_scenarios() -> dict:
        _ensure_current()
        return {
            "scenarios": [
                {
                    "scenario": "normal",
                    "scenario_id": "normal",
                    "cable": None,
                    "failed_links": [],
                }
            ]
            + [
                {
                    "scenario": "cable_cut",
                    "scenario_id": f"cable_cut:{cable}",
                    "cable": cable,
                    "failed_links": [
                        {
                            "from": link.from_node,
                            "to": link.to_node,
                            "capacity": display_number(link.capacity),
                        }
                        for link in topology.links
                        if link.cable == cable
                    ],
                }
                for cable in topology.cables
            ]
        }

    # --------------------------------------------------------------- circuits
    @app.get("/circuits", tags=["circuits"])
    def list_circuits() -> dict:
        plans = repository.load_plans()
        return {
            "count": len(plans),
            "circuits": [plan.to_dict() for plan in plans],
        }

    @app.get("/circuits/{circuit_id:path}/decisions", tags=["circuits"])
    def circuit_decisions(circuit_id: str) -> dict:
        decisions = repository.list_decisions(circuit_id)
        return {
            "circuit_id": circuit_id,
            "count": len(decisions),
            "decisions": decisions,
        }

    @app.get("/circuits/{circuit_id:path}", tags=["circuits"])
    def get_circuit(circuit_id: str) -> dict:
        plan = repository.get(circuit_id)
        if plan is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"circuit {circuit_id!r} is not approved",
            )
        return plan.to_dict()

    @app.delete("/circuits/{circuit_id:path}", tags=["circuits"])
    def delete_circuit(circuit_id: str) -> dict:
        deleted = repository.delete(circuit_id)
        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"circuit {circuit_id!r} is not approved",
            )
        return {"status": "deleted", "circuit_id": circuit_id}

    def _ensure_current() -> None:
        """Refuse requests handled by an instance whose topology is stale."""

        if not repository.is_active():
            active, active_name = repository.active_topology()
            raise StateSupersededError(topology, active, active_name)

    def _validate_pair(plan: CircuitPlan) -> None:
        if (
            plan.primary_path[0] != plan.backup_path[0]
            or plan.primary_path[-1] != plan.backup_path[-1]
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "primary_path and backup_path must start at the same node "
                    "and end at the same node"
                ),
            )

    def _decision_body(
        plan: CircuitPlan,
        evaluation: Evaluation,
        previous: Optional[CircuitPlan],
        committed: bool,
    ) -> dict:
        previous_dict = previous.to_dict() if previous else None
        if evaluation.approved:
            return {
                "status": "approved",
                "approved": True,
                "circuit_id": plan.circuit_id,
                "committed": committed,
                "replaced": previous is not None,
                "previous_plan": previous_dict,
                "plan": plan.to_dict(),
                "scenarios_checked": evaluation.scenarios_checked,
                "message": (
                    "feasible in normal operation and under every single-cable "
                    "failure"
                ),
            }

        scenario_labels = ", ".join(
            rejection.scenario_id for rejection in evaluation.rejections
        )
        return {
            "status": "rejected",
            "approved": False,
            "circuit_id": plan.circuit_id,
            "committed": False,
            "plan": plan.to_dict(),
            "previous_plan": previous_dict,
            "previous_plan_retained": previous is not None,
            "scenarios_checked": evaluation.scenarios_checked,
            "rejections": [
                rejection.to_dict() for rejection in evaluation.rejections
            ],
            "message": (
                "plan rejected; no change was made and the previously approved "
                "plan (if any) remains effective. Failed scenarios: "
                f"{scenario_labels}"
            ),
        }

    def _approve(payload: ApprovalRequest, response: Response) -> dict:
        plan = payload.to_plan()
        _validate_pair(plan)

        _ensure_current()
        evaluation, previous = repository.decide_and_store(plan)
        if not evaluation.approved:
            response.status_code = status.HTTP_409_CONFLICT

        body = _decision_body(plan, evaluation, previous, committed=evaluation.approved)
        if evaluation.approved:
            body["effective_circuits"] = len(repository.load_plans())
        return body

    @app.post("/circuits/approve", tags=["circuits"])
    def approve_circuit(payload: ApprovalRequest, response: Response) -> dict:
        return _approve(payload, response)

    @app.post("/circuits/check", tags=["circuits"])
    def check_circuit(payload: ApprovalRequest, response: Response) -> dict:
        """Dry-run: evaluate against current plans without writing anything."""

        plan = payload.to_plan()
        _validate_pair(plan)
        _ensure_current()
        evaluation, previous = repository.preview(plan)
        if not evaluation.approved:
            response.status_code = status.HTTP_409_CONFLICT
        return _decision_body(plan, evaluation, previous, committed=False)

    @app.post("/circuits", tags=["circuits"])
    def submit_circuit(payload: ApprovalRequest, response: Response) -> dict:
        return _approve(payload, response)

    # ------------------------------------------------------------ network view
    @app.get("/network/state", tags=["meta"])
    def network_state() -> dict:
        """Effective plans evaluated under every scenario, with link loads."""

        _ensure_current()
        plans = repository.load_plans()
        scenarios = simulate_all(topology, plans)
        evaluation = evaluate(topology, plans)
        return {
            "topology": topology.name,
            "topology_fingerprint": topology.fingerprint,
            "effective_circuits": len(plans),
            "feasible": evaluation.approved,
            "scenarios": [simulation_to_dict(item) for item in scenarios],
            "violations": [item.to_dict() for item in evaluation.rejections],
        }

    return app


@dataclass
class SimulationResult:
    scenario: str
    scenario_id: str
    cable: Optional[str]
    routes: List[dict]
    link_loads: List[dict]
    blocked: List[dict]

    @property
    def feasible(self) -> bool:
        return not self.blocked and not any(
            link["overloaded"] for link in self.link_loads
        )


def simulate(
    topology: Topology,
    plans: List[CircuitPlan],
    cable: Optional[str],
) -> SimulationResult:
    """Report which route each circuit uses and the resulting link loads."""

    links = topology.link_by_edge()
    loads: dict = {}
    users: dict = {}
    routed = []
    blocked = []
    for plan in plans:
        primary_cables = set(topology.cables_for_path(plan.primary_path))
        uses_primary = cable is None or cable not in primary_cables
        route = "primary" if uses_primary else "backup"
        path = plan.primary_path if uses_primary else plan.backup_path
        blocked_links = []
        usable_edges = []
        for edge in topology.path_edges(path):
            link = links.get(edge)
            if link is None:
                blocked_links.append(
                    {"from": edge[0], "to": edge[1], "reason": "link_missing"}
                )
                continue
            if cable is not None and link.cable == cable:
                blocked_links.append(
                    {
                        "from": edge[0],
                        "to": edge[1],
                        "reason": "cable_down",
                        "cable": link.cable,
                    }
                )
                continue
            usable_edges.append(edge)
        if blocked_links:
            blocked.append(
                {
                    "circuit_id": plan.circuit_id,
                    "route": route,
                    "path": list(path),
                    "blocked_links": blocked_links,
                }
            )
            continue
        for edge in usable_edges:
            loads[edge] = loads.get(edge, 0.0) + plan.bandwidth
            users.setdefault(edge, []).append(plan.circuit_id)
        routed.append(
            {
                "circuit_id": plan.circuit_id,
                "route": route,
                "path": list(path),
            }
        )

    link_loads = []
    for edge in sorted(loads):
        link = links[edge]
        load = loads[edge]
        link_loads.append(
            {
                "from": edge[0],
                "to": edge[1],
                "cable": link.cable,
                "capacity": display_number(link.capacity),
                "load": display_number(load),
                "utilization": round(load / link.capacity, 6),
                "overloaded": load - link.capacity > 1e-9,
                "circuits": sorted(users[edge]),
            }
        )
    return SimulationResult(
        scenario="normal" if cable is None else "cable_cut",
        scenario_id="normal" if cable is None else f"cable_cut:{cable}",
        cable=cable,
        routes=routed,
        link_loads=link_loads,
        blocked=blocked,
    )


def simulate_all(topology: Topology, plans: List[CircuitPlan]) -> List[SimulationResult]:
    """Normal operation plus every single-cable cut."""

    return [simulate(topology, plans, None)] + [
        simulate(topology, plans, cable) for cable in topology.cables
    ]


def simulation_to_dict(result: SimulationResult) -> dict:
    return {
        "scenario": result.scenario,
        "scenario_id": result.scenario_id,
        "cable": result.cable,
        "routes": result.routes,
        "link_loads": result.link_loads,
        "blocked": result.blocked,
        "feasible": result.feasible,
    }


app = create_app()
