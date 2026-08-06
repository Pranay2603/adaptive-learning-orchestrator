# Progress

Updated at the end of **every** work session. This is how context survives between sessions.

**Last updated:** 2026-08-06 — end of M0
**Current milestone:** M0 complete → M1 next (awaiting go-ahead)

---

## Milestone plan

Each milestone ends with a check-in before the next begins.

| # | Milestone | Goal | Status |
|---|---|---|---|
| **M0** | Foundation & docs | Repo, structure, decision log, milestone plan | ✅ done |
| **M1** | Thin end-to-end slice | One topic → one concept → one lesson → one graded answer, persisted | ⬜ next |
| **M2** | Full agent pipeline | All five agents + reducer wired; grounded DAG generation via MCP | ⬜ |
| **M3** | Adaptation layer | Misconceptions, FSRS, pace modulation, multi-enrollment | ⬜ |
| **M4** | Assessment hardening | Sandboxed execution grading behind the `Assessor` seam | ⬜ |
| **M5a** | Design direction | Palette, typography, layout, product name — proposed and signed off | ⬜ |
| **M5b** | Frontend build | Dashboard + curriculum graph + tutoring surface + WebSocket streaming | ⬜ |
| **M6** | Security & quality | Auth hardening, rate limiting, validation, test coverage, evals | ⬜ |
| **M7** | Deploy | Compose → hosted instance, CI/CD, README screenshots | ⬜ |

**9 stages total; 8 remaining.** Each runs in its own chat — see `STAGE_PROMPTS.md`.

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
**Decision gate:** measure DAG validation failure rate → ADR-008 revisit.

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

<!-- Template:

### YYYY-MM-DD — M<n>
**Done**
**Decisions made**
**Open questions / risks**
**Next session:**
-->
