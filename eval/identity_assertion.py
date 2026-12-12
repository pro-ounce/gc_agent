#!/usr/bin/env python
"""F1 gate — identity assertion-check logic (pure; no MW).

Asserts check_assertions() correctly flags when the widget's self-asserted app/role is NOT in the
caller's real MW access. Fail-open everywhere (unresolved access, or nothing asserted) must NOT flag.

Run:  APP_SKIP_INIT=1 PYTHONPATH=/apps/gc_agent ./bin/python eval/identity_assertion.py
"""
import base64
import sys

sys.path.insert(0, ".")
from app.mcp.role_policy import max_tier  # noqa: E402
from app.services.identity import CallerAccess, authoritative_roleset, check_assertions  # noqa: E402


def h(app="", role=""):
    hd = {}
    if app:
        hd["X-Selected-App"] = base64.b64encode(app.encode()).decode()
    if role:
        hd["X-Selected-Role"] = base64.b64encode(role.encode()).decode()
    return hd


# Caller really has: SMART_HUB → {Super Admin, Viewer}; REPORTING → {Analyst}
ACC = CallerAccess(user_id="u1", resolved=True, roles_by_app={
    "smart_hub": {"Super Admin", "Viewer"},
    "reporting": {"Analyst"},
})
UNRESOLVED = CallerAccess(user_id="u1", resolved=False)

# (access, app, role, exp_app_ok, exp_role_ok, exp_mismatch, note)
CASES = [
    (ACC, "SMART_HUB", "Super Admin", True, True, False, "asserted app+role held"),
    (ACC, "SMART_HUB", "Viewer", True, True, False, "other held role in app"),
    (ACC, "SMART_HUB", "Program Admin", True, False, True, "role NOT held in app -> mismatch"),
    (ACC, "smart_hub", "super admin", True, True, False, "case-insensitive match"),
    (ACC, "REPORTING", "Analyst", True, True, False, "reporting analyst held"),
    (ACC, "REPORTING", "Super Admin", True, False, True, "super admin not held in reporting"),
    (ACC, "FORMULATION", "Analyst", False, False, True, "app not accessible -> mismatch"),
    (ACC, "SMART_HUB", "", True, True, False, "no asserted role -> role fail-open"),
    (ACC, "", "Viewer", True, True, False, "no asserted app -> role not checked, fail-open"),
    (UNRESOLVED, "SMART_HUB", "Program Admin", True, True, False, "unresolved access -> fail-open, no flag"),
]

# authoritative_roleset + max_tier: (access, app, role, exp_source, exp_tier, note)
ROLESET_CASES = [
    (ACC, "SMART_HUB", "Viewer", "asserted-verified", "viewer", "verified viewer selection honored (though also admin)"),
    (ACC, "SMART_HUB", "Super Admin", "asserted-verified", "admin", "verified admin selection"),
    (ACC, "REPORTING", "Super Admin", "effective", "editor", "SPOOFED admin claim rejected -> real roles (analyst=editor)"),
    (ACC, "SMART_HUB", "", "effective", "admin", "no claim -> real roles, max tier admin"),
    (ACC, "FORMULATION", "Analyst", "no-effective", "editor", "no access in app -> fall open to claim tier"),
    (UNRESOLVED, "REPORTING", "Super Admin", "unresolved", "admin", "MW down -> fall open to claim"),
]


def main() -> int:
    fails = 0
    for acc, app, role, exp_src, exp_tier, note in ROLESET_CASES:
        roles, src = authoritative_roleset(h(app, role), acc)
        tier = max_tier(roles)
        ok = (src == exp_src) and (tier == exp_tier)
        if not ok:
            fails += 1
        print(f"[{'ok ' if ok else 'FAIL'}] roleset app={app:12} role={role:14} "
              f"src={src:18}(w{exp_src:18}) tier={tier:7}(w{exp_tier:7}) — {note}")
    for acc, app, role, exp_app, exp_role, exp_mm, note in CASES:
        chk = check_assertions(h(app, role), acc)
        ok = (chk.app_ok == exp_app) and (chk.role_ok == exp_role) and (chk.mismatch == exp_mm)
        if not ok:
            fails += 1
        print(f"[{'ok ' if ok else 'FAIL'}] app={app:12} role={role:14} "
              f"app_ok={chk.app_ok!s:5}(w{exp_app!s:5}) role_ok={chk.role_ok!s:5}(w{exp_role!s:5}) "
              f"mismatch={chk.mismatch!s:5}(w{exp_mm!s:5}) — {note}")
    total = len(CASES)
    print(f"\n{total - fails}/{total} passed; failures: {fails}")
    if fails:
        print("GATE FAILED — identity assertion logic regressed.")
        return 1
    print("GATE PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
