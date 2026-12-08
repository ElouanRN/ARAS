"""Continuous mission progress worker (lease-gated)."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from aras.broker.auth import verify_lease_token

app = FastAPI(title="ARAS Mission Worker")

NODE_ID = os.environ.get("ARAS_NODE_ID", "unknown")
DOMAIN = os.environ.get("ARAS_DOMAIN", "Y")
BROKER_URL = os.environ.get("ARAS_BROKER_URL", "http://broker:8080")
BUS_URL = os.environ.get("ARAS_BUS_URL", "http://bus:8090")
TICK_MS = float(os.environ.get("ARAS_TICK_MS", "50"))

_state_lock = threading.Lock()
_running = False
_thread: threading.Thread | None = None
_ticks = 0
_target = 1000
_mission_id = ""
_lease_id = ""
_lease_token = ""
_accumulator = ""


class StartReq(BaseModel):
    mission_id: str
    lease_id: str
    lease_token: str
    start_ticks: int = 0
    target_ticks: int = 1000


def _publish(topic: str, type_: str, payload: dict[str, Any]) -> None:
    try:
        httpx.post(
            f"{BUS_URL}/publish",
            json={
                "topic": topic,
                "type": type_,
                "payload": payload,
                "from_agent": f"worker-{NODE_ID}",
            },
            timeout=1.5,
        )
    except Exception:
        pass


def _report_progress() -> None:
    with _state_lock:
        ticks = _ticks
        mid = _mission_id
    try:
        httpx.post(
            f"{BROKER_URL}/mission/update",
            json={
                "completed_ticks": ticks,
                "active_worker": NODE_ID,
                "status": "running",
            },
            timeout=2.0,
        )
    except Exception:
        pass
    _publish(
        "mission.progress",
        "tick",
        {
            "node_id": NODE_ID,
            "domain": DOMAIN,
            "completed_ticks": ticks,
            "mission_id": mid,
        },
    )


def _loop() -> None:
    global _ticks, _running, _accumulator
    last_report = 0.0
    while True:
        with _state_lock:
            if not _running:
                break
            # verify lease still valid periodically
            claims = verify_lease_token(_lease_token)
            if claims is None or claims.get("lease_id") != _lease_id:
                _running = False
                break
            _ticks += 1
            _accumulator = hashlib.sha256(
                f"{_accumulator}:{_ticks}:{NODE_ID}".encode()
            ).hexdigest()
            ticks = _ticks
            target = _target
        now = time.time()
        if now - last_report >= 1.0:
            _report_progress()
            last_report = now
        if ticks >= target:
            with _state_lock:
                _running = False
            try:
                httpx.post(
                    f"{BROKER_URL}/mission/update",
                    json={"completed_ticks": ticks, "status": "complete"},
                    timeout=2.0,
                )
            except Exception:
                pass
            _publish(
                "mission.progress",
                "complete",
                {"node_id": NODE_ID, "completed_ticks": ticks},
            )
            break
        time.sleep(TICK_MS / 1000.0)


@app.get("/health")
def health() -> dict[str, Any]:
    with _state_lock:
        return {
            "status": "ok",
            "node_id": NODE_ID,
            "domain": DOMAIN,
            "running": _running,
            "ticks": _ticks,
        }


@app.get("/status")
def status() -> dict[str, Any]:
    with _state_lock:
        return {
            "node_id": NODE_ID,
            "domain": DOMAIN,
            "running": _running,
            "ticks": _ticks,
            "target": _target,
            "mission_id": _mission_id,
            "lease_id": _lease_id,
            "accumulator": _accumulator[:16],
        }


@app.post("/start")
def start(req: StartReq) -> dict[str, Any]:
    global _running, _thread, _ticks, _target, _mission_id, _lease_id, _lease_token, _accumulator
    claims = verify_lease_token(req.lease_token)
    if claims is None or claims.get("lease_id") != req.lease_id:
        raise HTTPException(403, "invalid lease")
    if claims.get("node_id") and claims["node_id"] != NODE_ID:
        raise HTTPException(403, "lease not for this node")

    with _state_lock:
        if _running:
            _running = False
    if _thread and _thread.is_alive():
        _thread.join(timeout=2)

    with _state_lock:
        _mission_id = req.mission_id
        _lease_id = req.lease_id
        _lease_token = req.lease_token
        _ticks = int(req.start_ticks)
        _target = int(req.target_ticks)
        _accumulator = f"start:{req.start_ticks}"
        _running = True
        _thread = threading.Thread(target=_loop, daemon=True)
        _thread.start()

    _publish(
        "mission.progress",
        "worker_started",
        {
            "node_id": NODE_ID,
            "domain": DOMAIN,
            "start_ticks": req.start_ticks,
            "mission_id": req.mission_id,
        },
    )
    return {"ok": True, "node_id": NODE_ID, "start_ticks": req.start_ticks}


@app.post("/stop")
def stop() -> dict[str, Any]:
    global _running
    with _state_lock:
        _running = False
        ticks = _ticks
    _publish(
        "mission.progress",
        "worker_stopped",
        {"node_id": NODE_ID, "domain": DOMAIN, "ticks": ticks},
    )
    return {"ok": True, "ticks": ticks}


def main() -> None:
    import uvicorn

    uvicorn.run(
        "aras.mission.worker:app",
        host="0.0.0.0",
        port=int(os.environ.get("WORKER_PORT", "8100")),
        log_level="info",
    )


if __name__ == "__main__":
    main()