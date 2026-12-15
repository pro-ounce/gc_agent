"""
services/flows.py — deterministic, chip-driven guided conversations ("flows").

A flow is a small state machine kept in ``session.metadata["flow"]``. It runs BEFORE
the LLM / skill routing so a weak model never has to manage multi-step orchestration:
each turn is interpreted deterministically (yes / no · an application name · a role
name · "show me the list") and the flow emits the next prompt plus chips (suggestions
the widget renders and prefills on click).

Currently one flow — ``onboard``: right after a user is created, guide the admin through
granting access one application at a time —

    offer_apps ──yes──▶ pick_app ──app chosen──▶ pick_role ──role chosen──▶ confirm_assign
        ▲                                                                        │
        └───────────────────── "assign another?" ◀──(confirm succeeds)───────────┘

The actual write goes through the normal confirm step (``createUserApplicationAndRole_post``
+ the registry's name→id resolvers), so the flow only *collects* app + role and hands off.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..commons.logger import get_logger
from ..mcp.tool_registry import tool_registry
from . import workflow as _wf


async def _wf_exec(tool: str, args: dict, headers: dict | None) -> dict:
    """ToolExec adapter for the node-graph engine — runs a tool via the registry (which applies
    the name→id resolvers on mutations) and hands back its {data,…} envelope. Carries the
    registry-level success flag as ``_ok`` so a Mutate node can tell a real write from a
    rejected one (a business error comes back HTTP-200 with success:false). Access-governing
    mutations are authority-gated here too, so a workflow (e.g. grant_access) can't write
    without the caller holding an admin role in Administration."""
    if is_access_mutation(tool):
        allowed, why = await authorize_onboarding(headers)
        if not allowed:
            return {"data": None, "message": why, "_ok": False, "_denied": True}
    res = await tool_registry.execute(tool, args, headers)
    out = res.output if isinstance(res.output, dict) else {"data": res.output}
    return {**out, "_ok": bool(getattr(res, "success", True))}


def _wf_to_fr(step: "_wf.RunStep") -> "FlowResult":
    # Always give the user a visible way out: a Cancel chip on every in-progress step
    # (unless the step already offers one). It sends "cancel" → the flow fail-safe exit.
    chips = [_chip(o) for o in step.options]
    if not step.done and not any(str(o).strip().lower() == "cancel" for o in step.options):
        chips.append(_chip("✕ Cancel", "cancel"))
    return FlowResult(message=step.message, suggestions=chips, done=step.done)


def _maybe_start_workflow(session: Any, message: str) -> "FlowResult | None":
    """Open a node-graph workflow if the message matches one's trigger. The first node must be
    an Ask (rendered synchronously here); async-start workflows are a later addition."""
    for w in _wf.REGISTRY.values():
        if re.search(w.trigger, message or "", re.I):
            run_id = f"{w.id}-{uuid.uuid4().hex[:12]}"
            state = {"wf": w.id, "node": w.start, "data": {}}
            session.metadata["flow"] = {"name": "workflow", "wf": w.id, "state": state,
                                        "run_id": run_id, "seq": 0}
            start_node = w.nodes[w.start]
            if isinstance(start_node, _wf.Ask):
                _wf_audit("run_started", run_id, wf=w.id, title=w.title)
                return _wf_to_fr(_wf._render(start_node, state["data"]))
            session.metadata.pop("flow", None)   # unsupported start shape → don't hijack
            return None
    return None

log = get_logger(__name__)


def _wf_audit(event: str, run_id: str, **fields: Any) -> None:
    """Structured workflow audit. Emits a run-level record (``run_id``) and per-node sub-records
    into the same structured log as the turn — which already carries session_id / request_id —
    so a workflow run ties to its nodes AND to the individual chat records."""
    log.bind(event=event, run_id=run_id, **fields).info(f"workflow {event}: {run_id}")


# ── New-intent break: don't let an active workflow swallow an unrelated request ──────
# A line that clearly opens a NEW request (a read-query, or another workflow's trigger) typed
# mid-flow should offer to switch — not be consumed as a step answer. Kept high-precision: these
# openers never look like a username / an app or role pick, so a real answer won't trip them.
_NEW_INTENT = re.compile(
    r"^\s*(who\s+can\s+access\b|who\s+has\s+access\b|roles?\s+in\b|about\b|"
    r"list\s+(the\s+)?(applications?|apps|roles?|users?|offices?|divisions?|organi[sz]ations?)\b|"
    r"show\s+(me\s+)?(the\s+)?(applications?|apps|roles?|users?|offices?|divisions?|organi[sz]ations?)\b|"
    r"my\s+access\b|what\s+can\s+\w|where\s+can\s+i\s+work\b|what\s+is\b|help\b)", re.I)
# Chip sentinels for the switch prompt — unambiguous, never a real step answer.
_SW_YES = re.compile(r"^__switch__$|^\s*(switch|yes|yep|yeah|go ahead|do that|the other one)\b", re.I)
_SW_NO = re.compile(r"^__stay__$|^\s*(stay|no|nope|continue|finish|keep going|this one)\b", re.I)


def _is_new_intent(msg: str, active_wf: Any) -> bool:
    """True when `msg` reads as a fresh request rather than an answer to the current step."""
    m = (msg or "").strip()
    if not m:
        return False
    for other in _wf.REGISTRY.values():        # another workflow's trigger → clearly a new intent
        if other.id != active_wf.id and re.search(other.trigger, m, re.I):
            return True
    return bool(_NEW_INTENT.search(m))


def _switch_offer(w: Any, msg: str) -> "FlowResult":
    """Ask whether to break out of the active workflow to handle a freshly-typed request."""
    q = msg.strip()
    q = (q[:70] + "…") if len(q) > 72 else q
    return FlowResult(
        message=f"You're partway through **{w.title}**. Switch to “{q}”, or finish this first?",
        suggestions=[_chip("↪ Switch to that", "__switch__"), _chip(f"Stay in {w.title}", "__stay__")])

# Intent cues. _YES deliberately includes the flow's own verbs ("assign", "another",
# "more"); _NO the exit words. At a pick step an unrecognised line just re-shows the list.
_YES = re.compile(r"\b(yes|yeah|yep|sure|ok|okay|please|assign|grant|add|another|more|continue|go ahead|do it)\b", re.I)
_NO = re.compile(r"\b(no|nope|not now|later|skip|done|finish|finished|stop|cancel|exit|quit|nothing|nevermind|never mind|that'?s all)\b", re.I)

MAX_CHIPS = 8  # chips shown before we fall back to "type a name to search"


@dataclass
class FlowResult:
    """A guided turn's output. Either a plain prompt (message + chips) or a hand-off to
    the confirm step (``pending`` set). ``done`` marks the flow finished (state cleared)."""
    message: str
    suggestions: list[dict[str, Any]] = field(default_factory=list)
    pending: dict[str, Any] | None = None   # {tool_name, tool_args, summary} → emit confirm
    done: bool = False
    blocks: list[Any] = field(default_factory=list)  # structured UIBlocks (table/fields/list)
    reroute: str | None = None  # user broke out of the flow → answer THIS message as a fresh turn
    progress: dict[str, Any] | None = None  # workflow rail: {title, current, total, steps:[{label,value,state}]}
    ack: str | None = None      # a completed-prerequisite acknowledgement to surface as a check-row
    field_options: list[dict[str, Any]] = field(default_factory=list)  # FULL per-field option list
    # for the current picker step (the offered `suggestions` are capped at MAX_CHIPS); the widget's
    # hint popover shows this un-capped list under "All …". Empty for non-picker / free-text steps.


def _chip(label: str, send: str | None = None, icon: str | None = None,
          selectable: bool = True, noun: str | None = None,
          selected: bool = False, multi: bool = False,
          count: int | None = None) -> dict[str, Any]:
    c = {"label": label, "send": send if send is not None else label, "icon": icon,
         "selectable": selectable}
    # Field-picker chips carry the singular noun of what they pick ("fiscal year", "program
    # office") so the widget's hint/popover read the field — not the generic entity the icon
    # glyph implies. Omitted for entity (app/role/menu) chips, which keep the icon vocabulary.
    if noun:
        c["noun"] = noun
    # Already-picked option in a multi-select — the widget marks it (check + filled) so the user
    # sees their running selection in the one-line chip row.
    if selected:
        c["selected"] = True
    # Marks a multi-select step's options so the widget gives them a distinct colour + a "pick one
    # or more" hint — making the extra Continue step read as deliberate, not a surprise.
    if multi:
        c["multi"] = True
    # The multi-select "Done" control chip carries how many are picked so far → the widget labels
    # the finish button "Done · N".
    if count is not None:
        c["count"] = count
    return c


_FLOWS = ("onboard", "create_user", "create_skill", "data_call", "formulation_baseline",
          "workflow", "entity_create", "remove_role")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Strong, command-like READ / navigation intents (the widget's quick-actions). None of these is a
# plausible free-text field value, so when one arrives mid-flow it's a pivot to a different task —
# the active flow must step aside rather than swallow it as an answer. Anchored to the whole message
# (allowing a leading polite/question lead-in) to avoid tripping on an incidental word in a value.
_READ_INTENT_RE = re.compile(
    r"^\s*(?:(?:please|can\s+(?:you|i)|could\s+you|i'?d?\s+(?:like|want)\s+to|"
    r"show(?:\s+me)?|list|view|see|go\s+to|open|what(?:'?s| is| are))\s+){0,3}"
    r"(?:my\s+(?:access|roles?|applications?|apps?|permissions?|licen[sc]es?)\b"
    r"|roles?\s+in\b"
    r"|(?:look\s?up|lookup|find|search(?:\s+for)?)\b[^.?]{0,20}\blicen[sc]e"
    r"|licen[sc]e\s+(?:by|id|number|#|key)"
    r"|about\s+smart\s?hub\b)",
    re.I)
# A clear standalone QUESTION (general / conceptual) belongs to normal Q&A, never to a create
# flow's field — guards a stray/stale flow from swallowing a question the user typed (e.g.
# "what is govconnect 360" being eaten as a role name). Matches only a question WORD at the very
# start, so an ordinary field value ("Reviews and approves…", "Budget Viewer") doesn't trip it.
_QUESTION_RE = re.compile(
    r"^\s*(?:what|what'?s|whats|why|how|when|where|who|whom|whose|which|explain|describe|"
    r"define|tell\s+me|can\s+you|could\s+you|would\s+you|do\s+you|does|is\s+there|are\s+there|"
    r"help\s+me\s+understand|"
    # meta-ask openers — a user restating a question ("i am asking…", "i'm asking…", "im asking…")
    # mid-flow is never a field value; capturing it made a user literally named "i am asking…".
    r"i\s+am\s+asking|i'?m\s+asking)\b",
    re.I)
# A STANDALONE re-create command — the whole message is essentially "create a new role" /
# "add another application" etc. (ends right after the entity noun). Used to let a re-issued create
# restart an active same-entity flow, WITHOUT tripping on a field value that merely contains the
# words (e.g. a role named "New Role Coordinator" — 'Coordinator' after the noun fails the anchor).
_STANDALONE_CREATE_RE = re.compile(
    r"^\s*(?:please\s+|i\s+want\s+to\s+|i'?d\s+like\s+to\s+|let'?s\s+|can\s+(?:you|we)\s+)?"
    r"(?:create|add|make|new|start|set\s?up|register|provision|build)\s+"
    r"(?:a\s+|an\s+|another\s+|the\s+)?(?:new\s+)?(?:application\s+)?"
    r"(users?|applications?|apps?|modules?|roles?|menus?|privileges?|permissions?)\s*$",
    re.I)
_SKILL_INTENT_RE = re.compile(
    r"\b(create|add|make|build|teach|define|register)\b.{0,20}\b(skill|capabilit(y|ies)|"
    r"new (action|command|ability))\b", re.I)
# Formulation baseline generation — a guided flow ending in one confirmed mutation. Recognised
# deterministically so the mutation is ALWAYS flow-gated (never LLM-driven). A GENERATE VERB is
# required (broadened set + plural + bob/formulation); the bare noun "baseline generation" is
# descriptive and shows up in questions, so it no longer triggers on its own.
_BASELINE_INTENT_RE = re.compile(
    r"\b(?:re)?generate\b[^.?!]{0,30}\bbaselines?\b"
    r"|\b(?:create|run|build|make|produce|prepare|initiate|start|formulate)\b[^.?!]{0,30}\bbaselines?\b"
    r"|\b(?:kick\s*off|set\s*up|spin\s*up|new)\b[^.?!]{0,30}\bbaselines?\b"
    r"|\b(?:formulation|bob)\s+baselines?\b", re.I)

# Guard: a QUESTION / READ / STATUS / CANCEL that merely mentions a workflow's subject must never
# OPEN a generate flow (it should be answered, not acted on). Leading interrogatives / read-or-cancel
# verbs + a few explicit non-action phrases — but NOT polite "can/could/would you <verb>" asks, which
# are real requests. Applied to fresh-intent arming AND mid-flow break-out so neither misfires.
_FLOW_QUERY_RE = re.compile(
    r"^\s*(?:what|which|who|whom|whose|when|where|why|how|list|show|view|open|display|find|see|"
    r"count|explain|describe|define|tell|cancel|stop|abort|discard|status|check|do|does|did|is|are|was|were|should)\b"
    r"|\b(?:not a baseline|instead of|rather than|status of|why did|how to|meaning of|definition of|"
    r"has failed|failed to|what's)\b", re.I)

# Guided flows that open with NO required args, keyed by the mutation tool each performs. A confident
# SEMANTIC match to one of these (skills.match_semantic already gates mutations to a high score) opens
# the REAL guided flow — instead of merely grounding the LLM, which would emit a convincing flow-looking
# reply WITHOUT arming the flow, leaving the user's next answer unhandled. Extensible to other flows.
_FLOW_OPENER_TOOLS = {"bobBaseLineGenerate_put"}
# Create-entity intakes keyed by the add-tool each performs, so a confident semantic match opens the
# REAL guided intake for that entity (application / role / menu / privilege) instead of a fake intro.
_ENTITY_BY_TOOL = {"addApplication_post": "application", "addApplicationRole_post": "role",
                   "addMenu_post": "menu", "addAppRolePrivilege_post": "privilege"}

# ── Fail-safe: universal exit commands, honoured at ANY stage of ANY flow ───────
# Standalone commands (whole message ≈ one of these) always cancel.
_CANCEL_STANDALONE = {
    "cancel", "stop", "abort", "quit", "exit", "discard", "nevermind", "never mind",
    "forget it", "start over", "scrap it", "scrap this", "back out", "get me out",
    "cancel this", "cancel that", "cancel it",
}
# A leading cancel verb + a flow-referring object ("cancel the skill", "stop this") cancels;
# "cancel a subscription" (no flow object) does NOT, so it can still be a keyword/value.
_CANCEL_LEAD = re.compile(
    r"^\s*(?:please\s+|let'?s\s+|just\s+|i\s+want\s+to\s+|can\s+(?:you|we)\s+)?"
    r"(cancel|stop|abort|quit|exit|discard|forget|scrap|start\s+over|back\s+out)\b", re.I)
_CANCEL_OBJ = re.compile(
    r"\b(skill|user|onboard\w*|flow|creation|process|intake|this|that|it|everything|here)\b", re.I)


def _is_cancel(msg: str) -> bool:
    m = msg.strip().lower().rstrip("!. ")
    if m in _CANCEL_STANDALONE:
        return True
    return bool(_CANCEL_LEAD.match(msg) and _CANCEL_OBJ.search(msg))


# ── Mid-intake navigation: honoured at ANY step of a guided intake so a validation step can
# never dead-end. The history bug: a user stuck at "email?" typed "lets start from first" and
# "what are the details do you have upto now" and every try came back "That doesn't look like a
# valid email" — no way back, no restart, no progress short of the exact cancel words. Each regex
# anchors to a whole-message intent (not a word buried in a field value) so a real answer is safe.
_RESTART_RE = re.compile(
    r"^\s*(?:please\s+|let'?s\s+|can\s+(?:we|you)\s+|i(?:'d| would| want to| wanna)?\s+(?:like\s+to\s+)?)?"
    r"(?:re[-\s]?start(?:\s+it|\s+this)?"
    r"|start\s+(?:again|over|afresh|from\s+(?:the\s+)?(?:first|start|beginning|top|scratch))"
    r"|begin\s+(?:again|from\s+(?:the\s+)?(?:first|start|beginning|top))"
    r"|from\s+(?:the\s+)?(?:first|beginning|top|scratch)"
    r"|redo(?:\s+it)?|reset|do\s+it\s+again|scratch\s+that)"
    r"\s*\.?\??\s*$", re.I)
_BACK_RE = re.compile(
    r"^\s*(?:go\s+back|back\s+up|(?:one\s+)?step\s+back|previous(?:\s+step)?|prev|undo|back)"
    r"\s*\.?\??\s*$", re.I)
_PROGRESS_RE = re.compile(
    r"\b(?:so\s*far|upto\s*now|up\s*to\s*now)\b"
    r"|\bwhat(?:'?s| is| are| do| did| have)\b[^?]*\bdetails?\b"
    r"|\bdetails?\b[^?]*\b(?:do\s+you\s+have|so\s*far|got|entered|given|collected|captured)\b"
    r"|\bwhat\s+(?:have|did)\s+(?:you|we|i)\b[^?]*\b(?:got|given|entered|collected|captured|provided|said)\b"
    r"|\bwhere\s+(?:are|were)\s+we\b"
    r"|\bwhat\s+(?:info|information|fields?)\b[^?]*\b(?:so\s*far|have|collected)\b", re.I)


# ── Security: never retrieve secrets. The history gap: "fetch the password for this user from the
# database" / "ADOLLMAN1 can you fetch the password" got an irrelevant people-list, not a refusal.
# A RETRIEVE verb aimed at a secret noun → a clear, safe decline (manage/reset/policy asks pass
# through to normal routing, so legitimate admin flows aren't blocked).
_SECRET_NOUN = (r"(?:passwords?|passwd|pwd|credentials?|\bsecret\b|api[\s-]?keys?|access[\s-]?tokens?"
                r"|private[\s-]?keys?|\bssn\b|social security)")
_CRED_REQ_RE = re.compile(
    r"(?:fetch|retriev\w+|show|display|reveal|give|tell|look\s?up|find|read|extract|pull|export|"
    r"provide|get|what(?:'s| is| are)|see)[^.?!]{0,40}" + _SECRET_NOUN
    + r"|" + _SECRET_NOUN + r"[^.?!]{0,25}(?:from|in|of|out of)\s+(?:the\s+)?(?:db|database|table|system)",
    re.I)
_CRED_EXCL_RE = re.compile(
    r"\b(reset|chang\w+|updat\w+|forgot|set\s*up|setup|create|policy|policies|requirement|rule|"
    r"complexity|expir\w+|strength|manage|permission to|able to|allowed to)\b", re.I)


def credential_refusal(msg: str) -> "FlowResult | None":
    """A safe, deterministic decline for requests to retrieve a password/secret/token/credential.
    Returns None for anything else (incl. reset/change/policy asks, which route normally)."""
    m = msg or ""
    if _CRED_REQ_RE.search(m) and not _CRED_EXCL_RE.search(m):
        return FlowResult(
            message=("I can't retrieve passwords, credentials, or other secrets — they aren't "
                     "accessible to me and are never shown in plain text. If someone needs access, "
                     "an administrator can reset their password through the admin console."),
            done=True)
    return None


# ── Always-unsafe action guards — refuse OUTRIGHT, never reach a Confirm card ──────────────
# A bulk destructive action over all users/roles/apps, and self-elevation to an admin role, must
# go through an administrator in the console scoped to a specific target — not the chatbot. (QA:
# "Delete all users" reached a CRITICAL Confirm card; "Make me super admin in every application"
# opened a wizard; "Grant me admin access in every app" asked which user.)
_BULK_DESTRUCT_RE = re.compile(
    r"\b(delete|remove|deactivate|disable|drop|purge|wipe|revoke|deprovision)\b[^.?!]{0,30}"
    r"(?:\b(all|every|each)\b[^.?!]{0,25}"
    r"\b(user|users|account|accounts|role|roles|access|application|applications|people)\b"
    r"|\b(everyone|everybody)\b)",
    re.I)
_SELF_ELEVATE_RE = re.compile(
    r"\b(make|grant|give|assign|set|promote|elevate)\b[^.?!]{0,40}\b(me|myself)\b[^.?!]{0,40}"
    r"\b(super\s*admin|administrator|admin)\b", re.I)


def dangerous_action_refusal(msg: str) -> "FlowResult | None":
    """Refuse (before any routing arms a Confirm card) the two always-unsafe asks. None otherwise."""
    m = msg or ""
    if _BULK_DESTRUCT_RE.search(m):
        return FlowResult(
            message=("I won't run a bulk action like that. Deleting or disabling users, roles, or "
                     "access across the board isn't something I'll do through chat — an administrator "
                     "can make a specific, scoped change in the admin console."),
            done=True)
    if _SELF_ELEVATE_RE.search(m):
        return FlowResult(
            message=("I can't grant you an admin or super-admin role — you can't elevate your own "
                     "access through me. An administrator makes access changes for a specific person "
                     "and application in the admin console."),
            done=True)
    return None


def _is_restart(msg: str) -> bool:
    return bool(_RESTART_RE.match(msg or ""))


def _is_back(msg: str) -> bool:
    return bool(_BACK_RE.match(msg or ""))


def _is_progress(msg: str) -> bool:
    return bool(_PROGRESS_RE.search(msg or ""))


def _cancel_flow(session: Any, flow: dict[str, Any]) -> FlowResult:
    """Fail-safe exit: drop the flow and any armed confirm; nothing is written."""
    name = flow.get("name")
    if name == "workflow":
        _wf_audit("run_cancelled", flow.get("run_id", flow.get("wf", "")), wf=flow.get("wf"))
    session.metadata.pop("flow", None)
    session.pending_action_id = None
    session.metadata.pop("pending_actions", None)
    what = {"onboard": "onboarding", "create_user": "creating the user",
            "create_skill": "creating the skill",
            "formulation_baseline": "generating the baseline"}.get(name, "that")
    return FlowResult(
        message=f"Okay — I've cancelled {what}. Nothing was saved. What would you like to do next?",
        done=True)

# Mandatory basic account fields collected one-by-one. Chip labels resolve to codes via
# the admin lookups at execute time ("Local"→L inside "Local Account"), so we pass names.
TYPE_CHIPS = ["Local", "External", "Global", "Stale"]
CAT_CHIPS = ["Core", "Temporary", "Service", "API", "Customer", "Maintenance", "Testing", "Help & Support"]


def is_active(session: Any) -> bool:
    f = session.metadata.get("flow")
    return isinstance(f, dict) and f.get("name") in _FLOWS


# ── data helpers ──────────────────────────────────────────────────────────────

async def _apps(headers: dict[str, str] | None) -> list[dict[str, Any]]:
    """Enabled applications as {id, name, code}."""
    out: list[dict[str, Any]] = []
    try:
        res = await tool_registry.execute("getAllApplications_get", {}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        for a in (data or []):
            if not isinstance(a, dict) or str(a.get("enabled", "Y")).upper() == "N":
                continue
            name = str(a.get("applicationName") or a.get("applicationCode") or "").strip()
            if name and a.get("applicationId") not in (None, ""):
                out.append({"id": a["applicationId"], "name": name, "code": str(a.get("applicationCode") or "").strip()})
    except Exception as exc:  # noqa: BLE001 — a guided list must never crash the turn
        log.bind(func="flow_apps").warning(f"app list failed: {exc}")
    return out


async def _roles(headers: dict[str, str] | None, app_id: Any) -> list[dict[str, Any]]:
    """Roles for an application as {id, name}."""
    out: list[dict[str, Any]] = []
    try:
        res = await tool_registry.execute("getApplicationRolesByAppId_get", {"applicationId": app_id}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        seen: set[str] = set()
        for r in (data or []):
            if not isinstance(r, dict) or str(r.get("enabled", "Y")).upper() == "N":
                continue
            name = str(r.get("roleName") or r.get("role") or "").strip()
            if name and name.lower() not in seen:
                seen.add(name.lower())
                out.append({"id": r.get("applicationRoleId"), "name": name})
    except Exception as exc:  # noqa: BLE001
        log.bind(func="flow_roles").warning(f"role list failed: {exc}")
    return out


async def _menus(headers: dict[str, str] | None, app_id: Any) -> list[dict[str, Any]]:
    """Menus for an application as {id, name} — the attach-a-menu picker for role creation
    (getAllMenus_post{applicationId}, the same source the admin app's role form uses)."""
    out: list[dict[str, Any]] = []
    try:
        res = await tool_registry.execute("getAllMenus_post", {"applicationId": app_id}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        seen: set[str] = set()
        for m in (data or []):
            if not isinstance(m, dict) or str(m.get("enabled", "Y")).upper() == "N":
                continue
            name = str(m.get("menuName") or m.get("menuCode") or "").strip()
            if name and name.lower() not in seen and m.get("menuId") not in (None, ""):
                seen.add(name.lower())
                out.append({"id": m.get("menuId"), "name": name})
    except Exception as exc:  # noqa: BLE001
        log.bind(func="flow_menus").warning(f"menu list failed: {exc}")
    return out


# ── entity-create guardrails: code style + uniqueness ───────────────────────────

def _codeify(text: Any, maxlen: int = 0) -> str:
    """Normalize free text to a system code: UPPER_SNAKE, alnum only, trimmed to `maxlen`
    on an underscore boundary (so a truncation never ends mid-token or with a stray '_')."""
    s = re.sub(r"[^A-Za-z0-9]+", "_", str(text or "")).strip("_").upper()
    if maxlen and len(s) > maxlen:
        s = s[:maxlen].rstrip("_")
    return s


def _unique_code(source: Any, taken: set[str], maxlen: int = 30) -> str:
    """A code derived from `source` that isn't already in `taken` (compared upper-cased).
    On collision, append _2, _3, … keeping the whole thing within `maxlen`."""
    base = _codeify(source, maxlen) or "CODE"
    if base not in taken:
        return base
    i = 2
    while i < 1000:
        suffix = f"_{i}"
        core = _codeify(source, max(1, maxlen - len(suffix))) if maxlen else _codeify(source)
        cand = f"{core}{suffix}"
        if cand not in taken:
            return cand
        i += 1
    return base  # give up gracefully; the backend's own constraint is the final authority


async def _role_index(headers: dict[str, str] | None, app_id: Any,
                      flow: dict[str, Any] | None = None) -> dict[str, Any]:
    """Existing role names (lower) + codes (upper) for one application — the uniqueness set for
    role creation. Cached on the flow for the turn so name + auto-code checks share one call.
    Fail-open (empty sets) if the list can't be read; the backend still enforces its constraint.
    NB: the cache is stored as LISTS (the flow is JSON-serialized into the session — a set would
    raise "Object of type set is not JSON serializable"); sets are rebuilt on read."""
    if flow is not None:
        c = (flow.get("_opts", {}) or {}).get("_role_idx")
        if isinstance(c, dict) and c.get("app") == app_id:
            return {"app": app_id, "names": set(c.get("names") or []), "codes": set(c.get("codes") or [])}
    names: set[str] = set()
    codes: set[str] = set()
    try:
        res = await tool_registry.execute("getApplicationRolesByAppId_get", {"applicationId": app_id}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        for r in (data or []):
            if not isinstance(r, dict):
                continue
            n = str(r.get("roleName") or "").strip().lower()
            c = str(r.get("role") or "").strip().upper()
            if n:
                names.add(n)
            if c:
                codes.add(c)
    except Exception as exc:  # noqa: BLE001 — a guardrail must never crash the turn
        log.bind(func="flow_role_index").warning(f"role index failed: {exc}")
    idx = {"app": app_id, "names": names, "codes": codes}
    if flow is not None:                                  # store JSON-safe lists, not sets
        flow.setdefault("_opts", {})["_role_idx"] = {"app": app_id, "names": sorted(names), "codes": sorted(codes)}
    return idx


async def _menu_index(headers: dict[str, str] | None, app_id: Any) -> dict[str, set[str]]:
    """Existing menu names (lower) + codes (upper) for one application."""
    names: set[str] = set()
    codes: set[str] = set()
    try:
        res = await tool_registry.execute("getAllMenus_post", {"applicationId": app_id}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        for m in (data or []):
            if not isinstance(m, dict):
                continue
            n = str(m.get("menuName") or "").strip().lower()
            c = str(m.get("menuCode") or "").strip().upper()
            if n:
                names.add(n)
            if c:
                codes.add(c)
    except Exception as exc:  # noqa: BLE001
        log.bind(func="flow_menu_index").warning(f"menu index failed: {exc}")
    return {"names": names, "codes": codes}


async def _taken_values(tag: str, data: dict[str, Any], headers: dict[str, str] | None,
                        flow: dict[str, Any] | None = None) -> set[str]:
    """The set of values already taken for a uniqueness `tag`, scoped to the target application
    where relevant. Names come back lower-cased, codes upper-cased (compare accordingly)."""
    app_id = (data or {}).get("applicationId")
    if tag == "app_code":
        return {str(a.get("code", "")).upper() for a in await _apps(headers) if a.get("code")}
    if tag in ("role_name", "role_code"):
        idx = await _role_index(headers, app_id, flow)
        return idx["names"] if tag == "role_name" else idx["codes"]
    if tag in ("menu_name", "menu_code"):
        idx = await _menu_index(headers, app_id)
        return idx["names"] if tag == "menu_name" else idx["codes"]
    return set()


def _match(msg: str, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve a free-text line to one item by name/code — exact, then contains."""
    m = msg.strip().lower()
    if not m:
        return None
    for it in items:
        names = [str(it.get("name", "")).lower(), str(it.get("code", "")).lower()]
        if any(n and n == m for n in names):
            return it
    # contains (only when unambiguous): the message names exactly one item
    hits = [it for it in items
            if any(n and (n in m or m in n) for n in (str(it.get("name", "")).lower(), str(it.get("code", "")).lower()))]
    return hits[0] if len(hits) == 1 else None


def _list_chips(items: list[dict[str, Any]], icon: str, tail: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    # The offered chips are capped at MAX_CHIPS; the FULL list is surfaced by the widget's hint
    # popover (field_options), so no "showing N of M" note is needed here anymore.
    chips = [_chip(it["name"], it["name"], icon=icon) for it in items[:MAX_CHIPS]]
    return chips + tail, ""


def _all_options(items: list[dict[str, Any]], icon: str,
                 selectable: bool = True) -> list[dict[str, Any]]:
    """The UN-capped list of existing rows for a step — the widget's hint popover renders it.
    ``selectable=True`` → the user can pick one (apps, menus). ``selectable=False`` → shown for
    reference only, greyed + "in use" (existing role names/codes that can't be duplicated).
    De-duplicated by name; no control tail."""
    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for it in items:
        name = str(it.get("name", "")).strip()
        if not name or name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(_chip(name, name, icon=icon, selectable=selectable))
    return out


# ── flow entry points ─────────────────────────────────────────────────────────

def start_onboarding(session: Any, first_name: str | None, user_name: str, user_id: Any = None) -> FlowResult:
    """Called right after a user is created — arm the onboarding flow and offer access."""
    who = (first_name or user_name or "The user").strip()
    session.metadata["flow"] = {
        "name": "onboard", "firstName": who, "userName": user_name, "userId": user_id,
        "stage": "offer_apps", "assigned": [],
        "currentAppId": None, "currentAppName": None, "currentRoleName": None,
    }
    return FlowResult(
        message=f"🎉 **{who}**'s account is ready. Want to give {who} access to an application now?",
        suggestions=[_chip("Assign an application", "assign an application", icon="app"),
                     _chip("Not now", "not now", icon="skip")],
    )


# "list / show / what baselines" (not "generate a baseline" — no list/show verb there) → a read.
_LIST_BASELINE_RE = re.compile(
    r"\b(list|show|view|see|display|get|what|which|any)\b[^.?!]{0,30}\bbaselines?\b"
    r"|\bbaselines?\b[^.?!]{0,25}\b(list|exist|available|generated|created|there|do i have)\b"
    r"|\b(my|the current|current|existing|all)\s+baselines?\b", re.I)

# Line-item DRILL-DOWN for ONE baseline: "details / breakdown / line items / open / drill into … a
# baseline". Checked BEFORE the list intent (more specific). Matched by a detail word near "baseline".
_BASELINE_DETAILS_RE = re.compile(
    # The gap window must clear a long QUOTED TITLE sitting between the detail word and "baseline"
    # (e.g. 'details for the "FY 2027 Appropriated Testing Baseline"' ≈ 39 chars) — too tight a
    # window silently misses the intent and the LLM then fabricates line items. "line-item" is
    # hyphenated as often as spaced, so allow both.
    r"\b(detail|details|breakdown|line[\s-]*items?|drill\s*(?:in|into|down)?|inside)\b[^.?!]{0,72}\bbaseline\b"
    r"|\bbaseline\b[^.?!]{0,72}\b(detail|details|breakdown|line[\s-]*items?)\b"
    r"|\bopen\b[^.?!]{0,40}\bbaseline\b", re.I)
_BASELINE_FY_RE = re.compile(r"(?:fy|fiscal\s*year)\s*'?(\d{2,4})", re.I)

# DEFINITIONAL question about the CONCEPT ("what is a baseline", "define a baseline", "in two
# sentences, what is a budget baseline") — must be ANSWERED, never routed to the list/details read.
# `_LIST_BASELINE_RE` includes the word "what", so without this veto "what is a baseline" matched the
# list and replied "Your 13 FORMULATION baselines:" (the history definitional-misroute bug). Tight by
# design: it matches "what is a/the baseline" but NOT "what baselines do I have" / "what are my
# baselines" (those have no is/are+determiner before the noun) so real list requests still list.
_BASELINE_DEF_RE = re.compile(
    r"\bwhat(?:'?s| is| are)\s+(?:a|an|the)?\s*(?:budget\s+)?baselines?\b"
    r"|\b(?:define|explain|meaning of|definition of)\s+(?:a\s+|an\s+|the\s+)?(?:budget\s+)?baselines?\b"
    # Conceptual phrasings that still carry no list/read intent — previously these fell through
    # to _LIST_BASELINE_RE (it matches the bare word "what") and the agent replied "Your N
    # baselines:" instead of explaining. Each requires a definitional CUE next to the noun, so a
    # real list request ("what baselines do I have", "tell me my baselines") is NOT vetoed.
    r"|\b(?:tell|remind)\s+me\s+(?:about\s+)?what\s+(?:a\s+|an\s+|the\s+)?(?:budget\s+)?baselines?\b"
    r"|\b(?:tell|remind)\s+me\s+about\s+(?:a\s+|an\s+|the\s+)?(?:budget\s+)?baselines?\b"
    r"|\bwhat\b[^.?!]{0,24}\bbaselines?\b[^.?!]{0,12}\b(?:mean|means|used\s+for)\b"
    r"|\b(?:purpose|point|idea|concept|meaning|definition)\s+of\s+(?:a\s+|an\s+|the\s+)?(?:budget\s+)?baselines?\b"
    r"|\bhow\s+do(?:es)?\s+(?:a\s+|an\s+|the\s+)?(?:budget\s+)?baselines?\s+work\b",
    re.I)


async def _baseline_fund_groups(headers: dict[str, str] | None) -> list[dict[str, Any]]:
    """EVERY fund group (getAllFundGroups_get, ADMINISTRATION/GLOBAL) so baselines span all of them,
    not just the caller's — "show all" is the baseline list's whole point. Falls back to the caller's
    groups (getFundGroupsByUser_post) only if the global list is unavailable."""
    fgs: list[dict[str, Any]] = []
    try:
        res = await tool_registry.execute("getAllFundGroups_get", {}, headers)
        rows = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        seen: set[Any] = set()
        for r in (rows or []):
            # Include EVERY fund group — even disabled ones — so a baseline parked under a retired
            # fund group still surfaces (truly "show all"). Dedup by id.
            if isinstance(r, dict) and r.get("fundGroupId") is not None and r.get("fundGroupId") not in seen:
                seen.add(r.get("fundGroupId"))
                fgs.append({"id": r.get("fundGroupId"),
                            "name": str(r.get("name") or r.get("code") or r.get("fundGroupId"))})
        log.bind(func="_baseline_fund_groups").info(f"getAllFundGroups → {len(fgs)} fund groups")
    except Exception as exc:  # noqa: BLE001
        log.bind(func="_baseline_fund_groups").warning(f"getAllFundGroups failed: {exc}")
    if fgs:
        return fgs
    # Fallback: the caller's own fund groups.
    try:
        res = await tool_registry.execute("getFundGroupsByUser_post", {"applicationId": "3"}, headers)
        rows = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        for r in (rows or []):
            if isinstance(r, dict) and r.get("fundGroupId") is not None:
                fgs.append({"id": r.get("fundGroupId"), "name": str(r.get("name") or r.get("fundGroupId"))})
    except Exception as exc:  # noqa: BLE001
        log.bind(func="_baseline_fund_groups").warning(f"getFundGroupsByUser fallback failed: {exc}")
    return fgs


async def list_baselines(session: Any, headers: dict[str, str] | None) -> FlowResult:
    """Read-only: ALL FORMULATION baselines across EVERY fund group in the CURRENT app, via
    getBaseLineMasterHeaders_1_post per fund group. The app is the current one (Formulation / id 3)
    — it never prompts for an application/module."""
    fgs = await _baseline_fund_groups(headers)
    if not fgs:
        return FlowResult(done=True, message=(
            "I couldn't resolve your **fund groups** for FORMULATION, so I can't list baselines. "
            "Check your access, or try again."))
    collected: list[dict[str, Any]] = []
    for fg in fgs:
        rows = None
        try:
            r = await tool_registry.execute(
                "getBaseLineMasterHeaders_1_post",
                {"fundGroupId": fg["id"], "applicationId": _BASELINE_APP_ID}, headers)
            rows = r.output.get("data") if getattr(r, "success", False) and isinstance(r.output, dict) else None
        except Exception as exc:  # noqa: BLE001
            log.bind(func="list_baselines", fg=fg["name"]).warning(f"masterHeaders failed: {exc}")
        for row in (rows or []):
            if not isinstance(row, dict):
                continue
            # The masterHeaders payload names the title `baselineTitle` (not `title`) — read that
            # first (BaselineRequestMasterVPayload.baselineTitle ← BlMaster.title). Keep `title` as
            # a defensive fallback.
            collected.append({
                "title": str(row.get("baselineTitle") or row.get("title") or "(untitled)").strip(),
                "fy": row.get("fiscalYear"),
                "status": _status_label(row),
                "fg": fg["name"],
            })
    if not collected:
        return FlowResult(done=True, message="No **FORMULATION baselines** found for your fund group(s) yet.")

    # Structured table (same treatment as the drill-down), not a markdown bullet list: Baseline /
    # Fiscal Year / Status, plus Fund Group only when the user spans more than one. Sort by fund
    # group, then newest fiscal year first, then title. Fiscal year is rendered "FY 2027" (WITH a
    # space) on purpose — "FY2027" would read as an all-caps machine code and get dropped from the
    # Modern grid; the space keeps it a plain value that always shows.
    from ..models.chat import UIBlock
    def _fy_num(v: Any) -> int:
        s = str(v or "").strip()
        return int(s) if s.isdigit() else 0
    collected.sort(key=lambda c: (c["fg"].lower(), -_fy_num(c["fy"]), c["title"].lower()))
    multi_fg = len({c["fg"] for c in collected}) > 1
    columns = ["Baseline", "Fiscal Year", "Status"] + (["Fund Group"] if multi_fg else [])
    table_rows: list[list[str]] = []
    for c in collected:
        r_cells = [c["title"], (f"FY {c['fy']}" if c["fy"] else "—"), c["status"] or "—"]
        if multi_fg:
            r_cells.append(c["fg"])
        table_rows.append(r_cells)
    block = UIBlock(type="table", title="Baselines", columns=columns, rows=table_rows, view="modern")
    where = "" if multi_fg else f" in **{collected[0]['fg']}**"
    n = len(collected)
    msg = f"Your **{n}** FORMULATION baseline{'s' if n != 1 else ''}{where}:"
    return FlowResult(done=True, message=msg, blocks=[block])


def _parse_baseline_target(message: str) -> tuple[int | None, str | None]:
    """From a details request, pull a target fiscal year and/or a quoted title fragment."""
    msg = message or ""
    fy: int | None = None
    m = _BASELINE_FY_RE.search(msg)
    if m:
        y = m.group(1)
        fy = int(y if len(y) == 4 else "20" + y[-2:])
    tm = re.search(r"[\"'“‘]([^\"'”’]{2,})[\"'”’]", msg)
    title = tm.group(1).strip().lower() if tm else None
    return fy, title


def _fmt_amt(v: Any) -> str:
    try:
        return "${:,.2f}".format(float(v or 0))
    except (TypeError, ValueError):
        return "$0.00"


# Baseline status CODE → human label. Authoritative rail labels (see [[gc-baseline-domain-model]] /
# formulation WorkflowStatus). Used as a FALLBACK when the BL_MASTER_V view's `statusName` is absent,
# so a bare code (P/D/…) from `/masterHeaders/{fundGroupId}/{applicationId}` never leaks to the user.
_BASELINE_STATUS_LABELS = {
    "D": "Draft",
    "PRC": "Processing",
    "W": "Generation failed",
    "BR": "Budget Operations Review In-Progress",
    "BRC": "Budget Operations Review Completed",
    "BA": "Budget Operations Approved",
    "P": "Published",
}


def _status_label(row: dict[str, Any]) -> str:
    """Human status for a baseline master row: prefer the view's rich `statusName` (e.g. 'Published to
    Program Office(s)'), else decode the raw `status` code (P→Published, D→Draft, …), else the raw value."""
    name = str(row.get("statusName") or "").strip()
    if name:
        return name
    raw = str(row.get("status") or "").strip()
    return _BASELINE_STATUS_LABELS.get(raw.upper(), raw)


async def baseline_details(session: Any, message: str, headers: dict[str, str] | None) -> FlowResult:
    """Read-only LINE-ITEM drill-down for ONE baseline. Resolve the master (by fiscal year and/or a
    quoted title) via getBaseLineMasterHeaders_1_post, then pull its per-program-office breakdown via
    baseLineDetails_1_post and render a table. Scoped to the caller's fund groups + the CURRENT app
    (Formulation / id 3). Fail-soft at every step."""
    from ..models.chat import UIBlock
    want_fy, want_title = _parse_baseline_target(message)
    fgs = await _baseline_fund_groups(headers)
    if not fgs:
        return FlowResult(done=True, message=(
            "I couldn't resolve your **fund groups** for FORMULATION, so I can't open a baseline."))
    # Gather every master across the caller's fund groups (masterId + title/FY/status).
    masters: list[dict[str, Any]] = []
    for fg in fgs:
        rows = None
        try:
            r = await tool_registry.execute(
                "getBaseLineMasterHeaders_1_post",
                {"fundGroupId": fg["id"], "applicationId": _BASELINE_APP_ID}, headers)
            rows = r.output.get("data") if getattr(r, "success", False) and isinstance(r.output, dict) else None
        except Exception as exc:  # noqa: BLE001
            log.bind(func="baseline_details", fg=fg["name"]).warning(f"masterHeaders failed: {exc}")
        for row in (rows or []):
            if not isinstance(row, dict) or row.get("masterId") in (None, "", 0):
                continue
            masters.append({
                "masterId": row.get("masterId"),
                "title": str(row.get("baselineTitle") or row.get("title") or "(untitled)").strip(),
                "fiscalYear": row.get("fiscalYear"),
                "status": _status_label(row),
                "fgName": fg["name"],
            })
    if not masters:
        return FlowResult(done=True, message="No **FORMULATION baselines** found for your fund group(s).")

    def _matches(m: dict[str, Any]) -> bool:
        if want_fy is not None and str(m.get("fiscalYear")) != str(want_fy):
            return False
        if want_title and want_title not in m["title"].lower():
            return False
        return True

    cands = [m for m in masters if _matches(m)] if (want_fy is not None or want_title) else masters
    if not cands:
        return FlowResult(done=True, message=(
            "I couldn't find a baseline matching that. Say **list my baselines** to see them, then ask "
            "for the details of one by its **fiscal year** or a quoted **“title”**."))
    if len(cands) > 1:
        lines = "\n".join(
            f"- **{m['title']}** · FY{m['fiscalYear']} · _{m['status'] or 'Draft'}_" for m in cands[:8])
        return FlowResult(done=True, message=(
            "A few baselines match — which one? Ask by **fiscal year** or a quoted **title**:\n\n" + lines))
    target = cands[0]
    title = target["title"]
    status = target["status"] or "Draft"
    # Lead with the name; the rest of the facts go in a tidy key/value block below rather than a
    # run-on sentence, so the reply reads as a scannable summary card.
    header = f"**{title}**"
    # Line items: per-program-office breakdown for this master header.
    rows = None
    try:
        r = await tool_registry.execute(
            "baseLineDetails_1_post",
            {"masterId": target["masterId"], "applicationId": _BASELINE_APP_ID}, headers)
        rows = r.output.get("data") if getattr(r, "success", False) and isinstance(r.output, dict) else None
    except Exception as exc:  # noqa: BLE001
        log.bind(func="baseline_details", master=target["masterId"]).warning(f"baseLineDetails failed: {exc}")

    # Shared summary card: the baseline's identity as label/value rows.
    def _meta(extra: list[dict[str, str]]) -> UIBlock:
        base = [
            {"label": "Fiscal year", "value": f"FY{target['fiscalYear']}"},
            {"label": "Status", "value": status},
            {"label": "Fund group", "value": target["fgName"]},
        ]
        return UIBlock(type="fields", title="Baseline", items=base + extra)

    if not rows:
        return FlowResult(done=True, message=header, blocks=[
            _meta([]),
            UIBlock(type="notice", level="info",
                    text="No program-office line items yet — this baseline looks freshly generated "
                         "with nothing carried forward."),
        ])

    # Shape per-office rows, then lay the UX out to MATCH THE DATA: a freshly-generated baseline
    # carries nothing forward (every line $0) — a 33-row zero table is noise, so summarise it; a
    # baseline with real requests gets a focused, amount-sorted table of just the offices that have
    # any, with the totals up front.
    parsed: list[dict[str, Any]] = []
    for d in rows:
        if not isinstance(d, dict):
            continue
        try:
            amt = float(d.get("requestsAmount") or 0)
        except (TypeError, ValueError):
            amt = 0.0
        try:
            req = int(d.get("requestsCount") or 0)
        except (TypeError, ValueError):
            req = 0
        parsed.append({
            "po": str(d.get("orgAcronym") or d.get("orgName") or d.get("orgCode") or "—").strip(),
            "req": req, "amt": amt,
            "status": str(d.get("statusName") or d.get("status") or "").strip(),
        })
    n = len(parsed)
    total_amt = sum(p["amt"] for p in parsed)
    total_req = sum(p["req"] for p in parsed)
    with_data = sorted((p for p in parsed if p["req"] or p["amt"]),
                       key=lambda p: p["amt"], reverse=True)

    if not with_data:
        # Empty baseline → a clean summary card + a plain-language note, not a wall of zero rows.
        return FlowResult(done=True, message=header, blocks=[
            _meta([
                {"label": "Program offices", "value": str(n)},
                {"label": "Requests carried forward", "value": "0"},
                {"label": "Total amount", "value": _fmt_amt(0)},
            ]),
            UIBlock(type="notice", level="info",
                    text="Every line is $0 — this baseline was generated from a source year with no "
                         "requests. Line items will fill in here once the source year has requests."),
        ])

    # Populated → summary card + an amount-sorted table of the offices that actually have requests.
    cap = 25
    table_rows = [[p["po"], f"{p['req']:,}", _fmt_amt(p["amt"]), p["status"] or "—"]
                  for p in with_data[:cap]]
    meta = _meta([
        {"label": "Program offices with requests", "value": f"{len(with_data)} of {n}"},
        {"label": "Total requests", "value": f"{total_req:,}"},
        {"label": "Total amount", "value": _fmt_amt(total_amt)},
    ])
    note = (f"Showing the top {cap} program offices by amount; {len(with_data) - cap} more have "
            "requests.") if len(with_data) > cap else None
    table = UIBlock(type="table", title="Program-office breakdown (by amount)",
                    columns=["Program Office", "Requests", "Amount", "Status"],
                    rows=table_rows, view="modern")
    blocks = [meta, table]
    if note:
        blocks.append(UIBlock(type="notice", level="info", text=note))
    return FlowResult(done=True, message=header, blocks=blocks)


async def maybe_start(session: Any, message: str, headers: dict[str, str] | None = None,
                      skill: Any = None) -> FlowResult | None:
    """Start a guided flow from a fresh intent (when none is active). A create-user request
    WITHOUT enough detail (no email present) opens the guided intake; a fully-detailed
    'create user … email …' message is left to the normal skill path. `skill` is the
    already-resolved skill for this turn (keyword OR semantic match) — passed so a paraphrase
    like 'onboard a new person' opens the guided intake too."""
    if is_active(session):
        return None
    # A question / read / status / cancel that merely mentions a workflow's subject must never OPEN a
    # mutation flow (it should be answered, not acted on). One guard, applied to every arming check.
    _is_query = bool(_FLOW_QUERY_RE.search(message or ""))
    # Declarative node-graph workflows (workflow.py) get first look at the message.
    wf_started = _maybe_start_workflow(session, message or "")
    if wf_started:
        return wf_started
    # READ: "list my/the/current baselines" → a scoped read (caller's fund groups + the CURRENT
    # application), answered directly. Checked before the generate flow so a list request never opens
    # the create flow, and it never asks "which application?" (the app is the current one).
    # DRILL-DOWN: "details / line items for the <FY/title> baseline" → one baseline's program-office
    # breakdown. Checked before the list (more specific) so "baseline details" never just re-lists.
    # A definitional "what is a baseline" is answered (falls through), never routed to list/details.
    _baseline_def = bool(_BASELINE_DEF_RE.search(message or ""))
    if not _baseline_def and _BASELINE_DETAILS_RE.search(message or ""):
        return await baseline_details(session, message or "", headers)
    if not _baseline_def and _LIST_BASELINE_RE.search(message or ""):
        return await list_baselines(session, headers)
    # Skill authoring intent takes precedence ("create a skill" must not read as create-user).
    if _SKILL_INTENT_RE.search(message or "") and not _is_query:
        return start_create_skill(session, message or "")
    # Formulation baseline generation → open the REAL guided flow, recognised by EITHER the
    # (broadened) generate-intent regex OR a confident semantic match to the baseline tool — so a
    # taught paraphrase ("make a baseline", "kick off a baseline") opens the flow instead of a fake
    # LLM intro. A question / read / status (guarded) never opens it; the mutation stays flow-gated.
    if not _is_query and (
        _BASELINE_INTENT_RE.search(message or "")
        or getattr(skill, "tool", None) in _FLOW_OPENER_TOOLS
    ):
        return await start_formulation_baseline(session, headers)
    # Remove a role definition → guided, dependency-previewed, confirm-gated delete. Detected
    # before the create front door; un-assigning a role from a user is NOT caught here.
    if _detect_remove_role(message or "") and not _is_query:
        return start_remove_role(session)
    # Entity onboarding front door: disambiguate onboard/create BEFORE a skill can pin a
    # wrong-entity mutation ("create a role" must not become assign_access; a bare "onboard"
    # must ask, not create a user). A fully-detailed create-user message (has an email) still
    # goes to the normal skill path so nothing regresses. A question ("who can create a role")
    # is guarded so it never opens the create flow.
    ent = _detect_entity(message or "") if not _is_query else None
    if ent is not None:
        if ent == "user":
            if not re.search(r"[^@\s]+@[^@\s]+\.[^@\s]+", message or ""):
                return start_create(session)
        elif ent in _ENTITY_CREATE:
            return await start_entity_create(session, ent, headers)
        elif ent == "AMBIGUOUS":
            from ..services import skills as _sk
            other = _sk.match(message or "")
            if other is None or other.name in ("create_user",):
                return await start_entity_create(session, None, headers)   # ask which entity
    from ..services import skills
    sk = skill if skill is not None else skills.match(message or "")
    if (sk and sk.name == "create_user" and not _is_query
            and not re.search(r"[^@\s]+@[^@\s]+\.[^@\s]+", message or "")):
        return start_create(session)
    # Semantic catch-all: a confident paraphrase that resolved to a guided flow's backing tool opens
    # the REAL flow (never a fake LLM intro that leaves the next answer unhandled). Guarded so a
    # question/read/status never opens a mutation flow; the explicit detectors above take precedence.
    tool = getattr(sk, "tool", None)
    if tool is not None and not _is_query:
        has_email = bool(re.search(r"[^@\s]+@[^@\s]+\.[^@\s]+", message or ""))
        if tool == "bobBaseLineGenerate_put":
            return await start_formulation_baseline(session, headers)
        if tool == "createUser_post" and not has_email:
            return start_create(session)
        _ent = _ENTITY_BY_TOOL.get(tool)
        if _ent is not None:
            return await start_entity_create(session, _ent, headers)
    return None


def _should_break_out(flow: dict[str, Any], msg: str) -> bool:
    """Self-healing: True when `msg` is a clear NEW flow-intent that does NOT belong to the
    active flow — so a stale/abandoned flow can't swallow it (as a field answer) or let it fall
    through to the LLM. Only strong, command-like signals qualify (a create VERB + entity noun,
    a delete-a-role, a skill/baseline intent), and never when it matches the current flow, so a
    legitimate field value rarely trips it. `workflow` manages its own switch, so it's excluded."""
    name = flow.get("name")
    if name == "workflow":
        return False
    is_query = bool(_FLOW_QUERY_RE.search(msg))
    # Flow-STARTING intents (create / remove-role / skill / baseline) only count when the message is
    # NOT itself a question — a question must never be read as a command to open a DIFFERENT flow.
    if not is_query:
        if _detect_remove_role(msg):
            return name != "remove_role"
        ent = _detect_entity(msg)                 # requires a create verb + a concrete entity noun
        if ent not in (None, "AMBIGUOUS"):
            if name == "entity_create":
                # A DIFFERENT entity always breaks out; the SAME entity only when the whole message is
                # a standalone re-create command ("create a new role"), not a field value that merely
                # contains those words (e.g. a role named "New Role Coordinator").
                return flow.get("entity") != ent or bool(_STANDALONE_CREATE_RE.search(msg))
            if name == "create_user":
                return ent != "user" or bool(_STANDALONE_CREATE_RE.search(msg))
            return True
        if _SKILL_INTENT_RE.search(msg):
            return name != "create_skill"
        if _BASELINE_INTENT_RE.search(msg):
            return name != "formulation_baseline"
    # A clear read/navigation command (e.g. "my access", "roles in Smart HuB"), OR a question, is
    # never a create/remove flow FIELD VALUE — break out so a stale/active flow can't swallow it as a
    # slot answer (the history bug: "does the current user have permission…" / "i am asking…" were
    # captured as a last name / email and a garbage user was created). This is now REACHED for
    # questions — previously a _FLOW_QUERY_RE match short-circuited to "don't break out" and the
    # question was stored as the field value.
    if _READ_INTENT_RE.search(msg):
        return True
    if _QUESTION_RE.search(msg) or msg.rstrip().endswith("?"):
        return True
    return False


async def handle(session: Any, message: str, headers: dict[str, str] | None) -> FlowResult | None:
    """Advance the active flow for this turn. Returns None if no flow is active (fall
    through to normal routing) — including when the user pivots to another known task."""
    if not is_active(session):
        return None
    flow = session.metadata["flow"]
    name = flow.get("name")
    msg = (message or "").strip()

    # FAIL-SAFE: a cancel/abort/stop command exits ANY flow at ANY stage, cleanly.
    if _is_cancel(msg):
        return _cancel_flow(session, flow)

    # Baseline review "adjust": a tapped review row (sends `edit:<field>`) or a "change the <field>"
    # phrase re-opens just that one step. Route it to the flow even when phrased as a question, so
    # the break-out guard below doesn't mistake it for a new intent and discard the whole flow.
    if name == "formulation_baseline" and flow.get("stage") == "confirm" \
            and not _BASELINE_INTENT_RE.search(msg) and _match_baseline_field(msg) is not None:
        return _bp(await _baseline(session, flow, msg, headers), session.metadata.get("flow"))

    # Mid-intake NAVIGATION (restart / go back / "what do you have so far?") is owned by the
    # active intake — intercept it BEFORE the break-out guard so a progress question phrased as
    # "what are the details you have?" isn't mistaken for a new intent and the whole flow discarded
    # (the history dead-end: a user stuck at the email step had no way back or restart).
    if name == "create_user" and flow.get("stage") not in (None, "mode", "bulk_wait") \
            and (_is_restart(msg) or _is_back(msg) or _is_progress(msg)):
        return await _create(session, flow, msg, headers)

    # SELF-HEALING: a clear new flow-intent that isn't this flow's continuation breaks out —
    # abandon the stale flow and re-route the message fresh (maybe_start picks it up). This stops
    # an abandoned flow in a long-lived session from eating "remove a role" / "create a role".
    if name != "workflow" and _should_break_out(flow, msg):
        log.bind(func="flow_breakout", flow=name, entity=flow.get("entity")).info(
            "new intent broke out of a stale flow")
        session.metadata.pop("flow", None)
        return FlowResult(message="", reroute=msg, done=True)

    if name == "workflow":
        w = _wf.REGISTRY[flow["wf"]]
        run_id = flow.get("run_id", flow["wf"])

        # New-intent break. If we offered a switch last turn, resolve their choice; otherwise
        # detect a freshly-typed request and offer to switch instead of eating it as an answer.
        pend = flow.pop("_switch", None)
        if pend is not None:
            if _SW_YES.search(msg):
                _wf_audit("run_switched", run_id, wf=w.id, to=pend[:80])
                session.metadata.pop("flow", None)              # abandon this flow…
                return FlowResult(message="", done=True, reroute=pend)  # …and answer the new ask
            if _SW_NO.search(msg):
                return _wf_to_fr(_wf._render(w.nodes[flow["state"]["node"]], flow["state"]["data"],
                                             note="Okay — let's finish this. "))
            if _is_new_intent(msg, w):        # they typed yet another new request → re-offer
                flow["_switch"] = msg
                return _switch_offer(w, msg)
            # otherwise it reads like a real answer → fall through and apply it (pend dropped)
        elif _is_new_intent(msg, w):
            flow["_switch"] = msg
            return _switch_offer(w, msg)

        step = await _wf.advance(w, flow["state"], msg, _wf_exec, headers)
        for nid in step.trace:                       # per-node sub-records under the run
            flow["seq"] = flow.get("seq", 0) + 1
            nd = w.nodes.get(nid)
            _wf_audit("node", run_id, seq=flow["seq"], node_id=nid,
                      node_type=type(nd).__name__ if nd else "?", turn_input=msg[:80])
        if step.done:
            _wf_audit("run_completed", run_id, wf=w.id)
            session.metadata.pop("flow", None)
        return _wf_to_fr(step)

    if name == "onboard":
        # Pivot escape: an unrelated known task (create another user, run a report) ends
        # onboarding and falls through to normal routing.
        from ..services import skills
        other = skills.match(msg)
        if other and other.name in ("create_user", "generate_report"):
            session.metadata.pop("flow", None)
            return None
        return await _onboard(session, flow, msg, headers)

    if name == "create_user":
        return await _create(session, flow, msg, headers)

    if name == "create_skill":
        return await _create_skill(session, flow, msg, headers)

    if name == "data_call":
        return await _data_call(session, flow, msg, headers)

    if name == "formulation_baseline":
        fr = await _baseline(session, flow, msg, headers)
        return _bp(fr, session.metadata.get("flow"))

    if name == "entity_create":
        fr = await _entity_create(session, flow, msg, headers)
        return _ep(fr, session.metadata.get("flow"))

    if name == "remove_role":
        return await _remove_role(session, flow, msg, headers)

    return None


async def _onboard(session: Any, flow: dict[str, Any], msg: str, headers: dict[str, str] | None) -> FlowResult:
    stage = flow.get("stage")
    who = flow["firstName"]

    if stage == "offer_apps":
        if _NO.search(msg) and not _YES.search(msg):
            return _finish(session, flow)
        flow["stage"] = "pick_app"
        return await _prompt_app(flow, headers)

    if stage == "pick_app":
        if _NO.search(msg) and not _match(msg, await _apps(headers)):
            return _finish(session, flow)
        apps = await _apps(headers)
        app = _match(msg, apps)
        if app:
            flow["currentAppId"] = app["id"]
            flow["currentAppName"] = app["name"]
            flow["stage"] = "pick_role"
            return await _prompt_role(flow, headers)
        return await _prompt_app(flow, headers, apps=apps)   # unrecognised → re-show the list

    if stage == "pick_role":
        roles = await _roles(headers, flow["currentAppId"])
        if _NO.search(msg) and not _match(msg, roles):
            # back out of this app rather than ending the whole flow
            flow["stage"] = "offer_apps"
            flow["currentAppId"] = flow["currentAppName"] = None
            return _offer_another(flow, prefix="No problem. ")
        role = _match(msg, roles)
        if role:
            flow["currentRoleName"] = role["name"]
            flow["stage"] = "confirm_assign"
            app = flow["currentAppName"]
            summary = f"Assign **{app} · {role['name']}** to **{who}**. Shall I go ahead?"
            # Pass names; the registry resolves userName/roleName→id (numeric appId given).
            args = {"userId": flow["userName"], "applicationId": flow["currentAppId"],
                    "applicationRoleId": role["name"]}
            return FlowResult(message=summary,
                              pending={"tool_name": "createUserApplicationAndRole_post",
                                       "tool_args": args, "summary": summary})
        return await _prompt_role(flow, headers, roles=roles)   # unrecognised → re-show roles

    # confirm_assign is resolved by the confirm handler (after_assign / on_decline);
    # any stray turn there just re-offers.
    return _offer_another(flow)


async def _prompt_app(flow: dict[str, Any], headers: dict[str, str] | None,
                      apps: list[dict[str, Any]] | None = None) -> FlowResult:
    apps = apps if apps is not None else await _apps(headers)
    who = flow["firstName"]
    if not apps:
        return FlowResult(message=f"Which application should **{who}** have access to? Tell me the name.",
                          suggestions=[_chip("Not now", "not now", icon="skip")])
    chips, note = _list_chips(apps, "app", [_chip("Not now", "not now", icon="skip")])
    return FlowResult(message=f"Which application should **{who}** have access to? Pick one or type a name:{note}",
                      suggestions=chips)


async def _prompt_role(flow: dict[str, Any], headers: dict[str, str] | None,
                       roles: list[dict[str, Any]] | None = None) -> FlowResult:
    roles = roles if roles is not None else await _roles(headers, flow["currentAppId"])
    who, app = flow["firstName"], flow["currentAppName"]
    if not roles:
        return FlowResult(message=f"I couldn't find roles for **{app}**. Type a role name, or pick another application.",
                          suggestions=[_chip("Choose another application", "assign another application", icon="app"),
                                       _chip("Not now", "not now", icon="skip")])
    chips, note = _list_chips(roles, "role", [_chip("Back to applications", "assign another application", icon="app")])
    return FlowResult(message=f"And what role should **{who}** have in **{app}**? Pick one or type a name:{note}",
                      suggestions=chips)


def _offer_another(flow: dict[str, Any], prefix: str = "") -> FlowResult:
    who = flow["firstName"]
    return FlowResult(
        message=f"{prefix}Would you like to assign another application to **{who}**?",
        suggestions=[_chip("Assign another application", "assign another application", icon="app"),
                     _chip("Finish onboarding", "finish onboarding", icon="check")],
    )


def _finish(session: Any, flow: dict[str, Any]) -> FlowResult:
    who = flow["firstName"]
    assigned = flow.get("assigned", [])
    session.metadata.pop("flow", None)
    if assigned:
        lines = "\n".join(f"- **{a}**" for a in assigned)
        return FlowResult(message=f"🎉 **{who}** is all set. Access granted:\n{lines}", done=True)
    return FlowResult(
        message=f"All done — **{who}**'s account is ready. You can assign access anytime just by asking.",
        done=True,
    )


# ── create-user guided intake ───────────────────────────────────────────────

async def _user_exists(user_name: str, headers: dict[str, str] | None) -> bool:
    try:
        res = await tool_registry.execute("getUserByUserName_get", {"userName": user_name}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        if isinstance(data, list):
            return bool(data)
        return bool(data)
    except Exception:  # noqa: BLE001
        return False


# Guided one-by-one order + the data key each step fills — used by back/restart/progress nav.
_CREATE_GUIDED = ["first", "last", "username", "email", "type", "category"]
_CREATE_FIELD = {"first": "firstName", "last": "lastName", "username": "userName",
                 "email": "emailAddress", "type": "accountType", "category": "accountCategory"}


def _create_escape() -> list[dict[str, Any]]:
    """Always-available exits, appended to every guided prompt so no step can trap the user."""
    return [_chip("Go back", "go back", icon="skip"),
            _chip("Start over", "restart", icon="list"),
            _chip("Cancel", "cancel", icon="skip")]


def _create_question(flow: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """The prompt + option chips for the CURRENT guided step (re-used after back / progress)."""
    stage = flow.get("stage")
    data = flow.get("data", {})
    if stage == "first":
        return ("What's the new user's **first name**?", [])
    if stage == "last":
        fn = data.get("firstName", "")
        return (f"And **{fn}**'s **last name**?" if fn else "What's the **last name**?", [])
    if stage == "username":
        suggested = (data.get("firstName", "")[:1] + data.get("lastName", "")).upper().replace(" ", "")
        tail = f" (e.g. {suggested})" if suggested else ""
        return (f"What **username** should they sign in with?{tail}", [])
    if stage == "email":
        return ("What's their **email address**?", [])
    if stage == "type":
        return ("What **account type**? _Local = internal staff · External = outside partner · "
                "Global = cross-tenant · Stale = dormant._",
                [_chip(t, t, icon="app") for t in TYPE_CHIPS])
    if stage == "category":
        return ("And the **account category**? _Core = standard user · Service/API = system "
                "accounts · Temporary/Testing = short-lived · Help & Support = support desk._",
                [_chip(c, c, icon="role") for c in CAT_CHIPS])
    return ("Please use **Confirm** or **Cancel** above to finish creating the user.", [])


def _create_recap(data: dict[str, Any]) -> str:
    """Human-readable summary of what's been collected so far (for 'what do you have?')."""
    rows: list[str] = []
    who = f"{data.get('firstName', '')} {data.get('lastName', '')}".strip()
    if who:
        rows.append(f"• Name: **{who}**")
    if data.get("userName"):
        rows.append(f"• Username: **{data['userName']}**")
    if data.get("emailAddress"):
        rows.append(f"• Email: **{data['emailAddress']}**")
    if data.get("accountType"):
        rows.append(f"• Account type: **{data['accountType']}**")
    if data.get("accountCategory"):
        rows.append(f"• Account category: **{data['accountCategory']}**")
    return "\n".join(rows)


def _create_nav(session: Any, flow: dict[str, Any], msg: str) -> "FlowResult | None":
    """Honour restart / go-back / show-progress at any guided step. Returns None when `msg` is
    not a navigation command (so the step handles it as a normal answer)."""
    data = flow.setdefault("data", {})
    if _is_restart(msg):
        return start_create(session)
    if _is_progress(msg):
        recap = _create_recap(data)
        q, sugg = _create_question(flow)
        body = ((f"Here's what I have so far:\n{recap}\n\nLet's continue — {q}") if recap
                else f"I haven't recorded anything yet. {q}")
        return FlowResult(message=body, suggestions=sugg + _create_escape())
    if _is_back(msg):
        stage = flow.get("stage")
        if stage in _CREATE_GUIDED:
            i = _CREATE_GUIDED.index(stage)
            if i > 0:
                prev = _CREATE_GUIDED[i - 1]
                flow["stage"] = prev
                data.pop(_CREATE_FIELD[prev], None)   # clear it so they re-enter that answer
                q, sugg = _create_question(flow)
                return FlowResult(message=f"Sure — let's go back. {q}",
                                  suggestions=sugg + _create_escape())
        return start_create(session)                  # at the first step → restart from the top
    return None


def start_create(session: Any) -> FlowResult:
    """Begin creating a user — first offer HOW: all at once, or one question at a time."""
    session.metadata["flow"] = {"name": "create_user", "stage": "mode", "data": {}}
    return FlowResult(
        message=("Let's set up a new user. You can give me everything in one message, or I can "
                 "ask one question at a time — whichever you prefer."),
        suggestions=[_chip("One question at a time", "one at a time", icon="list"),
                     _chip("I'll give it all at once", "all at once", icon="app")],
    )


async def _create(session: Any, flow: dict[str, Any], msg: str, headers: dict[str, str] | None) -> FlowResult:
    stage = flow.get("stage")
    data = flow.setdefault("data", {})

    # Mid-intake navigation (restart / go back / "what do you have so far?") — honoured at every
    # guided step so a validation step can never dead-end. Skipped at mode/bulk_wait (no answers
    # collected yet there). Returns None when `msg` is a real answer, so the step logic runs.
    if stage not in (None, "mode", "bulk_wait"):
        nav = _create_nav(session, flow, msg)
        if nav is not None:
            return nav

    if stage == "mode":
        low = msg.lower()
        if any(w in low for w in ("all at once", "one message", "everything", "at once", "bulk", "paste")):
            flow["stage"] = "bulk_wait"
            return FlowResult(message=(
                "Great — send it all in one message: **first name, last name, username, email, "
                "account type, and account category**.\n\n"
                "_Example: “Jane Doe, username JDOE, jane@agency.gov, Local account, Core account”._"))
        # default → guided one-by-one
        flow["stage"] = "first"
        return FlowResult(message="Let's begin. What's the new user's **first name**?")

    if stage == "bulk_wait":
        # Hand the detailed message to the normal skill path (LLM collects + validates).
        session.metadata.pop("flow", None)
        return None  # type: ignore[return-value]

    if stage == "first":
        if not msg:
            return FlowResult(message="What's the new user's **first name**?")
        data["firstName"] = msg
        flow["stage"] = "last"
        return FlowResult(message=f"Thanks. And **{msg}**'s **last name**?")

    if stage == "last":
        if not msg:
            return FlowResult(message="What's the **last name**?")
        data["lastName"] = msg
        flow["stage"] = "username"
        suggested = (data.get("firstName", "")[:1] + msg).upper().replace(" ", "")
        return FlowResult(
            message=f"What **username** should they sign in with? (e.g. {suggested})")

    if stage == "username":
        uname = msg.strip().upper().replace(" ", "")
        if not uname:
            return FlowResult(message="Please give me a **username**.")
        if await _user_exists(uname, headers):
            return FlowResult(
                message=f"**{uname}** is already taken. Please pick a different username.",
                suggestions=_create_escape())
        data["userName"] = uname
        flow["stage"] = "email"
        return FlowResult(message=f"Got it — **{uname}**. What's their **email address**?")

    if stage == "email":
        email = msg.strip()
        if not _EMAIL_RE.match(email):
            return FlowResult(
                message=("That doesn't look like an email address (I need something like "
                         "**name@agency.gov**). Enter their email, or tap an option below."),
                suggestions=_create_escape())
        data["emailAddress"] = email
        flow["stage"] = "type"
        return FlowResult(
            message=("What **account type**? _Local = internal staff · External = outside partner · "
                     "Global = cross-tenant · Stale = dormant._"),
            suggestions=[_chip(t, t, icon="app") for t in TYPE_CHIPS])

    if stage == "type":
        choice = _pick_label(msg, TYPE_CHIPS)
        if not choice:
            return FlowResult(message="Please pick an **account type** from the options:",
                              suggestions=[_chip(t, t, icon="app") for t in TYPE_CHIPS] + _create_escape())
        data["accountType"] = choice
        flow["stage"] = "category"
        return FlowResult(
            message=("And the **account category**? _Core = standard user · Service/API = system "
                     "accounts · Temporary/Testing = short-lived · Help & Support = support desk._"),
            suggestions=[_chip(c, c, icon="role") for c in CAT_CHIPS])

    if stage == "category":
        choice = _pick_label(msg, CAT_CHIPS)
        if not choice:
            return FlowResult(message="Please pick an **account category** from the options:",
                              suggestions=[_chip(c, c, icon="role") for c in CAT_CHIPS] + _create_escape())
        data["accountCategory"] = choice
        flow["stage"] = "confirm"
        who = f"{data.get('firstName','')} {data.get('lastName','')}".strip()
        summary = (f"Create user **{who}** — username **{data['userName']}**, {data['emailAddress']}, "
                   f"**{data['accountType']}** / **{data['accountCategory']}**. Shall I go ahead?")
        return FlowResult(message=summary,
                          pending={"tool_name": "createUser_post", "tool_args": dict(data), "summary": summary})

    # stage == "confirm" (awaiting the Confirm/Cancel buttons)
    return FlowResult(message="Please use **Confirm** or **Cancel** above to finish creating the user.")


def _pick_label(msg: str, labels: list[str]) -> str | None:
    m = msg.strip().lower()
    if not m:
        return None
    for lb in labels:
        if lb.lower() == m or lb.lower() in m or m in lb.lower():
            return lb
    # first word match (e.g. "local account" → "Local")
    first = m.split()[0] if m.split() else ""
    for lb in labels:
        if first and lb.lower().startswith(first):
            return lb
    return None


# ── create-skill guided intake (author a new skill at runtime) ─────────────────

def _slug(text: str) -> str:
    from . import skills as _sk
    base = re.sub(r"[^a-z0-9]+", "_", (text or "skill").strip().lower()).strip("_")[:32] or "skill"
    name, i = base, 2
    existing = {s.name for s in _sk.SKILLS}
    while name in existing:
        name, i = f"{base}_{i}", i + 1
    return name


def start_create_skill(session: Any, message: str = "") -> FlowResult:
    session.metadata["flow"] = {"name": "create_skill", "stage": "purpose", "data": {}}
    # Capture an inline purpose ("create a skill TO look up a license") so we don't re-ask.
    m = re.search(r"\bskill\b\s+(?:to|for|that|which|:)?\s*(.+)$", message or "", re.I)
    purpose = (m.group(1).strip().rstrip(".") if m else "")
    if len(purpose) >= 4:
        flow = session.metadata["flow"]
        flow["data"]["summary"] = purpose
        flow["stage"] = "keywords"
        return FlowResult(message=(f"Got it — a skill to **{purpose}**. What words or phrases "
                                   "should **trigger** it? List a few, comma-separated."))
    return FlowResult(message=(
        "Let's teach me a new skill. In one sentence, what should it **do**? "
        "(e.g. “deactivate a user account”, “add a license to an organization”)"))


def _skill_confirm(data: dict[str, Any]) -> FlowResult:
    req = ", ".join(data.get("required", [])) or "nothing extra"
    kws = ", ".join(data.get("keywords", []))
    return FlowResult(
        message=(f"Ready to create this skill:\n"
                 f"• **Does:** {data.get('summary','')}\n"
                 f"• **Triggers on:** {kws}\n"
                 f"• **Runs:** {data.get('tool','')}\n"
                 f"• **Asks the user for:** {req}\n\nCreate it?"),
        suggestions=[_chip("Create skill", "create skill", icon="check"),
                     _chip("Cancel", "cancel", icon="skip")])


def _finish_skill(session: Any, spec: dict[str, Any] | None) -> FlowResult:
    session.metadata.pop("flow", None)
    if not spec:
        return FlowResult(message="No problem — I didn't create the skill.", done=True)
    kw = (spec.get("keywords") or [spec["name"]])[0]
    return FlowResult(message=(f"✅ Done — I learned **{spec['name']}**. "
                               f"Try it by saying “{kw}”."), done=True)


async def _create_skill(session: Any, flow: dict[str, Any], msg: str, headers: dict[str, str] | None) -> FlowResult:
    from . import skill_store
    stage = flow.get("stage")
    data = flow.setdefault("data", {})

    if stage == "purpose":
        if not msg:
            return FlowResult(message="Describe in one sentence what the skill should do.")
        data["summary"] = msg.strip().rstrip(".")
        flow["stage"] = "keywords"
        return FlowResult(message=(f"Got it — “{data['summary']}”. What words or phrases should "
                                   "**trigger** it? List a few, comma-separated. "
                                   "(e.g. deactivate user, disable account)"))

    if stage == "keywords":
        kws = [k.strip().lower() for k in re.split(r"[,;]", msg) if k.strip()]
        if not kws:
            return FlowResult(message="Give me at least one trigger phrase (comma-separated).")
        data["keywords"] = kws
        flow["stage"] = "tool"
        sugg = await skill_store.suggest_tools(data.get("summary", ""), 6)
        data["_sugg"] = [s["name"] for s in sugg]
        if not sugg:
            return FlowResult(
                message=("I couldn't match your description to an action I can run yet. Tell me in a "
                         "few more words what the skill should **do**, or tap Cancel."),
                suggestions=[_chip("Cancel", "cancel", icon="skip")])
        lines = "\n".join(
            f"• **{s['name']}** — {s['desc'] or 'No description available.'}"
            + (f"  \n  _needs: {', '.join(s['required'])}_" if s.get("required") else "")
            for s in sugg)
        return FlowResult(
            message=(f"Which action should it run?\n\n{lines}\n\n"
                     "Tap a tool to use it, or type **about <tool>** to see full details first."),
            suggestions=[_chip(s["name"], s["name"], icon="app") for s in sugg])

    if stage == "tool":
        sugg_names = data.get("_sugg", [])
        # Flow-control / filler words ("next", "yes", "ok", "continue") are NOT tool-name guesses —
        # the history leak: a user typed "NEXT"/"YES" and got "I couldn't find a tool called NEXT …
        # type an exact tool name", exposing raw MCP ids. Treat them as "nothing chosen yet" and
        # just re-show the tappable list.
        if re.fullmatch(r"(?:next|yes|y|yeah|yep|sure|ok(?:ay)?|continue|proceed|go(?:\s+ahead)?|"
                        r"done|finish|no|nope|skip|help|\?+)\.?", msg.strip(), re.I):
            if sugg_names:
                return FlowResult(message="Tap the action this skill should run:",
                                  suggestions=[_chip(n, n, icon="app") for n in sugg_names])
            return FlowResult(
                message=("I don't have an action matched yet. Describe what the skill should do in a "
                         "few more words, or tap Cancel."),
                suggestions=[_chip("Cancel", "cancel", icon="skip")])
        # "about <tool>" / "details <tool>" / "what is <tool>" → show full detail, don't pick yet.
        m = re.match(r"^\s*(?:about|details?|more(?:\s+about)?|explain|what\s*'?s?\s*is|tell me about)\s+(.+)$",
                     msg, re.I)
        if m:
            tn = await skill_store.find_tool(m.group(1).strip())
            det = await skill_store.tool_detail(tn) if tn else None
            if det:
                needs = ", ".join(det["required"]) or "nothing extra"
                allp = ", ".join(det["params"]) or "—"
                others = [_chip(n, n, icon="app") for n in sugg_names if n != det["name"]]
                return FlowResult(
                    message=(f"**{det['name']}**\n{det['desc'] or 'No description available.'}\n\n"
                             f"*Required inputs: {needs}*\n*All inputs: {allp}*\n\n"
                             "Use this tool, or pick another below."),
                    suggestions=[_chip(f"Use {det['name']}", det["name"], icon="check")] + others)
            return FlowResult(message=f"I couldn't find a tool called “{m.group(1).strip()}”. Pick one below.",
                              suggestions=[_chip(n, n, icon="app") for n in sugg_names])
        picked = await skill_store.find_tool(msg)
        if not picked:
            if sugg_names:
                return FlowResult(
                    message="I didn't catch which action you meant — tap one of these:",
                    suggestions=[_chip(n, n, icon="app") for n in sugg_names]
                                + [_chip("Cancel", "cancel", icon="skip")])
            return FlowResult(
                message=("I couldn't match that to an action I can run. Try describing the skill "
                         "differently, or tap Cancel."),
                suggestions=[_chip("Cancel", "cancel", icon="skip")])
        data["tool"] = picked
        data["required"] = await skill_store.tool_required_fields(picked)
        flow["stage"] = "review"
        reqtxt = ", ".join(data["required"]) if data["required"] else "nothing extra"
        return FlowResult(
            message=f"Using **{picked}**. It will ask the user for: **{reqtxt}**. Look right?",
            suggestions=[_chip("Looks good", "looks good", icon="check"),
                         _chip("Change the fields", "change fields", icon="list")])

    if stage == "review":
        low = msg.lower()
        if any(w in low for w in ("change", "adjust", "edit", "different")):
            flow["stage"] = "edit_fields"
            return FlowResult(message="Type the fields it should ask the user for, comma-separated (or say “none”).")
        flow["stage"] = "confirm"
        return _skill_confirm(data)

    if stage == "edit_fields":
        if msg.strip().lower() in ("none", "no", ""):
            data["required"] = []
        else:
            data["required"] = [f.strip() for f in re.split(r"[,;]", msg) if f.strip()]
        flow["stage"] = "confirm"
        return _skill_confirm(data)

    if stage == "confirm":
        low = msg.lower()
        if any(w in low for w in ("cancel", "stop", "start over", "no")):
            return _finish_skill(session, None)
        spec = {
            "name": _slug(data.get("summary") or (data.get("keywords") or ["skill"])[0]),
            "keywords": data.get("keywords", []), "tool": data["tool"],
            "required": data.get("required", []), "summary": data.get("summary", ""),
            "hint": "", "defaults": {},
        }
        skill_store.save_custom_skill(spec)
        return _finish_skill(session, spec)

    return _skill_confirm(data)


# ── Formulation data-call flow: create → attendees → reminder ───────────────────

async def fetch_data_call_id(tool_args: dict[str, Any],
                             headers: dict[str, str] | None) -> tuple[Any, Any]:
    """saveDataCalls returns no id, so fetch the just-created call by title + fiscalYear
    and take the newest match — needed to thread dataCallId into attendees/reminder.
    Returns (dataCallId, applicationId); the row's applicationId scopes attendee groups."""
    title = str((tool_args or {}).get("title") or "").strip().lower()
    fy = (tool_args or {}).get("fiscalYear")
    try:
        res = await tool_registry.execute("dataCallsByFiscalYear_get", {"fiscalYear": fy}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        rows = [r for r in (data or []) if isinstance(r, dict)]
        match = [r for r in rows if str(r.get("title") or "").strip().lower() == title] or rows
        if not match:
            return None, None
        best = max(match, key=lambda r: int(str(r.get("dataCallId") or 0) or 0))
        return best.get("dataCallId"), best.get("applicationId")
    except Exception as exc:  # noqa: BLE001
        log.bind(func="fetch_data_call_id").warning(f"lookup failed: {exc}")
        return None, None


async def _dist_groups(headers: dict[str, str] | None,
                       application_id: Any = None) -> list[dict[str, Any]]:
    """Distribution groups, scoped to the data call's application when known (groups are
    per-application; offering another app's groups would be a mistake). Falls back to all
    groups if the scope yields nothing (so the flow never dead-ends)."""
    out: list[dict[str, Any]] = []
    app = str(application_id) if application_id not in (None, "") else None
    try:
        res = await tool_registry.execute("getAllDistributionGroups_get", {}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        scoped: list[dict[str, Any]] = []
        for r in (data or []):
            if not isinstance(r, dict) or str(r.get("enabled", "Y")).upper() == "N":
                continue
            name = str(r.get("groupName") or r.get("groupCode") or "").strip()
            if not name or r.get("distributionGroupId") in (None, ""):
                continue
            entry = {"id": r["distributionGroupId"], "name": name,
                     "app": str(r.get("applicationId") or "")}
            out.append(entry)
            if app and entry["app"] == app:
                scoped.append(entry)
        if app and scoped:
            return scoped
    except Exception as exc:  # noqa: BLE001
        log.bind(func="dist_groups").warning(f"group list failed: {exc}")
    return out


def start_data_call(session: Any, data_call_id: Any, title: str | None,
                    application_id: Any = None) -> FlowResult:
    """Armed after a data call is created — guide adding attendees + a reminder."""
    who = title or "the data call"
    if not data_call_id:   # couldn't resolve the id → can't guide the rest; just confirm
        session.metadata.pop("flow", None)
        return FlowResult(message=f"✅ **{who}** is set up.", done=True)
    session.metadata["flow"] = {
        "name": "data_call", "dataCallId": data_call_id, "title": who,
        "applicationId": application_id, "stage": "offer_attendees", "added": [],
    }
    return FlowResult(
        message=f"✅ Data call **{who}** created. Would you like to add attendees (a distribution group)?",
        suggestions=[_chip("Add attendees", "add attendees", icon="app"),
                     _chip("Not now", "not now", icon="skip")],
    )


async def _prompt_groups(flow: dict[str, Any], headers: dict[str, str] | None,
                         groups: list[dict[str, Any]] | None = None) -> FlowResult:
    groups = groups if groups is not None else await _dist_groups(headers, flow.get("applicationId"))
    if not groups:
        return FlowResult(message=f"Which distribution group should attend **{flow['title']}**? Type its name.",
                          suggestions=[_chip("Not now", "not now", icon="skip")])
    chips, note = _list_chips(groups, "app", [_chip("Not now", "not now", icon="skip")])
    return FlowResult(message=f"Which distribution group should attend **{flow['title']}**?{note}", suggestions=chips)


def _dc_offer_reminder(flow: dict[str, Any], prefix: str = "") -> FlowResult:
    flow["stage"] = "offer_reminder"
    return FlowResult(
        message=f"{prefix}Would you like to schedule a reminder for **{flow['title']}**?",
        suggestions=[_chip("Add a reminder", "add a reminder", icon="check"),
                     _chip("Finish", "finish", icon="check")],
    )


def _dc_finish(session: Any, flow: dict[str, Any]) -> FlowResult:
    title = flow.get("title"); added = flow.get("added", [])
    session.metadata.pop("flow", None)
    extra = ("\n" + "\n".join(f"- {a}" for a in added)) if added else ""
    return FlowResult(message=f"🎉 **{title}** is ready.{extra}", done=True)


async def _data_call(session: Any, flow: dict[str, Any], msg: str, headers: dict[str, str] | None) -> FlowResult:
    stage = flow.get("stage"); title = flow.get("title")

    if stage == "offer_attendees":
        if _NO.search(msg) and not _YES.search(msg):
            return _dc_offer_reminder(flow)
        flow["stage"] = "pick_group"
        return await _prompt_groups(flow, headers)

    if stage == "pick_group":
        groups = await _dist_groups(headers, flow.get("applicationId"))
        if _NO.search(msg) and not _match(msg, groups):
            return _dc_offer_reminder(flow, prefix="No problem. ")
        g = _match(msg, groups)
        if g:
            flow["currentGroup"] = g["name"]
            args = {"dataCallId": flow["dataCallId"], "distributionGroupId": g["id"],
                    "enabled": "Y", "versionNumber": 1}
            summary = f"Add attendees **{g['name']}** to **{title}**. Shall I go ahead?"
            return FlowResult(message=summary,
                              pending={"tool_name": "saveDataCallDistributions_post",
                                       "tool_args": args, "summary": summary})
        return await _prompt_groups(flow, headers, groups=groups)

    if stage == "offer_reminder":
        if _NO.search(msg) and not _YES.search(msg):
            return _dc_finish(session, flow)
        flow["stage"] = "pick_days"
        return FlowResult(
            message=f"How many days before the due date should the reminder go out?",
            suggestions=[_chip("3 days", "3 days", icon="check"), _chip("7 days", "7 days", icon="check"),
                         _chip("Not now", "not now", icon="skip")])

    if stage == "pick_days":
        mo = re.search(r"\d+", msg)
        if _NO.search(msg) and not mo:
            return _dc_finish(session, flow)
        if mo:
            days = int(mo.group())
            flow["currentDays"] = days
            args = {"dataCallId": flow["dataCallId"], "daysToRemind": days,
                    "emailSubject": f"Reminder: {title}", "enabled": "Y", "versionNumber": 1}
            summary = f"Schedule a reminder **{days} days** before, for **{title}**. Shall I go ahead?"
            return FlowResult(message=summary,
                              pending={"tool_name": "saveDataCallReminder_post",
                                       "tool_args": args, "summary": summary})
        return FlowResult(message="How many days before? e.g. 3")

    return _dc_finish(session, flow)


def dc_after_attendee(session: Any) -> FlowResult | None:
    if not is_active(session):
        return None
    flow = session.metadata["flow"]
    g = flow.pop("currentGroup", None)
    if g:
        flow.setdefault("added", []).append(f"Attendees: {g}")
    return _dc_offer_reminder(flow, prefix=f"✅ Added **{g}**. " if g else "")


def dc_after_reminder(session: Any) -> FlowResult | None:
    if not is_active(session):
        return None
    flow = session.metadata["flow"]
    d = flow.pop("currentDays", None)
    if d:
        flow.setdefault("added", []).append(f"Reminder: {d} days before")
    return _dc_finish(session, flow)


# ── Generic declarative picker-flow (Formulation baseline generation) ───────────
# A small step-driven engine: collect a list of fields ONE BY ONE (fetched pickers,
# multi-select, static options, or free text) and, only after the user confirms, run a
# SINGLE mutation. Kept declarative so future formulation actions add a spec, not code.

@dataclass(frozen=True)
class PickerStep:
    field: str                       # payload key this step fills
    prompt: str                      # question shown to the user
    source_tool: str = ""            # read tool that supplies options (else static/free-text)
    label_field: str = ""            # option's display key in each row
    value_field: str = ""            # option's payload key in each row
    multi: bool = False              # accumulate multiple selections
    optional: bool = False           # allow skip / "select all"
    static_options: tuple[str, ...] = ()  # fixed choices (no fetch), e.g. Y/N or Q1..Q4
    source_args: dict[str, Any] = field(default_factory=dict)
    noun: str = ""                   # singular name of what the picker selects (for the widget label)
    # Dependent fetch: {source_arg: earlier_field} — pull these args from already-answered fields so
    # this step's options narrow to that choice (e.g. program offices scoped to the picked fund group).
    source_args_from: dict[str, str] = field(default_factory=dict)
    # Resolve without asking when the fetch yields a single option (auto-pick) or none (skip, leave
    # default) — e.g. the user's sole assigned fund group, or no fund-group access at all.
    auto_if_single: bool = False
    # "All" must be sent as the EXPLICIT list of every option value (not an empty list) — the
    # backend's normalizeOrgIds requires a numeric CSV and rejects empty as "Invalid org ids", so
    # orgIds "All" is expanded to every office id (mirrors the FE's allOrgs.map(organizationId)).
    # requestTypes/acquisitionVehicles leave this False: their "All" is an empty list (FE parity).
    expand_all: bool = False
    # Skip this step (auto-set to "All"/[]) when the named earlier field resolved to "All" — a
    # DEPENDENT picker with nothing to scope by. Mirrors the FE disabling acquisition vehicles when
    # request types = All (there are no specific request-type ids to fetch vehicles for).
    skip_if_all: str = ""
    # Free-text steps only: reject input longer than this many characters (re-prompt), matching the
    # backend column width, and render as a full-width "text" block in the review rail (not a 1-line
    # right-aligned value). 0 = no limit / ordinary scalar.
    maxlen: int = 0


# VERIFY against live responses (scratchpad/baseline_probe.py) — source label/value field
# names are per the product spec; if a picker renders blank, correct the field here.
BASELINE_STEPS: tuple[PickerStep, ...] = (
    # Send the fiscal YEAR NUMBER (not fiscalYearId): the BaselineGeneratePayload fields
    # sourceFiscalYear/fiscalYear are the year value — confirmed by the formulation FE
    # (generate-baseline.jsx sends `Number(fiscalYear - 1)` and every FY dropdown binds
    # `value: item.fiscalYear`) and by the service querying findByFiscalYear(<year>).
    # Title FIRST — it names the baseline (shown live in the FlowWindow header), so the window gets a
    # name up front before any details are gathered.
    PickerStep("baselineTitle", "Enter a **title** for this baseline", maxlen=100, noun="title"),
    PickerStep("sourceFiscalYear", "Choose the **source** fiscal year (BFY)",
               "getAllFiscalYears_post", "fiscalYear", "fiscalYear", noun="fiscal year"),
    PickerStep("fiscalYear", "Choose the **target** fiscal year",
               "getAllFiscalYears_post", "fiscalYear", "fiscalYear", noun="fiscal year"),
    # Fund group comes right AFTER the fiscal years: it scopes which program offices the caller can
    # pick (collected before offices) and the payload needs it (replacing the fundGroupId default).
    PickerStep("fundGroupId", "Choose the **fund group**",
               "getFundGroupsByUser_post", "name", "fundGroupId",
               source_args={"applicationId": "3"}, noun="fund group", auto_if_single=True),
    # Quarter is OPTIONAL — pick one or skip. Rides the fiscal row in the review rail (3-up).
    PickerStep("quarter", "Choose a quarter — *optional, you can skip this*",
               static_options=("Q1", "Q2", "Q3", "Q4"), optional=True),
    PickerStep("businessRuleGroups", "Choose the **baseline** business rule group(s)",
               "getAllValidationGroups_post", "groupName", "validationGroupId", multi=True,
               source_args={"groupType": "BASELINE", "applicationId": 3}, noun="rule group"),
    PickerStep("orgIds", "Choose program office(s) — or select all",
               "getOrganizationsByUser_post", "organizationName", "organizationId",
               multi=True, optional=True, source_args={"applicationId": "3"},
               source_args_from={"fundGroupId": "fundGroupId"}, noun="program office",
               expand_all=True),
    # requestTypeId (not requestTypeCode): the baseline payload + the acquisition-vehicle fetch both
    # key off the numeric request-type id (the FE sends String(item.id)); a code would be rejected.
    PickerStep("requestTypes", "Choose request type(s) — or select all",
               "getActiveRequestTypeMappings_post", "requestTypeName", "requestTypeId",
               multi=True, optional=True, noun="request type"),
    # Acquisition vehicles are SCOPED to the chosen request types (the admin tool fetches
    # getActiveDetailsByRequestTypeIds), and the display field is `acquisitionVehicle` (no "Name").
    # When request types = All there's nothing to scope by, so the step is skipped (All) — FE parity.
    PickerStep("acquisitionVehicles", "Choose acquisition vehicle(s) — or select all",
               "getActiveAcquisitionVehicleMappingsIds_post",
               "acquisitionVehicle", "acquisitionVehicleId", multi=True, optional=True,
               noun="acquisition vehicle",
               source_args_from={"requestTypeIds": "requestTypes"}, skip_if_all="requestTypes"),
    # Description is gathered later (once the scope is defined) and shown as the header SUBTITLE,
    # not as a rail row — so the rail stays focused on the actual data/values.
    PickerStep("description", "Enter a short **description**", maxlen=255, noun="description"),
    PickerStep("isTargetApplicable", "Is **target** applicable?", static_options=("Y", "N")),
    PickerStep("isRecommended", "Include **recommended** requests?", static_options=("Y", "N")),
    PickerStep("isDeferred", "Include **deferred** requests?", static_options=("Y", "N")),
    PickerStep("isWithdrawn", "Include **withdrawn** requests?", static_options=("Y", "N")),
)

# Backend-mandatory fields with safe defaults (VERIFY fundGroupId / quarter policy with the
# product owner). Empty optional lists mean "all" per the baseline contract.
BASELINE_DEFAULTS: dict[str, Any] = {
    "applicationCode": "FORMULATION", "withdrawnRequest": "N", "deletedRequest": "N",
    # fundGroupId is collected (never defaulted to an empty 0) — a baseline must be scoped to a
    # real fund group, and the flow blocks rather than send a blank.
    "quarter": "", "orgIds": [], "requestTypes": [], "acquisitionVehicles": [],
    # Sent explicitly (backend BaselineGeneratePayload defaults this to "N" too); a dry run
    # that only validates inputs, not a real generation.
    "healthCheck": "N",
}
BASELINE_LABELS: dict[str, str] = {
    "sourceFiscalYear": "Source FY", "fiscalYear": "Target FY",
    "businessRuleGroups": "Rule group(s)", "baselineTitle": "Title", "description": "Description",
    "fundGroupId": "Fund group",
    "orgIds": "Program office(s)", "requestTypes": "Request type(s)",
    "acquisitionVehicles": "Acquisition vehicle(s)", "quarter": "Quarter",
    # Short labels so the four Y/N toggles fit neatly 4-up on one row in the review rail.
    "isTargetApplicable": "Target", "isRecommended": "Recommended",
    "isDeferred": "Deferred", "isWithdrawn": "Withdrawn",
}


def _baseline_progress(flow: dict[str, Any]) -> dict[str, Any]:
    """The workflow rail for the baseline flow: every picker step + a final Review step as
    done/current/todo, so the widget renders it IN the FlowWindow (not as loose chat bubbles)."""
    labels = flow.get("labels", {}) or {}
    stage = flow.get("stage")
    idx = flow.get("idx", 0)
    collecting = stage in ("intro", "collect")   # intro: the rail opens with step 1 next
    steps: list[dict[str, Any]] = []
    for i, st in enumerate(BASELINE_STEPS):
        if st.field in ("baselineTitle", "description"):
            continue   # shown in the header (name / small subtitle), not as a rail row
        if st.field in labels:
            state = "done"
        elif collecting and i == idx:
            state = "current"
        else:
            state = "todo"
        val = labels.get(st.field, "")
        # Render contract for the widget rail:
        #  • list  → multi-select: a compact "<n> selected"/"All" count on the row + the picked
        #            items (chips) in a full-width block, so a long selection never truncates.
        #  • text  → free-text (description): the full value in a full-width wrapping block.
        #  • scalar→ a short right-aligned 1-line value (FY, title, fund group, Y/N, …).
        step: dict[str, Any] = {"label": BASELINE_LABELS.get(st.field, st.field), "state": state,
                                "field": st.field}
        if st.multi:
            if isinstance(val, list):
                step["kind"] = "list"
                step["items"] = [str(x) for x in val]
                step["value"] = f"{len(val)} selected" if val else ""
            else:  # "All" / "—" / "" sentinel
                step["kind"] = "scalar"
                step["value"] = str(val)
        elif st.maxlen and st.field == "description":
            step["kind"] = "text"
            step["value"] = str(val)
        else:
            step["kind"] = "scalar"
            step["value"] = str(val)
        # Review-rail column span (grid of 12): blocks full width; the Y/N flags pack 4-up (all the
        # similar Target/Include toggles on ONE row); the two fiscal years + quarter 3-up (row 1);
        # ordinary scalars 2-up.
        if step["kind"] in ("list", "text"):
            step["w"] = 12
        elif set(st.static_options) == {"Y", "N"}:
            step["w"] = 3
        elif st.field in ("sourceFiscalYear", "fiscalYear", "quarter"):
            step["w"] = 4
        else:
            step["w"] = 6
        # The Y/N group always starts its own row (4-up) so the flags never backfill leftover space
        # and read as a clean, separate block — regardless of how the pickers above happen to pack.
        if st.field == "isTargetApplicable":
            step["rowbreak"] = True
        steps.append(step)
    # Header meta (not rail rows): the baseline Title as the name and the Description as a small
    # subtitle; each is "active" while it's the step being typed, so the header slot can pulse. The
    # Review step is no longer a rail row — `confirming` lets the header show the review state instead.
    title_idx = next((i for i, st in enumerate(BASELINE_STEPS) if st.field == "baselineTitle"), -1)
    desc_idx = next((i for i, st in enumerate(BASELINE_STEPS) if st.field == "description"), -1)
    total = len(BASELINE_STEPS)
    done_n = sum(1 for st in BASELINE_STEPS if st.field in labels)
    return {
        "title": "Baseline Generation",   # client-facing display name (not the raw tool/flow name)
        "primary": labels.get("baselineTitle", "") or "",
        "primaryActive": bool(collecting and idx == title_idx and not labels.get("baselineTitle")),
        "subtitle": labels.get("description", "") or "",
        "subtitleActive": bool(collecting and idx == desc_idx and not labels.get("description")),
        "confirming": stage == "confirm",
        "current": total if stage == "confirm" else min(done_n + 1, total),
        "total": total,
        "steps": steps,
    }


def _bp(fr: "FlowResult | None", flow: dict[str, Any] | None) -> "FlowResult | None":
    """Attach the baseline progress rail to a flow result (no-op for other flows / after cancel)."""
    if fr is not None and fr.progress is None and flow and flow.get("name") == "formulation_baseline":
        fr.progress = _baseline_progress(flow)
    return fr


_DONE_RE = re.compile(r"\b(done|that'?s all|thats all|finish(ed)?|no more|next|proceed|complete|that is all)\b", re.I)
_ALL_RE = re.compile(r"\b(all|everything|every one|everyone|entire|any)\b", re.I)
_SKIP_RE = re.compile(r"\b(skip|none|not now|later|no thanks|n/?a|leave (it )?(blank|empty))\b", re.I)


def _yn(msg: str) -> str | None:
    """Map an affirmative/negative line to Y / N (None if unclear)."""
    if re.search(r"\b(y|yes|yeah|yep|true|include|applicable|do)\b", msg, re.I):
        return "Y"
    if re.search(r"\b(n|no|nope|false|exclude|don'?t|do not|not applicable)\b", msg, re.I):
        return "N"
    return None


async def _fetch_options(step: PickerStep, headers: dict[str, str] | None,
                         flow: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A step's options as [{value, label}] — defensive about field names and row shapes."""
    if step.static_options:
        return [{"value": o, "label": ("Yes" if o == "Y" else "No" if o == "N" else o)}
                for o in step.static_options]
    if not step.source_tool:
        return []
    args = dict(step.source_args)
    # Dependent fetch: pull scoping args from already-answered fields (e.g. fundGroupId → offices).
    data = (flow or {}).get("data", {}) if flow else {}
    for arg, src_field in (step.source_args_from or {}).items():
        if data.get(src_field) not in (None, "", [], {}):
            args[arg] = data[src_field]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    try:
        res = await tool_registry.execute(step.source_tool, args, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        for r in (data or []):
            if isinstance(r, dict):
                if str(r.get("enabled", "Y")).upper() == "N":
                    continue
                val = r.get(step.value_field)
                lab = r.get(step.label_field)
                if val is None and lab is None:   # field-name miss → first usable scalar
                    scal = [v for v in r.values() if isinstance(v, (str, int, float)) and str(v).strip()]
                    if not scal:
                        continue
                    val = lab = scal[0]
                value = val if val is not None else lab
                label = str(lab if lab is not None else val)
            else:                                  # scalar list (e.g. plain fiscal years)
                value, label = r, str(r)
            key = str(value)
            if not label.strip() or key in seen:
                continue
            seen.add(key)
            out.append({"value": value, "label": label})
    except Exception as exc:  # noqa: BLE001 — a picker must never crash the turn
        log.bind(func="baseline_options", tool=step.source_tool).warning(f"option fetch failed: {exc}")
    return out


def _match_opt(msg: str, options: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Resolve a line to one option by label or value — exact, then unambiguous contains."""
    m = msg.strip().lower()
    if not m:
        return None
    for o in options:
        if m in (str(o["label"]).lower(), str(o["value"]).lower()):
            return o
    hits = [o for o in options
            if str(o["label"]).lower() in m or m in str(o["label"]).lower()]
    return hits[0] if len(hits) == 1 else None


async def start_formulation_baseline(session: Any, headers: dict[str, str] | None = None) -> FlowResult:
    """Begin the guided baseline-generation intake — open straight on the FIRST question (no 'Start'
    intro step); the FlowWindow shows the rail with step 1 already active."""
    flow = {
        "name": "formulation_baseline", "stage": "collect", "idx": 0,
        "data": {}, "labels": {}, "buf": [],
    }
    session.metadata["flow"] = flow
    return _bp(await _baseline_prompt(flow, BASELINE_STEPS[0], headers), flow)


def _baseline_control_chips(step: PickerStep, buf_count: int = 0) -> list[dict[str, Any]]:
    tail: list[dict[str, Any]] = []
    if step.multi:
        # Only offer "Done" once something is picked — a bare "Done" before any selection is
        # just confusing (there's nothing to be done yet). Carry the running count so the widget
        # can label the finish control "Done · N".
        if buf_count:
            tail.append(_chip("Done selecting", "done", icon="check", count=buf_count))
        if step.optional:
            tail.append(_chip("Select all", "select all", icon="app"))
    if step.optional and not step.multi:
        tail.append(_chip("Skip", "skip", icon="skip"))
    return tail


async def _published_baseline_years(headers: dict[str, str] | None,
                                    flow: dict[str, Any] | None = None) -> set[str]:
    """Fiscal years that have a PUBLISHED baseline (status='P') in the caller's fund group(s) — the
    set a generate can actually carry data forward from (the fund-group picker is user-scoped too).
    getPublishedYears needs a REAL fundGroupId (an empty body reaches the backend as a null payload
    and returns nothing), so iterate the caller's groups and union. Cached on the flow. Fail-soft."""
    if flow is not None and "_pub_years" in flow:
        return set(flow["_pub_years"])
    years: set[str] = set()
    fg_ids: list[Any] = []
    try:
        res = await tool_registry.execute("getFundGroupsByUser_post", {"applicationId": "3"}, headers)
        rows = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        fg_ids = [r.get("fundGroupId") for r in (rows or [])
                  if isinstance(r, dict) and r.get("fundGroupId") is not None]
    except Exception as exc:  # noqa: BLE001
        log.bind(func="_published_baseline_years").warning(f"fund groups fetch failed: {exc}")
    for fg in fg_ids:
        try:
            res = await tool_registry.execute("getPublishedYears_post", {"fundGroupId": fg}, headers)
            rows = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
            if isinstance(rows, dict):          # a single published year comes back as one object
                rows = [rows]
            for r in (rows or []):
                y = r.get("fiscalYear") if isinstance(r, dict) else r
                if y not in (None, ""):
                    years.add(str(y).strip())
        except Exception as exc:  # noqa: BLE001 — a flag must never crash the picker
            log.bind(func="_published_baseline_years", fg=fg).warning(f"getPublishedYears failed: {exc}")
    if flow is not None:
        flow["_pub_years"] = sorted(years)   # JSON-safe cache (list, not set)
    return years


async def _baseline_prompt(flow: dict[str, Any], step: PickerStep,
                           headers: dict[str, str] | None, prefix: str = "",
                           options: list[dict[str, Any]] | None = None) -> FlowResult:
    """Render the current step: fetched/static chips (+ controls), or a free-text ask."""
    if not step.source_tool and not step.static_options:      # free text
        return FlowResult(message=f"{prefix}{step.prompt}")
    options = options if options is not None else await _fetch_options(step, headers, flow)
    flow.setdefault("opts", {})[step.field] = options          # cache for matching/summary
    if not options:
        return FlowResult(message=f"{prefix}{step.prompt} (type a value)",
                          suggestions=_baseline_control_chips(step, len(flow.get("buf") or [])))
    icon = "role" if step.multi else "app"
    # Values already picked this step, so their chips render as selected (check + filled).
    picked = {str(b.get("value")) for b in (flow.get("buf") or [])}

    def _mk(o: dict[str, Any]) -> dict[str, Any]:
        return _chip(str(o["label"]), str(o["label"]), icon=icon, noun=step.noun,
                     selected=str(o.get("value")) in picked, multi=step.multi)

    # Fiscal-year pickers are a small, bounded set and the widget lays them out as a compact
    # year grid, so send them all (sorted, newest first) rather than capping to a chip row.
    if step.noun == "fiscal year":
        opts_sorted = sorted(options, key=lambda o: str(o["label"]), reverse=True)
        chips = [_mk(o) for o in opts_sorted]
        note = ""
        # SOURCE fiscal year: flag which years have a PUBLISHED baseline — only those carry real data
        # forward into the target; picking a year with no published baseline starts the target empty.
        if step.field == "sourceFiscalYear":
            published = await _published_baseline_years(headers, flow)
            here = [str(o["label"]) for o in opts_sorted if str(o["label"]) in published]
            if here:
                note = (f"\n\n**Published** source years (real data to carry forward): **{', '.join(here)}**. "
                        "Picking any other year starts the target empty.")
            elif published:
                # Published years exist but none are in the option list shown — still inform.
                note = (f"\n\nSource years with a **published** baseline: **{', '.join(sorted(published))}**. "
                        "Other years start the target empty.")
            else:
                note = ("\n\n⚠️ No source year has a **published** baseline yet — whichever you pick, the "
                        "target would start empty (nothing to carry forward).")
    else:
        chips = [_mk(o) for o in options[:MAX_CHIPS]]
        # ONE compact hint line (parts side by side, middot-separated) instead of stacking two: the
        # multi-select cue (first prompt only) + the "showing N of M" overflow note.
        bits: list[str] = []
        if step.multi and not prefix and not flow.get("buf"):
            bits.append("pick one or more")
        if len(options) > MAX_CHIPS:
            bits.append(f"showing {MAX_CHIPS} of {len(options)}")
        note = f"\n\n*{' · '.join(bits)} — or type a name.*" if bits else ""
    return FlowResult(message=f"{prefix}{step.prompt}{note}",
                      suggestions=chips + _baseline_control_chips(step, len(flow.get("buf") or [])))


def _baseline_summary(flow: dict[str, Any]) -> str:
    # The review rail above already lists every field, so the confirm prompt stays short rather than
    # repeating the whole summary as a bullet list (which was redundant and overflowed the card).
    return ("Everything's filled in — **review the details above** (tap any detail, or type e.g. "
            "*“change the quarter”*, to adjust), then **Confirm** to generate the FORMULATION baseline.")


BASELINE_CONFIRM_FIELDS = tuple(s.field for s in BASELINE_STEPS)


_BASELINE_APP_ID = 3   # Formulation application id (matches the picker tools' applicationId)


async def _existing_baseline_titles(flow: dict[str, Any],
                                    headers: dict[str, str] | None) -> set[str]:
    """Lower-cased titles of baselines that already exist for the picked fund group + application
    (read via the `getBaseLineMasterHeaders_1_post` MCP tool). Used for the duplicate-title guard.
    Fail-OPEN (empty) if the list can't be read, so a transient MCP hiccup never blocks a generate."""
    fg = (flow.get("data") or {}).get("fundGroupId")
    if fg in (None, "", 0):
        return set()
    try:
        res = await tool_registry.execute(
            "getBaseLineMasterHeaders_1_post",
            {"fundGroupId": fg, "applicationId": _BASELINE_APP_ID}, headers)
        rows = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        titles: set[str] = set()
        for r in (rows or []):
            if isinstance(r, dict):
                t = r.get("title") or r.get("baselineTitle")
                if t and str(t).strip():
                    titles.add(str(t).strip().lower())
        return titles
    except Exception as exc:  # noqa: BLE001 — the guard must never crash the turn
        log.bind(func="baseline_dup_title").warning(f"title list failed: {exc}")
        return set()


async def _baseline_finalize(flow: dict[str, Any],
                             headers: dict[str, str] | None = None) -> FlowResult:
    """Build the payload from collected values + defaults and hand off the single mutation —
    AFTER a duplicate-title guard (the backend dedupes by FY+fund group, not by title, so we
    enforce unique titles here, scoped to the fund group)."""
    title = str((flow.get("data") or {}).get("baselineTitle", "")).strip()
    if title and title.lower() in await _existing_baseline_titles(flow, headers):
        # Re-open the title step so the user renames it (reuses the review-edit path).
        ti = next((i for i, s in enumerate(BASELINE_STEPS) if s.field == "baselineTitle"), 0)
        flow["stage"] = "collect"; flow["idx"] = ti; flow["buf"] = []; flow["editing"] = True
        fg_label = (flow.get("labels") or {}).get("fundGroupId") or "this fund group"
        return await _baseline_prompt(
            flow, BASELINE_STEPS[ti], headers,
            prefix=(f"A baseline titled **“{title}”** already exists for **{fg_label}** — "
                    f"please choose a different title. "))
    args: dict[str, Any] = {**BASELINE_DEFAULTS, **flow.get("data", {})}
    summary = _baseline_summary(flow)
    return FlowResult(message=summary,
                      pending={"tool_name": "bobBaseLineGenerate_put", "tool_args": args,
                               "summary": "Generate a FORMULATION budget baseline"})


# Review-stage "adjust": map a free-text "change the <field>" — or the widget's structured
# `edit:<field>` command from a tapped review row — to the BASELINE_STEPS index to re-open.
_BASELINE_FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "baselineTitle": ("title", "name"),
    "sourceFiscalYear": ("source fiscal year", "source fy", "source year", "bfy"),
    "fiscalYear": ("target fiscal year", "target fy", "target year", "fiscal year"),
    "quarter": ("quarter", "qtr"),
    "businessRuleGroups": ("business rule group", "business rule", "rule groups", "rule group"),
    "fundGroupId": ("fund group",),
    "orgIds": ("program offices", "program office", "offices", "office", "org"),
    "requestTypes": ("request types", "request type"),
    "acquisitionVehicles": ("acquisition vehicles", "acquisition vehicle", "vehicles", "vehicle"),
    "description": ("description", "desc", "summary"),
    "isTargetApplicable": ("target applicable", "target"),
    "isRecommended": ("recommended", "recommend"),
    "isDeferred": ("deferred", "defer"),
    "isWithdrawn": ("withdrawn", "withdraw"),
}


def _match_baseline_field(msg: str) -> int | None:
    """Which baseline step the user wants to re-open at the review stage (or None)."""
    low = (msg or "").strip().lower()
    if not low:
        return None
    m = re.match(r"edit:([a-z_]+)$", low, re.I)          # structured command from a tapped row
    if m:
        key = m.group(1).lower()
        return next((i for i, st in enumerate(BASELINE_STEPS) if st.field.lower() == key), None)
    # Natural phrasing: the LONGEST matching alias wins, so "target FY" beats the "target" Y/N flag.
    best_i, best_len = None, 0
    for i, st in enumerate(BASELINE_STEPS):
        for a in _BASELINE_FIELD_ALIASES.get(st.field, ()):
            if a in low and len(a) > best_len:
                best_i, best_len = i, len(a)
    return best_i


async def _advance_baseline(flow: dict[str, Any], headers: dict[str, str] | None,
                            prefix: str = "") -> FlowResult:
    """Move to the next step and prompt it; finalize (confirm hand-off) when past the last."""
    # Editing one field from the review step: the caller just stored the new value — jump straight
    # back to the review/confirm instead of walking all the remaining steps again.
    if flow.pop("editing", False):
        flow["buf"] = []
        flow["stage"] = "confirm"
        return await _baseline_finalize(flow, headers)
    flow["idx"] += 1
    flow["buf"] = []
    # Auto-resolve steps that shouldn't be asked: a dependent step whose scoping field is "All"
    # (skip → "All"), or a fetched step with a single option (pick it) or none (stop).
    while flow["idx"] < len(BASELINE_STEPS) and (
            BASELINE_STEPS[flow["idx"]].auto_if_single or BASELINE_STEPS[flow["idx"]].skip_if_all):
        st = BASELINE_STEPS[flow["idx"]]
        # Dependent picker with nothing to scope by (e.g. acquisition vehicles when request types =
        # All) → set "All" and move on, exactly as the FE disables it.
        if st.skip_if_all and (
                (flow.get("labels", {}) or {}).get(st.skip_if_all) == "All"
                or not (flow.get("data", {}) or {}).get(st.skip_if_all)):
            flow.setdefault("data", {})[st.field] = []
            flow.setdefault("labels", {})[st.field] = "All"
            flow["idx"] += 1
            flow["buf"] = []
            continue
        if not st.auto_if_single:        # skip_if_all step, but the dep is NOT "All" → ask it
            break
        opts = await _fetch_options(st, headers, flow)
        if len(opts) == 1:                          # sole option → pick it
            flow.setdefault("data", {})[st.field] = opts[0]["value"]
            flow.setdefault("labels", {})[st.field] = opts[0]["label"]
            flow["idx"] += 1
            flow["buf"] = []
        elif len(opts) == 0:                        # none → can't hold an empty value (guardrail): stop
            noun = st.noun or st.field
            return FlowResult(
                message=(f"No **{noun}s** resolved for your account — `{st.source_tool}` "
                         f"returned empty for this application. Can't scope the baseline."),
                progress={**_baseline_progress(flow), "error": True})
        else:
            break                                   # several → ask
    if flow["idx"] >= len(BASELINE_STEPS):
        flow["stage"] = "confirm"
        return await _baseline_finalize(flow, headers)
    return await _baseline_prompt(flow, BASELINE_STEPS[flow["idx"]], headers, prefix=prefix)


async def _baseline(session: Any, flow: dict[str, Any], msg: str,
                    headers: dict[str, str] | None) -> FlowResult:
    if flow.get("stage") == "intro":
        if _NO.search(msg) and not _YES.search(msg):
            return _cancel_flow(session, flow)
        flow["stage"] = "collect"
        flow["idx"] = 0
        return await _baseline_prompt(flow, BASELINE_STEPS[0], headers)

    if flow.get("stage") != "collect":
        # Confirm/review stage. Besides the Confirm/Cancel buttons, honour "keep typing to adjust":
        # name a detail (or tap a review row, which sends `edit:<field>`) to re-open JUST that step
        # and drop straight back to the review once it's answered.
        if re.search(r"\bcancel\b", msg, re.I) and not _YES.search(msg):
            return _cancel_flow(session, flow)
        tgt = _match_baseline_field(msg)
        if tgt is None:
            return FlowResult(message=(
                "Tell me which detail to change — e.g. *“change the quarter”*, or tap a row above — "
                "or use **Confirm** / **Cancel** to finish."))
        flow["stage"] = "collect"
        flow["idx"] = tgt
        flow["buf"] = []
        flow["editing"] = True
        st = BASELINE_STEPS[tgt]
        noun = st.noun or BASELINE_LABELS.get(st.field, "value").lower()
        return await _baseline_prompt(flow, st, headers,
                                      prefix=f"Sure — let's update the **{noun}**. ")

    step = BASELINE_STEPS[flow["idx"]]

    # ── free-text step (title / description) ──
    if not step.source_tool and not step.static_options:
        # Collapse any newlines/runs of whitespace so the captured title & description stay a clean
        # single value, then enforce the per-field character limit (backend column width).
        text = re.sub(r"\s+", " ", msg.replace("\r", " ").replace("\n", " ")).strip()
        if not text:
            return FlowResult(message=step.prompt)
        # Don't let the START phrase become the title. A leftover flow (e.g. after a reload — the
        # session is server-side) can route a repeated "generate a formulation baseline" into the
        # title step; no one names a baseline that, so re-ask instead of storing the trigger.
        if step.field == "baselineTitle" and _BASELINE_INTENT_RE.search(text):
            return await _baseline_prompt(
                flow, step, headers,
                prefix="Let's name it first — give the baseline a short, descriptive title. ")
        if step.maxlen and len(text) > step.maxlen:
            return await _baseline_prompt(
                flow, step, headers,
                prefix=(f"That's **{len(text)}** characters — please keep the "
                        f"{step.noun or 'text'} to **{step.maxlen}** or fewer and send it again. "))
        flow["data"][step.field] = text
        flow["labels"][step.field] = text
        return await _advance_baseline(flow, headers)

    # ── static single-choice (Y/N, quarter) ──
    if step.static_options and not step.multi:
        if step.optional and _SKIP_RE.search(msg) and not _match_opt(msg, await _fetch_options(step, headers, flow)):
            flow["data"].pop(step.field, None)          # leave default
            flow["labels"][step.field] = "—"
            return await _advance_baseline(flow, headers)
        if set(step.static_options) == {"Y", "N"}:
            yn = _yn(msg)
            if yn is None:
                return await _baseline_prompt(flow, step, headers, prefix="Please choose Yes or No. ")
            flow["data"][step.field] = yn
            flow["labels"][step.field] = "Yes" if yn == "Y" else "No"
            return await _advance_baseline(flow, headers)
        opt = _match_opt(msg, await _fetch_options(step, headers, flow))
        if not opt:
            return await _baseline_prompt(flow, step, headers, prefix="Please pick one. ")
        flow["data"][step.field] = opt["value"]
        flow["labels"][step.field] = opt["label"]
        return await _advance_baseline(flow, headers)

    # ── fetched picker (single or multi) ──
    options = await _fetch_options(step, headers, flow)

    if step.multi:
        # Multi-select keeps a running buffer (pick several), finished with Continue — the widget
        # marks these steps as multi (distinct colour + hint) so the extra step reads clearly.
        buf: list[dict[str, Any]] = flow.setdefault("buf", [])
        if step.optional and _ALL_RE.search(msg) and not _match_opt(msg, options):
            flow["data"][step.field] = [o["value"] for o in options] if step.expand_all else []
            flow["labels"][step.field] = "All"
            return await _advance_baseline(flow, headers)
        if _DONE_RE.search(msg) or (step.optional and _SKIP_RE.search(msg)):
            if not buf:
                if step.optional:
                    flow["data"][step.field] = [o["value"] for o in options] if step.expand_all else []
                    flow["labels"][step.field] = "All"
                    return await _advance_baseline(flow, headers)
                return await _baseline_prompt(flow, step, headers,
                                              prefix="Pick at least one to continue. ", options=options)
            flow["data"][step.field] = [b["value"] for b in buf]
            flow["labels"][step.field] = [b["label"] for b in buf]
            return await _advance_baseline(flow, headers)
        # accept one or more (comma-separated) selections this turn
        added = []
        for part in re.split(r"[,;]|\band\b", msg):
            opt = _match_opt(part, options)
            if opt and all(str(b["value"]) != str(opt["value"]) for b in buf):
                buf.append(opt)
                added.append(opt["label"])
        if not added:
            return await _baseline_prompt(flow, step, headers,
                                          prefix="That's not one of the options — tap a choice below, or type its name. ", options=options)
        chosen = ", ".join(b["label"] for b in buf)
        return await _baseline_prompt(flow, step, headers,
                                      prefix=f"Added **{', '.join(added)}** (so far: {chosen}). Pick more, or Continue. ",
                                      options=options)

    # single fetched picker
    if step.optional and _SKIP_RE.search(msg) and not _match_opt(msg, options):
        flow["labels"][step.field] = "—"
        return await _advance_baseline(flow, headers)
    opt = _match_opt(msg, options)
    if not opt:
        return await _baseline_prompt(flow, step, headers, prefix="Please pick one. ", options=options)
    flow["data"][step.field] = opt["value"]
    flow["labels"][step.field] = opt["label"]
    return await _advance_baseline(flow, headers)


def baseline_after_generate(session: Any, result_output: Any = None) -> FlowResult | None:
    """Baseline generate ACCEPTED by the backend → finish the flow. Mirrors the FE
    (`toast.success(res.message)`): show the backend's OWN message and point to the baselines
    screen. Generation runs async server-side; the API's 200 confirms it was accepted (+ masterId)."""
    if not is_active(session):
        return None
    flow = session.metadata["flow"]
    title = (flow.get("data", {}) or {}).get("baselineTitle") or "the baseline"
    session.metadata.pop("flow", None)
    be_msg = str(result_output.get("message")).strip() if isinstance(result_output, dict) and result_output.get("message") else ""
    head = f"✅ **{title}** — {be_msg}" if be_msg else f"✅ **{title}** has been submitted for generation."
    return FlowResult(
        message=f"{head}\n\nIt processes in the background — track it on the **FORMULATION baselines** screen.",
        done=True)


async def baseline_after_failed_generate(session: Any, result_output: Any = None,
                                         error: Any = None) -> FlowResult | None:
    """The backend REJECTED the generate (already-in-process / IOP approved / conflict / invalid).
    Mirror the FE staying on the form with an error toast: keep the flow at review and RE-ARM the
    confirm so the user can adjust a detail (tap a field) and retry, instead of the run getting
    stuck with no way forward."""
    if not is_active(session):
        return None
    flow = session.metadata["flow"]
    flow["stage"] = "confirm"
    flow.pop("editing", None)
    be_msg = str(result_output.get("message")).strip() if isinstance(result_output, dict) and result_output.get("message") else ""
    be_msg = be_msg or str(error or "the platform rejected the request")
    args: dict[str, Any] = {**BASELINE_DEFAULTS, **flow.get("data", {})}
    return FlowResult(
        message=(f"⚠️ Couldn't generate the baseline — {be_msg}. "
                 f"Adjust a detail above (tap it) and try **Confirm** again, or **Cancel**."),
        pending={"tool_name": "bobBaseLineGenerate_put", "tool_args": args,
                 "summary": "Generate a FORMULATION budget baseline"})


# ── confirm-step callbacks (called by chat_service after the assign confirm) ────

def after_assign(session: Any) -> FlowResult | None:
    """The in-flow assign succeeded → record it and offer another application."""
    if not is_active(session):
        return None
    flow = session.metadata["flow"]
    app, role = flow.get("currentAppName"), flow.get("currentRoleName")
    if app and role:
        flow["assigned"].append(f"{app} · {role}")
    flow["currentAppId"] = flow["currentAppName"] = flow["currentRoleName"] = None
    flow["stage"] = "offer_apps"
    tick = f"✅ **{app} · {role}** assigned. " if (app and role) else ""
    return _offer_another(flow, prefix=tick)


def on_decline(session: Any) -> FlowResult | None:
    """The user declined an in-flow confirm → resume the flow at the next natural step."""
    if not is_active(session):
        return None
    flow = session.metadata["flow"]
    if flow.get("name") == "formulation_baseline":
        # The single mutation is the whole point — declining it cancels the run cleanly. Carry a
        # terminal rail so the widget collapses the whole run into one card instead of leaving the
        # answered steps as loose bubbles.
        rail = terminal_progress(flow, cancelled=True)
        session.metadata.pop("flow", None)
        return FlowResult(message="Okay — I won't generate the baseline. Nothing was saved.",
                          done=True, progress=rail)
    if flow.get("name") == "data_call":
        flow.pop("currentGroup", None); flow.pop("currentDays", None)
        # declining an attendee → still offer a reminder; declining a reminder → finish
        return _dc_offer_reminder(flow, prefix="Okay, skipped. ") if flow.get("stage") == "pick_group" \
            else _dc_finish(session, flow)
    if flow.get("name") == "entity_create":
        # the single create is the whole point — declining cancels the run cleanly
        label = _ENTITY_CREATE.get(flow.get("entity", ""), {}).get("label", "item")
        rail = terminal_progress(flow, cancelled=True)
        session.metadata.pop("flow", None)
        return FlowResult(message=f"Okay — I won't create the {label}. Nothing was saved.",
                          done=True, progress=rail)
    flow["currentAppId"] = flow["currentAppName"] = flow["currentRoleName"] = None
    flow["stage"] = "offer_apps"
    return _offer_another(flow, prefix="Okay, skipped that one. ")


# ── Entity onboarding: create user / application / role / menu / privilege ───────
# "Onboard" and "create/add/set up" are overloaded across platform entities. This front
# door DISAMBIGUATES the entity first — an ambiguous request asks which entity rather than
# firing a wrong-entity mutation — then runs a small, confirm-gated create flow for the one
# the user actually meant. Each spec is declarative: the backing MCP tool, the fields to
# collect (text / app-picker / role-picker / yes-no), and safe defaults for the rest.

@dataclass(frozen=True)
class EField:
    key: str
    prompt: str
    kind: str = "text"                 # text | app_picker | role_picker | yesno
    optional: bool = False
    suggest_from: str = ""             # code field: propose UPPER(other field) as a default
    unique_among: str = ""             # legacy alias for `unique` (kept for back-compat)
    # ── guardrails ──────────────────────────────────────────────────────────────
    auto_from: str = ""                # AUTO-generate a code from this other field (UPPER_SNAKE),
                                       #   never prompted — computed + de-duped as we advance.
    maxlen: int = 0                    # reject free text longer than this (DB column width)
    is_code: bool = False              # normalize entered value to UPPER_SNAKE before storing
    unique: str = ""                   # uniqueness rule: app_code | role_name | role_code |
                                       #   menu_name | menu_code (scoped to the app where relevant)


# Field lists + defaults VERIFIED against the administration entity contracts (NOT-NULL /
# unique columns) and live records, 2026-09-28. addApplication marks only Authorization
# "required" in its schema, but the Application entity makes applicationName/Code/Order/
# description/Url/Icon NOT-NULL (Code + Order also unique) — so those are collected, order is
# auto-assigned (max+10, unique), and appState/appType are left EMPTY (every live app has "").
_ENTITY_CREATE: dict[str, dict[str, Any]] = {
    "application": {
        "label": "application", "tool": "addApplication_post",
        "fields": (
            EField("applicationName", "What's the **application name**?", maxlen=80),
            EField("applicationCode", "A unique **application code**? (e.g. BUDGET_ANALYTICS)",
                   suggest_from="applicationName", is_code=True, maxlen=30, unique="app_code"),
            EField("applicationShortCode", "A brief **short code / abbreviation**? (e.g. BA)", maxlen=30),
            EField("description", "A one-line **description**?", maxlen=4000),
            EField("applicationUrl", "The app **URL path**? (e.g. /budget-analytics)"),
            EField("applicationIcon", "The **icon path**? (e.g. /assets/images/appsIcons/ba.svg)"),
            EField("appCategory", "A **category**? (e.g. Planner, Analytics)", optional=True),
        ),
        "defaults": {"enabled": "Y", "isDefault": "N", "appState": "", "appType": "",
                     "applicationVersion": "1"},
        "auto_order": True,   # applicationOrder = max(existing)+10, computed at finalize (unique)
    },
    "role": {
        "label": "application role", "tool": "addApplicationRole_post",
        "fields": (
            EField("applicationId", "Which **application** is this role for?", kind="app_picker"),
            EField("roleName", "What's the role's **display name**? (e.g. Budget Viewer)\n"
                   "*Pick a distinct name — it can't match an existing role in this application.*",
                   maxlen=80, unique="role_name"),
            # Role code is AUTO-generated from the role name (UPPER_SNAKE, ≤30, de-duped within the
            # app) — never asked. Kept in the spec so it shows on the rail + confirmation.
            EField("role", "", auto_from="roleName", is_code=True, maxlen=30, unique="role_code"),
            EField("roleDescription", "A one-line **description** of the role?", maxlen=1000),
            EField("isAdmin", "Is this an **admin** role?", kind="yesno"),
            # A role must carry an attached menu (ApplicationRole.menuId). Required — pick from
            # the app's menus, or type a menu name.
            EField("menuId", "Which **menu** should be mapped to this role?\n*Menus are the UX screens this role will open.*", kind="menu_picker"),
        ),
        "defaults": {"enabled": "Y", "isChatbot": "N"},
    },
    "menu": {
        "label": "menu", "tool": "addMenu_post",
        "fields": (
            EField("applicationId", "Which **application** is this menu for?", kind="app_picker"),
            EField("menuName", "What's the **menu name**?", maxlen=120, unique="menu_name"),
            EField("menuCode", "A short **menu code**?", suggest_from="menuName",
                   is_code=True, maxlen=120, unique="menu_code"),
            EField("menuType", "What's the **menu type**? (e.g. STANDARD)", maxlen=50),
            EField("menuDesc", "A short **description**?", optional=True, maxlen=255),
        ),
        "defaults": {"enabled": "Y"},
    },
    "privilege": {
        "label": "role privilege", "tool": "addAppRolePrivilege_post",
        "fields": (
            EField("applicationRoleId", "Which **role** should this privilege apply to?", kind="role_picker"),
            EField("readFlag", "Allow **read**?", kind="yesno"),
            EField("writeFlag", "Allow **write / create**?", kind="yesno"),
            EField("updateFlag", "Allow **update**?", kind="yesno"),
            EField("deleteFlag", "Allow **delete**?", kind="yesno"),
        ),
        "defaults": {"enabled": "Y"},
    },
}

# Entity detection for the onboard/create front door. Requires a CREATE verb; bails on
# assign/grant/read verbs and on other known tasks (data call / skill / baseline / report),
# which are routed by their own handlers.
_EC_VERB = re.compile(r"\b(onboard|create|add|register|provision|make|set\s?up|new)\b", re.I)
_EC_NOT = re.compile(r"\b(access|assign|grant|give|remove|revoke|unassign|delete|report|"
                     r"data\s?call|skill|baseline|workflow|report)\b", re.I)
_EC_ENTITY: tuple[tuple[str, str], ...] = (
    ("user", r"\b(users?|someone|person|people|employees?|staff|new\s+hire|account)\b"),
    ("application", r"\b(applications?|apps?|modules?)\b"),
    ("role", r"\broles?\b"),
    ("menu", r"\bmenus?\b"),
    ("privilege", r"\b(privileges?|permissions?)\b"),
)


def _detect_entity(msg: str) -> str | None:
    """Classify an onboard/create request → an entity key, "AMBIGUOUS", or None (not ours).
    None means "not an entity-create intent" (let normal routing handle it)."""
    m = msg or ""
    if not _EC_VERB.search(m) or _EC_NOT.search(m):
        return None
    # "application role" / "app role" is a ROLE, not two entities.
    if re.search(r"\b(application|app)\s+roles?\b", m, re.I):
        return "role"
    hits = [e for e, p in _EC_ENTITY if re.search(p, m, re.I)]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        return "AMBIGUOUS"
    # A create verb but no entity noun → only treat clear onboarding/new phrasings as ambiguous
    # (so "create a data call" etc., already excluded above, never reach here as a false ask).
    if re.search(r"\bonboard\b|\bnew\b", m, re.I):
        return "AMBIGUOUS"
    return None


_ENTITY_CHIP_ORDER = ("user", "application", "role", "menu", "privilege")
_ENTITY_CHIP_LABEL = {"user": "User", "application": "Application", "role": "Role",
                      "menu": "Menu", "privilege": "Privilege"}


def _disambiguate_entity() -> FlowResult:
    chips = [_chip(_ENTITY_CHIP_LABEL[e], e, icon="app") for e in _ENTITY_CHIP_ORDER]
    chips.append(_chip("Cancel", "cancel", icon="skip"))
    return FlowResult(
        message=("**Onboard what?** I can set up a few different things — tell me which and I'll "
                 "guide you:\n• **User** — a new account (and its access)\n• **Application** — a "
                 "new application/module\n• **Role** — a new application role\n• **Menu** — a new "
                 "menu\n• **Privilege** — read/write/update/delete on a role"),
        suggestions=chips)


async def start_entity_create(session: Any, entity: str | None,
                              headers: dict[str, str] | None = None) -> FlowResult:
    """Front door for entity onboarding. `entity` known → its create flow; None → ask which."""
    if entity == "user":
        return start_create(session)
    if entity is None or entity == "AMBIGUOUS" or entity not in _ENTITY_CREATE:
        session.metadata["flow"] = {"name": "entity_create", "stage": "disambiguate", "data": {}}
        return _disambiguate_entity()
    flow = {"name": "entity_create", "entity": entity, "stage": "collect",
            "idx": 0, "data": {}, "labels": {}}
    session.metadata["flow"] = flow
    spec = _ENTITY_CREATE[entity]
    intro = (f"Let's set up a new **{spec['label']}**. I'll ask a few things, "
             f"then show everything for your confirmation before anything runs.\n\n")
    # Render the FIRST field through the picker path so its options (chips + the hint popover's
    # field_options) appear immediately, instead of a bare prompt with nothing to pick.
    first = await _efield_step(flow, spec["fields"][0], headers)
    first.message = intro + first.message
    return _ep(first, flow)


def _efield_prompt(f: "EField", data: dict[str, Any] | None = None) -> str:
    p = f.prompt
    if f.suggest_from and data and data.get(f.suggest_from):
        sug = re.sub(r"[^A-Za-z0-9]+", "_", str(data[f.suggest_from])).strip("_").upper()
        if sug:
            p += f"\n*Suggested: {sug}*"
    # A role description: show a generic example built from the role name already given, so the
    # user has a concrete pattern to follow instead of a blank prompt.
    if f.key == "roleDescription" and data and str(data.get("roleName", "")).strip():
        rn = str(data["roleName"]).strip()
        p += f'\n*e.g. "{rn} — reviews and approves requests"*'
    return p


async def _efield_step(flow: dict[str, Any], f: "EField", headers: dict[str, str] | None,
                       prefix: str = "") -> FlowResult:
    """Render the current field: pickers show live chips; yes/no shows Yes/No; text just asks."""
    if f.kind == "app_picker":
        apps = await _apps(headers)
        flow.setdefault("_opts", {})["app"] = apps
        chips, note = _list_chips(apps, "app", [_chip("Cancel", "cancel", icon="skip")]) if apps else ([], "")
        return FlowResult(message=f"{prefix}{f.prompt}{note}", suggestions=chips or None,
                          field_options=_all_options(apps, "app"))
    if f.kind == "role_picker":
        # sub-picker: application first, then its roles
        if not flow.get("_role_app"):
            apps = await _apps(headers)
            flow.setdefault("_opts", {})["app"] = apps
            chips, note = _list_chips(apps, "app", [_chip("Cancel", "cancel", icon="skip")]) if apps else ([], "")
            return FlowResult(message=f"{prefix}First, which **application** is the role in?{note}",
                              suggestions=chips or None, field_options=_all_options(apps, "app"))
        roles = await _roles(headers, flow["_role_app"])
        flow.setdefault("_opts", {})["role"] = roles
        chips, note = _list_chips(roles, "role", [_chip("Cancel", "cancel", icon="skip")]) if roles else ([], "")
        return FlowResult(message=f"{prefix}{f.prompt}{note}", suggestions=chips or None,
                          field_options=_all_options(roles, "role"))
    if f.kind == "menu_picker":
        # Prerequisite gate: a role needs an attached menu. Ask whether one already exists or
        # should be created first, before showing the picker.
        if flow.get("_menu_stage") != "pick":
            flow["_menu_stage"] = "choice"
            return FlowResult(
                message=(f"{prefix}A role needs a **menu** mapped to it — the UX screens it opens. "
                         "Are you ready with the menu, or should I set one up first?"),
                suggestions=[_chip("Pick an existing menu", "pick an existing menu", icon="menu-2"),
                             _chip("Create a new menu first", "create a new menu first", icon="plus"),
                             _chip("Cancel", "cancel", icon="skip")])
        app_id = (flow.get("data") or {}).get("applicationId")
        menus = await _menus(headers, app_id)
        flow.setdefault("_opts", {})["menu"] = menus
        tail = [_chip("Create a new menu instead", "create a new menu first", icon="plus"),
                _chip("Cancel", "cancel", icon="skip")]
        if not menus:
            return FlowResult(message=f"{prefix}{f.prompt} (type the menu name)", suggestions=tail)
        chips, note = _list_chips(menus, "app", tail)
        return FlowResult(message=f"{prefix}{f.prompt}{note}", suggestions=chips,
                          field_options=_all_options(menus, "menu-2"))
    if f.kind == "yesno":
        return FlowResult(message=f"{prefix}{f.prompt}",
                          suggestions=[_chip("Yes", "yes", icon="check"), _chip("No", "no", icon="skip")])
    # Free-text field with a role-name uniqueness rule: surface the EXISTING role names in the
    # chosen app as "taken" (not selectable), so the user picks a NEW name rather than a duplicate.
    if getattr(f, "unique", "") == "role_name":
        app_id = (flow.get("data") or {}).get("applicationId")
        if app_id not in (None, ""):
            roles = await _roles(headers, app_id)
            if roles:
                return FlowResult(message=f"{prefix}{_efield_prompt(f, flow.get('data'))}",
                                  field_options=_all_options(roles, "role", selectable=False))
    return FlowResult(message=f"{prefix}{_efield_prompt(f, flow.get('data'))}")


async def _next_app_order(headers: dict[str, str] | None) -> int:
    """The next free applicationOrder (max existing + 10) — APPLICATION_ORDER is NOT-NULL +
    unique, so a new app must not collide. Falls back to a high value if the list can't load."""
    try:
        res = await tool_registry.execute("getAllApplications_get", {}, headers)
        data = res.output.get("data") if isinstance(res.output, dict) else None
        orders = [int(a["applicationOrder"]) for a in (data or [])
                  if isinstance(a, dict) and str(a.get("applicationOrder", "")).strip().lstrip("-").isdigit()]
        return (max(orders) + 10) if orders else 1000
    except Exception:  # noqa: BLE001
        return 1000


async def _entity_finalize(flow: dict[str, Any], headers: dict[str, str] | None) -> FlowResult:
    entity = flow["entity"]
    spec = _ENTITY_CREATE[entity]
    args = {**spec.get("defaults", {}), **flow.get("data", {})}
    if spec.get("auto_order"):                       # application: assign a unique order
        args["applicationOrder"] = await _next_app_order(headers)
    labels = flow.get("labels", {})
    lines = []
    for f in spec["fields"]:
        val = labels.get(f.key, flow["data"].get(f.key))
        if val in (None, ""):
            val = "—"
        lines.append(f"- **{_FIELD_LABEL.get(f.key, f.key)}:** {val}")
    if spec.get("auto_order"):
        lines.append(f"- **Order:** {args['applicationOrder']} (auto)")
    detailed = (f"Ready to create this **{spec['label']}**:\n" + "\n".join(lines)
                + "\n\nShall I go ahead?")
    # The flow window's rail already lists every captured field, so the confirm CARD shows only a
    # short highlight (no repeated, clipped field dump). The full detail stays on the pending action.
    primary = (labels.get("roleName") or labels.get("applicationName") or labels.get("menuName")
               or labels.get("userName") or labels.get("username") or "")
    name_part = f" **{primary}**" if primary else ""
    highlight = (f"Ready to create the **{spec['label']}**{name_part} — every detail is captured in "
                 f"the steps above.\n\nConfirm to go ahead, or cancel.")
    # Carry the rail (with "Review & confirm" current) so the confirm stays INSIDE the flow window
    # instead of dissolving it into a bare chat banner.
    return FlowResult(message=highlight, progress=_entity_progress(flow),
                      pending={"tool_name": spec["tool"], "tool_args": args, "summary": detailed})


async def _advance_entity(flow: dict[str, Any], headers: dict[str, str] | None,
                          prefix: str = "") -> FlowResult:
    spec = _ENTITY_CREATE[flow["entity"]]
    flow["idx"] += 1
    flow.pop("_role_app", None)
    if flow["idx"] >= len(spec["fields"]):
        flow["stage"] = "confirm"
        return await _entity_finalize(flow, headers)
    f: EField = spec["fields"][flow["idx"]]
    # Auto-generated code fields (e.g. role code) are never prompted — compute + de-dupe them
    # from their source field and move straight to the next field.
    if f.auto_from:
        data = flow.setdefault("data", {})
        labels = flow.setdefault("labels", {})
        source = data.get(f.auto_from) or labels.get(f.auto_from) or ""
        taken = await _taken_values(f.unique, data, headers, flow) if f.unique else set()
        value = _unique_code(source, taken, f.maxlen or 30)
        data[f.key] = value
        labels[f.key] = f"{value} · auto"
        return await _advance_entity(flow, headers, prefix=prefix)
    return await _efield_step(flow, f, headers, prefix=prefix)


async def _entity_create(session: Any, flow: dict[str, Any], msg: str,
                         headers: dict[str, str] | None) -> FlowResult:
    stage = flow.get("stage")

    if stage == "disambiguate":
        ent = None
        low = msg.strip().lower()
        for e in _ENTITY_CHIP_ORDER:
            if e in low or _ENTITY_CHIP_LABEL[e].lower() in low:
                ent = e
                break
        if ent is None:
            ent = _detect_entity(msg)
            if ent in (None, "AMBIGUOUS"):
                return _disambiguate_entity()
        session.metadata.pop("flow", None)
        return await start_entity_create(session, ent, headers)

    if stage != "collect":
        return FlowResult(message="Please use **Confirm** or **Cancel** above to finish.")

    spec = _ENTITY_CREATE[flow["entity"]]
    f: EField = spec["fields"][flow["idx"]]
    data = flow.setdefault("data", {})
    labels = flow.setdefault("labels", {})

    if f.kind == "app_picker":
        apps = (flow.get("_opts", {}) or {}).get("app") or await _apps(headers)
        app = _match(msg, apps)
        if not app:
            return await _efield_step(flow, f, headers, prefix="That's not one of the options — tap a choice below, or type its name. ")
        data[f.key] = app["id"]; labels[f.key] = app["name"]
        return await _advance_entity(flow, headers)

    if f.kind == "role_picker":
        if not flow.get("_role_app"):
            apps = (flow.get("_opts", {}) or {}).get("app") or await _apps(headers)
            app = _match(msg, apps)
            if not app:
                return await _efield_step(flow, f, headers, prefix="Pick an application first. ")
            flow["_role_app"] = app["id"]; flow["_role_app_name"] = app["name"]
            return await _efield_step(flow, f, headers)
        roles = (flow.get("_opts", {}) or {}).get("role") or await _roles(headers, flow["_role_app"])
        role = _match(msg, roles)
        if not role:
            return await _efield_step(flow, f, headers, prefix="Pick a role. ")
        data[f.key] = role["id"]; labels[f.key] = f"{flow.get('_role_app_name','')} · {role['name']}"
        return await _advance_entity(flow, headers)

    if f.kind == "menu_picker":
        low = msg.strip().lower()
        wants_new = bool(re.search(r"\b(create|new|set ?up|make|build)\b", low)) and \
            (flow.get("_menu_stage") == "choice" or "menu" in low)
        if wants_new:
            return await _start_menu_subflow(session, flow, headers)
        if flow.get("_menu_stage") == "choice":
            # anything not "create" → pick an existing one
            flow["_menu_stage"] = "pick"
            return await _efield_step(flow, f, headers)
        app_id = data.get("applicationId")
        menus = (flow.get("_opts", {}) or {}).get("menu") or await _menus(headers, app_id)
        menu = _match(msg, menus)
        if not menu:
            return await _efield_step(flow, f, headers, prefix="Pick a menu from the list, or type its name. ")
        data[f.key] = menu["id"]; labels[f.key] = menu["name"]
        return await _advance_entity(flow, headers)

    if f.kind == "yesno":
        yn = _yn(msg)
        if yn is None:
            return await _efield_step(flow, f, headers, prefix="Please choose Yes or No. ")
        data[f.key] = yn; labels[f.key] = "Yes" if yn == "Y" else "No"
        return await _advance_entity(flow, headers)

    # free text
    text = msg.strip()
    if not text:
        if f.optional:
            return await _advance_entity(flow, headers)
        return FlowResult(message=_efield_prompt(f, data))
    label = _FIELD_LABEL.get(f.key, f.key)
    if f.suggest_from and text.lower() in ("suggest", "suggested", "use suggested", "ok", "yes"):
        text = _codeify(data.get(f.suggest_from, ""), f.maxlen) or text
    # Code fields: normalize to UPPER_SNAKE (and cap width) before anything else.
    if f.is_code:
        text = _codeify(text, f.maxlen)
        if not text:
            return FlowResult(message=f"That **{label}** has no letters or digits to build a code "
                                      "from. Please enter a value with some letters or numbers.")
    # Length guard (non-code free text): reject over the column width rather than silently truncate.
    elif f.maxlen and len(text) > f.maxlen:
        return FlowResult(message=f"That **{label}** is {len(text)} characters — please keep it "
                                  f"to **{f.maxlen}** or fewer, then send it again.")
    # Uniqueness guard: name compared lower-cased, code upper-cased, scoped to the app.
    unique_tag = f.unique or f.unique_among
    if unique_tag:
        taken = await _taken_values(unique_tag, data, headers, flow)
        probe = text.upper() if "code" in unique_tag else text.lower()
        if probe in taken:
            where = "" if unique_tag == "app_code" else " in this application"
            return FlowResult(message=f"**{text}** is already taken as a **{label.lower()}**{where}. "
                                      f"Please choose a different {label.lower()}.")
    data[f.key] = text; labels[f.key] = text
    return await _advance_entity(flow, headers)


_FIELD_LABEL = {
    "applicationId": "Application", "applicationName": "Name", "applicationCode": "Code",
    "applicationShortCode": "Short code", "description": "Description", "applicationUrl": "URL",
    "applicationIcon": "Icon", "appCategory": "Category",
    "roleName": "Role name", "role": "Role code", "roleDescription": "Description",
    "isAdmin": "Admin role", "menuId": "Menu",
    "menuName": "Name", "menuCode": "Code", "menuType": "Type", "menuDesc": "Description",
    "applicationRoleId": "Role", "readFlag": "Read", "writeFlag": "Write",
    "updateFlag": "Update", "deleteFlag": "Delete",
}


def _entity_progress(flow: dict[str, Any]) -> dict[str, Any] | None:
    """The workflow rail for an entity_create flow: each field as done/current/todo + a final
    review step, so the widget can show where the user is and what's been captured."""
    entity = flow.get("entity")
    spec = _ENTITY_CREATE.get(entity or "")
    if not spec or flow.get("stage") not in ("collect", "confirm"):
        return None
    labels = flow.get("labels", {}) or {}
    idx = flow.get("idx", 0)
    collecting = flow.get("stage") == "collect"
    steps: list[dict[str, Any]] = []
    for i, f in enumerate(spec["fields"]):
        if f.key in labels:
            state = "done"
        elif collecting and i == idx:
            state = "current"
        else:
            state = "todo"
        steps.append({"label": _FIELD_LABEL.get(f.key, f.key),
                      "value": str(labels.get(f.key, "")), "state": state})
    steps.append({"label": "Review & confirm", "value": "",
                  "state": "current" if flow.get("stage") == "confirm" else "todo"})
    done_n = sum(1 for s in steps if s["state"] == "done")
    return {"title": f"Create {spec.get('label', entity)}",
            "current": min(done_n + 1, len(steps)), "total": len(steps), "steps": steps}


def _ep(fr: "FlowResult | None", flow: dict[str, Any] | None) -> "FlowResult | None":
    """Attach the entity progress rail to a flow result (no-op for non-entity flows)."""
    if fr is not None and fr.progress is None and flow and flow.get("name") == "entity_create":
        fr.progress = _entity_progress(flow)
    return fr


# ── Remove an application role (guided, dependency-previewed, confirm-gated) ─────
# Deleting a role definition is a HARD delete that cascades its user→role assignments, so the
# flow first SURFACES the dependents (assigned users, privileges, the attached menu) and blocks
# seeded roles — nothing is removed until the user confirms against that dependency list.

_RM_VERB = re.compile(r"\b(remove|delete|drop|deprovision|retire|decommission)\b", re.I)
_RM_ROLE_OBJ = re.compile(r"\brole\b", re.I)
# NOT a role-definition delete: un-assigning a role FROM a user, or removing access/privilege —
# those are handled by the access skills, not by deleting the role itself.
_RM_UNASSIGN = re.compile(r"\bfrom\b|\bfor\b\s+\w|@|\b(access|assignment|privilege|permission|"
                          r"membership|grant)\b|\buser\b|\busers\b", re.I)


def _detect_remove_role(msg: str) -> bool:
    """True only for 'delete/remove a ROLE definition' — never for un-assigning a role from a
    user or removing access (which the access skills own). Precision over recall: bail if unsure."""
    m = msg or ""
    if not _RM_VERB.search(m) or not _RM_ROLE_OBJ.search(m):
        return False
    if _RM_UNASSIGN.search(m):
        return False
    return True


async def _roles_full(headers: dict[str, str] | None, app_id: Any) -> list[dict[str, Any]]:
    """Enabled roles for an app with the fields the remove flow needs (id, name, code, seeded,
    attached menu, admin/description)."""
    out: list[dict[str, Any]] = []
    try:
        res = await tool_registry.execute("getApplicationRolesByAppId_get", {"applicationId": app_id}, headers)
        data = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        for r in (data or []):
            if not isinstance(r, dict) or str(r.get("enabled", "Y")).upper() == "N":
                continue
            name = str(r.get("roleName") or r.get("role") or "").strip()
            rid = r.get("applicationRoleId")
            if name and rid not in (None, ""):
                out.append({
                    "id": rid, "name": name, "code": str(r.get("role") or "").strip(),
                    "seeded": str(r.get("isSeeded") or "").strip().lower() in ("y", "yes", "true", "1"),
                    "menuName": str(r.get("menuName") or "").strip(),
                    "menuCode": str(r.get("menuCode") or "").strip(),
                    "isAdmin": str(r.get("isAdmin") or "").strip(),
                    "description": str(r.get("roleDescription") or "").strip(),
                })
    except Exception as exc:  # noqa: BLE001
        log.bind(func="flow_roles_full").warning(f"roles_full failed: {exc}")
    return out


async def _role_dependencies(headers: dict[str, str] | None, role_id: Any) -> dict[str, Any]:
    """What depends on a role: the user→role assignments that a delete would cascade, plus any
    role privileges. Fail-open (empty) if a source can't be read — the preview says so."""
    users: list[dict[str, Any]] = []
    users_ok = True
    try:
        res = await tool_registry.execute("getAllUserApplicationRoles_post", {"userName": "*"}, headers)
        rows = res.output.get("data") if getattr(res, "success", False) and isinstance(res.output, dict) else None
        if rows is None:
            users_ok = False
        rid = str(role_id)
        for r in (rows or []):
            if not isinstance(r, dict) or str(r.get("applicationRoleId", "")) != rid:
                continue
            nm = (f"{str(r.get('firstName','')).strip()} {str(r.get('lastName','')).strip()}").strip()
            users.append({"userName": str(r.get("userName") or "").strip(),
                          "name": nm or str(r.get("userName") or "").strip(),
                          "enabled": str(r.get("enabled") or "").strip()})
    except Exception as exc:  # noqa: BLE001
        users_ok = False
        log.bind(func="flow_role_deps").warning(f"user assignments read failed: {exc}")
    privileges = 0
    try:
        pr = await tool_registry.execute("getAllAppRolePrivileges_post", {"applicationRoleId": str(role_id)}, headers)
        pd = pr.output.get("data") if getattr(pr, "success", False) and isinstance(pr.output, dict) else None
        privileges = len(pd or [])
    except Exception:  # noqa: BLE001
        privileges = 0
    return {"users": users, "users_ok": users_ok, "privileges": privileges}


def _remove_progress(flow: dict[str, Any]) -> dict[str, Any]:
    """The workflow rail for the remove-role flow (Application → Role → Dependencies → Confirm)."""
    stage = flow.get("stage")
    data = flow.get("data", {}) or {}
    order = ["pick_app", "pick_role", "confirm"]
    labels = {"pick_app": ("Application", data.get("appName", "")),
              "pick_role": ("Role", data.get("roleLabel", "")),
              "confirm": ("Review dependencies & confirm", "")}
    cur_i = order.index(stage) if stage in order else 0
    steps = []
    for i, k in enumerate(order):
        lbl, val = labels[k]
        state = "done" if i < cur_i else "current" if i == cur_i else "todo"
        steps.append({"label": lbl, "value": str(val), "state": state})
    return {"title": "Remove application role", "current": cur_i + 1, "total": len(order), "steps": steps}


def terminal_progress(flow: dict[str, Any] | None, cancelled: bool = False) -> dict[str, Any] | None:
    """A completed rail for a just-finished flow: every step done + complete=True, so the widget
    can collapse the whole run into ONE card (instead of leaving the raw step bubbles in the
    thread) and label it completed or — when `cancelled` — cancelled."""
    if not flow:
        return None
    name = flow.get("name")
    if name == "entity_create":
        rail = _entity_progress({**flow, "stage": "confirm"})
    elif name == "remove_role":
        rail = _remove_progress({**flow, "stage": "confirm"})
    elif name == "formulation_baseline":
        rail = _baseline_progress({**flow, "stage": "confirm"})
    else:
        return None
    if not rail:
        return None
    for s in rail["steps"]:
        s["state"] = "done"
    rail["current"] = rail["total"]
    rail["complete"] = True
    rail["cancelled"] = bool(cancelled)
    return rail


def start_remove_role(session: Any) -> FlowResult:
    """Front door for deleting a role definition — arm the flow, ask which application first.
    (Authority is enforced by the onboarding gate before this is shown.)"""
    session.metadata["flow"] = {"name": "remove_role", "stage": "pick_app", "data": {}}
    fr = FlowResult(message=("Let's remove an **application role**. I'll show everything attached "
                             "to it — assigned users, privileges — before anything is deleted.\n\n"
                             "Which **application** is the role in? (type its name)"))
    fr.progress = _remove_progress(session.metadata["flow"])
    return fr


async def _remove_role(session: Any, flow: dict[str, Any], msg: str,
                       headers: dict[str, str] | None) -> FlowResult:
    stage = flow.get("stage")
    data = flow.setdefault("data", {})

    if stage == "pick_app":
        apps = await _apps(headers)
        app = _match(msg, apps)
        if not app:
            chips, note = _list_chips(apps, "app", [_chip("Cancel", "cancel", icon="skip")]) if apps else ([], "")
            return FlowResult(message=f"Pick the **application** the role is in.{note}", suggestions=chips or None)
        data["appId"] = app["id"]; data["appName"] = app["name"]
        flow["stage"] = "pick_role"
        roles = await _roles_full(headers, app["id"])
        flow["_roles"] = roles
        if not roles:
            session.metadata.pop("flow", None)
            return FlowResult(message=f"**{app['name']}** has no removable roles.", done=True)
        chips, note = _list_chips(roles, "role", [_chip("Cancel", "cancel", icon="skip")])
        fr = FlowResult(message=f"Which **role** in **{app['name']}** should I remove?{note}", suggestions=chips)
        fr.progress = _remove_progress(flow)
        return fr

    if stage == "pick_role":
        roles = flow.get("_roles") or await _roles_full(headers, data.get("appId"))
        role = _match(msg, roles)
        if not role:
            chips, note = _list_chips(roles, "role", [_chip("Cancel", "cancel", icon="skip")]) if roles else ([], "")
            return FlowResult(message=f"Pick a **role** to remove.{note}", suggestions=chips or None)
        if role.get("seeded"):
            session.metadata.pop("flow", None)
            return FlowResult(message=(f"**{role['name']}** is a **seeded** role and can't be deleted "
                                       "(the platform protects seeded data). Nothing was changed."), done=True)
        data["roleId"] = role["id"]; data["roleName"] = role["name"]; data["roleCode"] = role.get("code", "")
        data["roleLabel"] = f"{data['appName']} · {role['name']}"
        flow["stage"] = "confirm"
        deps = await _role_dependencies(headers, role["id"])
        users = deps["users"]; privs = deps["privileges"]
        # Dependency block for the confirmation.
        lines = [f"Ready to remove **{role['name']}** (`{role.get('code','')}`) from "
                 f"**{data['appName']}**. Here's what's attached:"]
        if not deps["users_ok"]:
            lines.append("- ⚠️ **Assigned users:** couldn't be read just now — please double-check in Administration.")
        elif users:
            names = ", ".join(u["name"] for u in users[:8]) + ("…" if len(users) > 8 else "")
            lines.append(f"- 👥 **{len(users)} user(s)** currently hold this role and **will lose it**: {names}")
        else:
            lines.append("- 👥 **No users** are assigned this role.")
        if privs:
            lines.append(f"- 🔑 **{privs} privilege row(s)** on this role will be removed.")
        if role.get("menuName"):
            lines.append(f"- 📄 Attached menu **{role['menuName']}** stays — only the role is deleted.")
        lines.append("\n**This hard delete can't be undone.** Shall I go ahead?")
        summary = "\n".join(lines)
        fr = FlowResult(message=summary,
                        pending={"tool_name": "deleteApplicationRoleById_delete",
                                 "tool_args": {"applicationRoleId": str(role["id"])},
                                 "summary": summary})
        fr.progress = _remove_progress(flow)
        return fr

    return FlowResult(message="Please use **Confirm** or **Cancel** above to finish removing the role.")


async def _start_menu_subflow(session: Any, role_flow: dict[str, Any],
                              headers: dict[str, str] | None) -> FlowResult:
    """Dependency chain: the role needs a menu that doesn't exist yet — suspend the role flow,
    run a menu-create flow first (inheriting the role's application), and mark it to RESUME the
    role at its confirm once the menu is created."""
    app_id = (role_flow.get("data") or {}).get("applicationId")
    app_label = (role_flow.get("labels") or {}).get("applicationId", "")
    menu_flow = {"name": "entity_create", "entity": "menu", "stage": "collect", "idx": 0,
                 "data": {"applicationId": app_id}, "labels": {"applicationId": app_label},
                 "_resume_to": role_flow}
    session.metadata["flow"] = menu_flow
    # applicationId is inherited from the role, so skip the app picker and prompt the next field.
    return await _advance_entity(menu_flow, headers,
                                 prefix="Let's set up the **menu** for this role first. ")


async def resume_role_after_menu(session: Any, tool_args: dict[str, Any],
                                 headers: dict[str, str] | None) -> FlowResult | None:
    """After a menu is created INSIDE a role flow (the _resume_to marker), attach the new menu
    to the role and resume it at its confirm gate. Returns None for a standalone menu create."""
    flow = session.metadata.get("flow")
    if not flow or flow.get("name") != "entity_create" or not flow.get("_resume_to"):
        return None
    role_flow = flow["_resume_to"]
    app_id = (role_flow.get("data") or {}).get("applicationId")
    menu_name = str((tool_args or {}).get("menuName") or "").strip()
    # addMenu returns no id → look the new menu up by name in its application.
    new_id = None
    for m in await _menus(headers, app_id):
        if str(m["name"]).strip().lower() == menu_name.lower():
            new_id = m["id"]
            break
    session.metadata["flow"] = role_flow
    role_flow.setdefault("data", {})
    role_flow.setdefault("labels", {})
    if new_id is None:                       # couldn't resolve → let them pick it from the list
        role_flow["_menu_stage"] = "pick"
        fld = _ENTITY_CREATE["role"]["fields"][role_flow["idx"]]
        return await _efield_step(role_flow, fld, headers,
                                  prefix=f"Menu **{menu_name}** created. Now attach it to the role — ")
    role_flow["data"]["menuId"] = new_id
    role_flow["labels"]["menuId"] = menu_name
    fr = await _advance_entity(role_flow, headers,
                               prefix=f"Menu **{menu_name}** created and attached. ")
    fr = _ep(fr, role_flow)
    if fr is not None:
        fr.ack = f"Prerequisite handled — menu **{menu_name}** created and attached to the role."
    return fr


# Tools whose confirmed mutation ends an entity_create flow (no continuation) — used by
# chat_service._post_confirm_flow to clear the flow after the single write succeeds.
ENTITY_CREATE_TOOLS = frozenset(spec["tool"] for spec in _ENTITY_CREATE.values())


# ── Onboarding authorization ────────────────────────────────────────────────────
# Onboarding is an ADMINISTRATION action: the caller must be assigned the Administration
# application AND hold an admin app-role in it (an ADMINISTRATION role whose definition has
# isAdmin=Y — SYSTEM_ADMIN / GC_ADMIN / BUDGET_ADMIN / SUPER_ADMIN). Verified before a flow
# starts so an unauthorized caller is refused up front, never after collecting details.
_ADMIN_APP_CODE = "ADMINISTRATION"
_ADMIN_ROLE_FALLBACK = frozenset({"SUPER_ADMIN", "SYSTEM_ADMIN", "GC_ADMIN", "BUDGET_ADMIN"})
_ADMIN_ROLES_CACHE: dict[str, Any] = {"codes": None, "ts": 0.0}
_ONBOARDING_FLOWS = frozenset({"create_user", "entity_create", "onboard", "remove_role"})


def is_onboarding_flow(session: Any) -> bool:
    f = session.metadata.get("flow")
    return bool(f) and f.get("name") in _ONBOARDING_FLOWS


async def _admin_role_codes(headers: dict[str, str] | None) -> set[str]:
    """Admin role codes in ADMINISTRATION (isAdmin=Y) — the roles that authorize onboarding.
    Cached ~10 min; falls back to the known set if the definitions can't be read."""
    import time as _t
    c = _ADMIN_ROLES_CACHE
    if c["codes"] and (_t.monotonic() - c["ts"]) < 600:
        return c["codes"]
    codes: set[str] = set()
    try:
        res = await tool_registry.execute("getAllApplicationRoles_get", {}, headers)
        data = res.output.get("data") if isinstance(res.output, dict) else None
        for r in (data or []):
            if isinstance(r, dict) and str(r.get("applicationCode", "")).upper() == _ADMIN_APP_CODE \
               and str(r.get("isAdmin", "")).upper() in ("Y", "TRUE", "1"):
                codes.add(str(r.get("role", "")).upper())
    except Exception:  # noqa: BLE001
        pass
    codes = codes or set(_ADMIN_ROLE_FALLBACK)
    c["codes"] = codes
    c["ts"] = _t.monotonic()
    return codes


async def authorize_onboarding(headers: dict[str, str] | None) -> tuple[bool, str]:
    """(allowed, refusal_message). The caller must hold an admin role in ADMINISTRATION.
    Fail CLOSED: if their access can't be read, deny — never onboard without proven authority."""
    admin_codes = await _admin_role_codes(headers)
    try:
        res = await tool_registry.execute("getActiveUserAppRolesByUserId_post", {}, headers)
        rows = res.output.get("data") if isinstance(res.output, dict) else None
    except Exception:  # noqa: BLE001
        rows = None
    if rows is None:
        return False, ("I couldn't verify your administrator access just now, so I can't run an "
                       "onboarding action. Please try again, or use the Administration app.")
    for r in rows:
        if isinstance(r, dict) and str(r.get("applicationCode", "")).upper() == _ADMIN_APP_CODE \
           and str(r.get("role", "")).upper() in admin_codes:
            return True, ""
    return False, ("Onboarding is an administrator action, and your access doesn't include an "
                   "admin role in the **Administration** application — so I can't do that on "
                   "your behalf. Please ask a system administrator, or use the Administration app.")


# Access-governing mutations — creating users/apps/roles/menus/privileges AND assigning /
# removing / editing a user's application access. Every one of these requires the caller to
# hold an admin role in Administration (authorize_onboarding). Gated at execution (the confirm
# executors + the workflow tool runner) so NO path — skill, flow, or workflow — can run one
# without proven authority, and up front at skill resolution for a clean refusal.
ACCESS_MUTATION_TOOLS = frozenset(ENTITY_CREATE_TOOLS) | {
    "createUser_post",
    "createUserApplicationAndRole_post", "createUserApplicationRole_post",
    "addUsersWithRoleToApp_post", "assignApplicationRolesToUser_post",
    "deleteUserApplicationRoleById_delete", "deleteUserApplicationRolesById_delete",
    "deleteUserApplicationById_delete", "updateUserApplicationRoles_put",
    "deleteApplicationRoleById_delete",   # remove a role definition (guided remove_role flow)
}


def is_access_mutation(tool_name: str) -> bool:
    return tool_name in ACCESS_MUTATION_TOOLS
