"""
services/skills.py
──────────────────
Data-driven "skills" — guided application ACTIONS (create user, assign role, …), as
opposed to plain reads. A skill makes a small model reliably drive a real mutation:

  • pins its backing MCP tool so it's always offered (RAG may not surface an action tool),
  • grounds the model on the ESSENTIAL fields (ask the user for any that are missing),
  • fills safe DEFAULTS for the remaining fields deterministically in the executor,
  • then rides the existing risk-confirmation flow (pending_action → confirm → execute),
    so nothing state-changing runs without the user's explicit confirmation.

Add a new action by appending a Skill below — no control-flow changes needed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .ui_blocks import _humanize


@dataclass(frozen=True)
class Step:
    """One link in a dependency chain that runs AFTER the confirmed entry tool.
    args values reference the shared context with '$name' (a collected field or a value
    captured by an earlier step); anything else is a literal. capture pulls values out of
    this step's output (dotted path into the GC envelope's data) into the context for later
    steps. render=True makes this step's output the final result shown to the user."""
    tool: str
    args: dict[str, str] = field(default_factory=dict)
    capture: dict[str, str] = field(default_factory=dict)
    render: bool = False
    optional: bool = False             # on failure: skip and continue (don't abort the chain)
    label: str = ""                    # human status shown while this step runs (no method names)


@dataclass(frozen=True)
class Skill:
    name: str
    keywords: tuple[str, ...]          # lower-cased intent substrings
    tool: str                          # backing MCP tool (pinned while the skill is active)
    required: tuple[str, ...] = ()     # fields the model must collect (ask if missing)
    defaults: dict[str, Any] = field(default_factory=dict)  # static fills if omitted
    derived: dict[str, tuple[str, ...]] = field(default_factory=dict)  # target ← join(sources)
    lookups: dict[str, str] = field(default_factory=dict)   # field → admin lookup code (name→code)
    validate: dict[str, str] = field(default_factory=dict)  # field → regex (format check)
    unique: dict[str, str] = field(default_factory=dict)    # field → check tool (must NOT already exist)
    then: tuple[Step, ...] = ()        # dependency chain run after the entry tool (on confirm)
    async_task: bool = False           # run in the background (long job) and poll for completion
    summary: str = ""                  # short verb phrase used in grounding
    hint: str = ""                     # extra grounding note (e.g. how to pass name→id fields)
    follow_up: str = ""                # suggestion appended after the mutation succeeds ({field} fmt)
    schema: dict[str, Any] | None = None  # slim param schema shown to the model (names, not ids)
    focused: bool = False              # offer ONLY this tool (even for reads) so the model can't
                                       # get distracted by a similar-but-wrong tool


SKILLS: list[Skill] = [
    # Named-user lookup — force getUserByUserName for any "details/account/info/profile for
    # <user>" phrasing (the model otherwise reaches for the self-only getUserProfile or stalls).
    Skill(
        name="user_lookup",
        keywords=(
            "account details", "user details", "details for", "details of", "details about",
            "who is", "look up user", "lookup user", "look up the user", "show me user",
            "show me the user", "profile for", "info for", "information for", "account for",
            "user info", "find user", "get user",
        ),
        tool="getUserByUserName_get",
        required=("userName",),
        focused=True,
        schema={
            "type": "object",
            "properties": {
                "userName": {
                    "type": "string",
                    "description": "The username the user named (e.g. GCADMIN). Pass it as given.",
                },
            },
            "required": ["userName"],
        },
        summary="look up a user's details by username",
        hint=(
            "Take the username from the request and pass it as userName, then call "
            "getUserByUserName immediately. NEVER use getUserProfile (that returns the caller's "
            "own profile, not the named user). 'account details for GCADMIN' → "
            "getUserByUserName(userName='GCADMIN')."
        ),
    ),
    Skill(
        name="create_user",
        keywords=(
            "create user", "create a user", "onboard a user", "onboard a new user",
            "onboard someone", "add a user", "create an user", "add user",
            "new user", "register user", "register a user", "onboard user",
            "create account", "create an account", "set up a user", "set up a new user",
        ),
        tool="createUser_post",
        # The user provides these mandatory basic fields; the model asks for any missing.
        required=("userName", "firstName", "lastName", "emailAddress",
                  "accountType", "accountCategory"),
        # Backend-mandatory fields with safe platform defaults (verified against addUser).
        # accountType/accountCategory stay here as a fallback but are now collected.
        defaults={
            "emailFlag": "N", "accountType": "L", "accountStatus": "A",
            "accountCategory": "C", "loginType": "L", "enabled": "Y", "adminFlag": "N",
            "userProfileGroupId": 581,   # "Core Profile" — the default new-user profile group
            "accessLevel": "V",          # Viewer (least privilege); A/E/V per the ACCESS_LEVEL
                                         # lookup. REQUIRED by USER_MAINTENANCE_PKG.USER_VALIDATIONS
                                         # on CREATE — omitting it fails "Please Fill The Mandatory Fields".
            "notificationFlag": "N",     # Also REQUIRED on CREATE by the deployed USER_VALIDATIONS
                                         # mandatory check (added alongside email_flag); same safe "N"
                                         # default as emailFlag — omitting it fails the same way.
        },
        # Computed from what the user gave, so the model needn't supply them.
        derived={"ssoUserName": ("userName",), "fullName": ("firstName", "lastName")},
        # Validate BEFORE creating: email format + username must not already exist.
        validate={"emailAddress": r"^[^@\s]+@[^@\s]+\.[^@\s]+$"},
        unique={"userName": "getUserByUserName_get"},
        # Master-data fields: the user may name a type/category/status; resolved to its
        # code via the ADMINISTRATION-app lookups (USER_ACCOUNT_*). Defaults above win if
        # the user says nothing.
        lookups={
            "accountType": "USER_ACCOUNT_TYPES",
            "accountCategory": "USER_ACCOUNT_CATEGORIES",
            "accountStatus": "USER_ACCOUNT_STATUS",
            "accessLevel": "ACCESS_LEVEL",   # Admin/Editor/Viewer → A/E/V; a code passes through
        },
        # Dependency chain: addUser returns no id, so fetch the created user by the username
        # we threaded in, and show that record as the result (proves output→input threading).
        then=(
            Step(tool="getUserByUserName_get", args={"userName": "$userName"},
                 capture={"userId": "id"}, render=True, label="Loading the new user"),
        ),
        summary="create a new user account",
        hint=(
            "Account type is one of: Local (internal staff), External (outside partner), "
            "Global (cross-tenant), Stale (dormant). Account category is one of: Core "
            "(standard user), Temporary, Maintenance, Customer, Testing, API, Service, "
            "Help & Support. Ask for the type and category by these names if the user hasn't "
            "given them; pass whatever name the user says — it is resolved to the code."
        ),
        follow_up=(
            "Would you like to give {userName} access to an application now? Just tell me the "
            "application and role — for example, “assign FORMULATION with the ADMIN role to "
            "{userName}”."
        ),
    ),

    # ── Background/async example: a report that runs in the background ──────────
    Skill(
        name="generate_report",
        keywords=(
            "generate report", "generate a report", "user access report", "access report",
            "report on users", "run a report", "user application report",
        ),
        tool="getAllUserApps_get",     # aggregate read → rendered as a table "report"
        async_task=True,
        summary="generate a user-access report",
    ),

    # ── List a user's applications (name-based read; focused so a weak model picks the
    #    per-user tool, not the all-users getAllUserApps_get) ──
    Skill(
        name="user_apps",
        keywords=(
            "what applications does", "what apps does", "which applications does", "which apps does",
            "what applications is", "which applications is", "what apps is", "which apps is",
            "what applications has", "what apps has", "list applications for", "list apps for",
            "list the applications for", "applications assigned to", "apps assigned to",
            "show applications for", "show the applications for", "which applications is assigned",
        ),
        tool="getUserAppsByUsername_get",
        required=("username",),
        focused=True,
        schema={
            "type": "object",
            "properties": {
                "username": {"type": "string",
                             "description": "The user's username exactly as given (e.g. GCADMIN)."},
            },
            "required": ["username"],
        },
        summary="list the applications a user is assigned to",
        hint=(
            "Pass the USERNAME in `username` exactly as the user gave it — call "
            "getUserAppsByUsername_get. Do NOT look up an id first; only ask if no username "
            "was given."
        ),
    ),

    # ── Assign an application + role to a user (drives the tool by NAME; ids resolved) ──
    Skill(
        name="assign_access",
        keywords=(
            "assign role", "assign access", "assign application", "allocate role",
            "allocate access", "grant role", "grant access", "reassign role",
            "assign app", "give access", "add application to user",
            "add role to user", "provide access", "give the user access",
            "assign the application", "assign this application",
            "allocate the role", "give the user the role",
        ),
        tool="createUserApplicationAndRole_post",
        required=("userId", "applicationId", "applicationRoleId"),
        defaults={
            "enabled": "Y", "isDefault": "N", "isFavourite": "N",
            "displayOrder": 1, "versionNumber": 1,
        },
        summary="assign an application and role to a user",
        # Slim schema shown to the model: three NAME strings, not the real integer-id fields
        # (which make a weak model try to look ids up and stall). Registry resolves them.
        schema={
            "type": "object",
            "properties": {
                "userId": {
                    "type": "string",
                    "description": "The user's username exactly as given (e.g. GCADMIN). "
                                   "Pass the name — it is resolved to the id automatically.",
                },
                "applicationId": {
                    "type": "string",
                    "description": "The application name or code (e.g. FORMULATION). "
                                   "Pass the name — it is resolved to the id automatically.",
                },
                "applicationRoleId": {
                    "type": "string",
                    "description": "The role name for that application (e.g. ADMIN). "
                                   "Pass the name — it is resolved to the id automatically.",
                },
            },
            "required": ["userId", "applicationId", "applicationRoleId"],
        },
        hint=(
            "You need three things: the user's USERNAME, the APPLICATION (name or code), and the "
            "ROLE name for that application. Pass the username in userId, the application name/"
            "code in applicationId, and the role name in applicationRoleId EXACTLY as the user "
            "gave them — the system resolves each name to its numeric id automatically. Do NOT "
            "look up the user, the application, or the role to 'find ids' first, and do NOT ask "
            "the user for any id: call createUserApplicationAndRole_post directly with the three "
            "names. Only ask a question if one of the three (user, application, or role) is missing."
        ),
    ),

    # ── Remove access: un-assign a user's application role (paired with assign_access) ──
    Skill(
        name="remove_access",
        keywords=(
            "remove role", "unassign role", "un-assign role", "revoke role",
            "remove the role", "revoke the role", "deassign role", "de-assign role",
            "remove role from user", "take away the role", "strip the role", "unassign the role",
        ),
        tool="deleteUserApplicationRoleById_delete",
        required=("userName", "applicationId", "applicationRoleId"),
        summary="remove (un-assign) a user's application role",
        # Slim schema: the three NAMES; the registry finds the assignment's join-row id and
        # deletes it (deleteUserApplicationRoleById keys off userApplicationRoleId).
        schema={
            "type": "object",
            "properties": {
                "userName": {
                    "type": "string",
                    "description": "The user's username exactly as given (e.g. GCADMIN).",
                },
                "applicationId": {
                    "type": "string",
                    "description": "The application name or code (e.g. FORMULATION).",
                },
                "applicationRoleId": {
                    "type": "string",
                    "description": "The role name to remove for that application (e.g. Super Admin).",
                },
            },
            "required": ["userName", "applicationId", "applicationRoleId"],
        },
        hint=(
            "To un-assign, pass the USERNAME (userName), the APPLICATION name/code "
            "(applicationId), and the ROLE name to remove (applicationRoleId) EXACTLY as given "
            "— the system finds that exact assignment and deletes it. Do NOT look up any id and "
            "do NOT ask for one; call deleteUserApplicationRoleById_delete with the three names. "
            "Only ask if the user, application, or role is missing."
        ),
    ),

    # ── Remove a whole application from a user (distinct from removing one role) ──
    Skill(
        name="remove_application",
        keywords=(
            "remove application", "remove the application", "remove app", "remove the app",
            "revoke application", "revoke the application", "unassign application",
            "remove access to", "revoke access to", "take away the application",
            "remove application from user", "remove user from application",
        ),
        # Entry clears the CHILD role rows first, then the chain removes the application row
        # (parent) — the backend enforces that FK order.
        tool="deleteUserApplicationRolesById_delete",
        required=("userName", "applicationId"),
        summary="remove a whole application from a user (all their roles, then the application)",
        schema={
            "type": "object",
            "properties": {
                "userName": {"type": "string",
                             "description": "The user's username exactly as given (e.g. GCADMIN)."},
                "applicationId": {"type": "string",
                                  "description": "The application name or code to remove (e.g. FORMULATION)."},
            },
            "required": ["userName", "applicationId"],
        },
        then=(
            Step(tool="deleteUserApplicationById_delete",
                 args={"userName": "$userName", "applicationId": "$applicationId"},
                 render=True, label="Removing the application"),
        ),
        hint=(
            "This removes the user's ENTIRE access to an application. Pass the USERNAME (userName) "
            "and the APPLICATION name/code (applicationId) EXACTLY as given — the system first "
            "clears all their roles in that application and then removes the application itself "
            "(that FK order is required). Don't look up ids or ask for one; call the tool with the "
            "two names. To remove a single ROLE (not the whole app), that's a different action."
        ),
    ),

    # ── Change a user's ROLE in an application (replace the role on the existing assignment) ──
    Skill(
        name="change_role",
        keywords=(
            "change role", "change the role", "change their role", "change his role",
            "change her role", "change the user's role", "change role to", "switch role",
            "switch the role", "update role", "update the role", "set role to", "set the role to",
            "give them the role", "change to the role", "move them to the role",
            "change role in", "update their role",
        ),
        tool="updateUserApplicationRoles_put",
        required=("userName", "applicationId", "applicationRoleId"),
        # action pins the change-role resolver (vs the flag-edit path on the same tool).
        defaults={"action": "change_role"},
        focused=True,
        schema={
            "type": "object",
            "properties": {
                "userName": {"type": "string",
                             "description": "The user's username exactly as given (e.g. GCADMIN)."},
                "applicationId": {"type": "string",
                                  "description": "The application name or code (e.g. FORMULATION)."},
                "applicationRoleId": {"type": "string",
                                      "description": "The NEW role name to change the user TO "
                                                     "(e.g. Budget Administrator)."},
                "fromRole": {"type": "string",
                             "description": "OPTIONAL — the user's CURRENT role to change FROM, if "
                                            "they named it (e.g. 'change their Budget Approver role "
                                            "to …'). Needed only to disambiguate a user who holds "
                                            "several roles in the application; omit otherwise."},
            },
            "required": ["userName", "applicationId", "applicationRoleId"],
        },
        summary="change a user's role in an application",
        hint=(
            "Pass the USERNAME (userName), the APPLICATION name/code (applicationId), and the NEW "
            "role name (applicationRoleId) EXACTLY as the user gave them — the system finds the "
            "user's current assignment in that application and updates it to the new role. If the "
            "user named the role being changed FROM (e.g. 'change their Budget Approver role to "
            "Super Admin'), pass it in fromRole so the right assignment is picked when the user "
            "holds several roles. Do NOT look up ids, and do NOT remove-then-reassign. Only ask if "
            "the user, the application, or the new role is missing."
        ),
    ),

    # ── Edit an existing assignment: make default / enable / disable / favourite ──
    Skill(
        name="edit_access",
        keywords=(
            "make default", "set default", "set as default", "make it default",
            "default application", "default app", "enable the role", "disable the role",
            "enable role", "disable role", "make favourite", "make favorite",
            "set as favourite", "mark as favourite", "make this my default",
        ),
        tool="updateUserApplicationRoles_put",
        required=("userName", "applicationId", "applicationRoleId", "action"),
        summary="edit a user's assignment (default / enable / disable / favourite)",
        schema={
            "type": "object",
            "properties": {
                "userName": {"type": "string",
                             "description": "The user's username exactly as given (e.g. GCADMIN)."},
                "applicationId": {"type": "string",
                                  "description": "The application name or code (e.g. FORMULATION)."},
                "applicationRoleId": {"type": "string",
                                      "description": "The role name for that application (e.g. Super Admin)."},
                "action": {"type": "string",
                           "enum": ["make_default", "enable", "disable", "favourite", "unfavourite"],
                           "description": "What to change: make_default, enable, disable, favourite, unfavourite."},
            },
            "required": ["userName", "applicationId", "applicationRoleId", "action"],
        },
        hint=(
            "To edit an existing assignment, pass the USERNAME (userName), the APPLICATION "
            "name/code (applicationId), the ROLE name (applicationRoleId), and the change as "
            "`action` (one of make_default, enable, disable, favourite, unfavourite) — the "
            "system reads that assignment and updates just that flag. Don't look up ids. Call "
            "updateUserApplicationRoles_put with the three names + action."
        ),
    ),

    # ── Formulation: set up a data call (create → then guide attendees + reminder) ──
    Skill(
        name="create_data_call",
        keywords=(
            "create a data call", "create data call", "new data call", "set up a data call",
            "setup a data call", "start a data call", "add a data call", "schedule a data call",
            # "data collection" is the common paraphrase — keep it keyword-reachable so the
            # trigger doesn't depend on the (stricter) mutation semantic threshold.
            "create a data collection", "set up a data collection", "new data collection",
            "start a data collection",
        ),
        tool="createDataCalls_post",
        required=("title", "fiscalYear", "fundGroupId"),
        # applicationId 3 = FORMULATION; emailTemplateId/versionNumber are backend-mandatory
        # (verified); startTime is computed to "now" in the executor if not supplied.
        defaults={"applicationId": 3, "enabled": "Y", "emailTemplateId": 0, "versionNumber": 1},
        derived={"purpose": ("title",), "description": ("title",)},
        schema={
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "The data call's title/name."},
                "fiscalYear": {"type": "integer", "description": "Fiscal year, e.g. 2026."},
                "fundGroupId": {
                    "type": "string",
                    "description": "Fund group NAME or code (e.g. Appropriated / A) — resolved to its id.",
                },
            },
            "required": ["title", "fiscalYear", "fundGroupId"],
        },
        summary="set up a data call",
        hint=(
            "Collect three things: the data call TITLE, the FISCAL YEAR, and the FUND GROUP "
            "(name or code, e.g. Appropriated). Pass the fund group name in fundGroupId — the "
            "system resolves it to the id. The application is Formulation (filled automatically). "
            "Do NOT ask for ids or any other field."
        ),
    ),
]


# Human status labels shown while a tool runs — keep method-level names OUT of the UI.
_TOOL_LABELS: dict[str, str] = {
    "createUser_post": "Creating the user",
    "getUserByUserName_get": "Loading the user",
    "getUserByUsernameAndUserId_get": "Loading the user",
    "getUserProfile_get": "Loading the profile",
    "getAllApplications_get": "Loading applications",
    "getUserAppsByUserId_get": "Loading applications",
    "getUserAppsByUsername_get": "Loading applications",
    "getUserAppRoleByUserId_post": "Loading roles",
    "getApplicationRolesBy_post": "Loading roles",
    "getApplicationRolesByAppId_get": "Loading roles",
    "getAllApplicationRoles_get": "Loading roles",
    "getApplicationRoleByRole_post": "Loading the role",
    "getLookupValueByLookupAndApplicationId_get": "Loading options",
    "deactivateUserByUserName_put": "Deactivating the user",
}

# Generic verb fallback (by tool-name prefix) — clean, and still never a method name.
_VERB_PHRASES: dict[str, str] = {
    "add": "Creating", "create": "Creating", "register": "Creating", "save": "Saving",
    "update": "Updating", "edit": "Updating", "modify": "Updating", "assign": "Assigning",
    "delete": "Removing", "remove": "Removing", "deactivate": "Deactivating",
    "activate": "Activating", "get": "Fetching", "list": "Fetching", "search": "Searching",
    "find": "Finding", "check": "Checking", "fetch": "Fetching",
}


def status_label(tool_name: str, step: "Step | None" = None) -> str:
    """A human 'working on it' line for a tool/step — never exposes the method name.
    Priority: an explicit Step.label → a curated tool label → a generic verb phrase."""
    if step is not None and step.label:
        return f"{step.label}…"
    if tool_name in _TOOL_LABELS:
        return f"{_TOOL_LABELS[tool_name]}…"
    tl = (tool_name or "").lower()
    for prefix, phrase in _VERB_PHRASES.items():
        if tl.startswith(prefix):
            return f"{phrase}…"
    return "Working on it…"


def match(query: str) -> Skill | None:
    """First skill that matches the query. A keyword matches if it's a substring OR all of
    its words appear in the query — so 'create a test user' matches 'create user'."""
    ql = (query or "").lower()
    qwords = set(re.findall(r"[a-z0-9]+", ql))
    for s in SKILLS:
        for kw in s.keywords:
            if kw in ql:
                return s
            kwords = re.findall(r"[a-z0-9]+", kw.lower())
            if len(kwords) > 1 and all(w in qwords for w in kwords):
                return s
    return None


def by_tool(tool_name: str) -> Skill | None:
    for s in SKILLS:
        if s.tool == tool_name:
            return s
    return None


def by_name(name: str) -> Skill | None:
    for s in SKILLS:
        if s.name == name:
            return s
    return None


# Semantic (embedding) fallback for skill triggers — catches paraphrases the keyword match
# misses ("set up a data collection" → create_data_call, "onboard a new person" → create_user).
# Exemplars are each skill's summary + its keywords; vectors are cached and rebuilt when the
# skill set changes (a custom skill was registered). Cheap: one query embed per fallback.
_SEM_CACHE: dict[str, list] = {}
_SEM_VER: int | None = None

# Precision over recall for writes: a MUTATION skill needs a stricter semantic score than a read
# before it may be pinned, so a read paraphrase that drifts toward an action tool (e.g. "list
# applications" ≈ assign_access at 0.72) can't pin it. Gated by eval/skill_routing_eval.py, which
# swept this value to the lowest with zero read→mutation leaks. Env-overridable for live tuning.
def _mutation_tau() -> float:
    import os
    try:
        return float(os.environ.get("AGENT_SKILL_MUTATION_TAU", "0.72"))
    except (TypeError, ValueError):
        return 0.72


async def match_semantic(query: str, threshold: float = 0.66) -> Skill | None:
    global _SEM_VER
    from . import intent as _intent
    from ..mcp.tool_registry import is_mutation
    ver = len(SKILLS)
    if _SEM_VER != ver:
        _SEM_CACHE.clear()
        _SEM_VER = ver
    groups = {s.name: [s.summary or s.name, *list(s.keywords[:6])]
              for s in SKILLS if (s.summary or s.keywords)}
    # Score against the read threshold first; then hold mutation skills to the stricter bar.
    name, score = await _intent.classify_among(query, groups, threshold, _SEM_CACHE)
    if not name:
        return None
    sk = by_name(name)
    if sk is not None and is_mutation(sk.tool) and score < _mutation_tau():
        return None                       # would-be write pin didn't clear the stricter bar
    return sk


def grounding(s: Skill) -> str:
    """System-prompt snippet appended when a skill is active."""
    req = ", ".join(s.required) if s.required else "(none)"
    g = (
        f"\n\nACTION — the user wants to {s.summary}. Use the '{s.tool}' tool. "
        f"Required fields: {req}. Ask the user ONLY for these — if one is missing, ask a short "
        f"question and do NOT call the tool yet (never invent values). Do NOT ask for any other "
        f"field (password, account type, profile group, etc.); every non-required field is set "
        f"automatically — never request it. As soon as you have the required fields, CALL the "
        f"tool with just those — do NOT restate the values back or ask the user to confirm, and "
        f"never write 'confirm that this is correct'; the system shows its own confirmation step "
        f"automatically after you call the tool. The rest of the fields are filled in for you. "
        f"This is a fully supported in-scope GovConnect 360 action: NEVER decline it, NEVER say "
        f"to use 'platform administration' or another system, and NEVER just read/look up data "
        f"and stop — you perform it yourself by calling '{s.tool}'. Any lookup you do is only to "
        f"gather a required value; once you have the required fields, call the tool in the SAME turn."
    )
    if s.lookups:
        g += (
            f" If the user names a type, category, or status (e.g. 'local', 'service', "
            f"'external'), pass it as-is in the matching field ({', '.join(s.lookups)}) — it "
            f"is resolved to the correct code automatically."
        )
    if s.hint:
        g += f" {s.hint}"
    return g


def apply_defaults(tool_name: str, arguments: dict[str, Any]) -> list[str]:
    """Fill a skill tool's default + derived fields the model omitted. Returns keys filled."""
    s = by_tool(tool_name)
    if not s:
        return []
    filled: list[str] = []
    for k, v in s.defaults.items():
        if not str(arguments.get(k) or "").strip():
            arguments[k] = v
            filled.append(k)
    for target, sources in s.derived.items():
        if str(arguments.get(target) or "").strip():
            continue
        parts = [str(arguments.get(src) or "").strip() for src in sources]
        if all(parts):                       # only derive when every source is present
            arguments[target] = " ".join(parts)
            filled.append(target)
    return filled


# ── Pre-create validation ───────────────────────────────────────────────────────────────

def missing_required(tool_name: str, args: dict[str, Any]) -> list[str]:
    """Required fields the model failed to collect (empty/absent). Deterministic gate so a
    small model can't skip straight to the mutation with invented or partial values."""
    s = by_tool(tool_name)
    if not s or not s.required:
        return []
    return [f for f in s.required if not str((args or {}).get(f) or "").strip()]


# Prefer a human NAME over a raw numeric id on a Confirm card — a user can vet "AFOSTER", not an
# opaque "758". id field → (entity label, name-bearing sibling fields to show instead).
# NOTE: showing the *typed* name does not by itself catch a wrong resolution (AFOSTER→758); the
# complete safety fix resolves the id BACK to its real name via entity_graph (phase 1) so a wrong
# resolution surfaces a wrong NAME. Until that lands this at least stops showing bare ids.
_ID_ENTITY = {
    "userId":            ("user", ("userName", "username", "fullName")),
    "applicationId":     ("application", ("applicationName", "applicationCode", "appCode")),
    "applicationRoleId": ("role", ("roleName", "role")),
}


def confirm_summary(tool_name: str, args: dict[str, Any]) -> str:
    """A human, method-name-free confirmation prompt for a mutating action.
    e.g. 'Create a new user account — user name: JDOE2025, email: …. Shall I proceed?'"""
    args = args or {}
    s = by_tool(tool_name)
    verb = (s.summary if s and s.summary else status_label(tool_name).rstrip("…").lower())
    verb = verb[:1].upper() + verb[1:]
    fields = list(s.required) if (s and s.required) else [k for k in args if not str(k).startswith("_")]
    parts, used = [], set()
    for f in fields:
        if f in used:
            continue
        ent = _ID_ENTITY.get(f)
        if ent:
            label, sibs = ent
            val = next((args[nf] for nf in sibs if str(args.get(nf) or "").strip()), args.get(f))
            used.update(sibs)          # the name field is represented by this entity row (no dup)
        else:
            label, val = _humanize(f).lower(), args.get(f)
        used.add(f)
        if val not in (None, "", [], {}):
            parts.append(f"{label}: {val}")
    detail = f" — {', '.join(parts)}" if parts else ""
    return f"{verb}{detail}. Shall I go ahead?"


def follow_up_for(tool_name: str, args: dict[str, Any] | None) -> str:
    """Suggestion appended after a skill's mutation succeeds (e.g. offer to assign access
    right after a user is created). Fields in the template are filled from the call args."""
    s = by_tool(tool_name)
    if not s or not s.follow_up:
        return ""
    try:
        return s.follow_up.format_map(_SafeDict(args or {}))
    except Exception:  # noqa: BLE001
        return s.follow_up


class _SafeDict(dict):
    def __missing__(self, key: str) -> str:  # leave unknown {placeholders} blank-ish
        return ""


def ask_for_required(tool_name: str, missing: list[str]) -> str:
    """Friendly clarifying question naming the fields still needed (no method names)."""
    s = by_tool(tool_name)
    what = s.summary if s else "continue"
    names = [_humanize(f).lower() for f in missing]
    if len(names) == 1:
        fields = names[0]
    elif len(names) == 2:
        fields = f"{names[0]} and {names[1]}"
    else:
        fields = ", ".join(names[:-1]) + f", and {names[-1]}"
    return f"To {what}, I just need the {fields}. What would you like to use?"


async def validate_inputs(tool_name: str, args: dict[str, Any], execute, request_headers) -> list[str]:
    """Run a skill's format + uniqueness checks BEFORE the mutation. Returns error messages
    (empty = ok). Uniqueness calls a read tool; a non-empty result means it already exists."""
    s = by_tool(tool_name)
    if not s:
        return []
    errs: list[str] = []
    for fld, pattern in s.validate.items():
        val = str(args.get(fld) or "").strip()
        if val and not re.match(pattern, val):
            errs.append(f"'{val}' is not a valid {_humanize(fld).lower()}.")
    for fld, check_tool in s.unique.items():
        val = str(args.get(fld) or "").strip()
        if not val:
            continue
        try:
            res = await execute(check_tool, {fld: val}, request_headers)
            data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
            if data not in (None, "", [], {}):
                errs.append(f"A record with {_humanize(fld).lower()} '{val}' already exists.")
        except Exception:  # noqa: BLE001 — a failing pre-check must not block a legitimate create
            pass
    return errs


# ── Dependency-chain execution ──────────────────────────────────────────────────────────

def dig(output: Any, path: str) -> Any:
    """Pull a value out of a GC tool result by a lenient dotted path. The payload is under
    `data` (a dict, or a list → first row); 'id' and 'data.id' both work; 'data.0.id' indexes."""
    cur = output
    parts = [p for p in str(path).split(".") if p]
    if parts and parts[0] != "data" and isinstance(cur, dict) and "data" in cur:
        cur = cur.get("data")                # default to the payload
    for p in parts:
        if p == "data" and isinstance(cur, dict) and "data" in cur:
            cur = cur.get("data")
        elif isinstance(cur, list):
            cur = cur[int(p)] if p.isdigit() and int(p) < len(cur) else (cur[0] if cur else None)
            if not p.isdigit() and isinstance(cur, dict):
                cur = cur.get(p)
        elif isinstance(cur, dict):
            cur = cur.get(p)
        else:
            return None
    return cur


def resolve_step_args(step: Step, ctx: dict[str, Any]) -> dict[str, Any]:
    """Build a step's args from the shared context: '$name' → ctx['name']; else literal."""
    out: dict[str, Any] = {}
    for k, v in step.args.items():
        if isinstance(v, str) and v.startswith("$"):
            val = ctx.get(v[1:])
            if val is not None and str(val).strip() != "":
                out[k] = val
        else:
            out[k] = v
    return out
