"""F1 — authoritative caller identity / roles / app-scope, resolved from the MW.

The widget self-asserts the active role and application via `X-Selected-Role` / `X-Selected-App`.
Those are unreliable: the app header decodes to control-byte garbage (guarded to ""), and the role is
simply whatever the widget claims — neither is verified against what the caller can actually do. For
capability authorization (C9/C3) the agent must decide on the caller's REAL access, which the MW owns.

`caller_access()` resolves it from `getActiveUserAppRolesByUserId_post` (called with `{}` — the backend
forces the caller's own id from the forwarded JWT), yielding the caller's actual applications and active
roles per application. Cached briefly per caller. **Fail-open:** on any error it returns an access with
`resolved=False` so callers fall open (and log) rather than break chat.

Pure comparison (`check_assertions`) is split out so it can be unit/eval-gated without the MW.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from . import ecosystem as eco

_TTL = 60.0
_cache: dict[str, tuple[float, "CallerAccess"]] = {}


def _norm(s) -> str:
    return str(s or "").strip().lower()


@dataclass
class CallerAccess:
    user_id: str = ""
    resolved: bool = False                                    # False = MW lookup failed → fail-open
    roles_by_app: dict[str, set[str]] = field(default_factory=dict)  # norm(appCode) → {roleName,...}

    def apps(self) -> set[str]:
        return set(self.roles_by_app)

    def roles_for(self, app_code: str) -> set[str]:
        return self.roles_by_app.get(_norm(app_code), set())

    def has_app(self, app_code: str) -> bool:
        return _norm(app_code) in self.roles_by_app


async def caller_access(headers: dict[str, str] | None) -> CallerAccess:
    """The caller's real apps + active roles per app, from the MW. Cached per caller (60s)."""
    from ..mcp.tool_registry import tool_registry  # lazy — avoid an import cycle

    uid = tool_registry._caller_user_id(headers) or ""
    now = time.monotonic()
    hit = _cache.get(uid)
    if hit and (now - hit[0]) < _TTL:
        return hit[1]

    acc = CallerAccess(user_id=uid)
    try:
        res = await tool_registry.execute("getActiveUserAppRolesByUserId_post", {}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        if data is not None:
            acc.resolved = True
            for r in data:
                if not isinstance(r, dict):
                    continue
                code = _norm(r.get("applicationCode") or r.get("applicationName"))
                role = str(r.get("roleName") or r.get("role") or "").strip()
                if not code:
                    continue
                acc.roles_by_app.setdefault(code, set())
                if role:
                    acc.roles_by_app[code].add(role)
    except Exception:  # noqa: BLE001 — never break chat on the identity lookup
        acc.resolved = False
    _cache[uid] = (now, acc)
    return acc


@dataclass
class AssertionCheck:
    app_asserted: str = ""
    role_asserted: str = ""
    app_ok: bool = True        # asserted app ∈ caller's real apps (True when unknown/absent → fail-open)
    role_ok: bool = True       # asserted role ∈ caller's real roles for that app
    resolved: bool = False
    effective_roles: tuple[str, ...] = ()

    @property
    def mismatch(self) -> bool:
        return self.resolved and ((bool(self.app_asserted) and not self.app_ok)
                                  or (bool(self.role_asserted) and not self.role_ok))


def check_assertions(headers: dict[str, str] | None, access: CallerAccess) -> AssertionCheck:
    """Compare the widget's self-asserted app/role against the caller's real access.
    Fail-open: when access is unresolved, or the caller asserts nothing, everything reads OK."""
    app = eco.selected_app_code(headers)
    role = eco.selected_role(headers)
    chk = AssertionCheck(app_asserted=app, role_asserted=role, resolved=access.resolved)
    if not access.resolved:
        return chk
    eff = access.roles_for(app) if app else set()
    chk.effective_roles = tuple(sorted(eff))
    if app:
        chk.app_ok = access.has_app(app)
        if role:  # a role is only verifiable within an asserted application
            chk.role_ok = any(_norm(role) == _norm(e) for e in eff)
    return chk


def authoritative_roleset(
    headers: dict[str, str] | None, access: CallerAccess
) -> tuple[set[str], str]:
    """The role(s) capability decisions should be made on, and where they came from:
      • 'asserted-verified' — the widget's selected role IS one the caller really holds → honor it
        (the user's chosen working context).
      • 'effective' — the selected role is absent or NOT held → ignore the claim, use the caller's
        REAL roles for the app (max tier decides).
      • 'unresolved' / 'no-effective' — MW lookup failed, or the caller has no roles in the app →
        fall open to the asserted role (or empty).
    This is what turns C9 from trusting the header into enforcing on reality."""
    asserted = eco.selected_role(headers)
    app = eco.selected_app_code(headers)
    if not access.resolved:
        return ({asserted} if asserted else set()), "unresolved"
    eff = access.roles_for(app) if app else set()
    if asserted and any(_norm(asserted) == _norm(e) for e in eff):
        return {asserted}, "asserted-verified"
    if eff:
        return set(eff), "effective"
    return ({asserted} if asserted else set()), "no-effective"
