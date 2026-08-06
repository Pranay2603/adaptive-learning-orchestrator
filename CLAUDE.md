# CLAUDE.md

Orientation file for any session working on this repo. Read this first.

> **Product name is not yet chosen.** Working slug: `adaptive-learning-orchestrator`.
> The name is deliberately deferred to the design phase so the name and visual
> identity are chosen together. Do not invent a name; use the slug until it is set.

---

## What this is

A multi-agent AI tutoring system. A learner names any technical topic; the system
fetches real source material, builds a validated prerequisite graph of concepts,
diagnoses what the learner already knows, teaches and assesses concept by concept,
and adapts using performance data — persisting all of it across sessions.

The core claim is **stateful, multi-agent adaptation**, not "chatbot with a database".
Five agents plus a deterministic state reducer coordinate through a LangGraph state
machine checkpointed to Postgres, so a session can suspend mid-lesson and resume days
later at exactly the same node.

**This is a portfolio project built to production standards.** Tests, typing, error
handling, auth, and observability are in scope from the start, not bolted on at the end.

---

## Tech stack

| Layer | Choice | Notes |
|---|---|---|
| Orchestration | LangGraph | State machine; `langgraph-checkpoint-postgres` for durable threads |
| Backend | FastAPI (Python) | Type hints throughout, Pydantic v2 schemas |
| Database | PostgreSQL + pgvector | Durable learner state, source embeddings, misconception clustering |
| Migrations | Alembic | Every schema change gets a migration; no manual DDL |
| Tool integration | MCP (self-authored server) | `curriculum-content` server over HTTP, consumed via the official `mcp` SDK (ADR-028) |
| Frontend | Next.js + TypeScript (strict) | App Router; learner dashboard and tutoring surface |
| Real-time | WebSockets | Live tutoring channel; bidirectional by design |
| Observability | Langfuse (self-hosted) | Runs as a container in the local compose stack |
| Spaced repetition | FSRS | Real algorithm, not naive SM-2 |
| Auth | JWT | Implemented cleanly from scratch here |
| Deployment | Docker Compose → single hosted instance | **Kubernetes is explicitly out of scope** |

### LLM providers

- **Groq** is the primary provider for most nodes.
- **Free open-source models via OpenRouter** handle specialized nodes.
- Routing is **per node**, configured via `LLM_ROUTE_*` env vars. Changing which model
  an agent uses must never require a code change.

> **Known risk:** the Curriculum Architect is the most structured-output-sensitive
> node in the system and runs on the weakest tier. Mitigations are strict JSON schema
> + a validation/repair retry loop + per-topic graph caching. If DAG quality proves
> insufficient, promote **only that node** via `LLM_ROUTE_ARCHITECT`.

---

## Folder structure

```
backend/
  app/
    agents/        one module per agent: architect, diagnostician, planner, tutor, assessor
    api/routes/    FastAPI routers (REST + WebSocket)
    core/          config, security, logging, exceptions
    db/models/     SQLAlchemy models
    graph/         LangGraph state definition, nodes, edges, checkpointer wiring
    llm/           provider abstraction + per-node routing + structured-output helpers
    mcp/           MCP client wiring and lifespan management
    schemas/       Pydantic request/response and agent I/O contracts
    services/      business logic: mastery, the DAG validator, retrieval, FSRS (M3)
  alembic/         migrations
  scripts/         operator CLIs: verify_resume, verify_curriculum, measure_dag_quality
  tests/           mirrors app/ layout
mcp-server/        the curriculum-content MCP server — its own uv project and lockfile,
                   imports nothing from backend/, runs as its own process
frontend/          Next.js app
infra/             docker-compose, Dockerfiles, init SQL
docs/adr/          long-form ADRs (short ones live in DECISIONS.md)
```

---

## Coding conventions

**Python**
- Type hints on every function signature. `mypy` in strict-ish mode; no bare `Any` in agent I/O.
- Pydantic v2 models for **all** agent inputs and outputs. Agents never return free-form dicts.
- `ruff` for lint + format. Line length 100.
- Async by default in FastAPI and graph nodes. No blocking I/O inside a node.
- Custom exceptions in `core/exceptions.py`; never raise bare `Exception`.
- No secrets in code. Everything through `core/config.py` (pydantic-settings).

**TypeScript**
- `strict: true`, plus `noUncheckedIndexedAccess`. No `any` — use `unknown` and narrow.
- Types for API payloads are generated from the backend's OpenAPI schema, not hand-written.

**Testing**
- Unit tests for agent logic (mock the LLM; assert on the structured contract, not prose).
- API tests for every endpoint including auth failure paths.
- Graph tests: assert node transitions and state reduction, with a stub LLM.
- A test that asserts DAG validation rejects cycles is mandatory — it guards the riskiest component.

**Git**
- Small, logical commits with clear messages.
- Work on `feat/*` or `fix/*` branches, merge to `main`. Even solo.
- `main` should always be runnable.

---

## Running locally

Working as of M2. Lines marked *(M5b+)* are not built yet.

```bash
cp .env.example .env          # works as-is locally; add GROQ_API_KEY for real models

docker compose -f infra/docker-compose.yml up -d    # postgres+pgvector, langfuse :3001

cd mcp-server && uv sync && uv run python -m src.server   # :8090, its own project

cd ../backend
uv sync                                              # creates .venv, installs from uv.lock
uv run alembic upgrade head
uv run python -m app --reload                        # http://localhost:8000

cd ../frontend && npm run dev                        # :3000   (M5b+)
```

**`mcp-server/` is a separate uv project** with its own `pyproject.toml`, lockfile and venv,
and it imports nothing from `backend/`. Run `uv sync` in both.

**Quality gate** — both projects, all three checks, before a commit:

```bash
cd backend
uv run pytest                  # needs Postgres up; creates and migrates alo_test
uv run ruff check . && uv run ruff format --check .
uv run mypy app

cd ../mcp-server
uv run pytest                  # no database needed
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```

**Prove it works** — both exit criteria, re-runnable any time:

```bash
cd backend
uv run python -m scripts.verify_resume       # M1: kill mid-lesson, resume the same question
uv run python -m scripts.verify_curriculum "Rust ownership"   # M2: topic -> cited DAG -> taught
```

`verify_curriculum` asserts grounding only when the MCP server is actually up; with it down it
asserts the degraded path instead. Both run offline on the `stub` provider when no API key is
set — every mechanism is real, only the model's judgement is scripted.

**The ADR-008 decision gate** (needs a real provider key):

```bash
cd backend && uv run python -m scripts.measure_dag_quality --json ../docs/m2-dag-gate.json
```

### Things that will bite you

- **`python -m app`, not `uvicorn app.main:app`.** uvicorn picks its event loop with an explicit
  `loop_factory` that returns `ProactorEventLoop` on Windows and ignores the process policy —
  and psycopg's async mode cannot run on that loop. It surfaces as a 30-second pool timeout that
  points nowhere near the cause. `app/core/runtime.py` and `app/__main__.py` handle it; any new
  entry point that opens a database connection must call `configure_event_loop_policy()` first.
- **Python is pinned to 3.12** (ADR-021), provisioned by uv. The system 3.14 is not used. 3.14
  was tested and does work, but Langfuse 2.x is not clean on it.
- **`uv.lock` is committed.** Use `uv sync`, not `uv pip install`. There are two of them.
- Run the backend commands from `backend/`. Alembic reads `DATABASE_URL` through
  `app.core.config`, so `alembic.ini` holds no credentials.
- **`pythonpath = ["."]` in both `pyproject.toml`s is load-bearing.** Neither project is
  installed into its venv (`package = false`), and pytest only puts the *test file's* directory
  on `sys.path` — so without it `import app` fails in a clean checkout even though it works
  under `python -c`.
- **Anything holding an `mcp.Client` open must enter and exit it in the same task.** It wraps
  anyio cancel scopes. `app/mcp/client.py` gives the session a dedicated owner task for exactly
  this reason; a pytest async-generator fixture does *not* guarantee it and will raise
  "attempted to exit cancel scope in a different task".
- **`EMBEDDING_DIM` must match the `concept_sources` vector column (768).** Config refuses to
  start on a mismatch, because otherwise it surfaces as every INSERT failing.
- Restart `mcp-server` after editing it — nothing reloads it, and a stale process silently
  serves the old code while the backend looks broken.

**Toolchain verified on this machine:** git 2.51, Python 3.12.12 (via uv) / 3.14 system,
Node 24.15, npm 11.12, Docker 29.5, uv 0.9.7.

---

## Decisions a new session must know immediately

1. **Open domain.** The learner names the topic; there is no fixed subject. Curricula are
   generated per topic and cached.
2. **Grounded generation.** The Architect fetches real sources via MCP *before* generating
   the DAG. Ungrounded generation is a degraded fallback, and must be marked as such in state.
   Embeddings currently default to a *lexical* hashing provider (ADR-029) — real enough for
   chunk retrieval, **not** enough for M3's misconception dedup.
3. **The concept DAG is immutable after generation.** Path re-sequencing was explicitly
   descoped. The Planner selects from a fixed graph; it does not restructure it.
4. **Three adaptation signals only:** misconception diagnosis, FSRS spaced repetition, and
   pace/difficulty modulation. Do not add more without a new ADR.
5. **Progress Tracker is a deterministic node, not an LLM agent.** Mastery math and FSRS
   scheduling are arithmetic. Keep them reproducible.
6. **State lives in two places on purpose.** LangGraph checkpoints own conversation/graph
   state; application tables own durable learner state. Never put mastery only in the checkpoint.
7. **Assessment starts as LLM rubric grading.** Sandboxed code execution arrives in M4
   behind the same `Assessor` interface. Design that seam now.
8. **Multiple concurrent enrollments** are supported. A learner can have several topics
   in flight; the FSRS due queue spans all of them.
9. **No Kubernetes.** A live deployed URL beats an unused manifest.

---

## Working agreements

- **Never run git commands.** The user runs all of them. At the end of a unit of work, print
  the exact `git add` / `git commit` sequence with the full message inline and let the user
  run it. This includes read-only commands (`status`, `diff`, `log`) and `gh` — if repo state
  matters, ask rather than inspect.
- **No AI attribution in commit messages.** No `Co-Authored-By: Claude`, no `Claude-Session:`
  trailer, no mention of the tool in the body. This repo's history is the user's alone.
- **One milestone per chat.** Each stage is executed in a fresh session using the prompt in
  `STAGE_PROMPTS.md`. Assume no memory of prior conversations — the four docs below are the
  only handoff. Keeping them accurate is what makes the next session work.
- Update `PROGRESS.md` at the end of every session. This is not optional — it is how
  context survives between sessions.
- Any decision with more than one reasonable answer goes in `DECISIONS.md` with its rationale
  **and the alternatives rejected**. Later choices must not silently contradict earlier ones.
- Log good resume claims in `RESUME_CLAIMS.md` as they emerge, with the number attached.
- Check in at the end of each milestone before starting the next.
