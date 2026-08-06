"""Langfuse tracing.

Wired in from the first model call rather than retrofitted, because the numbers
this produces -- repair-retry counts, degradation counts, per-node latency --
are the ones ARCHITECTURE.md section 8 expects to report, and they cannot be
reconstructed after the fact.

Two properties matter more than completeness:

* **Never fails the caller.** Observability that can break a tutoring session
  is worse than no observability. Every entry point swallows its own errors.
* **Ambient.** The current trace and span live in :mod:`contextvars`, so a
  graph node does not thread a tracer through its call signature to record a
  generation three layers down.

Pinned to the Langfuse v2 SDK to match the single-container server in
infra/docker-compose.yml (ADR-023).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_client: Any | None = None
_client_ready = False

_current_trace: ContextVar[Any | None] = ContextVar("langfuse_trace", default=None)
_current_span: ContextVar[Any | None] = ContextVar("langfuse_span", default=None)


def get_client() -> Any | None:
    """Return the Langfuse client, or ``None`` when tracing is off.

    Constructed lazily so importing this module never opens a connection, and
    so a misconfigured Langfuse degrades to "no tracing" instead of blocking
    startup.
    """
    global _client, _client_ready
    if _client_ready:
        return _client

    _client_ready = True
    settings = get_settings()
    if not settings.tracing_enabled:
        logger.debug("tracing disabled", langfuse_enabled=settings.langfuse_enabled)
        _client = None
        return None

    try:
        from langfuse import Langfuse

        _client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            host=settings.langfuse_host,
        )
        logger.info("tracing enabled", host=settings.langfuse_host)
    except Exception as exc:
        logger.warning("langfuse init failed; continuing untraced", error=str(exc))
        _client = None
    return _client


def reset_client() -> None:
    """Drop the cached client. For tests that flip configuration."""
    global _client, _client_ready
    _client = None
    _client_ready = False


@contextmanager
def trace_session(
    name: str,
    *,
    session_id: str | None = None,
    user_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    tags: list[str] | None = None,
) -> Iterator[Any | None]:
    """One trace per tutoring session (ARCHITECTURE.md section 8)."""
    client = get_client()
    if client is None:
        yield None
        return

    trace = None
    try:
        trace = client.trace(
            name=name,
            session_id=session_id,
            user_id=user_id,
            metadata=metadata or {},
            tags=tags or [],
        )
    except Exception as exc:
        logger.warning("langfuse trace failed", error=str(exc))
        yield None
        return

    token = _current_trace.set(trace)
    try:
        yield trace
    finally:
        _current_trace.reset(token)
        try:
            client.flush()
        except Exception as exc:
            logger.debug("langfuse flush failed", error=str(exc))


@contextmanager
def trace_span(
    name: str,
    *,
    input: Any = None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[Any | None]:
    """One span per graph node.

    Yields a handle whose ``.update(output=...)`` records the node's result;
    when tracing is off the handle is ``None`` and callers skip it.
    """
    parent = _current_span.get() or _current_trace.get()
    if parent is None:
        yield None
        return

    span = None
    try:
        span = parent.span(name=name, input=input, metadata=metadata or {})
    except Exception as exc:
        logger.debug("langfuse span failed", error=str(exc), span=name)
        yield None
        return

    token = _current_span.set(span)
    try:
        yield span
    except Exception as exc:
        _safe(span.update, level="ERROR", status_message=str(exc))
        raise
    finally:
        _current_span.reset(token)
        _safe(span.end)


class GenerationHandle:
    """Records one model call. A no-op when tracing is disabled."""

    __slots__ = ("_generation", "_started")

    def __init__(self, generation: Any | None) -> None:
        self._generation = generation
        self._started = time.perf_counter()

    @property
    def latency_ms(self) -> int:
        return int((time.perf_counter() - self._started) * 1000)

    def end(
        self,
        *,
        output: Any = None,
        prompt_tokens: int | None = None,
        completion_tokens: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._generation is None:
            return
        usage: dict[str, Any] = {}
        if prompt_tokens is not None:
            usage["input"] = prompt_tokens
        if completion_tokens is not None:
            usage["output"] = completion_tokens
        _safe(
            self._generation.end,
            output=output,
            usage=usage or None,
            metadata=metadata or {},
        )

    def fail(self, error: str, *, metadata: dict[str, Any] | None = None) -> None:
        if self._generation is None:
            return
        _safe(
            self._generation.end,
            level="ERROR",
            status_message=error,
            metadata=metadata or {},
        )


def start_generation(
    name: str,
    *,
    model: str,
    provider: str,
    input: Any = None,
    metadata: dict[str, Any] | None = None,
) -> GenerationHandle:
    parent = _current_span.get() or _current_trace.get()
    if parent is None:
        return GenerationHandle(None)
    try:
        generation = parent.generation(
            name=name,
            model=model,
            input=input,
            metadata={"provider": provider, **(metadata or {})},
        )
    except Exception as exc:
        logger.debug("langfuse generation failed", error=str(exc), generation=name)
        return GenerationHandle(None)
    return GenerationHandle(generation)


def record_event(name: str, **metadata: Any) -> None:
    """Record a point-in-time event on the current span or trace.

    Used for the things worth counting later: repair retries, fallback
    promotions, and every degradation under ADR-011.
    """
    parent = _current_span.get() or _current_trace.get()
    if parent is None:
        return
    _safe(parent.event, name=name, metadata=metadata)


def flush() -> None:
    client = get_client()
    if client is not None:
        _safe(client.flush)


def _safe(fn: Any, /, **kwargs: Any) -> None:
    """Call a Langfuse method, swallowing anything it raises."""
    try:
        fn(**kwargs)
    except Exception as exc:
        logger.debug("langfuse call failed", error=str(exc))
