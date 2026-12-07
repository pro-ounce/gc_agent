#!/usr/bin/env python3
"""
vllm_concurrency_sweep.py — measure how an inference server scales with concurrent
users, for the Ollama-vs-vLLM approval case.

Standalone: needs only httpx (no app imports), so it runs from any venv against any
endpoint. Hits a chat endpoint with a TOOL-GROUNDED prompt (system + one tool + a
query that should trigger a tool call), so the load mirrors the real agent rather
than a toy prompt. Streams each request to measure TTFT (time-to-first-token), then
ramps concurrency and reports latency + throughput per level.

Run the SAME sweep against both engines on the SAME GPU for an apples-to-apples read:

  # vLLM (OpenAI API):
  API=openai BASE=http://127.0.0.1:8000/v1 MODEL=<served-name> \
    PYTHONPATH=/apps/gc_agent ./bin/python eval/vllm_concurrency_sweep.py

  # Ollama (baseline):
  API=ollama BASE=http://127.0.0.1:11434 MODEL=mistral-nemo:12b \
    PYTHONPATH=/apps/gc_agent ./bin/python eval/vllm_concurrency_sweep.py

Env:
  API        openai | ollama              (default openai)
  BASE       endpoint base URL            (openai: include /v1)
  MODEL      served model name / tag      (required)
  LEVELS     concurrency levels           (default "1,2,4,8,16,32")
  REQS       requests per level           (default 24)
  MAXTOK     max_tokens / num_predict     (default 128)
  APIKEY     bearer token for openai      (default EMPTY; vLLM ignores the value)
  TIMEOUT    per-request seconds          (default 120)
"""
from __future__ import annotations

import asyncio
import json
import os
import statistics
import sys
import time

import httpx

API = os.getenv("API", "openai").strip().lower()
BASE = os.getenv("BASE", "http://127.0.0.1:8000/v1" if API == "openai" else "http://127.0.0.1:11434").rstrip("/")
MODEL = os.getenv("MODEL", "")
LEVELS = [int(x) for x in os.getenv("LEVELS", "1,2,4,8,16,32").split(",") if x.strip()]
REQS = int(os.getenv("REQS", "24"))
MAXTOK = int(os.getenv("MAXTOK", "128"))
APIKEY = os.getenv("APIKEY", "EMPTY")
TIMEOUT = float(os.getenv("TIMEOUT", "120"))

# A realistic, tool-grounded turn: a system prompt, one tool, and a query that should
# call it. Keeps the prompt long enough to exercise prefill like the real agent does.
SYSTEM = (
    "You are the GC Agent, a budget-operations assistant. Be concise. When a tool "
    "answers the question, call it rather than guessing. Never fabricate identifiers."
)
USER = "Look up the user account for jsmith and tell me which applications they can access."
TOOL = {
    "type": "function",
    "function": {
        "name": "getUserByUserName_get",
        "description": "Fetch a user account and their application access by username.",
        "parameters": {
            "type": "object",
            "properties": {"username": {"type": "string", "description": "the login/username"}},
            "required": ["username"],
        },
    },
}


def _payload() -> tuple[str, dict]:
    """(url, json) for the configured API, streaming, tool-grounded."""
    if API == "openai":
        return f"{BASE}/chat/completions", {
            "model": MODEL,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": USER}],
            "tools": [TOOL], "tool_choice": "auto",
            "temperature": 0.0, "max_tokens": MAXTOK, "stream": True,
        }
    if API == "ollama":
        return f"{BASE}/api/chat", {
            "model": MODEL,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": USER}],
            "tools": [TOOL],
            "options": {"temperature": 0.0, "num_predict": MAXTOK},
            "stream": True,
        }
    print(f"unknown API={API!r} (use openai|ollama)", file=sys.stderr)
    sys.exit(2)


def _first_token(api: str, line: str) -> bool:
    """True if this streamed line carries a first content/tool token (for TTFT)."""
    if api == "openai":
        if not line.startswith("data:"):
            return False
        d = line[5:].strip()
        if d in ("", "[DONE]"):
            return False
        try:
            ch = (json.loads(d).get("choices") or [{}])[0].get("delta", {})
        except json.JSONDecodeError:
            return False
        return bool(ch.get("content") or ch.get("tool_calls"))
    # ollama: each line is a JSON object with a message
    try:
        msg = json.loads(line).get("message", {})
    except json.JSONDecodeError:
        return False
    return bool(msg.get("content") or msg.get("tool_calls"))


async def one_request(client: httpx.AsyncClient) -> dict:
    url, body = _payload()
    t0 = time.perf_counter()
    ttft = None
    toks = 0
    try:
        async with client.stream("POST", url, json=body, timeout=TIMEOUT) as resp:
            resp.raise_for_status()
            async for line in resp.aiter_lines():
                if not line:
                    continue
                if _first_token(API, line):
                    if ttft is None:
                        ttft = time.perf_counter() - t0
                    toks += 1
        total = time.perf_counter() - t0
        return {"ok": True, "ttft": ttft or total, "total": total, "toks": max(toks, 1)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "err": str(exc)[:120], "total": time.perf_counter() - t0}


async def run_level(conc: int) -> dict:
    """Fire REQS requests, at most `conc` in flight, measure wall clock + per-req stats."""
    sem = asyncio.Semaphore(conc)
    results: list[dict] = []

    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {APIKEY}"}) as client:
        async def worker() -> None:
            async with sem:
                results.append(await one_request(client))

        wall0 = time.perf_counter()
        await asyncio.gather(*(worker() for _ in range(REQS)))
        wall = time.perf_counter() - wall0

    ok = [r for r in results if r.get("ok")]
    fail = [r for r in results if not r.get("ok")]
    ttfts = sorted(r["ttft"] for r in ok)
    gen_tps = [r["toks"] / r["total"] for r in ok if r["total"] > 0]
    out_toks = sum(r["toks"] for r in ok)

    def pct(xs: list[float], p: float) -> float:
        if not xs:
            return float("nan")
        k = min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))
        return sorted(xs)[k]

    return {
        "conc": conc, "ok": len(ok), "fail": len(fail),
        "ttft_p50": pct(ttfts, 50), "ttft_p95": pct(ttfts, 95),
        "gen_tps_med": statistics.median(gen_tps) if gen_tps else float("nan"),
        "agg_tps": out_toks / wall if wall > 0 else float("nan"),
        "req_s": len(ok) / wall if wall > 0 else float("nan"),
        "wall": wall,
        "sample_err": fail[0]["err"] if fail else "",
    }


async def main() -> None:
    if not MODEL:
        print("set MODEL=<served model name>", file=sys.stderr)
        sys.exit(2)
    print(f"# sweep  api={API}  base={BASE}  model={MODEL}  reqs/level={REQS}  max_tokens={MAXTOK}")
    print(f"{'conc':>4} {'ok':>4} {'fail':>4} {'TTFT p50':>9} {'TTFT p95':>9} "
          f"{'gen tok/s':>9} {'agg tok/s':>9} {'req/s':>7}  notes")
    for lvl in LEVELS:
        r = await run_level(lvl)
        print(f"{r['conc']:>4} {r['ok']:>4} {r['fail']:>4} "
              f"{r['ttft_p50']:>8.2f}s {r['ttft_p95']:>8.2f}s "
              f"{r['gen_tps_med']:>9.1f} {r['agg_tps']:>9.1f} {r['req_s']:>7.2f}"
              f"  {r['sample_err']}")
    print("\n# The knee = where TTFT p95 climbs sharply or agg tok/s stops rising. That's\n"
          "# this engine's per-instance ceiling for your model. Compare openai vs ollama rows.")


if __name__ == "__main__":
    asyncio.run(main())
