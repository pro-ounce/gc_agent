#!/usr/bin/env python
"""C9 capability-policy gate — asserts role_policy.capability_decision behaves as specified.

Run:  APP_SKIP_INIT=1 PYTHONPATH=/apps/gc_agent ./bin/python eval/role_scope_shadow.py

This gates the PURE policy (role_policy.py), not the live registry wiring — so it is
deterministic and offline. The wiring (_role_scope_shadow) defaults to SHADOW mode (log-only),
so shipping this does not change what any model is offered until the mode is flipped to strict.
"""
import sys

sys.path.insert(0, ".")
from app.mcp import role_policy as rp  # noqa: E402

# (risk, is_mutation, source_module, caller_role, expect_allow, note)
CASES = [
    # admin-tier caller clears everything
    ("CRITICAL", True, "ADMINISTRATION", "SUPER_ADMIN", True, "admin clears critical admin mutation"),
    ("HIGH", True, "ADMINISTRATION", "HUB_ADMIN", True, "hub-admin clears high admin mutation"),
    # viewer blocked from privileged tools
    ("HIGH", True, "ADMINISTRATION", "VIEWER", False, "viewer blocked from high admin mutation"),
    ("CRITICAL", False, "REPORTING", "APP_VIEWER", False, "viewer blocked from critical read"),
    ("MEDIUM", True, "SMARTHUB", "SMART_HUB_VIEWER", False, "viewer blocked from medium mutation (needs editor)"),
    # editor-tier
    ("MEDIUM", True, "SMARTHUB", "BUDGET_EDITOR", True, "editor clears medium mutation"),
    ("HIGH", False, "REPORTING", "DATA_ANALYST", True, "analyst(editor) clears high read"),
    ("HIGH", True, "ADMINISTRATION", "BUDGET_EDITOR", False, "editor blocked from high admin mutation (needs admin)"),
    ("MEDIUM", True, "AUTHENTICATION", "APPROVER", False, "editor blocked from auth-module mutation (sensitive→admin)"),
    # reads are broadly open — only critical / sensitive-module reads elevate
    ("LOW", False, "SMARTHUB", "SMART_HUB_VIEWER", True, "viewer clears low read"),
    ("MEDIUM", False, "REPORTING", "SMART_HUB_VIEWER", True, "viewer clears medium read"),
    ("HIGH", False, "REPORTING", "APP_VIEWER", True, "viewer clears HIGH read (reads open; MW scopes rows)"),
    ("MEDIUM", False, "ADMINISTRATION", "APP_VIEWER", True, "viewer clears a normal read even in admin module"),
    ("CRITICAL", False, "SMARTHUB", "APP_VIEWER", False, "viewer blocked from CRITICAL-risk read (key/secret)"),
    # unknown / empty role fails OPEN (flagged), never blocks
    ("CRITICAL", True, "ADMINISTRATION", "", True, "empty role fails open"),
    ("HIGH", True, "ADMINISTRATION", None, True, "missing role fails open"),
    ("HIGH", True, "ADMINISTRATION", "LANDING", False, "non-privileged named role (landing) → viewer, blocked"),
]


def main() -> int:
    fails = 0
    for risk, mut, mod, role, expect, note in CASES:
        allow, reason = rp.capability_decision(risk, mut, mod, role)
        ok = allow == expect
        flag = "ok " if ok else "FAIL"
        if not ok:
            fails += 1
        print(f"[{flag}] allow={allow!s:5} (want {expect!s:5}) role={role!r:22} "
              f"risk={risk:8} mut={mut!s:5} mod={mod:15} :: {reason:22} — {note}")
    total = len(CASES)
    print(f"\n{total - fails}/{total} cases passed; wrong decisions: {fails}")
    if fails:
        print("GATE FAILED — capability policy regressed.")
        return 1
    print("GATE PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
