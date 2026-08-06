"""The long-lived MCP client session.

ARCHITECTURE.md section 6 requires the session to be created in FastAPI's
``lifespan`` and shared across requests -- one per request would be a connection
storm against a server whose whole job is to be slow (it fetches web pages).

**Why a dedicated owner task, and not just an ``AsyncExitStack`` in the
lifespan.** ``mcp.Client`` is an async context manager holding anyio cancel
scopes, and anyio requires a cancel scope to be exited by the *same task* that
entered it. Entering it in the lifespan and exiting it anywhere else -- a
shutdown hook, a reconnect triggered by a request, a test fixture -- raises
``Attempted to exit cancel scope in a different task``. So one task owns the
session for its whole life: it connects, publishes the handle, waits, and
disconnects. Everyone else only ever calls ``call_tool`` on the published
handle, which is safe from any task.

**Failure is normal here** (ADR-011). The MCP server is a separate process that
may be down, restarting, or slow. So:

* startup never blocks on it and never fails because of it
* a lost connection triggers a reconnect with exponential backoff
* a call made while disconnected waits a *short*, bounded time and then raises
  :class:`McpUnavailableError`, which the Architect turns into ungrounded
  generation with ``curriculum_status='degraded'``

The one thing this module will not do is pretend. If sources could not be
retrieved, the caller finds out.
"""

from __future__ import annotations

import asyncio
from typing import Any

from mcp import Client

from app.core.config import get_settings
from app.core.exceptions import McpToolError, McpUnavailableError
from app.core.logging import get_logger
from app.schemas.mcp import CuratedSourcesResult, FetchResult, SearchResult

logger = get_logger(__name__)


class McpClient:
    """A reconnecting, shared MCP session over streamable HTTP."""

    def __init__(
        self,
        url: str | None = None,
        *,
        enabled: bool | None = None,
        request_timeout: float | None = None,
        connect_timeout: float | None = None,
    ) -> None:
        settings = get_settings()
        self.url = url or settings.mcp_server_url
        self.enabled = settings.mcp_enabled if enabled is None else enabled
        self.request_timeout = request_timeout or settings.mcp_request_timeout_seconds
        self.connect_timeout = connect_timeout or settings.mcp_connect_timeout_seconds

        self._owner: asyncio.Task[None] | None = None
        self._session: Client | None = None
        self._connected = asyncio.Event()
        #: Set to ask the owner task to tear the session down -- either to
        #: reconnect (after a failed call) or to stop for good.
        self._recycle = asyncio.Event()
        self._stopping = False
        # MCP requests are multiplexed over one session; serialising them keeps
        # ordering obvious and matches how the Architect actually uses it
        # (a short burst of fetches, rarely, behind a per-topic cache).
        self._lock = asyncio.Lock()
        self._last_error: str | None = None

    # -- lifecycle ----------------------------------------------------------

    async def start(self) -> None:
        """Begin connecting. Returns quickly whether or not it succeeded."""
        if not self.enabled:
            logger.info("mcp disabled by configuration; grounding will degrade", url=self.url)
            return
        if self._owner is not None:
            return

        self._stopping = False
        self._recycle.clear()
        self._owner = asyncio.create_task(self._run(), name="mcp-session-owner")

        # Give the first connection a moment so that a healthy setup logs
        # "connected" at startup rather than at the first curriculum request.
        # Timing out here is not an error -- the owner keeps retrying.
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=self.connect_timeout)
        except TimeoutError:
            logger.warning(
                "mcp not connected at startup; continuing and retrying in the background",
                url=self.url,
                error=self._last_error,
            )

    async def stop(self) -> None:
        self._stopping = True
        self._recycle.set()
        owner, self._owner = self._owner, None
        if owner is not None:
            try:
                await asyncio.wait_for(owner, timeout=10)
            except (TimeoutError, asyncio.CancelledError):
                owner.cancel()
        self._connected.clear()
        self._session = None

    async def _run(self) -> None:
        """Own one session at a time, for as long as the app is up.

        Connect and disconnect both happen here, in this task, which is the
        whole reason this method exists -- see the module docstring.
        """
        settings = get_settings()
        backoff = settings.mcp_reconnect_backoff_seconds

        while not self._stopping:
            self._recycle.clear()
            client = Client(self.url, read_timeout_seconds=self.request_timeout)

            try:
                session = await asyncio.wait_for(client.__aenter__(), timeout=self.connect_timeout)
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "mcp connect failed; retrying",
                    url=self.url,
                    error=self._last_error,
                    retry_in=backoff,
                )
                if await self._sleep_unless_stopping(backoff):
                    break
                backoff = min(backoff * 2, settings.mcp_reconnect_max_backoff_seconds)
                continue

            backoff = settings.mcp_reconnect_backoff_seconds
            self._last_error = None
            self._session = session
            self._connected.set()
            logger.info("mcp connected", url=self.url, server=_server_name(session))

            await self._recycle.wait()

            self._connected.clear()
            self._session = None
            try:
                await client.__aexit__(None, None, None)
            except Exception as exc:
                # A session that is already gone cannot be closed cleanly, and
                # complaining about it would be noise on every reconnect.
                logger.debug("mcp session close failed", error=str(exc))

        logger.info("mcp session owner stopped", url=self.url)

    async def _sleep_unless_stopping(self, seconds: float) -> bool:
        """Sleep, cutting it short if a stop is requested. True means stop."""
        try:
            await asyncio.wait_for(self._recycle.wait(), timeout=seconds)
        except TimeoutError:
            return False
        return self._stopping

    # -- calls --------------------------------------------------------------

    @property
    def available(self) -> bool:
        return self.enabled and self._connected.is_set()

    async def _session_or_fail(self) -> Client:
        if not self.enabled:
            raise McpUnavailableError("MCP is disabled (MCP_ENABLED=false)", url=self.url)
        if self._owner is None:
            raise McpUnavailableError(
                "MCP client was never started; it is started in the FastAPI lifespan",
                url=self.url,
            )
        try:
            await asyncio.wait_for(self._connected.wait(), timeout=self.connect_timeout)
        except TimeoutError:
            raise McpUnavailableError(
                f"curriculum-content is not reachable at {self.url}",
                url=self.url,
                last_error=self._last_error,
            ) from None

        session = self._session
        if session is None:  # lost between the wait and the read
            raise McpUnavailableError("MCP session went away", url=self.url)
        return session

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Call one tool and return its structured payload."""
        session = await self._session_or_fail()

        async with self._lock:
            try:
                result = await session.call_tool(tool, arguments)
            except Exception as exc:
                # Assume the session is poisoned rather than the tool. Asking
                # the owner to rebuild it costs one reconnect and fixes the
                # case where the server restarted under us.
                self._recycle.set()
                logger.warning("mcp call failed; recycling session", tool=tool, error=str(exc))
                raise McpUnavailableError(
                    f"MCP tool {tool!r} failed: {exc}", tool=tool, url=self.url
                ) from exc

        if result.is_error:
            raise McpToolError(f"MCP tool {tool!r} returned an error", tool=tool)

        payload = result.structured_content
        if payload is None:
            raise McpToolError(f"MCP tool {tool!r} returned no structured content", tool=tool)
        # The SDK types this loosely; the shape is enforced by the Pydantic
        # models in app.schemas.mcp, one layer up.
        return dict(payload)

    # -- typed wrappers -----------------------------------------------------

    async def list_curated_sources(self, topic: str) -> CuratedSourcesResult:
        return CuratedSourcesResult.model_validate(
            await self.call("list_curated_sources", {"topic": topic})
        )

    async def search_docs(self, topic: str, query: str) -> SearchResult:
        return SearchResult.model_validate(
            await self.call("search_docs", {"topic": topic, "query": query})
        )

    async def fetch_page(self, url: str) -> FetchResult:
        return FetchResult.model_validate(await self.call("fetch_page", {"url": url}))


def _server_name(session: Client) -> str:
    info = getattr(session, "server_info", None)
    return str(getattr(info, "name", "")) if info is not None else ""


# ---------------------------------------------------------------------------
# Process-wide instance, owned by the lifespan
# ---------------------------------------------------------------------------

_client: McpClient | None = None


def get_mcp_client() -> McpClient:
    """Return the shared client, creating it if the lifespan has not yet run.

    Unlike the checkpointer, this does not raise when unstarted: an unstarted
    MCP client degrades to ungrounded generation, which is a designed path
    (ADR-011), whereas an unstarted checkpointer would silently discard state.
    """
    global _client
    if _client is None:
        _client = McpClient()
    return _client


def set_mcp_client(client: McpClient | None) -> None:
    """Install a client explicitly. Used by tests and the measurement script."""
    global _client
    _client = client


async def open_mcp_client() -> McpClient:
    client = get_mcp_client()
    await client.start()
    return client


async def close_mcp_client() -> None:
    global _client
    if _client is not None:
        await _client.stop()
    _client = None
