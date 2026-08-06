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

## Demonstrated (M2)

- Authored a **Model Context Protocol server** for grounded curriculum retrieval — three tools
  over streamable HTTP, running as its own process with its own dependency tree, consumed by
  the agent graph and attachable to any MCP client.
  *Demo: `cd mcp-server && uv run python -m src.server`, then point Claude Code at
  `http://127.0.0.1:8090/mcp`. 79 tests.*
- Hardened a model-supplied URL fetcher against **SSRF** with five layered controls: scheme
  allowlist, label-wise domain matching (a naive `endswith` accepts
  `docs.python.org.attacker.com`), DNS resolution rejecting private/loopback/link-local and
  IPv4-mapped addresses, manual redirect following re-validated at every hop, and a streamed
  response cap. The residual DNS-rebinding window is documented rather than hidden.
  *Demo: `mcp-server/tests/test_allowlist.py` — 30+ cases written as attacks, one per bypass.*
- Built a **prerequisite-DAG validator** that establishes correctness in code rather than
  trusting the model: topological sort for acyclicity, prerequisite resolution, orphan and
  disconnected-component detection, entry-concept and size bounds. Violations name the specific
  slugs involved — including the actual cycle, found by DFS — which is what makes the repair
  prompt work at all.
  *Demo: 27 tests written as the malformed graphs a weak model actually emits.*
- Designed **two independent repair loops for two different failure classes**: schema failures
  (malformed JSON, out-of-range values) repaired against the Pydantic error, and semantic graph
  failures (cycles, orphans, dangling prerequisites) repaired against the validator's findings.
  Both bounded; the graph loop degrades to a flat difficulty ordering marked `degraded` rather
  than failing the session.
- Implemented **adaptive diagnostic probing with prerequisite inference over the DAG** —
  mastery of a concept grants decaying credit to its transitive prerequisites, while failure
  propagates forward only, because failing an advanced concept says nothing about the basics.
  **3 probes establish a baseline over 6 concepts**; the ratio improves as graphs grow.
- Ran **grounded generation end to end against live documentation**: measured 5 pages / 9.3k
  chars for PostgreSQL, 4 / 22k for React, 2 / 19.8k for Rust, 0 refused — chunked on paragraph
  boundaries, embedded, and retrieved by pgvector cosine similarity into the tutoring prompt.
- Made **degradation a designed, surfaced outcome** rather than an error path: MCP unreachable,
  every source refused, DAG unrepairable, model unable to produce parseable output, embedding
  service down — each has a test, a distinct `degraded` event, and a session that keeps going.

> **Honest caveat to keep attached to the grounding claims.** Embeddings currently default to a
> deterministic *lexical* hashing provider (ADR-029), because neither model provider serves
> embeddings and the system is meant to run offline. The retrieval pipeline is real end to end
> and the provider is a one-variable swap — but do not claim "semantic search" until a real
> embedding provider is configured.

> **Wording note, deliberate.** Earlier drafts said "5-agent". As built, the Planner is
> deterministic (ADR-027), and M2 made the Diagnostician a hybrid — deterministic probe
> selection wrapped around two model calls (ADR-031). Until both are settled at Stage 3, do
> not write "five agents" anywhere. "Multi-agent" is safe; a specific count is not.

## Pending measurement

- Generated and validated **prerequisite DAGs for arbitrary technical topics**, with cycle
  detection, prerequisite resolution, and automated repair — reducing invalid-graph rate from
  `[N]%` to `[N]%` on a 10-topic eval set.
  *Harness built and verified: `backend/scripts/measure_dag_quality.py`. **Needs one run with a
  provider API key** — see ADR-008.*
- Cut curriculum-generation cost by `[N]%` via **per-topic graph caching**, amortizing the
  most expensive LLM call across all learners of a topic. *(mechanism built and tested — the
  second learner of a topic makes zero Architect calls; the % needs the gate run's timings)*
- Ran a **cost-tiered model routing layer** across `[N]` agent nodes, cutting per-session
  inference cost by `[N]%` versus single-model routing with no measured quality loss.
  *(measure at M3)*
- Implemented **FSRS spaced repetition** over per-concept mastery estimates spanning
  concurrent enrollments, improving `[N]`-day retention by `[N]%` versus fixed-interval review.
  *(measure at M3)*
- Built a **misconception classification and deduplication pipeline** using pgvector cosine
  similarity, collapsing `[N]` raw misconception reports into `[N]` canonical entries.
  *(measure at M3 — **and only with a real embedding provider configured**. ADR-029's default
  hashing embedder is lexical, so a dedup number measured on it would not mean what the claim
  says it means.)*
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
- **Why the MCP session is owned by a dedicated task.** `mcp.Client` holds anyio cancel scopes,
  and anyio requires the task that entered a scope to exit it. Entering it in the FastAPI
  lifespan and letting a request-triggered reconnect close it raises "attempted to exit cancel
  scope in a different task". One task connects, publishes the handle, waits, and disconnects;
  everyone else only calls `call_tool` on the published handle. The same constraint showed up
  in a pytest fixture, which is how it was found.
- **Why the repair loop that fixes JSON is not the repair loop that fixes graphs.** A cycle is
  perfectly valid JSON. No schema can express acyclicity, so schema repair and semantic graph
  repair are separate bounded loops against separate validators — and a weak model fails at
  both, differently.
- **Why a rejected fetch is a return value, not an exception.** The allowlist blocking a source
  is the system working. The Architect skips it and continues, and only fails if it ends up
  with nothing — which is the difference between a security control and an outage.
- **The bug worth telling.** The HTML extractor crashed on any page nesting noise inside noise.
  `find_all` snapshots the tree; decomposing an ancestor nulls the descendants' attributes, and
  the next iteration raised. It surfaced as an opaque MCP tool error with no URL attached, and
  was silently costing 4 of 5 sources on some topics while everything still "worked". Found by
  reading a fetch log that showed HTTP 200s with no corresponding tool result.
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
