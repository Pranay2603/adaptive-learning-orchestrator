# Adaptive Learning Path Orchestrator

> **Working title.** The product name is chosen alongside the visual identity in the design
> phase — see ADR-019.

A multi-agent AI tutoring system. Name any technical topic and it fetches real documentation,
builds a validated prerequisite graph of concepts, diagnoses what you already know, then
teaches, assesses, and adapts — remembering everything across sessions.

**🚧 In development.** Milestone 0 of 7 complete (foundation and documentation).

---

## Why this is not a chatbot

Most "AI tutor" projects are one LLM call behind a chat box. This one is a **stateful,
multi-agent system**:

- **Five agents plus a deterministic state reducer** coordinate through a LangGraph state
  machine — Curriculum Architect, Diagnostician, Planner, Tutor, Assessor, and a non-LLM
  Progress Tracker.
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

> Setup is finalized in M1. This is the target contract.

**Prerequisites:** Docker, Python 3.12+, Node 20+

```bash
git clone <repo-url>
cd adaptive-learning-orchestrator

cp .env.example .env
# Fill in: GROQ_API_KEY, OPENROUTER_API_KEY, JWT_SECRET_KEY, SEARCH_API_KEY

# Infrastructure (Postgres + pgvector, Langfuse)
docker compose -f infra/docker-compose.yml up -d

# Backend
cd backend
python -m venv .venv && .venv\Scripts\activate     # Windows
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload                       # :8000

# MCP server
cd ../mcp-server && python -m src.server            # :8090

# Frontend
cd ../frontend && npm install && npm run dev        # :3000
```

Generate a JWT secret:
```bash
python -c "import secrets; print(secrets.token_urlsafe(64))"
```

---

## Tests

```bash
cd backend && pytest                 # unit, API, and graph-transition tests
cd frontend && npm run typecheck && npm test
```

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
