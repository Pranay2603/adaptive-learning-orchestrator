"""Shared test fixtures.

Tests run against a real Postgres (``alo_test``), created and migrated once per
session. Using the real database rather than SQLite is not gold-plating: the
schema depends on pgvector, JSONB and ``gen_random_uuid()``, and the whole
point of the stage is that the Postgres checkpointer works. A test suite that
avoided Postgres would not be testing what this stage claims.

The LLM is stubbed via the ``stub`` provider, so the router, the repair loop
and the graph are all real code and only the network is replaced.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator, Iterator

import psycopg
import pytest

from app.core.runtime import configure_event_loop_policy

# Before anything imports settings or opens a loop.
configure_event_loop_policy()

TEST_DB_NAME = "alo_test"


def _admin_dsn() -> str:
    user = os.environ.get("POSTGRES_USER", "alo")
    password = os.environ.get("POSTGRES_PASSWORD", "change_me")
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    return f"postgresql://{user}:{password}@{host}:{port}/postgres"


def _test_dsn(driver: str = "") -> str:
    user = os.environ.get("POSTGRES_USER", "alo")
    password = os.environ.get("POSTGRES_PASSWORD", "change_me")
    host = os.environ.get("POSTGRES_HOST", "localhost")
    port = os.environ.get("POSTGRES_PORT", "5432")
    scheme = f"postgresql+{driver}" if driver else "postgresql"
    return f"{scheme}://{user}:{password}@{host}:{port}/{TEST_DB_NAME}"


@pytest.fixture(scope="session", autouse=True)
def test_database() -> Iterator[None]:
    """Create and migrate ``alo_test``, and point the app at it.

    Environment variables are set before settings are first read; they take
    precedence over the repo-root ``.env``, so the developer's own database is
    never touched by a test run.
    """
    try:
        with psycopg.connect(_admin_dsn(), autocommit=True) as conn:
            exists = conn.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB_NAME,)
            ).fetchone()
            if not exists:
                conn.execute(f'CREATE DATABASE "{TEST_DB_NAME}"')
    except psycopg.OperationalError as exc:  # pragma: no cover
        pytest.skip(f"Postgres is not reachable: {exc}")

    os.environ["DATABASE_URL"] = _test_dsn("psycopg")
    os.environ["CHECKPOINT_DB_URL"] = _test_dsn()
    os.environ["APP_ENV"] = "local"
    os.environ["LANGFUSE_ENABLED"] = "false"
    os.environ["LOG_LEVEL"] = "WARNING"
    # Every node routed at the stub provider: real router, real repair loop,
    # no network.
    for node in (
        "ARCHITECT",
        "DIAGNOSTICIAN",
        "PLANNER",
        "TUTOR",
        "ASSESSOR",
        "MISCONCEPTION",
        "SUMMARIZER",
        "FALLBACK",
    ):
        os.environ[f"LLM_ROUTE_{node}"] = f"stub:{node.lower()}"

    from app.core.config import get_settings

    get_settings.cache_clear()

    from alembic.config import Config

    from alembic import command

    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", _test_dsn("psycopg"))
    command.upgrade(config, "head")

    yield

    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _reset_singletons() -> Iterator[None]:
    """Drop cached engines, routers and tracing clients between tests."""
    from app.llm import tracing
    from app.llm.router import reset_router

    reset_router()
    tracing.reset_client()
    yield
    reset_router()


@pytest.fixture
def stub_router():
    """A real :class:`LlmRouter` whose providers are all the stub."""
    from app.llm.router import LlmRouter, set_router

    router = LlmRouter()
    set_router(router)
    router.stub.reset()
    return router


@pytest.fixture
async def db() -> AsyncIterator:
    """A transactional session against the test database."""
    from app.db.session import session_scope

    async with session_scope() as session:
        yield session


@pytest.fixture
async def clean_db() -> AsyncIterator[None]:
    """Truncate application tables so a test starts from nothing.

    Checkpoint tables are truncated too: a leftover thread from a previous
    test would otherwise make a "fresh session" resume.
    """
    from sqlalchemy import text

    from app.db.session import session_scope

    async with session_scope() as session:
        await session.execute(
            text(
                "TRUNCATE learners, topics, curricula, concepts, concept_edges, "
                "concept_sources, enrollments, mastery, review_cards, misconceptions, "
                "learner_misconceptions, assessment_items, attempts, sessions "
                "RESTART IDENTITY CASCADE"
            )
        )
        # The checkpoint tables only exist once the checkpointer has run its
        # own setup, which not every test does.
        await session.execute(
            text(
                "DO $$ BEGIN "
                "  IF EXISTS (SELECT 1 FROM pg_tables WHERE tablename = 'checkpoints') THEN "
                "    TRUNCATE checkpoints, checkpoint_blobs, checkpoint_writes; "
                "  END IF; "
                "END $$;"
            )
        )
    yield


@pytest.fixture
def thread_id() -> str:
    return f"test-{uuid.uuid4()}"
