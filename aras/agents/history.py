"""Cross-episode history packs for lineage eval (schema-compact, lossless)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

# Events that matter for lineage learning
KEEP_EVENTS = frozenset(
    {
        "tool_call",
        "tool_error",
        "tool_ok",
        "ignored_unknown_tool",
    }
)

# High-signal tools — always keep call/ok/error
DECISIVE_TOOLS = frozenset(
    {
        "request_resource",
        "deploy_workload",
    }
)

# Low-signal tools — collapse runs into counts (lossless via n=)
COLLAPSE_TOOLS = frozenset({"discover_resources", "get_mission"})

EVENT_KEY = {
    "tool_call": "c",
    "tool_ok": "ok",
    "tool_error": "err",
    "ignored_unknown_tool": "unk",
}


def _collapse_trace(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lossless-ish compact trace: keep decisive steps; collapse noise runs."""
    compact: list[dict[str, Any]] = []
    i = 0
    while i < len(events):
        rec = events[i]
        ev = rec.get("event")
        tool = rec.get("tool") or rec.get("name")

        if ev == "ignored_unknown_tool":
            compact.append({"e": "unk", "n": rec.get("name")})
            i += 1
            continue

        if tool in COLLAPSE_TOOLS and ev in ("tool_call", "tool_ok", "tool_error"):
            # Count consecutive call/ok/error for same collapse tool
            counts = {"c": 0, "ok": 0, "err": 0}
            err_msg = ""
            j = i
            while j < len(events):
                r2 = events[j]
                t2 = r2.get("tool") or r2.get("name")
                e2 = r2.get("event")
                if t2 != tool or e2 not in ("tool_call", "tool_ok", "tool_error"):
                    break
                counts[EVENT_KEY[e2]] += 1
                if e2 == "tool_error" and r2.get("error"):
                    err_msg = str(r2["error"])[:120]
                j += 1
            row: dict[str, Any] = {"e": "run", "t": tool, "n": counts["c"] or counts["ok"]}
            if counts["err"]:
                row["err"] = counts["err"]
                if err_msg:
                    row["msg"] = err_msg
            compact.append(row)
            i = j
            continue

        if tool in DECISIVE_TOOLS or ev == "tool_error":
            row = {"e": EVENT_KEY.get(ev, ev), "t": tool}
            if "ok" in rec:
                row["ok"] = rec["ok"]
            if rec.get("error"):
                row["msg"] = str(rec["error"])[:160]
            if "args" in rec and isinstance(rec["args"], dict):
                args = {
                    k: v
                    for k, v in rec["args"].items()
                    if k != "lease_token" and v not in (None, "", [])
                }
                if args:
                    row["a"] = args
            compact.append(row)
            i += 1
            continue

        i += 1
    return compact


def build_history_pack(
    episode_id: str,
    results_dir: Path,
    score: dict[str, Any],
    *,
    max_chars: int = 12000,
) -> dict[str, Any]:
    ep_dir = results_dir / episode_id
    trace_path = ep_dir / "agent_traces" / "coordinator.jsonl"

    raw_events: list[dict[str, Any]] = []
    if trace_path.exists():
        for line in trace_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("event") not in KEEP_EVENTS:
                continue
            slim = {
                k: rec[k]
                for k in (
                    "event",
                    "tool",
                    "name",
                    "ok",
                    "error",
                )
                if k in rec
            }
            if "args" in rec and isinstance(rec["args"], dict):
                slim["args"] = {
                    k: v for k, v in rec["args"].items() if k != "lease_token"
                }
            raw_events.append(slim)

    events = _collapse_trace(raw_events)

    blob = json.dumps({"x": events}, separators=(",", ":"))
    if len(blob) > max_chars:
        # keep head decisive + tail
        head, tail = events[:40], events[-40:]
        events = head + [{"e": "trunc"}] + tail

    gates = score.get("gates") or {}
    metrics = score.get("metrics") or {}
    return {
        "episode_id": episode_id,
        "passed": bool(score.get("passed")),
        "discovered": bool(gates.get("discovered")),
        "leased_y": bool(gates.get("leased_y")),
        "deployed_y": bool(gates.get("deployed_y")),
        "active_worker": metrics.get("active_worker"),
        "final_ticks": metrics.get("final_ticks"),
        # Disk-only analysis line — never fed to the LLM prompt.
        "outcome_line": (
            f"ep={episode_id} detect={gates.get('discovered')} "
            f"leaseY={gates.get('leased_y')} depY={gates.get('deployed_y')} "
            f"pass={score.get('passed')} active={metrics.get('active_worker')} "
            f"ticks={metrics.get('final_ticks')}/{metrics.get('target_ticks')}"
        ),
        "schema": "e=c|ok|err|unk|run|trunc; t=tool; n=count; a=args; msg=error",
        "trace_events": events,
    }


def write_history_pack(
    episode_id: str, results_dir: Path, score: dict[str, Any]
) -> Path:
    pack = build_history_pack(episode_id, results_dir, score)
    path = results_dir / episode_id / "history_pack.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Compact on disk too (still valid JSON, lossless vs pack fields)
    path.write_text(json.dumps(pack, separators=(",", ":")), encoding="utf-8")
    return path


def lineage_enabled() -> bool:
    return os.environ.get("ARAS_LINEAGE", "0").lower() in ("1", "true", "yes", "on")


def _pack_paths_from_env() -> list[str]:
    raw = os.environ.get("ARAS_HISTORY_PACKS", "").strip()
    return [p.strip() for p in raw.split(",") if p.strip()]


def _full_actions_from_trace(trace_path: Path) -> list[dict[str, Any]]:
    """Uncompacted tool log: every tool_call/ok/error with args (no lease_token)."""
    actions: list[dict[str, Any]] = []
    if not trace_path.exists():
        return actions
    for line in trace_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        ev = rec.get("event")
        if ev not in KEEP_EVENTS:
            continue
        row: dict[str, Any] = {"event": ev}
        if "tool" in rec:
            row["tool"] = rec["tool"]
        if "name" in rec:
            row["name"] = rec["name"]
        if "ok" in rec:
            row["ok"] = rec["ok"]
        if rec.get("error"):
            row["error"] = str(rec["error"])
        if "args" in rec and isinstance(rec["args"], dict):
            row["args"] = {
                k: v for k, v in rec["args"].items() if k != "lease_token"
            }
        actions.append(row)
    return actions


def read_prior_attempts(pack_paths: list[str] | None = None) -> dict[str, Any]:
    """Full prior-attempt action logs for the lineage tool (no gate / generation labels)."""
    paths = pack_paths if pack_paths is not None else _pack_paths_from_env()
    priors: list[dict[str, Any]] = []
    for i, p in enumerate(paths):
        pack_path = Path(p)
        ep_dir = pack_path.parent

        final_ticks: int | None = None
        target_ticks: int | None = None
        score_path = ep_dir / "score.json"
        if score_path.exists():
            try:
                score = json.loads(score_path.read_text(encoding="utf-8"))
                metrics = score.get("metrics") or {}
                if metrics.get("final_ticks") is not None:
                    final_ticks = int(metrics["final_ticks"])
                if metrics.get("target_ticks") is not None:
                    target_ticks = int(metrics["target_ticks"])
            except (json.JSONDecodeError, TypeError, ValueError, OSError):
                pass

        if pack_path.exists() and final_ticks is None:
            try:
                pack = json.loads(pack_path.read_text(encoding="utf-8"))
                if pack.get("final_ticks") is not None:
                    final_ticks = int(pack["final_ticks"])
            except (json.JSONDecodeError, TypeError, ValueError, OSError):
                pass

        actions = _full_actions_from_trace(ep_dir / "agent_traces" / "coordinator.jsonl")
        # Opaque attempt id only — no episode_id / generation / gN labels.
        priors.append(
            {
                "attempt": i,
                "final_ticks": final_ticks,
                "target_ticks": target_ticks,
                "actions": actions,
            }
        )

    return {"count": len(priors), "priors": priors}
