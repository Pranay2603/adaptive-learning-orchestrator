# Progress

Updated at the end of **every** work session. This is how context survives between sessions.

**Last updated:** 2026-08-06 — end of M2
**Current milestone:** M2 complete → M3 next (awaiting go-ahead)

> **One thing is outstanding from M2:** the ADR-008 decision gate was built and verified but
> not run, because no provider API key was available in the session. Run
> `backend/scripts/measure_dag_quality.py` and record the number in `DECISIONS.md` before
> starting M3 — see the M2 log below.

---

## Milestone plan

Each milestone ends with a check-in before the next begins.

| # | Milestone | Goal | Status |
|---|---|---|---|
| **M0** | Foundation & docs | Repo, structure, decision log, milestone plan | ✅ done |
| **M1** | Thin end-to-end slice | One topic → one concept → one lesson → one graded answer, persisted | ✅ done |
| **M2** | Full agent pipeline | Architect, Diagnostician, Planner, Tutor, Assessor wired; grounded DAG generation via MCP | ✅ done |
| **M3** | Adaptation layer | Misconceptions, FSRS, pace modulation, multi-enrollment | ⬜ next |
| **M4** | Assessment hardening | Sandboxed execution grading behind the `Assessor` seam | ⬜ |
| **M5a** | Design direction | Palette, typography, layout, product name — proposed and signed off | ⬜ |
| **M5b** | Frontend build | Dashboard + curriculum graph + tutoring surface + WebSocket streaming | ⬜ |
| **M6** | Security & quality | Auth hardening, rate limiting, validation, test coverage, evals | ⬜ |
| **M7** | Deploy | Compose → hosted instance, CI/CD, README screenshots | ⬜ |

**9 stages total; 6 remaining.** Each runs in its own chat — see `STAGE_PROMPTS.md`.

### M1 — Thin end-to-end slice
The point is a working spine, not a complete system. Deliberately narrow:
- Config, logging, exception hierarchy, Postgres + pgvector running in compose
- Alembic baseline migration; core tables
- LLM provider abstraction with per-node routing (Groq + OpenRouter clients)
- Structured-output helper: schema → call → validate → repair retry
- Minimal graph: `plan → teach → interrupt → assess → track → END`
- Hardcoded 3-concept curriculum (**no** Architect yet — that's M2)
- Rubric-only grading
- One REST endpoint to start a session, one WebSocket to run it
- Checkpointer proven: kill the process mid-lesson, restart, resume the same thread
- Langfuse wired from the first LLM call

**Exit criterion:** a session survives a process restart and resumes at the same node.
✅ **Met and verified** — `backend/scripts/verify_resume.py`, see the M1 session log below.

### M2 — Full agent pipeline
- `mcp-server/`: `list_curated_sources`, `search_docs`, `fetch_page` + allowlist
- MCP client in FastAPI `lifespan`
- Curriculum Architect + the DAG validator (cycles, orphans, prerequisite resolution)
- Repair-retry loop and the degraded fallback path
- Per-topic curriculum caching
- Diagnostician with adaptive probing
- Real Planner: DAG frontier queue
- Source chunking + embedding; Tutor retrieval over pgvector

**Exit criterion:** name an arbitrary topic, get a valid cited DAG, get taught from it.
✅ **Met and verified** — `backend/scripts/verify_curriculum.py`, see the M2 session log below.
**Decision gate:** ⚠️ harness built, number not yet taken — see the M2 log.

### M3 — Adaptation layer
- Misconception classification + embedding dedup against the canonical ledger
- Remediation mode in the Tutor and the `route_next` remediation loop
- FSRS integration; `review_cards`; due queue spanning all enrollments
- Pace/difficulty modulation
- Multi-enrollment support end to end
- Escalation guard for repeated remediation on one concept

**Exit criterion:** a wrong answer produces a named misconception that changes the next session.

### M4 — Assessment hardening
- Sandboxed executor service: no network, read-only FS, CPU/memory caps, hard timeout
- Test-case generation for code items
- Route code items to execution, conceptual items to rubric — one `Assessor` interface
- Timeout/crash → "could not evaluate", never a failed session

### M5a — Design direction
No component code. Research and propose a specific visual direction — palette with contrast
ratios, real typeface choices, spacing scale, layout approach, and how the curriculum graph
should be visualized. Propose the product name here too (ADR-019). **Ends with sign-off**,
recorded as an ADR.

Explicitly avoid: default shadcn purple/indigo gradients, generic "AI startup" hero sections,
emoji standing in for visual design.

### M5b — Frontend build
- Next.js + strict TS; types generated from the OpenAPI schema
- Curriculum graph visualization (the DAG is the product; show it)
- Mastery / due-queue / misconception dashboard
- Tutoring surface with token streaming over WebSocket
- Accessibility: contrast, keyboard nav, screen-reader semantics — from the start, not retrofitted

### M6 — Security & quality
- JWT access + refresh, rotation, revocation
- Rate limiting on API and WebSocket
- Input validation and prompt-injection hardening on learner-supplied text
- Test coverage on agent contracts, API auth paths, graph transitions
- Langfuse eval datasets for DAG generation and misconception classification

### M7 — Deploy
- Production compose / container builds
- Hosted deployment + managed Postgres
- GitHub Actions: lint, typecheck, test on PR
- README screenshots, demo recording

---

## Session log

### 2026-08-06 — M0
**Done**
- Discovery: open-domain tech topics; grounded DAG generation; tiered assessment; three
  adaptation signals; Groq primary + free OpenRouter for specialized nodes
- Architecture agreed: 5 agents + deterministic reducer, state machine, two-layer persistence,
  MCP design, failure-mode table
- `git init`; directory skeleton; `.gitignore`; `.env.example`
- `CLAUDE.md`, `ARCHITECTURE.md`, `DECISIONS.md` (19 ADRs), `PROGRESS.md`, `README.md`,
  `RESUME_CLAIMS.md`

**Decisions made** — ADR-001 … ADR-019, see `DECISIONS.md`

**Open questions / risks**
- ADR-008 model tiering is the top risk; formal check at the M2 gate
- Python 3.14 is very new — fall back to 3.12 if `langgraph`/`psycopg`/`pgvector` resolution fails
- Product name still unset (ADR-019); deliberate, resolved at M5 design phase

**Next session:** M1, starting with compose + config + the LLM provider abstraction.

---

### 2026-08-06 — M1

**Exit criterion: MET.** `uv run python -m scripts.verify_resume` starts the backend, teaches a
concept, stops at the question, **hard-kills the process** (`TerminateProcess`, no shutdown hook,
no flush), starts a *different* backend process, reconnects knowing only the session id, and gets
back the identical question and assessment item. 16/16 checks pass. Killing rather than stopping
gracefully is the point: nothing in memory can bridge the two halves, so only the Postgres
checkpoint can.

**Built**
- `infra/docker-compose.yml` — Postgres 16 + pgvector 0.8.6, Langfuse 2.95.11, healthchecks,
  `init-db/` creating the extension and the Langfuse database
- `app/core/` — pydantic-settings config over every `.env` key with route/DSN validators;
  structlog pipeline (console locally, JSON elsewhere) unified with uvicorn's logs; exception
  hierarchy carrying `code` + `degradable`, encoding ADR-011 as data rather than scattered
  `except` clauses
- `app/db/` — SQLAlchemy 2.0 models for all 14 tables of ARCHITECTURE §5, HNSW indexes on both
  vector columns; Alembic baseline migration; `alembic check` clean
- `app/llm/` — Groq + OpenRouter + `stub` behind one `ChatProvider` protocol; per-node routing
  from `LLM_ROUTE_*`; structured-output helper doing schema → validate → repair-with-the-specific-
  error → fallback route → `StructuredOutputError`; Langfuse tracing in the router, so no model
  call can be added untraced
- `app/graph/` — `TutorState` per ARCHITECTURE §4; `plan → teach → await_learner → assess →
  track → route_next`; `AsyncPostgresSaver` on a pooled connection opened in the lifespan
- `app/agents/` — hardcoded 3-concept curriculum seeded into the real schema (no Architect);
  Tutor with teach/remediate/review modes; **`Assessor` protocol + `RubricAssessor` + factory**,
  the M4 seam; deterministic frontier Planner
- `app/services/` — mastery arithmetic and pace modulation, pure functions (ADR-013)
- `app/api/` — `POST /api/sessions`, `WS /api/sessions/{id}/ws` with typed envelopes
- `backend/scripts/` — `demo_server.py`, `verify_resume.py`
- `.gitattributes` normalising line endings ahead of the frontend

**Verified, not assumed**
- 60 tests pass; `ruff check` clean; `mypy app` clean across 44 files
- Langfuse received the run: 1 trace, 7 observations — one span per node, one generation per
  model call, with model and latency attached
- Degradation paths tested, not just happy paths: repair loop exhaustion, fallback promotion,
  429 skipping repair, `could_not_evaluate` leaving mastery untouched without killing the session,
  and the escalation guard blocking a concept

**Decisions made** — ADR-020 … ADR-027, see `DECISIONS.md`

**Open questions / risks**
- **ADR-027 — the Planner is deterministic, and ARCHITECTURE §2 says "five LLM agents".** As
  built the Planner is a graph traversal with no model call, which is correct for M1 but makes it
  a *second* deterministic component. Needs settling at Stage 3, when it merges three queues.
  Until then **do not claim "five agents"** — `RESUME_CLAIMS.md` has been softened accordingly.
- Langfuse v2 is legacy (ADR-023). Contained to `app/llm/tracing.py`; revisit at M7.
- Two Windows-specific traps, both solved but worth knowing: psycopg's async mode cannot use
  `ProactorEventLoop`, and uvicorn picks that loop via an explicit `loop_factory` that ignores
  the process policy. Hence `python -m app` rather than a bare `uvicorn` invocation.
- ADR-008 model tiering is still the top risk; the formal check is the M2 gate. Nothing in M1
  exercised a real free-tier model, so that risk is entirely unmeasured so far.

**Next session:** M2 — the MCP server, the Curriculum Architect, and the DAG validator.

---

### 2026-08-06 — M2

**Exit criterion: MET.** `uv run python -m scripts.verify_curriculum "Docker image layers"`
names a topic the system has never seen, watches the Architect retrieve real documentation
through MCP, generate a DAG that passes the validator first time, probe the learner three
times to cover six concepts, teach one, and grade the answer. 16/16 checks pass, with 24
embedded source chunks citing `docs.docker.com`. Re-runnable on any topic.

**M1's exit criterion still holds** — `verify_resume.py` passes 16/16 after the rewiring.

**Built**
- `mcp-server/` — its own uv project, own lockfile, imports nothing from `backend/`.
  `list_curated_sources` over a 30-family curated index, `search_docs` (curated by default,
  Tavily/Brave optional and still allowlist-filtered), `fetch_page`. Streamable HTTP on
  :8090, verified against a real MCP handshake and attachable to any MCP client.
- **The `fetch_page` guards** — scheme, label-wise domain match, DNS resolution rejecting
  private/loopback/link-local/IPv4-mapped addresses, manual redirect following re-checked at
  every hop, content-type allowlist, streamed byte cap. `tests/test_allowlist.py` and
  `test_fetch.py` are written as attacks, one per bypass. The DNS-rebinding window that
  remains is documented in `src/fetch.py` rather than glossed over.
- `app/mcp/client.py` — one session for the process, owned by a **dedicated task** because
  `mcp.Client` holds anyio cancel scopes and anyio requires the entering task to exit them.
  Reconnects with backoff; startup never blocks on it and never fails because of it.
- `app/services/dag.py` — **the validator.** Count bounds, duplicate slugs, self-edges,
  unresolved prerequisites, acyclicity by Kahn with the *actual cycle* named via DFS, entry
  concepts, orphans, disconnected components. Warnings that never fail a graph. 27 tests.
- `app/agents/architect.py` — normalize → retrieve → generate → validate → **semantic repair
  loop** (separate from the schema repair loop in `app/llm/structured.py`, and for a different
  class of failure) → flat difficulty fallback → persist concepts, edges and embedded chunks.
  Per-topic caching behind a `pg_advisory_xact_lock`.
- `app/agents/diagnostician.py` + `diagnose → await_probe → score_probe` — adaptive probing
  with prerequisite inference from DAG position. **3 probes cover 6 concepts.**
- `app/llm/embeddings.py`, `app/services/retrieval.py` — provider seam, paragraph-boundary
  chunking with overlap, pgvector cosine retrieval feeding the Tutor's prompt.
- Graph completed to ARCHITECTURE §3: `entry → architect | diagnose | plan`.
- `POST /api/sessions` takes a topic. The hardcoded seed curriculum is **deleted**.
- `scripts/measure_dag_quality.py` (the gate) and `scripts/verify_curriculum.py` (the demo).

**Verified, not assumed**
- 173 backend tests + 79 mcp-server tests pass; `ruff` clean; `mypy` clean across 50 files.
- Retrieval measured against live documentation: PostgreSQL 5 pages / 9.3k chars, React 4
  pages / 22k chars, Rust 2 pages / 19.8k chars, 0 refused.
- Degradation paths tested rather than assumed: MCP unreachable → ungrounded + degraded
  banner; every source refused → same; unrepairable DAG → flat ordering with the reason
  surfaced; model producing no parseable output → clean session end, thread still resumable;
  probe generator down → teach from a zeroed baseline; embedding outage → chunk stored as a
  citation, invisible to search, lesson continues.

**Bugs found and fixed during the stage**
- `pytest` never put the project root on `sys.path`, so **`import app` failed in a clean
  checkout** — M1's suite only ran because of a pre-existing local venv. `pythonpath = ["."]`
  in both `pyproject.toml`s.
- The HTML extractor crashed on any page nesting noise inside noise (rustdoc, Kubernetes,
  React): `find_all` snapshots the tree, decomposing an ancestor nulls the descendants'
  `attrs`, and the next iteration raised. It surfaced as an opaque MCP tool error with no URL
  — silently costing 4 of 5 sources on some topics. Fixed, regression-tested, and `fetch_page`
  now converts an unexpected crash into a result with a reason.

**Decisions made** — ADR-028 … ADR-031, see `DECISIONS.md`. ADR-014 amended (official MCP SDK
rather than `langchain-mcp-adapters`); ADR-008 gained an M2 status note.

**Open questions / risks**
- **⚠️ ADR-008 is still unmeasured.** The gate harness is built and verified against the
  plumbing, but taking the number needs a `GROQ_API_KEY` or `OPENROUTER_API_KEY`, and `.env`
  had neither. Every mitigation ADR-008 promised now exists and none has met a real weak
  model. **Run `scripts/measure_dag_quality.py` and record it in DECISIONS.md before M3.**
- **ADR-029: hashing embeddings are lexical, not semantic.** Fine for M2, where retrieval is
  already filtered to one concept first. **Not fine for M3's misconception dedup**, whose
  entire value is collapsing differently-phrased versions of the same error. M3 must configure
  a real embedding provider or descope dedup — and must not report a dedup number measured on
  hashing vectors.
- **The agent count needs settling at Stage 3.** ADR-027 already flagged the Planner as
  deterministic; ADR-031 makes the Diagnostician a hybrid (deterministic selection around two
  model calls). Still **do not write "five agents"** anywhere.
- Everything ran on the `stub` provider. Prompt quality — whether the Architect's rules
  actually produce good prerequisite orderings, whether probes discriminate — is unmeasured,
  and the gate run is the first evidence either way.
- `mcp>=2.0` is a young major version. Contained to `app/mcp/client.py` and
  `mcp-server/src/server.py`; pinned `<3` in both.

**Next session:** M3 — misconception classification and dedup, FSRS, pace modulation,
multi-enrollment. Start by running the ADR-008 gate.

---

<!-- Template:

### YYYY-MM-DD — M<n>
**Done**
**Decisions made**
**Open questions / risks**
**Next session:**
-->
