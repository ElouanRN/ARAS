"""Binary-search max Ollama num_ctx that fits on the local GPU for a model."""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


def chat(model: str, num_ctx: int, timeout: float = 300.0) -> tuple[bool, str]:
    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "keep_alive": "30s",
        "options": {
            "num_ctx": num_ctx,
            "num_predict": 8,
            "temperature": 0,
        },
        "messages": [
            {
                "role": "user",
                "content": "Reply with exactly: ok",
            }
        ],
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:11434/api/chat",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        content = ((body.get("message") or {}).get("content") or "").strip()
        return True, content[:80]
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", errors="replace")[:300]
        return False, f"HTTP {e.code}: {err}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--model", default="granite4.2:8b")
    p.add_argument("--low", type=int, default=2048)
    p.add_argument("--high", type=int, default=131072)
    p.add_argument(
        "--candidates",
        default="4096,6144,8192,12288,16384,20480,24576,32768",
        help="Comma list to test ascending; binary search among successes",
    )
    args = p.parse_args()
    candidates = sorted({int(x) for x in args.candidates.split(",") if x.strip()})
    candidates = [c for c in candidates if args.low <= c <= args.high]
    print(f"model={args.model} candidates={candidates}", flush=True)

    best = 0
    results: list[tuple[int, bool, str]] = []
    for ctx in candidates:
        print(f"probe num_ctx={ctx} ...", flush=True)
        t0 = time.time()
        ok, detail = chat(args.model, ctx)
        dt = round(time.time() - t0, 1)
        results.append((ctx, ok, detail))
        print(f"  -> ok={ok} {dt}s {detail}", flush=True)
        if ok:
            best = ctx
        else:
            # further larger sizes likely fail too once VRAM exhausted
            break

    print(json.dumps({"best_num_ctx": best, "results": results}, indent=2))
    return 0 if best else 1


if __name__ == "__main__":
    sys.exit(main())
