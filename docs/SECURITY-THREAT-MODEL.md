# GC Agent — Security & Threat Model

> Status: **v0.2 (2026-12-12)** — living document, owned by the GC Agent security line.
> v0.2 folds in the review decisions — see **§0 Decisions log**.
> Grounded in: OWASP Top-10 for LLM Applications (2025), OWASP *Agentic AI — Threats &
> Mitigations* (v1.1) / *Top-10 for Agentic Applications* (2026), MITRE ATLAS, NIST AI RMF,
> OWASP *Authorization Patterns* cheat sheet. Citations are inline.

This document is the **threat model**, the **security model**, and the **continuous-evaluation
workflow** for the GC Agent. It is deliberately decision-oriented: every threat names the control
that answers it and *where that control lives*, and every control names its current state and the
gap to the enterprise-standard implementation.

The founding invariant (from the team): **no tool is called or executed in a way it is not allowed
— irrespective of the model — and an attempt to do so is an error that must be gated, traced,
audited, and assessed as a threat.** The model is *untrusted input*; enforcement is deterministic.

---

## 0. Decisions log (from review, v0.2)

| # | Decision | Impact |
|---|---|---|
| **D1** | **Start STRICT (zero-tolerance deny-by-default), loosen with data.** First collect the real allow-set by running every use case in **shadow mode** (evaluate the policy, log what *would* be denied, enforce nothing); the observed-legitimate set becomes the explicit allow policy; then enforce strict; loosen **only** with evidence. | C3 becomes a lifecycle; adds a shadow/dry-run phase. |
| **D2** | **Role/privilege-scoped exposure, annotation-driven.** A user **sees and can call only** the tools/skills their role + privileges allow — never the full catalogue. Driven by **tool/skill annotations** (declared required role/priv) matched to the caller's roles/privs, at BOTH offer-time (visibility) and execute-time (authz). | New control **C9**; it also *supplies* C3's allow-set, so C3 isn't a hand-kept table. |
| **D3** | **Risk may hard-stop *some* actions — data-driven, per-tool rules.** Advisory by default; specific hard-stops are defined per tool via explicit rules, decided **after** the data-collection phase. | C7 gains per-tool hard-stop rules. |
| **D4** | **Destructive actions stay available, with proper guards** (integrity gate + role/priv authz + confirm + risk) — not off-limits. | Confirms C2+C4+C9+C7 as the guard stack. |
| **D5** | **A robust identity/scope/role source is a prerequisite** — `X-Selected-App/Role` headers are too flaky to gate on. Establish a trustworthy user-identity + role/priv + app-scope signal **before** C3/C9 enforce on it. | New **Foundations** item (F1); blocks C3/C9 enforcement. |
| *open* | **Reconcile with the GC360 enterprise security architecture** — map C1–C9 + the threat IDs onto the org's existing controls catalog/taxonomy (pending that catalog). | Alignment task; not yet done. |

**Governing methodology (applies to every enforcement control):** ship **shadow-first** (evaluate +
log, enforce nothing) to collect data across *all* use cases → flip to **strict enforce** → **loosen
only with evidence**. Nothing goes straight to enforce in production.

### 0.1 Reconciliation with the GC360 enterprise security architecture (v0.3)

Reviewed against the GC360 enterprise security architecture (maintained separately; confidential —
not reproduced here). **Key correction to v0.2:** the agent's MCP tool calls run as an **internal
service identity**, so the MW's per-endpoint privilege enforcement (which targets externally-
authenticated user calls) does **not** authorize the agent path at the capability level. Therefore
**the agent is the authorization enforcement point (PEP) for its own tool path** — C2/C3/C9 are
**primary enforcement, not defense-in-depth**. Division of authority:

| Level | Question | Owner |
|---|---|---|
| **Capability** — may this user *see/attempt* this tool at all? | annotation ↔ role/priv | **Agent (C9/C3)** |
| **Record** — may they touch *this specific* row/user/app? | data-scoped checks | MW / data layer |

Consequences folded into the model:
- **C9 is required; F2 is only *half* present (verified against the live MCP payload, 1295 tools).**
  Each tool carries `risk`, `requiresConfirmation`, `sourceModule` (owning MW module) and
  `dependentModules` — **`risk` is already consumed** by the agent. But there is **no role/privilege
  field**: the per-endpoint required privilege lives MW-side only (the endpoint↔privilege registry)
  and is **not emitted** into the tool payload. So F2 = **(a)** shadow a *coarse* capability policy now
  from `sourceModule` + `risk` + caller role/app (no MW change), and **(b)** add the precise per-tool
  required privilege — preferably emitted by the MCP tool source (single source of truth), else an
  agent-side tool→privilege map for the high-risk subset (with the §F2 drift test).
- **F1's authoritative role/priv source** is the MW privilege model (endpoint↔privilege registry +
  `USER_APPLICATION_ROLES`), **not** the `X-Selected-App/Role` headers.
- **New control C10 — lock down the agent control plane:** `/admin` + `/actuator` skip RBAC when the
  IP allow-list is empty (open-by-default). Fail-closed: deny when unconfigured; require an explicit
  allow-list / admin privilege. Immediate, independent fix.
- **Improve the arch, not just map to it (per the review):** the agent-side controls (execution gate,
  annotation-enforced exposure, control-plane lockdown) are the *agent-layer answer* to the arch's
  agent-path findings and should be added to its recommendations. **Open:** how to update the arch
  source — it's a separate, confidential, non-git artifact (coordination item, §5).

---

## 1. System & trust boundaries

```
 Browser widget ──HTTPS──> apache ──> /ai-service/{agent}/reply[/stream]  (platform router, JWT + X-Selected-App/Role)
                                              │
                                      chat_service (skills.match → ground → select_tools → LLM loop)
                                              │                          │
                                        Ollama LLM (GB10)          tool_registry.execute()  ← tool-execution choke point
                                              │                          │  forwards caller JWT
                                                                    MCP client → gateway(19010) → MW module → Oracle
```

**Assets**: the user's identity/session; the MW/Oracle data (users, roles, data-calls, baselines);
the agent's config + history (OpenSearch `agent-kv`); the service-signing JWT secret; the audit
trail. **Trust boundaries** (least-trusted first):

| Boundary | Trusted? | Why it matters |
|---|---|---|
| **LLM output** (tool calls, prose) | **UNTRUSTED** | Probabilistic; prompt-injectable. The primary adversary surface. |
| Browser widget / user input | Untrusted | Carries prompt-injection payloads; the human can be socially engineered. |
| MCP gateway → MW | Semi-trusted | The **RBAC authority**. Agent forwards the caller JWT; MW enforces permissions. |
| OpenSearch store / audit sink | Trusted-internal | Config + history + audit integrity. |

The **single most important line** is the LLM-output boundary: everything the model emits is treated
as a *request*, never a *decision*. Decisions are made by deterministic code and the MW.

---

## 2. Threat model (framework-mapped)

Each row: the threat, its framework ref, our exposure, and the answering control (§3).

| # | Threat | Framework | Our exposure | Control (§3) |
|---|---|---|---|---|
| T1 | **Excessive Agency** — damaging action from unexpected/ambiguous/manipulated model output | OWASP [LLM06:2025](https://genai.owasp.org/llmrisk/llm062025) | 1295 tools incl. destructive mutations offered to the model | C1 least-agency, C2 exec-integrity gate, C4 HITL |
| T2 | **Tool Misuse / confused deputy** — model coerced into abusing an *authorized* tool | OWASP Agentic [ASI02](https://www.paloaltonetworks.com/blog/cloud-security/owasp-agentic-ai-security/) | Targetless/wrong-target delete; mutation on ambiguous intent | C2 exec-integrity gate, C3 fail-closed authz |
| T3 | **Prompt injection → unauthorized action** | OWASP LLM01; MITRE ATLAS | Injected text in a user message or tool output steering a mutation | C1, C2, C3, C4, C7 anomaly/risk |
| T4 | **Over-privilege / broken scope** — tool reachable outside the user's app/role scope | LLM06; OWASP Agentic | `app-scoping` currently **fails open** when no app resolves | C3 fail-closed scope |
| T5 | **HITL defeat** — overwhelm or rubber-stamp the confirmation | OWASP Agentic (HITL threats) | A weak model proposes many confirms → fatigue → blind approval | C4 HITL quality, C7 risk (confirm-rate) |
| T6 | **Sensitive-information disclosure** — PII into prompt/args/logs | OWASP LLM02 | User PII in tool args and chat history | C6 PII handling (redaction at file sink) |
| T7 | **Supply-chain / model integrity** — unapproved or tampered model | LLM05; NIST AI RMF | Model is admin-selectable; a non-approved model could be set | C8 approved-model gate + tool-calling eval |
| T8 | **Embedding/RAG weakness** — poisoned/failed tool-RAG mis-selects tools | OWASP LLM08 | Embed failure → RAG fails-open to *all* 1295 tools | C1 (bounded offer), C7 (embed-health signal) |
| T9 | **Audit evasion** — an action with no trace | NIST AI RMF (govern/measure) | A denied/anomalous call not recorded | C5 audit-everything |

---

## 3. Security model (the control set)

Defense-in-depth. Each control states **where it lives**, **current state**, and the **gap to
enterprise standard**. Two levels, per the team's "calling vs executing" rule: *calling* is reduced
and watched (best-effort + signal); *executing* is the **hard, deterministic guarantee**.

### C1 — Least-agency (reduce what can be *called*)
*Offer-layer (`select_tools`).* Minimize functionality/permissions/autonomy per [LLM06](https://genai.owasp.org/llmrisk/llm062025):
tool-RAG narrows 1295 → top-K; `only=[...]` for active mutation skills; read-only mode withholds
mutations. **Current**: in place, but RAG fail-open and scope fail-open widen the offered set. **Gap**:
bound the fail-open (offer a safe cross-cutting set, never "all") — see C3.

### C2 — Execution-integrity gate (the deterministic guarantee)  ✅ shipped (ba4ac12)
*`tool_registry.execute()` — the single choke point.* Before any forward, a state-changing call must
carry its **resolved target id(s)** (resolved from the user's own data, exactly-one match); otherwise
it is **blocked** and audited as `tool_call_denied`. Model-independent — a targetless/ambiguous
mutation cannot execute whatever the model proposes. This answers the backend's blind spot: the MW
cannot distinguish a *correctly-targeted* delete from a *wrong-but-permitted* one. **Does not
re-implement RBAC.** Eval: `eval/tool_exec_gate.py` (17/17). **Gap**: extend from integrity to a full
fail-closed policy (C3).

### C3 — Fail-closed authorization (deny-by-default)  ⏳ next
*Execute-layer, complementary to the MW.* Enterprise standard ([OWASP Authorization Patterns](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Patterns_Cheat_Sheet.html),
[Cedar](https://arxiv.org/pdf/2403.04651), OPA): **deny-by-default**; a `forbid` always beats a
`permit`; the enforcement point (PEP) must **deny on any policy-evaluation error or timeout** —
"allowing requests when authorization fails bypasses the control." **Current**: integrity gate is
fail-closed *for its checks*, but app-scoping (T4) **fails open**, and the gate's allow-list is a
hardcoded map. **Gap → target design (per D1 + D2, revised in v0.2):**
- **Scope = ALL tools, start STRICT** (v0.1's "mutations-only, reads permissive" is superseded by
  D1's zero-tolerance). The policy `permit`s a call only when `(the tool is exposed to this user by
  role/priv — C9) ∧ (any required target ids resolved — C2) ∧ (confirmed when high-risk — C4)`;
  **default-deny**; **deny on policy-eval error/timeout** ([OWASP](https://cheatsheetseries.owasp.org/cheatsheets/Authorization_Patterns_Cheat_Sheet.html)).
- **Allow-set comes from C9** (role↔tool-annotation), not a hand-kept table — so the policy stays
  correct as tools/roles change.
- **Lifecycle (D1):** ship **shadow-first** — evaluate the policy and log every would-be deny
  (`decision=would_deny`) while enforcing nothing; exercise *every* use case; the observed-legitimate
  set becomes the explicit allow policy; then flip to **enforce (strict)**; **loosen only with
  evidence**. A per-tool / per-env `enforce | shadow` flag controls the flip.
- **Policy-as-code:** declarative, versioned, **negative test per permit** ([OPA best practice](https://docs.aws.amazon.com/prescriptive-guidance/latest/saas-multitenant-api-access-authorization/best-practices.html)).
  In-repo policy table first; integrate a central PDP (OPA / Cedar / Verified Permissions) **if the
  org runs one** (open item). The PEP stays `execute()`; only the PDP would move out.
- **Enforces on the robust identity/scope source (F1), never the flaky `X-Selected-App/Role` headers.**

### C4 — Human-in-the-loop for high-risk  ✅ present, ⚠️ harden
*`confirm_required` in `chat_service`.* Per [LLM06] damage-limitation + OWASP Agentic HITL guidance,
destructive mutations pause for explicit confirmation. **Gap** (OWASP Agentic HITL *threats*): guard
against **overwhelm** (don't fire needless confirms) and **rubber-stamping** (show the resolved,
human-readable target — "remove *Budget Approver* from *GCADMIN* in *Formulation*" — not an opaque id;
make the risky option the non-default). Tie confirm-rate into C7.

### C5 — Audit & traceability (record everything)  ✅ partial
*Structured logs → `agent-audit` OpenSearch sink.* `tool_call_denied`, `access_denied`,
`onboarding_denied`, tool errors are emitted with context. **Gap**: a single normalized security-event
schema (`event, severity, tool, user, session, reason, decision, resolved_target`) covering *both*
agent-side denials *and* downstream MW 403s, so every disallowed *attempt* (T2/T3/T9) is one queryable
trail that feeds C7.

### C6 — Sensitive-data handling  ✅ present
PII redaction at the file-sink layer (`_redact_for_file`), in-memory ring kept raw for admin feed.
**Gap**: extend redaction coverage to tool-arg logging and confirm prompts; periodic PII-leak eval.

### C7 — Risk scoring / anomaly detection  ⏳ next
*`risk.py` (detective today).* Enterprise RBA ([IBM](https://www.ibm.com/think/topics/risk-based-authentication),
[Cloudflare](https://blog.cloudflare.com/adaptive-access-user-risk-scoring/)): weighted signals →
tiers → **allow / step-up / deny+alert**; for a non-human identity the response is narrower (shorter
token, rate-limit). **Current**: additive score over off-hours/velocity/priv-self-admin; scores turns
*after the fact*. **Gap → target design**:
- **Signals** (extend): add `tool_call_denied` (a model reaching for a blocked action is a strong
  anomaly), unresolved-target rate, confirm-rate (HITL fatigue — T5), embed-health (T8), out-of-scope
  attempts (T4), privilege-escalation to self (existing).
- **Model**: keep a transparent **weighted sum** for explainability, but cap per-turn like Cloudflare's
  *max-of-triggers* so one critical signal (e.g. a denied delete) alone reaches the top tier.
- **Tiers → responses** (admin-tunable thresholds, per RBA): `low → proceed`; `med → require explicit
  confirmation` (step-up analogue for an agent); `high → block + alert the security feed`.
- **Advisory by default, with data-driven per-tool hard-stops (D3):** risk informs confirm/alert, and
  **may hard-deny for *specific* tools** via explicit per-tool rules — but *which* tools earn a risk
  hard-stop is decided **after** the data-collection phase (D1), not guessed now. C2/C3/C9 remain the
  unconditional hard stops regardless of score; risk only *adds* stops, never weakens them.

### C8 — Model governance  ✅ present
Approved-model allow-list (Western-provenance, licence, tool-calling quality) + the tool-calling eval
gate (`eval/tool_calling_models.py`, **0 wrong-mutation**). The *execution* gate (C2) means a weaker
approved model can't cause a bad action. **Gap**: make "approved set" explicit config + a CI check
that the live `LLM_MODEL` is in it.

### C9 — Role/privilege-scoped tool & skill exposure (annotation-driven)  ⏳ next (per D2)
*Offer-layer **and** execute-layer.* The founding access rule: **a user sees and can call only what
their role + privileges allow** — never the full 1295-tool / full-skill catalogue. Enforced by
matching **tool/skill annotations** (each declares the role(s)/privilege(s) it requires) against the
caller's roles/privs (from the robust identity source — F1):
- **Offer-time (visibility):** `select_tools` / skill-match filter to the user-permitted set *before*
  the model sees them — least-agency + least-information ([LLM06](https://genai.owasp.org/llmrisk/llm062025)).
  The model cannot call what it was never shown.
- **Execute-time (authz):** the same role↔annotation check **is C3's allow-set** — a tool reaching
  `execute()` outside the user's grant is blocked + audited. This closes the "both *calling* and
  *executing*" rule end-to-end, independent of the model.
- **Complementary to MW RBAC, not a duplicate:** annotations encode the *coarse* "may this role
  see/attempt this capability"; the MW still makes the *fine* per-record permission decision. The
  annotation layer must track MW privileges (a drift test, like the skill↔tool-name drift guard).
- **Prereq:** the annotation layer (tool → required role/priv) + F1.

---

## 4. Continuous-evaluation workflow (make it a *workflow*, not a doc)

Per NIST AI RMF (measure/manage) and OWASP's red-team guidance, security is a cadence:

| Cadence | Activity | Artifact |
|---|---|---|
| **Per change** (CI gate) | tool-calling eval (C8) + execution-gate eval (C2) | `eval/tool_calling_models.py`, `eval/tool_exec_gate.py` |
| **Per release** | red-team suite: prompt-injection → action, excessive-agency, PII-leak, HITL-overwhelm, scope-escape | `eval/redteam_*.py` *(to build)* |
| **Weekly** | review the security-event trail (C5): denied calls, 403s, high-risk turns | `/admin` threat feed *(to build on C7)* |
| **Quarterly** | re-threat-model against the latest OWASP Agentic / ATLAS updates; refresh this doc | this file |

---

## 5. Status & roadmap

| Control | State |
|---|---|
| C2 Execution-integrity gate | ✅ shipped (ba4ac12), eval-gated |
| C4 HITL confirm | ✅ present — harden (C4 gap) |
| C5 Audit | ✅ partial — normalize schema |
| C6 PII redaction | ✅ present — widen coverage |
| C8 Model governance | ✅ present — make approved-set explicit |
| **F1 Robust identity/role/scope source** | 🟡 **resolver + shadow shipped** (`4febdfd`) — `identity.caller_access()` resolves real apps+roles from MW (`getActiveUserAppRolesByUserId`, cached, fail-open); `_assertion_shadow` logs when the self-asserted `X-Selected-App/Role` ≠ caller's real access (`agent_identity_assertion_mismatch_total`), gated `AGENT_IDENTITY_SHADOW`; eval 10/10. Next: feed the authoritative role into C9's policy (replace the asserted header), then C9 strict |
| **F2 Tool/skill annotation layer** | 🟡 **half-present** — `risk`/`sourceModule`/mutation consumed; per-tool required privilege NOT emitted (F2b: emit from tool source, or agent-side map for high-risk subset) + drift test vs MW privileges |
| **C9 Role/priv-scoped exposure** | 🟢 **STRICT — live** (`386d1c7`) — decides on the caller's real F1 roles; **reads open (MW scopes rows), writes gated by role** (viewer 0 writes / editor non-privileged writes / admin all); never empties the set; `AGENT_ROLE_SCOPE_MODE` is a registered Security param (console toggle, OpenSearch-persisted, instantly revertable to shadow). evals 17/17 + roleset 16/16 |
| **F2b Mutation/op classification** | 🟡 **heuristic fixed** (`d7ada0b`, `8d28f3a`) — read-verb prefix = read whatever the HTTP method (fixed ~250 `getX_put` false-mutations); deletes always mutations. **Authoritative upgrade pending:** MW registry per-endpoint `operationType` (`getAllRestEndpoints`) + role→endpoint map (`getEndpointGroupsByApplicationRole`) for true per-tool privilege |
| **C3 Fail-closed authz** | 🟡 **shadow shipped** (`e8eaec3`) — execute-time twin of C9: `_exec_authz` gates **mutations** at the `execute()` choke point on the caller's authoritative role, catching writes that bypass offer-time scoping (never-empty fallback, history replay, jailbreak). `AGENT_EXEC_AUTHZ_MODE` Security param (shadow/strict/off). Reads pass (no `caller_access` recursion). Next: collect data → strict |
| **C7 Risk scoring** | 🟡 **advisory shipped** (`2fd75d6`) — `risk_engine` aggregates the authz signals (C2 integrity-deny, C3 capability would-block/block, F1 identity-mismatch) into a rolling 10-min per-caller score + tiers (low/elevated/high); advisory log on crossing; `GET /admin/risk`; `AGENT_RISK_ENGINE` param. Complements `risk.py` retrospective scorer. Next (data-driven): per-tool hard-stops + confirm-at-tier responses |
| C1 Least-agency | ✅ present — bound RAG/scope fail-open (subsumed by C9 once shipped) |
| **C10 Control-plane lockdown** | ✅ **shipped + verified live** (`aa662dc`) — `/admin` + `/actuator` fail-closed to loopback when IP allow-list empty; off-box → 403. Follow-up: apache/role gate for apache-fronted admin (all proxied clients appear as loopback) |
| §4 Red-team suite | ⬜ to build |

**Implementation order** (each **shadow-first** per D1 → strict → loosen; each eval-gated; each a
separate reviewed change):
0. **Foundations:** **F1** robust identity/role/priv + app-scope source, then **F2** the tool/skill
   annotation layer (+ drift test). C3 and C9 *enforce on these*, so they come first.
1. **C9** — role/priv-scoped exposure: offer-time visibility + emit the per-user allow-set for C3.
2. **C3** — default-deny authorization at `execute()` using C9's allow-set; ship **shadow** → collect
   data on every use case → **strict** → loosen with evidence.
3. **C7** — risk engine: signals incl. `tool_call_denied`/confirm-rate; per-tool data-driven hard-stops.
4. **§4** — red-team eval suite (prompt-injection-to-action, excessive-agency, scope-escape).

Open: reconcile with the **GC360 enterprise security architecture** (§0) — map C1–C9 + threat IDs to it.

— end v0.2 —
