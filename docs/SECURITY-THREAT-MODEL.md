# GC Agent — Security & Threat Model

> Status: **v0.1 (2026-12-12)** — living document, owned by the GC Agent security line.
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
hardcoded map. **Gap → target design**:
- Model a **policy decision** for every *mutation* at execute: `permit` only if `(tool ∈ allowed-set
  for the user's selected app/role) ∧ (target ids resolved) ∧ (confirmed when high-risk)`; **default
  deny**; **deny on evaluation error**. Reads stay permissive (they're RBAC-bounded downstream and
  low-blast-radius) to avoid breaking general queries — this is the fail-*closed-for-mutations*
  scoping, not a wholesale offer-layer flip.
- Treat the allow-list as **policy-as-code**: declarative, versioned, with a **negative test per
  permit** ([OPA best practice](https://docs.aws.amazon.com/prescriptive-guidance/latest/saas-multitenant-api-access-authorization/best-practices.html)).
  Start in-repo (a reviewed Python policy table + tests); OPA/Cedar is the later option if policy
  volume grows — the PEP (`execute()`) stays the same, only the PDP moves out.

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
- Keep it **advisory over the deterministic gates**, never a replacement: C2/C3 still hard-stop
  regardless of score.

### C8 — Model governance  ✅ present
Approved-model allow-list (Western-provenance, licence, tool-calling quality) + the tool-calling eval
gate (`eval/tool_calling_models.py`, **0 wrong-mutation**). The *execution* gate (C2) means a weaker
approved model can't cause a bad action. **Gap**: make "approved set" explicit config + a CI check
that the live `LLM_MODEL` is in it.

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
| **C3 Fail-closed authz** | ⏳ **next** — deny-by-default mutation policy + fail-closed scope + policy-as-code + deny-on-error |
| **C7 Risk scoring** | ⏳ **next** — signals (+denied/confirm-rate/embed-health), weighted-sum+cap, tiers→responses, advisory |
| C1 Least-agency | ✅ present — bound the RAG/scope fail-open |
| §4 Red-team suite | ⬜ to build |

**Immediate implementation order** (each eval-gated, each a separate reviewed change):
1. **C3** — the fail-closed mutation-authorization policy at `execute()` (default-deny, resolved-target
   ∧ in-scope, deny-on-error) + policy table + negative tests.
2. **C7** — evolve `risk.py` into the signal/score/tier engine; wire `tool_call_denied` + confirm-rate.
3. **§4** — the red-team eval suite (prompt-injection-to-action, excessive-agency, scope-escape).

— end v0.1 —
