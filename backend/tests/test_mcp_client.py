"""The MCP client, against a real in-process MCP server.

The server is built here rather than imported from ``mcp-server/``: that is a
separate process with its own dependency tree (ADR-014), and importing it would
quietly undo the separation this design is for. What is being tested is the
*backend's* half -- session ownership, the typed wrappers, and above all the
degraded path -- so a minimal server speaking the same protocol is the right
counterparty. ``mcp-server/tests/`` covers the server's own behaviour.

The transport is the SDK's in-memory one, so the tool registry, the JSON-RPC
contract and the structured-output serialisation are all real.
"""

from __future__ import annotations

import pytest
from mcp import Client
from mcp.server import MCPServer
from pydantic import BaseModel

from app.core.exceptions import McpUnavailableError
from app.mcp import McpClient


class _Sources(BaseModel):
    ok: bool = True
    topic: str = ""
    sources: list[dict] = []
    fallback: bool = False
    reason: str = ""


class _Search(BaseModel):
    ok: bool = True
    topic: str = ""
    query: str = ""
    backend: str = "curated"
    hits: list[dict] = []
    filtered_out: int = 0
    reason: str = ""


class _Fetch(BaseModel):
    ok: bool = False
    url: str = ""
    final_url: str = ""
    title: str = ""
    content: str = ""
    content_type: str = ""
    char_count: int = 0
    truncated: bool = False
    error_code: str = ""
    reason: str = ""


def build_server() -> MCPServer:
    """A stand-in for curriculum-content, with the same three tools."""
    server = MCPServer(name="curriculum-content-stub", version="0.0.1")

    @server.tool()
    def list_curated_sources(topic: str) -> _Sources:
        """Known-good documentation roots for a topic."""
        return _Sources(
            topic=topic,
            sources=[
                {
                    "url": "https://docs.python.org/3/tutorial/index.html",
                    "title": "The Python Tutorial",
                    "family": "python",
                    "description": "Official tour.",
                    "relevance": 0.9,
                }
            ],
        )

    @server.tool()
    def search_docs(topic: str, query: str) -> _Search:
        """Search documentation, allowlist-scoped."""
        return _Search(
            topic=topic,
            query=query,
            hits=[
                {
                    "url": "https://docs.python.org/3/reference/index.html",
                    "title": "Language Reference",
                    "snippet": "Execution model.",
                    "relevance": 0.7,
                }
            ],
        )

    @server.tool()
    def fetch_page(url: str) -> _Fetch:
        """Retrieve one allowlisted page as text."""
        if "docs.python.org" not in url:
            return _Fetch(
                ok=False,
                url=url,
                error_code="domain_not_allowed",
                reason="not in MCP_ALLOWED_DOMAINS",
            )
        text = "A closure keeps a reference to its enclosing scope."
        return _Fetch(
            ok=True,
            url=url,
            final_url=url,
            title="Closures",
            content=text,
            content_type="text/html",
            char_count=len(text),
        )

    return server


@pytest.fixture
async def mcp(monkeypatch):
    """A real :class:`McpClient` pointed at an in-process server.

    Only the transport is swapped. The ownership task, the lock, the reconnect
    logic and every typed wrapper are the production ones.
    """
    from app.mcp import client as client_module

    server = build_server()
    monkeypatch.setattr(client_module, "Client", lambda url, **kwargs: Client(server), raising=True)

    instance = McpClient(url="memory://curriculum-content", enabled=True)
    await instance.start()
    yield instance
    await instance.stop()


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


async def test_the_client_connects_and_stays_connected(mcp) -> None:
    assert mcp.available is True


async def test_list_curated_sources_is_parsed_into_the_contract(mcp) -> None:
    result = await mcp.list_curated_sources("Python closures")

    assert result.ok is True
    assert result.sources[0].url.startswith("https://docs.python.org")
    assert result.sources[0].relevance == 0.9


async def test_search_docs_is_parsed_into_the_contract(mcp) -> None:
    result = await mcp.search_docs("Python", "execution model")

    assert result.ok is True
    assert result.hits[0].title == "Language Reference"


async def test_fetch_page_is_parsed_into_the_contract(mcp) -> None:
    result = await mcp.fetch_page("https://docs.python.org/3/closures.html")

    assert result.ok is True
    assert "enclosing scope" in result.content


async def test_a_refused_fetch_is_a_result_the_caller_can_branch_on(mcp) -> None:
    """Not an exception. The Architect skips the source and keeps going."""
    result = await mcp.fetch_page("https://evil.example.com/payload")

    assert result.ok is False
    assert result.error_code == "domain_not_allowed"


async def test_the_session_is_shared_across_calls(mcp) -> None:
    """ARCHITECTURE.md section 6: one session, not one per request.

    Ten calls must not build ten sessions -- that is the connection storm the
    lifespan wiring exists to avoid.
    """
    first = mcp._session
    for _ in range(10):
        await mcp.list_curated_sources("Python")

    assert mcp._session is first


# ---------------------------------------------------------------------------
# The degraded path -- ADR-011
# ---------------------------------------------------------------------------


async def test_calling_before_start_raises_rather_than_lazily_connecting() -> None:
    """A session opened outside the lifespan would never be closed with it."""
    client = McpClient(url="http://127.0.0.1:1/mcp", enabled=True)

    with pytest.raises(McpUnavailableError):
        await client.list_curated_sources("Python")


async def test_a_disabled_client_refuses_immediately() -> None:
    """MCP_ENABLED=false is a supported configuration, not a broken one.

    It must fail fast rather than spending the connect timeout, because the
    Architect handles the refusal by generating ungrounded.
    """
    client = McpClient(url="http://127.0.0.1:1/mcp", enabled=False)
    await client.start()

    assert client.available is False
    with pytest.raises(McpUnavailableError) as exc_info:
        await client.fetch_page("https://docs.python.org/3/")
    assert "disabled" in str(exc_info.value)

    await client.stop()


async def test_an_unreachable_server_does_not_block_startup(settings_env) -> None:
    """Startup must not fail because a separate process is down.

    Port 1 is reliably closed, so this exercises the real connect failure and
    the real backoff, not a mock of them.
    """
    settings_env(mcp_connect_timeout_seconds=1, mcp_reconnect_backoff_seconds=1)
    client = McpClient(url="http://127.0.0.1:1/mcp", enabled=True, connect_timeout=1.0)

    await client.start()
    assert client.available is False

    with pytest.raises(McpUnavailableError):
        await client.list_curated_sources("Python")

    await client.stop()


async def test_stopping_a_client_that_never_connected_is_clean(settings_env) -> None:
    settings_env(mcp_connect_timeout_seconds=1, mcp_reconnect_backoff_seconds=1)
    client = McpClient(url="http://127.0.0.1:1/mcp", enabled=True, connect_timeout=1.0)

    await client.start()
    await client.stop()

    assert client.available is False


async def test_a_failed_call_recycles_the_session(mcp, monkeypatch) -> None:
    """A server that restarted under us must not poison every later call.

    The owner task rebuilds the session, so the next call gets a live one.
    """
    session = mcp._session

    async def explode(*args, **kwargs):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(session, "call_tool", explode)

    with pytest.raises(McpUnavailableError):
        await mcp.list_curated_sources("Python")

    # The owner was asked to tear the session down and build a new one.
    assert mcp._recycle.is_set() or mcp._session is not session
