"""Tool input/output contracts.

Every tool returns a Pydantic model rather than a bare string. MCP will happily
carry prose, but the consumer of this server is the Curriculum Architect, whose
whole design depends on structured input (ADR-009). A tool that returns
free-form text just moves the parsing problem across the transport.

Every response carries an ``ok`` flag and a ``reason``. A refused fetch is a
*result*, not an exception: the Architect skips that source and continues with
the rest (ARCHITECTURE.md section 7).
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class CuratedSource(BaseModel):
    """A known-good documentation root."""

    url: str
    title: str
    #: The topic family this belongs to, e.g. 'python' or 'postgresql'. Carried
    #: back so the Architect can tell a direct hit from a neighbourly guess.
    family: str
    description: str = ""
    #: 0..1. How well this source matched the requested topic.
    relevance: float = Field(default=0.0, ge=0.0, le=1.0)


class CuratedSourcesResult(BaseModel):
    ok: bool = True
    topic: str
    sources: list[CuratedSource] = Field(default_factory=list)
    #: True when nothing in the curated index matched and the entries returned
    #: are general-purpose fallbacks. The Architect records this, because a
    #: curriculum grounded in unrelated documentation is worse than an honest
    #: ungrounded one.
    fallback: bool = False
    reason: str = ""


class SearchHit(BaseModel):
    url: str
    title: str
    snippet: str = ""
    relevance: float = Field(default=0.0, ge=0.0, le=1.0)


class SearchResult(BaseModel):
    ok: bool = True
    topic: str
    query: str
    #: 'curated' when served from the built-in index, otherwise the external
    #: provider's name. Worth surfacing: it is the difference between "these
    #: are the docs we trust" and "these are what a search engine returned".
    backend: str = "curated"
    hits: list[SearchHit] = Field(default_factory=list)
    #: Results dropped because their domain is not on the allowlist. A non-zero
    #: count here is the allowlist doing its job, not a malfunction.
    filtered_out: int = 0
    reason: str = ""


class FetchResult(BaseModel):
    ok: bool
    url: str
    #: The URL actually retrieved, after redirects. Differs from ``url`` when a
    #: documentation site redirects to a versioned path -- and every hop was
    #: re-checked against the allowlist to get here.
    final_url: str = ""
    title: str = ""
    content: str = ""
    content_type: str = ""
    #: Cleaned text length. ``truncated`` says whether MCP_MAX_PAGE_CHARS bit.
    char_count: int = 0
    truncated: bool = False
    #: Set on refusal. 'domain_not_allowed' is the one that matters: it is the
    #: SSRF guard, and it is a refusal rather than an error because the caller
    #: is expected to carry on with its other sources.
    error_code: str = ""
    reason: str = ""
