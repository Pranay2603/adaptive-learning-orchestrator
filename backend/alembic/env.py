"""Alembic environment.

Two things here are load-bearing:

1. The connection URL comes from ``app.core.config``, never from alembic.ini,
   so there is one source of truth and no credentials in a committed file.

2. :func:`include_object` hides the LangGraph checkpointer's tables from
   autogenerate. Those tables live in the same database but LangGraph owns
   their schema (ADR-012). Without this filter, the first ``--autogenerate``
   run after any graph execution cheerfully emits ``DROP TABLE checkpoints``.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig
from typing import Any

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from app.core.config import get_settings
from app.core.runtime import configure_event_loop_policy
from app.db.models import Base

# Must happen before asyncio.run() below: psycopg's async mode cannot use the
# Windows default ProactorEventLoop.
configure_event_loop_policy()

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

config.set_main_option("sqlalchemy.url", get_settings().database_url)

#: Tables managed by langgraph-checkpoint-postgres, not by us.
CHECKPOINTER_TABLES = frozenset(
    {
        "checkpoints",
        "checkpoint_blobs",
        "checkpoint_writes",
        "checkpoint_migrations",
    }
)


def include_object(
    obj: Any,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: Any,
) -> bool:
    if type_ == "table" and name in CHECKPOINTER_TABLES:
        return False
    # pgvector creates its own index types; leave anything it owns alone.
    if type_ == "index" and name is not None and name.startswith("pg_vector"):
        return False
    return True


def render_item(type_: str, obj: Any, autogen_context: Any) -> Any:
    """Teach autogenerate to import pgvector.

    Without this, a migration touching a ``Vector`` column renders
    ``pgvector.sqlalchemy.vector.VECTOR(dim=768)`` and emits no matching
    import, so the file fails at execution with a NameError.
    """
    if type_ == "type" and obj.__class__.__module__.startswith("pgvector"):
        autogen_context.imports.add("import pgvector.sqlalchemy")
    # False means "use the default rendering".
    return False


def _configure(connection: Connection | None = None, url: str | None = None) -> None:
    context.configure(
        connection=connection,
        url=url,
        target_metadata=target_metadata,
        include_object=include_object,
        render_item=render_item,
        # Without this, altering a column type is silently skipped.
        compare_type=True,
        compare_server_default=True,
        # Wrap each migration in a transaction; Postgres has transactional DDL,
        # so a failed migration leaves no half-applied schema behind.
        transaction_per_migration=True,
        render_as_batch=False,
    )


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting. Used for reviewing a migration."""
    _configure(url=config.get_main_option("sqlalchemy.url"), connection=None)
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
