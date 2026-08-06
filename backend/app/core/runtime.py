"""Event-loop setup.

On Windows, asyncio defaults to :class:`ProactorEventLoop`, and psycopg's async
mode refuses to run on it -- it needs a selector-based loop. Every entry point
that opens an async database connection has to apply this before a loop is
created: the FastAPI server, Alembic, the test suite, and any script.

Calling this after the loop is already running does nothing useful, which is
why ``python -m app`` exists as the server entry point rather than invoking
uvicorn directly on Windows.

No-op everywhere except Windows.
"""

from __future__ import annotations

import asyncio
import sys


def configure_event_loop_policy() -> None:
    """Install a psycopg-compatible event loop policy. Safe to call repeatedly."""
    if sys.platform != "win32":
        return
    policy = asyncio.get_event_loop_policy()
    if isinstance(policy, asyncio.WindowsSelectorEventLoopPolicy):
        return
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def run(coro: object) -> object:
    """``asyncio.run`` with the policy applied first."""
    configure_event_loop_policy()
    return asyncio.run(coro)  # type: ignore[arg-type]
