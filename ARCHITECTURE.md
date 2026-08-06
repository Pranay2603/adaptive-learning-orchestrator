# Architecture

How the multi-agent system is put together: what each agent is responsible for, how the
LangGraph state machine is shaped, where state lives, how MCP plugs in, and how it fails.

---

## 1. System shape

```
                    ┌──────────────────────────────┐
   Next.js  ◄──WS──►│  FastAPI                     │
   dashboard         │   ├── REST  (auth, CRUD)    │
                     │   └── WS    (tutoring)      │
                     └──────────────┬───────────────┘
                                    │
                       ┌────────────▼─────────────┐
                       │  LangGraph state machine │
                       │  5 agents + 1 reducer    │
                       └──┬──────────────────┬────┘
                          │                  │
             ┌────────────▼──────┐   ┌───────▼────────────┐
             │ MCP:              │   │ Postgres+pgvector  │
             │ curriculum-content│   │  ├ checkpoints     │
             │ (own HTTP server) │   │  └ app tables      │
             └───────────────────┘   └────────────────────┘
                          │
                    web search +
                  curated allowlist
```

Langfuse traces every graph run out-of-band.

---

## 2. Agents

Five LLM agents and one deterministic reducer. Each agent has a Pydantic input and output
contract; none returns free-form text into state.

### 2.1 Curriculum Architect

**Responsibility.** Turn a raw topic string into a validated, cited concept DAG.

**Runs.** Once per normalized topic, then cached. Subsequent learners requesting the same
topic reuse the stored graph.

**Flow.** Normalize topic → `list_curated_sources` + `search_docs` via MCP → `fetch_page`
for the top sources → chunk and embed into `concept_sources` → generate DAG with strict
schema → validate → persist.

**Output contract.** A list of concepts, each with `slug`, `title`, `objectives[]`,
`difficulty` (1–5), `prerequisite_slugs[]`, `source_citations[]`; plus graph-level metadata.

**Validation, in code and non-negotiable.** The model is not trusted to produce a valid graph:
- acyclicity (topological sort must succeed)
- every `prerequisite_slug` resolves to a declared concept
- no orphans other than designated entry concepts
- at least one entry concept (in-degree zero)
- concept count within sane bounds (reject 3-node and 400-node graphs)

On violation: a repair prompt naming the **specific** violation, max
`LLM_MAX_REPAIR_RETRIES` attempts, then fall back to a flat difficulty-ordered sequence
with `curriculum.status = 'degraded'`.

This is the highest-risk node in the system — it runs on the weakest model tier and produces
the structure everything else depends on. The validator is the safety net; treat it as such.

### 2.2 Diagnostician

**Responsibility.** Establish a mastery baseline before teaching starts.

**Runs.** On enrollment, and on explicit learner request.

**Behaviour.** Adaptive probing rather than a fixed quiz: start at mid-difficulty entry
concepts, move up on success and down on failure, stop on a confidence threshold or a
question budget. Concepts never probed are inferred from DAG position — mastery of a concept
implies partial credit for its prerequisites.

**Output.** `mastery[concept_id] -> float 0..1`, plus any misconceptions already visible.

### 2.3 Planner

**Responsibility.** Decide what happens next. Merges three queues into one session plan:

1. **DAG frontier** — concepts whose prerequisites are met and whose mastery is below threshold
2. **FSRS due queue** — cards due for review today, across *all* enrollments
3. **Open misconceptions** — unresolved entries needing targeted remediation

Ordering favours remediation first (misconceptions compound), then due reviews, then new
material. The Planner **selects from** the DAG; it does not modify it.

**Output.** An ordered list of `PlanItem`s (`concept_id`, `mode`, `target_difficulty`).

### 2.4 Tutor

**Responsibility.** Teach one concept in one mode (`teach` | `remediate` | `review`).

Retrieves relevant `concept_sources` chunks via pgvector, then explains, gives worked
examples, and poses comprehension checks. In `remediate` mode it receives the specific
misconception and must address it directly rather than re-explaining generically.

Output streams to the client over WebSocket token by token. The graph then hits an
`interrupt` and waits for the learner.

### 2.5 Assessor

**Responsibility.** Generate assessment items, grade attempts, and classify failures.

**Grading strategy (M1–M3).** LLM rubric grading against per-concept rubrics with structured
output. **From M4**, code-bearing items route to a sandboxed executor and are graded on real
test results; conceptual items keep the rubric path. Both live behind one `Assessor` interface,
so the swap touches one module.

**Misconception classification** is the highest-value output here: a wrong answer is not just
"incorrect", it is matched to a named misconception, embedded, and deduplicated against the
existing ledger by cosine similarity so the same error from different learners collapses to
one canonical entry.

### 2.6 Progress Tracker — deterministic

**Not an LLM agent.** Plain Python. Given an `AssessmentResult`, it:
- updates `mastery` with a bounded update rule
- runs FSRS to schedule the next review
- opens, updates, or closes misconception ledger entries
- adjusts `difficulty_level` (raise on streak, lower on repeated failure)

Keeping this deterministic makes progress reproducible and testable without mocking a model.
A small LLM call is used **only** to write the human-readable end-of-session summary.

---

## 3. State machine

```
START
  │
  └─► route_entry ─┬─► architect ──► diagnose ──► plan     (topic not yet cached)
                   ├─► diagnose ──► plan                    (cached graph, new learner)
                   └─► plan                                 (returning learner)

  plan ─► teach ─► ⟨interrupt: await learner⟩ ─► assess ─► track ─► route_next
                                                                        │
   ┌────────────────────────────────────────────────────────────────────┤
   ├─► teach   remediation needed — same concept, lower difficulty
   ├─► plan    concept complete — advance
   └─► END     turn budget exhausted, or due queue cleared

  any node ──(exception)──► recover ─┬─► retry    (bounded)
                                     ├─► degrade  (skip, mark state)
                                     └─► halt     (surface to learner, checkpoint)
```

### The interrupt is the point

`teach` ends with a LangGraph `interrupt()`. The graph suspends, the checkpoint is written to
Postgres, and the WebSocket can disconnect. When the learner returns — minutes or days later —
the thread resumes at exactly that node with full context. This is the mechanism behind the
"stateful, not stateless" claim and is the single most important thing to demo.

### Guardrails

- `GRAPH_RECURSION_LIMIT` caps total node executions per invocation.
- `SESSION_TURN_BUDGET` caps teach/assess cycles per session.
- `route_next` cannot send the learner back to `teach` for the same concept more than N times;
  after that it escalates (marks the concept blocked, moves on, flags for review).

---

## 4. Graph state

```python
class TutorState(TypedDict):
    # identity
    learner_id: UUID
    session_id: UUID
    enrollment_id: UUID

    # curriculum
    topic: str
    curriculum_id: UUID | None
    curriculum_status: Literal["grounded", "degraded", "pending"]

    # position
    plan: list[PlanItem]
    current_concept_id: UUID | None
    mode: Literal["teach", "remediate", "review"]
    difficulty_level: int

    # learner model (working copy; source of truth is in app tables)
    mastery: dict[str, float]
    open_misconceptions: list[Misconception]

    # turn
    last_tutor_output: str | None
    last_learner_input: str | None
    last_assessment: AssessmentResult | None

    # control
    turn_count: int
    remediation_count: dict[str, int]
    errors: list[NodeError]
```

`mastery` and `open_misconceptions` are **working copies** loaded at session start. The
Progress Tracker writes through to the application tables; the checkpoint is not the
system of record for them.

---

## 5. Persistence — two layers on purpose

| | LangGraph checkpointer | Application tables |
|---|---|---|
| Owns | Conversation history, current node, interrupt payloads, `TutorState` snapshots | Mastery, FSRS cards, misconceptions, curricula, attempts |
| Lifetime | Per thread; prunable | Permanent |
| Queried by | The graph, on resume | The dashboard, analytics, the Planner |
| Schema owner | LangGraph (do not hand-edit) | Alembic migrations |

Collapsing these into one layer is the mistake to avoid: it makes the dashboard impossible to
build without instantiating a graph, and couples the data model to LangGraph internals.

### Application schema

| Table | Purpose |
|---|---|
| `learners` | Account, auth, preferences |
| `topics` | Normalized topic strings, dedup key for curriculum caching |
| `curricula` | One per topic; `status` = grounded / degraded, generation metadata |
| `concepts` | DAG nodes: slug, title, objectives, difficulty |
| `concept_edges` | DAG edges: `(prerequisite_id, concept_id)` |
| `concept_sources` | Fetched chunks + citations + `vector` embedding |
| `enrollments` | Learner ↔ curriculum; **many concurrent per learner** |
| `mastery` | `(enrollment_id, concept_id) -> score`, updated_at |
| `review_cards` | FSRS state: stability, difficulty, due_at, reps, lapses |
| `misconceptions` | Canonical named misconceptions + `vector` for dedup |
| `learner_misconceptions` | Ledger: open/closed, occurrences, first_seen |
| `assessment_items` | Generated items, cached per concept+difficulty |
| `attempts` | Every answer, grade, and classification — the analytics substrate |
| `sessions` | Session boundaries, thread_id, summary |

### Why pgvector, specifically

Two real uses, neither decorative:
1. **Tutor retrieval** — semantic search over `concept_sources` chunks.
2. **Misconception dedup** — embed each new misconception and match against canonical entries
   above a similarity threshold, so the ledger stays interpretable instead of accumulating
   thousands of near-identical rows.

---

## 6. MCP integration

**Server:** `curriculum-content`, authored in this repo under `mcp-server/`, HTTP transport,
runs as its own process.

**Tools exposed**

| Tool | Purpose |
|---|---|
| `list_curated_sources(topic)` | Known-good documentation roots for a topic family |
| `search_docs(topic, query)` | Web search scoped to the domain allowlist |
| `fetch_page(url)` | Retrieve and clean a page to text; allowlist-enforced |

**Consumed by** the backend via `langchain-mcp-adapters`, with the client session created in
FastAPI's `lifespan` and shared across requests — not per-request, which would be a connection
storm.

**Why HTTP, not stdio:** stdio ties the server's lifecycle to a single backend process and does
not survive horizontal scaling. HTTP keeps the server independently runnable — which also means
it can be attached to any other MCP client (Claude Desktop, Claude Code) for demonstration.

**Security:** `fetch_page` enforces `MCP_ALLOWED_DOMAINS`. Unrestricted fetching of
model-supplied URLs is an SSRF vector; the allowlist is not optional.

---

## 7. Failure modes and handling

Multi-agent systems fail quietly. Each of these is designed for, not discovered.

| Failure | Detection | Response |
|---|---|---|
| Malformed structured output | Pydantic validation | One repair retry with the validation error inlined → fallback model → `recover` |
| Invalid DAG | Code validator (§2.1) | Targeted repair prompt → 2 retries → flat ordering, `status='degraded'` |
| MCP unreachable / timeout | Client exception | Generate ungrounded, mark `curriculum_status='degraded'`, surface a banner to the learner |
| Fetch blocked by allowlist | Client-side check | Skip source, continue with remainder; fail only if zero sources retrieved |
| Free-tier 429 / rotation | HTTP status | Backoff → fallback model → degrade node → surface |
| Agent ping-pong | `remediation_count` per concept | Escalate: mark concept blocked, advance, flag for review |
| Runaway graph | `recursion_limit`, `turn_count` | Hard stop, checkpoint, return partial session |
| Corrupt/incompatible state | Schema validation on resume | Refuse resume, start a fresh thread, preserve the old one for debugging |
| Sandbox timeout *(M4)* | Executor timeout | Grade "could not evaluate" — never fails the session |
| WebSocket drop mid-lesson | Connection close | Nothing special — the checkpoint already holds the state; reconnect resumes |

**Principle:** a node may degrade, but the session must not crash. The learner should always
end a session with *something*, and the state must always be resumable.

---

## 8. Observability

Langfuse (self-hosted, in the compose stack) traces every graph invocation: one trace per
session, one span per node, with model, latency, token counts, and the structured I/O contract
attached. Repair retries and degradations are tagged so they can be counted — that count is
both a debugging tool and a resume number.

Eval datasets live in Langfuse: fixed inputs for DAG generation and misconception
classification, so prompt or model changes can be scored rather than eyeballed.
