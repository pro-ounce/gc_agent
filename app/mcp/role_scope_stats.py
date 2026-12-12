"""In-memory rolling stats for C9 capability-scoping (role_policy) decisions — admin surface.

Process-local, best-effort (asyncio single-thread, no lock needed). NOT persisted: resets on
restart, so it is a *live* view ("since last restart"). The durable record is the structured
`func=role_scope` log stream (catalina.out + the agent-audit sink); aggregate from there for
long-range analysis. This store just powers the admin console's at-a-glance panel.
"""
from __future__ import annotations

import time
from collections import Counter, defaultdict, deque

_MAX_RECENT = 50
_TOP_TOOLS = 30


class _Stats:
    def __init__(self) -> None:
        self.started = time.time()
        self.evals = 0                 # select_tools evaluations seen
        self.evals_with_denies = 0
        self.last_mode = "shadow"
        self.by_tier: dict[str, dict[str, int]] = defaultdict(
            lambda: {"evals": 0, "would_deny": 0, "offered": 0})
        self.tool_counts: Counter[str] = Counter()
        self.module_counts: Counter[str] = Counter()
        self.recent: deque[dict] = deque(maxlen=_MAX_RECENT)

    def record(self, mode: str, role_tier: str, offered: int,
               would_deny: list[str], deny_modules: list[str]) -> None:
        self.evals += 1
        self.last_mode = mode
        t = self.by_tier[role_tier or "unknown"]
        t["evals"] += 1
        t["offered"] += offered
        t["would_deny"] += len(would_deny)
        if would_deny:
            self.evals_with_denies += 1
            self.tool_counts.update(would_deny)
            self.module_counts.update(m for m in deny_modules if m)
            self.recent.appendleft({
                "ts": round(time.time(), 3), "mode": mode, "role_tier": role_tier or "unknown",
                "offered": offered, "would_deny": len(would_deny), "sample": would_deny[:12],
            })

    def snapshot(self) -> dict:
        return {
            "mode": self.last_mode,
            "since": round(self.started, 3),
            "uptime_s": round(time.time() - self.started, 1),
            "evals": self.evals,
            "evals_with_denies": self.evals_with_denies,
            "by_tier": {k: dict(v) for k, v in sorted(self.by_tier.items())},
            "top_tools": self.tool_counts.most_common(_TOP_TOOLS),
            "top_modules": self.module_counts.most_common(),
            "recent": list(self.recent),
        }

    def reset(self) -> None:
        self.__init__()


stats = _Stats()
