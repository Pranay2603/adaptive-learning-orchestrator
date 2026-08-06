# Resume Claims

Running note of concrete, defensible claims this project supports. Captured as they emerge so
they don't have to be reconstructed at the end.

**Rules for this file**
- Every claim must be **true and demonstrable**. If asked "how?" in an interview, there must be
  a specific answer.
- `[N]` marks a number to be measured later. Do **not** ship a claim with a guessed number.
- If a feature gets descoped, delete its claims. Don't leave aspirational lines here.

---

## Demonstrated (M1)

Each of these is backed by something runnable today, named alongside it.

- Built a **LangGraph state machine with durable Postgres checkpointing** in which a tutoring
  session survives the backend process being **killed mid-lesson** and resumes at the same node
  with full context — same question, same assessment item, same learner state.
  *Demo: `uv run python -m scripts.verify_resume` — hard-kills the process and asserts 16 checks.*
- Implemented a **schema-validated structured-output layer** for unreliable free-tier models:
  Pydantic contract → validate in code → repair prompt naming the specific violation → automatic
  promotion to a fallback model → bounded failure. Provider errors skip repair entirely, since
  there is nothing to repair when no response arrived.
  *Demo: 17 tests covering exhaustion, fallback promotion, 429 handling and loop termination.*
- Designed a **two-layer persistence model** separating LangGraph checkpoints from durable
  learner state, so the dashboard queries progress without instantiating an agent graph.
  *14 application tables under Alembic; the checkpointer's tables are explicitly excluded from
  autogenerate so a migration can never drop them.*
- Built a **per-node model routing layer** where changing which model an agent uses is an
  environment variable, not a code change — with a stub provider as a first-class route, so the
  full graph runs offline and tests exercise real routing rather than mocks.
- Instrumented the system with **self-hosted Langfuse** from the first model call: one trace per
  session, one span per graph node, one generation per model call, with repair retries and
  degradations recorded as countable events rather than log text.

## Confirmed by architecture (M0)

- Authored a **Model Context Protocol server** for grounded curriculum retrieval — consumed by
  the agent graph and interoperable with any MCP client. *(built in M2)*

> **Wording note, deliberate.** Earlier drafts said "5-agent". As built, the Planner is
> deterministic (ADR-027), which makes two non-LLM components rather than one. Until that is
> settled at Stage 3, do not write "five agents" anywhere. "Multi-agent" is safe; a specific
> count is not.

## Pending measurement

- Generated and validated **prerequisite DAGs for arbitrary technical topics**, with cycle
  detection, prerequisite resolution, and automated repair — reducing invalid-graph rate from
  `[N]%` to `[N]%` on a `[N]`-topic eval set. *(measure at M2)*
- Cut curriculum-generation cost by `[N]%` via **per-topic graph caching**, amortizing the
  most expensive LLM call across all learners of a topic. *(measure at M2)*
- Ran a **cost-tiered model routing layer** across `[N]` agent nodes, cutting per-session
  inference cost by `[N]%` versus single-model routing with no measured quality loss.
  *(measure at M2–M3)*
- Implemented **FSRS spaced repetition** over per-concept mastery estimates spanning
  concurrent enrollments, improving `[N]`-day retention by `[N]%` versus fixed-interval review.
  *(measure at M3)*
- Built a **misconception classification and deduplication pipeline** using pgvector cosine
  similarity, collapsing `[N]` raw misconception reports into `[N]` canonical entries.
  *(measure at M3)*
- Achieved `[N]%` **verified-grading coverage** by routing code-bearing assessment items to a
  sandboxed executor. *(measure at M4)*
- **Sub-`[N]`ms token latency** on live tutoring over WebSocket. *(measure at M5)*
- `[N]%` **test coverage** on agent contracts, API auth paths, and graph transitions.
  *(measure at M6)*

## Talking points (not resume lines, but interview ammunition)

- **Why the Progress Tracker is not an agent.** Mastery math and FSRS scheduling are
  arithmetic; wrapping them in an LLM would make progress non-reproducible. Knowing when *not*
  to reach for a model is the point.
- **Why the DAG validator matters more than the DAG generator.** The generator runs on a weak
  free-tier model. Correctness comes from code — topological sort, prerequisite resolution,
  orphan detection — not from trusting the model.
- **Why HTTP transport for MCP, not stdio.** stdio binds the server lifecycle to one backend
  process and breaks under horizontal scaling. HTTP keeps the server independently runnable
  and attachable to any MCP client.
- **Why Kubernetes was rejected.** A live clickable URL is worth more to a reviewer than an
  unused manifest, and it cost roughly a week of the timeline.
- **Degrade, never crash.** Every failure mode has a designed response — MCP down, DAG repair
  exhausted, sandbox timeout, 429s. A demo that dies on a network blip isn't demoable.
- **Why the interrupt is its own graph node.** LangGraph replays a node from its first line on
  resume, so putting `interrupt()` at the end of the teach node would re-run lesson generation on
  every reconnect — two model calls and a duplicate lesson streamed at the learner. Isolating it
  in a side-effect-free node makes resuming free. This is the kind of detail that separates
  having read the docs from having shipped on it.
- **Why "could not evaluate" is a first-class grade.** A grader outage is not evidence the
  learner was wrong. It is recorded on the attempt, leaves mastery untouched, and the session
  continues — tested explicitly, because the tempting shortcut is to score it zero.
