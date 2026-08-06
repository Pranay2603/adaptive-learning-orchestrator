"""The Postgres checkpointer.

This is the load-bearing component of the whole project. The claim is that a
session suspends mid-lesson and resumes days later at the same node with full
context; that claim is this module plus ``interrupt()`` in
:mod:`app.graph.nodes`, and nothing else.

Two operational details that are easy to get wrong:

* ``AsyncPostgresSaver`` requires connections in **autocommit** mode with a
  ``dict_row`` row factory. Without both, ``setup()`` and every subsequent
  write fail in ways whose error messages do not point here.
* The pool is opened once in the FastAPI lifespan and shared. Opening one per
  request would exhaust Postgres connections under any real load, and would
  also mean the checkpointer's own tables get set up repeatedly.

The tables it creates (``checkpoints``, ``checkpoint_blobs``,
``checkpoint_writes``, ``checkpoint_migrations``) live in the same database as
the application tables but are owned by LangGraph -- Alembic is told to ignore
them in ``alembic/env.py`` (ADR-012).
"""

from __future__ import annotations

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_pool: AsyncConnectionPool | None = None
_saver: AsyncPostgresSaver | None = None


async def open_checkpointer() -> AsyncPostgresSaver:
    """Open the pool and run the checkpointer's own migrations. Idempotent."""
    global _pool, _saver
    if _saver is not None:
        return _saver

    settings = get_settings()
    _pool = AsyncConnectionPool(
        conninfo=settings.checkpoint_db_url,
        min_size=1,
        max_size=settings.db_pool_size,
        # Both of these are required by AsyncPostgresSaver.
        kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        # Open explicitly below rather than in the constructor, so a database
        # that is not up yet produces a clear error here instead of a warning
        # at import time.
        open=False,
    )
    await _pool.open(wait=True, timeout=30)

    _saver = AsyncPostgresSaver(_pool)  # type: ignore[arg-type]
    # Creates the checkpoint tables if absent, and migrates them if the
    # library version moved. Safe to run on every startup.
    await _saver.setup()

    logger.info("checkpointer ready", max_size=settings.db_pool_size)
    return _saver


async def close_checkpointer() -> None:
    global _pool, _saver
    if _pool is not None:
        await _pool.close()
    _pool = None
    _saver = None
    logger.info("checkpointer closed")


def get_checkpointer() -> AsyncPostgresSaver:
    """Return the open checkpointer.

    Raises rather than lazily opening: a checkpointer created outside the
    lifespan would not be closed with it, and silently running a graph without
    durable checkpoints is precisely the failure this project cannot afford.
    """
    if _saver is None:
        raise RuntimeError(
            "checkpointer is not open; it is opened in the FastAPI lifespan. "
            "Use open_checkpointer() explicitly in scripts and tests."
        )
    return _saver
