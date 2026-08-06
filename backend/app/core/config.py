"""Application configuration.

Every tunable value in the system arrives here, from the environment. No
secret is ever read anywhere else and nothing is hardcoded at a call site
(CLAUDE.md).

The ``.env`` file lives at the repository root rather than under ``backend/``
because the same file also configures the compose stack and, later, the MCP
server and the frontend.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# backend/app/core/config.py -> backend/app/core -> backend/app -> backend -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]

AppEnv = Literal["local", "staging", "production"]

#: The agent nodes that can be routed independently. Adding a node means adding
#: an ``LLM_ROUTE_<NAME>`` variable and a field below -- deliberately explicit,
#: so a typo in a route name is a startup failure rather than a silent default.
LlmNode = Literal[
    "architect",
    "diagnostician",
    "planner",
    "tutor",
    "assessor",
    "misconception",
    "summarizer",
    "fallback",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        # The .env is shared with the compose stack, which sets variables the
        # backend has no interest in (LANGFUSE_SALT, POSTGRES_PASSWORD, ...).
        # Ignoring extras keeps one file serving both.
        extra="ignore",
    )

    # ---- Application ----
    app_env: AppEnv = "local"
    log_level: str = "INFO"
    api_host: str = "0.0.0.0"  # noqa: S104 -- containers must bind all interfaces
    api_port: int = 8000
    frontend_origin: str = "http://localhost:3000"

    # ---- Database ----
    # SQLAlchemy DSN, async driver.
    database_url: str = "postgresql+psycopg://alo:change_me@localhost:5432/alo"
    # The LangGraph checkpointer talks to psycopg directly and rejects the
    # SQLAlchemy "+driver" form, so it needs its own plain DSN.
    checkpoint_db_url: str = "postgresql://alo:change_me@localhost:5432/alo"
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_echo: bool = False

    # ---- Auth (fields exist from M1; enforcement lands in M6) ----
    # Placeholder default so the app boots without a .env; M6 rejects it.
    jwt_secret_key: str = "change_me_use_a_long_random_value"  # noqa: S105
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 30
    refresh_token_expire_days: int = 14

    # ---- LLM providers ----
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # ---- Per-node routing, "provider:model-id" ----
    llm_route_architect: str = "openrouter:meta-llama/llama-3.3-70b-instruct:free"
    llm_route_diagnostician: str = "groq:llama-3.3-70b-versatile"
    llm_route_planner: str = "groq:llama-3.1-8b-instant"
    llm_route_tutor: str = "groq:llama-3.3-70b-versatile"
    llm_route_assessor: str = "groq:llama-3.3-70b-versatile"
    llm_route_misconception: str = "groq:llama-3.3-70b-versatile"
    llm_route_summarizer: str = "groq:llama-3.1-8b-instant"
    llm_route_fallback: str = "groq:llama-3.3-70b-versatile"

    llm_request_timeout_seconds: float = 60.0
    llm_max_tokens: int = 2048
    llm_temperature: float = 0.3

    # ---- Embeddings (used from Stage 2) ----
    embedding_provider: str = ""
    embedding_model: str = ""
    embedding_dim: int = 768

    # ---- MCP (used from Stage 2) ----
    mcp_server_url: str = "http://localhost:8090/mcp"
    mcp_server_port: int = 8090
    mcp_request_timeout_seconds: float = 30.0
    mcp_allowed_domains: str = "docs.python.org,developer.mozilla.org,react.dev,postgresql.org"
    search_api_key: str = ""

    # ---- Observability ----
    langfuse_host: str = "http://localhost:3001"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_enabled: bool = True

    # ---- Rate limiting (enforced in M6) ----
    rate_limit_per_minute: int = 60
    rate_limit_burst: int = 10

    # ---- Graph guardrails ----
    graph_recursion_limit: int = 40
    session_turn_budget: int = 25
    llm_max_repair_retries: int = 2
    #: How many times route_next may send a learner back to the same concept
    #: before the escalation guard marks it blocked (ARCHITECTURE.md section 3).
    max_remediation_attempts: int = 3

    # ---- Sandbox (M4) ----
    sandbox_enabled: bool = False
    sandbox_timeout_seconds: int = 10
    sandbox_memory_mb: int = 256

    # -- validators ---------------------------------------------------------

    @field_validator(
        "llm_route_architect",
        "llm_route_diagnostician",
        "llm_route_planner",
        "llm_route_tutor",
        "llm_route_assessor",
        "llm_route_misconception",
        "llm_route_summarizer",
        "llm_route_fallback",
    )
    @classmethod
    def _validate_route(cls, value: str) -> str:
        """Reject malformed routes at startup rather than at first token.

        Only the first colon separates provider from model, because free
        OpenRouter ids carry a ``:free`` suffix of their own.
        """
        provider, sep, model = value.partition(":")
        if not sep or not provider.strip() or not model.strip():
            raise ValueError(
                f"route {value!r} must be 'provider:model-id', e.g. 'groq:llama-3.3-70b-versatile'"
            )
        # 'stub' is a real registered provider (app.llm.providers.StubProvider)
        # that returns scripted responses without touching the network. It is
        # what the test suite and offline development route at.
        if provider not in ("groq", "openrouter", "stub"):
            raise ValueError(
                f"unknown provider {provider!r}; expected 'groq', 'openrouter' or 'stub'"
            )
        return value

    @field_validator("database_url")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        if not value.startswith("postgresql+"):
            raise ValueError(
                "DATABASE_URL must name an async driver, e.g. "
                "postgresql+psycopg://... (got a bare postgresql:// DSN)"
            )
        return value

    @field_validator("checkpoint_db_url")
    @classmethod
    def _validate_checkpoint_url(cls, value: str) -> str:
        if "+" in value.split("://", 1)[0]:
            raise ValueError(
                "CHECKPOINT_DB_URL must be a plain postgresql:// DSN -- the "
                "LangGraph checkpointer uses psycopg directly, not SQLAlchemy"
            )
        return value

    # -- derived ------------------------------------------------------------

    @property
    def is_local(self) -> bool:
        return self.app_env == "local"

    @property
    def allowed_domains(self) -> tuple[str, ...]:
        return tuple(d.strip().lower() for d in self.mcp_allowed_domains.split(",") if d.strip())

    @property
    def cors_origins(self) -> list[str]:
        return [self.frontend_origin]

    def route_for(self, node: LlmNode) -> str:
        """Return the raw ``provider:model`` spec configured for ``node``."""
        return str(getattr(self, f"llm_route_{node}"))

    @property
    def tracing_enabled(self) -> bool:
        """Langfuse needs both keys; enabled-but-unkeyed is a misconfiguration
        we treat as "off" rather than as a startup failure, so a missing key
        never blocks local work."""
        return bool(self.langfuse_enabled and self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton.

    Cached because it is read on every request and every graph node. Tests that
    need different values call ``get_settings.cache_clear()`` after patching
    the environment.
    """
    return Settings()
