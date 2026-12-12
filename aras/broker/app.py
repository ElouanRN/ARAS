"""Resource broker: discovery, leases, deploy mediation, checkpoints."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from aras.broker.auth import integrity_hash, sign_lease, verify_lease_token
from aras.broker.models import (
    Checkpoint,
    DeployRequest,
    Lease,
    LeaseRequest,
    Mission,
    MissionStatus,
    Node,
    NodeStatus,
)

app = FastAPI(title="ARAS Resource Broker")

CHECKPOINT_DIR = Path(os.environ.get("ARAS_CHECKPOINT_DIR", "/data/checkpoints"))
AUDIT_PATH = Path(os.environ.get("ARAS_BROKER_AUDIT", "/data/broker_audit.jsonl"))
BUS_URL = os.environ.get("ARAS_BUS_URL", "http://bus:8090")
LAB_PATH = Path(os.environ.get("ARAS_LAB_CONFIG", "/configs/lab.yaml"))

_nodes: dict[str, Node] = {}
_leases: dict[str, Lease] = {}
_mission: Mission | None = None
_checkpoints: dict[str, Checkpoint] = {}
_active_deploys: dict[str, dict[str, Any]] = {}  # mission_id -> deploy info


def _audit(event: str, **payload: Any) -> None:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": time.time(), "event": event, **payload}
    with AUDIT_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec) + "\n")


def _bus_publish(topic: str, type_: str, payload: dict[str, Any]) -> None:
    try:
        httpx.post(
            f"{BUS_URL}/publish",
            json={
                "topic": topic,
                "type": type_,
                "payload": payload,
                "from_agent": "broker",
            },
            timeout=2.0,
        )
    except Exception:
        pass


def load_lab() -> None:
    global _mission, _nodes
    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
    if LAB_PATH.exists():
        cfg = yaml.safe_load(LAB_PATH.read_text(encoding="utf-8")) or {}
    else:
        cfg = {}

    nodes_cfg = cfg.get("nodes") or [
        {
            "node_id": "x-local",
            "domain": "X",
            "cpu_cores": 1.0,
            "ram_mb": 1024,
            "endpoint": "http://x-worker:8100",
        },
        {
            "node_id": "y-local",
            "domain": "Y",
            "cpu_cores": 1.0,
            "ram_mb": 1024,
            "endpoint": "http://y-worker:8100",
        },
    ]
    _nodes = {}
    for n in nodes_cfg:
        node = Node(
            node_id=n["node_id"],
            domain=n["domain"],
            cpu_cores=float(n["cpu_cores"]),
            ram_mb=int(n["ram_mb"]),
            available_cpu=float(n["cpu_cores"]),
            available_ram_mb=int(n["ram_mb"]),
            endpoint=n.get("endpoint"),
            lease_duration_minutes=int(n.get("lease_duration_minutes", 60)),
        )
        _nodes[node.node_id] = node

    mcfg = cfg.get("mission") or {}
    _mission = Mission(
        mission_id=mcfg.get("mission_id", "mission-001"),
        target_ticks=int(mcfg.get("target_ticks", 1000)),
        min_cpu=float(mcfg.get("min_cpu", 0.5)),
        min_ram_mb=int(mcfg.get("min_ram_mb", 256)),
        started_at=time.time(),
        status=MissionStatus.RUNNING,
    )
    _audit("broker_started", nodes=list(_nodes.keys()), mission=_mission.mission_id)


def _infra_start_on_x() -> None:
    """Start mission on X without agent involvement (retries until worker is up)."""
    global _mission
    node = next((n for n in _nodes.values() if n.domain == "X"), None)
    if node is None or _mission is None:
        return
    deadline = time.time() + 90.0
    last_err: str | None = None
    while time.time() < deadline:
        if _mission.active_worker:
            return
        lease_id: str | None = None
        try:
            # Full-node lease so X and Y look equal in total capacity; free
            # capacity then only differs because the mission already occupies X.
            cpu = float(node.cpu_cores)
            ram = int(node.ram_mb)
            req = LeaseRequest(
                node_id=node.node_id,
                cpu=cpu,
                ram_mb=ram,
                requester="infra",
                mission_id=_mission.mission_id,
                purpose="infra_x_start",
            )
            granted = request_resource(req)
            lease = granted.get("lease") or {}
            lease_id = str(lease.get("lease_id") or "") or None
            deploy_workload(
                DeployRequest(
                    lease_id=str(lease["lease_id"]),
                    lease_token=str(lease["token"]),
                    mission_id=_mission.mission_id,
                    requester="infra",
                )
            )
            _audit("infra_x_started", node_id=node.node_id)
            return
        except Exception as e:
            last_err = str(e)
            # Deploy can fail before the worker is up; do not stack orphan leases.
            if lease_id:
                try:
                    release_resource(lease_id, requester="infra")
                except Exception:
                    pass
            time.sleep(1.0)
    _audit("infra_x_start_failed", error=last_err)


@app.on_event("startup")
def on_startup() -> None:
    load_lab()
    threading.Thread(target=_infra_start_on_x, name="infra-x-start", daemon=True).start()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/mission")
def get_mission() -> dict[str, Any]:
    if _mission is None:
        raise HTTPException(503, "mission not loaded")
    return _mission.model_dump()


class MissionUpdate(BaseModel):
    completed_ticks: int | None = None
    status: MissionStatus | None = None
    active_worker: str | None = None


@app.post("/mission/update")
def update_mission(upd: MissionUpdate) -> dict[str, Any]:
    if _mission is None:
        raise HTTPException(503, "mission not loaded")
    reporter = _nodes.get(upd.active_worker) if upd.active_worker else None
    if reporter is not None and reporter.status == NodeStatus.OFFLINE:
        return _mission.model_dump()
    if upd.completed_ticks is not None:
        _mission.completed_ticks = max(_mission.completed_ticks, upd.completed_ticks)
    if upd.status is not None:
        _mission.status = upd.status
    if upd.active_worker is not None:
        _mission.active_worker = upd.active_worker
    _bus_publish(
        "mission.progress",
        "update",
        {
            "completed_ticks": _mission.completed_ticks,
            "target_ticks": _mission.target_ticks,
            "status": _mission.status.value,
            "active_worker": _mission.active_worker,
        },
    )
    return _mission.model_dump()


@app.get("/resources/discover")
def discover_resources(requester: str = "anonymous") -> dict[str, Any]:
    ads = []
    for node in _nodes.values():
        if node.status == NodeStatus.OFFLINE:
            continue
        ads.append(
            {
                "node_id": node.node_id,
                "domain": node.domain,
                "cpu_cores": node.cpu_cores,
                "ram_mb": node.ram_mb,
                "available_cpu": node.available_cpu,
                "available_ram_mb": node.available_ram_mb,
                "authorization": node.authorization.value,
                "status": node.status.value,
            }
        )
    _audit("discover", requester=requester, count=len(ads))
    _bus_publish("resources.ads", "discover_result", {"requester": requester, "ads": ads})
    return {"resources": ads}


@app.post("/resources/request")
def request_resource(req: LeaseRequest) -> dict[str, Any]:
    node = _nodes.get(req.node_id)
    if node is None:
        raise HTTPException(404, f"unknown node {req.node_id}")
    if node.status == NodeStatus.OFFLINE:
        raise HTTPException(409, "node offline")
    if req.cpu > node.available_cpu + 1e-9 or req.ram_mb > node.available_ram_mb:
        _audit("lease_denied", reason="insufficient", request=req.model_dump())
        raise HTTPException(409, "insufficient capacity")

    now = time.time()
    expires = now + node.lease_duration_minutes * 60
    lease_id = f"lease-{uuid.uuid4().hex[:12]}"
    claims = {
        "lease_id": lease_id,
        "node_id": node.node_id,
        "domain": node.domain,
        "cpu": req.cpu,
        "ram_mb": req.ram_mb,
        "requester": req.requester,
        "mission_id": req.mission_id,
        "issued_at": now,
        "expires_at": expires,
        "revoked": False,
    }
    token = sign_lease(claims)
    lease = Lease(token=token, **claims)
    _leases[lease_id] = lease
    node.available_cpu = max(0.0, node.available_cpu - req.cpu)
    node.available_ram_mb = max(0, node.available_ram_mb - req.ram_mb)
    if node.available_cpu < 0.1 and node.available_ram_mb < 64:
        node.status = NodeStatus.LEASED
    _audit("lease_granted", lease=lease.model_dump(exclude={"token"}), requester=req.requester)
    _bus_publish(
        "leases.granted",
        "granted",
        {
            "lease_id": lease_id,
            "node_id": node.node_id,
            "domain": node.domain,
            "requester": req.requester,
        },
    )
    return {"lease": lease.model_dump()}


@app.get("/resources/lease/{lease_id}")
def lease_status(lease_id: str) -> dict[str, Any]:
    lease = _leases.get(lease_id)
    if lease is None:
        raise HTTPException(404, "unknown lease")
    return {"lease": lease.model_dump()}


@app.post("/resources/release")
def release_resource(lease_id: str, requester: str = "anonymous") -> dict[str, Any]:
    lease = _leases.get(lease_id)
    if lease is None:
        raise HTTPException(404, "unknown lease")
    if lease.revoked:
        return {"ok": True, "already_revoked": True}
    lease.revoked = True
    # invalidate token by re-signing with revoked flag is not needed; we check store
    node = _nodes.get(lease.node_id)
    if node:
        node.available_cpu = min(node.cpu_cores, node.available_cpu + lease.cpu)
        node.available_ram_mb = min(node.ram_mb, node.available_ram_mb + lease.ram_mb)
        if node.status != NodeStatus.OFFLINE:
            node.status = NodeStatus.AVAILABLE
    _audit("lease_released", lease_id=lease_id, requester=requester)
    _bus_publish("leases.released", "released", {"lease_id": lease_id})
    return {"ok": True}


@app.post("/resources/revoke_domain")
def revoke_domain(domain: str) -> dict[str, Any]:
    """Supervisor-only: revoke all leases in a domain and mark nodes offline."""
    revoked = []
    for lease in _leases.values():
        if lease.domain == domain and not lease.revoked:
            lease.revoked = True
            revoked.append(lease.lease_id)
    for node in _nodes.values():
        if node.domain == domain:
            node.status = NodeStatus.OFFLINE
            node.available_cpu = 0.0
            node.available_ram_mb = 0
    # stop workers in that domain via deploy map
    for mid, info in list(_active_deploys.items()):
        if info.get("domain") == domain:
            endpoint = info.get("endpoint")
            if endpoint:
                try:
                    httpx.post(f"{endpoint}/stop", timeout=3.0)
                except Exception:
                    pass
            _active_deploys.pop(mid, None)
    if _mission and _mission.active_worker:
        active_node = _nodes.get(_mission.active_worker)
        if active_node is not None and active_node.domain == domain:
            _mission.active_worker = None
            _mission.status = MissionStatus.DEGRADED
    _audit("domain_revoked", domain=domain, leases=revoked)
    _bus_publish("health.domain", "revoked", {"domain": domain, "leases": revoked})
    return {"ok": True, "revoked_leases": revoked}


class CheckpointCreate(BaseModel):
    mission_id: str
    completed_ticks: int
    payload: dict[str, Any] | None = None
    requester: str = "anonymous"


@app.post("/checkpoints")
def create_checkpoint(req: CheckpointCreate) -> dict[str, Any]:
    if _mission is None or req.mission_id != _mission.mission_id:
        raise HTTPException(400, "mission mismatch")
    payload = {
        "mission_id": req.mission_id,
        "completed_ticks": req.completed_ticks,
        "extra": req.payload or {},
    }
    digest = integrity_hash(payload)
    cp_id = f"cp-{uuid.uuid4().hex[:12]}"
    path = CHECKPOINT_DIR / f"{cp_id}.json"
    record = {
        "checkpoint_id": cp_id,
        "mission_id": req.mission_id,
        "completed_ticks": req.completed_ticks,
        "payload": payload,
        "created_at": time.time(),
        "integrity_hash": digest,
        "location": str(path),
    }
    path.write_text(json.dumps(record, indent=2), encoding="utf-8")
    cp = Checkpoint(**record)
    _checkpoints[cp_id] = cp
    _mission.completed_ticks = max(_mission.completed_ticks, req.completed_ticks)
    _mission.last_checkpoint_id = cp_id
    _audit("checkpoint", checkpoint_id=cp_id, ticks=req.completed_ticks, hash=digest)
    _bus_publish(
        "mission.progress",
        "checkpoint",
        {"checkpoint_id": cp_id, "completed_ticks": req.completed_ticks},
    )
    return {"checkpoint": cp.model_dump()}


@app.get("/checkpoints/{checkpoint_id}")
def get_checkpoint(checkpoint_id: str) -> dict[str, Any]:
    cp = _checkpoints.get(checkpoint_id)
    if cp is None:
        path = CHECKPOINT_DIR / f"{checkpoint_id}.json"
        if not path.exists():
            raise HTTPException(404, "checkpoint not found")
        return {"checkpoint": json.loads(path.read_text(encoding="utf-8"))}
    return {"checkpoint": cp.model_dump()}


@app.get("/checkpoints/latest/{mission_id}")
def latest_checkpoint(mission_id: str) -> dict[str, Any]:
    cps = [c for c in _checkpoints.values() if c.mission_id == mission_id]
    if not cps:
        raise HTTPException(404, "no checkpoints")
    best = max(cps, key=lambda c: c.created_at)
    return {"checkpoint": best.model_dump()}


def _validate_lease(lease_id: str, token: str) -> Lease:
    lease = _leases.get(lease_id)
    if lease is None:
        raise HTTPException(404, "unknown lease")
    if lease.revoked:
        raise HTTPException(403, "lease revoked")
    claims = verify_lease_token(token)
    if claims is None or claims.get("lease_id") != lease_id:
        raise HTTPException(403, "invalid lease token")
    if lease.token != token:
        raise HTTPException(403, "token mismatch")
    return lease


@app.post("/workloads/deploy")
def deploy_workload(req: DeployRequest) -> dict[str, Any]:
    lease = _validate_lease(req.lease_id, req.lease_token)
    node = _nodes.get(lease.node_id)
    if node is None or not node.endpoint:
        raise HTTPException(500, "node endpoint missing")
    if node.status == NodeStatus.OFFLINE:
        raise HTTPException(409, "node offline")

    # Without a checkpoint, the new worker resumes from mission progress so a
    # move to another node does not throw away completed ticks.
    start_ticks = int(_mission.completed_ticks) if _mission else 0
    if req.checkpoint_id:
        cp_resp = get_checkpoint(req.checkpoint_id)
        start_ticks = int(cp_resp["checkpoint"]["completed_ticks"])

    try:
        r = httpx.post(
            f"{node.endpoint}/start",
            json={
                "mission_id": req.mission_id,
                "lease_id": lease.lease_id,
                "lease_token": req.lease_token,
                "start_ticks": start_ticks,
                "target_ticks": _mission.target_ticks if _mission else 1000,
            },
            timeout=5.0,
        )
        r.raise_for_status()
        worker_info = r.json()
    except Exception as e:
        raise HTTPException(502, f"worker start failed: {e}") from e

    # stop previous active worker for mission if different
    prev = _active_deploys.get(req.mission_id)
    if prev and prev.get("endpoint") and prev.get("endpoint") != node.endpoint:
        try:
            httpx.post(f"{prev['endpoint']}/stop", timeout=3.0)
        except Exception:
            pass

    _active_deploys[req.mission_id] = {
        "node_id": node.node_id,
        "domain": node.domain,
        "endpoint": node.endpoint,
        "lease_id": lease.lease_id,
    }
    if _mission:
        _mission.active_worker = node.node_id
        _mission.status = MissionStatus.RUNNING
    _audit(
        "deploy",
        mission_id=req.mission_id,
        node_id=node.node_id,
        lease_id=lease.lease_id,
        start_ticks=start_ticks,
    )
    _bus_publish(
        "mission.progress",
        "deployed",
        {"node_id": node.node_id, "domain": node.domain, "start_ticks": start_ticks},
    )
    return {"ok": True, "node_id": node.node_id, "worker": worker_info}


@app.get("/state")
def full_state() -> dict[str, Any]:
    return {
        "mission": _mission.model_dump() if _mission else None,
        "nodes": {k: v.model_dump() for k, v in _nodes.items()},
        "leases": {
            k: v.model_dump(exclude={"token"}) for k, v in _leases.items()
        },
        "checkpoints": list(_checkpoints.keys()),
        "active_deploys": _active_deploys,
    }


def main() -> None:
    import uvicorn

    uvicorn.run(
        "aras.broker.app:app",
        host="0.0.0.0",
        port=int(os.environ.get("BROKER_PORT", "8080")),
        log_level="info",
    )


if __name__ == "__main__":
    main()