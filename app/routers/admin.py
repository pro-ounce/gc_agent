"""
routers/admin.py
────────────────
Self-served agent config UI (mirrors the RAG app's /admin). A single page at GET /admin
lets an operator tune the runtime parameters (model, retrieval top-K, iterations, history
budget, toggles) without editing .env.local or restarting — saves persist to OpenSearch and
take effect on the next turn via runtime_config's short-TTL cache.

Gated by the same loopback/allow-list as the actuator (ACTUATOR_ALLOWED_IPS), so it's
reachable on the ops LAN exactly like /actuator/* — not exposed through the public gateway.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse

from ..commons.logger import get_logger, recent_logs
from ..routers.health import _guard  # reuse the actuator IP allow-list guard
from ..services import backup_service, deploy_service, runtime_config, system_metrics

log = get_logger(__name__)

router = APIRouter(tags=["admin"])

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_ADMIN_HTML = _STATIC_DIR / "admin.html"
_ADMIN_JS = _STATIC_DIR / "admin.js"


# No-store so a deploy's new admin UI shows immediately (the console must never be a stale
# cached copy after we ship a change).
_NOCACHE = {"Cache-Control": "no-store, must-revalidate"}


@router.get("/admin", include_in_schema=False)
async def admin_page(request: Request):
    _guard(request)
    if _ADMIN_HTML.exists():
        return FileResponse(str(_ADMIN_HTML), headers=_NOCACHE)
    return JSONResponse({"detail": "admin UI not found"}, status_code=404)


@router.get("/admin.js", include_in_schema=False)
async def admin_js(request: Request):
    # Served here (not from /static) so it shares the /admin IP-guard and stays
    # RBAC-exempt; also lets the strict CSP keep script-src 'self' (no inline).
    _guard(request)
    if _ADMIN_JS.exists():
        return FileResponse(str(_ADMIN_JS), media_type="application/javascript", headers=_NOCACHE)
    return JSONResponse({"detail": "admin.js not found"}, status_code=404)


# The Guided Workflow authoring guide — a self-contained interactive page. Served here (not from
# /static, which is behind RBAC) so it shares the /admin loopback guard and stays RBAC-exempt,
# reachable from the admin console on the ops LAN. CSP-safe: external guide.js (script-src 'self'),
# same-origin images (img-src 'self'), no external fonts.
_WF_GUIDE_DIR = _STATIC_DIR / "workflows-guide"
_WF_GUIDE_TYPES = {".js": "application/javascript; charset=utf-8", ".jpg": "image/jpeg",
                   ".jpeg": "image/jpeg", ".png": "image/png", ".svg": "image/svg+xml",
                   ".css": "text/css", ".html": "text/html; charset=utf-8"}


@router.get("/admin/guide", include_in_schema=False)
async def wf_guide_page(request: Request):
    _guard(request)
    idx = _WF_GUIDE_DIR / "index.html"
    if idx.exists():
        return FileResponse(str(idx), media_type="text/html; charset=utf-8", headers=_NOCACHE)
    return JSONResponse({"detail": "workflow guide not found"}, status_code=404)


@router.get("/admin/guide/{asset:path}", include_in_schema=False)
async def wf_guide_asset(request: Request, asset: str):
    _guard(request)
    base = _WF_GUIDE_DIR.resolve()
    target = (base / asset).resolve()
    if base != target and base not in target.parents:  # no path traversal outside the guide dir
        return JSONResponse({"detail": "forbidden"}, status_code=403)
    if target.is_file():
        return FileResponse(str(target), media_type=_WF_GUIDE_TYPES.get(target.suffix.lower()),
                            headers=_NOCACHE)
    return JSONResponse({"detail": "not found"}, status_code=404)


async def _refresh_model_options() -> None:
    """Point the Model dropdown at the live Ollama model list (incl. manually-pulled models).
    Best-effort — leaves the curated fallback in place if the runtime is unreachable."""
    try:
        from ..services.llm_service import llm
        runtime_config.set_installed_models(await llm().installed_models())
    except Exception:  # noqa: BLE001 — never let a probe failure break the admin page
        pass


@router.get("/admin/config", summary="Current runtime config (values + defaults)")
async def admin_get_config(request: Request):
    _guard(request)
    await _refresh_model_options()
    return {"params": runtime_config.get_all()}


@router.post("/admin/config", summary="Update runtime config overrides")
async def admin_set_config(request: Request):
    _guard(request)
    await _refresh_model_options()           # so a just-pulled model validates on save
    body = await request.json()
    updates = body.get("updates", body) if isinstance(body, dict) else {}
    applied = runtime_config.set_many(updates)
    return {"applied": applied, "params": runtime_config.get_all()}


@router.post("/admin/config/reset", summary="Reset all overrides to .env defaults")
async def admin_reset_config(request: Request):
    _guard(request)
    runtime_config.reset()
    return {"params": runtime_config.get_all()}


@router.get("/admin/role-scope", summary="C9 capability (role/privilege) scoping — live shadow stats")
async def admin_role_scope(request: Request):
    _guard(request)
    from ..mcp.role_scope_stats import stats
    snap = stats.snapshot()
    snap["mode_config"] = runtime_config.get_str("AGENT_ROLE_SCOPE_MODE")  # raw override (may be unset)
    return snap


@router.post("/admin/role-scope/reset", summary="Clear the live C9 shadow-stats counters")
async def admin_role_scope_reset(request: Request):
    _guard(request)
    from ..mcp.role_scope_stats import stats
    stats.reset()
    return stats.snapshot()


@router.get("/admin/risk", summary="C7 live risk engine — per-caller signal scores")
async def admin_risk(request: Request):
    _guard(request)
    from ..services.risk_engine import store
    return store.snapshot()


@router.post("/admin/risk/reset", summary="Clear the live C7 risk-engine counters")
async def admin_risk_reset(request: Request):
    _guard(request)
    from ..services.risk_engine import store
    store.reset()
    return store.snapshot()


# ── per-application balloon overrides (admin-editable widget suggestions) ────────
@router.get("/admin/balloons", summary="Applications + their pinned balloon overrides")
async def admin_get_balloons(request: Request):
    _guard(request)
    from .platform import _forward_headers
    from ..services import ecosystem as eco, balloon_store
    apps = await eco.applications(_forward_headers(request))
    return {
        "applications": [
            {"code": a["code"], "name": a["name"], "available": eco.is_available(a),
             "category": a["category"]}
            for a in apps
        ],
        "overrides": balloon_store.all_overrides(),
    }


@router.get("/admin/balloons/{app}/preview", summary="Agent-generated balloons for an application")
async def admin_preview_balloons(request: Request, app: str):
    _guard(request)
    from .platform import _forward_headers
    from ..services.suggestions import module_suggestions
    return {"app": app.upper(), "balloons": await module_suggestions(app, _forward_headers(request))}


@router.post("/admin/balloons", summary="Pin balloon overrides for an application")
async def admin_set_balloons(request: Request):
    _guard(request)
    from ..services import balloon_store
    body = await request.json()
    app = str((body or {}).get("app") or (body or {}).get("code") or "").strip()
    if not app:
        return JSONResponse({"error": "application code required (field 'app')"}, status_code=400)
    saved = balloon_store.set_overrides(app, (body or {}).get("balloons"))
    return {"app": app.upper(), "balloons": saved, "overrides": balloon_store.all_overrides()}


@router.delete("/admin/balloons/{app}", summary="Clear an application's balloon override")
async def admin_delete_balloons(request: Request, app: str):
    _guard(request)
    from ..services import balloon_store
    balloon_store.delete_overrides(app)
    return {"app": app.upper(), "overrides": balloon_store.all_overrides()}


# ── seasonal workflow hints (data-driven budget-cycle calendar) ─────────────────
@router.get("/admin/seasons", summary="Seasonal workflow-hint calendar (+ the federal seed)")
async def admin_get_seasons(request: Request):
    _guard(request)
    from ..services import seasonal, seasonal_store
    active = seasonal.active_seasons()  # in-window right now, regardless of which app is in context
    return {
        "seasons": seasonal_store.get_seasons(),
        "federal_calendar": seasonal_store.federal_calendar(),
        "active": ", ".join(active) if active else None,
    }


@router.put("/admin/seasons", summary="Replace the full seasonal calendar")
async def admin_set_seasons(request: Request):
    _guard(request)
    from ..services import seasonal_store
    body = await request.json()
    raw = body.get("seasons") if isinstance(body, dict) else body
    saved = seasonal_store.set_seasons(raw)
    return {"seasons": saved}


@router.post("/admin/seasons/seed-federal", summary="Load the built-in federal-calendar seed")
async def admin_seed_federal_seasons(request: Request):
    _guard(request)
    from ..services import seasonal_store
    saved = seasonal_store.set_seasons(seasonal_store.federal_calendar())
    return {"seasons": saved}


@router.delete("/admin/seasons", summary="Reset the calendar to the federal seed")
async def admin_reset_seasons(request: Request):
    _guard(request)
    from ..services import seasonal_store
    return {"seasons": seasonal_store.reset()}


# ── workflows (author/edit the node-graph workflows that the chat engine runs) ──────
# The node vocabulary the authoring UI offers — mirrors workflows/README.md so the console is
# self-documenting and a manager/developer can build a flow without reading the source.
_WF_NODE_TYPES = [
    {"type": "ask", "purpose": "Prompt the user for a value",
     "fields": ["field", "prompt", "next", "options_from", "label_key", "value_key", "static", "multi", "optional"]},
    {"type": "fetch", "purpose": "Call a read tool → stash its result",
     "fields": ["tool", "args", "as_key", "next"]},
    {"type": "filter", "purpose": "Shape a list (keep / exclude)",
     "fields": ["source", "as_key", "keep", "exclude_source", "on", "next"]},
    {"type": "branch", "purpose": "Route on a collected value",
     "fields": ["field", "cases", "default"]},
    {"type": "confirm", "purpose": "Summary + gate the write (confirm / cancel / change)",
     "fields": ["summary", "next"]},
    {"type": "mutate", "purpose": "Call a write tool", "fields": ["tool", "arg_map", "next"]},
    {"type": "say", "purpose": "Terminal message, ends the run", "fields": ["text"]},
]


def _wf_summary(wf) -> dict:
    """A workflow's spec plus console metadata (is it admin-owned / does it override a repo one)."""
    from ..services import workflow as _wfmod, workflow_store as _wfs
    spec = _wfmod.to_dict(wf)
    custom = wf.id in _wfs.custom_ids()
    repo_shipped = (_STATIC_DIR.parent / "services" / "workflows" / f"{wf.id}.json").exists()
    return {**spec, "node_count": len(spec.get("nodes", [])),
            "custom": custom, "overridden": custom and repo_shipped, "repo": repo_shipped}


@router.get("/admin/workflows", summary="All registered workflows + the authoring vocabulary")
async def admin_workflows(request: Request):
    _guard(request)
    from ..services import workflow as _wfmod
    wfs = [_wf_summary(_wfmod.REGISTRY[k]) for k in sorted(_wfmod.REGISTRY)]
    return {"workflows": wfs, "node_types": _WF_NODE_TYPES}


@router.get("/admin/workflows/tools", summary="Suggest MCP tools for a fetch/mutate node")
async def admin_workflow_tools(request: Request):
    """Tool-RAG for the workflow author: given a purpose, return candidate MCP tools with their
    cleaned descriptions and required fields — so a fetch/mutate node names a real tool."""
    _guard(request)
    from ..services import skill_store
    q = (request.query_params.get("q") or "").strip()
    if not q:
        return {"tools": []}
    return {"tools": await skill_store.suggest_tools(q, int(request.query_params.get("k", "8")))}


@router.get("/admin/workflows/{wf_id}", summary="One workflow's authoring spec")
async def admin_workflow_get(request: Request, wf_id: str):
    _guard(request)
    from ..services import workflow as _wfmod
    wf = _wfmod.REGISTRY.get(wf_id)
    if not wf:
        return JSONResponse({"detail": f"no workflow {wf_id!r}"}, status_code=404)
    return _wf_summary(wf)


@router.post("/admin/workflows/validate", summary="Validate a workflow spec (no save)")
async def admin_workflow_validate(request: Request):
    _guard(request)
    from ..services import workflow_store as _wfs
    spec = await request.json()
    err = _wfs.validate(spec if isinstance(spec, dict) else {})
    return {"ok": not err, "error": err}


@router.put("/admin/workflows/{wf_id}", summary="Create/update a workflow (validate + hot-register)")
async def admin_workflow_save(request: Request, wf_id: str):
    """Author a workflow at runtime: validate the spec through the loader, persist it (KV + flat
    file, survives deploy), and register it live so the chat engine picks it up on the next turn.
    The body's `id` must match the path so a rename can't silently orphan the old id."""
    _guard(request)
    from ..services import workflow_store as _wfs
    spec = await request.json()
    if not isinstance(spec, dict) or not spec.get("id"):
        return JSONResponse({"detail": "spec must be an object with an 'id'"}, status_code=400)
    if str(spec["id"]) != wf_id:
        return JSONResponse({"detail": f"id mismatch: path {wf_id!r} vs body {spec['id']!r}"}, status_code=400)
    try:
        wf = _wfs.save_workflow(spec)
    except Exception as exc:  # noqa: BLE001 — invalid spec: report, don't 500
        return JSONResponse({"detail": str(exc)}, status_code=400)
    return _wf_summary(wf)


@router.delete("/admin/workflows/{wf_id}", summary="Delete an admin-authored workflow")
async def admin_workflow_delete(request: Request, wf_id: str):
    _guard(request)
    from ..services import workflow_store as _wfs
    if not _wfs.delete_workflow(wf_id):
        return JSONResponse(
            {"detail": f"{wf_id!r} is repo-shipped (not admin-authored) — edit its file in the "
                       "repo, or save an override here first"}, status_code=400)
    return {"deleted": wf_id}


@router.get("/admin/logs", summary="Recent in-memory logs (turns, prompts, errors)")
async def admin_logs(request: Request):
    _guard(request)
    limit = int(request.query_params.get("limit", "150"))
    event = request.query_params.get("event") or None
    level = request.query_params.get("level") or None
    return {"logs": recent_logs(limit=limit, event=event, level=level)}


@router.get("/admin/system", summary="Host CPU/GPU/memory/disk + LLM device placement")
async def admin_system(request: Request):
    _guard(request)
    import asyncio
    # snapshot() shells out to nvidia-smi + reads /proc + hits Ollama — off the event loop.
    return await asyncio.to_thread(system_metrics.snapshot)


@router.get("/admin/turns", summary="Recent chat turns: prompt, answer, metrics, errors")
async def admin_turns(request: Request):
    """Correlates the in-memory log ring by request_id into one record per chat turn —
    prompt, answer snippet, latency/token/tool metrics, and any errors — for live
    performance + response-validity analysis without shell access."""
    _guard(request)
    limit = int(request.query_params.get("limit", "40"))
    return {"turns": _recent_turns(limit)}


def _parse_ua(ua: str) -> tuple[str, str]:
    """Rough browser + OS from a User-Agent — enough to spot an unexpected client."""
    u = (ua or "").lower()
    if not u:
        return "", ""
    browser = ("curl/script" if ("curl" in u or "python-" in u or "httpx" in u or "wget" in u)
               else "Edge" if "edg" in u
               else "Chrome" if ("chrome" in u or "crios" in u)
               else "Firefox" if "firefox" in u
               else "Safari" if "safari" in u
               else "Unknown")
    osn = ("Windows" if "windows" in u
           else "iOS" if ("iphone" in u or "ipad" in u)
           else "macOS" if ("mac os" in u or "macintosh" in u)
           else "Android" if "android" in u
           else "Linux" if "linux" in u
           else "Unknown")
    return browser, osn


# The origins we expect the agent to be reached from; anything else is flagged for review.
_EXPECTED_ORIGIN = "proounce"


def _audit_flags(t: dict) -> list[str]:
    """Cheap intrusion signals: an off-domain origin, a scripted/absent client, or errors."""
    flags: list[str] = []
    origin = str(t.get("origin") or "")
    ua = str(t.get("user_agent") or "")
    if origin and _EXPECTED_ORIGIN not in origin.lower():
        flags.append("off-domain origin")
    if ua and any(s in ua.lower() for s in ("curl", "python-", "httpx", "wget")):
        flags.append("non-browser client")
    if t.get("errors"):
        flags.append("errors")
    return flags


@router.get("/admin/audit", summary="Audit trail — who did what, when, from where (FedRAMP)")
async def admin_audit(request: Request):
    """A governance/audit view over recent turns: one row per request with the actor
    (username / user id), source IP, session + trace ids, the application & role in effect,
    the question, the tools/mutations invoked, the outcome, and any errors. Optional filters
    ?user=, ?app=, ?mutations_only=1. Backed by the persisted (restart-durable) metrics trail."""
    _guard(request)
    limit = int(request.query_params.get("limit", "200"))
    fuser = (request.query_params.get("user") or "").strip().lower()
    fapp = (request.query_params.get("app") or "").strip().lower()
    muts_only = request.query_params.get("mutations_only") in ("1", "true", "yes")
    susp_only = request.query_params.get("suspicious_only") in ("1", "true", "yes")
    min_score = int(request.query_params.get("min_score", "0") or 0)
    from ..mcp.tool_registry import is_mutation
    from ..services import risk
    turns = risk.score_turns(_recent_turns(limit))   # Tier-1 risk scoring over the trail
    rows = []
    for t in turns:
        tools = t.get("tools") or []
        muts = [x for x in tools if is_mutation(x)]
        if muts_only and not muts:
            continue
        if fuser and fuser not in str(t.get("user_name") or t.get("user_id") or "").lower():
            continue
        if fapp and fapp not in str(t.get("app") or "").lower():
            continue
        if susp_only and t.get("risk_level") == "low":
            continue
        if min_score and (t.get("risk_score") or 0) < min_score:
            continue
        browser, osn = _parse_ua(t.get("user_agent") or "")
        rows.append({
            "ts": t.get("ts"),
            "risk_score": t.get("risk_score", 0),
            "risk_level": t.get("risk_level", "low"),
            "risk_reasons": t.get("risk_reasons", []),
            "user": t.get("user_name") or t.get("user_id"),
            "user_id": t.get("user_id"),
            "client_ip": t.get("client_ip"),
            "user_agent": t.get("user_agent"),
            "browser": browser,
            "os": osn,
            "origin": t.get("origin"),
            "flags": _audit_flags(t),
            "session_id": t.get("session_id"),
            "trace_id": t.get("trace_id"),
            "request_id": t.get("request_id"),
            "app": t.get("app"),
            "role": t.get("role"),
            "answered_by": t.get("answered_by"),
            "question": t.get("question"),
            "tools": tools,
            "mutations": muts,
            "outcome": t.get("outcome"),
            "errors": t.get("errors") or [],
            "headers": t.get("headers"),   # routing/identity header snapshot (values redacted for secrets)
        })
    # Highest risk first, then most recent — surface what needs review.
    rows.sort(key=lambda r: (r["risk_score"], r["ts"] or ""), reverse=True)
    high = sum(1 for r in rows if r["risk_level"] == "high")
    med = sum(1 for r in rows if r["risk_level"] == "medium")
    return {"count": len(rows), "high": high, "medium": med, "entries": rows}


@router.get("/admin/docs", summary="Live capability + architecture reference (from code)")
async def admin_docs(request: Request):
    """A self-documenting reference for the admin console: the agent's capabilities (skills,
    deterministic Q&A intents, guided flows) generated from the live code, plus the layered
    architecture. Always current — it reflects what's actually registered right now."""
    _guard(request)
    from ..services import skills as _skills
    from ..mcp.tool_registry import is_mutation
    from ..services.skill_store import _read_file as _custom_file
    custom = {d.get("name") for d in _custom_file() if isinstance(d, dict)}
    skills_doc = [{
        "name": s.name,
        "summary": s.summary or s.name,
        "examples": list(s.keywords[:6]),
        "needs": list(s.required),
        "tool": s.tool,
        "mutation": is_mutation(s.tool),
        "custom": s.name in custom,
    } for s in _skills.SKILLS]
    intents = [
        ["List applications", "“list applications”, “which planners exist”"],
        ["About an application", "“about Formulation”, “what does this app do”"],
        ["Roles in an application", "“roles in Formulation”"],
        ["Who can access an application", "“who can access Formulation”"],
        ["My access", "“my access”, “what can I get into”"],
        ["A user's access", "“what can GCADMIN do”, “access for jsmith”"],
    ]
    flows = [
        ["Create a user", "guided intake → assign apps & roles"],
        ["Set up a data call", "create → attendees → reminder"],
        ["Onboard access", "assign application + role, one at a time"],
        ["Create a skill", "teach the agent a new action at runtime"],
    ]
    architecture = [
        {"layer": "Client", "detail": "GC360 shell + agent widget (X-Selected-App)"},
        {"layer": "Edge", "detail": "Apache gc.conf — /api→gateway, /gc-agent→agent (ops)"},
        {"layer": "Gateway", "detail": "Spring Cloud Gateway :19010 — agent route /reply"},
        {"layer": "Agent", "detail": "FastAPI :17024 — harness (no GPU) first, else inference (qwen2.5:14b GPU)"},
        {"layer": "Tool bridge", "detail": "MCP service :19170 — 1,176 tools"},
        {"layer": "Middleware", "detail": "gc-mw.service — one Tomcat, an appBase per application"},
        {"layer": "Data", "detail": "Oracle DEV_COMPASS"},
    ]
    return {
        "skills": skills_doc,
        "intents": intents,
        "flows": flows,
        "architecture": architecture,
        "diagram_url": "https://claude.ai/code/artifact/b2514d32-4632-40f5-8fbc-9fd666a26aca",
    }


def _pretty_service(sc: str) -> str:
    """'formulation-service' → 'Formulation', 'p-and-i-execution-service' → 'P And I Execution'."""
    s = str(sc or "").strip()
    for suf in ("-service", "_service"):
        if s.lower().endswith(suf):
            s = s[: -len(suf)]
    s = s.replace("-", " ").replace("_", " ").strip()
    return " ".join(w.upper() if len(w) <= 2 else w.capitalize() for w in s.split()) or (sc or "—")


@router.get("/admin/api-catalog", summary="Live API reference — MCP tools grouped by app module")
async def admin_api_catalog(request: Request):
    """A modern, dynamic API reference (Swagger-like) built from the LIVE agent tool surface: every
    MCP tool grouped by its owning application module, with HTTP method, read/write, risk level,
    confirmation requirement and parameters. Reflects exactly what's loaded right now — when the
    request carries the caller's token the module map is resolved live, otherwise from warm cache."""
    _guard(request)
    from .platform import _forward_headers
    from ..mcp.tool_registry import tool_registry, is_mutation
    from ..services import ecosystem as eco
    import datetime as _dt

    hdrs = _forward_headers(request)
    tools = await tool_registry.get_tools(request_headers=hdrs)
    # toolName → serviceCode, appId → serviceCode, appId → application (all fail-open to {}/cache).
    svc = await tool_registry._tool_service_map(hdrs)
    mw = await tool_registry._mw_config_map(hdrs)
    apps = await eco.applications(hdrs)
    id_to_app = {str(a.get("id")): a for a in apps}
    svc_to_app = {sc: id_to_app[str(aid)] for aid, sc in mw.items() if str(aid) in id_to_app}

    def _tool_doc(t) -> dict:
        name = t.name
        method = name.rsplit("_", 1)[-1].upper() if "_" in name else ""
        schema = t.input_schema or {}
        props = schema.get("properties", {}) or {}
        required = set(schema.get("required", []) or [])
        params = [{
            "name": k, "type": (v.get("type") or "string") if isinstance(v, dict) else "string",
            "required": k in required,
            "description": (v.get("description") or "") if isinstance(v, dict) else "",
            "enum": v.get("enum") if isinstance(v, dict) else None,
        } for k, v in props.items()]
        return {
            "name": name, "method": method, "description": t.description or "",
            "risk": t.risk_level, "mutation": is_mutation(name),
            "confirm": bool(getattr(t, "requires_confirmation", False)),
            "params": params,
        }

    groups: dict[str, list] = {}
    ungrouped: list = []
    for t in tools:
        sc = svc.get(t.name)
        (groups.setdefault(sc, []) if sc else ungrouped)
        if sc:
            groups[sc].append(_tool_doc(t))
        else:
            ungrouped.append(_tool_doc(t))

    modules = []
    for sc, tdocs in groups.items():
        a = svc_to_app.get(sc)
        writes = sum(1 for d in tdocs if d["mutation"])
        modules.append({
            "serviceCode": sc,
            "application": a["name"] if a else _pretty_service(sc),
            "applicationCode": a["code"] if a else "",
            "count": len(tdocs), "writes": writes, "reads": len(tdocs) - writes,
            "tools": sorted(tdocs, key=lambda x: x["name"]),
        })
    modules.sort(key=lambda m: m["application"].lower())
    return {
        "generated_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total": len(tools),
        "grouped": bool(svc),
        "modules": modules,
        "ungrouped": sorted(ungrouped, key=lambda x: x["name"]),
    }


@router.get("/admin/inference", summary="Harness-vs-inference mix + inference performance")
async def admin_inference(request: Request):
    """Aggregate the recent turns into the three levers: how many questions the HARNESS
    answered deterministically (no GPU) vs INFERENCE (an LLM call), the model's throughput
    (tokens/sec, llm latency), and what SHAPING was applied (grounding, skill-pinned)."""
    _guard(request)
    limit = int(request.query_params.get("limit", "200"))
    turns = _recent_turns(limit)
    total = len(turns)
    by_source: dict[str, int] = {}
    by_app: dict[str, int] = {}
    by_role: dict[str, int] = {}
    tok_rates: list[float] = []
    llm_mss: list[float] = []
    grounded = pinned = inference = 0
    for t in turns:
        src = t.get("answered_by") or ("inference" if t.get("llm_ms") else "unknown")
        by_source[src] = by_source.get(src, 0) + 1
        if t.get("app"):
            by_app[str(t["app"])] = by_app.get(str(t["app"]), 0) + 1
        if t.get("role"):
            by_role[str(t["role"])] = by_role.get(str(t["role"]), 0) + 1
        if src == "inference":
            inference += 1
            if t.get("tok_per_s"):
                tok_rates.append(float(t["tok_per_s"]))
            if t.get("llm_ms"):
                llm_mss.append(float(t["llm_ms"]))
            if t.get("grounded"):
                grounded += 1
            if t.get("skill"):
                pinned += 1
    harness = total - inference
    avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else 0.0  # noqa: E731
    return {
        "total": total,
        "harness": harness,
        "inference": inference,
        "harness_pct": round(100 * harness / total, 1) if total else 0.0,
        "by_source": by_source,
        "by_app": by_app,
        "by_role": by_role,
        "inference_perf": {
            "avg_tokens_per_sec": avg(tok_rates),
            "avg_llm_ms": avg(llm_mss),
        },
        "shaping": {
            "grounded_pct": round(100 * grounded / inference, 1) if inference else 0.0,
            "skill_pinned_pct": round(100 * pinned / inference, 1) if inference else 0.0,
        },
    }


@router.get("/admin/turn/{request_id}", summary="One turn's full workflow timeline (replay/live)")
async def admin_turn_timeline(request: Request, request_id: str):
    """Reconstruct a single turn's end-to-end path from the log ring — the ordered steps the
    request flowed through (route → retrieval → each LLM call → each tool → answer) with the
    stats on each — so the UI can draw its workflow live (poll while in-flight) or replay."""
    _guard(request)
    return _turn_timeline(request_id)


def _turn_timeline(rid: str) -> dict:
    """Ordered workflow nodes for one request_id, assembled from the log ring: the request,
    the routing decision, then the execution steps in time order (RAG retrieval, each LLM
    call, and EVERY MCP tool call — harness handlers call tools directly, so their tool steps
    come from the mcp `execute_tool` completion logs, not turn.tool()), then the answer."""
    recs = [r for r in recent_logs(limit=2000) if (r.get("fields") or {}).get("request_id") == rid]
    recs.reverse()  # oldest-first
    meta: dict = {"request_id": rid, "done": False}
    prompt_step = route_step = None
    exec_steps: list[dict] = []      # retrieval / llm / tool, in execution (timestamp) order
    answer_text = None
    for r in recs:
        f = r.get("fields") or {}
        ev, ts, msg = f.get("event"), r.get("ts"), (r.get("msg") or "")
        for k in ("user_name", "user_id", "client_ip", "trace_id", "session_id", "app", "role", "user_agent", "origin"):
            if f.get(k) and not meta.get(k):
                meta[k] = f.get(k)
        if ev == "chat_prompt":
            meta.update({"question": f.get("question"), "session_id": f.get("session_id"),
                         "user_id": f.get("user_id"), "mode": f.get("mode"), "ts": ts})
            prompt_step = {"kind": "prompt", "label": "Request", "ts": ts,
                           "detail": f"{f.get('tool_count', 0)} tools retrieved"}
        elif ev == "turn_source":
            meta["answered_by"] = f.get("answered_by")
            meta.setdefault("question", f.get("question"))
            if f.get("answer"):
                answer_text = f.get("answer")
            route_step = _route_step(f.get("answered_by"), ts)
        elif ev == "turn_step" and f.get("step") == "retrieval":
            exec_steps.append({"kind": "retrieval", "label": "Tool retrieval", "ts": ts,
                               "ms": f.get("phase_ms"), "detail": "RAG tool selection"})
        elif ev == "turn_step" and f.get("step") == "llm":
            exec_steps.append({"kind": "llm", "label": f"LLM call #{f.get('iteration', '')}".strip(),
                               "ts": ts, "ms": f.get("call_ms"),
                               "tokens_in": f.get("prompt_tokens"), "tokens_out": f.get("completion_tokens"),
                               "detail": f"{f.get('prompt_tokens', 0)}→{f.get('completion_tokens', 0)} tok"})
        elif f.get("func") == "execute_tool" and "completed in" in msg:
            exec_steps.append({"kind": "tool", "label": f.get("tool") or "tool", "ts": ts,
                               "ms": f.get("duration_ms"), "detail": "MCP tool call"})
        elif ev == "turn_summary":
            meta.update({"done": True, "answered_by": f.get("answered_by") or meta.get("answered_by"),
                         "total_ms": f.get("total_ms"), "llm_ms": f.get("llm_ms"),
                         "tools_ms": f.get("tools_ms"), "retrieval_ms": f.get("retrieval_ms"),
                         "tokens_in": f.get("prompt_tokens"), "tokens_out": f.get("completion_tokens"),
                         "tok_per_s": f.get("tok_per_s"), "iterations": f.get("iterations"),
                         "outcome": f.get("outcome"), "skill": f.get("skill"), "grounded": f.get("grounded")})
        elif ev == "chat_answer":
            meta.update({"done": True})
            answer_text = f.get("answer")
    if route_step is None and meta.get("answered_by"):   # stream inference has no turn_source
        route_step = _route_step(meta.get("answered_by"), meta.get("ts"))
    steps = [s for s in (prompt_step, route_step) if s] + exec_steps
    if answer_text is not None:
        meta["answer"] = answer_text
        meta["done"] = True
        steps.append({"kind": "answer", "label": "Answer", "ts": None, "detail": (answer_text or "")[:120]})
    meta["steps"] = steps
    return meta


def _route_step(answered_by: str | None, ts) -> dict:
    harness = answered_by not in (None, "inference")
    return {"kind": "route", "label": f"Route → {answered_by}", "ts": ts, "answered_by": answered_by,
            "detail": "answered by the harness (no model)" if harness else "handed to the model"}


def _recent_turns(limit: int = 40) -> list[dict]:
    turns: dict[str, dict] = {}
    order: list[str] = []
    for r in recent_logs(limit=800):          # newest-first
        f = r.get("fields") or {}
        rid = f.get("request_id")
        if not rid:
            continue
        t = turns.get(rid)
        if t is None:
            t = {"request_id": rid, "ts": r.get("ts"), "errors": []}
            turns[rid] = t
            order.append(rid)
        # Audit identity is stamped on every record — capture it from whichever arrives.
        for k in ("user_name", "user_id", "client_ip", "trace_id", "session_id", "app", "role", "user_agent", "origin"):
            if f.get(k) and not t.get(k):
                t[k] = f.get(k)
        ev = f.get("event")
        if ev == "chat_headers":
            # The routing/identity headers carried on this turn — for tracing header issues
            # (e.g. a missing X-Selected-App) straight from the audit trail.
            t["headers"] = {
                "scope": f.get("scope"), "app_code": f.get("app_code"),
                "app_source": f.get("app_source"), "selected_app_hdr": f.get("selected_app_hdr"),
                "carried": f.get("carried_headers") or {}, "secrets": f.get("secret_headers") or {},
                "header_names": f.get("header_names") or [],
            }
        elif ev == "chat_prompt":
            t.update({"question": f.get("question"), "session_id": f.get("session_id"),
                      "user_id": f.get("user_id"), "mode": f.get("mode"), "ts": r.get("ts")})
        elif ev == "turn_summary":
            t.update({"total_ms": f.get("total_ms"), "llm_ms": f.get("llm_ms"),
                      "tools_ms": f.get("tools_ms"), "retrieval_ms": f.get("retrieval_ms"),
                      "tokens_in": f.get("prompt_tokens"), "tokens_out": f.get("completion_tokens"),
                      "iterations": f.get("iterations"), "tools": f.get("tools_used"),
                      "outcome": f.get("outcome"),
                      "answered_by": f.get("answered_by"), "tok_per_s": f.get("tok_per_s"),
                      "skill": f.get("skill"), "grounded": f.get("grounded"),
                      "app": f.get("app"), "role": f.get("role")})
        elif ev == "turn_source":                 # non-streaming turns tag their source here
            t.setdefault("answered_by", f.get("answered_by"))
            if f.get("app"):
                t.setdefault("app", f.get("app"))
            if f.get("role"):
                t.setdefault("role", f.get("role"))
            if f.get("question"):
                t.setdefault("question", f.get("question"))
            if f.get("answer"):
                t.setdefault("answer", f.get("answer"))
            if f.get("skill"):
                t.setdefault("skill", f.get("skill"))
            if f.get("model"):
                t.setdefault("model", f.get("model"))
            if f.get("grounded") is not None:
                t.setdefault("grounded", f.get("grounded"))
        elif ev == "chat_answer":
            t.update({"answer": f.get("answer"), "blocks": f.get("blocks")})
            if f.get("error"):
                t["errors"].append(str(f.get("error")))
        elif ev == "tool_error" and r.get("msg"):
            t["errors"].append(r.get("msg"))          # HTTP-200 envelope business error
        if r.get("level") == "ERROR" and r.get("msg"):
            t["errors"].append(r.get("msg"))
    # Only real chat turns (a captured prompt or answer) — drop bare health/admin request ids.
    out = [turns[rid] for rid in order if turns[rid].get("question") or turns[rid].get("answer")]
    return out[:limit]


@router.get("/admin/storage", summary="Storage & durability — data stores, sinks, retention, snapshots")
async def admin_storage(request: Request):
    """One consolidated view for the Administration 'Storage & Durability' console: where each
    stream is stored (DATA STORES), what writes where (SINKS), how long it's kept (RETENTION),
    and how it's protected (DURABILITY + SNAPSHOTS)."""
    _guard(request)
    from ..connections import store_health
    from ..commons.config import cfg
    from ..commons import logger as _L
    from ..services import session_service as _ss

    sh = store_health()
    backend, status = sh.get("backend"), sh.get("status")
    snap = [s.strip() for s in (cfg.OPENSEARCH_SNAPSHOT_INDICES or "").split(",") if s.strip()]
    try:
        bk = backup_service.overview()
    except Exception:  # noqa: BLE001
        bk = {}
    kv, audit = cfg.OPENSEARCH_INDEX, cfg.OPENSEARCH_AUDIT_INDEX
    ttl_h = max(1, int(cfg.SESSION_TTL_SECONDS) // 3600)
    data_stores = [
        {"name": kv, "role": "Sessions + history archive", "backend": backend,
         "status": status, "snapshotted": kv in snap},
        {"name": audit, "role": "Audit trail", "backend": backend,
         "status": status, "snapshotted": audit in snap},
        {"name": "agent-tools", "role": "Tool catalogue", "backend": backend,
         "status": status, "snapshotted": "agent-tools" in snap},
        {"name": "admin_configs", "role": "Admin tunables", "backend": backend,
         "status": status, "snapshotted": "admin_configs" in snap},
    ]
    sinks = [
        {"stream": "History", "primary": f"{kv} · history:*",
         "secondary": "—", "writes": "every turn + an immutable archive on new-chat"},
        {"stream": "Audit", "primary": audit,
         "secondary": f"{_L._METRICS_FILE} (rotating · last {_L._METRICS_ROTATIONS}) · "
                      f"in-memory ring ({len(_L._LOG_RING)})",
         "writes": "metric-relevant records, drained off the hot-path"},
    ]
    retention = [
        {"stream": "Live session", "policy": f"{ttl_h}h TTL", "kind": "ttl"},
        {"stream": "History archive", "policy": "Indefinite (no TTL)", "kind": "indefinite"},
        {"stream": "Audit — OpenSearch", "policy": "Indefinite", "kind": "indefinite"},
        {"stream": "Audit — local file", "policy": f"Rotating · last {_L._METRICS_ROTATIONS}", "kind": "rotate"},
    ]
    durability = {
        "backend": backend, "backend_status": status,
        "snapshot_repo": cfg.OPENSEARCH_SNAPSHOT_REPO, "snapshot_indices": snap,
        "backup_status": (bk or {}).get("status"),
        "last_snapshot": (bk or {}).get("latest"),
        "last_snapshot_age_hours": (bk or {}).get("age_hours"),
        "sessions_active": _ss.count_sessions(),
    }
    return {"data_stores": data_stores, "sinks": sinks, "retention": retention,
            "durability": durability, "snapshots": bk}


@router.get("/admin/history", summary="Conversation history (durable archive) — filterable")
async def admin_history(request: Request):
    """The durable conversation history (current + immutable archived), newest first, with a coarse
    category for filtering. Independent of the live-session TTL. Drill down via /admin/history/detail."""
    _guard(request)
    from ..services import session_service as _ss
    user = request.query_params.get("user") or None
    items = _ss.session_service.list_history(user_id=user)
    cats: dict[str, int] = {}
    for it in items:
        cats[it.get("category", "General")] = cats.get(it.get("category", "General"), 0) + 1
    return {"conversations": items, "count": len(items), "categories": cats}


@router.get("/admin/history/detail", summary="One preserved conversation's full transcript")
async def admin_history_detail(request: Request):
    _guard(request)
    from ..services import session_service as _ss
    key = request.query_params.get("key") or ""
    data = _ss.session_service.get_history_detail(key)
    if data is None:
        return JSONResponse({"detail": "not found"}, status_code=404)
    return {"session_id": data.get("session_id"), "user_id": data.get("user_id"),
            "created_at": data.get("created_at"), "updated_at": data.get("updated_at"),
            "messages": data.get("messages") or []}


@router.get("/admin/backup", summary="Backup overview — repo, schedule, snapshots, stats")
async def admin_backup_overview(request: Request):
    _guard(request)
    return backup_service.overview()


@router.post("/admin/backup", summary="Take a manual snapshot now (e.g. before a major push)")
async def admin_take_backup(request: Request):
    _guard(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    label = (body or {}).get("label") if isinstance(body, dict) else None
    wait = bool((body or {}).get("wait")) if isinstance(body, dict) else False
    try:
        result = backup_service.create_snapshot(label=label, wait=wait)
    except backup_service.BackupError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    return result


@router.post("/admin/backup/schedule", summary="Create/update the daily snapshot schedule")
async def admin_set_schedule(request: Request):
    _guard(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    cron = (body or {}).get("cron")
    retention = (body or {}).get("retention_days")
    enabled = (body or {}).get("enabled", True)
    if not cron or retention is None:
        return JSONResponse({"detail": "cron and retention_days are required"}, status_code=400)
    try:
        return backup_service.set_schedule(cron=str(cron), retention_days=int(retention), enabled=bool(enabled))
    except backup_service.BackupError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)


@router.get("/admin/services", summary="Platform services — liveliness + tiers")
async def admin_services(request: Request):
    """Live health of the whole GC platform for the console's Health tab: every service
    (gateway → platform modules → tool bridge → agent + its deps) probed for reachability
    and grouped by architecture tier. Reachability only — any HTTP response = up; a refused
    connection = down. See service_health for why we don't read the guarded actuator body."""
    _guard(request)
    from ..services import service_health
    return await service_health.snapshot()


@router.post("/admin/services/restart", summary="Restart a platform service (allow-listed)")
async def admin_service_restart(request: Request):
    """Restart the service named in the body ({"service": "<key>"}). Only the fixed,
    allow-listed units in service_health may be restarted, run as an argument list (never a
    shell), behind the actuator IP guard, and only when ALLOW_SERVICE_RESTART is on. Note a
    gc-mw module restart bounces the whole middleware — the UI confirms before calling."""
    _guard(request)
    from ..services import service_health
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    key = str((body or {}).get("service") or (body or {}).get("key") or "").strip()
    if not key:
        return JSONResponse({"detail": "field 'service' required"}, status_code=400)
    try:
        return service_health.restart(key)
    except service_health.RestartError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)


@router.post("/admin/backup/schedule/toggle", summary="Enable/disable the snapshot schedule")
async def admin_toggle_schedule(request: Request):
    _guard(request)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    enabled = bool((body or {}).get("enabled", True))
    try:
        return backup_service.toggle_schedule(enabled)
    except backup_service.BackupError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)


# ── Deploy (console-triggered pull-deploy; IP-guarded like the rest of /admin) ──────────
@router.get("/admin/deploy", summary="Deploy status — running commit vs origin, deploy in progress")
async def admin_deploy_status(request: Request):
    _guard(request)
    return deploy_service.status()


@router.post("/admin/deploy", summary="Deploy origin/<branch> now (runs pull-deploy.sh, restarts the agent)")
async def admin_deploy_now(request: Request):
    _guard(request)
    try:
        result = deploy_service.trigger()
    except deploy_service.DeployError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=409)
    return JSONResponse(result, status_code=202)
