"""
mcp/tool_registry.py
────────────────────
In-memory TTL cache for MCP tools with OpenAI-compatible tool schema.

Usage:
    registry = ToolRegistry()
    tools = await registry.get_tools()   # list[Tool]
    schema = await registry.as_tools()   # OpenAI function-calling format
    result = await registry.execute(name, args)  # ToolResult
"""
from __future__ import annotations

import contextvars
import time
from typing import Any

from ..commons import metrics as M

# F1: the caller's resolved MW access for the current select_tools call, set by the async
# _assertion_shadow and read by the sync _role_scope_shadow (same asyncio task → isolated per call).
_caller_access_ctx: contextvars.ContextVar = contextvars.ContextVar("caller_access", default=None)


def _risk_note(headers, kind: str, detail: str = "") -> None:
    """C7: feed a security signal to the live risk engine. Fire-and-forget."""
    try:
        from ..services import risk_engine as _rk
        _rk.note(headers, kind, detail)
    except Exception:  # noqa: BLE001
        pass
from ..commons.config import cfg
from ..commons.flags import flags
from ..commons.logger import get_logger
from ..connections import redis_get_json, redis_set_json
from ..services import runtime_config
from ..mcp.client import MCPClientError, mcp_client
from ..mcp.tool_index import tool_index
from ..models.mcp import Tool, ToolResult

log = get_logger(__name__)

# Store key (OpenSearch agent-kv) for the last /mcp/tools catalog. Persisting it lets a
# restart rebuild the registry WITHOUT a live MCP fetch — the tokenless startup/health
# fetch 401s (MCP guards /mcp/tools), so without this the cache would be empty until the
# first authenticated chat. The raw MCP payloads round-trip via Tool.from_mcp_payload.
_CATALOG_KEY = "mcp:tools:catalog"

def _norm_label(s: Any) -> str:
    """Normalise a name/code for matching: lowercase, and treat spaces, underscores and
    hyphens as equivalent — so 'SUPER_ADMIN', 'Super Admin' and 'super-admin' all compare
    equal. (The role list carries both a display roleName and an underscored code.)"""
    out = str(s or "").strip().lower()
    for ch in ("_", "-"):
        out = out.replace(ch, " ")
    return " ".join(out.split())


# Cache for deterministic application code/name → id resolution (see _resolve_application_id).
_APP_MAP_CACHE: dict[str, Any] = {"map": None, "ts": 0.0}
_APP_MAP_TTL = 300.0  # seconds
# App-scoped tool offering: appId → serviceCode (AppsMwConfigsV) and toolName → serviceCode
# (MCP service summary), so the tools OFFERED to the model can be bounded to the current app's
# module + the cross-cutting administration/reporting modules.
_MWCFG_CACHE: dict[str, Any] = {"map": None, "ts": 0.0}
_TOOLSVC_CACHE: dict[str, Any] = {"map": None, "ts": 0.0}
# Cached name→id maps for skill resolvers (fund groups, distribution groups).
_FG_MAP_CACHE: dict[str, Any] = {"map": None, "ts": 0.0}
_DG_MAP_CACHE: dict[str, Any] = {"map": None, "ts": 0.0}

# Name prefixes that read state (safe for a read-only chatbot). Everything else —
# _put/_delete/_patch, and _post whose verb isn't a read (activate/deactivate/delete/
# create/update/add/remove/reset/restore/upload/bulk…) — is treated as a mutation.
_READ_VERBS = (
    "get", "list", "fetch", "search", "find", "view", "read", "count",
    "download", "export", "validate", "check", "preview", "lookup",
)


def _is_read_only(name: str) -> bool:
    n = name.lower()
    # Deletes are destructive → always a mutation, even if oddly named.
    if n.endswith("_delete"):
        return False
    # A read-verb prefix means the operation READS whatever HTTP method it uses — ~250 getX/listX
    # endpoints are POST/PUT because they carry a complex filter body (e.g. getAllUserDetails_put,
    # getUserAppRoleById_post). Classifying these as mutations wrongly withheld reads from everyone
    # under C9 strict. (The MW registry's per-endpoint operationType is the authoritative upgrade.)
    if any(n.startswith(v) for v in _READ_VERBS):
        return True
    if n.endswith("_get"):
        return True
    # _put / _post / _patch with no read verb (create/update/save/add/remove/…) → mutation.
    return False


def is_mutation(name: str) -> bool:
    """A tool that changes state (create/update/delete/activate/…). These must be
    confirmed by the user before execution — the inverse of the read-only set."""
    return not _is_read_only(name)


# ── Execution-authorization gate (deterministic, fail-closed, model-independent) ──────
# A state-changing call MUST carry its critical TARGET id(s), resolved by execute() above
# from the user's own data (an exactly-one match) — never empty, ambiguous, or model-
# invented. authorize_execution() asserts that at the single execution choke point and the
# call is BLOCKED + audited (tool_call_denied) when it isn't, so a bad call is gated and
# traced IRRESPECTIVE of the model. This does NOT re-implement RBAC — the MW remains the
# single authority for "may this user do it"; here we only validate the agent-owned call
# integrity (correct, resolved intent) the MW structurally cannot see.
_MUTATION_REQUIRED_IDS: dict[str, tuple[str, ...]] = {
    "deleteUserApplicationRoleById_delete":  ("userApplicationRoleId",),
    "deleteUserApplicationById_delete":      ("userApplicationId",),
    "deleteUserApplicationRolesById_delete": ("userApplicationRoleIds",),
    "createUserApplicationAndRole_post":     ("userId", "applicationId", "applicationRoleId"),
    "createUserApplicationRole_post":        ("userId", "applicationId", "applicationRoleId"),
    "createDataCalls_post":                  ("fundGroupId",),
}


def _is_resolved(v: Any) -> bool:
    """True when v is a real, non-empty id (or a list with at least one real id)."""
    if v is None:
        return False
    if isinstance(v, (list, tuple, set)):
        return any(_is_resolved(x) for x in v)
    return str(v).strip().lower() not in ("", "none", "null", "0")


def authorize_execution(tool_name: str, arguments: dict[str, Any]) -> str | None:
    """Return a denial REASON when a call must be BLOCKED at execution, else None.

    Asserts only agent-owned call-integrity invariants: a state-changing tool must have its
    declared critical target id(s) resolved to real values. RBAC is NOT checked here (the MW
    owns it). A non-mutation, or a mutation with no declared critical id, is never blocked."""
    if not is_mutation(tool_name):
        return None
    req = _MUTATION_REQUIRED_IDS.get(tool_name)
    if not req:
        return None
    missing = [k for k in req if not _is_resolved(arguments.get(k))]
    if missing:
        return (f"unresolved_target: {tool_name} needs resolved {', '.join(req)} — "
                f"missing/empty: {', '.join(missing)}")
    return None


def _log_schema_cost(schemas: list[dict[str, Any]], total: int) -> list[dict[str, Any]]:
    """Log what the tool schemas actually cost in prompt tokens, and name the worst
    offender. Prompt-processing dominates latency on CPU (~25 tok/s), and Ollama
    silently context-shifts when prompt+reply exceed num_ctx — both are invisible
    without this. ~4 chars/token is close enough to spot a 1000-token schema.
    """
    import json

    if not schemas:
        return schemas
    sizes = sorted(
        ((s.get("function", {}).get("name", "?"), len(json.dumps(s)) // 4) for s in schemas),
        key=lambda kv: kv[1],
        reverse=True,
    )
    approx = sum(n for _, n in sizes)
    worst = ", ".join(f"{name}={tok}tok" for name, tok in sizes[:3])
    # Log the FULL selected set — without it you can't tell whether RAG actually
    # surfaced the tool the query needs (the difference between "model won't call"
    # and "right tool never offered").
    selected = [s.get("function", {}).get("name", "?") for s in schemas]
    log.bind(
        func="select_tools", tools=len(schemas), approx_tool_tokens=approx, selected=selected
    ).info(
        f"tool schemas: {len(schemas)}/{total} tools ≈{approx} tokens (largest: {worst}) "
        f"| num_ctx={cfg.LLM_NUM_CTX} | selected={selected}"
    )
    return schemas


class ToolRegistry:
    def __init__(self) -> None:
        self._cache: list[Tool] = []
        self._loaded_at: float = 0.0

    # ── Public API ────────────────────────────────────────────────────────────

    async def get_tools(
        self, force_refresh: bool = False, request_headers: dict[str, str] | None = None
    ) -> list[Tool]:
        if force_refresh or self._is_stale():
            await self._refresh(request_headers)
        return self._cache

    async def get_tool(self, name: str) -> Tool | None:
        tools = await self.get_tools()
        return next((t for t in tools if t.name == name), None)

    async def as_tools(self, request_headers: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """Convert tool list to OpenAI function-calling schema (used by OLLAMA).

        `request_headers` carries the caller's X-INT-TKN so the MCP tool-listing call
        is authenticated the same way execution is (discovery needs a valid token too).
        """
        tools = await self.get_tools(request_headers=request_headers)
        return [_to_tool_schema(t) for t in tools]

    async def select_tools(
        self, query: str, request_headers: dict[str, str] | None = None,
        extra: list[str] | None = None, only: list[str] | None = None,
        slim: dict[str, dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Return OpenAI schemas for only the tools relevant to `query` (tool-RAG).
        Falls back to ALL tools when: the flag is off, the catalog is small
        (≤ TOOL_RAG_MIN_TOOLS), or retrieval fails — so it never breaks chat.

        `only` narrows the offered set to exactly those tool names (used when a mutation
        skill is active: hiding the read tools stops a weaker model from looking data up
        and then declining the action — the id lookups it needs still run server-side)."""
        tools = await self.get_tools(request_headers=request_headers)
        await self._assertion_shadow(request_headers)   # F1: log self-asserted vs real app/role
        total_all = len(tools)
        if only:
            keep = set(only)
            picked = [t for t in tools if t.name in keep]
            if picked:
                schemas = [_to_tool_schema(t) for t in picked]
                _apply_slim(schemas, slim)
                schemas = self._role_scope_shadow(schemas, request_headers)  # C9 capability scoping
                return _log_schema_cost(schemas, len(tools))
        if runtime_config.get_bool("CHATBOT_READ_ONLY"):
            # Never OFFER mutations to the model — it can't call what it can't see.
            tools = [t for t in tools if _is_read_only(t.name)]
            if len(tools) != total_all:
                log.bind(func="select_tools", read_only=True, kept=len(tools), total=total_all).info(
                    f"read-only: offering {len(tools)}/{total_all} tools (mutations withheld)"
                )
        if not runtime_config.get_bool("TOOL_RAG_ENABLED") or len(tools) <= cfg.TOOL_RAG_MIN_TOOLS:
            schemas = await self._scope_schemas([_to_tool_schema(t) for t in tools], request_headers)
            return _log_schema_cost(schemas, len(tools))
        names = await tool_index.search(query, runtime_config.get_int("TOOL_RAG_TOP_K"))
        if not names:
            return await self._scope_schemas([_to_tool_schema(t) for t in tools], request_headers)
        # Always offer the resolver tools (id lookups) + any per-call extras (an active
        # skill's backing tool) so name→id chains and actions never break for lack of the
        # tool being retrieved. De-duped, appended after the RAG hits.
        pinned = [p.strip() for p in (cfg.TOOL_RAG_PINNED or "").split(",") if p.strip()]
        for p in pinned + list(extra or []):
            if p not in names:
                names.append(p)
        by_name = {t.name: t for t in tools}
        picked = [by_name[n] for n in names if n in by_name] or tools
        schemas = await self._scope_schemas([_to_tool_schema(t) for t in picked], request_headers)
        return _log_schema_cost(schemas, len(tools))

    async def _app_map(self, request_headers: dict[str, str] | None) -> dict[str, Any]:
        """Cached {code|name|shortCode (lower) → applicationId} from getAllApplications_get."""
        import time as _t
        now = _t.monotonic()
        cache = _APP_MAP_CACHE
        if cache["map"] is not None and (now - cache["ts"]) < _APP_MAP_TTL:
            return cache["map"]
        amap: dict[str, Any] = {}
        try:
            # Reuse execute() so the JSON-RPC/envelope normalization is shared. Safe from
            # recursion: getAllApplications_get carries no applicationId to resolve.
            res = await self.execute("getAllApplications_get", {}, request_headers)
            out = res.output if res.success else None
            data = out.get("data") if isinstance(out, dict) else out
            for a in (data or []):
                if not isinstance(a, dict):
                    continue
                aid = a.get("applicationId")
                if aid in (None, ""):
                    continue
                for key in (a.get("applicationCode"), a.get("applicationName"), a.get("applicationShortCode")):
                    if key:
                        amap[str(key).strip().lower()] = aid
        except Exception as exc:  # noqa: BLE001 — resolution is best-effort; never break the call
            log.bind(func="app_map").warning(f"app map load failed: {exc}")
        cache["map"], cache["ts"] = amap, now
        return amap

    # ── App-scoped tool offering ──────────────────────────────────────────────────────────────
    async def _mw_config_map(self, request_headers: dict[str, str] | None) -> dict[str, str]:
        """Cached {str(applicationId) → serviceCode} from getAllMwConfigs_post (AppsMwConfigsV) —
        the app→module map. Best-effort; {} on failure so scoping fails open."""
        now = time.monotonic()
        cache = _MWCFG_CACHE
        if cache["map"] is not None and (now - cache["ts"]) < _APP_MAP_TTL:
            return cache["map"]
        amap: dict[str, str] = {}
        try:
            res = await self.execute("getAllMwConfigs_post", {}, request_headers)
            out = res.output if res.success else None
            data = out.get("data") if isinstance(out, dict) else out
            for r in (data or []):
                if not isinstance(r, dict):
                    continue
                aid, sc = r.get("applicationId"), r.get("serviceCode")
                if aid not in (None, "") and sc and str(r.get("isActive", "Y")).upper() != "N":
                    amap[str(aid)] = str(sc).strip()
        except Exception as exc:  # noqa: BLE001 — best-effort; scoping fails open
            log.bind(func="mw_config_map").warning(f"mw config map load failed: {exc}")
        cache["map"], cache["ts"] = amap, now
        return amap

    async def _tool_service_map(self, request_headers: dict[str, str] | None) -> dict[str, str]:
        """Cached {toolName → serviceCode} for EVERY module. Built from the MCP: enumerate modules
        via /mcp/tools/services (serviceCode + toolCount), then fetch each module's tool NAMES via
        /mcp/tools/names/{serviceCode} (fanned out in parallel). {} on failure so scoping fails
        open."""
        import asyncio
        now = time.monotonic()
        cache = _TOOLSVC_CACHE
        if cache["map"] is not None and (now - cache["ts"]) < _APP_MAP_TTL:
            return cache["map"]
        inv: dict[str, str] = {}
        try:
            summary = await mcp_client.service_tool_summary(request_headers)
            codes = [str(item.get("serviceCode")).strip() for item in (summary or [])
                     if isinstance(item, dict) and item.get("serviceCode")]
            if codes:
                lists = await asyncio.gather(
                    *[mcp_client.tool_names_for_service(sc, request_headers) for sc in codes],
                    return_exceptions=True)
                for sc, names in zip(codes, lists):
                    if isinstance(names, list):
                        for nm in names:
                            if nm:
                                inv[str(nm)] = sc
        except Exception as exc:  # noqa: BLE001
            log.bind(func="tool_service_map").warning(f"tool service map load failed: {exc}")
        cache["map"], cache["ts"] = inv, now
        return inv

    async def _allowed_services(self, request_headers: dict[str, str] | None) -> set[str] | None:
        """Service codes whose tools may be offered in the current app context: the current app's
        module + administration + reporting. Returns None to signal DO-NOT-SCOPE (fail open) — when
        there's no current app, or the current app's module can't be resolved — so the app's own
        tools can never be withheld by a partial map."""
        from ..services import ecosystem as eco   # lazy: avoid import cycle
        code = eco.selected_app_code(request_headers)
        if not code:
            return None                            # no app context (platform/landing) → no restriction
        appmap = await self._app_map(request_headers)        # code/name/short(lower) → appId
        mwmap = await self._mw_config_map(request_headers)   # str(appId) → serviceCode
        cur_id = appmap.get(code.strip().lower())
        cur_svc = mwmap.get(str(cur_id)) if cur_id is not None else None
        if not cur_svc:
            return None                            # current module unknown → fail open, never over-restrict
        allowed = {cur_svc}
        for plat in ("administration", "reporting"):          # cross-cutting modules, always allowed
            pid = appmap.get(plat)
            if pid is not None and mwmap.get(str(pid)):
                allowed.add(mwmap[str(pid)])
        for sc in set(mwmap.values()):                        # name-convention safety net for admin/reporting
            s = sc.lower()
            if "administration" in s or "reporting" in s or s.startswith("admin"):
                allowed.add(sc)
        return allowed

    async def _exec_authz(self, tool_name: str, request_headers: dict[str, str] | None) -> str | None:
        """C3 execute-time capability authorization (fail-closed) — the execute-time twin of C9's
        offer-time scoping, so a write the model calls that was never OFFERED (the never-empty
        fallback, history replay, a jailbreak) is still stopped. Only MUTATIONS are gated: reads are
        open (the MW scopes rows), and gating reads would recurse through caller_access's own read.
        Decides on the caller's AUTHORITATIVE role (F1). MODE (`AGENT_EXEC_AUTHZ_MODE`): shadow
        (default — log would-block, do NOT deny) / strict (block + audit) / off. Fail-open on any
        error. Returns a deny reason ONLY in strict mode (→ execute() blocks + audits); else None."""
        mode = (runtime_config.get_str("AGENT_EXEC_AUTHZ_MODE") or "shadow").strip().lower()
        if mode not in ("shadow", "strict"):       # off / unset-to-off → no-op
            return None
        if not is_mutation(tool_name):             # reads open; also avoids caller_access recursion
            return None
        try:
            from ..services import identity as idn
            from . import role_policy as rp
            tool = await self.get_tool(tool_name)
            if tool is None:
                return None                         # unknown tool meta → fail-open
            acc = await idn.caller_access(request_headers)
            roleset, src = idn.authoritative_roleset(request_headers, acc)
            tier = rp.max_tier(roleset)
            allow, reason = rp.capability_decision_tier(
                tool.risk_level, True, (tool.raw or {}).get("sourceModule"), tier)
            if allow:
                return None
            M.exec_authz_total.labels(mode).inc()
            if mode == "shadow":
                log.bind(func="exec_authz", mode=mode, tool=tool_name, tier=tier,
                         role_source=src, reason=reason, severity="medium").info(
                    f"exec-authz[shadow]: {tool_name} would be blocked for tier '{tier}' ({reason})")
                _risk_note(request_headers, "capability_would_block", tool_name)
                return None
            return reason                           # strict → execute() blocks + audits
        except Exception as exc:  # noqa: BLE001 — authz must never break execution on error
            log.bind(func="exec_authz").warning(f"exec authz failed (open): {exc}")
            return None

    async def _assertion_shadow(self, request_headers: dict[str, str] | None) -> None:
        """F1 shadow: compare the widget's self-asserted selected app/role against the caller's
        REAL access from the MW (getActiveUserAppRolesByUserId), and LOG mismatches — the data that
        justifies making role/app authoritative (C9 strict / C3 enforce on the real roles, not the
        header). Pure observation; never raises; cached per caller so it is ~one MW call / 60s."""
        if (runtime_config.get_str("AGENT_IDENTITY_SHADOW") or "shadow").strip().lower() == "off":
            return
        try:
            from ..services import identity as idn
            acc = await idn.caller_access(request_headers)
            _caller_access_ctx.set(acc)   # hand it to the sync C9 policy (same task)
            if not acc.resolved:
                return  # MW lookup failed → nothing verified (fail-open)
            chk = idn.check_assertions(request_headers, acc)
            if not chk.mismatch:
                return
            kind = "app" if (chk.app_asserted and not chk.app_ok) else "role"
            M.identity_assertion_mismatch.labels(kind).inc()
            log.bind(func="identity_shadow", kind=kind,
                     app_asserted=chk.app_asserted, app_ok=chk.app_ok,
                     role_asserted=chk.role_asserted, role_ok=chk.role_ok,
                     effective_roles=list(chk.effective_roles)[:8],
                     caller_apps=len(acc.apps()), severity="medium").info(
                f"identity-shadow: self-asserted {kind} not in caller's real access "
                f"(app={chk.app_asserted!r} ok={chk.app_ok}; role={chk.role_asserted!r} ok={chk.role_ok})")
            _risk_note(request_headers, "identity_mismatch", kind)
        except Exception as exc:  # noqa: BLE001 — identity shadow must never break chat
            log.bind(func="identity_shadow").warning(f"identity shadow failed (open): {exc}")

    def _role_scope_shadow(
        self, schemas: list[dict[str, Any]], request_headers: dict[str, str] | None
    ) -> list[dict[str, Any]]:
        """C9 offer-time capability (role/privilege) scoping — the agent is the capability-level
        PEP for its own tool path. MODE (runtime_config `AGENT_ROLE_SCOPE_MODE`):
          • 'shadow' (default) — LOG the tools the capability policy would withhold for the
            caller's role, but offer everything unchanged (collect data, enforce nothing).
          • 'strict' — actually withhold them (never emptying the offered set).
          • 'off' — no-op.
        Independent of app (module) scoping. Never raises — scoping must not break chat."""
        raw = (runtime_config.get_str("AGENT_ROLE_SCOPE_MODE") or "").strip().lower()
        mode = raw if raw in ("shadow", "strict", "off") else "shadow"  # unset/"none" → shadow
        if mode == "off" or not schemas:
            return schemas
        try:
            from ..services import ecosystem as eco
            from ..services import identity as idn
            from . import role_policy as rp
            from . import role_scope_stats as rss
            asserted_tier = rp.role_tier(eco.selected_role(request_headers) or "")
            # F1: decide on the caller's AUTHORITATIVE tier when their real MW access resolved
            # (honor a verified selected role; else use their real roles) — else the asserted header.
            acc = _caller_access_ctx.get()
            if acc is not None:
                roleset, src = idn.authoritative_roleset(request_headers, acc)
                tier = rp.max_tier(roleset)
            else:
                tier, src = asserted_tier, "asserted"
            meta = {t.name: t for t in self._cache}
            would_deny: list[str] = []
            deny_modules: list[str] = []
            for s in schemas:
                name = (s.get("function", {}) or {}).get("name", "")
                t = meta.get(name)
                if not t:
                    continue  # unknown tool meta → keep (fail-open)
                mod = (t.raw or {}).get("sourceModule")
                allow, _reason = rp.capability_decision_tier(
                    t.risk_level, is_mutation(name), mod, tier)
                if not allow:
                    would_deny.append(name)
                    deny_modules.append((mod or "").upper())
            rss.stats.record(mode, tier, len(schemas), would_deny, deny_modules)
            if would_deny:
                M.tool_role_scope.labels(mode).inc(len(would_deny))
                log.bind(func="role_scope", mode=mode, role_tier=tier, role_source=src,
                         asserted_tier=asserted_tier, would_deny=len(would_deny),
                         offered=len(schemas), sample=would_deny[:12]).info(
                    f"role-scope[{mode}]: {len(would_deny)}/{len(schemas)} offered tools fail the "
                    f"capability policy for tier '{tier}' (source={src}, asserted={asserted_tier})")
            if mode == "strict" and would_deny:
                deny = set(would_deny)
                kept = [s for s in schemas
                        if (s.get("function", {}) or {}).get("name", "") not in deny]
                return kept or schemas   # never empty — belt-and-suspenders
            return schemas               # shadow: offer unchanged
        except Exception as exc:  # noqa: BLE001 — scoping must never break chat
            log.bind(func="role_scope").warning(f"role scoping failed (open): {exc}")
            return schemas

    async def _scope_schemas(self, schemas: list[dict[str, Any]],
                             request_headers: dict[str, str] | None) -> list[dict[str, Any]]:
        """Withhold schemas for tools KNOWN to belong to ANOTHER module. Allow-unknown + fail-open:
        a tool whose module we can't identify, or when the current module can't be resolved, is
        kept — so the current app's, administration's and reporting's tools are never withheld."""
        schemas = self._role_scope_shadow(schemas, request_headers)  # C9 capability scoping (own flag)
        if not runtime_config.get_bool("AGENT_TOOL_APP_SCOPING"):
            return schemas
        try:
            allowed = await self._allowed_services(request_headers)
            if not allowed:
                # No current-app module resolved (no X-Selected-App, or getAllMwConfigs empty) →
                # fail open. Logged so a turn that SHOULD be scoped but isn't is diagnosable.
                from ..services import ecosystem as eco
                log.bind(func="scope_tools", engaged=False, reason="no-current-module",
                         selected_app=eco.selected_app_code(request_headers) or "").info(
                    "app-scoping: fail-open (no current-app module resolved)")
                return schemas
            svc = await self._tool_service_map(request_headers)
            if not svc:
                log.bind(func="scope_tools", engaged=False, reason="empty-service-map",
                         allowed=sorted(allowed)).info(
                    "app-scoping: fail-open (empty tool→service map)")
                return schemas
            kept, dropped_names = [], []
            for s in schemas:
                name = (s.get("function", {}) or {}).get("name", "")
                owner = svc.get(name)
                if not owner or owner in allowed:  # unknown/empty module or allowed module → keep
                    kept.append(s)
                else:
                    dropped_names.append(name)     # known OTHER module → withhold
            log.bind(func="scope_tools", engaged=True, kept=len(kept), dropped=len(dropped_names),
                     allowed=sorted(allowed), mapped=len(svc),
                     withheld=dropped_names[:12]).info(
                f"app-scoping: engaged — {len(kept)} kept, {len(dropped_names)} withheld "
                f"(allowed={sorted(allowed)})")
            return kept or schemas                 # never empty (belt-and-suspenders)
        except Exception as exc:  # noqa: BLE001 — scoping must never break chat
            log.bind(func="scope_tools").warning(f"tool scoping failed (open): {exc}")
            return schemas

    async def _named_map(
        self, cache: dict[str, Any], tool: str, key_fields: tuple[str, ...],
        id_field: str, request_headers: dict[str, str] | None,
    ) -> dict[str, Any]:
        """Cached {name|code (lower) → id} from a list tool, for name→id skill resolvers."""
        import time as _t
        now = _t.monotonic()
        if cache["map"] is not None and (now - cache["ts"]) < _APP_MAP_TTL:
            return cache["map"]
        amap: dict[str, Any] = {}
        try:
            res = await self.execute(tool, {}, request_headers)
            out = res.output if res.success else None
            data = out.get("data") if isinstance(out, dict) else out
            for r in (data or []):
                if not isinstance(r, dict):
                    continue
                rid = r.get(id_field)
                if rid in (None, ""):
                    continue
                for kf in key_fields:
                    v = r.get(kf)
                    if v:
                        amap[str(v).strip().lower()] = rid
        except Exception as exc:  # noqa: BLE001 — resolution is best-effort
            log.bind(func="named_map", tool=tool).warning(f"map load failed: {exc}")
        cache["map"], cache["ts"] = amap, now
        return amap

    async def _resolve_named_id(
        self, arguments: dict[str, Any], field: str, cache: dict[str, Any],
        tool: str, key_fields: tuple[str, ...], id_field: str,
        request_headers: dict[str, str] | None,
    ) -> None:
        """If arguments[field] is a name/code (non-numeric), replace it with the numeric id."""
        val = arguments.get(field)
        if val is None or str(val).strip() == "" or str(val).strip().isdigit():
            return
        resolved = (await self._named_map(cache, tool, key_fields, id_field, request_headers)).get(
            str(val).strip().lower())
        if resolved is not None:
            log.bind(func="resolve_named", field=field, frm=str(val), to=str(resolved)).info(
                f"resolved {field} '{val}' → {resolved}")
            arguments[field] = resolved

    async def _resolve_application_id(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """If applicationId is a non-numeric code/name, replace it with the numeric id."""
        val = arguments.get("applicationId")
        if val is None or str(val).strip() == "" or str(val).strip().isdigit():
            return
        resolved = (await self._app_map(request_headers)).get(str(val).strip().lower())
        if resolved is not None:
            log.bind(func="resolve_app_id", frm=str(val), to=str(resolved)).info(
                f"resolved applicationId '{val}' → {resolved}"
            )
            arguments["applicationId"] = resolved

    async def _resolve_user_id(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Resolve a userId given as a username (or in a userName field) to the numeric id,
        so assignment tools can be driven by name."""
        val = arguments.get("userId")
        name = None
        if val is not None and str(val).strip() and not str(val).strip().isdigit():
            name = str(val).strip()
        elif not str(val or "").strip():
            for k in ("userName", "username"):
                if str(arguments.get(k) or "").strip():
                    name = str(arguments[k]).strip()
                    break
        if not name:
            return
        try:
            res = await self.execute("getUserByUserName_get", {"userName": name}, request_headers)
            data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
            if isinstance(data, list):
                data = data[0] if data else None
            uid = (data or {}).get("id") or (data or {}).get("userId")
            if uid is not None:
                arguments["userId"] = uid
                log.bind(func="resolve_user_id", frm=name, to=str(uid)).info(
                    f"resolved userId '{name}' → {uid}"
                )
        except Exception:  # noqa: BLE001 — resolution is best-effort
            pass

    async def _resolve_role_id(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Resolve an applicationRoleId given as a role NAME to its numeric id, using the
        already-resolved applicationId's role list."""
        val = arguments.get("applicationRoleId")
        if val is None or not str(val).strip() or str(val).strip().isdigit():
            return
        want = _norm_label(val)          # match display name OR code ("SUPER_ADMIN" == "Super Admin")
        app_id = arguments.get("applicationId")
        if not str(app_id or "").strip() or not str(app_id).strip().isdigit():
            return
        try:
            res = await self.execute("getApplicationRolesByAppId_get", {"applicationId": app_id}, request_headers)
            data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
            if isinstance(data, list):
                for r in data:
                    cands = [_norm_label(r.get("roleName")), _norm_label(r.get("role")),
                             _norm_label(r.get("name")), _norm_label(r.get("roleCode"))]
                    if any(c and (c == want or want in c or c in want) for c in cands):
                        rid = r.get("applicationRoleId") or r.get("id") or r.get("roleId")
                        if rid is not None:
                            arguments["applicationRoleId"] = rid
                            log.bind(func="resolve_role_id", frm=str(val), to=str(rid)).info(
                                f"resolved role '{val}' → {rid}"
                            )
                            return
        except Exception:  # noqa: BLE001
            pass

    async def _resolve_user_app_role_id(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Un-assign is driven by NAMES (user + application + role), but the delete tool keys
        off the assignment's join-row id (userApplicationRoleId). Find that exact row in the
        user's assignments and set the id, dropping the helper name fields so the delete call
        carries only the id. No match → leave it (the tool then reports nothing to remove)."""
        if str(arguments.get("userApplicationRoleId") or "").strip().isdigit():
            return
        user = str(arguments.get("userName") or arguments.get("userId") or "").strip()
        role = str(arguments.get("applicationRoleId") or arguments.get("roleName") or "").strip()
        await self._resolve_application_id(arguments, request_headers)   # application name → id
        app = str(arguments.get("applicationId") or "").strip()
        helpers = ("userName", "username", "userId", "applicationId", "applicationRoleId", "roleName")
        if not (user and role):
            for k in helpers:
                arguments.pop(k, None)
            return
        found = None
        try:
            res = await self.execute("getAllUserApplicationRoles_post", {"userName": user}, request_headers)
            data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
            for r in (data or []):
                if not isinstance(r, dict):
                    continue
                if str(r.get("userName") or "").strip().lower() != user.lower():
                    continue
                if app and str(r.get("applicationId") or "") != app:
                    continue
                want = _norm_label(role)
                cands = [_norm_label(r.get("roleName")), _norm_label(r.get("role"))]
                if any(c and (c == want or want in c or c in want) for c in cands):
                    found = r.get("userApplicationRoleId")
                    break
        except Exception:  # noqa: BLE001 — best-effort
            found = None
        for k in helpers:
            arguments.pop(k, None)
        if found is not None:
            arguments["userApplicationRoleId"] = found
            log.bind(func="resolve_uar_id", user=user, role=role, to=str(found)).info(
                f"resolved un-assign {user}/{role} → userApplicationRoleId {found}")

    async def _resolve_user_application_role_ids(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Removing a whole application means clearing its child roles FIRST (FK order). Given
        (user + application) names, collect ALL of that user's role join-ids for the app and
        set them as the userApplicationRoleIds array; drop helper name fields."""
        if isinstance(arguments.get("userApplicationRoleIds"), list) and arguments["userApplicationRoleIds"]:
            return
        user = str(arguments.get("userName") or arguments.get("userId") or "").strip()
        await self._resolve_application_id(arguments, request_headers)
        app = str(arguments.get("applicationId") or "").strip()
        ids: list[Any] = []
        if user:
            try:
                res = await self.execute("getAllUserApplicationRoles_post", {"userName": user}, request_headers)
                data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
                for r in (data or []):
                    if not isinstance(r, dict):
                        continue
                    if str(r.get("userName") or "").strip().lower() != user.lower():
                        continue
                    if app and str(r.get("applicationId") or "") != app:
                        continue
                    uar = r.get("userApplicationRoleId")
                    if uar is not None:
                        ids.append(uar)
            except Exception:  # noqa: BLE001
                ids = []
        for k in ("userName", "username", "userId", "applicationId", "applicationRoleId", "roleName"):
            arguments.pop(k, None)
        arguments["userApplicationRoleIds"] = ids
        log.bind(func="resolve_uar_ids", count=len(ids)).info(
            f"resolved remove-application child roles → {len(ids)} userApplicationRoleIds")

    async def _resolve_edit_user_app_role(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Edit one assignment (make default / enable / disable / favourite) via read-modify-
        write: the tool is a full-row PUT, so find the (user + application + role) row, copy all
        its fields, flip only the flag the `action` names, and replace the args with that body."""
        user = str(arguments.get("userName") or arguments.get("userId") or "").strip()
        role = str(arguments.get("applicationRoleId") or arguments.get("roleName") or "").strip()
        action = _norm_label(arguments.get("action"))
        await self._resolve_application_id(arguments, request_headers)
        app = str(arguments.get("applicationId") or "").strip()
        row = None
        if user and role:
            try:
                res = await self.execute("getAllUserApplicationRoles_post", {"userName": user}, request_headers)
                data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
                want = _norm_label(role)
                for r in (data or []):
                    if not isinstance(r, dict) or str(r.get("userName") or "").strip().lower() != user.lower():
                        continue
                    if app and str(r.get("applicationId") or "") != app:
                        continue
                    cands = [_norm_label(r.get("roleName")), _norm_label(r.get("role"))]
                    if any(c and (c == want or want in c or c in want) for c in cands):
                        row = r
                        break
            except Exception:  # noqa: BLE001
                row = None
        if not row:
            return   # nothing matched → leave args; the PUT will no-op/error and confirm shows it
        body = {
            "userApplicationRoleId": row.get("userApplicationRoleId"),
            "applicationRoleId": row.get("applicationRoleId"),
            "userId": row.get("userId"),
            "applicationId": row.get("applicationId"),
            "enabled": row.get("enabled") or "Y",
            "isDefault": row.get("isDefault") or "N",
            "isFavourite": row.get("isFavourite") or "N",
            "versionNumber": row.get("versionNumber") or 0,
            "displayOrder": row.get("displayOrder") or 1,
            "startDate": row.get("startDate") or "",
            "endDate": row.get("endDate") or "",
            "clientId": row.get("clientId") or "",
        }
        if action in ("make default", "default", "set default", "set as default"):
            body["isDefault"] = "Y"
        elif action in ("enable", "activate"):
            body["enabled"] = "Y"
        elif action in ("disable", "deactivate"):
            body["enabled"] = "N"
        elif action in ("favourite", "favorite", "make favourite", "favourite it"):
            body["isFavourite"] = "Y"
        elif action in ("unfavourite", "unfavorite", "remove favourite"):
            body["isFavourite"] = "N"
        arguments.clear()
        arguments.update(body)
        log.bind(func="resolve_edit_uar", action=action, uar=str(body["userApplicationRoleId"])).info(
            f"edit assignment {body['userApplicationRoleId']} action={action}")

    async def _resolve_change_role(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Change a user's role in an application (driven by NAMES): find the user's CURRENT
        assignment row for (user, application), then PUT the full row with applicationRoleId swapped
        to the NEW role's id. The PUT is a full-row replace, so copy every field and change only the
        role. FAIL-SAFE: only produces a valid body when EXACTLY ONE current assignment matches and
        the new role resolves — 0 matches (user has no role there), >1 (ambiguous: multiple current
        roles) or an unresolvable new role leaves no userApplicationRoleId, so the confirm step / PUT
        reports the problem instead of mutating the wrong assignment."""
        user = str(arguments.get("userName") or arguments.get("userId") or "").strip()
        new_role = str(arguments.get("applicationRoleId") or arguments.get("roleName") or "").strip()
        from_role = str(arguments.get("fromRole") or arguments.get("currentRole") or "").strip()
        await self._resolve_application_id(arguments, request_headers)       # app name → id
        app = str(arguments.get("applicationId") or "").strip()
        helpers = ("userName", "username", "userId", "roleName", "action", "fromRole", "currentRole")
        if not (user and new_role and app):
            for k in helpers:
                arguments.pop(k, None)
            return
        # The user's CURRENT assignment rows in this application.
        rows: list[dict] = []
        try:
            res = await self.execute("getAllUserApplicationRoles_post", {"userName": user}, request_headers)
            data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
            for r in (data or []):
                if (isinstance(r, dict)
                        and str(r.get("userName") or "").strip().lower() == user.lower()
                        and str(r.get("applicationId") or "") == app):
                    rows.append(r)
        except Exception:  # noqa: BLE001 — best-effort
            rows = []
        # Disambiguate a multi-role user by the CURRENT role, when the caller named it
        # ("change X's <fromRole> role to <newRole>").
        if from_role and len(rows) > 1:
            want = _norm_label(from_role)
            rows = [r for r in rows
                    if any(c and (c == want or want in c or c in want)
                           for c in (_norm_label(r.get("roleName")), _norm_label(r.get("role"))))]
        # Resolve the NEW role NAME → id against this application's role list.
        await self._resolve_role_id(arguments, request_headers)
        new_role_id = arguments.get("applicationRoleId")
        if len(rows) != 1 or not str(new_role_id or "").strip().isdigit():
            # none / ambiguous / unresolved new role → fail safe (no userApplicationRoleId set).
            for k in helpers:
                arguments.pop(k, None)
            log.bind(func="resolve_change_role", user=user, app=app, matches=len(rows),
                     new_role=str(new_role)).info(
                "change-role not applied (0/ambiguous match or unresolved role) — left for confirm/PUT to report")
            return
        row = rows[0]
        body = {
            "userApplicationRoleId": row.get("userApplicationRoleId"),
            "applicationRoleId": new_role_id,               # the CHANGE
            "userId": row.get("userId"),
            "applicationId": row.get("applicationId"),
            "enabled": row.get("enabled") or "Y",
            "isDefault": row.get("isDefault") or "N",
            "isFavourite": row.get("isFavourite") or "N",
            "versionNumber": row.get("versionNumber") or 0,
            "displayOrder": row.get("displayOrder") or 1,
            "startDate": row.get("startDate") or "",
            "endDate": row.get("endDate") or "",
            "clientId": row.get("clientId") or "",
        }
        arguments.clear()
        arguments.update(body)
        log.bind(func="resolve_change_role", user=user, to_role=str(new_role_id),
                 uar=str(body["userApplicationRoleId"])).info(
            f"change role for uar {body['userApplicationRoleId']} → applicationRoleId {new_role_id}")

    async def _resolve_user_application_id(
        self, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Remove-whole-application is driven by (user + application) NAMES, but the delete tool
        keys off the user↔application join id (userApplicationId). Resolve user→id and app→id,
        find that user's row for the application, set userApplicationId, drop helper fields."""
        if str(arguments.get("userApplicationId") or "").strip().isdigit():
            return
        await self._resolve_user_id(arguments, request_headers)          # userName → userId
        await self._resolve_application_id(arguments, request_headers)   # app name → applicationId
        uid = str(arguments.get("userId") or "").strip()
        app = str(arguments.get("applicationId") or "").strip()
        helpers = ("userName", "username", "userId", "applicationId", "applicationRoleId", "roleName")
        found = None
        if uid.isdigit() and app:
            try:
                res = await self.execute("getUserAppsByUserId_get", {"userId": uid}, request_headers)
                data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
                for r in (data or []):
                    if isinstance(r, dict) and str(r.get("applicationId") or "") == app:
                        found = r.get("userApplicationId")
                        break
            except Exception:  # noqa: BLE001
                found = None
        for k in helpers:
            arguments.pop(k, None)
        if found is not None:
            arguments["userApplicationId"] = found
            log.bind(func="resolve_ua_id", to=str(found)).info(
                f"resolved remove-application → userApplicationId {found}")

    @staticmethod
    def _caller_user_id(request_headers: dict[str, str] | None) -> str | None:
        """The current user's id from the caller/forwarded JWT (sub claim)."""
        if not request_headers:
            return None
        auth = None
        for k in ("Authorization", "authorization", cfg.GC_INTERNAL_HEADER):
            v = request_headers.get(k)
            if v:
                auth = v
                break
        if not auth:
            return None
        raw = auth.split(" ", 1)[1] if auth.lower().startswith("bearer ") else auth
        try:
            import jwt as _jwt
            claims = _jwt.decode(raw, options={"verify_signature": False})
            return claims.get("sub") or claims.get("userId") or claims.get("user_id")
        except Exception:  # noqa: BLE001
            return None

    async def _apply_default_user_scope(
        self, tool_name: str, arguments: dict[str, Any], request_headers: dict[str, str] | None
    ) -> None:
        """Personal-assistant default: a tool that filters by userId, called with no user
        identifier, is scoped to the caller — so 'my apps/roles' means mine, not everyone's."""
        if not cfg.DEFAULT_USER_SCOPE:
            return
        tool = await self.get_tool(tool_name)
        if not tool or not any(p.name.lower() == "userid" for p in tool.parameters):
            return
        if any(str(arguments.get(k) or "").strip() for k in ("userId", "userid", "username", "userName")):
            return  # the model already named a user — respect it
        uid = self._caller_user_id(request_headers)
        if uid:
            arguments["userId"] = uid
            log.bind(func="user_scope", tool=tool_name, userId=str(uid)).info(
                f"scoped {tool_name} to caller userId={uid}"
            )

    async def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        request_headers: dict[str, str] | None = None,
    ) -> ToolResult:
        import time as _time
        # Drop any injected/header params the model may have hallucinated into the args
        # (auth/tracing are provided by request_headers → MCP injects the real values).
        arguments = {k: v for k, v in arguments.items() if k.lower() not in _INJECTED_PARAMS}
        # Deterministic id resolution: models reliably name an application by code/name but
        # not by numeric id. If applicationId is non-numeric, resolve it here so any
        # application-scoped tool works without depending on the model to chain a lookup.
        await self._resolve_application_id(arguments, request_headers)
        # Assignment tools are driven by name → resolve userName/roleName to ids (app id first).
        if tool_name in ("createUserApplicationAndRole_post", "createUserApplicationRole_post"):
            await self._resolve_user_id(arguments, request_headers)
            await self._resolve_role_id(arguments, request_headers)
        # Un-assign a role: (user, application, role) names → the assignment's join-row id.
        if tool_name == "deleteUserApplicationRoleById_delete":
            await self._resolve_user_app_role_id(arguments, request_headers)
        # Remove a whole application from a user: (user, application) names → userApplicationId.
        if tool_name == "deleteUserApplicationById_delete":
            await self._resolve_user_application_id(arguments, request_headers)
        # Clear all of a user's roles for an application (child rows, before the app row).
        if tool_name == "deleteUserApplicationRolesById_delete":
            await self._resolve_user_application_role_ids(arguments, request_headers)
        # updateUserApplicationRoles_put: either CHANGE the role (action=change_role) or edit a
        # flag (default/enable/disable/favourite) — both via read-modify-write of the full row.
        if tool_name == "updateUserApplicationRoles_put" and str(arguments.get("action") or "").strip():
            _act = str(arguments.get("action") or "").strip().lower().replace(" ", "_")
            if _act in ("change_role", "set_role", "switch_role", "update_role", "changerole"):
                await self._resolve_change_role(arguments, request_headers)
            else:
                await self._resolve_edit_user_app_role(arguments, request_headers)
        # Data-call flow: fund group + distribution group driven by name/code.
        if tool_name in ("createDataCalls_post", "updateDataCalls_put"):
            await self._resolve_named_id(arguments, "fundGroupId", _FG_MAP_CACHE,
                "getAllFundGroups_get", ("code", "name"), "fundGroupId", request_headers)
            if not str(arguments.get("startTime") or "").strip():
                import datetime as _dt
                arguments["startTime"] = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if tool_name in ("saveDataCallDistributions_post", "addOrgDistributionGroup_post"):
            await self._resolve_named_id(arguments, "distributionGroupId", _DG_MAP_CACHE,
                "getAllDistributionGroups_get", ("groupcode", "groupname", "groupCode", "groupName"),
                "distributionGroupId", request_headers)
        await self._apply_default_user_scope(tool_name, arguments, request_headers)
        # Skill defaults: fill safe defaults for an action tool's omitted fields.
        from ..services import skills as _skills
        _filled = _skills.apply_defaults(tool_name, arguments)
        if _filled:
            log.bind(func="skill_defaults", tool=tool_name, filled=",".join(_filled)).info(
                f"applied skill defaults on {tool_name}: {_filled}"
            )
        # Lookup QUERIES: a getLookup* call with a lookup NAME ("account category") → its code
        # (USER_ACCOUNT_CATEGORIES); default applicationId to the administration app.
        if tool_name.lower().startswith("getlookup"):
            _lkkey = "lookup" if "lookup" in arguments else ("lookUp" if "lookUp" in arguments else None)
            if _lkkey and arguments.get(_lkkey):
                from ..services import lookups as _lookups
                _lc = await _lookups.resolve_lookup_name(arguments[_lkkey], self.execute, request_headers)
                if _lc and str(_lc) != str(arguments[_lkkey]):
                    log.bind(func="lookup_name", frm=str(arguments[_lkkey]), to=str(_lc)).info(
                        f"resolved lookup '{arguments[_lkkey]}' → {_lc}")
                    arguments[_lkkey] = _lc
            _tool = await self.get_tool(tool_name)
            if _tool and any(p.name.lower() == "applicationid" for p in _tool.parameters) \
                    and not str(arguments.get("applicationId") or "").strip():
                arguments["applicationId"] = cfg.LOOKUP_ADMIN_APP_ID
        # Skill lookups: resolve master-data fields (type/category/status) named by the user
        # to their code, via the ADMINISTRATION-app lookups.
        _sk = _skills.by_tool(tool_name)
        if _sk and _sk.lookups:
            from ..services import lookups as _lookups
            for _fld, _code in _sk.lookups.items():
                _raw = arguments.get(_fld)
                if _raw in (None, ""):
                    continue
                _res = await _lookups.resolve(_code, str(_raw), self.execute, request_headers)
                if _res and str(_res) != str(_raw):
                    log.bind(func="skill_lookup", tool=tool_name, field=_fld,
                             frm=str(_raw), to=str(_res)).info(f"resolved {_fld} '{_raw}' → {_res}")
                    arguments[_fld] = _res
        # ── Execution authorization gate: deterministic, fail-closed, model-independent ──
        # The call has had its target id(s) resolved above; a state change that still lacks a
        # resolved target (ambiguous / underspecified / hallucinated) is BLOCKED here and
        # recorded as a tool_call_denied security event — a bad call never executes, whatever
        # the model proposed. RBAC stays with the MW; this asserts agent-owned call integrity.
        _deny = authorize_execution(tool_name, arguments)
        if _deny:
            M.tool_exec_total.labels(tool_name, "denied").inc()
            log.bind(func="execute_tool", event="tool_call_denied", tool=tool_name,
                     reason=_deny, severity="high").warning(
                f"BLOCKED disallowed tool call {tool_name}: {_deny}")
            _risk_note(request_headers, "integrity_deny", tool_name)
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error=f"blocked: {_deny}",
                duration_ms=0.0,
            )
        # ── C3: execute-time capability authorization (fail-closed; writes only, authoritative role) ──
        # The offer-time scope (C9) can be bypassed — the never-empty fallback, a history replay, a
        # jailbreak — so a write the caller's role may not perform is also stopped at execution.
        _authz = await self._exec_authz(tool_name, request_headers)
        if _authz:
            M.tool_exec_total.labels(tool_name, "denied").inc()
            log.bind(func="execute_tool", event="tool_call_denied", tool=tool_name,
                     reason=f"capability:{_authz}", severity="high").warning(
                f"BLOCKED unauthorized tool call {tool_name}: {_authz}")
            _risk_note(request_headers, "capability_deny", tool_name)
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error="blocked: not permitted for your role",
                duration_ms=0.0,
            )
        start = _time.perf_counter()
        try:
            raw = await mcp_client.execute_tool(tool_name, arguments, request_headers)
            duration_ms = round((_time.perf_counter() - start) * 1000, 1)
            M.tool_exec_total.labels(tool_name, "success").inc()
            M.tool_exec_duration.labels(tool_name).observe(duration_ms / 1000.0)

            # Normalise output — Spring Boot may return {"result": ...} or {"content": [...]}
            output = (
                raw.get("result")
                or raw.get("content")
                or raw.get("output")
                or raw
            )
            # If content is a list of {type, text} blocks, join text parts
            if isinstance(output, list):
                texts = [
                    block.get("text", "")
                    for block in output
                    if isinstance(block, dict) and block.get("type") == "text"
                ]
                output = "\n".join(texts) if texts else str(output)

            # A tool can return HTTP 200 while the ENVELOPE signals a business error
            # ({success:false, statusCode:500, errors:…}). Transport succeeded, so success
            # stays True (the UI/synthesis handle it), but log it as a tool_error so it is
            # visible in /admin/logs + the Activity feed instead of looking like a clean call.
            try:
                from ..services.ui_blocks import _coerce, _envelope_error
                _ee = _envelope_error(_coerce(output))
            except Exception:  # noqa: BLE001
                _ee = None
            if _ee:
                M.tool_exec_total.labels(tool_name, "business_error").inc()
                log.bind(func="execute_tool", event="tool_error", tool=tool_name).warning(
                    f"{tool_name} returned a business error: {str(_ee)[:200]}"
                )
            return ToolResult(
                tool_name=tool_name,
                success=True,
                output=output,
                duration_ms=duration_ms,
            )
        except MCPClientError as exc:
            duration_ms = round((_time.perf_counter() - start) * 1000, 1)
            M.tool_exec_total.labels(tool_name, "error").inc()
            M.tool_exec_duration.labels(tool_name).observe(duration_ms / 1000.0)
            log.bind(func="execute_tool", tool=tool_name).error(
                f"Tool execution failed: {exc}"
            )
            return ToolResult(
                tool_name=tool_name,
                success=False,
                error=str(exc),
                duration_ms=duration_ms,
            )

    def invalidate(self) -> None:
        self._loaded_at = 0.0
        self._cache = []

    # ── Internal ──────────────────────────────────────────────────────────────

    def _is_stale(self) -> bool:
        if not flags.tool_caching_enabled:
            return True
        return (time.time() - self._loaded_at) > cfg.MCP_TOOLS_CACHE_TTL

    async def _refresh(self, request_headers: dict[str, str] | None = None) -> None:
        try:
            raw_tools = await mcp_client.list_tools(request_headers)
            self._cache = [Tool.from_mcp_payload(t) for t in raw_tools]
            self._loaded_at = time.time()
            self._persist_catalog(raw_tools)
            log.bind(func="tool_registry").info(
                f"Tool registry refreshed: {len(self._cache)} tools loaded"
            )
            # Tool-RAG index (no-op unless flags.tool_rag_enabled; fail-open).
            await tool_index.reindex(self._cache)
        except MCPClientError as exc:
            log.error(f"Failed to refresh tool registry: {exc}")
            # The tokenless startup/health fetch 401s against MCP's guarded /mcp/tools →
            # fall back to the last catalog persisted in the store (OpenSearch) so the
            # agent still has tools until a later authenticated request refreshes from MCP.
            if not self._cache:
                self._load_from_store()

    def _persist_catalog(self, raw_tools: list[dict]) -> None:
        """Save the raw /mcp/tools catalog to the store (OpenSearch). Best-effort /
        fail-open — a store hiccup must never break a successful MCP refresh."""
        try:
            redis_set_json(_CATALOG_KEY, raw_tools)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"Tool catalog persist failed (fail-open): {exc}")

    def _load_from_store(self) -> None:
        """Rebuild the registry from the last catalog persisted in the store. Leaves
        _loaded_at at 0 so the next authenticated get_tools() still re-fetches from MCP
        and re-persists a fresh copy."""
        try:
            raw_tools = redis_get_json(_CATALOG_KEY)
        except Exception as exc:  # noqa: BLE001
            log.warning(f"Tool catalog store read failed: {exc}")
            return
        if not raw_tools:
            log.warning(
                "No persisted tool catalog in store — registry stays empty until MCP is reachable"
            )
            return
        self._cache = [Tool.from_mcp_payload(t) for t in raw_tools]
        log.bind(func="tool_registry").info(
            f"Tool registry loaded {len(self._cache)} tools from store (MCP unavailable)"
        )


# Params injected by the gateway/MCP (auth + tracing context) — the LLM must never
# see or fill these, or it hallucinates placeholder tokens (e.g. Authorization) and
# they get sent as bogus query params. MCP injects the real values on the proxied call.
_INJECTED_PARAMS: frozenset[str] = frozenset(
    {
        "authorization", "cookie", "x-int-tkn", "x-ar-key", "x-api-key",
        "x-trace-id", "x-time-zone", "x-date-time", "x-selected-app",
        "x-selected-role", "x-forwarded-for", "x-request-id",
    }
)


def _humanize(name: str) -> str:
    """camelCase / snake_case param name → a short description, so the model knows what to
    put there even when the swagger description is empty. e.g. userName → 'The user name.'"""
    import re as _re

    words = _re.sub(r"(?<!^)(?=[A-Z])", " ", name.replace("_", " ")).lower().strip()
    return f"The {words}." if words else name


def _strip_injected(schema: dict[str, Any]) -> dict[str, Any]:
    """Remove injected header/auth params, and synthesize a description for any param that
    lacks one (agent-side, so MCP/swagger doesn't need updating)."""
    props = schema.get("properties")
    if not isinstance(props, dict):
        return schema
    new_props: dict[str, Any] = {}
    for k, v in props.items():
        if k.lower() in _INJECTED_PARAMS:
            continue
        if isinstance(v, dict) and not v.get("description"):
            v = {**v, "description": _humanize(k)}
        new_props[k] = v
    out = {**schema, "properties": new_props}
    req = schema.get("required")
    if isinstance(req, list):
        out["required"] = [r for r in req if r.lower() not in _INJECTED_PARAMS]
    return out


def _apply_slim(schemas: list[dict[str, Any]], slim: dict[str, dict[str, Any]] | None) -> None:
    """Replace a tool's exposed parameter schema with a skill-provided slim one (in place).
    Used for mutation skills: the real schema types ids as integers, which makes a weak model
    try to 'find the id' and stall. The slim schema exposes just the name fields as strings —
    the registry still fills the defaults and resolves names→ids at execute time."""
    if not slim:
        return
    for s in schemas:
        fn = s.get("function", {})
        override = slim.get(fn.get("name"))
        if override:
            fn["parameters"] = override


def _to_tool_schema(tool: Tool) -> dict[str, Any]:
    """Convert Tool → OpenAI function-calling dict (compatible with OLLAMA)."""
    # Build parameters schema from input_schema or parsed parameters
    schema: dict[str, Any] = tool.input_schema or {}
    if schema:
        schema = _strip_injected(schema)
    else:
        props: dict[str, Any] = {}
        required: list[str] = []
        for p in tool.parameters:
            if p.name.lower() in _INJECTED_PARAMS:
                continue
            prop: dict[str, Any] = {"type": p.type, "description": p.description or _humanize(p.name)}
            if p.enum:
                prop["enum"] = p.enum
            props[p.name] = prop
            if p.required:
                required.append(p.name)
        schema = {"type": "object", "properties": props}
        if required:
            schema["required"] = required

    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": _short_desc(tool.description),
            "parameters": schema,
        },
    }


def _short_desc(desc: str | None, limit: int = 180) -> str:
    """Trim verbose swagger tool descriptions — on CPU, long tool descriptions bloat the
    prompt (thousands of tokens) and blow the prompt-processing time. Keep the first
    sentence, capped at `limit` chars."""
    if not desc:
        return ""
    text = " ".join(desc.split())
    first = text.split(". ", 1)[0]
    out = first if len(first) <= limit else text
    return (out[: limit - 1] + "…") if len(out) > limit else out


# Module-level singleton
tool_registry = ToolRegistry()
