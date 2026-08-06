"""Configuration for the curriculum-content server.

Reads the same repository-root ``.env`` the backend reads, so the domain
allowlist has exactly one definition. Two copies of an allowlist is two
allowlists, and the one that drifts is the one that gets exploited.

This process is standalone (ADR-014) and must not import anything from
``backend/``.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# mcp-server/src/config.py -> mcp-server/src -> mcp-server -> repo root
REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPO_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    log_level: str = "INFO"

    mcp_server_host: str = "127.0.0.1"
    mcp_server_port: int = 8090
    #: Mount path for the streamable-HTTP transport. Must agree with the path
    #: component of MCP_SERVER_URL on the backend side.
    mcp_server_path: str = "/mcp"

    #: The security boundary. ``fetch_page`` refuses everything not covered by
    #: this list; see ``src/fetch.py`` for what "covered" means precisely.
    mcp_allowed_domains: str = (
        "docs.python.org,peps.python.org,developer.mozilla.org,react.dev,"
        "www.postgresql.org,nodejs.org,www.typescriptlang.org,docs.docker.com,"
        "git-scm.com,doc.rust-lang.org,go.dev,fastapi.tiangolo.com,"
        "docs.djangoproject.com,flask.palletsprojects.com,docs.sqlalchemy.org,"
        "kubernetes.io,redis.io,www.rfc-editor.org,docs.pydantic.dev,numpy.org,"
        "pandas.pydata.org,scikit-learn.org,docs.pytest.org,en.cppreference.com,"
        "kafka.apache.org,graphql.org,www.sqlite.org,vuejs.org,tailwindcss.com,"
        "expressjs.com,man7.org,developer.hashicorp.com"
    )

    mcp_fetch_timeout_seconds: float = 20.0
    #: Hard cap on a fetched body. A documentation page is tens of kilobytes;
    #: anything past this is a tarball, a redirect loop, or an attack.
    mcp_max_page_bytes: int = 2_000_000
    mcp_max_redirects: int = 3
    #: Characters of cleaned text returned per page. The Architect reads these
    #: through a model context window, so unbounded text is not useful anyway.
    mcp_max_page_chars: int = 40_000

    #: '' (the built-in curated index) | 'tavily' | 'brave'. The external
    #: backends still have every result filtered through the allowlist.
    search_provider: str = ""
    search_api_key: str = ""
    search_timeout_seconds: float = 15.0

    @field_validator("mcp_server_path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("MCP_SERVER_PATH must start with '/'")
        return value.rstrip("/") or "/"

    @property
    def allowed_domains(self) -> tuple[str, ...]:
        return tuple(
            d.strip().lower().rstrip(".") for d in self.mcp_allowed_domains.split(",") if d.strip()
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
