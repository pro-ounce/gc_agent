"""Phase 1 of the memory-graph architecture (docs/MEMORY-GRAPH-ARCHITECTURE.md): the SHARED semantic
**authorization entity graph**.

Materializes the authz dependency chain user↔role↔endpoint↔tool from the MW registry and answers the
real per-tool question — "may this role run this tool?" — by path, replacing C9's role-name tier
heuristic for the tools it can map (this is **F2b**). In-process adjacency (pure Python, air-gap-safe),
TTL-cached, **caller-scoped** build (only the caller's roles are expanded, so it's a few MW calls, not
3714 endpoints × every role). Fail-open throughout: an unmappable tool returns None and the caller
falls back to the coarse policy — the graph never *blocks*, it only makes an *allow* precise.

Pure builder + queries (`build_from_rows`, `role_can_use_tool`) are split out for offline eval; the
async `caller_graph()` does the MW I/O.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

_TTL = 300.0
_HTTP_SUFFIXES = ("_get", "_post", "_put", "_delete", "_patch")


def _norm(s) -> str:
    return str(s or "").strip().lower()


def tool_op(tool_name: str) -> str:
    """The MW operation/method name behind an MCP tool name `<operationId>_<httpMethod>`."""
    n = tool_name or ""
    low = n.lower()
    for suf in _HTTP_SUFFIXES:
        if low.endswith(suf):
            return n[: -len(suf)]
    return n


@dataclass
class EntityGraph:
    built_at: float = 0.0
    scope_user: str = ""                                       # caller this graph was expanded for
    op_endpoint: dict[str, dict] = field(default_factory=dict)   # norm(methodName) -> {endpointId, appId, opType}
    role_endpoints: dict[str, set[str]] = field(default_factory=dict)  # roleId -> {endpointId,...}

    # ── authz dependency chain: Tool ←EXPOSES— Endpoint ←ALLOWS…HAS— Role ──────────────
    def tool_endpoint(self, tool_name: str) -> dict | None:
        return self.op_endpoint.get(_norm(tool_op(tool_name)))

    def role_can_use_tool(self, role_id, tool_name: str) -> bool | None:
        """True/False when the tool maps to an endpoint AND the role's endpoint set is known;
        None = unmappable (unknown tool or unexpanded role) → caller falls back to the coarse policy."""
        ep = self.tool_endpoint(tool_name)
        if not ep:
            return None
        eps = self.role_endpoints.get(str(role_id))
        if eps is None:
            return None
        return ep["endpointId"] in eps

    def any_role_can_use_tool(self, role_ids, tool_name: str) -> bool | None:
        """Across the caller's roles: True if ANY role's chain reaches the tool; False if all known
        roles are expanded and none reach it; None if unmappable/unknown (fail-open)."""
        ep = self.tool_endpoint(tool_name)
        if not ep:
            return None
        seen = False
        for rid in role_ids or []:
            eps = self.role_endpoints.get(str(rid))
            if eps is None:
                continue
            seen = True
            if ep["endpointId"] in eps:
                return True
        return False if seen else None

    def stale(self) -> bool:
        return (time.time() - self.built_at) > _TTL


# ── pure builders (offline-testable) ─────────────────────────────────────────────────────
def build_from_rows(endpoint_rows, role_endpoint_map, scope_user: str = "") -> EntityGraph:
    """endpoint_rows = getAllRestEndpoints data (methodName, mwRestEndpointId, applicationId,
    operationType); role_endpoint_map = {roleId: iterable[endpointId]}."""
    g = EntityGraph(built_at=time.time(), scope_user=scope_user)
    for r in endpoint_rows or []:
        if not isinstance(r, dict):
            continue
        op = _norm(r.get("methodName"))
        if not op:
            continue
        g.op_endpoint[op] = {
            "endpointId": str(r.get("mwRestEndpointId") or ""),
            "appId": str(r.get("applicationId") or ""),
            "opType": str(r.get("operationType") or ""),
        }
    for rid, eps in (role_endpoint_map or {}).items():
        g.role_endpoints[str(rid)] = {str(e) for e in (eps or [])}
    return g


# ── async materialization (caller-scoped MW I/O) ─────────────────────────────────────────
_cache: dict[str, tuple[float, EntityGraph]] = {}


async def caller_graph(headers) -> EntityGraph:
    """Build (or return cached) the authz graph expanded for the CALLER's roles: the endpoint
    registry (shared) + each of the caller's active roles' accessible endpoints. Fail-open — on any
    error returns a graph with whatever resolved (queries then return None → coarse fallback)."""
    from ..mcp.tool_registry import tool_registry
    from . import identity as idn

    uid = tool_registry._caller_user_id(headers) or "?"
    hit = _cache.get(uid)
    if hit and not hit[1].stale():
        return hit[1]

    endpoint_rows: list = []
    role_endpoint_map: dict[str, set[str]] = {}
    try:
        res = await tool_registry.execute("getAllRestEndpoints_post", {}, headers)
        if getattr(res, "success", False) and isinstance(res.output, dict):
            endpoint_rows = res.output.get("data") or []
        # The caller's active (appId, roleId) pairs → each role's accessible endpoints.
        acc = await idn.caller_access(headers)
        pairs = _caller_role_pairs(acc)
        for app_id, role_id in pairs:
            try:
                r2 = await tool_registry.execute(
                    "getEndpointGroupsByApplicationRole_post",
                    {"applicationId": app_id, "applicationRoleId": role_id}, headers)
                if getattr(r2, "success", False) and isinstance(r2.output, dict):
                    eps = _endpoint_ids(r2.output.get("data"))
                    if eps:
                        role_endpoint_map.setdefault(str(role_id), set()).update(eps)
            except Exception:  # noqa: BLE001 — one role failing must not sink the graph
                continue
    except Exception:  # noqa: BLE001 — never break a turn on the graph build
        pass

    g = build_from_rows(endpoint_rows, role_endpoint_map, scope_user=uid)
    _cache[uid] = (time.time(), g)
    return g


def _caller_role_pairs(access) -> list[tuple[str, str]]:
    """(applicationId, applicationRoleId) for the caller's active roles, from F1 CallerAccess.
    CallerAccess currently stores role NAMES per app code; the id-bearing variant lands with the
    episodic store. Until then this returns [] when ids aren't available (→ graph has no role
    expansion → role_can_use_tool returns None → coarse fallback). Non-fatal, by design."""
    pairs: list[tuple[str, str]] = []
    raw = getattr(access, "raw_rows", None)  # optional id-bearing rows, if the resolver kept them
    for r in (raw or []):
        if isinstance(r, dict):
            aid = str(r.get("applicationId") or r.get("appId") or "").strip()
            rid = str(r.get("applicationRoleId") or r.get("roleId") or "").strip()
            if aid and rid:
                pairs.append((aid, rid))
    return pairs


def _endpoint_ids(data) -> set[str]:
    out: set[str] = set()
    for r in (data or []):
        if isinstance(r, dict):
            eid = r.get("mwRestEndpointId") or r.get("endpointId") or r.get("restEndpointId")
            if eid:
                out.add(str(eid))
    return out
