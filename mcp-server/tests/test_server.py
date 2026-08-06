"""The three tools, exercised through a real MCP client.

Uses the SDK's in-memory transport, so the tool registry, argument coercion and
structured-output serialisation are all real -- only the socket is absent. A
tool whose signature or return type does not survive the protocol fails here
rather than at the first call from the backend.

``Client`` is entered inside each test rather than in a fixture on purpose. Its
context manager holds anyio cancel scopes, and anyio requires a scope to be
exited by the task that entered it; a pytest-asyncio async-generator fixture
does not guarantee that. The same constraint is why the backend owns its
long-lived session from a dedicated task -- see ``backend/app/mcp/client.py``.
"""

from __future__ import annotations

import httpx
from mcp import Client

from src.server import server


async def test_all_three_tools_are_advertised() -> None:
    async with Client(server) as client:
        listed = await client.list_tools()

    names = {tool.name for tool in listed.tools}
    assert names == {"list_curated_sources", "search_docs", "fetch_page"}

    # The descriptions are what an MCP client shows a human, and what a model
    # reads when this server is attached to an agent. They must not be empty.
    assert all(tool.description for tool in listed.tools)


async def test_list_curated_sources_returns_structured_content() -> None:
    async with Client(server) as client:
        result = await client.call_tool("list_curated_sources", {"topic": "Python closures"})

    assert result.is_error is not True
    payload = result.structured_content
    assert payload is not None
    assert payload["ok"] is True
    assert payload["fallback"] is False
    assert any("docs.python.org" in source["url"] for source in payload["sources"])


async def test_search_docs_returns_structured_content() -> None:
    async with Client(server) as client:
        result = await client.call_tool("search_docs", {"topic": "PostgreSQL", "query": "indexes"})

    payload = result.structured_content
    assert payload is not None
    assert payload["ok"] is True
    assert payload["backend"] == "curated"
    assert payload["hits"]


async def test_fetch_page_refuses_a_blocked_domain_over_the_protocol() -> None:
    """The SSRF guard has to survive the transport, not just the unit test.

    A refusal must come back as a *result* the caller can branch on, not as a
    protocol error, because the Architect is expected to skip the source and
    keep going.
    """
    async with Client(server) as client:
        result = await client.call_tool(
            "fetch_page", {"url": "http://169.254.169.254/latest/meta-data/"}
        )

    assert result.is_error is not True
    payload = result.structured_content
    assert payload is not None
    assert payload["ok"] is False
    assert payload["error_code"] == "domain_not_allowed"


async def test_fetch_page_returns_cleaned_text_over_the_protocol(monkeypatch) -> None:
    from src import fetch

    async def fake_resolve(host: str) -> tuple[str, ...]:
        return ("151.101.1.223",)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            html=(
                "<html><head><title>Scope</title></head><body><main>"
                "<p>Names resolve through Local, Enclosing, Global and Builtin scopes.</p>"
                "</main></body></html>"
            ),
        )

    original = fetch.fetch_page

    async def patched(url: str, *, client: httpx.AsyncClient | None = None):
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=False
        ) as mocked:
            return await original(url, client=mocked)

    monkeypatch.setattr(fetch, "resolve_host", fake_resolve)
    monkeypatch.setattr("src.server._fetch_page", patched)

    async with Client(server) as client:
        result = await client.call_tool(
            "fetch_page", {"url": "https://docs.python.org/3/scope.html"}
        )

    payload = result.structured_content
    assert payload is not None
    assert payload["ok"] is True
    assert payload["title"] == "Scope"
    assert "Local, Enclosing" in payload["content"]
