# curriculum-content

The MCP server the Curriculum Architect grounds against (ADR-014). A standalone
process: it imports nothing from `backend/`, holds no database connection, and
can be attached to any MCP client on its own.

```bash
cd mcp-server
uv sync
uv run python -m src.server        # http://127.0.0.1:8090/mcp
```

Configuration comes from the repository-root `.env` — the same file the backend
reads, so `MCP_ALLOWED_DOMAINS` has exactly one definition.

## Tools

| Tool | What it does |
|---|---|
| `list_curated_sources(topic)` | Known-good documentation roots for a topic family. No network call. Marks `fallback=true` when nothing matched, rather than passing off unrelated docs as a hit. |
| `search_docs(topic, query)` | Documentation search. Serves the built-in curated index by default; set `SEARCH_PROVIDER=tavily\|brave` and `SEARCH_API_KEY` for real web search, whose results are still filtered through the allowlist. |
| `fetch_page(url)` | Retrieves one page and returns it as cleaned text. **Allowlist-enforced.** |

Every tool returns structured JSON. Failures come back as `ok: false` with an
`error_code` rather than as protocol errors, because the caller is an agent that
must keep going when one source is unavailable.

## The allowlist is the point

`fetch_page` receives URLs that ultimately originated from a language model.
Fetching them unconditionally is a textbook SSRF. `src/fetch.py` applies five
checks and each one blocks a specific bypass:

1. **Scheme** — `http`/`https` only, so `file://` and friends are dead.
2. **Domain** — label-wise suffix match against `MCP_ALLOWED_DOMAINS`. A naive
   `endswith` accepts `docs.python.org.attacker.com`; this does not.
3. **Address** — the host is resolved and *every* returned address is rejected
   if it is loopback, private, link-local, reserved, multicast or unspecified.
   This catches an allowlisted name pointed at `169.254.169.254`, and unwraps
   IPv4-mapped IPv6 first.
4. **Redirects** — followed manually, three hops maximum, re-running checks 1–3
   at every hop. Automatic following would let an allowlisted URL bounce
   straight to the metadata service.
5. **Response** — content type must be text-like, and the body is streamed under
   a hard byte cap.

The known residual gap — the DNS-rebinding window between check 3 and the
connection — is documented in `src/fetch.py` rather than glossed over.

`tests/test_allowlist.py` and `tests/test_fetch.py` are written as attacks, one
per bypass.

## Attaching it to another MCP client

Because it speaks streamable HTTP rather than stdio, it can be pointed at
directly:

```bash
claude mcp add --transport http curriculum-content http://127.0.0.1:8090/mcp
```

## Quality gate

```bash
cd mcp-server
uv run pytest
uv run ruff check . && uv run ruff format --check .
uv run mypy src
```
