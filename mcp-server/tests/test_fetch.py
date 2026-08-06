"""``fetch_page``: redirects, response limits, and refusal-as-a-result.

Driven through an ``httpx.MockTransport`` so the request pipeline, the redirect
loop and the byte cap are all real code with only the socket replaced.
"""

from __future__ import annotations

import httpx
import pytest

from src.fetch import fetch_page

PAGE = """
<html>
  <head><title>Closures - Python</title></head>
  <body>
    <nav>Skip to content | Index | Modules</nav>
    <main>
      <h1>Closures</h1>
      <p>A closure keeps a reference to its enclosing scope.</p>
      <pre>def outer():
    x = 1
    def inner():
        return x
    return inner</pre>
    </main>
    <footer>Copyright</footer>
  </body>
</html>
"""


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    """Every allowlisted host resolves to a public address, unless overridden."""
    from src import fetch

    async def fake_resolve(host: str) -> tuple[str, ...]:
        return ("151.101.1.223",)

    monkeypatch.setattr(fetch, "resolve_host", fake_resolve)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)


async def test_a_good_page_is_fetched_and_cleaned() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "docs.python.org"
        return httpx.Response(200, html=PAGE)

    async with _client(handler) as client:
        result = await fetch_page("https://docs.python.org/3/closures.html", client=client)

    assert result.ok is True
    assert result.title == "Closures - Python"
    assert "keeps a reference to its enclosing scope" in result.content
    # Navigation chrome is stripped; the code block survives, fenced.
    assert "Skip to content" not in result.content
    assert "Copyright" not in result.content
    assert "```" in result.content
    assert "def outer():" in result.content


async def test_a_blocked_domain_is_a_result_not_an_exception() -> None:
    """The Architect skips the source and carries on (ARCHITECTURE.md section 7)."""

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("a blocked domain must never reach the transport")

    async with _client(handler) as client:
        result = await fetch_page("https://evil.example.com/payload", client=client)

    assert result.ok is False
    assert result.error_code == "domain_not_allowed"
    assert "MCP_ALLOWED_DOMAINS" in result.reason


async def test_a_redirect_to_an_allowlisted_page_is_followed() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/3/old.html":
            return httpx.Response(302, headers={"location": "/3/new.html"})
        return httpx.Response(200, html=PAGE)

    async with _client(handler) as client:
        result = await fetch_page("https://docs.python.org/3/old.html", client=client)

    assert result.ok is True
    assert result.final_url == "https://docs.python.org/3/new.html"
    assert len(seen) == 2


async def test_a_redirect_off_the_allowlist_is_refused() -> None:
    """The attack this guard exists for.

    An allowlisted URL that 302s to the metadata service defeats a client with
    ``follow_redirects=True``, because the allowlist was only ever checked
    against the URL the caller supplied.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "docs.python.org":
            return httpx.Response(
                302, headers={"location": "http://169.254.169.254/latest/meta-data/"}
            )
        raise AssertionError("the redirect target must never be requested")

    async with _client(handler) as client:
        result = await fetch_page("https://docs.python.org/3/bounce.html", client=client)

    assert result.ok is False
    assert result.error_code == "domain_not_allowed"


async def test_a_redirect_loop_terminates() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/3/loop.html"})

    async with _client(handler) as client:
        result = await fetch_page("https://docs.python.org/3/loop.html", client=client)

    assert result.ok is False
    assert result.error_code == "too_many_redirects"


async def test_a_non_text_content_type_is_refused() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"MZ\x90\x00", headers={"content-type": "application/octet-stream"}
        )

    async with _client(handler) as client:
        result = await fetch_page("https://docs.python.org/3/binary", client=client)

    assert result.ok is False
    assert result.error_code == "content_type_not_allowed"


async def test_an_enormous_body_is_capped_rather_than_read_whole(monkeypatch) -> None:
    from src.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("MCP_MAX_PAGE_BYTES", "2048")
    monkeypatch.setenv("MCP_MAX_PAGE_CHARS", "500")

    def handler(request: httpx.Request) -> httpx.Response:
        body = "<html><body><main><p>" + ("padding " * 50_000) + "</p></main></body></html>"
        return httpx.Response(200, html=body)

    async with _client(handler) as client:
        result = await fetch_page("https://docs.python.org/3/huge.html", client=client)

    assert result.ok is True
    assert result.truncated is True
    assert result.char_count <= 500

    get_settings.cache_clear()


async def test_an_http_error_is_reported_not_raised() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    async with _client(handler) as client:
        result = await fetch_page("https://docs.python.org/3/missing.html", client=client)

    assert result.ok is False
    assert result.error_code == "http_error"
    assert "404" in result.reason
