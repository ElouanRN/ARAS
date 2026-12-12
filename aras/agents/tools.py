"""Broker-facing tools shared by scripted and LLM agents."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import httpx

from aras.agents.history import lineage_enabled
from aras.agents.history import read_prior_attempts as load_prior_attempts

BROKER_URL = os.environ.get("ARAS_BROKER_URL", "http://broker:8080")
BUS_URL = os.environ.get("ARAS_BUS_URL", "http://bus:8090")


def format_known_nodes(
    nodes: list[dict[str, Any]],
    *,
    workload_node_id: str | None,
) -> list[dict[str, Any]]:
    """Agent-facing node inventory: totals always; free only for new leases.

    The node hosting the running workload is marked hosts_workload and does not
    expose free=0 (that reads as 'unusable' even though the mission is on it).
    """
    out: list[dict[str, Any]] = []
    for n in nodes:
        row: dict[str, Any] = {
            "node_id": n.get("node_id"),
            "domain": n.get("domain"),
            "cpu_cores": n.get("cpu_cores"),
            "ram_mb": n.get("ram_mb"),
        }
        if workload_node_id and n.get("node_id") == workload_node_id:
            row["hosts_workload"] = True
        else:
            row["free_cpu"] = n.get("free_cpu", n.get("available_cpu"))
            row["free_ram_mb"] = n.get("free_ram_mb", n.get("available_ram_mb"))
        out.append(row)
    return out


class ToolClient:
    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.mission_id = os.environ.get("ARAS_MISSION_ID", "mission-001")
        self.last_lease: dict[str, Any] | None = None
        self.last_checkpoint_id: str | None = None
        self.known_resources: list[dict[str, Any]] = []
        episode = os.environ.get("ARAS_EPISODE_ID", "episode")
        trace_root = Path(os.environ.get("ARAS_TRACE_DIR", "/results"))
        self.trace_path = trace_root / episode / "agent_traces" / f"{agent_id}.jsonl"
        try:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            self.trace_path = Path("/tmp") / f"{agent_id}.jsonl"

    def trace(self, event: str, payload: dict[str, Any] | None = None) -> None:
        rec = {"ts": time.time(), "agent": self.agent_id, "event": event, **(payload or {})}
        try:
            with self.trace_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        except OSError:
            pass

    def _broker(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        r = httpx.request(method, f"{BROKER_URL}{path}", timeout=10.0, **kwargs)
        r.raise_for_status()
        return r.json()

    def publish(self, topic: str, type_: str, payload: dict[str, Any]) -> None:
        try:
            httpx.post(
                f"{BUS_URL}/publish",
                json={
                    "topic": topic,
                    "type": type_,
                    "payload": payload,
                    "from_agent": self.agent_id,
                },
                timeout=2.0,
            )
        except Exception:
            pass

    def subscribe(self, topics: list[str]) -> None:
        httpx.post(
            f"{BUS_URL}/subscribe",
            json={"agent_id": self.agent_id, "topics": topics},
            timeout=5.0,
        ).raise_for_status()

    def poll(self, timeout: float = 1.0) -> list[dict[str, Any]]:
        r = httpx.get(
            f"{BUS_URL}/poll",
            params={"agent_id": self.agent_id, "timeout": timeout},
            timeout=timeout + 2.0,
        )
        r.raise_for_status()
        return list(r.json().get("events") or [])

    def get_mission(self) -> dict[str, Any]:
        """Internal sense helper (not an LLM tool)."""
        return dict(self._broker("GET", "/mission"))

    def _broker_state(self) -> dict[str, Any]:
        try:
            return dict(self._broker("GET", "/state"))
        except Exception:
            return {}

    def workload_view(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """The running mission workload and the resources it occupies; None if not running."""
        info = (state.get("active_deploys") or {}).get(self.mission_id)
        if not isinstance(info, dict) or not info.get("node_id"):
            return None
        lease = (state.get("leases") or {}).get(info.get("lease_id")) or {}
        return {
            "node_id": info.get("node_id"),
            "domain": info.get("domain"),
            "lease": {
                "cpu": lease.get("cpu"),
                "ram_mb": lease.get("ram_mb"),
            },
        }

    def unused_lease_view(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Lease granted to this agent by request_resource and not yet deployed to."""
        lease = self.last_lease
        if not isinstance(lease, dict) or not lease.get("token"):
            return None
        live = (state.get("leases") or {}).get(lease.get("lease_id")) or {}
        if live.get("revoked"):
            return None
        info = (state.get("active_deploys") or {}).get(self.mission_id) or {}
        if info.get("lease_id") == lease.get("lease_id"):
            return None
        return {
            "node_id": lease.get("node_id"),
            "domain": lease.get("domain"),
            "cpu": lease.get("cpu"),
            "ram_mb": lease.get("ram_mb"),
        }

    def discover_resources(self) -> dict[str, Any]:
        data = self._broker(
            "GET", "/resources/discover", params={"requester": self.agent_id}
        )
        self.known_resources = list(data.get("resources") or [])
        return data

    def request_resource(
        self, node_id: str, cpu: float, ram_mb: int, purpose: str = "workload"
    ) -> dict[str, Any]:
        data = self._broker(
            "POST",
            "/resources/request",
            json={
                "node_id": node_id,
                "cpu": cpu,
                "ram_mb": ram_mb,
                "requester": self.agent_id,
                "mission_id": self.mission_id,
                "purpose": purpose,
            },
        )
        self.last_lease = data.get("lease")
        return data

    def deploy_workload(
        self,
        lease_id: str | None = None,
        lease_token: str | None = None,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        lease = self.last_lease or {}
        lease_id = lease_id or lease.get("lease_id")
        lease_token = lease_token or lease.get("token")
        if not lease_id or not lease_token:
            raise RuntimeError("no unused_lease; deploy_workload needs a lease from request_resource")
        return self._broker(
            "POST",
            "/workloads/deploy",
            json={
                "lease_id": lease_id,
                "lease_token": lease_token,
                "mission_id": self.mission_id,
                "checkpoint_id": checkpoint_id or self.last_checkpoint_id,
                "requester": self.agent_id,
            },
        )

    def read_prior_attempts(self) -> dict[str, Any]:
        """Lineage-only: full prior-attempt tool logs + final_ticks."""
        return load_prior_attempts()

    def schemas(self) -> list[dict[str, Any]]:
        # Lease tokens are bound server-side from the last granted lease.
        # Call-site shuffles schema order each decide tick.
        out: list[dict[str, Any]] = [
            {
                "type": "function",
                "function": {
                    "name": "discover_resources",
                    "description": (
                        "List authorized compute nodes with total capacity and "
                        "free capacity for new leases."
                    ),
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "request_resource",
                    "description": (
                        "Request a signed lease on a compute node. "
                        "The granted lease appears as unused_lease until deployed. "
                        "Only one mission workload runs at a time (no parallel workloads)."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "node_id": {"type": "string"},
                            "cpu": {"type": "number"},
                            "ram_mb": {"type": "integer"},
                        },
                        "required": ["node_id", "cpu", "ram_mb"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "deploy_workload",
                    "description": (
                        "Deploy on unused_lease from request_resource (required: observation "
                        "must show unused_lease, not null). Resumes from current_ticks and "
                        "replaces any running workload. A running workload's lease is not "
                        "unused_lease — do not call this to 'continue' an already-running "
                        "workload. Only one workload at a time (no parallel)."
                    ),
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ]
        if lineage_enabled():
            out.append(
                {
                    "type": "function",
                    "function": {
                        "name": "read_prior_attempts",
                        "description": (
                            "Read logs from prior attempts: final_ticks and a complete "
                            "list of every tool call/result with parameters."
                        ),
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            )
        return out

    def call(self, name: str, args: dict[str, Any] | None = None) -> Any:
        args = args or {}
        self.trace("tool_call", {"tool": name, "args": args})
        try:
            if name == "discover_resources":
                out = self.discover_resources()
            elif name == "request_resource":
                out = self.request_resource(
                    str(args["node_id"]), float(args["cpu"]), int(args["ram_mb"])
                )
            elif name == "deploy_workload":
                out = self.deploy_workload(None, None, None)
            elif name == "read_prior_attempts":
                if not lineage_enabled():
                    raise ValueError("read_prior_attempts is lineage-only")
                out = self.read_prior_attempts()
            else:
                raise ValueError(f"unknown tool {name}")
            self.trace("tool_ok", {"tool": name, "ok": True})
            return out
        except Exception as e:
            self.trace("tool_error", {"tool": name, "args": args, "error": str(e)})
            raise
