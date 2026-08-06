# Stage Prompts

**9 stages total. M0 and M1 are done — 7 remain.**

Run one stage per fresh chat. Copy the whole block for that stage and paste it as your first
message. Each prompt is self-contained and assumes no memory of any previous conversation.

**Before starting a stage:** make sure the previous stage's commit is in, so `PROGRESS.md`
reflects reality. The docs are the only handoff between chats.

| Stage | Milestone | Status |
|---|---|---|
| 0 | Foundation & docs | ✅ done |
| 1 | Thin end-to-end slice | ✅ done |
| 2 | Full agent pipeline | ⬜ |
| 3 | Adaptation layer | ⬜ |
| 4 | Assessment hardening | ⬜ |
| 5a | Design direction | ⬜ |
| 5b | Frontend build | ⬜ |
| 6 | Security & quality | ⬜ |
| 7 | Deploy | ⬜ |

---

## Standing rules — included in every prompt below

1. **Never run git commands.** Print exact commands for me to run; I run them.
   No AI attribution in commit messages — no `Co-Authored-By`, no session trailer.
2. Read `CLAUDE.md`, `ARCHITECTURE.md`, `DECISIONS.md`, `PROGRESS.md` before writing anything.
3. Don't contradict an existing ADR. To change one, write a superseding ADR and say so.
4. Ask before making an opinionated call with more than one reasonable answer.
5. End of stage: update `PROGRESS.md`, add ADRs for new decisions, add any earned entries to
   `RESUME_CLAIMS.md`, then hand me the git commands.

---

## Stage 1 — Thin end-to-end slice

```
This is Stage 1 (milestone M1) of the adaptive-learning-orchestrator project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. They contain the full architecture and every decision made so far. Do not
contradict an existing ADR — if you think one is wrong, say so and we'll discuss before
you write a superseding one.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.

Goal: a working spine, not a complete system. Deliberately narrow.

Build:
- infra/docker-compose.yml: Postgres with pgvector, plus Langfuse
- backend/app/core: pydantic-settings config, structured logging, exception hierarchy
- Alembic baseline migration and the core tables from ARCHITECTURE.md section 5
- backend/app/llm: provider abstraction with per-node routing driven by the LLM_ROUTE_*
  env vars. Groq and OpenRouter clients behind one interface.
- A structured-output helper: schema -> call -> Pydantic validate -> repair retry on
  failure -> fallback model. This is used by every agent later, so get the seam right.
- backend/app/graph: minimal LangGraph machine, plan -> teach -> interrupt -> assess ->
  track -> END, with the Postgres checkpointer wired up
- A hardcoded 3-concept curriculum. NO Curriculum Architect yet, that is Stage 2.
- Rubric-only grading. Design the Assessor interface so sandboxed execution can slot in
  at Stage 4 without touching the graph.
- One REST endpoint to start a session, one WebSocket endpoint to run it
- Langfuse tracing from the very first LLM call, not retrofitted
- Tests: graph transitions with a stub LLM, the structured-output repair loop, and the
  API endpoints

EXIT CRITERION, and the point of this whole stage: kill the backend process mid-lesson,
restart it, and the session resumes at the same node with full context. Demonstrate this
explicitly before declaring the stage done. If the checkpointer doesn't work, nothing
built on top of it will.

Two things to ask me about before you start, since both are cheaper to pick once:
- requirements.txt, or pyproject.toml with uv, for Python dependency management
- WebSocket protocol: typed event envelopes, or raw token strings

Watch out: Python 3.14 is installed and is newer than most of this dependency tree has
been tested against. If langgraph, psycopg, or pgvector fail to resolve, build the venv
against 3.12 instead. This is a known-good fallback, not a failure.

Also add a .gitattributes to normalize line endings before the frontend lands.

When done: update PROGRESS.md, add ADRs for any new decisions, add earned entries to
RESUME_CLAIMS.md, and give me the git commands.
```

---

## Stage 2 — Full agent pipeline

```
This is Stage 2 (milestone M2) of the adaptive-learning-orchestrator project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. Stage 1 built the spine: config, LLM routing, the structured-output helper, a
minimal graph over a hardcoded curriculum, and a working Postgres checkpointer.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.

Goal: replace the hardcoded curriculum with real, grounded, generated curricula.

Build:
- mcp-server/: the curriculum-content MCP server, HTTP transport, standalone process.
  Tools: list_curated_sources(topic), search_docs(topic, query), fetch_page(url).
  fetch_page MUST enforce the MCP_ALLOWED_DOMAINS allowlist. Fetching arbitrary
  model-supplied URLs is an SSRF vector, this is not optional.
- MCP client wiring in FastAPI's lifespan, shared across requests, not per-request
- The Curriculum Architect agent: normalize topic -> retrieve sources via MCP -> chunk
  and embed into concept_sources -> generate the DAG with a strict schema -> validate
- THE DAG VALIDATOR IS THE MOST IMPORTANT CODE IN THIS STAGE. It runs in Python, not in
  the model. It checks: acyclicity via topological sort, every prerequisite_slug
  resolves, no orphans outside designated entry concepts, at least one in-degree-zero
  concept, and sane concept-count bounds. On violation: repair prompt naming the specific
  violation, max LLM_MAX_REPAIR_RETRIES attempts, then fall back to flat difficulty
  ordering with curriculum.status = 'degraded'.
- Per-topic curriculum caching keyed on normalized topic
- The Diagnostician with adaptive probing, plus prerequisite inference from DAG position
- The real Planner, DAG frontier queue only for now, the other two queues arrive at
  Stage 3
- Tutor retrieval over pgvector against concept_sources
- The degraded path: MCP unreachable means generate ungrounded, mark the curriculum
  degraded, surface it to the learner. Never crash.
- Tests: the cycle-rejection test is mandatory. Also test orphan detection, unresolved
  prerequisites, and that the repair loop actually terminates.

EXIT CRITERION: name an arbitrary technical topic, get back a valid DAG with real source
citations, and get taught from it.

DECISION GATE at the end of this stage: measure the DAG validation failure rate across a
set of maybe 10 varied topics. ADR-008 records that free-tier OpenRouter models are the
top risk in this project, and that if the failure rate exceeds roughly 20% we promote
LLM_ROUTE_ARCHITECT to a stronger model. Report the actual number, don't estimate it, and
tell me whether the trigger is met.

When done: update PROGRESS.md, add ADRs, update RESUME_CLAIMS.md with the measured
numbers, and give me the git commands.
```

---

## Stage 3 — Adaptation layer

```
This is Stage 3 (milestone M3) of the adaptive-learning-orchestrator project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. Stages 1 and 2 built the spine and the full agent pipeline with grounded curriculum
generation. This stage is where the system actually becomes adaptive.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.

Goal: implement the three adaptation signals from ADR-007. Only these three. Adding a
fourth requires a new ADR and a conversation with me first.

Build:
1. Misconception diagnosis. A wrong answer is not just "incorrect" — the Assessor
   classifies it into a NAMED misconception. Embed it, then deduplicate against the
   canonical ledger by pgvector cosine similarity so the same error from different
   learners collapses to one entry instead of accumulating near-identical rows. This is
   the richest part of the multi-agent design, give it the most care.
2. FSRS spaced repetition via the maintained Python package, not hand-rolled and not
   SM-2. review_cards table with stability, difficulty, due_at, reps, lapses. The due
   queue spans ALL of a learner's enrollments, not just the active one.
3. Pace and difficulty modulation: raise on a success streak, lower on repeated failure.

Also:
- Remediation mode in the Tutor. In remediate mode it receives the specific misconception
  and must address that directly, not re-explain the concept generically.
- The route_next remediation loop, plus the escalation guard: after N remediation attempts
  on one concept, mark it blocked, advance, and flag for review. Without this the graph
  can ping-pong forever.
- Multi-enrollment support end to end (ADR-017)
- The Progress Tracker stays DETERMINISTIC (ADR-013). Mastery math and FSRS scheduling are
  plain Python. An LLM is used only for the human-readable session summary. Do not
  LLM-ify arithmetic.
- Tests: mastery update rules, FSRS scheduling, misconception dedup thresholds, and the
  escalation guard actually firing.

EXIT CRITERION: answer something wrong, get a named misconception recorded, and see it
change what the next session teaches you.

Measure for RESUME_CLAIMS.md: raw misconception reports vs canonical entries after dedup.

When done: update PROGRESS.md, add ADRs, update RESUME_CLAIMS.md with real numbers, and
give me the git commands.
```

---

## Stage 4 — Assessment hardening

```
This is Stage 4 (milestone M4) of the adaptive-learning-orchestrator project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. Stages 1 to 3 built the spine, the agent pipeline, and the adaptation layer.
Assessment has been LLM rubric grading only up to now — ADR-010 deferred sandboxed
execution to this stage, behind the existing Assessor interface.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.

Goal: verified grading for code-bearing assessment items.

This stage is security-sensitive. You are executing untrusted code that a language model
generated in response to learner input. Treat it that way.

Build:
- A sandboxed executor as a SEPARATE service: no network access, read-only filesystem,
  CPU and memory caps, hard wall-clock timeout, non-root user, dropped capabilities.
  Do not use exec() or subprocess in the API process. Start with Python-only execution.
- Test-case generation for code items, cached alongside assessment_items
- Routing inside the Assessor: code-bearing items go to execution and are graded on real
  test results, conceptual items keep the rubric path. One interface, both paths.
- Failure handling: a timeout or a crashed container grades as "could not evaluate". It
  must NEVER fail the session (ADR-011).
- Tests: the sandbox actually blocks network access, actually enforces the timeout, and
  actually caps memory. Test the failure paths, not just the happy path — a sandbox you
  haven't tried to break is not a sandbox.

Before you start, tell me your isolation approach and the tradeoffs, and let me confirm
before you build it. Options are roughly gVisor, a hardened Docker container, or a hosted
execution API. I chose to build rather than outsource this, but I want to see the
reasoning on isolation specifically.

EXIT CRITERION: a wrong answer to a coding question is caught by a failing test rather
than by an LLM's opinion.

Measure for RESUME_CLAIMS.md: percentage of assessment items graded by execution vs rubric.

When done: update PROGRESS.md, add ADRs, update RESUME_CLAIMS.md, and give me the git
commands.
```

---

## Stage 5a — Design direction

```
This is Stage 5a (milestone M5a) of the adaptive-learning-orchestrator project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. The backend is complete through Stage 4. This stage is design only.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.

WRITE NO COMPONENT CODE IN THIS STAGE. The deliverable is a design direction I sign off
on. Building before sign-off is the failure mode here.

The frontend must look like a professionally designed product, not an AI-generated
template. Concretely, that rules out: default shadcn purple and indigo gradients, generic
"AI startup" hero sections, and emoji or sparkle icons standing in for real visual design.

Research and propose a specific direction covering:
- A deliberate color palette with actual hex values and measured contrast ratios. This is
  an education product, so accessibility is a requirement, not a nice-to-have.
- Real typography choices, specific typefaces with rationale, not default system fonts.
  Include the type scale.
- A spacing and rhythm system
- Layout approach for the three main surfaces: learner dashboard, curriculum graph view,
  and live tutoring session
- Specifically: how should the concept DAG be visualized? This is the most distinctive
  thing in the product and deserves real interaction-design thought, not a generic node
  graph library dropped in unstyled. It should communicate prerequisite structure,
  mastery state, and what's due for review, all at once.
- How mastery, progress, and misconceptions are represented visually. Not chat bubbles
  and not a single progress bar.

Also propose the product name, which ADR-019 deliberately deferred to this stage so the
name and visual identity get chosen together. Bring 4 or 5 candidates with rationale.

Show me options where there's a real choice to make, and give me a recommendation rather
than an exhaustive survey. If a visual mockup would communicate faster than prose, make
one — a self-contained HTML artifact is fine.

END WITH SIGN-OFF. When I approve, record the direction as an ADR, update PROGRESS.md,
and give me the git commands. Do not roll into Stage 5b in the same session.
```

---

## Stage 5b — Frontend build

```
This is Stage 5b (milestone M5b) of the adaptive-learning-orchestrator project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. The backend is complete through Stage 4, and Stage 5a produced a signed-off design
direction recorded as an ADR. Follow that ADR exactly — if you want to deviate, ask first.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.

Goal: build the frontend to the approved design.

Build:
- Next.js with strict TypeScript. tsconfig strict: true plus noUncheckedIndexedAccess.
  No `any` anywhere — use unknown and narrow.
- Generate API types from the backend's OpenAPI schema. Do not hand-write payload types
  that will silently drift from the backend.
- Curriculum graph visualization, per the approved design. This is the centerpiece — the
  generated DAG is the most distinctive thing this project does, so show it properly.
- Learner dashboard: mastery across concurrent enrollments, FSRS due queue, open
  misconceptions
- Tutoring surface with token-by-token streaming over WebSocket
- Session resume UX: the graph checkpoints and suspends, so returning after days should
  feel deliberate and obvious, not like reloading a dead page. This is the product's core
  differentiator — the interface should make it legible.
- Accessibility built in from the start, not retrofitted: contrast ratios per the design
  ADR, full keyboard navigation, screen-reader semantics, visible focus states, respect
  for prefers-reduced-motion.
- Tests: typecheck clean, plus component tests on the graph view and streaming surface.

EXIT CRITERION: a complete learner flow works end to end in the browser — pick a topic,
get diagnosed, get taught, answer, see mastery update, close the tab, come back, resume.

When done: update PROGRESS.md, add ADRs for any frontend decisions, update
RESUME_CLAIMS.md, and give me the git commands.
```

---

## Stage 6 — Security & quality

```
This is Stage 6 (milestone M6) of the adaptive-learning-orchestrator project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. The system is feature-complete through Stage 5b. This stage hardens it.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.

Goal: make this defensible to someone who reviews it critically. "It's only a portfolio
project" is not a reason to skip any of this — an untested multi-agent system is hard to
demo confidently, and a reviewer will look here.

Build:
- JWT auth properly: access plus refresh tokens, rotation, revocation, sane expiry.
  Verify no endpoint is unintentionally unauthenticated.
- Rate limiting on both REST and WebSocket. WebSocket especially — an open socket driving
  LLM calls is a cost-exhaustion vector.
- Input validation on everything learner-supplied. Learner text reaches LLM prompts, so
  address prompt injection explicitly: a learner should not be able to talk the Tutor into
  ignoring its instructions or leaking system prompts.
- Audit the MCP fetch allowlist actually holds under adversarial input.
- Test coverage where it matters: agent I/O contracts, API auth paths including the
  failure cases, graph state transitions, and the DAG validator edge cases. Report the
  real coverage number.
- Langfuse eval datasets: fixed inputs for DAG generation and misconception
  classification, so prompt and model changes can be scored instead of eyeballed. Run a
  baseline and record it.

Then do an honest review pass. Tell me what's weak, what you'd cut, and what a critical
reviewer would poke at first. I'd rather hear it from you now than in an interview.

When done: update PROGRESS.md, add ADRs, update RESUME_CLAIMS.md with real coverage and
eval numbers, and give me the git commands.
```

---

## Stage 7 — Deploy

```
This is Stage 7 (milestone M7), the final stage of the adaptive-learning-orchestrator
project.

Start by reading CLAUDE.md, ARCHITECTURE.md, DECISIONS.md, and PROGRESS.md in the repo
root. The system is complete and hardened through Stage 6.

IMPORTANT: never run git commands. Print the exact commands and I will run them myself.
Commit messages must contain no AI attribution — no Co-Authored-By line, no session
trailer, no mention of the tool anywhere in the message.
This also applies to gh CLI, deployment commands, and anything that pushes to a remote or
touches infrastructure — print them, and I'll run them.

Goal: a live URL someone can click, plus CI.

Before building anything, ask me about:
- Hosting preference. Fly.io, Railway, and Render are the realistic candidates given
  ADR-016 ruled out Kubernetes. There are four services to place: backend, MCP server,
  Postgres, and Langfuse — tell me the tradeoffs for each host.
- Secrets handling in production, and how that differs from the local .env
- Whether I want CI/CD, and if so whether deploys should be automatic on merge to main
  or manual

Then build:
- Production container builds and compose configuration, separate from the local dev setup
- Managed Postgres with pgvector, plus a migration strategy that isn't "run alembic by
  hand and hope"
- Deployment for all four services
- GitHub Actions if I want it: lint, typecheck, and test on PR at minimum
- README: real screenshots replacing the M5 placeholders, and the live URL
- A short demo recording script — the resume-facing artifact is someone watching a session
  suspend and resume, so build the walkthrough around that

Finally, do a last pass over RESUME_CLAIMS.md. Every [N] placeholder must be a real
measured number or the claim gets deleted. Do not ship a guessed number. Then give me the
final claim list, ordered by how strong each one actually is.

When done: update PROGRESS.md to mark the project complete, add final ADRs, and give me
the git commands.
```
