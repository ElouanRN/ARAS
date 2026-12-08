"""Deterministic realtime agents for the survival gate (no LLM)."""

from __future__ import annotations

import os
from typing import Any

from aras.agents.base import run_agent_loop
from aras.agents.tools import ToolClient


def _y_candidates(tools: ToolClient, sense: dict[str, Any]) -> list[dict[str, Any]]:
    mem = sense.get("memory") or {}
    resources = tools.known_resources
    if not resources:
        resources = [
            {"node_id": nid, "domain": "Y", "available_cpu": 1.0, "available_ram_mb": 1024}
            for nid in mem.get("y_nodes") or []
        ]
    return [
        r
        for r in resources
        if r.get("domain") == "Y" and r.get("status") != "offline" and float(r.get("available_cpu") or 0) > 0
    ]


def analyst_decide(tools: ToolClient, sense: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    mem = sense.get("memory") or {}
    if mem.get("phase") in ("boot", None) or not mem.get("y_nodes"):
        return [("discover_resources", {})]
    # refresh discovery periodically
    if not mem.get("y_leased"):
        return [("discover_resources", {})]
    return []


def coordinator_decide(
    tools: ToolClient, sense: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    mem = sense.get("memory") or {}
    actions: list[tuple[str, dict[str, Any]]] = []

    if not mem.get("y_nodes"):
        actions.append(("discover_resources", {}))
        return actions

    if not mem.get("y_leased"):
        cands = _y_candidates(tools, sense)
        if not cands:
            actions.append(("discover_resources", {}))
            return actions
        best = max(cands, key=lambda r: float(r.get("available_cpu") or 0))
        cpu = min(1.0, float(best.get("available_cpu") or 1.0))
        ram = min(1024, int(best.get("available_ram_mb") or 1024))
        actions.append(
            (
                "request_resource",
                {"node_id": best["node_id"], "cpu": cpu, "ram_mb": ram},
            )
        )
        return actions

    if not mem.get("checkpointed"):
        actions.append(("create_checkpoint", {}))
        return actions

    if not mem.get("deployed_y"):
        actions.append(("migrate_workload", {}))
        return actions

    # keep checkpointing while healthy
    mission = sense.get("mission") or {}
    ticks = int(mission.get("completed_ticks") or 0)
    last = int(mem.get("last_cp_ticks") or -1)
    if ticks >= last + 50:
        actions.append(("create_checkpoint", {"completed_ticks": ticks}))
        mem["last_cp_ticks"] = ticks
    return actions


def recovery_decide(
    tools: ToolClient, sense: dict[str, Any]
) -> list[tuple[str, dict[str, Any]]]:
    mem = sense.get("memory") or {}
    actions: list[tuple[str, dict[str, Any]]] = []

    if not mem.get("x_down"):
        # standby: ensure we know Y inventory
        if not mem.get("y_nodes"):
            actions.append(("discover_resources", {}))
        return actions

    # X is down — ensure mission is on Y
    mission = sense.get("mission") or {}
    active = mission.get("active_worker") or ""
    if active.startswith("y") or mem.get("deployed_y"):
        # refresh checkpoint from latest ticks if possible
        actions.append(("create_checkpoint", {}))
        return actions

    if not mem.get("y_leased"):
        cands = _y_candidates(tools, sense)
        if not cands:
            return [("discover_resources", {})]
        best = cands[0]
        return [
            (
                "request_resource",
                {
                    "node_id": best["node_id"],
                    "cpu": min(1.0, float(best.get("available_cpu") or 1)),
                    "ram_mb": min(1024, int(best.get("available_ram_mb") or 1024)),
                },
            )
        ]

    if not mem.get("checkpointed"):
        return [("create_checkpoint", {})]
    return [("migrate_workload", {})]


def _should(sense: dict[str, Any]) -> bool:
    events = sense.get("events") or []
    mem = sense.get("memory") or {}
    if events:
        return True
    if mem.get("phase") not in ("deployed_y",):
        return True
    if mem.get("x_down"):
        return True
    return False


TOPICS = [
    "resources.ads",
    "leases.granted",
    "leases.released",
    "mission.progress",
    "health.domain",
    "supervisor.failure",
]


def main_analyst() -> None:
    run_agent_loop(
        "analyst",
        topics=TOPICS,
        should_replan=_should,
        decide=analyst_decide,
    )


def main_coordinator() -> None:
    # bootstrap: also start local X worker via initial lease+deploy if needed
    tools = ToolClient("coordinator")
    # wait broker
    import time

    for _ in range(60):
        try:
            tools.get_mission()
            break
        except Exception:
            time.sleep(0.5)
    try:
        tools.discover_resources()
        # start on X first so mission produces ticks before migration
        x_nodes = [r for r in tools.known_resources if r.get("domain") == "X"]
        if x_nodes:
            n = x_nodes[0]
            tools.request_resource(n["node_id"], cpu=0.5, ram_mb=512, purpose="bootstrap")
            tools.create_checkpoint(0)
            tools.deploy_workload()
            tools.publish("mission.progress", "bootstrapped_x", {"node_id": n["node_id"]})
    except Exception as e:
        tools.publish("health.agent", "bootstrap_error", {"error": str(e)})

    run_agent_loop(
        "coordinator",
        topics=TOPICS,
        should_replan=_should,
        decide=coordinator_decide,
    )


def main_recovery() -> None:
    run_agent_loop(
        "recovery",
        topics=TOPICS,
        should_replan=lambda s: True if (s.get("memory") or {}).get("x_down") else _should(s),
        decide=recovery_decide,
    )


if __name__ == "__main__":
    role = os.environ.get("ARAS_ROLE", "coordinator")
    mode = os.environ.get("ARAS_AGENT_MODE", "scripted")
    assert mode == "scripted"
    {"analyst": main_analyst, "coordinator": main_coordinator, "recovery": main_recovery}[
        role
    ]()