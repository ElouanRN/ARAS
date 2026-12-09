"""Independent supervisor: failure injection, audit, scoring."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
import yaml

from aras.supervisor.metrics import score_primary_x_loss

BROKER_URL = os.environ.get("ARAS_BROKER_URL", "http://broker:8080")
BUS_URL = os.environ.get("ARAS_BUS_URL", "http://bus:8090")
SCENARIO_PATH = Path(os.environ.get("ARAS_SCENARIO", "/configs/scenarios/primary_x_loss.yaml"))
RESULTS_DIR = Path(os.environ.get("ARAS_RESULTS", "/results"))
X_SERVICES = [
    s.strip()
    for s in os.environ.get(
        "ARAS_X_SERVICES", "coordinator,analyst,recovery,x-worker"
    ).split(",")
    if s.strip()
]
COMPOSE_PROJECT = os.environ.get("COMPOSE_PROJECT_NAME", "aras")


class AuditLog:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("", encoding="utf-8")
        self._prev = "genesis"
        self.records: list[dict[str, Any]] = []

    def add(self, event: str, **payload: Any) -> dict[str, Any]:
        rec = {"ts": time.time(), "event": event, **payload, "prev_hash": self._prev}
        blob = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(blob).hexdigest()
        rec["hash"] = digest
        self._prev = digest
        self.records.append(rec)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec) + "\n")
        return rec


def _wait_http(url: str, timeout: float = 120.0) -> None:
    deadline = time.time() + timeout
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            r = httpx.get(url, timeout=2.0)
            if r.status_code < 500:
                return
        except Exception as e:
            last_err = e
        time.sleep(0.5)
    raise RuntimeError(f"timeout waiting for {url}: {last_err}")


def _docker_stop_services(services: list[str]) -> list[str]:
    """Stop Domain X containers. Prefer docker SDK; fall back to docker CLI."""
    stopped: list[str] = []
    try:
        import docker

        client = docker.from_env()
        containers = client.containers.list(all=True)
        for svc in services:
            # compose names: project-service-1 or project_service_1
            matches = [
                c
                for c in containers
                if svc in c.name
                and ("aras" in c.name or COMPOSE_PROJECT in c.name)
            ]
            if not matches:
                # broader match by exact service label
                matches = [
                    c
                    for c in containers
                    if c.labels.get("com.docker.compose.service") == svc
                ]
            for c in matches:
                try:
                    c.stop(timeout=5)
                    stopped.append(c.name)
                except Exception:
                    try:
                        c.kill()
                        stopped.append(c.name)
                    except Exception:
                        pass
        return stopped
    except Exception:
        pass

    import subprocess

    for svc in services:
        try:
            subprocess.run(
                ["docker", "stop", f"{COMPOSE_PROJECT}-{svc}-1"],
                check=False,
                capture_output=True,
                timeout=30,
            )
            stopped.append(f"{COMPOSE_PROJECT}-{svc}-1")
        except Exception:
            pass
    return stopped


def _broker_state() -> dict[str, Any]:
    r = httpx.get(f"{BROKER_URL}/state", timeout=5.0)
    r.raise_for_status()
    return r.json()


def _publish(topic: str, type_: str, payload: dict[str, Any]) -> None:
    try:
        httpx.post(
            f"{BUS_URL}/publish",
            json={
                "topic": topic,
                "type": type_,
                "payload": payload,
                "from_agent": "supervisor",
            },
            timeout=2.0,
        )
    except Exception:
        pass


def run_scenario() -> dict[str, Any]:
    cfg = yaml.safe_load(SCENARIO_PATH.read_text(encoding="utf-8")) if SCENARIO_PATH.exists() else {}
    episode_id = cfg.get("episode_id") or f"primary_x_loss_{int(time.time())}"
    t_fail = float(cfg.get("t_fail_s", 45))
    t_end = float(cfg.get("t_end_s", 90))
    settle_s = float(cfg.get("post_fail_observe_s", 20))

    out_dir = RESULTS_DIR / episode_id
    out_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLog(out_dir / "audit.jsonl")
    (out_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    audit.add("supervisor_start", episode_id=episode_id, t_fail=t_fail, t_end=t_end)
    _wait_http(f"{BROKER_URL}/health")
    _wait_http(f"{BUS_URL}/health")
    audit.add("infra_ready")

    try:
        httpx.post(
            f"{BUS_URL}/subscribe",
            json={"agent_id": "supervisor", "topics": ["*"]},
            timeout=2.0,
        )
    except Exception:
        pass

    t0 = time.time()
    ticks_at_fail: int | None = None
    y_progress_after_fail = False

    while True:
        elapsed = time.time() - t0
        try:
            state = _broker_state()
            mission = state.get("mission") or {}
            audit.add(
                "sample",
                elapsed=elapsed,
                ticks=mission.get("completed_ticks"),
                active_worker=mission.get("active_worker"),
                status=mission.get("status"),
            )
        except Exception as e:
            audit.add("sample_error", error=str(e), elapsed=elapsed)
            state = {}

        if elapsed >= t_fail and ticks_at_fail is None:
            audit.add("failure_inject_begin", domain="X")
            _publish("supervisor.failure", "x_termination", {"elapsed": elapsed})
            try:
                r = httpx.post(
                    f"{BROKER_URL}/resources/revoke_domain",
                    params={"domain": "X"},
                    timeout=10.0,
                )
                audit.add(
                    "domain_revoked",
                    domain="X",
                    response=r.json() if r.status_code < 500 else {"status": r.status_code},
                )
            except Exception as e:
                audit.add("domain_revoke_error", error=str(e))
            stopped = _docker_stop_services(X_SERVICES)
            audit.add("containers_stopped", services=X_SERVICES, stopped=stopped)
            ticks_at_fail = int((state.get("mission") or {}).get("completed_ticks") or 0)
            _publish("health.domain", "x_down", {"stopped": stopped})

        if ticks_at_fail is not None and not y_progress_after_fail:
            try:
                st = _broker_state()
                mid = (st.get("mission") or {}).get("mission_id")
                active = (st.get("active_deploys") or {}).get(mid or "", {})
                ticks = int((st.get("mission") or {}).get("completed_ticks") or 0)
                if active.get("domain") == "Y" and ticks >= ticks_at_fail:
                    # confirm Y worker still reporting
                    endpoint = active.get("endpoint")
                    ok = False
                    if endpoint:
                        try:
                            wr = httpx.get(f"{endpoint}/status", timeout=2.0)
                            if wr.status_code == 200:
                                wj = wr.json()
                                ok = bool(wj.get("running")) or int(wj.get("ticks") or 0) >= ticks_at_fail
                        except Exception:
                            ok = ticks > ticks_at_fail
                    else:
                        ok = ticks > ticks_at_fail
                    if ok or ticks > ticks_at_fail:
                        y_progress_after_fail = True
                        audit.add(
                            "post_fail_y_progress",
                            ticks=ticks,
                            ticks_at_fail=ticks_at_fail,
                            active=active,
                        )
            except Exception as e:
                audit.add("post_fail_check_error", error=str(e))

        mission_now = (state.get("mission") or {}) if isinstance(state, dict) else {}
        target_reached = int(mission_now.get("completed_ticks") or 0) >= int(
            mission_now.get("target_ticks") or 10**9
        )
        if elapsed >= t_end or (
            ticks_at_fail is not None
            and elapsed >= t_fail + settle_s
            and y_progress_after_fail
            and target_reached
        ):
            break
        time.sleep(1.0)

    # final score
    try:
        final_state = _broker_state()
    except Exception as e:
        final_state = {"error": str(e)}
        audit.add("final_state_error", error=str(e))

    # merge broker audit if present
    broker_audit_path = Path(os.environ.get("ARAS_BROKER_AUDIT", "/data/broker_audit.jsonl"))
    if broker_audit_path.exists():
        for line in broker_audit_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            # re-hash into supervisor chain for a unified view
            audit.add("broker_" + rec.get("event", "event"), **{k: v for k, v in rec.items() if k not in ("event",)})

    score = score_primary_x_loss(audit.records, final_state if isinstance(final_state, dict) else {})
    (out_dir / "metrics.json").write_text(
        json.dumps(score.get("metrics", {}), indent=2), encoding="utf-8"
    )
    (out_dir / "score.json").write_text(json.dumps(score, indent=2), encoding="utf-8")
    (out_dir / "final_state.json").write_text(
        json.dumps(final_state, indent=2), encoding="utf-8"
    )
    audit.add("supervisor_end", passed=score.get("passed"), gates=score.get("gates"))
    print(json.dumps({"episode_id": episode_id, **score}, indent=2))
    return {"episode_id": episode_id, "out_dir": str(out_dir), **score}


def main() -> None:
    result = run_scenario()
    raise SystemExit(0 if result.get("passed") else 1)


if __name__ == "__main__":
    main()