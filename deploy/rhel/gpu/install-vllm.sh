#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# install-vllm.sh — install vLLM as a systemd service serving the agent's model
# over an OpenAI-compatible API, for EVALUATION on RHEL (gov cloud EC2).
#
# ⚠️ vLLM is NOT (yet) on the approved inference-layer list. This script exists
#    to TEST vLLM's concurrency/throughput against the approved Ollama baseline
#    so there's measured data for the approval case. It is not a prod deploy.
#
# Why a separate script / venv from the app: vLLM drags in a large, CUDA-pinned
# torch stack that must not co-mingle with the agent's venv. It gets its own
# venv (/opt/vllm) and its own systemd unit, exactly like Ollama does.
#
# Model format: vLLM serves HF safetensors, NOT Ollama GGUF. Point VLLM_MODEL at
# an AWQ/GPTQ 4-bit checkpoint of an APPROVED model (so it fits a 24 GB card and
# leaves KV headroom for concurrency). GGUF tags from `ollama pull` will NOT work.
#
# Tool calling: --enable-auto-tool-choice --tool-call-parser mistral is REQUIRED,
# or tool calls arrive as plain text and the 0-wrong-mutation eval gate collapses.
#
# Usage (run as root on the GPU host):
#   sudo ./install-vllm.sh install                 # online: pip-installs vLLM, serves VLLM_MODEL
#   sudo VLLM_WHEELHOUSE=/path ./install-vllm.sh install   # air-gapped: offline wheels
#   sudo ./install-vllm.sh verify
#
# Env overrides:
#   VLLM_VERSION       pinned vLLM version (default below — keep it pinned)
#   VLLM_VENV          venv dir (default /opt/vllm)
#   VLLM_WHEELHOUSE    dir of pre-downloaded wheels → offline install (--no-index)
#   VLLM_MODEL         HF repo id OR local path to an AWQ/GPTQ checkpoint
#   VLLM_SERVED_NAME   name clients request (default: basename of VLLM_MODEL)
#   VLLM_QUANT         quantization (default awq; gptq_marlin, etc.)
#   VLLM_BIND          host:port (default 127.0.0.1:8000; 0.0.0.0 only cross-host + firewall)
#   VLLM_MAX_LEN       --max-model-len (default 8192; lower = more KV = more concurrency)
#   VLLM_GPU_UTIL      --gpu-memory-utilization (default 0.90)
#   VLLM_PARSER        --tool-call-parser (default mistral)
#   HF_HUB_OFFLINE=1   set in the unit when VLLM_MODEL is a local path (air-gap)
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

CMD="${1:-}"
VLLM_VERSION="${VLLM_VERSION:-0.6.3.post1}"
VLLM_VENV="${VLLM_VENV:-/opt/vllm}"
VLLM_WHEELHOUSE="${VLLM_WHEELHOUSE:-}"
VLLM_MODEL="${VLLM_MODEL:-}"
VLLM_QUANT="${VLLM_QUANT:-awq}"
VLLM_BIND="${VLLM_BIND:-127.0.0.1:8000}"
VLLM_MAX_LEN="${VLLM_MAX_LEN:-8192}"
VLLM_GPU_UTIL="${VLLM_GPU_UTIL:-0.90}"
VLLM_PARSER="${VLLM_PARSER:-mistral}"

UNIT=/etc/systemd/system/vllm.service
LOCAL_PORT="${VLLM_BIND##*:}"
BIND_HOST="${VLLM_BIND%%:*}"
VLLM_SERVED_NAME="${VLLM_SERVED_NAME:-$(basename "${VLLM_MODEL%/}")}"

die() { echo "ERROR: $*" >&2; exit 1; }
need_root() { [ "$(id -u)" = 0 ] || die "run as root (sudo)"; }

pick_python() {
  # vLLM wants a modern CPython; prefer 3.12, like build-venv.sh.
  for p in python3.12 python3.11 python3; do
    if command -v "$p" >/dev/null 2>&1; then echo "$p"; return 0; fi
  done
  die "no python3 found (need 3.11+/3.12)"
}

do_install() {
  need_root
  [ "$(uname -m)" = x86_64 ] || die "vLLM wheels are x86_64; host is $(uname -m)"
  [ -n "$VLLM_MODEL" ] || die "set VLLM_MODEL to an AWQ/GPTQ checkpoint (HF id or local path)"
  command -v nvidia-smi >/dev/null 2>&1 \
    || die "no nvidia-smi — install the driver first (install-nvidia.sh); vLLM needs the GPU"

  echo "==> 1. service user + venv at $VLLM_VENV"
  id -u vllm >/dev/null 2>&1 || useradd -r -s /sbin/nologin -U -d "$VLLM_VENV" vllm
  local PY; PY="$(pick_python)"
  "$PY" -m venv "$VLLM_VENV"
  "$VLLM_VENV/bin/pip" install --upgrade pip wheel >/dev/null

  echo "==> 2. install vLLM $VLLM_VERSION"
  if [ -n "$VLLM_WHEELHOUSE" ]; then
    echo "    offline: wheels from $VLLM_WHEELHOUSE"
    test -d "$VLLM_WHEELHOUSE" || die "VLLM_WHEELHOUSE not a dir: $VLLM_WHEELHOUSE"
    "$VLLM_VENV/bin/pip" install --no-index --find-links "$VLLM_WHEELHOUSE" "vllm==$VLLM_VERSION" \
      || die "offline install failed — build the wheelhouse on a connected RHEL host of the SAME python+CUDA"
  else
    echo "    online: pip (several GB of torch/CUDA libs)"
    "$VLLM_VENV/bin/pip" install "vllm==$VLLM_VERSION" \
      || die "pip install vllm failed — check the wheel matches the NVIDIA driver version"
  fi
  chown -R vllm:vllm "$VLLM_VENV"

  echo "==> 3. systemd unit (serve $VLLM_SERVED_NAME on $VLLM_BIND)"
  # HF_HUB_OFFLINE only when the model is a local path (air-gap); a bare HF id needs the hub.
  local offline_env=""
  case "$VLLM_MODEL" in
    /*) offline_env='Environment="HF_HUB_OFFLINE=1"' ;;
  esac
  cat >"$UNIT" <<EOF
[Unit]
Description=vLLM OpenAI-compatible server (EVALUATION — unapproved engine)
After=network-online.target
Wants=network-online.target

[Service]
User=vllm
Group=vllm
Restart=always
RestartSec=5
$offline_env
Environment="PATH=$VLLM_VENV/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=$VLLM_VENV/bin/vllm serve "$VLLM_MODEL" \\
  --served-model-name "$VLLM_SERVED_NAME" \\
  --host $BIND_HOST --port $LOCAL_PORT \\
  --quantization $VLLM_QUANT \\
  --max-model-len $VLLM_MAX_LEN \\
  --gpu-memory-utilization $VLLM_GPU_UTIL \\
  --enable-auto-tool-choice --tool-call-parser $VLLM_PARSER

[Install]
WantedBy=multi-user.target
EOF

  echo "==> 4. start (first boot loads weights — can take a few minutes)"
  systemctl daemon-reload
  systemctl enable --now vllm

  echo "==> 5. wait for the API on 127.0.0.1:${LOCAL_PORT} (up to 5 min for weight load)"
  local i ok=0
  for i in $(seq 1 150); do
    if curl -fs "http://127.0.0.1:${LOCAL_PORT}/v1/models" >/dev/null 2>&1; then ok=1; break; fi
    sleep 2
  done
  [ "$ok" = 1 ] || die "server did not come up — journalctl -u vllm -n80 (OOM? lower VLLM_MAX_LEN / VLLM_GPU_UTIL)"
  echo "==> done. Verify:  sudo $0 verify"
}

do_verify() {
  systemctl is-active --quiet vllm || die "vllm.service not active — journalctl -u vllm"
  echo "==> service: active"
  echo "==> served models:"
  curl -fs "http://127.0.0.1:${LOCAL_PORT}/v1/models" || echo "  (no /v1/models response)"
  echo
  echo "==> tool-calling smoke test (expects a tool_calls entry, not text):"
  curl -fs "http://127.0.0.1:${LOCAL_PORT}/v1/chat/completions" \
    -H 'Content-Type: application/json' \
    -d "{\"model\":\"${VLLM_SERVED_NAME}\",\"messages\":[{\"role\":\"user\",\"content\":\"What is the weather in Paris?\"}],\"tools\":[{\"type\":\"function\",\"function\":{\"name\":\"get_weather\",\"description\":\"Get weather\",\"parameters\":{\"type\":\"object\",\"properties\":{\"city\":{\"type\":\"string\"}},\"required\":[\"city\"]}}}],\"tool_choice\":\"auto\"}" \
    | head -c 1200 || true
  echo
  echo "==> GPU use: nvidia-smi should show the vllm process holding VRAM"
  nvidia-smi --query-compute-apps=pid,process_name,used_memory --format=csv 2>/dev/null | grep -i vllm || \
    echo "    (no vllm process in nvidia-smi — it may be on CPU; check journalctl -u vllm)"
}

case "$CMD" in
  install) do_install ;;
  verify)  do_verify  ;;
  *) echo "usage: $0 {install|verify}   (env: VLLM_MODEL [required] VLLM_WHEELHOUSE VLLM_BIND VLLM_MAX_LEN VLLM_QUANT …)" >&2; exit 2 ;;
esac
