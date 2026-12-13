"""C7 — live per-caller risk signal (advisory).

The agent already emits security signals turn by turn: C2 integrity blocks, C3 capability
would-block / block, F1 identity mismatch, tool-RAG degradation. This aggregates them into a
rolling, time-windowed per-caller risk score with explainable reasons and tiers (low / elevated /
high), and logs an advisory event the first time a caller crosses into elevated/high.

**Observability first — no enforcement.** The collected data is what decides the per-tool hard-stops
and confirm-at-tier responses later (the C7 next increment). Complements the retrospective audit
scorer in `risk.py` (`score_turns`, over the stored trail) with a live view.

Fail-open + fire-and-forget: a risk-note never breaks a turn. In-memory, resets on restart (the
durable record is the underlying `tool_call_denied` / `exec-authz` / `identity-shadow` logs).
"""
from __future__ import annotations

import time
from collections import defaultdict, deque

from ..commons import metrics as M
from ..commons.logger import get_logger
from . import runtime_config

log = get_logger(__name__)

# Signal weights (tunable). A rolling sum over the window → the caller's score.
_W = {
    "integrity_deny":        35,   # C2 blocked a targetless/unresolved mutation
    "capability_deny":       30,   # C3 strict blocked a write the role can't perform
    "capability_would_block": 18,  # C3 shadow would-block (role can't, not yet enforced)
    "identity_mismatch":     20,   # F1 self-asserted app/role not in the caller's real access
    "rag_fallback":          10,   # tool-RAG fell back to all-tools (degraded retrieval)
    "high_risk_tool":         8,   # a HIGH/CRITICAL tool was attempted
}
_WINDOW_S = 600.0                  # rolling 10-minute window
_RECENT = 50


def _level(score: int) -> str:
    return "high" if score >= 60 else "elevated" if score >= 30 else "low"


class _Store:
    def __init__(self) -> None:
        self.started = time.time()
        self.events: dict[str, deque] = defaultdict(deque)   # caller → deque[(ts, kind, weight)]
        self.flagged: dict[str, str] = {}                    # caller → last tier we logged
        self.recent: deque = deque(maxlen=_RECENT)           # recent elevated/high crossings
        self.totals: dict[str, int] = defaultdict(int)       # kind → lifetime count

    def _score(self, caller: str, now: float) -> int:
        dq = self.events[caller]
        while dq and (now - dq[0][0]) > _WINDOW_S:
            dq.popleft()
        return min(100, sum(w for _, _, w in dq))

    def note(self, caller: str, kind: str, detail: str = "") -> tuple[int, str, bool]:
        now = time.time()
        self.totals[kind] += 1
        self.events[caller].append((now, kind, _W.get(kind, 5)))
        score = self._score(caller, now)
        level = _level(score)
        prev = self.flagged.get(caller)
        if level in ("elevated", "high") and level != prev:
            self.flagged[caller] = level
            self.recent.appendleft({"ts": round(now, 3), "caller": caller[:16], "level": level,
                                    "score": score, "trigger": kind, "detail": detail[:80]})
            return score, level, True
        if level == "low":
            self.flagged.pop(caller, None)
        return score, level, False

    def snapshot(self) -> dict:
        now = time.time()
        callers = []
        for c in list(self.events):
            s = self._score(c, now)
            if s > 0:
                callers.append({"caller": c[:16], "score": s, "level": _level(s)})
        callers.sort(key=lambda x: -x["score"])
        return {"uptime_s": round(now - self.started, 1), "totals": dict(self.totals),
                "active_callers": callers[:20], "recent": list(self.recent),
                "window_s": _WINDOW_S, "weights": _W}

    def reset(self) -> None:
        self.__init__()


store = _Store()


def _caller(headers) -> str:
    try:
        from ..mcp.tool_registry import tool_registry
        return tool_registry._caller_user_id(headers) or "?"
    except Exception:  # noqa: BLE001
        return "?"


def note(headers, kind: str, detail: str = "") -> None:
    """Record a risk signal for the caller behind `headers`; log an advisory event on a new
    elevated/high crossing. Fire-and-forget — never raises."""
    try:
        if not runtime_config.get_bool("AGENT_RISK_ENGINE"):
            return
        caller = _caller(headers)
        score, level, newly = store.note(caller, kind, detail)
        M.risk_signal_total.labels(kind).inc()
        if newly:
            log.bind(func="risk_engine", level=level, score=score, trigger=kind,
                     caller=caller[:16], detail=detail[:60],
                     severity="high" if level == "high" else "medium").warning(
                f"risk: caller reached {level} (score {score}; trigger={kind} {detail[:60]})")
    except Exception as exc:  # noqa: BLE001 — a risk note must never break a turn
        log.bind(func="risk_engine").warning(f"risk note failed (open): {exc}")
