# Adaptive Learning Path Orchestrator

> **Working title.** The product name is chosen alongside the visual identity in the design
> phase — see ADR-019.

A multi-agent AI tutoring system. Name any technical topic and it fetches real documentation,
builds a validated prerequisite graph of concepts, diagnoses what you already know, then
teaches, assesses, and adapts — remembering everything across sessions.

**🚧 In development.** Milestone 1 of 7 complete — the end-to-end spine runs: a session teaches a
concept, grades an answer, updates mastery, and **survives the backend process being killed
mid-lesson**.

---

## Why this is not a chatbot

Most "AI tutor" projects are one LLM call behind a chat box. This one is a **stateful,
multi-agent system**:

- **Multiple specialised agents plus deterministic components** coordinate through a LangGraph
  state machine — Curriculum Architect, Diagnostician, Planner, Tutor, Assessor, and a non-LLM
  Progress Tracker. Mastery maths and scheduling are plain Python on purpose (ADR-013).
- **Curricula are generated, not hardcoded.** The Architect retrieves real documentation
  through a self-authored MCP server and emits a prerequisite DAG with per-concept citations.
  The graph is then validated in code — cycle detection, prerequisite resolution, orphan
  checks — because a language model is not trusted to produce a valid graph.
- **Sessions suspend and resume.** The graph checkpoints to Postgres and pauses mid-lesson.
  Close the tab, come back in three days, and it picks up at the same node with full context.
- **Adaptation is driven by data, not vibes.** Wrong answers are classified into named
  misconceptions and stored in a deduplicated ledger; review scheduling runs on FSRS;
  difficulty tracks measured performance.

---

## Architecture at a glance

```
START
  └─► route_entry ─┬─► architect ──► diagnose ──► plan     (topic not yet cached)
                   ├─► diagnose ──► plan                    (cached graph, new learner)
                   └─► plan                                 (returning learner)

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
| **Tooling** | Model Context Protocol — self-authored `curriculum-content` server |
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

# Backend
cd backend
uv sync
uv run alembic upgrade head
uv run python -m app --reload                       # :8000, docs at /docs
```

> Use `python -m app`, not `uvicorn` directly. uvicorn selects a `ProactorEventLoop` on Windows,
> which psycopg's async mode cannot use.

Later milestones:

```bash
cd ../mcp-server && python -m src.server            # :8090   (M2)
cd ../frontend && npm install && npm run dev        # :3000   (M5b)
```

Generate a JWT secret (needed from M6):
```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"
```

---

## See the resume behaviour for yourself

The claim this project is built around is that a session survives the backend dying. It is
scripted, so it can be checked rather than believed:

```bash
cd backend && uv run python -m scripts.verify_resume
```

It teaches a concept, stops at the question, **hard-kills the backend process**, starts a new
one, reconnects with only the session id, and asserts it comes back to the same question with the
same context — then answers it and watches mastery move.

---

## Tests

```bash
cd backend
uv run pytest                 # graph transitions, repair loop, API, WebSocket, mastery rules
uv run ruff check .
uv run mypy app
```

Tests need Postgres running; they create and migrate their own `alo_test` database and route
every agent at a stub model provider, so no API key and no network are required.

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
