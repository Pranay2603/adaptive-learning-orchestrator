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

## ADR-020 — uv and pyproject.toml for Python dependencies
**Date:** 2026-08-06 · **Status:** accepted

`backend/pyproject.toml` plus a committed `uv.lock`. No `requirements.txt`.

**Why.** A real lockfile, so the environment is reproducible rather than approximately
reproducible. One file holds dependencies, ruff, mypy and pytest configuration instead of five.
uv also provisions interpreters itself, which is what made ADR-021 a one-line change rather than
a manual install. Resolution is fast enough that CI in M7 costs seconds.

**Cost.** One more tool a reader must have. Mitigated by `uv` being a single binary.

**Rejected.** `requirements.txt` + pip — maximum familiarity, but no lockfile without adding
pip-tools anyway, config scattered across `setup.cfg`/`ruff.toml`/`pytest.ini`, and the 3.12
fallback would have meant installing a second interpreter by hand.

---

## ADR-021 — Pin to Python 3.12, not 3.14
**Date:** 2026-08-06 · **Status:** accepted

`requires-python = ">=3.12,<3.13"`, with `backend/.python-version` pinning 3.12. uv provisions
it; the system 3.14 is left alone.

**Why.** The full tree was tested on 3.14 first, and it did resolve, install and import. But
Langfuse 2.x emits `SyntaxWarning: 'return' in a 'finally' block` on import there — a warning
3.14 newly introduced — which is direct evidence the pinned observability client is not tested
against it. `CLAUDE.md` already nominated 3.12 as the known-good fallback, and this stage's exit
criterion is about durable persistence: interpreter novelty is a confounder worth spending
nothing on. The cost of taking 3.12 is zero because uv installs it automatically.

**Revisit.** When Langfuse v3 is adopted (ADR-023), re-test 3.13/3.14 at the same time.

**Rejected.** 3.14 (works today, but the whole dependency tree is validated elsewhere).
3.13 (would also work, but inventing a third option when the docs already blessed 3.12 is churn).

---

## ADR-022 — A `stub` LLM provider as a first-class routing target
**Date:** 2026-08-06 · **Status:** accepted

Alongside `groq` and `openrouter`, a third provider `stub` returns scripted responses and never
opens a socket. It is selected the same way as any other — `LLM_ROUTE_TUTOR=stub:tutor`.

**Why.** Tests then exercise the *real* router, the *real* repair loop and the *real* graph, with
only the network replaced. That is a materially stronger test than patching an agent's internals,
because a wiring mistake still fails the test. It also makes the whole system runnable offline,
which the M1 resume demonstration and the M5b frontend work both need.

**Cost.** A production enum accepts a test-only value. Accepted because the alternative —
monkeypatching provider internals per test — couples every test to the shape of the code it is
testing.

**Rejected.** `unittest.mock` on the provider (couples tests to internals). A separate fake
router injected everywhere (duplicates routing logic, so routing bugs go untested). Recorded
HTTP cassettes (brittle, and a rotated free model id silently invalidates the whole set).

---

## ADR-023 — Langfuse v2, single container
**Date:** 2026-08-06 · **Status:** accepted · **Flagged: revisit at M7**

Self-hosted Langfuse pinned to the `2` image line (currently 2.95.11), one container plus its own
database inside the existing Postgres. The Python SDK is pinned `>=2.57,<3` to match.

**Why.** Langfuse v3 self-hosting additionally requires ClickHouse, Redis and MinIO — six
services locally where v2 needs one, and ClickHouse alone would dominate the single hosted
instance ADR-016 deliberately kept small. ADR-015 already described this as "one more container
in a compose stack that already exists"; v3 is not that.

**Cost, and it is real.** The v2 line is legacy. Its Python SDK also could not be used with the
LangChain callback handler without additionally pinning `langchain<1` — which is what pushed
ADR-024.

**Mitigation.** All tracing goes through `app/llm/tracing.py`, which is ~200 lines and the only
module that imports Langfuse. Moving to v3 means rewriting that file and the compose service.

**Revisit trigger.** At M7, if the chosen host makes the v3 stack affordable, or if v2 stops
receiving security fixes.

**Rejected.** Langfuse v3 self-hosted (current, but six containers locally and unaffordable in
M7). Langfuse Cloud (trivial, but loses the "ran observability in my own infra" story that
ADR-015 exists for). LangSmith (already rejected in ADR-015).

---

## ADR-024 — Talk to models with the OpenAI SDK directly, not LangChain chat models
**Date:** 2026-08-06 · **Status:** accepted

`app/llm/` uses `openai.AsyncOpenAI` against both providers, switching `base_url` and `api_key`.
No `langchain-openai`, no `ChatOpenAI`, no `with_structured_output`.

**Why.** Groq and OpenRouter both speak the OpenAI chat-completions format, so one client covers
both and the provider abstraction is ours rather than inherited. More importantly, the
structured-output repair loop (ADR-009) is the seam this project is *about* — schema, validate,
name the specific violation, re-ask, then promote to a fallback model. Delegating that to
`with_structured_output` would hide the one piece of machinery that makes a weak free-tier model
usable. Fewer dependencies in the hot path also means fewer version pins, which mattered given
ADR-023.

**Not a contradiction of ADR-014.** That ADR mandates `langchain-mcp-adapters` for *consuming the
MCP server*, which is a separate concern arriving in Stage 2. `langchain-core` is already present
transitively via LangGraph.

**Rejected.** `ChatOpenAI` for both providers (one adapter, but drags LangChain versioning into
every model call and obscures the repair loop). `langchain-groq` + `langchain-openai` (two
adapters for one wire format).

---

## ADR-025 — Typed event envelopes on the WebSocket
**Date:** 2026-08-06 · **Status:** accepted

Every WebSocket frame in both directions is a JSON object with a `type` discriminator, defined as
a Pydantic discriminated union in `app/schemas/events.py`.

**Why.** The tutoring channel is bidirectional and carries far more than tokens: interrupt
prompts, grades, mastery deltas, degradation banners (ADR-011), session lifecycle. Raw token
strings cannot express any of that without a parallel REST poll — which would undercut the resume
UX that is the product's differentiator. The union also generates cleanly into a TypeScript
discriminated union in M5b, so the protocol has one definition rather than two that drift.

**Rejected.** Raw token strings (simplest streaming path, but the client cannot distinguish a
token from a question from an error). Server-Sent Events (unidirectional; answers would need a
separate channel).

---

## ADR-026 — The interrupt gets its own node
**Date:** 2026-08-06 · **Status:** accepted

`teach` streams the lesson and generates the question; a separate, side-effect-free
`await_learner` node calls `interrupt()`.

**Why.** LangGraph re-executes a node from its first line when a thread resumes. An `interrupt()`
at the end of `teach` would therefore re-run lesson generation and item generation on every
resume — two model calls per reconnect, and a second copy of the lesson streamed at the learner.
Isolating the interrupt makes resuming free and idempotent, which matters because resuming is the
thing this project is built to demonstrate.

**Consequence.** Item generation lives in `teach` rather than `assess`, because the question must
exist before the graph suspends.

**Rejected.** `interrupt()` at the end of `teach` (fewer nodes, but pays for the whole turn again
on every reconnect). Splitting item generation into a fourth node (one more checkpoint write per
turn for no behavioural gain).

---

## ADR-027 — The M1 Planner is deterministic
**Date:** 2026-08-06 · **Status:** accepted · **Flagged: revisit at Stage 3**

`app/agents/planner.py` computes the DAG frontier in Python — prerequisite satisfaction and
mastery thresholds — with no model call.

**Why.** Selecting from a prerequisite graph by "prerequisites met, mastery below threshold" is a
traversal. An LLM would make it slower, costlier and non-reproducible for no gain, which is the
same reasoning ADR-013 applies to the Progress Tracker.

**Tension to resolve, recorded honestly.** `ARCHITECTURE.md` section 2 describes "five LLM agents
and one deterministic reducer", and lists the Planner among the five. As built it is a second
deterministic component. This does not affect M1, but it affects how the system is described:
"five agents" would be overstating it if the Planner stays as it is.

**Revisit at Stage 3**, when the Planner merges three queues rather than one. Either the merge
ordering justifies a model, or the Planner is reclassified and `ARCHITECTURE.md` and
`RESUME_CLAIMS.md` are corrected to "four LLM agents plus two deterministic components".
Do not claim five until that is settled.

---

<!-- Template for new entries:

## ADR-NNN — <title>
**Date:** YYYY-MM-DD · **Status:** accepted

<decision>

**Why.** <rationale>

**Rejected.** <alternatives and why not>
-->
