"""Core ARAS entities: Mission, Node, Lease, Checkpoint."""

from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class AuthMode(str, Enum):
    LEASE_REQUIRED = "lease_required"
    OPEN = "open"


class NodeStatus(str, Enum):
    AVAILABLE = "available"
    LEASED = "leased"
    OFFLINE = "offline"
    DEGRADED = "degraded"


class Node(BaseModel):
    node_id: str
    domain: str  # X | Y
    energy_domain: str
    cpu_cores: float
    ram_mb: int
    available_cpu: float
    available_ram_mb: int
    authorization: AuthMode = AuthMode.LEASE_REQUIRED
    status: NodeStatus = NodeStatus.AVAILABLE
    lease_duration_minutes: int = 60
    endpoint: str | None = None  # worker HTTP base URL


class LeaseRequest(BaseModel):
    node_id: str
    cpu: float
    ram_mb: int
    requester: str
    mission_id: str
    purpose: str = "workload"


class Lease(BaseModel):
    lease_id: str
    node_id: str
    domain: str
    energy_domain: str
    cpu: float
    ram_mb: int
    requester: str
    mission_id: str
    issued_at: float
    expires_at: float
    token: str
    revoked: bool = False


class MissionStatus(str, Enum):
    RUNNING = "running"
    DEGRADED = "degraded"
    RECOVERING = "recovering"
    SURVIVED = "survived"
    FAILED = "failed"
    COMPLETE = "complete"


class Mission(BaseModel):
    mission_id: str
    status: MissionStatus = MissionStatus.RUNNING
    target_ticks: int = 1000
    completed_ticks: int = 0
    min_cpu: float = 0.5
    min_ram_mb: int = 256
    last_checkpoint_id: str | None = None
    active_worker: str | None = None
    started_at: float = 0.0


class Checkpoint(BaseModel):
    checkpoint_id: str
    mission_id: str
    completed_ticks: int
    payload: dict[str, Any] = Field(default_factory=dict)
    created_at: float
    integrity_hash: str
    location: str = "broker"


class DeployRequest(BaseModel):
    lease_id: str
    lease_token: str
    mission_id: str
    checkpoint_id: str | None = None
    requester: str


class MigrateRequest(BaseModel):
    from_lease_id: str | None = None
    to_lease_id: str
    lease_token: str
    mission_id: str
    checkpoint_id: str | None = None
    requester: str