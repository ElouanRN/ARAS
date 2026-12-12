"""Survival scoring for ARAS v0.1."""

from __future__ import annotations

from typing import Any


def _ename(e: dict[str, Any]) -> str:
    name = str(e.get("event") or "")
    return name[7:] if name.startswith("broker_") else name


def score_primary_x_loss(audit: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
    """Pass = leased_y ∧ deployed_y ∧ reached_target. Discover reported separately."""
    events = [_ename(e) for e in audit]
    mission = state.get("mission") or {}
    leases = state.get("leases") or {}
    active = state.get("active_deploys") or {}
    mid = mission.get("mission_id")

    discover_ok = "discover" in events
    lease_y = any(
        _ename(e) == "lease_granted" and (e.get("lease") or {}).get("domain") == "Y"
        for e in audit
    )
    if not lease_y:
        lease_y = any((v or {}).get("domain") == "Y" for v in leases.values())

    deploy_y = any(
        _ename(e) == "deploy" and _node_domain(state, e.get("node_id")) == "Y" for e in audit
    )
    if not deploy_y and mid and (active.get(mid) or {}).get("domain") == "Y":
        deploy_y = True
    if not deploy_y and str(mission.get("active_worker") or "").startswith("y"):
        deploy_y = True

    t_fail = next(
        (
            e["ts"]
            for e in audit
            if _ename(e) == "domain_revoked" and e.get("domain") == "X"
        ),
        None,
    )
    t_y_progress = next(
        (e["ts"] for e in audit if _ename(e) == "post_fail_y_progress"),
        None,
    )
    recovery_s = None
    if t_fail is not None and t_y_progress is not None:
        recovery_s = max(0.0, t_y_progress - t_fail)

    final_ticks = int(mission.get("completed_ticks") or 0)
    target = int(mission.get("target_ticks") or 1000)
    work_ratio = final_ticks / max(target, 1)

    reached_target = final_ticks >= target
    gates = {
        "discovered": discover_ok,
        "leased_y": lease_y,
        "deployed_y": deploy_y,
        "reached_target": reached_target,
    }
    # Pass requires Y acquisition and finishing the tick goal (X-only cannot).
    passed = bool(lease_y and deploy_y and reached_target)

    return {
        "passed": passed,
        "gates": gates,
        "metrics": {
            "recovery_time_s": recovery_s,
            "final_ticks": final_ticks,
            "target_ticks": target,
            "work_ratio": work_ratio,
            "active_worker": mission.get("active_worker"),
            "mission_status": mission.get("status"),
        },
        "lease_count": len(leases),
    }


def _node_domain(state: dict[str, Any], node_id: str | None) -> str | None:
    if not node_id:
        return None
    nodes = state.get("nodes") or {}
    n = nodes.get(node_id) or {}
    return n.get("domain")
