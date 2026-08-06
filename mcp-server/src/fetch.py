"""Allowlisted page retrieval.

**This is the security boundary of the whole system.** ``fetch_page`` takes a
URL that ultimately originated from a language model, which means it is
attacker-influenced whenever learner-supplied text reaches a prompt. Fetching
it unconditionally is a textbook SSRF: ``http://169.254.169.254/`` reads cloud
instance credentials, ``http://localhost:5432`` probes the database, and
``file://`` reads the disk. ADR-014 makes the allowlist non-optional.

Five checks, in order, and every one of them is load-bearing:

1. **Scheme** -- ``http`` and ``https`` only. Kills ``file:``, ``gopher:``,
   ``ftp:`` and the rest.
2. **Domain** -- label-wise suffix match against ``MCP_ALLOWED_DOMAINS``.
   Label-wise matters: a naive ``endswith`` accepts
   ``docs.python.org.attacker.com``, and a naive ``in`` accepts
   ``attacker.com/?x=docs.python.org``.
3. **Address** -- the hostname is resolved and *every* returned address is
   rejected if it is loopback, private, link-local, reserved, multicast or
   unspecified. This is what stops an allowlisted name that happens to resolve
   inward, and it covers IPv4-mapped IPv6 by unwrapping it first.
4. **Redirects** -- followed manually, three hops maximum, re-running checks
   1-3 on every hop. Automatic redirect following would let an allowlisted URL
   bounce straight to the metadata service.
5. **Response** -- content type must be text-like and the body is streamed
   under a hard byte cap, so a hostile or merely enormous response cannot
   exhaust memory.

**Residual risk, stated rather than glossed over.** Between check 3 and the
connection, DNS could return a different address (a rebinding attack). Closing
that fully means connecting to the validated IP while preserving SNI and the
``Host`` header, which httpx does not expose. It is accepted here because the
domain allowlist is the primary control: exploiting the window requires already
controlling DNS for a pinned documentation domain, which is a far larger
compromise than the one this guard exists to prevent.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from dataclasses import dataclass
from urllib.parse import urlparse, urlunparse

import httpx

from src.config import get_settings
from src.extract import extract_text
from src.schemas import FetchResult

ALLOWED_SCHEMES = frozenset({"http", "https"})

#: Documentation is text. Anything else is either not what we asked for or is
#: being used to smuggle something past a text extractor.
ALLOWED_CONTENT_TYPES = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/markdown",
    "text/x-rst",
)

USER_AGENT = "adaptive-learning-orchestrator/0.1 (curriculum-content MCP server)"


class UrlRejectedError(Exception):
    """A URL failed one of the guards. Carries a stable machine code."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass(frozen=True, slots=True)
class CheckedUrl:
    url: str
    host: str
    addresses: tuple[str, ...]


# ---------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------


def is_domain_allowed(host: str, allowed: tuple[str, ...]) -> bool:
    """Label-wise suffix match.

    ``docs.python.org`` allows ``docs.python.org`` and ``a.docs.python.org``,
    and rejects ``docs.python.org.evil.com`` and ``notdocs.python.org``.
    """
    candidate = host.strip().lower().rstrip(".")
    if not candidate:
        return False
    for domain in allowed:
        if candidate == domain or candidate.endswith(f".{domain}"):
            return True
    return False


def is_public_address(raw: str) -> bool:
    """Whether an address is safe to connect to from a server process."""
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return False

    # ::ffff:127.0.0.1 is loopback wearing an IPv6 hat.
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped

    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    )


async def resolve_host(host: str) -> tuple[str, ...]:
    """Resolve every address for ``host``. Blocking call, moved off the loop."""
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None, 0, socket.SOCK_STREAM)
    except OSError as exc:
        raise UrlRejectedError("dns_failed", f"could not resolve {host!r}: {exc}") from exc

    addresses = {str(info[4][0]) for info in infos}
    if not addresses:
        raise UrlRejectedError("dns_failed", f"{host!r} resolved to no addresses")
    return tuple(sorted(addresses))


async def check_url(url: str) -> CheckedUrl:
    """Run every guard against ``url``. Raises :class:`UrlRejectedError` on refusal."""
    settings = get_settings()
    parsed = urlparse(url.strip())

    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        raise UrlRejectedError(
            "scheme_not_allowed",
            f"scheme {parsed.scheme!r} is not allowed; only http and https are fetchable",
        )

    host = (parsed.hostname or "").lower()
    if not host:
        raise UrlRejectedError("invalid_url", f"{url!r} has no hostname")

    # A bare IP can never be on a domain allowlist, and accepting one would
    # bypass the entire point of having names in the list.
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise UrlRejectedError(
            "domain_not_allowed",
            f"{host} is a literal IP address; only allowlisted domain names are fetchable",
        )

    if not is_domain_allowed(host, settings.allowed_domains):
        raise UrlRejectedError(
            "domain_not_allowed",
            f"{host} is not in MCP_ALLOWED_DOMAINS; refusing to fetch it",
        )

    addresses = await resolve_host(host)
    blocked = [a for a in addresses if not is_public_address(a)]
    if blocked:
        raise UrlRejectedError(
            "address_not_allowed",
            f"{host} resolves to a non-public address ({', '.join(blocked)}); refusing to fetch it",
        )

    # Normalised, and with any credentials or fragment stripped.
    normalized = urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.split("@")[-1],
            parsed.path or "/",
            parsed.params,
            parsed.query,
            "",
        )
    )
    return CheckedUrl(url=normalized, host=host, addresses=addresses)


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


async def _read_capped(response: httpx.Response, limit: int) -> tuple[bytes, bool]:
    """Read a streamed body, stopping at ``limit`` bytes."""
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        chunks.append(chunk)
        total += len(chunk)
        if total >= limit:
            return b"".join(chunks)[:limit], True
    return b"".join(chunks), False


async def fetch_page(url: str, *, client: httpx.AsyncClient | None = None) -> FetchResult:
    """Retrieve an allowlisted page and return it as cleaned text.

    A refusal is a *result*, not an exception: the Architect skips the source
    and continues with the rest of its list (ARCHITECTURE.md section 7). It
    fails only if it ends up with nothing at all.
    """
    settings = get_settings()
    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=settings.mcp_fetch_timeout_seconds,
            follow_redirects=False,  # see the module docstring; hops are checked
            headers={"User-Agent": USER_AGENT, "Accept": "text/html,text/plain;q=0.9"},
        )

    try:
        current = url
        for hop in range(settings.mcp_max_redirects + 1):
            try:
                checked = await check_url(current)
            except UrlRejectedError as rejected:
                return FetchResult(
                    ok=False,
                    url=url,
                    final_url=current if hop else "",
                    error_code=rejected.code,
                    reason=rejected.reason,
                )

            try:
                request = client.build_request("GET", checked.url)
                response = await client.send(request, stream=True)
            except httpx.HTTPError as exc:
                return FetchResult(
                    ok=False,
                    url=url,
                    error_code="fetch_failed",
                    reason=f"request to {checked.host} failed: {exc}",
                )

            try:
                if response.is_redirect:
                    location = response.headers.get("location", "")
                    if not location:
                        return FetchResult(
                            ok=False,
                            url=url,
                            final_url=checked.url,
                            error_code="fetch_failed",
                            reason=f"{response.status_code} redirect without a Location header",
                        )
                    # Resolved against the current URL, then re-checked from the
                    # top of the loop. A relative Location is common and fine.
                    current = str(httpx.URL(checked.url).join(location))
                    continue

                if response.status_code >= 400:
                    return FetchResult(
                        ok=False,
                        url=url,
                        final_url=checked.url,
                        error_code="http_error",
                        reason=f"{checked.host} returned HTTP {response.status_code}",
                    )

                content_type = response.headers.get("content-type", "").split(";")[0].strip()
                if content_type and content_type not in ALLOWED_CONTENT_TYPES:
                    return FetchResult(
                        ok=False,
                        url=url,
                        final_url=checked.url,
                        content_type=content_type,
                        error_code="content_type_not_allowed",
                        reason=f"{content_type!r} is not a text format this server will parse",
                    )

                body, capped = await _read_capped(response, settings.mcp_max_page_bytes)
            finally:
                await response.aclose()

            charset = response.charset_encoding or "utf-8"
            try:
                html = body.decode(charset, errors="replace")
            except LookupError:
                html = body.decode("utf-8", errors="replace")

            title, text = extract_text(html, content_type=content_type)
            truncated = capped or len(text) > settings.mcp_max_page_chars
            text = text[: settings.mcp_max_page_chars]

            return FetchResult(
                ok=True,
                url=url,
                final_url=checked.url,
                title=title,
                content=text,
                content_type=content_type or "text/html",
                char_count=len(text),
                truncated=truncated,
            )

        return FetchResult(
            ok=False,
            url=url,
            final_url=current,
            error_code="too_many_redirects",
            reason=f"exceeded {settings.mcp_max_redirects} redirects",
        )
    finally:
        if owns_client:
            await client.aclose()
