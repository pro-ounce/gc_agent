"""
services/runtime_config.py
──────────────────────────
Runtime-tunable agent parameters, editable from the /admin UI WITHOUT a restart.

Mirrors the RAG app's admin_config pattern: overrides persist in the store (OpenSearch,
via the same redis_* helpers the rest of the agent uses), a short-TTL in-memory cache makes
a change propagate to every worker within a few seconds, and each param falls back to its
.env/cfg default when unset. Hot-path code calls runtime_config.get_*(KEY) instead of
reading cfg/flags directly, so a saved change takes effect on the next turn.
"""
from __future__ import annotations

import time
from typing import Any

from ..commons.config import cfg
from ..commons.flags import flags
from ..commons.logger import get_logger
from ..connections import redis_get_json, redis_set_json

log = get_logger(__name__)

_STORE_KEY = "admin:runtime_config"
_CACHE_TTL = 15.0  # seconds — how fast a saved change reaches every worker


def _spec(key: str, label: str, group: str, type_: str, default: Any, desc: str, **extra) -> dict:
    return {"key": key, "label": label, "group": group, "type": type_,
            "default": default, "description": desc, **extra}


# ── Model dropdown options ──────────────────────────────────────────────────────
# A few curated fallbacks, PLUS whatever is actually pulled in the Ollama runtime (incl. models
# added manually with `ollama pull`). The live list is refreshed from /api/tags by the admin
# config endpoint (set_installed_models); without it we'd only ever show the curated names and a
# manually-pulled model would be invisible AND unsaveable (set_many rejects out-of-options selects).
_MODEL_OPTIONS_BASE = ["qwen2.5:32b", "qwen2.5:14b", "qwen2.5:7b", "llama3.1:latest"]
_installed_models: list[str] = []


def _is_chat_model(name: str) -> bool:
    """Exclude embedding models from the chat Model dropdown — they're pulled into the same Ollama
    runtime (e.g. nomic-embed-text for retrieval) but can't serve chat/tool-calling, so selecting
    one would break the agent."""
    return "embed" not in str(name).lower()


def set_installed_models(models: list[str]) -> None:
    """Cache the live Ollama model list (from llm_service.installed_models) so the admin Model
    dropdown shows — and accepts — every pulled CHAT model, not just the curated defaults.
    Embedding models are filtered out (they share the runtime but can't serve chat)."""
    global _installed_models
    _installed_models = [str(m) for m in (models or []) if m and _is_chat_model(m)]


def _model_options() -> list[str]:
    """Union of live Ollama models + curated defaults + the current/default model, installed-first,
    de-duped. Never empty (falls back to the curated list) so the dropdown always renders, and the
    currently-selected model is always present even if the runtime is momentarily unreachable."""
    ordered: list[str] = []
    for m in [*_installed_models, *_MODEL_OPTIONS_BASE, cfg.LLM_MODEL]:
        if m and m not in ordered:
            ordered.append(str(m))
    return ordered


def _param_specs() -> list[dict]:
    """The tunable surface. Defaults are the current .env/cfg values (the fallback when a
    param has no override). type: int | float | bool | string | select."""
    specs = [
        # ── Model ──
        _spec("LLM_MODEL", "Model", "Model", "select", cfg.LLM_MODEL,
              "Ollama model for chat + tool-calling. Larger = better tool-calls, slower. "
              "Options are the models pulled in the Ollama runtime (incl. manual pulls).",
              options=_model_options()),
        _spec("LLM_TEMPERATURE", "Temperature", "Model", "float", cfg.LLM_TEMPERATURE,
              "Sampling temperature. 0 = deterministic; higher = more varied.", min=0.0, max=2.0, step=0.1),
        _spec("LLM_MAX_TOKENS", "Max output tokens", "Model", "int", cfg.LLM_MAX_TOKENS,
              "Cap on generated tokens per call. Lower = shorter answers, faster.", min=64, max=8192),
        _spec("LLM_NUM_CTX", "Context window", "Model", "int", cfg.LLM_NUM_CTX,
              "Ollama context size (prompt + output tokens).", min=2048, max=65536),
        _spec("LLM_KEEP_ALIVE", "Keep model warm", "Model", "string", cfg.LLM_KEEP_ALIVE,
              "How long Ollama keeps the model loaded after a call. '-1' = never unload "
              "(no cold start on the first chat); or e.g. '30m'."),
        # ── Retrieval ──
        _spec("TOOL_RAG_ENABLED", "Tool-RAG", "Tool retrieval", "bool", flags.tool_rag_enabled,
              "Retrieve only the top-K relevant tools per query (vs sending all)."),
        _spec("TOOL_RAG_TOP_K", "Tools per query (top-K)", "Tool retrieval", "int", cfg.TOOL_RAG_TOP_K,
              "How many tools RAG hands the model. Fewer = smaller prompt, faster, cleaner tool-calls.",
              min=3, max=60),
        # ── Agent loop ──
        _spec("LLM_MAX_ITERATIONS", "Max tool iterations", "Reasoning loop", "int", cfg.LLM_MAX_ITERATIONS,
              "Max LLM↔tool rounds before the agent must answer.", min=1, max=15),
        _spec("MAX_HISTORY_CHARS", "History budget (chars)", "Reasoning loop", "int", cfg.MAX_HISTORY_CHARS,
              "Conversation history sent to the model (~4 chars/token). 0 = unlimited.", min=0, max=80000),
        # ── Toggles ──
        _spec("CHATBOT_READ_ONLY", "Read-only chatbot", "Feature flags", "bool", flags.chatbot_read_only,
              "Never offer mutating tools (create/update/delete/activate) to the model."),
        _spec("TOOL_RISK_CONFIRMATION", "Risk confirmation", "Feature flags", "bool", flags.tool_risk_confirmation,
              "Pause for user confirmation before HIGH/CRITICAL tools run."),
        _spec("AGENT_STRICT_GROUNDING", "Strict grounding", "Feature flags", "bool", flags.strict_grounding,
              "Report only facts the tools returned — no interpretation or embellishment."),
        _spec("AGENT_ECOSYSTEM_GROUNDING", "Ecosystem grounding", "Feature flags", "bool", flags.ecosystem_grounding,
              "Inject the app/role/workflow catalogue + current application into the prompt."),
        _spec("AGENT_INTENT_CLASSIFIER", "Model intent classifier", "Feature flags", "bool", flags.intent_classifier,
              "Model picks the intent route (generalises); deterministic resolver fills slots + vetoes. Off = regex router."),
        _spec("AGENT_TOOL_APP_SCOPING", "App-scoped tools", "Feature flags", "bool", flags.tool_app_scoping,
              "Offer the model only the current app's module tools + administration/reporting. Fail-open; off = all tools."),
        _spec("LOG_USER_PROMPTS", "Log user prompts", "Feature flags", "bool", flags.log_user_prompts,
              "Log each question + the tools RAG retrieved (chat_prompt line)."),
        # ── Security (C9 capability scoping + F1 identity) ──
        _spec("AGENT_ROLE_SCOPE_MODE", "Capability scoping (C9)", "Security controls", "select", "shadow",
              "How C9 scopes offered tools to the caller's role. shadow = log what it WOULD withhold "
              "(no enforcement); strict = actually withhold (writes gated by role; never empties the "
              "set); off = disabled. Decides on the caller's real MW roles (F1), not the widget claim.",
              options=["shadow", "strict", "off"]),
        _spec("AGENT_IDENTITY_SHADOW", "Identity mismatch log (F1)", "Security controls", "select", "shadow",
              "Log when the widget's self-asserted app/role is NOT in the caller's real MW access. "
              "shadow = log + count; off = disabled.", options=["shadow", "off"]),
        _spec("AGENT_EXEC_AUTHZ_MODE", "Execute-time authz (C3)", "Security controls", "select", "shadow",
              "Fail-closed capability check at tool EXECUTION (writes only; the execute-time twin of "
              "C9). shadow = log what it WOULD block; strict = block + audit a write the caller's role "
              "can't perform; off = disabled.", options=["shadow", "strict", "off"]),
        _spec("AGENT_RISK_ENGINE", "Risk engine (C7)", "Security controls", "bool", True,
              "Aggregate the agent's security signals (integrity/capability denials, identity "
              "mismatch) into a live per-caller risk score; log an advisory event on elevated/high. "
              "Observability only — no enforcement."),
    ]
    # Seasonal-hints tunables (defined in services/seasonal.py so each season owns its own config).
    try:
        from . import seasonal
        specs += seasonal.tunable_specs()
    except Exception:  # noqa: BLE001 — never break the config surface on a seasonal import
        pass
    return specs


_SPECS_BY_KEY = {s["key"]: s for s in _param_specs()}

# ── override cache ────────────────────────────────────────────────────────────
_cache: dict[str, Any] | None = None
_cache_exp: float = 0.0


def _now() -> float:
    try:
        return time.monotonic()
    except Exception:  # noqa: BLE001
        return time.time()


def _overrides() -> dict[str, Any]:
    global _cache, _cache_exp
    if _cache is not None and _now() < _cache_exp:
        return _cache
    try:
        data = redis_get_json(_STORE_KEY)
        data = data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        log.warning(f"runtime_config read failed (using defaults): {exc}")
        data = {}
    _cache = data
    _cache_exp = _now() + _CACHE_TTL
    return data


def _persist(ov: dict[str, Any]) -> None:
    global _cache, _cache_exp
    try:
        redis_set_json(_STORE_KEY, ov)
    except Exception as exc:  # noqa: BLE001
        log.warning(f"runtime_config persist failed: {exc}")
    _cache = ov
    _cache_exp = _now() + _CACHE_TTL


def _coerce(spec: dict, val: Any) -> Any:
    t = spec["type"]
    try:
        if t == "int":
            return int(val)
        if t == "float":
            return float(val)
        if t == "bool":
            return val if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes", "on")
        return str(val)
    except Exception:  # noqa: BLE001
        return spec["default"]


def _clamp(spec: dict, val: Any) -> Any:
    if spec["type"] in ("int", "float"):
        if "min" in spec:
            val = max(spec["min"], val)
        if "max" in spec:
            val = min(spec["max"], val)
    return val


# ── public read API (hot path) ────────────────────────────────────────────────
def get(key: str) -> Any:
    spec = _SPECS_BY_KEY.get(key)
    if spec is None:
        return None
    ov = _overrides()
    if key in ov and ov[key] is not None:
        return _coerce(spec, ov[key])
    return spec["default"]


def get_int(key: str) -> int:
    return int(get(key))


def get_float(key: str) -> float:
    return float(get(key))


def get_bool(key: str) -> bool:
    return bool(get(key))


def get_str(key: str) -> str:
    return str(get(key))


# ── admin API (UI) ────────────────────────────────────────────────────────────
def get_all() -> list[dict]:
    """Every param with its live value + default + whether it's overridden — for the UI."""
    ov = _overrides()
    out = []
    for s in _param_specs():
        k = s["key"]
        out.append({**s, "value": get(k), "overridden": bool(k in ov and ov[k] is not None)})
    return out


def set_many(updates: dict[str, Any]) -> dict[str, Any]:
    """Validate + persist overrides. A value of None/'' clears that param (back to default).
    Returns the applied (coerced/clamped) values."""
    ov = dict(_overrides())
    applied: dict[str, Any] = {}
    for k, v in (updates or {}).items():
        spec = _SPECS_BY_KEY.get(k)
        if spec is None:
            continue
        if v is None or (isinstance(v, str) and v.strip() == ""):
            ov.pop(k, None)
            continue
        val = _clamp(spec, _coerce(spec, v))
        # The model select's options are DYNAMIC (live Ollama list), so validate LLM_MODEL against
        # the fresh list rather than the import-time snapshot baked into _SPECS_BY_KEY — otherwise a
        # manually-pulled model, now shown in the dropdown, would still be rejected here.
        allowed = _model_options() if k == "LLM_MODEL" else spec.get("options")
        if spec["type"] == "select" and allowed and val not in allowed:
            continue  # ignore an out-of-range select
        ov[k] = val
        applied[k] = val
    _persist(ov)
    log.bind(func="runtime_config").info(f"runtime config updated: {applied}")
    return applied


def reset() -> None:
    _persist({})
    log.bind(func="runtime_config").info("runtime config reset to defaults")
