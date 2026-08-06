"""Shared test fixtures.

Tests run against a real Postgres (``alo_test``), created and migrated once per
session. Using the real database rather than SQLite is not gold-plating: the
schema depends on pgvector, JSONB and ``gen_random_uuid()``, and the whole
point of the stage is that the Postgres checkpointer works. A test suite that
avoided Postgres would not be testing what this stage claims.

The LLM is stubbed via the ``stub`` provider, so the router, the repair loop
and the graph are all real code and only the network is replaced.

MCP is **disabled by default** here. Leaving it on would have every test spend
MCP_CONNECT_TIMEOUT_SECONDS discovering that no curriculum-content server is
running, and then retry on a backoff for the rest of the run. Tests that care
about MCP install their own in-memory server -- see ``tests/test_mcp_client.py``
-- which is a better test anyway, because it exercises the real protocol.
"""

from __future__ import annotations

import json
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
    # See the module docstring. Tests that want MCP install their own.
    os.environ["MCP_ENABLED"] = "false"
    os.environ["EMBEDDING_PROVIDER"] = "hashing"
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


@pytest.fixture
def settings_env(monkeypatch):
    """Override settings by environment, clearing the cache around the test."""
    from app.core.config import get_settings

    def apply(**values: object) -> None:
        for key, value in values.items():
            monkeypatch.setenv(key.upper(), str(value))
        get_settings.cache_clear()

    yield apply
    get_settings.cache_clear()


@pytest.fixture
def no_diagnostic(settings_env):
    """Skip diagnostic probing.

    Used by tests about the teach/assess/track loop, so they are not also
    testing the diagnostic. The diagnostic has its own tests.
    """
    settings_env(diagnostic_enabled="false")


# ---------------------------------------------------------------------------
# Scripting the agents
# ---------------------------------------------------------------------------

#: A valid six-concept DAG, used wherever a test needs the Architect to have
#: succeeded. Two branches off one entry concept, so it exercises a real graph
#: rather than a chain: the Planner's ordering and the Diagnostician's
#: prerequisite inference both become trivial on a straight line.
#:
#:     function-basics ─┬─► variable-scope ─► closures ─► decorators
#:                      └─► generators ─────► context-managers
STUB_CURRICULUM = {
    "topic": "Python closures",
    "rationale": "Scope before closures; closures before decorators.",
    "concepts": [
        {
            "slug": "function-basics",
            "title": "Defining and Calling Functions",
            "summary": "How def binds arguments to parameters and returns a value.",
            "objectives": ["Define a function", "Predict what a call evaluates to"],
            "difficulty": 1,
            "prerequisite_slugs": [],
            "source_citations": [
                {"url": "https://docs.python.org/3/tutorial/index.html", "title": "Tutorial"}
            ],
        },
        {
            "slug": "variable-scope",
            "title": "Variable Scope and the LEGB Rule",
            "summary": "How Python resolves a name through Local, Enclosing, Global, Builtin.",
            "objectives": ["Resolve a name using LEGB"],
            "difficulty": 2,
            "prerequisite_slugs": ["function-basics"],
            "source_citations": [
                {"url": "https://docs.python.org/3/tutorial/index.html", "title": "Tutorial"}
            ],
        },
        {
            "slug": "generators",
            "title": "Generators and Lazy Evaluation",
            "summary": "How yield suspends a function and resumes it later.",
            "objectives": ["Explain what yield does to a call"],
            "difficulty": 3,
            "prerequisite_slugs": ["function-basics"],
            "source_citations": [],
        },
        {
            "slug": "closures",
            "title": "Closures and Captured Variables",
            "summary": "How a nested function keeps access to its enclosing scope.",
            "objectives": ["Explain what a closure captures, and when"],
            "difficulty": 3,
            "prerequisite_slugs": ["variable-scope"],
            "source_citations": [
                {"url": "https://docs.python.org/3/tutorial/index.html", "title": "Tutorial"}
            ],
        },
        {
            "slug": "context-managers",
            "title": "Context Managers",
            "summary": "How with guarantees setup and teardown around a block.",
            "objectives": ["Write a context manager"],
            "difficulty": 4,
            "prerequisite_slugs": ["generators"],
            "source_citations": [],
        },
        {
            "slug": "decorators",
            "title": "Decorators",
            "summary": "How a decorator wraps a function using a closure.",
            "objectives": ["Write a decorator that preserves the signature"],
            "difficulty": 4,
            "prerequisite_slugs": ["closures"],
            "source_citations": [],
        },
    ],
}

#: The topological order the validator assigns to STUB_CURRICULUM.
STUB_ORDER = [
    "function-basics",
    "variable-scope",
    "generators",
    "closures",
    "context-managers",
    "decorators",
]

STUB_LESSON = "A closure keeps a reference to the scope it was defined in."


def script_agents(
    router,
    *,
    correct: bool = True,
    curriculum: dict | None = None,
    diagnostic_score: float = 0.0,
) -> None:
    """Wire the stub provider to behave like every agent at once.

    Dispatches on text unique to each agent's system prompt, so the *real*
    prompts, the real router and the real repair loop all run -- a wiring
    mistake still fails the test, which is the whole point of ADR-022.
    """
    score = 1.0 if correct else 0.1

    def respond(request):
        prompt = request.prompt

        if "curriculum architect" in prompt:
            return json.dumps(curriculum if curriculum is not None else STUB_CURRICULUM)

        if "diagnostic questions" in prompt:
            return json.dumps(
                {
                    "question": "What does a closure capture, and when?",
                    "reference_answer": "The enclosing scope, by reference, at call time.",
                }
            )

        if "already knows a concept" in prompt:
            return json.dumps(
                {
                    "score": diagnostic_score,
                    "confidence": 0.8,
                    "rationale": "Baseline probe.",
                }
            )

        if "assessment questions" in prompt:
            return json.dumps(
                {
                    "prompt": "What does a closure capture?",
                    "kind": "conceptual",
                    "difficulty": 3,
                    "criteria": [
                        {"name": "accuracy", "description": "names the variable", "weight": 1.0}
                    ],
                    "reference_answer": "The enclosing scope's variables, by reference.",
                }
            )

        if "grade a learner" in prompt:
            return json.dumps(
                {
                    "score": score,
                    "is_correct": correct,
                    "feedback": "Good." if correct else "Not quite.",
                    "misconception": None
                    if correct
                    else {
                        "label": "closures capture by value",
                        "description": "Believes the value is copied at definition time.",
                        "evidence": "said it copies",
                    },
                }
            )

        return STUB_LESSON

    router.stub.set_default(respond)
