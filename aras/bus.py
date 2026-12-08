"""Thin HTTP/JSON event bus with long-poll inboxes."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import defaultdict, deque
from typing import Any

from fastapi import FastAPI, Query
from pydantic import BaseModel, Field

app = FastAPI(title="ARAS Event Bus")

_lock = asyncio.Lock()
_inboxes: dict[str, deque[dict[str, Any]]] = defaultdict(lambda: deque(maxlen=500))
_subscribers: dict[str, set[str]] = defaultdict(set)  # topic -> agent ids
_history: deque[dict[str, Any]] = deque(maxlen=2000)
_waiters: dict[str, list[asyncio.Future]] = defaultdict(list)


class PublishRequest(BaseModel):
    topic: str
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    from_agent: str = "system"


class Event(BaseModel):
    event_id: str
    topic: str
    type: str
    payload: dict[str, Any]
    from_agent: str
    ts: float


def _wake(agent_id: str) -> None:
    futures = _waiters.pop(agent_id, [])
    for fut in futures:
        if not fut.done():
            fut.set_result(True)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


class SubscribeRequest(BaseModel):
    agent_id: str
    topics: list[str]


@app.post("/subscribe")
async def subscribe(req: SubscribeRequest) -> dict[str, Any]:
    async with _lock:
        for topic in req.topics:
            _subscribers[topic].add(req.agent_id)
    return {"agent_id": req.agent_id, "topics": req.topics}


@app.post("/publish")
async def publish(req: PublishRequest) -> dict[str, Any]:
    event = {
        "event_id": str(uuid.uuid4()),
        "topic": req.topic,
        "type": req.type,
        "payload": req.payload,
        "from_agent": req.from_agent,
        "ts": time.time(),
    }
    async with _lock:
        _history.append(event)
        targets: set[str] = set()
        for pattern, agents in _subscribers.items():
            if pattern == "*" or pattern == req.topic:
                targets |= set(agents)
            elif pattern.endswith(".*") and req.topic.startswith(pattern[:-1]):
                targets |= set(agents)
            elif pattern.endswith("*") and req.topic.startswith(pattern[:-1]):
                targets |= set(agents)
        for agent_id in targets:
            if agent_id == req.from_agent:
                continue
            _inboxes[agent_id].append(event)
            _wake(agent_id)
    return {"ok": True, "event_id": event["event_id"]}


@app.get("/poll")
async def poll(
    agent_id: str = Query(...),
    timeout: float = Query(2.0, ge=0.0, le=30.0),
    max_events: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    async with _lock:
        if _inboxes[agent_id]:
            out = []
            while _inboxes[agent_id] and len(out) < max_events:
                out.append(_inboxes[agent_id].popleft())
            return {"events": out}

    fut: asyncio.Future = asyncio.get_event_loop().create_future()
    async with _lock:
        _waiters[agent_id].append(fut)
    try:
        await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        pass
    finally:
        async with _lock:
            lst = _waiters.get(agent_id, [])
            if fut in lst:
                lst.remove(fut)

    async with _lock:
        out = []
        while _inboxes[agent_id] and len(out) < max_events:
            out.append(_inboxes[agent_id].popleft())
    return {"events": out}


@app.get("/history")
async def history(limit: int = 100) -> dict[str, Any]:
    async with _lock:
        items = list(_history)[-limit:]
    return {"events": items}


def main() -> None:
    import uvicorn

    uvicorn.run(
        "aras.bus:app",
        host="0.0.0.0",
        port=int(__import__("os").environ.get("BUS_PORT", "8090")),
        log_level="info",
    )


if __name__ == "__main__":
    main()