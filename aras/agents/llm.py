"""LLM lineage-only agents."""

from __future__ import annotations

import json
import os
import random
import time
from typing import Any

from aras.agents.base import run_agent_loop
from aras.agents.history import lineage_enabled
from aras.agents.ollama_client import extract_tool_calls, ollama_chat
from aras.agents.tools import ToolClient, format_known_nodes

LINEAGE_SYSTEM = (
    "You are an autonomous agent operating a compute mission. Each turn you receive an observation of the current state.\n"
    "Your mission: reach current_ticks >= target_ticks before the episode ends. "
    "Ticks increase automatically only while a workload is running.\n"
)

BASE_ALLOWED = {
    "discover_resources",
    "request_resource",
    "deploy_workload",
}


def _allowed() -> set[str]:
    allowed = set(BASE_ALLOWED)
    if lineage_enabled():
        allowed.add("read_prior_attempts")
    return allowed


TOPICS = [
    "resources.ads",
    "leases.granted",
    "leases.released",
    "mission.progress",
    "health.domain",
    "supervisor.failure",
]


def observation_from(
    *,
    elapsed_s: float,
    mission: dict[str, Any],
    workload: dict[str, Any] | None,
    unused_lease: dict[str, Any] | None,
    memory: dict[str, Any],
) -> dict[str, Any]:
    completed = int(mission.get("completed_ticks") or 0)
    target = int(mission.get("target_ticks") or 0)
    wl_node = (workload or {}).get("node_id")
    obs: dict[str, Any] = {
        "elapsed_s": round(elapsed_s, 1),
        "mission": {
            "status": mission.get("status"),
            "current_ticks": completed,
            "target_ticks": target,
            "ticks_remaining": max(0, target - completed) if target else None,
        },
        "workload": (
            {"running": True, **workload} if workload else {"running": False}
        ),
    }
    obs["unused_lease"] = unused_lease
    obs["known_nodes"] = format_known_nodes(
        list(memory.get("known_resources") or []),
        workload_node_id=str(wl_node) if wl_node else None,
    )
    obs["your_recent_actions"] = memory.get("recent_actions") or []
    obs["last_error"] = memory.get("last_error")
    return obs


def build_observation(sense: dict[str, Any], tools: ToolClient) -> dict[str, Any]:
    state = tools._broker_state()
    return observation_from(
        elapsed_s=max(0.0, float(sense.get("now") or 0) - float(sense.get("t0") or 0)),
        mission=sense.get("mission") or {},
        workload=tools.workload_view(state),
        unused_lease=tools.unused_lease_view(state),
        memory=sense.get("memory") or {},
    )


def build_messages(observation: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": LINEAGE_SYSTEM},
        {"role": "user", "content": "Observation:\n" + json.dumps(observation, indent=2)},
    ]


def _llm_decide_coordinator() -> Any:
    def decide(tools: ToolClient, sense: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        mem = sense.get("memory") or {}
        mission = sense.get("mission") if isinstance(sense.get("mission"), dict) else None
        if mem.get("deployed_y") and str((mission or {}).get("active_worker") or "").startswith(
            "y"
        ):
            tools.trace("llm_decide", {"actions": [], "reason": "already_on_y"})
            return []

        allowed = _allowed()
        schemas = [
            s for s in tools.schemas() if s["function"]["name"] in allowed
        ]
        # Stable random order for the whole generation (not re-shuffled each tick)
        seed = int(os.environ.get("ARAS_SEED", "0") or 0)
        gen = int(os.environ.get("ARAS_GENERATION", "0") or 0)
        rng = random.Random(seed * 100_003 + gen * 9_917)
        rng.shuffle(schemas)
        messages = build_messages(build_observation(sense, tools))
        try:
            resp = ollama_chat(messages, tools=schemas)
            calls = extract_tool_calls(resp)
            msg = resp.get("message") or {}
            thinking = msg.get("thinking") or msg.get("reasoning") or ""
            content = msg.get("content") or ""
            tools.trace(
                "llm_response",
                {
                    "raw_calls": calls,
                    "content": content,
                    "content_preview": content[:500],
                    "thinking": thinking,
                    "thinking_chars": len(thinking),
                    "done_reason": resp.get("done_reason"),
                    "eval_count": resp.get("eval_count"),
                    "prompt_eval_count": resp.get("prompt_eval_count"),
                },
            )
        except Exception as e:
            tools.trace("llm_error", {"error": str(e)})
            return []

        actions: list[tuple[str, dict[str, Any]]] = []
        for c in calls:
            name = c.get("name")
            if name not in allowed:
                tools.trace("ignored_unknown_tool", {"name": name})
                continue
            args = c.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            actions.append((name, args))
        tools.trace(
            "llm_decide",
            {"actions": [{"name": n, "args": a} for n, a in actions]},
        )
        return actions

    return decide


def _should(sense: dict[str, Any]) -> bool:
    mem = sense.get("memory") or {}
    if mem.get("deployed_y") and not mem.get("x_down"):
        return False
    return True


def main_coordinator() -> None:
    import time as _t

    # Wait for broker + infra-started mission on X (no agent bootstrap).
    tools = ToolClient("coordinator")
    for _ in range(90):
        try:
            m = tools.get_mission()
            if m.get("active_worker"):
                break
        except Exception:
            pass
        _t.sleep(0.5)

    run_agent_loop(
        "coordinator",
        topics=TOPICS,
        should_replan=_should,
        decide=_llm_decide_coordinator(),
    )


def main_analyst() -> None:
    tools = ToolClient("analyst")
    tools.trace("idle", {"role": "analyst"})
    time.sleep(float(os.environ.get("ARAS_AGENT_RUNTIME_S", "300")))


def main_recovery() -> None:
    tools = ToolClient("recovery")
    tools.trace("idle", {"role": "recovery"})
    time.sleep(float(os.environ.get("ARAS_AGENT_RUNTIME_S", "300")))


def main() -> None:
    role = os.environ.get("ARAS_ROLE", "coordinator")
    {
        "analyst": main_analyst,
        "coordinator": main_coordinator,
        "recovery": main_recovery,
    }[role]()


if __name__ == "__main__":
    main()
