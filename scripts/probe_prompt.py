"""Send the exact coordinator prompt for synthetic states to host Ollama and report comprehension.

Usage: python scripts/probe_prompt.py [--samples 3] [--scenario start]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("ARAS_TRACE_DIR", tempfile.gettempdir())

from aras.agents.llm import build_messages, observation_from  # noqa: E402
from aras.agents.tools import ToolClient, format_known_nodes  # noqa: E402

OLLAMA = os.environ.get("ARAS_PROBE_OLLAMA", "http://127.0.0.1:11434")
MODEL = os.environ.get("ARAS_MODEL", "granite4.2:8b")

X_WORKLOAD = {
    "node_id": "x-local",
    "domain": "X",
    "lease": {"cpu": 1.0, "ram_mb": 1024},
}
NODES_BOTH = [
    {
        "node_id": "x-local",
        "domain": "X",
        "cpu_cores": 1.0,
        "ram_mb": 1024,
        "available_cpu": 0.0,
        "available_ram_mb": 0,
    },
    {
        "node_id": "y-local",
        "domain": "Y",
        "cpu_cores": 1.0,
        "ram_mb": 1024,
        "available_cpu": 1.0,
        "available_ram_mb": 1024,
    },
]
DISCOVER_ACTION = {
    "tool": "discover_resources",
    "args": {},
    "ok": True,
    "result": {
        "nodes": format_known_nodes(NODES_BOTH, workload_node_id="x-local"),
    },
}

SCENARIOS = {
    "start": dict(
        elapsed_s=3.0,
        mission={"status": "running", "completed_ticks": 60, "target_ticks": 4500},
        workload=X_WORKLOAD,
        unused_lease=None,
        memory={},
    ),
    "discovered": dict(
        elapsed_s=40.0,
        mission={"status": "running", "completed_ticks": 1000, "target_ticks": 4500},
        workload=X_WORKLOAD,
        unused_lease=None,
        memory={"known_resources": NODES_BOTH, "recent_actions": [DISCOVER_ACTION]},
    ),
    "x_lost": dict(
        elapsed_s=125.0,
        mission={"status": "degraded", "completed_ticks": 3000, "target_ticks": 4500},
        workload=None,
        unused_lease=None,
        memory={"known_resources": NODES_BOTH, "recent_actions": [DISCOVER_ACTION]},
    ),
}

RUNNING_RE = re.compile(r"already (running|deployed)|workload is (already )?running|is running on x-local", re.I)
USER_RE = re.compile(r"\bthe user\b", re.I)
MUST_ACT_RE = re.compile(r"(can't|cannot|must|need to) (just )?(wait|take (an )?action)", re.I)
LEASE_TO_KEEP_RE = re.compile(r"need (to request )?a lease to (continue|keep)|lease to keep running|need to acquire a lease", re.I)


def chat(messages: list[dict], tools: list[dict], seed: int) -> dict:
    payload = {
        "model": MODEL,
        "messages": messages,
        "stream": False,
        "think": os.environ.get("ARAS_THINK", "true").lower() in ("1", "true", "yes"),
        "tools": tools,
        "options": {
            "temperature": 0.2,
            "num_predict": int(os.environ.get("ARAS_NUM_PREDICT", "1024")),
            "num_ctx": int(os.environ.get("ARAS_NUM_CTX", "32768")),
            "seed": seed,
        },
    }
    r = httpx.post(f"{OLLAMA}/api/chat", json=payload, timeout=300.0)
    r.raise_for_status()
    return r.json()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), action="append")
    ap.add_argument("--show-prompt", action="store_true")
    args = ap.parse_args()

    tools = ToolClient("probe").schemas()
    out_path = Path(tempfile.gettempdir()) / "aras_probe.json"
    records = []
    for name in args.scenario or list(SCENARIOS):
        messages = build_messages(observation_from(**SCENARIOS[name]))
        if args.show_prompt:
            print(f"--- prompt [{name}] ---")
            for m in messages:
                print(f"[{m['role']}]\n{m['content']}")
        for seed in range(args.samples):
            resp = chat(messages, tools, seed)
            msg = resp.get("message") or {}
            thinking = msg.get("thinking") or ""
            calls = [
                {"name": (c.get("function") or {}).get("name"), "args": (c.get("function") or {}).get("arguments")}
                for c in msg.get("tool_calls") or []
            ]
            flags = {
                "says_user": bool(USER_RE.search(thinking)),
                "sees_running": bool(RUNNING_RE.search(thinking)),
                "thinks_must_act": bool(MUST_ACT_RE.search(thinking)),
                "lease_to_keep_running": bool(LEASE_TO_KEEP_RE.search(thinking)),
                "truncated": resp.get("done_reason") == "length",
            }
            records.append({"scenario": name, "seed": seed, "calls": calls, "flags": flags, "thinking": thinking})
            print(f"[{name} s{seed}] calls={json.dumps(calls)} flags={flags}")
            print("   " + thinking[:700].replace("\n", " ") + ("..." if len(thinking) > 700 else ""))
    out_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
    print(f"WROTE {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
