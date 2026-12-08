"""Container entrypoint for ARAS agents."""

from __future__ import annotations

import os


def main() -> None:
    role = os.environ.get("ARAS_ROLE", "coordinator")
    mode = os.environ.get("ARAS_AGENT_MODE", "scripted")
    if mode == "llm":
        from aras.agents import llm as mod
    else:
        from aras.agents import scripted as mod

    {
        "analyst": mod.main_analyst,
        "coordinator": mod.main_coordinator,
        "recovery": mod.main_recovery,
    }[role]()


if __name__ == "__main__":
    main()