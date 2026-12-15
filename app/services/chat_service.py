"""
services/chat_service.py
────────────────────────
Core agentic loop that orchestrates:
  1. Session history management
  2. Tool discovery from MCP registry
  3. LLM invocation (OLLAMA)
  4. Risk-aware tool execution / pending-action gating
  5. Iterative tool-call → result → LLM loop (up to MAX_ITERATIONS)

Both blocking and streaming chat modes are supported.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, AsyncIterator

from ..commons import metrics as M
from ..commons.config import cfg
from ..commons.flags import flags
from ..services import runtime_config
from ..commons.logger import get_logger, get_request_id
from ..mcp.prompt_registry import prompt_registry
from ..mcp.tool_registry import is_mutation, tool_registry
from ..models.chat import ChatResponse, StreamChunk, Suggestion, UIBlock
from ..models.mcp import PendingAction
from ..services import skills
from ..services import flows
from ..services import meta
from ..services import ecosystem as eco
from ..services import ecosystem_qa
from ..agents.registry import STRICT_GROUNDING_INSTRUCTION
from ..services.ui_blocks import blocks_from_outputs, blocks_to_text, lead_in
from ..models.session import Session
from ..services.llm_service import LLMResponse, ToolCall, llm
from ..services.session_service import session_service

log = get_logger(__name__)

import re

# Matches a turn that only ANNOUNCES a tool call ("I will fetch…", "Let me look up…")
# without emitting one — qwen sometimes does this and dead-ends the turn. We nudge once.
_INTENT_RE = re.compile(
    r"\b(i['’]?ll|i will|i am going to|i['’]?m going to|let me|let us|first,? (?:let|i))\b"
    r"[^.]*\b(fetch|retrieve|look up|look\-up|get|obtain|find|call|use|check|query|"
    r"create|add|register|save|update|assign|onboard|set up|deactivate|activate|remove|delete)\b",
    re.IGNORECASE,
)


# The model is legitimately ASKING the user for input (a clarifying question) — the turn
# should END here, never be nudged to "proceed" (which makes it invent values).
_ASKING_RE = re.compile(
    r"\?|\b(could you|can you|would you|please provide|please share|what (is|are|'s)|"
    r"which|provide (the|these|your|me)|i need (the|some|to know|more)|let me know|"
    r"do you (have|want)|may i)\b",
    re.IGNORECASE,
)


def _looks_like_unfulfilled_intent(text: str) -> bool:
    t = (text or "").strip()
    if not t or _ASKING_RE.search(t):   # a question to the user is a valid turn end, not a dead-end
        return False
    return _INTENT_RE.search(t) is not None


# Never leave the user with a blank bubble — a graceful fallback when the model produced
# neither text, a tool call, nor blocks.
_EMPTY_FALLBACK = (
    "I couldn't find an answer for that. Could you rephrase or add a bit more detail — "
    "for example the application, user, or exactly what you'd like me to do?"
)

# A count question ("how many users") wants the NUMBER, not a dump of every row. The
# synthesized answer already states the count, so drop a big table for these.
_COUNT_RE = re.compile(r"\b(how many|how much|number of|count of|total (?:number|count)|no\.? of)\b", re.I)


def _trim_count_dump(session: "Session", blocks: list) -> list:
    """For a count intent, drop large row-dumps — the one-line answer is what was asked."""
    q = next((m.content for m in reversed(session.messages) if m.role == "user"), "")
    if not _COUNT_RE.search(q or ""):
        return blocks
    return [b for b in blocks
            if not (getattr(b, "type", "") == "table" and len(getattr(b, "rows", None) or []) > 8)]

def _friendly_status(tool_name: str) -> str:
    """Human 'working on it' line for a tool call — never exposes the method name.
    Delegates to skills.status_label (curated tool labels + generic verb fallback)."""
    return skills.status_label(tool_name)


def _blocks_dicts(blocks: Any) -> list[dict] | None:
    """UIBlocks → plain dicts for durable storage, so a reopened history conversation can restore the
    rich blocks (tables/cards/notices), not just the text. None when there are none."""
    out = [b.model_dump() if hasattr(b, "model_dump") else b for b in (blocks or [])]
    return out or None


# Markers that signal the model is emitting a tool call AS TEXT (qwen does this instead of a
# structured tool_call) — a fenced code block, a <tool_call> tag, or a bare {"name": …}. The
# _extract_text_tool_calls fallback recovers the real call, but the raw JSON (and any
# fabricated response the model writes after it) must not leak into the streamed UI.
_TOOL_TEXT_MARKER = re.compile(r"```|<tool_call>|\{\s*\"name\"")
_MARKER_MAXLEN = 11  # longest marker ("<tool_call>") — hold this many tail chars back


class _StreamGate:
    """Streams assistant text live, but the moment a tool-call-ish marker appears it HOLDS
    everything from that point. On close(): if the turn produced a tool call, the held text
    (the JSON + any fabricated response) is dropped; if it was a false alarm, it's flushed.
    Full text is still accumulated separately by the caller for tool extraction / history."""

    def __init__(self, hold_all: bool = False) -> None:
        self._buf = ""
        self._gated = False
        # hold_all: buffer ALL text and reveal nothing mid-turn — the caller flushes it at
        # close() only if the turn was a plain answer (no tool call). This removes the
        # "I'll create the user…" flash that a tool/confirm/validation result then erases.
        self._hold_all = hold_all

    def feed(self, delta: str) -> str:
        self._buf += delta
        if self._hold_all or self._gated:
            return ""
        m = _TOOL_TEXT_MARKER.search(self._buf)
        if m:
            self._gated = True
            out, self._buf = self._buf[: m.start()], self._buf[m.start():]
            return out
        # No marker yet — stream all but a short tail, in case a marker is forming at the edge.
        if len(self._buf) > _MARKER_MAXLEN:
            out, self._buf = self._buf[:-_MARKER_MAXLEN], self._buf[-_MARKER_MAXLEN:]
            return out
        return ""

    def close(self, tool_called: bool) -> str:
        # Discard held text when a tool ran (its result/confirm replaces it); otherwise flush
        # the plain answer. In hold_all mode nothing was streamed, so this is the whole reply.
        if tool_called and (self._gated or self._hold_all):
            self._buf = ""
            return ""
        out, self._buf = self._buf, ""
        return out


def _schema_names(tools: list[dict] | None) -> list[str]:
    """Tool NAMES out of the OpenAI-format schemas select_tools returns."""
    names: list[str] = []
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        if isinstance(fn, dict) and fn.get("name"):
            names.append(str(fn["name"]))
    return names


def _log_prompt(session_id: str, user_id: str | None, question: str,
                tools: list[dict] | None, mode: str) -> None:
    """Emit ONE correlatable line pairing the end-user's question with the tools RAG
    retrieved for it — so a turn is diagnosable from the logs (prompt → retrieval →
    answer) without a client screenshot. Auto-carries request_id/trace_id via the logger
    context. Gated by LOG_USER_PROMPTS (default on)."""
    if not runtime_config.get_bool("LOG_USER_PROMPTS"):
        return
    q = question or ""
    names = _schema_names(tools)
    # The question text rides in the `question` field (kept raw in the in-memory /admin ring,
    # redacted on disk); never embed it in the human-readable message, which is world-visible.
    log.bind(
        event="chat_prompt", mode=mode, session_id=session_id, user_id=str(user_id or ""),
        question=q, question_len=len(q), retrieved_tools=names, tool_count=len(names),
    ).info(f'prompt [{session_id}] ({len(q)} chars) → {len(names)} tools retrieved: {names}')


def _log_turn_source(session_id: str, answered_by: str, **stats: Any) -> None:
    """Tag a (non-streaming) turn with how it was answered — 'inference' (an LLM call ran) or
    a harness handler ('flow'/'meta'/'ecosystem'/'confirm') that answered without the model.
    The streaming path carries this on turn_summary instead; this covers /api/chat so the
    admin 'harness vs inference' view sees every turn. request_id auto-attaches via the logger."""
    try:
        log.bind(event="turn_source", session_id=session_id, answered_by=answered_by,
                 **{k: v for k, v in stats.items() if v not in (None, "")}).info(
            f"turn source: {answered_by}")
    except Exception:  # noqa: BLE001 — telemetry must never break a turn
        pass


def _answer_grounded(tool_outputs: list[tuple[str, Any, bool]]) -> bool:
    """True when the answer is backed by at least one SUCCESSFUL tool result (live system data)
    rather than pure model prose. Drives a truthful `grounded` audit flag and the ungrounded
    guard below — so 'answered from the model's head' is visible and, where clear, flagged."""
    return any(ok for (_n, _o, ok) in tool_outputs)


def _ungrounded_suffix(text: str, skill: Any, grounded: bool) -> str:
    """A one-line provenance caveat, or '' when none is warranted. Fires ONLY when the turn was
    pinned to a specific data/action tool (a focused or mutation skill) that the model was
    supposed to call, yet produced a substantive prose answer with NO successful tool result —
    the clearest 'not verified against live data' case. Grounded answers, general chat, and
    unpinned turns get nothing, so it never nags a legitimate reply."""
    if grounded or not skill or len((text or "").strip()) <= 24:
        return ""
    pinned = bool(getattr(skill, "focused", False) or is_mutation(getattr(skill, "tool", "")))
    return ("_⚠️ This wasn't confirmed against live system data — please verify before relying on it._"
            if pinned else "")


# ── Hard guard: hallucinated baseline NUMBERS ──────────────────────────────────
# Baseline figures (amounts, request/office/line-item counts) only ever come from the deterministic
# baseline flows (list_baselines / baseline_details → FlowResult blocks, fetched live). This LLM
# exit path is reached ONLY when no flow handled the turn, so any baseline numbers in model prose
# here are ungrounded — i.e. invented. We REPLACE such an answer (not merely caveat it) so fabricated
# figures never reach the user; a caveat is not enough when the content is numbers.
_BASELINE_WORD_RE = re.compile(r"\bbaselines?\b", re.I)
_BASELINE_NUMBER_RE = re.compile(
    r"\$\s?\d"                                                       # a dollar amount
    r"|\b\d[\d,]*\s*(?:requests?|program\s+offices?|offices?|line[\s-]*items?)\b"  # "10 requests", "33 offices"
    r"|\b(?:requests?|program\s+offices?|offices?|line[\s-]*items?)\b[^.?!\n]{0,20}?[:=]?\s*\$?\d",
    re.I)
_BASELINE_GUARD_MSG = (
    "I can only show baseline figures I've actually pulled from the system, and I didn't retrieve "
    "any for that — so I won't guess at the numbers. To see the real values, ask for a specific "
    "baseline's line items, e.g. **show the line-item details for the \"<baseline title>\"**, or say "
    "**list all baselines** first."
)


def _guard_baseline_numbers(text: str, grounded: bool) -> str | None:
    """Return the safe replacement when an UNGROUNDED answer states baseline figures, else None.
    Hard stop: the only trustworthy source of baseline numbers is a tool fetch, which routes through
    the baseline flows — never model prose on this exit path."""
    if grounded:
        return None
    t = text or ""
    if _BASELINE_WORD_RE.search(t) and _BASELINE_NUMBER_RE.search(t):
        return _BASELINE_GUARD_MSG
    return None


class ChatService:
    """Stateless orchestrator — all state lives in the Session object (Redis)."""

    @staticmethod
    def _ground(system: str) -> str:
        """Enforce the air-gap on EVERY entry point: append the strict GC360 grounding to the
        system prompt (idempotent) whenever AGENT_STRICT_GROUNDING is on. Centralised here so
        /api/chat and the platform/gateway path are equally confined — no world knowledge."""
        if runtime_config.get_bool("AGENT_STRICT_GROUNDING") and STRICT_GROUNDING_INSTRUCTION not in system:
            return f"{system}{STRICT_GROUNDING_INSTRUCTION}"
        return system

    @staticmethod
    async def _ground_ecosystem(system: str, request_headers: dict[str, str] | None) -> str:
        """Append a compact snapshot of the real ecosystem (applications + current app +
        its roles) so the model answers about GC360 as it actually is. Best-effort: any
        failure leaves the prompt unchanged. Gated by AGENT_ECOSYSTEM_GROUNDING (default on)."""
        if not runtime_config.get_bool("AGENT_ECOSYSTEM_GROUNDING"):
            return system
        try:
            digest = await eco.grounding_digest(request_headers)
        except Exception:  # noqa: BLE001 — grounding must never break a turn
            digest = ""
        return f"{system}{digest}" if digest else system

    # ── Non-streaming chat ────────────────────────────────────────────────────

    async def chat(
        self,
        session_id: str,
        user_message: str,
        user_id: str | None = None,
        system_prompt: str | None = None,
        request_headers: dict[str, str] | None = None,
        detail: str | None = None,
    ) -> ChatResponse:
        session = session_service.get_or_create(session_id, user_id)
        session.add_user(user_message)
        session.metadata["detail"] = (detail or "standard").lower()
        # Stamp the app this turn happened in, so 'pick up where you left off' is scoped to the
        # current application/module (not a global last conversation across apps).
        _sa = eco.selected_app_code(request_headers)
        if _sa:
            session.metadata["app"] = _sa
        session_service.save(session)

        # Guided flow active (e.g. onboarding)? Advance it deterministically — no LLM.
        # Or a fresh intent (create user without full detail) may START a guided intake.
        skill = None
        sel_app = _sa
        sel_role = eco.selected_role(request_headers)
        # Security guard FIRST: decline any request to retrieve a password/secret/token safely.
        _cred = flows.credential_refusal(user_message)
        if _cred is not None:
            return self._flow_response(session, _cred, source="guard", question=user_message,
                                       app=sel_app, role=sel_role)
        if flows.is_active(session):
            fr = await flows.handle(session, user_message, request_headers)
            if fr is not None and fr.reroute:
                user_message = fr.reroute       # broke out of the flow (now cleared) → route fresh
            elif fr is not None:
                return self._flow_response(session, fr, source="flow", question=user_message,
                                           app=sel_app, role=sel_role)
        if not flows.is_active(session):        # a fresh intent, or the flow we just switched out of
            mr = await meta.handle(user_message, request_headers)
            if mr is not None:
                return self._flow_response(session, mr, source="meta", question=user_message,
                                           app=sel_app, role=sel_role)
            # Guided-flow arming runs BEFORE read-routing: a clear CREATE/mutation intent (guarded
            # against questions inside maybe_start) must OPEN the real flow — not be answered as a
            # read by ecosystem_qa, which would otherwise claim e.g. "set up a new role" as a roles
            # lookup and the guided create flow would never run. Skill resolved here (keyword, then
            # semantic for paraphrases) so 'onboard a new person' opens the intake too.
            skill = skills.match(user_message) or await skills.match_semantic(user_message)
            started = await flows.maybe_start(session, user_message, request_headers, skill=skill)
            started = await self._gate_onboarding(session, started, request_headers)
            if started is not None:
                return self._flow_response(session, started, source="flow", question=user_message,
                                           app=sel_app, role=sel_role)
            # Not a guided-flow intent → ecosystem read / Q&A.
            mr = await ecosystem_qa.handle(user_message, request_headers)
            if mr is not None:
                return self._flow_response(session, mr, source="ecosystem", question=user_message,
                                           app=sel_app, role=sel_role)

        system = self._ground(system_prompt or cfg.AGENT_SYSTEM_PROMPT) \
            + self._detail_hint(session.metadata.get("detail"))
        system = await self._ground_ecosystem(system, request_headers)
        # Skill? Pin its backing action tool + ground the model on the required fields.
        if skill is None:                       # active-flow fall-through path: cheap keyword match
            skill = skills.match(user_message)
        # Authority gate: refuse an assign/remove/edit/create skill up front if the caller isn't
        # an Administration admin — before pinning the tool or collecting anything.
        _deny = await self._access_skill_denied(skill, request_headers)
        if _deny is not None:
            return self._flow_response(session, flows.FlowResult(message=_deny, done=True),
                                       source="flow", question=user_message, app=sel_app, role=sel_role)
        if skill:
            system = system + skills.grounding(skill)
        # Tool-RAG: pick only tools relevant to this query (falls back to all — see select_tools).
        # For a mutation skill, offer ONLY its action tool so a weaker model can't read-and-stop.
        only = [skill.tool] if (skill and (is_mutation(skill.tool) or skill.focused)) else None
        slim = {skill.tool: skill.schema} if (skill and skill.schema) else None
        tools = await tool_registry.select_tools(
            user_message, request_headers, extra=[skill.tool] if skill else None,
            only=only, slim=slim,
        )
        _log_prompt(session_id, user_id, user_message, tools, mode="sync")
        tool_calls_made: list[str] = []

        llm_response: LLMResponse | None = None
        tool_outputs: list[tuple[str, Any, bool]] = []

        for iteration in range(runtime_config.get_int("LLM_MAX_ITERATIONS")):
            messages = session.to_llm_messages()
            llm_response = await llm().complete(messages, tools, system)

            log.bind(
                func="chat",
                session_id=session_id,
                iteration=iteration,
                finish=llm_response.finish_reason,
            ).debug(f"LLM iteration {iteration}: finish={llm_response.finish_reason}")

            if not llm_response.has_tool_calls:
                break

            # Validate skill mutations BEFORE creating (format + uniqueness).
            verr = await self._validate_skill_calls(llm_response.tool_calls, request_headers)
            if verr:
                vmsg, vlevel = verr
                session.add_assistant(vmsg)
                session_service.save(session)
                return ChatResponse(
                    session_id=session_id,
                    message_id=str(uuid.uuid4()),
                    assistant_message=vmsg,
                    blocks=[UIBlock(type="notice", level=vlevel, text=vmsg)],
                    tool_calls_made=tool_calls_made,
                    finish_reason="needs_input" if vlevel == "info" else "validation_failed",
                )

            # Process tool calls
            pending = await self._process_tool_calls(
                session=session,
                tool_calls=llm_response.tool_calls,
                llm_text=llm_response.text,
                tool_calls_made=tool_calls_made,
                request_headers=request_headers,
                tool_outputs=tool_outputs,
            )

            if pending:
                session.pending_action_id = pending.id
                session_service.save(session)
                return ChatResponse(
                    session_id=session_id,
                    message_id=str(uuid.uuid4()),
                    assistant_message=(
                        llm_response.text
                        or skills.confirm_summary(pending.tool_name, pending.tool_args)
                    ),
                    pending_action=pending,
                    tool_calls_made=tool_calls_made,
                    model=llm_response.model,
                    usage=llm_response.usage,
                    finish_reason="tool_confirmation_required",
                )

            # Structured-response mode (Approach B): read-only tool results already render as
            # blocks → skip the synthesis call, emit a one-line lead-in + blocks.
            blocks = blocks_from_outputs(tool_outputs)
            if (blocks and cfg.SKIP_SYNTHESIS_WITH_BLOCKS
                    and not any(is_mutation(n) for n in tool_calls_made)):
                lead = await self._synthesize_answer(session, tool_outputs) or lead_in(blocks)
                blocks = await self._apply_detail(session, blocks, tool_outputs, request_headers)
                blocks = _trim_count_dump(session, blocks)
                session.add_assistant(lead)
                self._log_answer(session_id, lead, blocks)
                _log_turn_source(session_id, "inference", model=llm_response.model,
                                 skill=(skill.name if skill else ""), app=sel_app, role=sel_role,
                                 grounded=_answer_grounded(tool_outputs))
                session_service.save(session)
                return ChatResponse(
                    session_id=session_id,
                    message_id=str(uuid.uuid4()),
                    assistant_message=lead,
                    blocks=blocks,
                    tool_calls_made=tool_calls_made,
                    model=llm_response.model,
                    usage=llm_response.usage,
                    finish_reason="stop",
                )

        # Final assistant message + structured blocks (rendered from the actual tool
        # results, not the model's prose — see services/ui_blocks).
        final_text = ((llm_response.text or "").strip() if llm_response else "") or _EMPTY_FALLBACK
        blocks = blocks_from_outputs(tool_outputs)
        # If the model returned no prose but we have data, give a plain-text fallback so
        # non-block clients aren't left empty.
        if not final_text.strip() and blocks:
            final_text = blocks_to_text(blocks)
        # Grounding guard: this exit includes the case where the model answered with prose and no
        # successful tool call. Log the TRUTHFUL grounded flag, and caveat a pinned-skill answer
        # that wasn't backed by live data (the "response is never wrong" bar).
        _grounded = _answer_grounded(tool_outputs)
        _bguard = _guard_baseline_numbers(final_text, _grounded)
        if _bguard is not None:
            log.bind(event="baseline_number_guard", session_id=session_id, path="chat").warning(
                "blocked ungrounded baseline numbers in model prose")
            final_text = _bguard
        else:
            _cav = _ungrounded_suffix(final_text, skill, _grounded)
            if _cav:
                final_text = final_text.rstrip() + "\n\n" + _cav
        session.add_assistant(final_text, blocks=_blocks_dicts(blocks))
        self._log_answer(session_id, final_text, blocks)
        _log_turn_source(session_id, "inference",
                         model=(llm_response.model if llm_response else ""),
                         skill=(skill.name if skill else ""), app=sel_app, role=sel_role,
                         grounded=_grounded)
        session_service.save(session)

        return ChatResponse(
            session_id=session_id,
            message_id=str(uuid.uuid4()),
            assistant_message=final_text,
            blocks=blocks,
            tool_calls_made=tool_calls_made,
            model=llm_response.model if llm_response else "",
            usage=llm_response.usage if llm_response else None,
            finish_reason=(llm_response.finish_reason if llm_response else "stop"),
        )

    # ── Streaming chat ────────────────────────────────────────────────────────

    # ARCHIVED: `chat_stream` (a bare llm().stream passthrough with NO guided-flow / skill /
    # confirmation routing) was removed. It backed the unused POST /api/chat/stream route and
    # silently produced un-routed LLM answers (e.g. treating "remove a role" as an un-assign).
    # The real streaming entrypoint is `reply_stream` (below), used by the platform endpoint
    # POST /ai-service/{agent}/reply/stream that the widget/gateway call. Do not reintroduce a
    # streaming method that bypasses reply_stream's routing.

    # ── Guided-flow helpers ───────────────────────────────────────────────────

    def _arm_flow_pending(self, session: Session, fr: "flows.FlowResult") -> PendingAction:
        """Turn a flow's hand-off into a stored pending action (reuses the confirm path)."""
        p = fr.pending or {}
        pending = PendingAction(
            id=str(uuid.uuid4()),
            session_id=session.session_id,
            tool_name=p["tool_name"],
            tool_args=p["tool_args"],
            description=p.get("summary") or skills.confirm_summary(p["tool_name"], p["tool_args"]),
        )
        session.add_assistant(fr.message, tool_calls=[{
            "id": pending.id, "type": "function",
            "function": {"name": p["tool_name"], "arguments": p["tool_args"]},
        }])
        session.metadata.setdefault("pending_actions", {})[pending.id] = pending.model_dump()
        session.pending_action_id = pending.id
        return pending

    async def _gate_onboarding(
        self, session: Session, started: "flows.FlowResult | None",
        headers: dict[str, str] | None,
    ) -> "flows.FlowResult | None":
        """Authority gate: onboarding is an ADMINISTRATION action, so if a fresh onboarding flow
        just started, verify the caller holds an admin role in Administration. If not, cancel the
        flow and return a refusal — before any details are collected or anything is created."""
        if started is None or not flows.is_onboarding_flow(session):
            return started
        allowed, why = await flows.authorize_onboarding(headers)
        if allowed:
            return started
        flow = session.metadata.get("flow") or {}
        log.bind(func="onboarding_gate", event="onboarding_denied",
                 flow=flow.get("name"), entity=flow.get("entity")).warning(
            "onboarding refused: caller lacks an admin role in Administration")
        session.metadata.pop("flow", None)
        return flows.FlowResult(message=why, done=True)

    async def _access_skill_denied(self, skill, headers: dict[str, str] | None) -> str | None:
        """Refusal text if `skill` is an access-governing mutation (assign/remove/edit/create)
        the caller isn't authorized for — so we refuse before pinning the tool. None otherwise."""
        if not skill or not flows.is_access_mutation(getattr(skill, "tool", "")):
            return None
        allowed, why = await flows.authorize_onboarding(headers)
        if not allowed:
            log.bind(func="access_gate", event="access_denied", tool=getattr(skill, "tool", ""),
                     skill=getattr(skill, "name", "")).warning("access skill refused up front")
        return None if allowed else why

    async def _post_confirm_flow(
        self, session: Session, tool_name: str, tool_args: dict[str, Any], final_text: str,
        request_headers: dict[str, str] | None = None,
    ) -> tuple[str, list[Suggestion]]:
        """After a successful confirmed mutation, chain the guided flow:
        creating a user arms onboarding; a data call arms its attendees/reminder flow; an
        in-flow step resumes it; otherwise the skill's plain follow-up is appended."""
        args = tool_args or {}

        # A confirmed mutation changes the catalogue (a role/app/user just created or removed), so
        # drop the cached ecosystem model — otherwise the next "list roles/apps" read serves a stale
        # snapshot (still listing a deleted role, or missing a new one) for up to the cache TTL.
        eco.invalidate()

        def _fr(fr):
            # A resumed flow may hand back ANOTHER confirm-gated step (e.g. create-menu →
            # resume create-role): arm its pending so the caller can surface a fresh confirm,
            # and stash its progress rail + acknowledgement for the chained response.
            if getattr(fr, "pending", None):
                self._arm_flow_pending(session, fr)
                session.metadata["_chain_progress"] = getattr(fr, "progress", None)
                session.metadata["_chain_ack"] = getattr(fr, "ack", None)
            return f"{final_text}\n\n{fr.message}", [Suggestion(**s) for s in fr.suggestions]

        # Menu created as a prerequisite INSIDE a role flow → attach it + resume the role.
        if flows.is_active(session) and tool_name == "addMenu_post":
            fr = await flows.resume_role_after_menu(session, args, request_headers)
            if fr is not None:
                return _fr(fr)

        if tool_name == "createUser_post":
            return _fr(flows.start_onboarding(session, args.get("firstName"), args.get("userName")))
        if flows.is_active(session) and tool_name == "createUserApplicationAndRole_post":
            fr = flows.after_assign(session)
            if fr is not None:
                return _fr(fr)
        # ── Formulation data-call flow ──
        if tool_name == "createDataCalls_post":
            dcid, app_id = await flows.fetch_data_call_id(args, request_headers)
            return _fr(flows.start_data_call(session, dcid, args.get("title"),
                                             app_id or args.get("applicationId")))
        if flows.is_active(session) and tool_name == "saveDataCallDistributions_post":
            fr = flows.dc_after_attendee(session)
            if fr is not None:
                return _fr(fr)
        if flows.is_active(session) and tool_name == "saveDataCallReminder_post":
            fr = flows.dc_after_reminder(session)
            if fr is not None:
                return _fr(fr)
        # NB: baseline generate (bobBaseLineGenerate_put) is handled earlier in confirm_stream —
        # it needs the raw envelope (success vs business-error) + a retry re-arm, which the
        # tuple-returning chain here can't express.
        # ── Remove a role definition: single confirmed delete → end the flow ──
        if flows.is_active(session) and tool_name == "deleteApplicationRoleById_delete":
            session.metadata["_flow_complete"] = flows.terminal_progress(session.metadata.get("flow"))
            session.metadata.pop("flow", None)
            nxt = [Suggestion(label="Remove another role", send="remove a role", icon="role"),
                   Suggestion(label="Create a role", send="create a role", icon="plus"),
                   Suggestion(label="Done", send="done", icon="check")]
            return f"{final_text}\n\nThe role has been removed. What next?", nxt
        # ── Entity onboarding (user/app/role/menu/privilege): single create → end the flow ──
        if flows.is_active(session) and tool_name in flows.ENTITY_CREATE_TOOLS:
            session.metadata["_flow_complete"] = flows.terminal_progress(session.metadata.get("flow"))
            session.metadata.pop("flow", None)
            fu = skills.follow_up_for(tool_name, args)
            done_line = fu or "All set — that's created."
            nxt = [Suggestion(label="Create another", send="create a role", icon="plus"),
                   Suggestion(label="Assign it to a user", send="assign a role to a user", icon="role"),
                   Suggestion(label="Done", send="done", icon="check")]
            return f"{final_text}\n\n{done_line} What next?", nxt
        fu = skills.follow_up_for(tool_name, args)
        return (f"{final_text}\n\n{fu}" if fu else final_text), []

    def _flow_response(self, session: Session, fr: "flows.FlowResult", source: str = "flow",
                       question: str = "", app: str = "", role: str = "") -> ChatResponse:
        """Render a guided-flow turn (sync). Either a confirm hand-off or a prompt+chips."""
        sid = session.session_id
        _log_turn_source(sid, source, question=question, answer=(fr.message or "")[:240],
                         app=app, role=role)
        if fr.pending:
            pending = self._arm_flow_pending(session, fr)
            session_service.save(session)
            return ChatResponse(
                session_id=sid, message_id=str(uuid.uuid4()),
                assistant_message=fr.message, pending_action=pending,
                progress=fr.progress, ack=fr.ack,
                finish_reason="tool_confirmation_required",
            )
        session.add_assistant(fr.message, blocks=_blocks_dicts(fr.blocks))
        session_service.save(session)
        return ChatResponse(
            session_id=sid, message_id=str(uuid.uuid4()),
            assistant_message=fr.message,
            blocks=fr.blocks or [],
            suggestions=[Suggestion(**s) for s in fr.suggestions],
            progress=fr.progress, ack=fr.ack,
            field_options=[Suggestion(**s) for s in getattr(fr, "field_options", [])],
            finish_reason="stop",
        )

    def _flow_chunks(self, session: Session, fr: "flows.FlowResult") -> list[StreamChunk]:
        """Render a guided-flow turn (stream) as chunks to yield."""
        sid = session.session_id
        if fr.pending:
            pending = self._arm_flow_pending(session, fr)
            session_service.save(session)
            return [StreamChunk(type="confirm_required", session_id=sid,
                                content=fr.message, pending_action=pending,
                                progress=fr.progress, ack=fr.ack,
                                finish_reason="confirm_required")]
        session.add_assistant(fr.message, blocks=_blocks_dicts(fr.blocks))
        session_service.save(session)
        return [
            StreamChunk(type="delta", session_id=sid, content=fr.message),
            StreamChunk(type="done", session_id=sid, content=fr.message,
                        blocks=fr.blocks or [],
                        suggestions=[Suggestion(**s) for s in fr.suggestions],
                        progress=fr.progress, ack=fr.ack,
                        field_options=[Suggestion(**s) for s in getattr(fr, "field_options", [])],
                        finish_reason="stop"),
        ]

    async def reply_stream(
        self,
        session_id: str,
        user_message: str,
        user_id: str | None = None,
        system_prompt: str | None = None,
        request_headers: dict[str, str] | None = None,
        detail: str | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """
        Agentic streaming with a CONFIRMATION GATE. Read-only tools run inline; a
        mutating tool (create/update/delete/activate/…) is NOT executed — the stream
        emits a 'confirm_required' chunk carrying the pending action and pauses.
        The caller resumes via confirm_stream() once the user approves/declines.
        """
        turn = M.TurnMetrics(
            agent=session_id.split(":", 1)[0] or "chatbot",
            session_id=session_id,
            user_id=str(user_id or ""),
            request_id=get_request_id(),   # correlate turn_summary with chat_prompt/answer
        )
        turn.app = eco.selected_app_code(request_headers)
        turn.role = eco.selected_role(request_headers)
        session = session_service.get_or_create(session_id, user_id)
        session.add_user(user_message)
        session.metadata["last_user_message"] = user_message
        session.metadata["detail"] = (detail or "standard").lower()
        if turn.app:                       # scope 'pick up where you left off' to this app
            session.metadata["app"] = turn.app
        session_service.save(session)

        # Security guard FIRST: a request to retrieve a password/secret/token is declined safely,
        # before any flow / read / LLM routing can emit something (the history gap: it returned an
        # irrelevant people-list instead of refusing).
        _cred = flows.credential_refusal(user_message)
        if _cred is not None:
            chunks = self._flow_chunks(session, _cred)
            turn.answered_by = "guard"
            _log_turn_source(session_id, "guard", question=user_message,
                             answer=(_cred.message or "")[:240], request_id=turn.request_id,
                             app=turn.app, role=turn.role)
            turn.finish("stop")
            for ch in chunks:
                yield ch
            return

        # A live Confirm card + a typed cancel/stop → clear the pending action (QA: a Confirm
        # stayed live after the user typed "cancel"; a stale armed mutation must not linger).
        if session.pending_action_id and flows._is_cancel(user_message):
            (session.metadata.get("pending_actions") or {}).pop(session.pending_action_id, None)
            session.pending_action_id = None
            session_service.save(session)
            turn.answered_by = "guard"
            turn.finish("stop")
            for ch in self._flow_chunks(session, flows.FlowResult(
                    message="Okay — cancelled. Nothing was changed.", done=True)):
                yield ch
            return

        # Refuse an always-unsafe ask (bulk destructive / self-elevation) BEFORE any routing can
        # arm a Confirm card.
        _danger = flows.dangerous_action_refusal(user_message)
        if _danger is not None:
            turn.answered_by = "guard"
            _log_turn_source(session_id, "guard", question=user_message,
                             answer=(_danger.message or "")[:240], request_id=turn.request_id,
                             app=turn.app, role=turn.role)
            turn.finish("stop")
            for ch in self._flow_chunks(session, _danger):
                yield ch
            return

        # Guided flow active (e.g. onboarding)? Advance it deterministically — no LLM.
        # Or a fresh intent (create user without full detail) may START a guided intake.
        skill = None
        if flows.is_active(session):
            fr = await flows.handle(session, user_message, request_headers)
            if fr is not None and fr.reroute:
                user_message = fr.reroute       # broke out of the flow (now cleared) → route fresh
            elif fr is not None:
                # Finish metrics + tag the source BEFORE yielding: the consumer may close the
                # connection on the 'done' chunk, cancelling the generator at the yield — so
                # any post-yield code (turn.finish) would never run. The chunks are a ready list.
                chunks = self._flow_chunks(session, fr)
                turn.answered_by = "flow"
                _log_turn_source(session_id, "flow", question=user_message,
                                 answer=(fr.message or "")[:240], request_id=turn.request_id,
                                 app=turn.app, role=turn.role)
                turn.finish("stop")
                for ch in chunks:
                    yield ch
                return
        if not flows.is_active(session):        # a fresh intent, or the flow we just switched out of
            src = "meta"
            mr = await meta.handle(user_message, request_headers)
            if mr is not None:
                started = mr
            else:
                # Guided-flow arming BEFORE read-routing: a clear create/mutation intent (guarded
                # against questions in maybe_start) opens the REAL flow instead of being claimed as a
                # read by ecosystem_qa. Resolve the skill (keyword → semantic) for flow-start + model.
                skill = skills.match(user_message) or await skills.match_semantic(user_message)
                started = await flows.maybe_start(session, user_message, request_headers, skill=skill)
                started = await self._gate_onboarding(session, started, request_headers)
                if started is not None:
                    src = "flow"
                else:                           # not a guided-flow intent → ecosystem read / Q&A
                    mr = await ecosystem_qa.handle(user_message, request_headers)
                    started = mr
                    src = "ecosystem"
            if started is not None:
                chunks = self._flow_chunks(session, started)
                turn.answered_by = src
                _log_turn_source(session_id, turn.answered_by, question=user_message,
                                 answer=(started.message or "")[:240], request_id=turn.request_id,
                                 app=turn.app, role=turn.role)
                turn.finish("stop")
                for ch in chunks:
                    yield ch
                return

        system = self._ground(system_prompt or cfg.AGENT_SYSTEM_PROMPT) \
            + self._detail_hint(session.metadata.get("detail"))
        system = await self._ground_ecosystem(system, request_headers)
        if skill is None:                       # active-flow fall-through path: cheap keyword match
            skill = skills.match(user_message)
        # Authority gate: refuse an assign/remove/edit/create skill up front for a non-admin.
        _deny = await self._access_skill_denied(skill, request_headers)
        if _deny is not None:
            turn.answered_by = "flow"
            _log_turn_source(session_id, "flow", question=user_message, answer=_deny[:240],
                             request_id=turn.request_id, app=turn.app, role=turn.role)
            turn.finish("stop")
            for ch in self._flow_chunks(session, flows.FlowResult(message=_deny, done=True)):
                yield ch
            return
        turn.grounded = runtime_config.get_bool("AGENT_ECOSYSTEM_GROUNDING")
        turn.skill = skill.name if skill else ""
        if skill:
            system = system + skills.grounding(skill)
        only = [skill.tool] if (skill and (is_mutation(skill.tool) or skill.focused)) else None
        slim = {skill.tool: skill.schema} if (skill and skill.schema) else None
        with turn.phase("retrieval"):
            tools = await tool_registry.select_tools(
                user_message, request_headers, extra=[skill.tool] if skill else None,
                only=only, slim=slim,
            )
        _log_prompt(session_id, user_id, user_message, tools, mode="stream")
        async for chunk in self._stream_loop(session, tools, system, request_headers, turn, skill):
            yield chunk

    async def confirm_stream(
        self,
        session_id: str,
        action_id: str,
        confirmed: bool,
        request_headers: dict[str, str] | None = None,
    ) -> AsyncIterator[StreamChunk]:
        """Resume a stream paused on 'confirm_required': run (or skip) the pending
        mutating tool, record the result, then stream the model's continuation."""
        turn = M.TurnMetrics(agent=session_id.split(":", 1)[0] or "chatbot", session_id=session_id)
        turn.app = eco.selected_app_code(request_headers)
        turn.role = eco.selected_role(request_headers)
        session = session_service.get_or_create(session_id)
        pending_raw = (session.metadata.get("pending_actions") or {}).get(action_id)
        if not pending_raw:
            yield StreamChunk(type="error", session_id=session_id, error="No such pending action.")
            return
        tc_id = pending_raw.get("_tc_id", action_id)
        tool_name = pending_raw["tool_name"]
        tool_args = pending_raw.get("tool_args", {})
        session.pending_action_id = None
        (session.metadata.get("pending_actions") or {}).pop(action_id, None)

        if not confirmed:
            session.add_tool_result(tc_id, tool_name, "User declined to run this action.")
            fr = flows.on_decline(session)
            if fr is not None:
                for ch in self._flow_chunks(session, fr):
                    yield ch
                if turn:
                    turn.finish("stop")
                return
            session_service.save(session)
            if turn:
                turn.finish("cancelled")
            yield StreamChunk(type="done", session_id=session_id,
                              content="Action cancelled.", finish_reason="cancelled")
            return

        # Authority gate — an access-governing mutation only runs for an Administration admin.
        if flows.is_access_mutation(tool_name):
            allowed, why = await flows.authorize_onboarding(request_headers)
            if not allowed:
                log.bind(func="access_gate", event="access_denied",
                         tool=tool_name).warning("access mutation refused at confirm (stream)")
                session_service.save(session)
                if turn:
                    turn.finish("stop")
                yield StreamChunk(type="done", session_id=session_id, content=why,
                                  finish_reason="stop")
                return

        yield StreamChunk(type="tool_use", session_id=session_id, content=_friendly_status(tool_name))
        with turn.phase("tools"):
            result = await tool_registry.execute(tool_name, tool_args, request_headers)
        turn.tool(tool_name)
        output = str(result.output) if result.success else f"Error: {result.error}"
        session.add_tool_result(tc_id, tool_name, output)

        # A confirmed WRITE can come back HTTP-200 with a business-error ENVELOPE ({success:false});
        # transport success alone must NOT be read as the write landing. Gate every completion and
        # flow hand-off on this envelope-aware `accepted` flag, so the agent never claims
        # "created/assigned/ready" on a rejected write (the history false-success bug).
        from .ui_blocks import _coerce, _envelope_error
        _env = _coerce(result.output) if result.success else None
        accepted = result.success and not _envelope_error(_env)

        # ── Baseline generate: mirror the FE (wait for the response → show the backend's OWN
        #    message). A guard rejection (IOP / already-in-process / conflict) comes back as a
        #    business-error ENVELOPE ({success:false}) even on HTTP 200, so success alone isn't
        #    enough — detect the envelope and route to the retry path instead of claiming success.
        if tool_name == "bobBaseLineGenerate_put" and flows.is_active(session):
            out_dict = _env if isinstance(_env, dict) else {}
            if accepted:
                session.metadata["_flow_complete"] = flows.terminal_progress(session.metadata.get("flow"))
                fr = flows.baseline_after_generate(session, out_dict)
                session.add_assistant(fr.message)
                session_service.save(session)
                if turn:
                    turn.finish("stop")
                yield StreamChunk(type="done", session_id=session_id, content=fr.message,
                                  suggestions=[Suggestion(**s) for s in fr.suggestions],
                                  progress=session.metadata.pop("_flow_complete", None),
                                  finish_reason="stop")
                return
            fr = await flows.baseline_after_failed_generate(session, out_dict, result.error)
            if fr is not None and getattr(fr, "pending", None):
                pending = self._arm_flow_pending(session, fr)   # re-arms + records the message
                session_service.save(session)
                if turn:
                    turn.finish("stop")
                yield StreamChunk(type="confirm_required", session_id=session_id, content=fr.message,
                                  pending_action=pending,
                                  progress=flows._baseline_progress(session.metadata["flow"]),
                                  finish_reason="confirm_required")
                return

        # Run the skill's dependency chain (if any), then render the outcome as a block +
        # one-line lead-in — no re-run LLM synthesis (which garbles on a bare result turn).
        render_out, render_name = result.output, tool_name
        if accepted:
            async for _ev in self._skill_chain_events(tool_name, tool_args, result.output, request_headers):
                if _ev[0] == "status":
                    yield StreamChunk(type="tool_use", session_id=session_id, content=_ev[1])
                elif _ev[0] == "result":
                    render_out, render_name = _ev[1], _ev[2]
        blocks = blocks_from_outputs([(render_name, render_out if result.success else result.error, result.success)])
        lead = (lead_in(blocks) if blocks else "").strip()
        if not lead or lead == "—":            # never return an empty/blank bubble to the widget
            from .ui_blocks import _user_safe_error
            lead = ("Done." if result.success
                    else _user_safe_error(result.error or "the platform rejected the request"))
        suggestions: list[Suggestion] = []
        if accepted:
            lead, suggestions = await self._post_confirm_flow(session, tool_name, tool_args, lead, request_headers)
        session.add_assistant(lead)
        session_service.save(session)
        if turn:
            turn.finish("stop")
        # A post-confirm resume may have armed another confirm (menu created → role confirm).
        chained = None
        if session.pending_action_id:
            praw = (session.metadata.get("pending_actions") or {}).get(session.pending_action_id)
            if praw:
                chained = PendingAction(**praw)
        if chained is not None:
            yield StreamChunk(type="confirm_required", session_id=session_id, content=lead,
                              blocks=blocks, pending_action=chained,
                              progress=session.metadata.pop("_chain_progress", None),
                              ack=session.metadata.pop("_chain_ack", None),
                              finish_reason="confirm_required")
            return
        yield StreamChunk(type="done", session_id=session_id, content=lead,
                          blocks=blocks, suggestions=suggestions,
                          progress=session.metadata.pop("_flow_complete", None),
                          finish_reason="stop")

    async def _stream_loop(
        self,
        session: Session,
        tools: list[dict[str, Any]],
        system: str,
        request_headers: dict[str, str] | None,
        turn: "M.TurnMetrics | None" = None,
        skill: Any = None,
    ) -> AsyncIterator[StreamChunk]:
        """Shared agentic loop for reply_stream / confirm_stream. `skill` (the turn's pinned
        skill, if any) is threaded in for the ungrounded-answer caveat on the final prose exit."""
        from ..services.llm_service import _extract_text_tool_calls

        session_id = session.session_id
        nudged = False
        tool_outputs: list[tuple[str, Any, bool]] = []
        for _ in range(runtime_config.get_int("LLM_MAX_ITERATIONS")):
            if turn:
                turn.iterations += 1
            messages = session.to_llm_messages()
            text = ""
            tool_calls: list[dict[str, Any]] = []
            gate = _StreamGate(hold_all=not cfg.STREAM_PARTIAL_TEXT)
            try:
                async for kind, payload in llm().stream_chat(messages, tools, system):
                    if kind == "delta":
                        text += payload
                        visible = gate.feed(payload)
                        if visible:
                            yield StreamChunk(type="delta", session_id=session_id, content=visible)
                    elif kind == "tool_calls":
                        tool_calls = payload
                    elif kind == "usage":
                        secs = payload.get("llm_seconds", 0.0) or 0.0
                        pt = int(payload.get("prompt_tokens", 0) or 0)
                        ct = int(payload.get("completion_tokens", 0) or 0)
                        # Aggregate LLM metrics — streaming calls weren't counted before.
                        M.llm_calls_total.labels(cfg.LLM_PROVIDER, cfg.LLM_MODEL, "success").inc()
                        if secs:
                            M.llm_duration.labels(cfg.LLM_PROVIDER, cfg.LLM_MODEL).observe(secs)
                        if pt:
                            M.llm_tokens_total.labels(cfg.LLM_PROVIDER, cfg.LLM_MODEL, "input").inc(pt)
                        if ct:
                            M.llm_tokens_total.labels(cfg.LLM_PROVIDER, cfg.LLM_MODEL, "output").inc(ct)
                        if turn:
                            turn.add_llm(secs, pt, ct)
            except Exception as exc:  # noqa: BLE001
                log.exception(f"reply_stream error: {exc}")
                if turn:
                    turn.finish("error")
                yield StreamChunk(type="error", session_id=session_id, error=str(exc))
                return

            # Recover a tool call the model emitted as text (fallback).
            if not tool_calls and text:
                recovered, cleaned = _extract_text_tool_calls(text)
                if recovered:
                    tool_calls = [{"id": f"tc_{c.name}", "name": c.name, "input": c.input} for c in recovered]
                    text = cleaned

            # Flush the stream gate. If a tool was called, or we're about to nudge on a false-
            # start intent ("I will fetch…"), the held text is a non-answer → DROP it (don't
            # leak it as the reply). Only a genuine final answer flushes its tail.
            tail = gate.close(bool(tool_calls))

            if not tool_calls:
                # Model announced a tool call ("I will fetch…") but didn't emit one → nudge it
                # ONCE to actually make the call instead of dead-ending the turn.
                if not nudged and _looks_like_unfulfilled_intent(text):
                    nudged = True
                    session.add_assistant(text)
                    session.add_user(
                        "Proceed now: call the appropriate tool to get that data, then answer. "
                        "Do not just restate that you will."
                    )
                    session_service.save(session)
                    continue  # drop the tail — it's a false-start, not the answer
                sblocks = blocks_from_outputs(tool_outputs)
                _grounded = _answer_grounded(tool_outputs)
                if turn:
                    turn.grounded = _grounded
                # Hard guard FIRST — before the held text is revealed — so fabricated baseline
                # numbers are never streamed. In the default hold_all mode `tail` is the whole
                # answer, so replacing it fully suppresses the invented figures.
                _bguard = _guard_baseline_numbers(text, _grounded)
                if _bguard is not None:
                    log.bind(event="baseline_number_guard", session_id=session_id,
                             path="stream").warning("blocked ungrounded baseline numbers in model prose")
                    text, tail = _bguard, _bguard
                if tail:
                    yield StreamChunk(type="delta", session_id=session_id, content=tail)
                text = (text or "").strip() or ("" if sblocks else _EMPTY_FALLBACK)
                # Caveat a pinned-skill prose answer that wasn't backed by live data — but only when
                # the hard guard didn't already replace the answer.
                if _bguard is None:
                    _cav = _ungrounded_suffix(text, skill, _grounded)
                    if _cav:
                        text = text.rstrip() + "\n\n" + _cav
                        yield StreamChunk(type="delta", session_id=session_id, content="\n\n" + _cav)
                session.add_assistant(text, blocks=_blocks_dicts(sblocks))
                self._log_answer(session_id, text, sblocks)
                session_service.save(session)
                if turn:
                    turn.finish("stop")
                yield StreamChunk(type="done", session_id=session_id, content=text,
                                  blocks=sblocks, finish_reason="stop")
                return

            # Gate skill mutations BEFORE creating: ask for missing required fields (info),
            # else block on format/uniqueness failure (error).
            verr = await self._validate_skill_calls(tool_calls, request_headers)
            if verr:
                vmsg, vlevel = verr
                fin = "needs_input" if vlevel == "info" else "validation_failed"
                session.add_assistant(vmsg)
                session_service.save(session)
                if turn:
                    turn.finish(fin)
                yield StreamChunk(type="done", session_id=session_id, content=vmsg,
                                  blocks=[UIBlock(type="notice", level=vlevel, text=vmsg)],
                                  finish_reason=fin)
                return

            # Run tools inline; STOP at the first one that needs confirmation.
            executed: list[tuple[dict[str, Any], str]] = []
            pending_tc: dict[str, Any] | None = None
            pending_tool = None
            for tc in tool_calls:
                tool = await tool_registry.get_tool(tc["name"])
                # MCP declares per-tool risk → requires_confirmation (HIGH/CRITICAL). The
                # name-based is_mutation heuristic is only a fallback when metadata is absent.
                needs_confirm = (
                    tool.requires_confirmation if tool is not None else is_mutation(tc["name"])
                )
                if (
                    runtime_config.get_bool("TOOL_RISK_CONFIRMATION")
                    and needs_confirm
                    and not session.metadata.get("bypass_confirmation")
                ):
                    pending_tc = tc
                    pending_tool = tool
                    break
                yield StreamChunk(type="tool_use", session_id=session_id, content=_friendly_status(tc["name"]))
                _t_tool = time.perf_counter()
                result = await tool_registry.execute(tc["name"], tc["input"], request_headers)
                if turn:
                    turn.tools_s += time.perf_counter() - _t_tool
                    turn.tool(tc["name"])
                output = str(result.output) if result.success else f"Error: {result.error}"
                tool_outputs.append((tc["name"], result.output if result.success else result.error, result.success))
                executed.append((tc, output))

            # Record the assistant turn with exactly the tool_calls we handle (the ones run
            # inline + the one gated), so every recorded tool_call gets a matching tool_result
            # (now, or on confirm) — otherwise the next LLM turn 400s on a dangling call.
            handled = [tc for tc, _ in executed] + ([pending_tc] if pending_tc else [])
            session.add_assistant(
                text,
                tool_calls=[
                    {"id": tc["id"], "type": "function",
                     "function": {"name": tc["name"], "arguments": tc["input"]}}
                    for tc in handled
                ],
            )
            for tc, output in executed:
                session.add_tool_result(tc["id"], tc["name"], output)

            # Structured-response mode (Approach B): if the read-only results render as blocks,
            # skip the synthesis LLM call and finish now with a one-line lead-in + blocks. This
            # removes the stream-prose-then-swap-to-table double render and its generation cost.
            if (executed and pending_tc is None and cfg.SKIP_SYNTHESIS_WITH_BLOCKS
                    and not any(is_mutation(tc["name"]) for tc, _ in executed)):
                sblocks = blocks_from_outputs(tool_outputs)
                if sblocks:
                    # Reason over the data to answer the actual question (grounded, no tools),
                    # then attach the card. Falls back to a generic lead-in if synthesis fails.
                    answer = await self._synthesize_answer(session, tool_outputs) or lead_in(sblocks)
                    sblocks = await self._apply_detail(session, sblocks, tool_outputs, request_headers)
                    sblocks = _trim_count_dump(session, sblocks)
                    session.add_assistant(answer)
                    self._log_answer(session_id, answer, sblocks)
                    if turn:
                        turn.grounded = _answer_grounded(tool_outputs)   # backed by real tool data
                    session_service.save(session)
                    if turn:
                        turn.finish("stop")
                    yield StreamChunk(type="done", session_id=session_id, content=answer,
                                      blocks=sblocks, finish_reason="stop")
                    return

            if pending_tc is not None:
                risk = (pending_tool.risk_level if pending_tool else "HIGH").upper()
                human = skills.confirm_summary(pending_tc["name"], pending_tc["input"])
                pending = PendingAction(
                    session_id=session_id,
                    tool_name=pending_tc["name"],
                    tool_args=pending_tc["input"],
                    risk_level=risk,
                    description=human,
                )
                session.pending_action_id = pending.id
                stored = pending.model_dump()
                stored["_tc_id"] = pending_tc["id"]   # tie the confirm back to this tool_call
                session.metadata.setdefault("pending_actions", {})[pending.id] = stored
                session_service.save(session)
                if turn:
                    turn.finish("confirm_required")
                yield StreamChunk(
                    type="confirm_required",
                    session_id=session_id,
                    content=human,
                    pending_action=pending,
                )
                return

            session_service.save(session)

        if turn:
            turn.finish("max_iterations")
        yield StreamChunk(type="done", session_id=session_id, content="",
                          blocks=blocks_from_outputs(tool_outputs), finish_reason="max_iterations")

    # ── Background task runner ────────────────────────────────────────────────

    async def run_background_task(
        self, task_id: str, tool: str, args: dict[str, Any],
        request_headers: dict[str, str] | None,
    ) -> None:
        """Execute a long-running skill in the background: run the entry tool + its `then`
        chain, updating the durable Task with progress and the final result blocks."""
        from ..services import task_service
        task_service.update(task_id, status="running",
                            progress={"step": skills.status_label(tool).rstrip("…"), "pct": 15})
        try:
            result = await tool_registry.execute(tool, dict(args), request_headers)
            if not result.success:
                task_service.update(task_id, status="failed", error=str(result.error))
                return
            render_out, render_name = result.output, tool
            async for ev in self._skill_chain_events(tool, args, result.output, request_headers):
                if ev[0] == "status":
                    task_service.update(task_id, progress={"step": str(ev[1]).rstrip("…")})
                elif ev[0] == "result":
                    render_out, render_name = ev[1], ev[2]
            blocks = blocks_from_outputs([(render_name, render_out, True)])
            task_service.update(task_id, status="succeeded",
                                result=[b.model_dump() for b in blocks],
                                progress={"step": "Done", "pct": 100})
            log.bind(func="task_run", task=task_id).info(f"task {task_id} succeeded")
        except Exception as exc:  # noqa: BLE001
            log.exception(f"background task {task_id} failed: {exc}")
            task_service.update(task_id, status="failed", error=str(exc))

    @staticmethod
    def _detail_hint(level: str | None) -> str:
        """A verbosity instruction appended to the agent system prompt so FREE-FORM (no-tool)
        answers honor the user's Answer-detail setting. (Tool-data answers + cards are shaped
        separately in _synthesize_answer / _apply_detail.) Guided-flow prompts are untouched."""
        lvl = (level or "standard").lower()
        if lvl == "concise":
            return (" ANSWER STYLE — CONCISE: reply in 1-2 short sentences; lead with the answer, "
                    "no preamble, no filler.")
        if lvl == "detailed":
            return (" ANSWER STYLE — DETAILED: give a fuller, well-structured reply — the direct "
                    "answer plus the key supporting context, in a few short sentences or a tight list.")
        return ""  # standard → the model's default length

    async def _apply_detail(
        self, session: Session, blocks: list, tool_outputs: list[tuple[str, Any, bool]],
        request_headers: dict[str, str] | None,
    ) -> list:
        """Shape structured output to the requested verbosity:
        concise → drop the card (answer only) · standard → the card · detailed → card + related."""
        level = (session.metadata.get("detail") or "standard").lower()
        if level == "concise":
            return []
        if level == "detailed":
            return blocks + await self._detailed_extras(tool_outputs, request_headers)
        return blocks

    async def _detailed_extras(
        self, tool_outputs: list[tuple[str, Any, bool]], request_headers: dict[str, str] | None,
    ) -> list:
        """Detailed level: auto-pull closely-related data. For a user lookup, also fetch that
        user's applications + roles and render them as extra cards."""
        from ..services.ui_blocks import _unwrap
        extras: list = []
        for name, output, ok in tool_outputs:
            if not ok or name != "getUserByUserName_get":
                continue
            try:
                data = _unwrap(output)
            except Exception:  # noqa: BLE001
                data = output
            rec = data[0] if isinstance(data, list) and data else data
            uid = (rec.get("id") or rec.get("userId")) if isinstance(rec, dict) else None
            if not uid:
                continue
            for tool in ("getUserAppsByUserId_get", "getUserAppRoleByUserId_post"):
                try:
                    res = await tool_registry.execute(tool, {"userId": uid}, request_headers)
                    if getattr(res, "success", False):
                        extras += blocks_from_outputs([(tool, res.output, True)])
                except Exception:  # noqa: BLE001 — extras are best-effort
                    pass
        return extras

    def _log_answer(self, session_id: str, answer: str, blocks: Any, outcome: str = "stop") -> None:
        """Record the turn's answer snippet in the log ring (request_id auto-attaches) so the
        admin 'Activity' feed can show prompt→answer + errors for validity analysis."""
        try:
            log.bind(event="chat_answer", session_id=session_id,
                     answer=(answer or "")[:240], blocks=len(blocks or []),
                     outcome=outcome).info("chat answer")
        except Exception:  # noqa: BLE001 — telemetry must never break a turn
            pass

    async def _synthesize_answer(self, session: Session, tool_outputs: list[tuple[str, Any, bool]]) -> str:
        """Answer the user's question from the tool data with ONE focused, no-tools LLM call.
        This is far more reliable on a small model than re-running the agentic loop over a big
        result (which derails into "I need more information"). Grounded to GC360, concise."""
        import json as _json
        from ..services.ui_blocks import _unwrap, _coerce, _envelope_error

        question = next((m.content for m in reversed(session.messages) if m.role == "user"), "")
        ctx: list[str] = []
        total = errored = 0
        for name, output, success in tool_outputs:
            total += 1
            # Detect errors the SAME way the rendered card does (transport failure OR a GC
            # envelope carrying a business error) so the lead never contradicts the card:
            # a successful envelope with an empty "errors" field is DATA, not an error.
            coerced = output
            if success:
                try:
                    coerced = _coerce(output)
                except Exception:  # noqa: BLE001
                    coerced = output
            err = str(output) if not success else _envelope_error(coerced)
            if err:
                errored += 1
                ctx.append(f"{name}: ERROR — {str(err)[:300]}")
                continue
            data = coerced
            try:
                data = _unwrap(coerced)
            except Exception:  # noqa: BLE001
                pass
            n = len(data) if isinstance(data, list) else None
            body = _json.dumps(data, default=str)
            if len(body) > 6000:
                body = body[:6000] + " …(truncated)"
            ctx.append(f"{name}{f' returned {n} records' if n is not None else ''}: {body}")

        # Every tool errored → state the failure plainly (detail shows in the card); never let
        # the model report an error as "no matching …". A mix keeps the successful data.
        if total and errored == total:
            return ("I couldn't complete that — the request to the platform failed. "
                    "Please try again in a moment.")
        sys = (
            "You answer questions about the GovConnect 360 platform using ONLY the tool data "
            "provided below — never outside knowledge, never invented values. Answer the user's "
            "question directly in 1-2 sentences: for 'how many' give the count; for 'does X exist' "
            "/ 'is there' say yes or no first; for 'who' / 'which' name the specific record; for "
            "'what is' state the value. Do NOT list every field — the full records are shown to "
            "the user separately as a card. If the data is empty, say nothing matches. Only an "
            "entry explicitly marked 'ERROR' means a tool failed — for those say the request "
            "could not be completed (NEVER call an error 'no results'); ignore empty 'errors' "
            "fields inside otherwise-valid data, and answer from the data that did come back."
        )
        level = (session.metadata.get("detail") or "standard").lower()
        if level == "concise":
            sys += (" CONCISE MODE: there is NO card shown in this mode, so your text must carry "
                    "the information the user asked for. Give the specific values requested, "
                    "compactly — e.g. for 'account details for X' include the key fields (name, "
                    "id, email, account type, status) as a short inline list or one tight "
                    "sentence. Be brief, but NEVER reduce it to a bare 'exists'/yes-no when the "
                    "user asked for details; include the actual values from the data.")
        elif level == "detailed":
            sys += (" DETAILED MODE: give a fuller answer (2-4 sentences) — state the direct "
                    "answer, then note the most relevant supporting fields and any related "
                    "context from the data. Still never invent anything beyond the tool data.")
        msgs = [{"role": "user", "content": f"Question: {question}\n\nData:\n" + "\n".join(ctx)}]
        try:
            resp = await llm().complete(msgs, [], sys)
            return (resp.text or "").strip()
        except Exception as exc:  # noqa: BLE001
            log.bind(func="synthesize").warning(f"synthesis failed: {exc}")
            return ""

    # ── Skill validation & dependency chains ──────────────────────────────────

    async def _validate_skill_calls(self, tool_calls, request_headers) -> tuple[str, str] | None:
        """Gate a skill mutation the model is about to call. Returns (message, level) or None:
          • ("…what would you like…", "info")  → required fields missing: ask, don't error.
          • ("… already exists.", "error")      → format/uniqueness failure: block the create.
        The required-field gate is deterministic — a small model can't skip past it by
        inventing partial values."""
        for tc in tool_calls or []:
            name = getattr(tc, "name", None) or (tc.get("name") if isinstance(tc, dict) else None)
            args = getattr(tc, "input", None)
            if args is None and isinstance(tc, dict):
                args = tc.get("input", {})
            missing = skills.missing_required(name or "", args or {})
            if missing:
                return (skills.ask_for_required(name or "", missing), "info")
            errs = await skills.validate_inputs(name or "", args or {}, tool_registry.execute, request_headers)
            if errs:
                return (" ".join(errs), "error")
        return None

    async def _skill_chain_events(
        self, entry_tool: str, entry_args: dict[str, Any], entry_output: Any,
        request_headers: dict[str, str] | None,
    ):
        """Async generator for a skill's `then` dependency chain. Yields ("status", text)
        BEFORE each step (so the UI can show 'Fetching…/Assigning…' progress), then a final
        ("result", output, source_tool). Threads each step's captured outputs into the next."""
        skill = skills.by_tool(entry_tool)
        render_out, render_name = entry_output, entry_tool
        if skill and skill.then:
            ctx: dict[str, Any] = dict(entry_args or {})
            for step in skill.then:
                yield ("status", skills.status_label(step.tool, step))
                args = skills.resolve_step_args(step, ctx)
                try:
                    res = await tool_registry.execute(step.tool, args, request_headers)
                except Exception as exc:  # noqa: BLE001
                    log.bind(func="skill_chain", step=step.tool).warning(f"chain step failed: {exc}")
                    if step.optional:
                        continue
                    break
                if not res.success:
                    if step.optional:
                        continue
                    log.bind(func="skill_chain", step=step.tool).warning("chain step failed; stopping")
                    break
                for ck, path in step.capture.items():
                    ctx[ck] = skills.dig(res.output, path)
                if step.render:
                    render_out, render_name = res.output, step.tool
                log.bind(func="skill_chain", step=step.tool).info(f"chain step {step.tool} ok")
        yield ("result", render_out, render_name)

    # ── Action confirmation ───────────────────────────────────────────────────

    async def confirm_action(
        self,
        session_id: str,
        action_id: str,
        confirmed: bool,
        request_headers: dict[str, str] | None = None,
    ) -> ChatResponse:
        session = session_service.get_or_create(session_id)

        if not session.pending_action_id:
            return ChatResponse(
                session_id=session_id,
                message_id=str(uuid.uuid4()),
                assistant_message="No pending action to confirm.",
                finish_reason="no_pending_action",
            )

        pending_raw = session.metadata.get("pending_actions", {}).get(action_id)
        if not pending_raw:
            return ChatResponse(
                session_id=session_id,
                message_id=str(uuid.uuid4()),
                assistant_message="Pending action not found.",
                finish_reason="action_not_found",
            )

        pending = PendingAction(**pending_raw)
        session.pending_action_id = None
        session.metadata.setdefault("pending_actions", {}).pop(action_id, None)

        if not confirmed:
            session.add_tool_result(action_id, pending.tool_name, "User cancelled this operation.")
            # If declining an in-flow assign, resume onboarding instead of a dead end.
            fr = flows.on_decline(session)
            if fr is not None:
                return self._flow_response(session, fr)
            session_service.save(session)
            return ChatResponse(
                session_id=session_id,
                message_id=str(uuid.uuid4()),
                assistant_message="Action cancelled by user.",
                finish_reason="cancelled",
            )

        # Authority gate — an access-governing mutation only runs for an Administration admin.
        if flows.is_access_mutation(pending.tool_name):
            allowed, why = await flows.authorize_onboarding(request_headers)
            if not allowed:
                log.bind(func="access_gate", event="access_denied",
                         tool=pending.tool_name).warning("access mutation refused at confirm (sync)")
                session_service.save(session)
                return ChatResponse(session_id=session_id, message_id=str(uuid.uuid4()),
                                    assistant_message=why, finish_reason="stop")

        # Execute the confirmed tool
        result = await tool_registry.execute(pending.tool_name, pending.tool_args, request_headers)
        output_text = str(result.output) if result.success else f"Error: {result.error}"
        session.add_tool_result(action_id, pending.tool_name, output_text)

        # Envelope-aware outcome: a write can come back HTTP-200 with {success:false}; never claim
        # the write landed on transport success alone (mirrors confirm_stream — the false-success fix).
        from .ui_blocks import _coerce, _envelope_error
        _env = _coerce(result.output) if result.success else None
        accepted = result.success and not _envelope_error(_env)

        # Run the skill's dependency chain (if any), threading the entry's collected args.
        render_out, render_name = result.output, pending.tool_name
        if accepted:
            async for _ev in self._skill_chain_events(
                pending.tool_name, pending.tool_args, result.output, request_headers):
                if _ev[0] == "result":
                    render_out, render_name = _ev[1], _ev[2]

        # Render the outcome as a block (success/error notice or a card) rather than a
        # re-run LLM synthesis — which tends to hallucinate on a bare tool-result turn.
        blocks = blocks_from_outputs([(render_name, render_out if result.success else result.error, result.success)])
        final_text = lead_in(blocks) if blocks else output_text
        suggestions: list[Suggestion] = []
        if accepted:
            final_text, suggestions = await self._post_confirm_flow(
                session, pending.tool_name, pending.tool_args, final_text, request_headers)
        session.add_assistant(final_text)
        session_service.save(session)

        # A post-confirm resume may have armed ANOTHER confirm (e.g. menu created → role
        # confirm) — surface it as a fresh confirm_required instead of ending the turn.
        chained = None
        if session.pending_action_id:
            praw = (session.metadata.get("pending_actions") or {}).get(session.pending_action_id)
            if praw:
                chained = PendingAction(**praw)
        return ChatResponse(
            session_id=session_id,
            message_id=str(uuid.uuid4()),
            assistant_message=final_text,
            blocks=blocks,
            suggestions=suggestions,
            pending_action=chained,
            progress=(session.metadata.pop("_chain_progress", None) if chained
                      else session.metadata.pop("_flow_complete", None)),
            ack=session.metadata.pop("_chain_ack", None) if chained else None,
            tool_calls_made=[pending.tool_name],
            finish_reason="confirm_required" if chained else "stop",
        )

    # ── Prompt execution ──────────────────────────────────────────────────────

    async def execute_prompt(
        self,
        session_id: str,
        prompt_name: str,
        arguments: dict[str, str],
        user_id: str | None = None,
    ) -> ChatResponse:
        """Render a server-side prompt and inject it as a user message."""
        rendered = await prompt_registry.execute_prompt(prompt_name, arguments)
        return await self.chat(session_id=session_id, user_message=rendered, user_id=user_id)

    # ── Internal helpers ──────────────────────────────────────────────────────

    async def _process_tool_calls(
        self,
        session: Session,
        tool_calls: list[ToolCall],
        llm_text: str,
        tool_calls_made: list[str],
        request_headers: dict[str, str] | None,
        tool_outputs: list[tuple[str, Any, bool]] | None = None,
    ) -> PendingAction | None:
        """
        Execute tool calls sequentially.
        Returns a PendingAction if any tool requires confirmation, else None.
        `tool_outputs`, when given, collects (name, raw_output, success) per execution
        so the caller can build structured UIBlocks from the actual tool results.
        """
        import json

        for tc in tool_calls:
            tool = await tool_registry.get_tool(tc.name)

            # Risk gate — pause and ask user before executing
            if (
                runtime_config.get_bool("TOOL_RISK_CONFIRMATION")
                and tool
                and tool.requires_confirmation
                and not session.metadata.get("bypass_confirmation")
            ):
                pending = PendingAction(
                    id=str(uuid.uuid4()),
                    session_id=session.session_id,
                    tool_name=tc.name,
                    tool_args=tc.input,
                    risk_level=tool.risk_level,
                    description=skills.confirm_summary(tc.name, tc.input),
                )
                # Record the assistant message + tool_call in history
                openai_tool_calls = [
                    {
                        "id": pending.id,
                        "type": "function",
                        # Ollama expects arguments as an OBJECT, not a JSON string.
                        "function": {"name": tc.name, "arguments": tc.input},
                    }
                ]
                session.add_assistant(llm_text, tool_calls=openai_tool_calls)
                session.metadata.setdefault("pending_actions", {})[pending.id] = pending.model_dump()
                return pending

            # Execute immediately
            log.bind(func="tool_call", tool=tc.name, session_id=session.session_id).info(
                f"Executing tool '{tc.name}'"
            )
            result = await tool_registry.execute(tc.name, tc.input, request_headers)
            tool_calls_made.append(tc.name)
            output = str(result.output) if result.success else f"Error: {result.error}"
            if tool_outputs is not None:
                tool_outputs.append((tc.name, result.output if result.success else result.error, result.success))

            # Record assistant tool_call + tool result. Ollama expects arguments as an
            # OBJECT (dict), not a JSON string — a string here 400s the follow-up turn.
            openai_tool_calls = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": tc.input},
                }
            ]
            session.add_assistant(llm_text, tool_calls=openai_tool_calls)
            session.add_tool_result(tc.id, tc.name, output)

        return None


chat_service = ChatService()
