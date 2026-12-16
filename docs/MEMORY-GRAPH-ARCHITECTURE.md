# GC Agent — Memory Graph & Context Architecture

> Design doc (v0.1). Companion to `SECURITY-THREAT-MODEL.md`. Status: design + phase 1 in progress.

## 0. Purpose & decisions

Give the agent **context-based replies and executions** grounded in a graph of the platform's
**authorization entities**, **workflows**, and the **user's prior prompts/responses** — the way Claude
and modern agents work (conversation + persistent memory + retrieval → grounded answer).

**Decisions (locked):**
- **D1 — per-user episodic on a SHARED semantic graph.** Facts about the platform (entities, access) are
  org-wide and shared; a user's history/context is private and scoped to them.
- **D2 — air-gap-safe, no new heavyweight dependency.** No external graph DB, no LangChain. The graph is
  materialized **in-process** from MW data, cached, and persisted to the OpenSearch we already run;
  episodic retrieval reuses the local `nomic-embed` (Ollama).
- **D3 — compliance is first-class.** Episodic memory is sensitive: per-user scoped, redacted at rest,
  retained to policy (FedRAMP AU). It never leaks one user's history into another's context.

## 1. Memory model (four kinds, one graph)

| Kind | Holds | Scope | Backing |
|---|---|---|---|
| **Semantic** | authz/entity facts: user↔role↔privilege↔endpoint↔tool, fundgroup↔org | **shared** | `entity_graph` (materialized from MW) |
| **Procedural** | workflows: skills/flows, steps/slots/tool bindings, flow→depends_on→flow | shared | `skills.py`/`flows.py` → graph (phase 4) |
| **Episodic** | user's prompt/response/execution turns, linked to entities + workflows | **per-user** | OpenSearch + local-embed index |
| **Working** | live session + flow state | per-session | existing session store |

## 2. Graph schema

**Nodes** (typed): `User`, `Application`, `Role`, `Privilege`, `Endpoint`, `Tool`, `FundGroup`, `Org`
(semantic); `Workflow`, `Step` (procedural); `Episode` (episodic).

**Edges** (typed, directional) — the **dependency chains**:
- Authz: `User —HAS→ Role —GRANTS→ Privilege —ALLOWS→ Endpoint —EXPOSES→ Tool`
- Scope: `Role —SCOPED_TO→ Application`, `User —IN→ FundGroup —UNDER→ Org`
- Workflow: `Workflow —REQUIRES→ Entity`, `Workflow —DEPENDS_ON→ Workflow`, `Workflow —RUNS→ Tool`
- Episodic: `Episode —BY→ User`, `Episode —REFERENCED→ Entity`, `Episode —RAN→ Workflow`,
  `Episode —FOLLOWS→ Episode` (temporal), `Episode —OUTCOME→ {ok|error:<code>}`

A **dependency chain** is a path query over these edges, e.g.:
- *"may this user run tool T?"* → `Tool ←EXPOSES— Endpoint ←ALLOWS— Privilege ←GRANTS— Role ←HAS— User`
  (this is **F2b**: the real per-tool privilege, replacing C9's role-name tier).
- *"who is 'them'?"* → the most recent `Episode BY user REFERENCED User` → the concrete entity.

## 3. Per-turn loop

1. **Resolve** — resolve cross-turn references ("them", "that role", "the same user") against the user's
   recent episodes + the entity graph → concrete nodes. *(Fixes QA: follow-up context loss, wrong-target.)*
2. **Retrieve** — pull the relevant subgraph: the caller's authz neighborhood (what they can do), the
   likely/in-flight workflow, and the top-N prior episodes (recency + local-embedding similarity).
3. **Ground** — feed that context into the reply (grounded, personalized) **and** the execution: C9/C3
   decide on the real `role→privilege→endpoint` chain; the workflow graph fills slots from prior context.
4. **Record** — the turn becomes an `Episode` node linked to entities/workflow/outcome (incl. error codes).

## 4. Storage & retrieval (air-gap-safe)

- **Semantic graph**: built in-process (adjacency / `networkx`, pure Python) from
  `getAllRestEndpoints` (endpoint + operationType + applicationId + methodName),
  `getEndpointGroupsByApplicationRole` (role→endpoints), `getAllAppRolePrivileges` (role→privilege),
  `getActiveUserAppRolesByUserId` (user→roles) + the user/app/role catalogues. TTL-cached; persisted to
  OpenSearch (`agent-graph`) so a cold start doesn't re-pull everything.
- **Episodic**: each turn → an episode doc in OpenSearch keyed by user, with a `nomic-embed` vector for
  semantic recall. Retrieval = recency window ∪ top-k vector hits, **filtered to the caller's user id**.
- **No external service** — all inference (embeddings) and storage are local to the air-gapped box.

## 5. PII, scoping & retention (compliance — first-class)

- **Scoping**: episodic reads are hard-filtered to the caller's `sub` (JWT). The semantic graph is shared
  but **read through the caller's authz neighborhood** — a user's retrieved context never includes
  entities they can't see (ties to the access-scope-default rule + C9/C3).
- **Redaction**: episode content is redacted at rest with the existing file-sink redaction
  (`logger._scrub`); no raw secrets/PII in the durable store.
- **Retention**: episodic TTL + archival policy (configurable; default retain-then-archive) to satisfy
  FedRAMP AU retention; the semantic graph is rebuildable (no retention concern).

## 6. FedRAMP High mapping

- **AU** — every reply/execution is an explainable, traceable graph path ("allowed via role R → priv P →
  endpoint E"); episodic store + outcomes are the audit evidence.
- **AC** — F2b (real per-tool privilege) + per-user context scoping = least privilege, enforced and provable.
- **SC/SR** — no new external dependency or egress; in-process + local models.

## 7. Phased plan (each shippable, shadow-first where it enforces)

1. **Semantic authz graph** (`entity_graph`) — materialize + persist; expose `allowed_tools(role/user)`
   and `resolve_*`. *Delivers F2b + the wrong-target resolver fix.* ← in progress
2. **Episodic store** — episode docs with entity/workflow links + local-embed index (extends history/audit).
3. **Resolve + retrieve** — the reference-resolution + subgraph-retrieval steps, wired into the turn.
4. **Procedural/workflow graph** — model skills/flows + dependencies → multi-step chaining, slot-fill.
5. **Grounding** — retrieved context wired into reply + execution + the authz decision; flip C9/C3 to the
   graph chain.
