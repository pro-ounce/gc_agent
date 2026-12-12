"""C9 capability policy — role/privilege-scoped tool exposure.

Decides whether a caller's ROLE warrants being OFFERED (and later, in strict mode, allowed to
call) a tool. The GC360 security architecture establishes that the agent's MCP tool calls run as
an internal service identity, so the MW per-endpoint privilege switch does NOT authorize the
agent path at the capability level — the agent is the capability-level PEP for its own tools.
This module is that policy point.

INTERIM (increment 1): the precise per-tool required privilege is NOT emitted into the MCP tool
payload today (verified against the live catalog: tools carry `risk`, `requiresConfirmation`,
`sourceModule`, `dependentModules` — no role/privilege field). So this policy uses a COARSE
role-tier heuristic over the signals we DO have — tool `risk`, mutation flag, owning
`sourceModule` — versus the caller's selected role. It is deliberately run in SHADOW mode first
(log what it WOULD withhold) so we can collect real data before enforcing, then loosen.

F2b replaces the role-tier heuristic with the real endpoint→privilege mapping (emitted by the
MCP tool source, or an agent-side tool→privilege map for the high-risk subset) + a drift test.

Pure functions only (no I/O) so eval/role_scope_shadow.py can gate them deterministically.
"""
from __future__ import annotations

# Caller role tiers, lowest → highest privilege.
_TIERS = ("viewer", "editor", "admin")
_TIER_RANK = {t: i for i, t in enumerate(_TIERS)}

# Role-name markers → tier. Matched case-insensitively as substrings of the selected role.
_ADMIN_MARKERS = ("SUPER_ADMIN", "HUB_ADMIN", "SYS_ADMIN", "ADMIN")
_EDITOR_MARKERS = ("EDITOR", "APPROVER", "MANAGER", "PREPARER", "ANALYST", "CREATOR")

# Modules whose MUTATIONS are inherently privileged regardless of the risk label.
_SENSITIVE_MODULES = ("ADMINISTRATION", "AUTHENTICATION", "GLOBAL")


def role_tier(role: str | None) -> str:
    """Map a selected-role string to a coarse tier. '' / None → 'unknown' (fail-open, flagged)."""
    r = (role or "").strip().upper()
    if not r:
        return "unknown"
    if any(m in r for m in _ADMIN_MARKERS):
        return "admin"
    if any(m in r for m in _EDITOR_MARKERS):
        return "editor"
    return "viewer"


def required_tier(risk: str | None, is_mutation: bool, source_module: str | None) -> str:
    """The minimum caller tier this tool should require.

    C9 gates the capability to ACT (write), not to read: a read's data sensitivity is enforced by the
    MW at the record level (it scopes rows to the caller), so reads are broadly open and only the most
    sensitive ones elevate. Mutations carry the role gate — admin for HIGH/CRITICAL or sensitive-module
    writes, editor otherwise."""
    rk = (risk or "MEDIUM").strip().upper()
    mod = (source_module or "").strip().upper()
    if not is_mutation:
        # Reads open to any role in the app (the MW scopes rows). Module sensitivity is a WRITE
        # concern, not a read one — gating reads by module wrongly blocks normal viewer reads like
        # getUsers_get in ADMINISTRATION. Only a CRITICAL-risk read (e.g. key/secret reads) elevates.
        return "editor" if rk == "CRITICAL" else "viewer"
    if mod in _SENSITIVE_MODULES or rk in ("HIGH", "CRITICAL"):
        return "admin"
    return "editor"


def max_tier(roles) -> str:
    """Highest tier across a set/iterable of role names (a user acts at their strongest role).
    'unknown' when empty or nothing resolves — callers treat that as fail-open."""
    ranks = [_TIER_RANK[role_tier(r)] for r in roles if r and role_tier(r) != "unknown"]
    if not ranks:
        return "unknown"
    return _TIERS[max(ranks)]


def capability_decision_tier(
    risk: str | None, is_mutation: bool, source_module: str | None, caller_tier: str
) -> tuple[bool, str]:
    """Core decision from an already-resolved caller TIER. 'unknown' fails OPEN (flagged)."""
    need = required_tier(risk, is_mutation, source_module)
    if caller_tier == "unknown":
        return True, f"unknown-role:allow(need={need})"
    if _TIER_RANK.get(caller_tier, -1) >= _TIER_RANK[need]:
        return True, f"ok:{caller_tier}>={need}"
    return False, f"insufficient:{caller_tier}<{need}"


def capability_decision(
    risk: str | None, is_mutation: bool, source_module: str | None, caller_role: str | None
) -> tuple[bool, str]:
    """(allow, reason) from a single caller ROLE name (convenience over capability_decision_tier)."""
    return capability_decision_tier(risk, is_mutation, source_module, role_tier(caller_role))
