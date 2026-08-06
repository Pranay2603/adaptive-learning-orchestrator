"""Contracts for the ``curriculum-content`` MCP tools.

These mirror ``mcp-server/src/schemas.py``. The duplication is deliberate: the
MCP server is a **separate process with its own dependency tree** (ADR-014), so
the backend importing its modules would defeat the point of it being standalone.
What crosses the boundary is JSON on a wire, and both sides validating it
against their own declared shape is how a wire protocol is supposed to work.

Two consequences worth stating:

* The models here are **tolerant of extra fields**, unlike the strict agent
  contracts in :mod:`app.schemas.agents`. A newer server adding a field must not
  break an older backend.
* They are **strict about the fields they do declare**. A server that starts
  returning a string where a float was promised is a real incompatibility and
  should fail loudly at the boundary rather than three layers into the Architect.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class McpModel(BaseModel):
    # See the module docstring: forward-compatible on unknown fields,
    # unforgiving on known ones.
    model_config = ConfigDict(extra="ignore")


class CuratedSource(McpModel):
    url: str
    title: str = ""
    family: str = ""
    description: str = ""
    relevance: float = 0.0


class CuratedSourcesResult(McpModel):
    ok: bool = True
    topic: str = ""
    sources: list[CuratedSource] = Field(default_factory=list)
    #: True when nothing in the server's index matched. The Architect records
    #: this on the curriculum: grounding in unrelated documentation is worse
    #: than an honestly ungrounded curriculum, and only one of them is visible.
    fallback: bool = False
    reason: str = ""


class SearchHit(McpModel):
    url: str
    title: str = ""
    snippet: str = ""
    relevance: float = 0.0


class SearchResult(McpModel):
    ok: bool = True
    topic: str = ""
    query: str = ""
    backend: str = "curated"
    hits: list[SearchHit] = Field(default_factory=list)
    filtered_out: int = 0
    reason: str = ""


class FetchResult(McpModel):
    ok: bool = False
    url: str = ""
    final_url: str = ""
    title: str = ""
    content: str = ""
    content_type: str = ""
    char_count: int = 0
    truncated: bool = False
    #: 'domain_not_allowed' is the one that matters -- it is the allowlist doing
    #: its job. The Architect skips the source and continues.
    error_code: str = ""
    reason: str = ""


class RetrievedPage(McpModel):
    """One successfully fetched page, as the Architect carries it around.

    Distinct from :class:`FetchResult` because a refusal has no text, and the
    downstream code (chunking, embedding, citation) only ever deals in pages
    that actually arrived.
    """

    url: str
    title: str = ""
    content: str
    family: str = ""
    relevance: float = 0.0

    @property
    def citation(self) -> str:
        return f"{self.title or self.url} <{self.url}>"
