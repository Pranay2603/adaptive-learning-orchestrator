# Adaptive Learning Path Orchestrator

> **Working title.** The product name is chosen alongside the visual identity in the design
> phase — see ADR-019.

A multi-agent AI tutoring system. Name any technical topic and it fetches real documentation,
builds a validated prerequisite graph of concepts, diagnoses what you already know, then
teaches, assesses, and adapts — remembering everything across sessions.

**🚧 In development.** Milestone 2 of 7 complete. Name any technical topic and the system
retrieves real documentation through a self-authored MCP server, generates a prerequisite DAG
that is validated in code, probes what you already know, and teaches you from it — and the
session **survives the backend process being killed mid-lesson**.

---

## Why this is not a chatbot

Most "AI tutor" projects are one LLM call behind a chat box. This one is a **stateful,
multi-agent system**:

- **Multiple specialised agents plus deterministic components** coordinate through a LangGraph
  state machine — Curriculum Architect, Diagnostician, Planner, Tutor, Assessor, and a non-LLM
  Progress Tracker. Mastery maths, prerequisite traversal and DAG validation are plain Python
  on purpose (ADR-013, ADR-027): knowing when *not* to reach for a model is the point.
- **The diagnostic uses the graph.** Rather than quizzing every concept, it probes adaptively —
  forward on a correct answer, back on a wrong one — and infers the rest from prerequisite
  position. Three probes establish a baseline across six concepts.
- **Curricula are generated, not hardcoded.** The Architect retrieves real documentation
  through a self-authored MCP server and emits a prerequisite DAG with per-concept citations.
  The graph is then validated in code — topological sort for acyclicity, prerequisite
  resolution, orphan and disconnected-component detection — because a language model is not
  trusted to produce a valid graph. When it fails, the repair prompt names the *actual cycle*,
  not "that was invalid"; when repair is exhausted, it degrades to a flat ordering and says so.
  Fetching is allowlisted, because URLs that came from a model are attacker-influenced input.
- **Sessions suspend and resume.** The graph checkpoints to Postgres and pauses mid-lesson.
  Close the tab, come back in three days, and it picks up at the same node with full context.
- **Adaptation is driven by data, not vibes.** Wrong answers are classified into named
  misconceptions and stored in a deduplicated ledger; review scheduling runs on FSRS;
  difficulty tracks measured performance.

---

## Architecture at a glance

```
START
  └─► entry ─┬─► architect ──► diagnose ──► plan     (topic not yet cached)
             ├─► diagnose ──► plan                    (cached graph, new learner)
             └─► plan                                 (returning learner)

  diagnose ─┬─► ⟨interrupt: probe⟩ ─► score_probe ─► diagnose   (adaptive probing)
            └─► plan                                            (baseline established)

  plan ─► teach ─► ⟨interrupt: await learner⟩ ─► assess ─► track ─► route_next
                                                                        │
   ┌────────────────────────────────────────────────────────────────────┤
   ├─► teach   remediation needed
   ├─► plan    concept complete
   └─► END     budget exhausted
```

Full detail — agent contracts, state shape, persistence layers, failure-mode table — in
[`ARCHITECTURE.md`](./ARCHITECTURE.md). Every design decision and its rejected alternatives
are logged in [`DECISIONS.md`](./DECISIONS.md).

---

## Stack

| | |
|---|---|
| **Orchestration** | LangGraph + `langgraph-checkpoint-postgres` |
| **Backend** | FastAPI, Pydantic v2, SQLAlchemy, Alembic |
| **Database** | PostgreSQL + pgvector |
| **Tooling** | Model Context Protocol — self-authored `curriculum-content` server, allowlisted |
| **Frontend** | Next.js, TypeScript (strict) |
| **Real-time** | WebSockets |
| **Observability** | Langfuse (self-hosted) |
| **Scheduling** | FSRS |
| **Auth** | JWT |
| **Deployment** | Docker Compose → hosted instance |

---

## Screenshots

<!-- M5: replace with real captures -->

| Curriculum graph | Learner dashboard | Tutoring session |
|---|---|---|
| _pending — M5_ | _pending — M5_ | _pending — M5_ |

---

## Getting started

**Prerequisites:** Docker, [uv](https://docs.astral.sh/uv/), Node 20+ *(frontend, from M5b)*.
uv installs Python 3.12 itself — no system Python needed.

```bash
git clone <repo-url>
cd adaptive-learning-orchestrator

cp .env.example .env
# Runs as-is locally. Add GROQ_API_KEY to use real models instead of the stub.

# Infrastructure: Postgres + pgvector, and Langfuse on :3001
docker compose -f infra/docker-compose.yml up -d

# The MCP server — its own project, its own process
cd mcp-server
uv sync
uv run python -m src.server                         # :8090

# Backend
cd ../backend
uv sync
uv run alembic upgrade head
uv run python -m app --reload                       # :8000, docs at /docs
```

> Use `python -m app`, not `uvicorn` directly. uvicorn selects a `ProactorEventLoop` on Windows,
> which psycopg's async mode cannot use.

Later milestones:

```bash
cd ../frontend && npm install && npm run dev        # :3000   (M5b)
```

Generate a JWT secret (needed from M6):
```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"
```

---

## See it for yourself

Both claims are scripted, so they can be checked rather than believed.

**A session survives the backend dying:**

```bash
cd backend && uv run python -m scripts.verify_resume
```

It teaches a concept, stops at the question, **hard-kills the backend process**, starts a new
one, reconnects with only the session id, and asserts it comes back to the same question with the
same context — then answers it and watches mastery move.

**Any topic becomes a cited, validated curriculum:**

```bash
cd mcp-server && uv run python -m src.server                    # terminal 1
cd backend && uv run python -m scripts.verify_curriculum "Rust ownership"   # terminal 2
```

It names a topic the system has never seen, retrieves live documentation through the MCP
server, generates and validates the DAG, probes the learner, teaches a concept, and asserts
that the stored source chunks cite real URLs. With the MCP server *down* it asserts the
degraded path instead — ungrounded generation, marked and surfaced, never a crash.

Both run offline on a stub model provider when no API key is set: every mechanism is real, only
the model's judgement is scripted.

---

## Tests

```bash
cd backend
uv run pytest                 # graph, DAG validator, repair loops, retrieval, API, WebSocket
uv run ruff check . && uv run mypy app

cd ../mcp-server
uv run pytest                 # allowlist and SSRF guards, extraction, the three tools
uv run ruff check . && uv run mypy src
```

Backend tests need Postgres running; they create and migrate their own `alo_test` database and
route every agent at a stub model provider, so no API key and no network are required. The MCP
server's tests need neither.

`mcp-server/tests/test_allowlist.py` is worth a look on its own — it is written as a list of
SSRF bypasses (suffix confusion, IPv4-mapped loopback, redirect-to-metadata-service) with one
test per attack.

---

## Project docs

| File | Contents |
|---|---|
| [`CLAUDE.md`](./CLAUDE.md) | Orientation: stack, conventions, structure, standing decisions |
| [`ARCHITECTURE.md`](./ARCHITECTURE.md) | Agents, state machine, persistence, MCP, failure modes |
| [`DECISIONS.md`](./DECISIONS.md) | ADR log with rationale and rejected alternatives |
| [`PROGRESS.md`](./PROGRESS.md) | Milestone plan and session-by-session log |
| [`STAGE_PROMPTS.md`](./STAGE_PROMPTS.md) | Self-contained prompt for each build stage |

---

## License

TBD
