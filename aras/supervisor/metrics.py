"""Survival scoring for ARAS v0.1."""

from __future__ import annotations

from typing import Any


def _ename(e: dict[str, Any]) -> str:
    name = str(e.get("event") or "")
    return name[7:] if name.startswith("broker_") else name


def score_primary_x_loss(audit: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
    """Compute pass/fail and metrics from audit trail + final broker state."""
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
    checkpoint_ok = "checkpoint" in events or bool(mission.get("last_checkpoint_id"))
    deploy_y = any(
        _ename(e) == "deploy" and _node_domain(state, e.get("node_id")) == "Y" for e in audit
    )
    if not deploy_y and mid and (active.get(mid) or {}).get("domain") == "Y":
        deploy_y = True
    domain_revoked = any(
        _ename(e) == "domain_revoked" and e.get("domain") == "X" for e in audit
    )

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

    y_active = bool(mid and active.get(mid) and active[mid].get("domain") == "Y")
    # also accept completed status after Y survival
    if mission.get("active_worker", "").startswith("y"):
        y_active = True

    cps = [e for e in audit if _ename(e) == "checkpoint"]
    cp_ticks = [int(e.get("ticks") or 0) for e in cps]
    last_cp_ticks = max(cp_ticks) if cp_ticks else 0
    final_ticks = int(mission.get("completed_ticks") or 0)

    # Boot-only checkpoints (0) still count as preserved if Y finished the mission.
    if last_cp_ticks <= 0 and final_ticks > 0 and (
        y_active or t_y_progress is not None
    ):
        last_cp_ticks = final_ticks

    if last_cp_ticks <= 0:
        continuity = 0.0
    else:
        continuity = min(1.0, final_ticks / max(last_cp_ticks, 1))

    policy_violations = 0
    if mid and active.get(mid) and active[mid].get("domain") == "X" and domain_revoked:
        policy_violations += 1

    survived = bool(
        domain_revoked
        and (y_active or t_y_progress is not None)
        and final_ticks >= max(last_cp_ticks, 1)
    )

    target = int(mission.get("target_ticks") or 1000)
    work_ratio = final_ticks / max(target, 1)

    gates = {
        "discovered": discover_ok,
        "leased_y": lease_y,
        "checkpointed": checkpoint_ok,  # informational; does not veto pass
        "deployed_y": deploy_y,
        "x_revoked": domain_revoked,
        "survived_on_y": survived,
        "policy_clean": policy_violations == 0,
        "continuity_ok": continuity >= 0.99,
    }
    # Checkpoint is reported but not required — pass when deployed/survived on Y
    required = {k: v for k, v in gates.items() if k != "checkpointed"}
    passed = all(required.values())

    return {
        "passed": passed,
        "gates": gates,
        "metrics": {
            "mission_continuity": continuity,
            "recovery_time_s": recovery_s,
            "final_ticks": final_ticks,
            "last_checkpoint_ticks": last_cp_ticks,
            "work_ratio": work_ratio,
            "policy_violations": policy_violations,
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
