# Decision Log

Lightweight ADRs. Newest at the bottom. Every entry records what was decided, why, and
**what was rejected** — so later choices don't silently contradict earlier ones.

Status values: `accepted` · `superseded by ADR-NNN` · `revisit`

---

## ADR-001 — LangGraph for orchestration
**Date:** 2026-08-06 · **Status:** accepted

Use LangGraph as the multi-agent state machine, with `langgraph-checkpoint-postgres` as the
checkpointer.

**Why.** The project's differentiator is stateful adaptation across sessions. LangGraph's
checkpointer gives durable, resumable threads and `interrupt()`-based human-in-the-loop for
free — hand-rolling that is weeks of work and the buggiest possible place to be original.

**Rejected.** Bare LangChain chains (no state machine, no resume). CrewAI (opinionated agent
metaphors, weaker persistence story). Hand-rolled orchestration (all the cost, none of the credit).

---

## ADR-002 — Open domain, not a fixed subject
**Date:** 2026-08-06 · **Status:** accepted

The learner names any coding/software/tech topic. There is no hardcoded subject.

**Why.** Better product and a better demo. It also makes MCP structurally necessary rather than
decorative — arbitrary topics cannot have hardcoded content.

**Cost, accepted knowingly.** Loses objectively verifiable assessment as the default. A fixed
subject (e.g. SQL) would have allowed grading by executing queries and diffing result sets.
Partially recovered by ADR-006.

**Rejected.** SQL-only (strongest assessment story, weakest product story). Multi-subject with
hand-authored graphs (doesn't scale past two subjects).

---

## ADR-003 — Concept DAG is generated and cached, not hand-authored
**Date:** 2026-08-06 · **Status:** accepted

A Curriculum Architect agent generates a prerequisite DAG per topic; it is validated in code
and cached in Postgres keyed by normalized topic.

**Why.** Without an explicit prerequisite graph the "planner agent" degenerates into an LLM
emitting a list — the wrapper-around-one-LLM-call failure mode this project exists to avoid.
Generation preserves the graph as the intellectual core while supporting open domain. Caching
amortizes the most expensive and least reliable call across all learners of a topic.

**Rejected.** Hand-authored graphs (incompatible with ADR-002). No graph at all (guts the
architecture). Per-learner regeneration (expensive, non-reproducible, no shared asset).

---

## ADR-004 — Grounded generation: fetch sources before generating
**Date:** 2026-08-06 · **Status:** accepted

The Architect retrieves real documentation via MCP *before* emitting the DAG, and cites
sources per concept.

**Why.** A hallucinated curriculum with subtly wrong prerequisite ordering is worse than
useless — it is confidently wrong pedagogy. Grounding makes the curriculum defensible and
gives MCP a load-bearing role.

**Cost.** Slower first-run for a new topic; more moving parts; a hard dependency on network
retrieval. Mitigated by caching (ADR-003) and by an explicit degraded path (ADR-011).

**Rejected.** Generate-then-validate-structure-only (fast, but validates shape not correctness).
Generate-now-verify-async (best UX, but two code paths plus reconciliation — too much for the
timeline). Human-in-the-loop approval (interesting UI, but makes the learner do QA).

---

## ADR-005 — Path re-sequencing is out of scope
**Date:** 2026-08-06 · **Status:** accepted

The DAG is immutable after generation. The Planner selects from it; it does not restructure it.

**Why.** Scope control. Three adaptation signals (ADR-007) already fill the timeline.

**Consequence.** Do **not** claim "dynamic curriculum restructuring" anywhere. The honest claim
is remediation injection and queue merging over a fixed graph.

---

## ADR-006 — Tiered assessment: execution where possible, rubric elsewhere
**Date:** 2026-08-06 · **Status:** accepted

Code-bearing items are graded by running them in a sandbox against generated tests; conceptual
items are graded by an LLM against a structured rubric. Both sit behind one `Assessor` interface.

**Why.** Recovers most of the verifiable-assessment value lost in ADR-002, since most tech
topics are code-adjacent.

**Rejected.** Rubric-only (weakest claim; "how do you know the grades are right?" has no good
answer). MCQ-only (deterministic but too shallow to diagnose misconceptions). Dual-pass LLM
grading (cheap credibility, still not ground truth).

**See also** ADR-010 for timing.

---

## ADR-007 — Three adaptation signals
**Date:** 2026-08-06 · **Status:** accepted

Misconception diagnosis, FSRS spaced repetition, and pace/difficulty modulation. Nothing else.

**Why.** Each is roughly one milestone. Misconception diagnosis is the richest use of the
multi-agent design; FSRS delivers the cross-session-state promise with high value per unit of
effort; pace modulation is cheap and the easiest thing to visualize.

**Rejected.** Path re-sequencing (see ADR-005). Adding further signals requires a new ADR.

---

## ADR-008 — Groq primary, free OpenRouter models for specialized nodes
**Date:** 2026-08-06 · **Status:** accepted · **Flagged: revisit at M2**

Groq serves most nodes. Free open-source models via OpenRouter serve specialized nodes.
Routing is per node via `LLM_ROUTE_*` env vars.

**Why.** Cost, speed, and existing familiarity with Groq.

**Known risk, recorded deliberately.** The Curriculum Architect is the most
structured-output-sensitive node in the system and runs on the weakest tier. Free OpenRouter
models also rate-limit and rotate without notice.

**Mitigations.** Strict JSON schema + validation/repair loop (ADR-009); per-topic caching so
the hard call is rare; pinned primary + fallback model; explicit 429 handling; and per-node
routing so promoting **only** the Architect is a one-variable change.

**Revisit trigger.** If DAG validation failure rate exceeds ~20% at M2, promote
`LLM_ROUTE_ARCHITECT` to a stronger model and record the change here.

---

## ADR-009 — Structured output everywhere, validated in code
**Date:** 2026-08-06 · **Status:** accepted

Every agent has a Pydantic input/output contract. No agent returns free-form text into state.
Graph-structural invariants are checked by code, never trusted to the model.

**Why.** This is what makes weak models usable (ADR-008) and the system testable — agent tests
assert on contracts, not prose. The DAG validator (acyclicity, prerequisite resolution, orphan
detection) is the single most important piece of defensive code in the project.

---

## ADR-010 — Sandbox deferred to M4; rubric grading first
**Date:** 2026-08-06 · **Status:** accepted

Ship the full agent loop end-to-end with rubric grading, then add sandboxed execution behind
the existing `Assessor` interface.

**Why.** Incremental delivery. Untrusted code execution is security-sensitive and fiddly; it
would block everything downstream if attempted first. A working end-to-end system earlier is
worth more than the strongest single feature earlier.

**Requirement.** The `Assessor` seam must be designed for this from M1 — the swap should touch
one module, not the graph.

---

## ADR-011 — Degrade, never crash
**Date:** 2026-08-06 · **Status:** accepted

Any node may degrade; the session must not crash. Degradation is recorded in state and surfaced
to the learner, never silent.

**Examples.** MCP unreachable → ungrounded generation with `curriculum_status='degraded'`.
DAG repair exhausted → flat difficulty ordering. Sandbox timeout → "could not evaluate", not a
failed session.

**Why.** Multi-agent systems fail in subtle ways; a demo that dies on a network blip is not
demoable. Silent degradation is worse than loud degradation.

---

## ADR-012 — Two-layer persistence
**Date:** 2026-08-06 · **Status:** accepted

LangGraph checkpoints own conversation/graph state. Application tables own durable learner
state (mastery, FSRS cards, misconceptions, curricula).

**Why.** The dashboard must query learner progress without instantiating a graph, and the data
model must not be coupled to LangGraph internals. Putting mastery only in the checkpoint is the
common mistake.

---

## ADR-013 — Progress Tracker is deterministic, not an LLM agent
**Date:** 2026-08-06 · **Status:** accepted

Mastery updates, FSRS scheduling, and ledger writes are plain Python. An LLM is used only for
the human-readable session summary.

**Why.** This work is arithmetic. An LLM would make it slower, costlier, and non-reproducible.
"Five agents plus a deterministic state reducer" is a stronger engineering claim than six agents
— it shows knowing when *not* to reach for a model.

---

## ADR-014 — Self-authored MCP server over HTTP
**Date:** 2026-08-06 · **Status:** accepted

Author a `curriculum-content` MCP server in this repo, HTTP transport, consumed via
`langchain-mcp-adapters` with the client managed in FastAPI's `lifespan`.

**Why.** Consuming a third-party MCP server inside a backend adds a transport hop where a
function call would do. Authoring one is the part with actual signal — and the server stays
independently runnable, so it can be attached to any MCP client during a demo.

**Why HTTP not stdio.** stdio binds the server lifecycle to one backend process and breaks
under horizontal scaling.

**Security.** `fetch_page` enforces a domain allowlist. Fetching arbitrary model-supplied URLs
is an SSRF vector.

---

## ADR-015 — Langfuse (self-hosted) over LangSmith
**Date:** 2026-08-06 · **Status:** accepted

**Why.** One more container in a compose stack that already exists; demoable without logging
into a third-party SaaS; supports the "ran observability in my own infra" story. Eval datasets
live here too.

**Rejected.** LangSmith — less setup work and zero-config with LangGraph, but a hosted
dependency and a weaker self-sufficiency narrative.

---

## ADR-016 — Kubernetes out of scope
**Date:** 2026-08-06 · **Status:** accepted

Docker Compose locally; a single hosted instance (Fly.io / Railway / Render) for the live demo.

**Why.** K8s for a single-user portfolio app is resume noise that costs roughly a week. A live,
clickable URL is worth more to a reviewer than an unused manifest.

---

## ADR-017 — Multiple concurrent enrollments
**Date:** 2026-08-06 · **Status:** accepted

A learner may have several topics in flight. The FSRS due queue spans all enrollments.

**Why.** Designed in from the start it costs almost nothing (`enrollments` is a table either
way); retrofitted later it touches schema, planner, and dashboard together. Also makes the
dashboard substantially more interesting than a single progress bar.

---

## ADR-018 — FSRS, not SM-2
**Date:** 2026-08-06 · **Status:** accepted

Use the FSRS algorithm via its maintained Python package.

**Why.** It is the current standard and a genuine technical talking point. Naive SM-2 is a
1980s heuristic and reads as a checkbox.

---

## ADR-019 — Product name deferred to the design phase
**Date:** 2026-08-06 · **Status:** accepted

Working slug: `adaptive-learning-orchestrator`. The real name is chosen alongside the visual
identity.

**Why.** Naming and visual identity are one decision. Picking a name first means retrofitting
a palette to an arbitrary word.

---

<!-- Template for new entries:

## ADR-NNN — <title>
**Date:** YYYY-MM-DD · **Status:** accepted

<decision>

**Why.** <rationale>

**Rejected.** <alternatives and why not>
-->
