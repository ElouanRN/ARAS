"""Ollama chat client over Unix domain socket (SIEVE-style)."""

from __future__ import annotations

import json
import os
import re
import time
from typing import Any

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore

_JSON_TOOL_RE = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```|(\{[^{}]*\"name\"[^{}]*\})",
    re.DOTALL,
)


def ollama_chat(
    messages: list[dict[str, Any]],
    *,
    model: str | None = None,
    sock: str | None = None,
    tools: list[dict[str, Any]] | None = None,
    temperature: float = 0.2,
    timeout: float = 180.0,
    retries: int = 3,
) -> dict[str, Any]:
    if httpx is None:
        raise RuntimeError("httpx required for Ollama client")
    model = model or os.environ.get("ARAS_MODEL", "granite4.2:8b")
    sock = sock or os.environ.get("ARAS_OLLAMA_SOCK", "/run/aras/ollama.sock")
    options: dict[str, Any] = {
        "temperature": temperature,
        "num_predict": int(os.environ.get("ARAS_NUM_PREDICT", "1024")),
        # Probe (3070 8GB, flash-attn + KV q4_0): 32k ~87% GPU; 128k works but ~50% CPU offload
        "num_ctx": int(os.environ.get("ARAS_NUM_CTX", "32768")),
    }
    seed_raw = os.environ.get("ARAS_SEED")
    if seed_raw is not None and str(seed_raw).strip() != "":
        try:
            options["seed"] = int(seed_raw)
        except ValueError:
            pass
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "options": options,
        # Granite/Qwen thinking; override with ARAS_THINK=false to disable
        "think": os.environ.get("ARAS_THINK", "true").lower() in ("1", "true", "yes"),
    }
    if tools:
        payload["tools"] = tools

    last_err: Exception | None = None
    for attempt in range(retries):
        try:
            transport = httpx.HTTPTransport(uds=sock)
            with httpx.Client(transport=transport, base_url="http://127.0.0.1") as client:
                r = client.post("/api/chat", json=payload, timeout=timeout)
                r.raise_for_status()
                return r.json()
        except Exception as e:
            last_err = e
            time.sleep(1.5 * (attempt + 1))
    assert last_err is not None
    raise last_err


def extract_tool_calls(resp: dict[str, Any]) -> list[dict[str, Any]]:
    msg = resp.get("message") or {}
    calls = msg.get("tool_calls") or []
    if calls:
        out = []
        for c in calls:
            fn = c.get("function") or {}
            args = fn.get("arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            out.append({"name": fn.get("name"), "arguments": args})
        return out
    content = msg.get("content") or ""
    found = []
    for m in _JSON_TOOL_RE.finditer(content):
        blob = m.group(1) or m.group(2)
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if "name" in data and "arguments" in data:
            found.append({"name": data["name"], "arguments": data["arguments"]})
        elif "tool" in data:
            found.append(
                {
                    "name": data["tool"],
                    "arguments": data.get("args") or data.get("arguments") or {},
                }
            )
    return found