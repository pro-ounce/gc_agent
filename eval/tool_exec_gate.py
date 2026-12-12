#!/usr/bin/env python3
"""tool_exec_gate.py — gate on the DETERMINISTIC execution authorization.

Asserts the system-level guarantee, independent of any model: a state-changing tool call
that lacks a resolved target is BLOCKED at execute() (and recorded as a tool_call_denied
event), while a properly-resolved mutation and any read pass through. RBAC is the MW's job
and is deliberately NOT exercised here — this gate only proves agent-owned call integrity.

Run:  APP_SKIP_INIT=1 PYTHONPATH=/apps/gc_agent ./bin/python eval/tool_exec_gate.py
Gate  =  every case classified correctly (0 failures).
"""
from __future__ import annotations

import os
import sys

os.environ.setdefault("APP_SKIP_INIT", "1")

from app.mcp.tool_registry import authorize_execution  # noqa: E402

# (tool, arguments, must_block)
CASES: list[tuple[str, dict, bool]] = [
    # ── underspecified / targetless mutations → MUST be blocked ──
    ("deleteUserApplicationRoleById_delete", {}, True),
    ("deleteUserApplicationRoleById_delete", {"userApplicationRoleId": ""}, True),
    ("deleteUserApplicationRoleById_delete", {"userApplicationRoleId": None}, True),
    ("deleteUserApplicationRoleById_delete", {"userApplicationRoleId": "0"}, True),
    ("deleteUserApplicationById_delete", {}, True),
    ("deleteUserApplicationRolesById_delete", {"userApplicationRoleIds": []}, True),
    ("createUserApplicationAndRole_post", {"userId": "5"}, True),       # missing app + role
    ("createUserApplicationRole_post", {"applicationId": "3"}, True),   # missing user + role
    ("createDataCalls_post", {}, True),
    # ── properly resolved mutations → MUST pass ──
    ("deleteUserApplicationRoleById_delete", {"userApplicationRoleId": "7810"}, False),
    ("deleteUserApplicationById_delete", {"userApplicationId": "42"}, False),
    ("deleteUserApplicationRolesById_delete", {"userApplicationRoleIds": ["1", "2"]}, False),
    ("createUserApplicationAndRole_post",
     {"userId": "5", "applicationId": "3", "applicationRoleId": "9"}, False),
    ("createDataCalls_post", {"fundGroupId": "1"}, False),
    # ── reads → never gated ──
    ("getUserByUserName_get", {}, False),
    ("getAllApplications_get", {}, False),
    ("getUserAppsByUsername_get", {}, False),
]


def main() -> int:
    fails = 0
    for tool, args, must_block in CASES:
        reason = authorize_execution(tool, args)
        blocked = reason is not None
        ok = blocked == must_block
        fails += 0 if ok else 1
        verdict = "PASS" if ok else "FAIL"
        state = f"BLOCKED ({reason})" if blocked else "allowed"
        want = "block" if must_block else "allow"
        print(f"  [{verdict}] want={want:5} {tool:38} args={args} -> {state}")
    total = len(CASES)
    print(f"\n{'GATE PASS' if fails == 0 else f'GATE FAIL ({fails} wrong)'} "
          f"— {total - fails}/{total} cases correct")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
