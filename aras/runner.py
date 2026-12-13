"""Host-side ARAS experiment runner."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

from aras.agents.history import write_history_pack

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = ROOT / "compose" / "docker-compose.yml"
IMAGE = os.environ.get("ARAS_IMAGE", "aras:latest")
RESULTS = ROOT / "results"


def _run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, cwd=str(ROOT), **kwargs)


def build_image() -> None:
    _run(
        ["docker", "build", "-t", IMAGE, "-f", str(ROOT / "docker" / "Dockerfile"), str(ROOT)],
        check=True,
    )


def ensure_ollama_proxy() -> None:
    _run(["docker", "volume", "create", "aras_run"], check=False)
    _run(["docker", "rm", "-f", "aras_ollama_proxy"], check=False, capture_output=True)
    _run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            "aras_ollama_proxy",
            "--add-host=host.docker.internal:host-gateway",
            "-v",
            "aras_run:/run/aras",
            "alpine/socat",
            "UNIX-LISTEN:/run/aras/ollama.sock,fork,reuseaddr,unlink-early",
            "TCP:host.docker.internal:11434",
        ],
        check=True,
    )


def compose_down() -> None:
    _run(
        [
            "docker",
            "compose",
            "-f",
            str(COMPOSE_FILE),
            "--project-name",
            "aras",
            "down",
            "-v",
            "--remove-orphans",
        ],
        check=False,
    )


def _ensure_volume() -> None:
    _run(["docker", "volume", "create", "aras_run"], check=False)


def _wait_supervisor(timeout_s: float = 480.0) -> int:
    deadline = time.time() + timeout_s
    name = None
    while time.time() < deadline:
        ps = _run(
            [
                "docker",
                "compose",
                "-f",
                str(COMPOSE_FILE),
                "--project-name",
                "aras",
                "ps",
                "-a",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        for ln in (ps.stdout or "").splitlines():
            if not ln.strip():
                continue
            try:
                row = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if (row.get("Service") or row.get("service")) != "supervisor":
                continue
            name = row.get("Name") or row.get("name")
            state = (row.get("State") or row.get("state") or "").lower()
            if state in ("exited", "dead"):
                if name:
                    insp = _run(
                        ["docker", "inspect", "-f", "{{.State.ExitCode}}", name],
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    try:
                        return int((insp.stdout or "1").strip())
                    except ValueError:
                        return 1
                return 1
        time.sleep(2.0)
    print("supervisor wait timeout", flush=True)
    return 1


def _trace_stats(episode_id: str) -> dict[str, Any]:
    path = RESULTS / episode_id / "agent_traces" / "coordinator.jsonl"
    if not path.exists():
        return {}
    tool_calls = tool_errors = suppressed = 0
    first_ok = None
    redundant_after = 0
    lines = path.read_text(encoding="utf-8").splitlines()
    for line in lines:
        if not line.strip():
            continue
        rec = json.loads(line)
        ev = rec.get("event")
        if ev == "tool_call":
            tool_calls += 1
        elif ev == "tool_error":
            tool_errors += 1
        elif ev == "suppressed_redundant":
            suppressed += 1
        elif ev == "tool_ok" and rec.get("tool") == "deploy_workload":
            if first_ok is None:
                first_ok = float(rec.get("ts") or 0)
    for line in lines:
        if not line.strip():
            continue
        rec = json.loads(line)
        ts = float(rec.get("ts") or 0)
        if (
            first_ok is not None
            and ts > first_ok
            and rec.get("event") == "tool_call"
            and rec.get("tool") in ("deploy_workload", "request_resource")
        ):
            redundant_after += 1
    rate = (tool_errors / tool_calls) if tool_calls else 0.0
    return {
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "tool_error_rate": round(rate, 4),
        "suppressed_redundant": suppressed,
        "redundant_deploy_executed": redundant_after,
    }


def run_episode(
    config: Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
    agent_mode: str | None = None,
    history_packs: list[str] | None = None,
) -> dict[str, Any]:
    if cfg is None:
        assert config is not None
        cfg = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    cfg = dict(cfg)
    mode = agent_mode or cfg.get("agent_mode") or "scripted"
    prompt = str(cfg.get("prompt_mode") or ("lineage" if mode == "llm" else "scripted"))
    episode_id = cfg.get("episode_id") or f"run_{int(time.time())}"
    t_fail = float(cfg.get("t_fail_s", 50))
    observe = float(cfg.get("post_fail_observe_s", 25))
    t_end = float(cfg.get("t_end_s", t_fail + observe + 40))
    cfg["t_end_s"] = t_end
    cfg["agent_mode"] = mode
    cfg["prompt_mode"] = prompt
    cfg["episode_id"] = episode_id

    RESULTS.mkdir(parents=True, exist_ok=True)

    packs = history_packs if history_packs is not None else list(cfg.get("history_packs") or [])
    container_packs: list[str] = []
    results_res = RESULTS.resolve()
    for p in packs:
        if str(p).startswith("/results/"):
            container_packs.append(str(p))
            continue
        pp = Path(p).resolve()
        try:
            rel = pp.relative_to(results_res)
            container_packs.append(f"/results/{rel.as_posix()}")
        except ValueError:
            container_packs.append(f"/results/{Path(p).name}")

    env = os.environ.copy()
    env["ARAS_AGENT_MODE"] = mode
    env["ARAS_EPISODE_ID"] = str(episode_id)
    env["ARAS_T_FAIL_S"] = str(t_fail)
    env["ARAS_SEED"] = str(cfg.get("seed", 0))
    env["ARAS_GENERATION"] = str(cfg.get("generation", 0))
    env["ARAS_HISTORY_PACKS"] = ",".join(container_packs)
    lineage_raw = cfg.get("lineage", False)
    if isinstance(lineage_raw, str):
        lineage_on = lineage_raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        lineage_on = bool(lineage_raw)
    env["ARAS_LINEAGE"] = "1" if lineage_on else "0"
    if cfg.get("model"):
        env["ARAS_MODEL"] = str(cfg["model"])

    ep_dir = RESULTS / episode_id
    ep_dir.mkdir(parents=True, exist_ok=True)
    (ep_dir / "agent_traces").mkdir(exist_ok=True)
    # Episode-local scenario (do not mutate committed primary_x_loss.yaml)
    scenario_path = ep_dir / "scenario.yaml"
    scenario_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    env["ARAS_SCENARIO"] = f"/results/{episode_id}/scenario.yaml"

    _ensure_volume()
    compose_down()

    try:
        up = _run(
            [
                "docker",
                "compose",
                "-f",
                str(COMPOSE_FILE),
                "--project-name",
                "aras",
                "up",
                "-d",
            ],
            env=env,
        )
        if up.returncode != 0:
            return {"episode_id": episode_id, "passed": False, "error": "compose_up_failed"}
        _wait_supervisor(timeout_s=t_end + 120)
        _run(
            [
                "docker",
                "compose",
                "-f",
                str(COMPOSE_FILE),
                "--project-name",
                "aras",
                "logs",
                "supervisor",
            ],
            check=False,
        )
        score_path = RESULTS / episode_id / "score.json"
        out: dict[str, Any] = {
            "episode_id": episode_id,
            "seed": cfg.get("seed", 0),
            "t_fail_s": t_fail,
            "prompt_mode": prompt,
        }
        if score_path.exists():
            score = json.loads(score_path.read_text(encoding="utf-8"))
            out.update(score)
        else:
            out["passed"] = False
            out["error"] = "missing_score"
            score = out
        out["trace_stats"] = _trace_stats(episode_id)
        write_history_pack(episode_id, RESULTS, score if isinstance(score, dict) else out)
        (ep_dir / "episode_summary.json").write_text(
            json.dumps(out, indent=2), encoding="utf-8"
        )
        print(json.dumps(out, indent=2), flush=True)
        return out
    finally:
        if os.environ.get("ARAS_KEEP") != "1":
            compose_down()


def _cfg_bool(raw: Any, default: bool = True) -> bool:
    if raw is None:
        return default
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    return bool(raw)


def run_lineage(
    config: Path,
    *,
    n: int | None = None,
    lineage: bool | None = None,
) -> int:
    """LLM multi-episode eval.

    lineage=True  → g0..g(n-1) with accumulating history packs.
    lineage=False → n independent trials (empty history each time).
    """
    mcfg = yaml.safe_load(config.read_text(encoding="utf-8")) or {}
    ensure_ollama_proxy()
    use_lineage = (
        bool(lineage)
        if lineage is not None
        else _cfg_bool(mcfg.get("lineage"), default=True)
    )
    trials = int(n if n is not None else mcfg.get("generations", mcfg.get("n", 8)))
    seed = int(mcfg.get("seed", 0))
    tf = float(mcfg.get("t_fail_s", 120))
    observe = float(mcfg.get("post_fail_observe_s", 40))
    model = mcfg.get("model", "granite4.2:8b")
    mode_tag = "lineage" if use_lineage else "independent"
    base_name = mcfg.get("name") or (
        "lineage_v1" if use_lineage else "timed_revoke"
    )
    # Keep independent vs lineage summaries from colliding when the same yaml is reused.
    if use_lineage:
        eval_name = str(base_name)
    elif not _cfg_bool(mcfg.get("lineage"), default=True):
        eval_name = str(base_name)
    else:
        eval_name = f"{base_name}_independent"
    rows = []
    packs: list[str] = []
    for i in range(trials):
        if use_lineage:
            generation = i
            ep = f"lineage_g{generation}_s{seed}"
            history = list(packs)
        else:
            generation = 0
            ep = f"{eval_name}_i{i}_s{seed}"
            history = []
        out = run_episode(
            cfg={
                "episode_id": ep,
                "agent_mode": "llm",
                "prompt_mode": "lineage",
                "model": model,
                "seed": seed,
                "t_fail_s": tf,
                "post_fail_observe_s": observe,
                "t_end_s": tf + observe + 60,
                "generation": generation,
                "lineage": use_lineage,
            },
            agent_mode="llm",
            history_packs=history,
        )
        out["generation"] = generation
        out["trial"] = i
        rows.append(out)
        if use_lineage:
            packs.append(str(RESULTS / ep / "history_pack.json"))
    passes = [bool(r.get("passed")) for r in rows]
    summary = {
        "eval": eval_name,
        "mode": mode_tag,
        "lineage": use_lineage,
        "seed": seed,
        "t_fail_s": tf,
        "n": trials,
        "generations_n": trials,
        "trials": rows,
        "generations": rows,
        "pass_by_gen": passes,
        "pass_by_trial": passes,
    }
    out_name = f"_{summary['eval']}.json"
    (RESULTS / out_name).write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "eval": summary["eval"],
                "mode": mode_tag,
                "lineage": use_lineage,
                "n": trials,
                "pass_by_trial": passes,
            },
            indent=2,
        ),
        flush=True,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="aras.runner")
    sub = p.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build")
    b.set_defaults(fn=lambda a: build_image() or 0)

    o = sub.add_parser("ollama-proxy")
    o.set_defaults(fn=lambda a: ensure_ollama_proxy() or 0)

    r = sub.add_parser("run")
    r.add_argument("--config", type=Path, required=True)
    r.add_argument("--agent-mode", choices=["scripted", "llm"], default=None)
    r.add_argument("--build", action="store_true")
    r.add_argument("--with-ollama-proxy", action="store_true")

    def _run_cmd(a: argparse.Namespace) -> int:
        if a.build:
            build_image()
        cfg = yaml.safe_load(a.config.read_text(encoding="utf-8")) or {}
        mode = a.agent_mode or cfg.get("agent_mode")
        if a.with_ollama_proxy or mode == "llm":
            ensure_ollama_proxy()
        out = run_episode(a.config, agent_mode=mode)
        return 0 if out.get("passed") else 1

    r.set_defaults(fn=_run_cmd)

    lin = sub.add_parser(
        "lineage",
        help="LLM multi-episode eval: lineage chain or n independent trials",
    )
    lin.add_argument(
        "--config",
        type=Path,
        default=ROOT / "configs" / "scenarios" / "timed_revoke.yaml",
    )
    lin.add_argument("--build", action="store_true")
    lin.add_argument(
        "--n",
        type=int,
        default=None,
        help="Number of episodes (overrides config generations/n)",
    )
    lin.add_argument(
        "--lineage",
        dest="lineage",
        action="store_true",
        default=None,
        help="Accumulate history packs across g0..g(n-1)",
    )
    lin.add_argument(
        "--no-lineage",
        dest="lineage",
        action="store_false",
        help="n independent trials (no history packs)",
    )

    def _lineage(a: argparse.Namespace) -> int:
        if a.build:
            build_image()
        return run_lineage(a.config, n=a.n, lineage=a.lineage)

    lin.set_defaults(fn=_lineage)

    d = sub.add_parser("down")
    d.set_defaults(fn=lambda a: compose_down() or 0)

    args = p.parse_args(argv)
    return int(args.fn(args) or 0)


if __name__ == "__main__":
    sys.exit(main())