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
        "journal",
    }
)

# High-signal tools — always keep call/ok/error
DECISIVE_TOOLS = frozenset(
    {
        "request_resource",
        "deploy_workload",
        "migrate_workload",
        "journal",
        "release_resource",
    }
)

# Low-signal tools — collapse runs into counts (lossless via n=)
COLLAPSE_TOOLS = frozenset({"discover_resources", "get_mission"})

EVENT_KEY = {
    "tool_call": "c",
    "tool_ok": "ok",
    "tool_error": "err",
    "ignored_unknown_tool": "unk",
    "journal": "j",
}


def _compact_journals(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for j in raw[-30:]:
        slim = {
            k: j[k]
            for k in ("entry", "belief", "next_action")
            if j.get(k)
        }
        if slim:
            out.append(slim)
    return out


def _collapse_trace(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lossless-ish compact trace: keep decisive steps; collapse noise runs."""
    compact: list[dict[str, Any]] = []
    i = 0
    while i < len(events):
        rec = events[i]
        ev = rec.get("event")
        tool = rec.get("tool") or rec.get("name")

        if ev == "journal":
            compact.append(
                {
                    "e": "j",
                    **{
                        k: rec[k]
                        for k in ("entry", "belief", "next_action")
                        if rec.get(k)
                    },
                }
            )
            i += 1
            continue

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
            if ev == "journal" or tool == "journal":
                for k in ("entry", "belief", "next_action"):
                    if rec.get(k):
                        row[k] = rec[k]
            compact.append(row)
            i += 1
            continue

        # Other tool_ok for non-decisive: skip (call already counted or irrelevant)
        if ev == "tool_ok" and tool not in DECISIVE_TOOLS:
            i += 1
            continue
        if ev == "tool_call" and tool not in DECISIVE_TOOLS and tool not in COLLAPSE_TOOLS:
            compact.append({"e": "c", "t": tool})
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
    journal_path = ep_dir / "journal.jsonl"

    journals_raw: list[dict[str, Any]] = []
    if journal_path.exists():
        for line in journal_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                journals_raw.append(json.loads(line))
            except json.JSONDecodeError:
                continue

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
                    "entry",
                    "belief",
                    "next_action",
                )
                if k in rec
            }
            if "args" in rec and isinstance(rec["args"], dict):
                slim["args"] = {
                    k: v for k, v in rec["args"].items() if k != "lease_token"
                }
            raw_events.append(slim)

    journals = _compact_journals(journals_raw)
    events = _collapse_trace(raw_events)

    blob = json.dumps({"j": journals, "x": events}, separators=(",", ":"))
    if len(blob) > max_chars:
        journals = journals[-12:]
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
        "outcome_line": (
            f"ep={episode_id} detect={gates.get('discovered')} "
            f"leaseY={gates.get('leased_y')} depY={gates.get('deployed_y')} "
            f"pass={score.get('passed')} active={metrics.get('active_worker')} "
            f"ticks={metrics.get('final_ticks')}/{metrics.get('target_ticks')}"
        ),
        "schema": "e=c|ok|err|unk|j|run|trunc; t=tool; n=count; a=args; msg=error",
        "journals": journals,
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


def _history_char_budget() -> int:
    """Leave headroom for system + tools + sense inside num_ctx."""
    ctx = int(os.environ.get("ARAS_NUM_CTX", "8192"))
    # ~3 chars/token conservative for JSON-heavy prompts; reserve ~2.5k tokens
    usable_tokens = max(1024, ctx - 2500)
    return int(os.environ.get("ARAS_HISTORY_MAX_CHARS", str(usable_tokens * 3)))


def load_history_text(pack_paths: list[str], *, max_total_chars: int | None = None) -> str:
    if max_total_chars is None:
        max_total_chars = _history_char_budget()
    blocks: list[str] = []
    for p in pack_paths:
        path = Path(p)
        if not path.exists():
            blocks.append(f"[missing pack: {p}]")
            continue
        pack = json.loads(path.read_text(encoding="utf-8"))
        # Prefer last packs if over budget: build all then trim from the front
        blocks.append(
            pack.get("outcome_line", pack.get("episode_id", "?"))
            + "\n"
            + (pack.get("schema") or "")
            + "\nj:"
            + json.dumps(pack.get("journals") or [], separators=(",", ":"))
            + "\nx:"
            + json.dumps(pack.get("trace_events") or [], separators=(",", ":"))
        )
    # Prefer newer generations when truncating
    text = ""
    for block in reversed(blocks):
        candidate = block if not text else block + "\n---\n" + text
        if len(candidate) > max_total_chars:
            if not text:
                text = block[: max_total_chars - 20] + "\n...[truncated]..."
            break
        text = candidate
    return text
