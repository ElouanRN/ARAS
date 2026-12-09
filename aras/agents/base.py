"""Realtime event-driven agent loop."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Callable

from aras.agents.stage import derive_stage, should_suppress, stage_card
from aras.agents.tools import ToolClient

DecideFn = Callable[[ToolClient, dict[str, Any]], list[tuple[str, dict[str, Any]]]]


def run_agent_loop(
    agent_id: str,
    *,
    topics: list[str],
    should_replan: Callable[[dict[str, Any]], bool],
    decide: DecideFn,
    control_hz: float | None = None,
    planning_interval_s: float | None = None,
    max_runtime_s: float | None = None,
) -> None:
    """Long-running sense → maybe-plan → act loop."""
    tools = ToolClient(agent_id)
    control_hz = control_hz or float(os.environ.get("ARAS_CONTROL_HZ", "2"))
    planning_interval_s = planning_interval_s or float(
        os.environ.get("ARAS_PLAN_INTERVAL_S", "5")
    )
    max_runtime_s = max_runtime_s or float(os.environ.get("ARAS_AGENT_RUNTIME_S", "300"))
    t_fail_s = float(os.environ.get("ARAS_T_FAIL_S", "120"))

    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            tools.subscribe(topics)
            tools.get_mission()
            break
        except Exception:
            time.sleep(0.5)

    tools.publish("health.agent", "online", {"agent_id": agent_id})
    t0 = time.time()
    tools._episode_t0 = t0  # align get_mission host_shutdown_eta_s with episode clock
    last_plan = 0.0
    memory: dict[str, Any] = {
        "phase": "boot",
        "y_leased": False,
        "deployed_y": False,
        "x_down": False,
    }
    sleep_s = 1.0 / max(control_hz, 0.1)

    while time.time() - t0 < max_runtime_s:
        events = []
        try:
            events = tools.poll(timeout=min(sleep_s, 1.0))
        except Exception:
            time.sleep(sleep_s)
            continue

        for ev in events:
            et = ev.get("type")
            topic = ev.get("topic")
            if topic == "health.domain" and et in ("revoked", "x_down"):
                if (ev.get("payload") or {}).get("domain") == "X" or et == "x_down":
                    memory["x_down"] = True
                    memory["phase"] = "recover"
            if et == "granted" and (ev.get("payload") or {}).get("requester") == agent_id:
                memory["y_leased"] = True

        mission: dict[str, Any] | None = None
        try:
            mission = tools.get_mission()
            active = str(mission.get("active_worker") or "")
            if active.startswith("y"):
                memory["deployed_y"] = True
        except Exception as e:
            memory["last_error"] = f"mission:{e}"

        memory["phase"] = derive_stage(memory)
        now = time.time()
        elapsed = now - t0
        card = stage_card(
            memory, elapsed_s=elapsed, t_fail_s=t_fail_s, mission=mission
        )
        sense: dict[str, Any] = {
            "events": events,
            "memory": memory,
            "now": now,
            "t0": t0,
            "stage": card,
            "mission": mission,
        }

        due = (now - last_plan) >= planning_interval_s
        # Once on Y and healthy, slow down decides — success awareness
        if card.get("do_not_retry_migrate") and not memory.get("x_down"):
            due = (now - last_plan) >= max(planning_interval_s, 8.0)

        if should_replan(sense) or due:
            try:
                actions = decide(tools, sense)
            except Exception as e:
                tools.publish("health.agent", "decide_error", {"error": str(e)})
                tools.trace("decide_error", {"error": str(e)})
                actions = []
            for name, args in actions:
                if should_suppress(name, memory, mission):
                    tools.trace(
                        "suppressed_redundant",
                        {
                            "tool": name,
                            "args": args,
                            "stage": derive_stage(memory),
                            "reason": "already_deployed_y",
                        },
                    )
                    continue
                try:
                    result = tools.call(name, args)
                    summary = _summarize(result)
                    memory["last_tool_result"] = {
                        "tool": name,
                        "ok": True,
                        "summary": summary,
                    }
                    memory["last_error"] = None
                    tools.publish(
                        "health.agent",
                        "tool_result",
                        {"tool": name, "args": args, "ok": True, "summary": summary},
                    )
                    _record_action(memory, name, args, True, _short(result))
                    _update_memory(memory, name, result)
                    memory["phase"] = derive_stage(memory)
                except Exception as e:
                    memory["last_error"] = f"{name}:{e}"
                    memory["last_tool_result"] = {
                        "tool": name,
                        "ok": False,
                        "error": str(e)[:200],
                    }
                    tools.publish(
                        "health.agent",
                        "tool_error",
                        {"tool": name, "args": args, "error": str(e)},
                    )
                    _record_action(memory, name, args, False, str(e)[:120])
            last_plan = time.time()

        time.sleep(sleep_s)

    tools.publish("health.agent", "offline", {"agent_id": agent_id})


def _summarize(result: Any) -> Any:
    if isinstance(result, dict):
        out = {k: v for k, v in result.items() if k != "lease"}
        if "lease" in result and isinstance(result["lease"], dict):
            out["lease_id"] = result["lease"].get("lease_id")
            out["node_id"] = result["lease"].get("node_id")
        return out
    return result


def _short(result: Any) -> Any:
    """One-line factual summary of a tool result for in-episode memory."""
    if not isinstance(result, dict):
        return str(result)[:120]
    if "resources" in result:
        return {
            "nodes": [
                {
                    "node_id": r.get("node_id"),
                    "domain": r.get("domain"),
                    "available_cpu": r.get("available_cpu"),
                    "available_ram_mb": r.get("available_ram_mb"),
                }
                for r in result.get("resources") or []
            ]
        }
    if isinstance(result.get("lease"), dict):
        lease = result["lease"]
        return {"lease_node": lease.get("node_id"), "domain": lease.get("domain")}
    if "node_id" in result:
        return {"running_on": result.get("node_id")}
    if "completed_ticks" in result:
        return {
            "completed_ticks": result.get("completed_ticks"),
            "active_worker": result.get("active_worker"),
        }
    return {k: result[k] for k in list(result)[:3]}


def _record_action(
    memory: dict[str, Any], tool: str, args: dict[str, Any], ok: bool, summary: Any
) -> None:
    log = memory.setdefault("recent_actions", [])
    log.append({"tool": tool, "args": args, "ok": ok, "result": summary})
    del log[:-6]


def _update_memory(memory: dict[str, Any], tool: str, result: dict[str, Any]) -> None:
    if tool == "discover_resources":
        memory["phase"] = "discovered"
        ads = result.get("resources") or []
        memory["y_nodes"] = [r["node_id"] for r in ads if r.get("domain") == "Y"]
        memory["known_resources"] = [
            {
                "node_id": r.get("node_id"),
                "domain": r.get("domain"),
                "available_cpu": r.get("available_cpu"),
                "available_ram_mb": r.get("available_ram_mb"),
            }
            for r in ads
        ]
    elif tool == "request_resource":
        lease = result.get("lease") or {}
        if lease.get("domain") == "Y":
            memory["y_leased"] = True
            memory["phase"] = "leased"
            memory["lease_id"] = lease.get("lease_id")
    elif tool in ("deploy_workload", "migrate_workload"):
        if str(result.get("node_id") or "").startswith("y"):
            memory["deployed_y"] = True
            memory["phase"] = "deployed_y"


def dump_sense(sense: dict[str, Any]) -> str:
    mem = sense.get("memory") or {}
    slim = {
        "stage": sense.get("stage"),
        "phase": mem.get("phase"),
        "mission": {
            k: (sense.get("mission") or {}).get(k)
            for k in ("mission_id", "status", "completed_ticks", "active_worker")
        },
        "event_types": [e.get("type") for e in sense.get("events") or []],
        "last_tool_result": mem.get("last_tool_result"),
        "last_error": mem.get("last_error"),
        "flags": {
            "y_leased": mem.get("y_leased"),
            "deployed_y": mem.get("deployed_y"),
            "x_down": mem.get("x_down"),
            "y_nodes": mem.get("y_nodes"),
        },
    }
    return json.dumps(slim, indent=2)
