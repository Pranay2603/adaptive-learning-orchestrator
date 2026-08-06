# Resume Claims

Running note of concrete, defensible claims this project supports. Captured as they emerge so
they don't have to be reconstructed at the end.

**Rules for this file**
- Every claim must be **true and demonstrable**. If asked "how?" in an interview, there must be
  a specific answer.
- `[N]` marks a number to be measured later. Do **not** ship a claim with a guessed number.
- If a feature gets descoped, delete its claims. Don't leave aspirational lines here.

---

## Confirmed by architecture (M0)

- Orchestrated a **5-agent LangGraph state machine** with durable Postgres checkpointing,
  supporting mid-session suspension and cross-session resume.
- Designed a **two-layer persistence model** separating graph checkpoints from durable learner
  state, so analytics queries don't require instantiating an agent graph.
- Authored a **Model Context Protocol server** for grounded curriculum retrieval — consumed by
  the agent graph and interoperable with any MCP client.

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
