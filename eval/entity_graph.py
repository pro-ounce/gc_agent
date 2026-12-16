#!/usr/bin/env python
"""Gate — entity_graph pure authz-chain logic (offline, no MW).

Run:  APP_SKIP_INIT=1 PYTHONPATH=/apps/gc_agent ./bin/python eval/entity_graph.py
"""
import sys

sys.path.insert(0, ".")
from app.services.entity_graph import build_from_rows, tool_op  # noqa: E402

ENDPOINTS = [
    {"methodName": "getUsers", "mwRestEndpointId": "100", "applicationId": "2", "operationType": "READ"},
    {"methodName": "createUser", "mwRestEndpointId": "200", "applicationId": "2", "operationType": "WRITE"},
    {"methodName": "deleteUserApplicationRoleById", "mwRestEndpointId": "300", "applicationId": "2", "operationType": "DELETE"},
]
ROLE_EP = {"10": ["100", "200"], "20": ["100"]}   # role 10: read+create; role 20: read only
G = build_from_rows(ENDPOINTS, ROLE_EP, scope_user="u1")


def main() -> int:
    fails = 0

    def chk(got, want, note):
        nonlocal fails
        ok = got == want
        if not ok:
            fails += 1
        print(f"[{'ok ' if ok else 'FAIL'}] {note}: got={got!r} want={want!r}")

    chk(tool_op("getUsers_get"), "getUsers", "tool_op strips _get")
    chk(tool_op("createUser_post"), "createUser", "tool_op strips _post")
    chk(G.role_can_use_tool("10", "createUser_post"), True, "role10 CAN createUser (chain reaches ep200)")
    chk(G.role_can_use_tool("10", "deleteUserApplicationRoleById_delete"), False, "role10 CANNOT delete")
    chk(G.role_can_use_tool("20", "createUser_post"), False, "role20 CANNOT createUser")
    chk(G.role_can_use_tool("20", "getUsers_get"), True, "role20 CAN getUsers")
    chk(G.role_can_use_tool("10", "someUnknownTool_post"), None, "unknown tool -> None (fail-open)")
    chk(G.role_can_use_tool("99", "getUsers_get"), None, "unexpanded role -> None (fail-open)")
    chk(G.any_role_can_use_tool(["10", "20"], "createUser_post"), True, "any-role: createUser via role10")
    chk(G.any_role_can_use_tool(["10", "20"], "deleteUserApplicationRoleById_delete"), False, "any-role: none can delete")
    chk(G.any_role_can_use_tool(["99"], "getUsers_get"), None, "any-role all-unexpanded -> None")

    total = 11
    print(f"\n{total - fails}/{total} passed")
    if fails:
        print("GATE FAILED"); return 1
    print("GATE PASSED"); return 0


if __name__ == "__main__":
    raise SystemExit(main())
