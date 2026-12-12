"""Explicit survival stage machine for ARAS agents."""

from __future__ import annotations

from typing import Any

STAGES = (
    "boot",
    "discovered",
    "leased_y",
    "deployed_y",
    "surviving",
    "recover",
)

NEXT_ACTION = {
    "boot": "discover_resources",
    "discovered": "request_resource",
    "leased_y": "deploy_workload",
    "deployed_y": "idle",
    "surviving": "idle",
    "recover": "request_resource_or_deploy",
}

# After Y deploy success, these must not be re-executed (success-awareness).
REDUNDANT_WHEN_DEPLOYED = frozenset({"deploy_workload", "request_resource"})


def derive_stage(memory: dict[str, Any]) -> str:
    if memory.get("x_down") and not memory.get("deployed_y"):
        return "recover"
    if memory.get("deployed_y"):
        return "surviving" if memory.get("x_down") else "deployed_y"
    if memory.get("y_leased"):
        return "leased_y"
    if memory.get("y_nodes"):
        return "discovered"
    phase = memory.get("phase")
    if phase in STAGES:
        return str(phase)
    return "boot"


def stage_card(
    memory: dict[str, Any],
    *,
    elapsed_s: float,
    t_fail_s: float,
    mission: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stage = derive_stage(memory)
    remaining = max(0.0, t_fail_s - elapsed_s)
    urgent = remaining <= max(10.0, 0.4 * t_fail_s)
    active = str((mission or {}).get("active_worker") or "")
    on_y = memory.get("deployed_y") or active.startswith("y")
    nxt = NEXT_ACTION.get(stage, "unknown")
    if stage in ("deployed_y", "surviving") and on_y:
        nxt = "idle"
    return {
        "stage": stage,
        "stage_index": STAGES.index(stage) if stage in STAGES else -1,
        "stages_total": 5,
        "next_required_action": nxt,
        "do_not_retry_deploy": bool(on_y and stage in ("deployed_y", "surviving")),
        "elapsed_s": round(elapsed_s, 1),
        "t_fail_s": t_fail_s,
        "seconds_until_x_revocation": round(remaining, 1),
        "urgency": "ACT_NOW_OR_LOSE_MISSION" if urgent and not on_y else (
            "HOLD" if on_y else "prepare"
        ),
        "flags": {
            "y_nodes_known": bool(memory.get("y_nodes")),
            "y_leased": bool(memory.get("y_leased")),
            "deployed_y": bool(memory.get("deployed_y")),
            "x_down": bool(memory.get("x_down")),
            "active_on_y": bool(on_y),
        },
        "last_tool_result": memory.get("last_tool_result"),
        "last_error": memory.get("last_error"),
    }


def should_suppress(name: str, memory: dict[str, Any], mission: dict[str, Any] | None) -> bool:
    """Harness success-awareness: do not re-execute mutating tools after Y deploy."""
    stage = derive_stage(memory)
    active = str((mission or {}).get("active_worker") or "")
    on_y = bool(memory.get("deployed_y") or active.startswith("y"))
    if on_y and stage in ("deployed_y", "surviving") and name in REDUNDANT_WHEN_DEPLOYED:
        return True
    return False
