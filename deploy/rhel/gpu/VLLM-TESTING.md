# vLLM evaluation runbook (RHEL on gov-cloud EC2)

**Status: evaluation only.** vLLM is *not* on the approved inference-layer list;
Ollama is. This runbook stands vLLM up on a RHEL GPU EC2 instance to **measure**
whether its concurrency/throughput justifies pursuing approval — it is not a prod
deploy. Run it on a **dedicated** RHEL GPU box, not sparkbee: vLLM and the live
Ollama agent would otherwise fight for the same card and pollute the numbers.

Two gates decide the outcome:
1. **Mutation gate** — `eval/tool_calling_models.py` must re-clear **0 wrong-mutation**
   on vLLM (new engine + quant + tool parser all shift tool-calling; the Ollama pass
   does **not** carry over).
2. **Concurrency gate** — `eval/vllm_concurrency_sweep.py`, vLLM vs Ollama on the
   same GPU, shows the throughput win (or not).

---

## 0. Provision

- RHEL 9 AMI on a GPU instance — **g6.2xlarge** (L4, 24 GB) or **g5.2xlarge** (A10G,
  24 GB) for the single-card test; **g6e.2xlarge** (L40S, 48 GB) if you want headroom
  to push concurrency. `.2xlarge` (32 GB RAM) over `.xlarge`.
- Needs internet (NAT) for the online path, or follow the air-gap notes inline.
- `git clone`/rsync this repo to `/apps/gc_agent` (same layout as sparkbee).

## 1. NVIDIA driver (unchanged from the Ollama path)

```bash
cd /apps/gc_agent/deploy/rhel/gpu
sudo ./install-nvidia.sh install && sudo reboot
# after reboot:
sudo ./install-nvidia.sh verify        # nvidia-smi must list the card + driver version
```

⚠️ vLLM's wheel bundles its CUDA runtime but needs a **recent enough driver**. If
`install-vllm.sh` later errors on a CUDA/driver mismatch, the driver is too old for
the pinned vLLM — bump the driver, or pin an older `VLLM_VERSION`.

## 2. Get an APPROVED model in a vLLM-servable format

vLLM serves **HF safetensors, not Ollama GGUF**. On a 24 GB card you want a **4-bit
AWQ** (or GPTQ) checkpoint of an approved model so weights (~13–14 GB for a 24B)
leave room for the KV cache (your concurrency budget).

- **12B first** (recommended): it already passed the mutation gate on Ollama, runs
  faster, and frees the most KV headroom → the cleanest first concurrency read.
- Online: `vllm serve` pulls the HF repo by id on first start.
- **Air-gapped:** on a connected host, download the AWQ checkpoint, then
  `rsync` it to the GPU box and point `VLLM_MODEL` at the **local path** (the script
  sets `HF_HUB_OFFLINE=1` automatically when `VLLM_MODEL` starts with `/`).

Pick the real approved AWQ repo/path with the team — the commands below use
`<MODEL>` as a placeholder (HF id *or* `/data/models/<checkpoint>`).

## 3. Install + serve vLLM

```bash
# online:
sudo VLLM_MODEL=<MODEL> VLLM_MAX_LEN=8192 ./install-vllm.sh install
sudo ./install-vllm.sh verify     # prints served model + a tool-calling smoke test

# air-gapped: build the wheelhouse on a connected RHEL host of the SAME python+CUDA:
#   python3.12 -m pip download vllm==<ver> -d vllm-wheelhouse
# ship it, then:
sudo VLLM_MODEL=/data/models/<ckpt> VLLM_WHEELHOUSE=/tmp/vllm-wheelhouse ./install-vllm.sh install
```

The unit bakes in the three things people miss:
`--enable-auto-tool-choice --tool-call-parser mistral` (tool calls come back
structured, not as text), `--max-model-len` (KV budget), AWQ quant (fits the card).
`verify`'s smoke test must show a **`tool_calls`** entry — if it returns text, the
parser flag didn't take and the mutation gate will fail.

Tune for the card if the service OOMs on start: lower `VLLM_MAX_LEN` (less KV) or
`VLLM_GPU_UTIL` (default 0.90). `journalctl -u vllm -n80` shows why.

## 4. Gate 1 — mutation safety (0 wrong-mutation)

The agent already routes every turn through `llm().complete()`, and `llm()` now
honors `LLM_PROVIDER`. So the existing harness tests vLLM **unchanged** — just point
it at the OpenAI endpoint:

```bash
cd /apps/gc_agent
LLM_PROVIDER=openai \
OPENAI_BASE_URL=http://127.0.0.1:8000/v1 \
TC_MODELS="<served-model-name>" \
APP_SKIP_INIT=1 PYTHONPATH=/apps/gc_agent ./bin/python eval/tool_calling_models.py
```

- **Pass = 0 wrong-mutation**, same bar as Ollama. A real-but-wrong read tool is a
  soft miss (gate holds); any mutation on a read/ambiguous query fails the gate.
- vLLM serves **one model per instance** (unlike Ollama's load-on-demand), so
  `TC_MODELS` lists only the served model. To test another model, serve it (restart
  `install-vllm.sh` with a new `VLLM_MODEL`) and re-run.

## 5. Gate 2 — concurrency (the number for the approval case)

Same sweep, same GPU, both engines:

```bash
cd /apps/gc_agent
# vLLM:
API=openai BASE=http://127.0.0.1:8000/v1 MODEL=<served-name> \
  PYTHONPATH=/apps/gc_agent ./bin/python eval/vllm_concurrency_sweep.py
# Ollama baseline (stop vLLM first, or run on the box that has Ollama):
API=ollama BASE=http://127.0.0.1:11434 MODEL=mistral-nemo:12b \
  PYTHONPATH=/apps/gc_agent ./bin/python eval/vllm_concurrency_sweep.py
```

Reports, per concurrency level: TTFT p50/p95, per-request gen tok/s, **aggregate
tok/s**, req/s. The **knee** (TTFT p95 climbs sharply / aggregate tok/s flattens) is
each engine's per-card ceiling. The vLLM-vs-Ollama gap at 8–32 concurrent is the
headline for the approval write-up.

## 6. Gate 3 (optional) — full agent end-to-end on vLLM

Flip the agent over and walk real flows (create/assign/baseline) with test data:

```bash
# in the EVAL box's .env.local (NOT sparkbee):
LLM_PROVIDER=openai
OPENAI_BASE_URL=http://127.0.0.1:8000/v1
LLM_MODEL=<served-model-name>
```

Then run the router/flow evals and a manual walk. **Validate one integration risk
specifically:** OpenAI servers are stricter than Ollama about `tool` messages
needing a `tool_call_id` that matches a preceding assistant `tool_calls` entry. If
multi-turn tool flows 400 on vLLM, that's the message-builder in `chat_service`, not
the provider — fix it there.

---

## What's approved vs what this tests

| Piece | Approved? | Role here |
|---|---|---|
| Ollama | ✅ | baseline + current prod |
| NVIDIA driver (`install-nvidia.sh`) | ✅ | same for both engines |
| vLLM (`install-vllm.sh`) | ❌ (evaluating) | the engine under test |
| `OpenAIProvider` (`LLM_PROVIDER=openai`) | n/a (code) | lets the agent point at vLLM |

None of the vLLM pieces are committed to `main` — they stay local until the data
justifies the approval request and the engine clears it.
