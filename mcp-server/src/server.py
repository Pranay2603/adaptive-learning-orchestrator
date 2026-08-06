"""The ``curriculum-content`` MCP server.

    uv run python -m src.server        # http://127.0.0.1:8090/mcp

A standalone process (ADR-014). It imports nothing from ``backend/`` and holds
no database connection, which is what lets it be attached to any MCP client --
Claude Desktop, Claude Code, MCP Inspector -- and demonstrated on its own.

**Why HTTP and not stdio.** stdio would tie this server's lifecycle to a single
backend process and would make it un-demoable in isolation. Streamable HTTP
keeps it independently runnable and survives the backend restarting under it.

Three tools, matching ARCHITECTURE.md section 6:

``list_curated_sources(topic)``
    Known-good documentation roots for a topic family. No network call.
``search_docs(topic, query)``
    Documentation search, scoped to the domain allowlist.
``fetch_page(url)``
    Retrieve and clean one page. **Allowlist-enforced** -- see
    :mod:`src.fetch`, which is where the SSRF guards live.

Every tool returns structured JSON and reports failure as a result with
``ok=false`` rather than by raising. The consumer is an agent that must keep
going when one source is unavailable (ARCHITECTURE.md section 7).
"""

from __future__ import annotations

import logging

from mcp.server import MCPServer

from src import sources as curated
from src.config import get_settings
from src.fetch import fetch_page as _fetch_page
from src.schemas import CuratedSourcesResult, FetchResult, SearchResult
from src.search import search_docs as _search_docs

logger = logging.getLogger("curriculum-content")

server = MCPServer(
    name="curriculum-content",
    title="Curriculum Content",
    version="0.1.0",
    instructions=(
        "Retrieval tools for building a grounded technical curriculum. Call "
        "list_curated_sources first to find authoritative documentation roots for a "
        "topic, search_docs to narrow within them, and fetch_page to read one. "
        "fetch_page only retrieves allowlisted documentation domains; a refusal is "
        "expected for anything else and is not an error worth retrying."
    ),
)


@server.tool()
def list_curated_sources(topic: str) -> CuratedSourcesResult:
    """List known-good documentation roots for a technical topic.

    Args:
        topic: A technical topic, e.g. "Python closures" or "PostgreSQL indexing".

    Returns the matching curated sources. When nothing matches, ``fallback`` is
    true and the returned sources are general-purpose -- do not treat those as
    topic-specific grounding.
    """
    result = curated.list_curated_sources(topic)
    logger.info(
        "list_curated_sources topic=%r sources=%d fallback=%s",
        topic,
        len(result.sources),
        result.fallback,
    )
    return result


@server.tool()
async def search_docs(topic: str, query: str) -> SearchResult:
    """Search documentation for a query, scoped to the domain allowlist.

    Args:
        topic: The overall topic being studied, used to scope the search.
        query: What to look for within that topic.

    Results from an external search provider are filtered against
    MCP_ALLOWED_DOMAINS before being returned; ``filtered_out`` counts what was
    dropped.
    """
    result = await _search_docs(topic, query)
    logger.info(
        "search_docs topic=%r query=%r backend=%s hits=%d filtered=%d",
        topic,
        query,
        result.backend,
        len(result.hits),
        result.filtered_out,
    )
    return result


@server.tool()
async def fetch_page(url: str) -> FetchResult:
    """Retrieve one allowlisted documentation page as cleaned text.

    Args:
        url: An http(s) URL on a domain in MCP_ALLOWED_DOMAINS.

    The allowlist is enforced, redirects are followed manually and re-checked at
    every hop, and hosts resolving to private or loopback addresses are refused.
    A refusal returns ``ok=false`` with an ``error_code``; it is not retryable
    and the caller should move on to its next source.
    """
    try:
        result = await _fetch_page(url)
    except Exception as exc:
        # An unexpected failure -- a parser choking on a malformed page, say --
        # must come back as a result the Architect can skip, not as a protocol
        # error. Raising here surfaces to the caller as an opaque "tool failed"
        # with no URL and no reason, which is exactly what you cannot debug.
        logger.exception("fetch_page crashed url=%r", url)
        return FetchResult(
            ok=False,
            url=url,
            error_code="fetch_crashed",
            reason=f"{type(exc).__name__}: {exc}",
        )

    if result.ok:
        logger.info("fetch_page url=%r chars=%d", url, result.char_count)
    else:
        logger.warning("fetch_page refused url=%r code=%s", url, result.error_code)
    return result


def main() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    )
    logger.info(
        "curriculum-content listening on http://%s:%d%s (%d allowlisted domains)",
        settings.mcp_server_host,
        settings.mcp_server_port,
        settings.mcp_server_path,
        len(settings.allowed_domains),
    )
    server.run(
        transport="streamable-http",
        host=settings.mcp_server_host,
        port=settings.mcp_server_port,
        streamable_http_path=settings.mcp_server_path,
    )


if __name__ == "__main__":
    main()
