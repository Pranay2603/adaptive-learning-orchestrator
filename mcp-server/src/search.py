"""Documentation search, scoped to the allowlist.

Two backends behind one signature:

* **curated** (default) -- ranks the built-in index in
  :mod:`src.sources` against the query. No network, no API key, no rate limit,
  and every result is inside the allowlist by construction.
* **tavily** / **brave** -- a real web search, enabled by setting
  ``SEARCH_PROVIDER`` and ``SEARCH_API_KEY``. Results are still filtered
  through :func:`src.fetch.is_domain_allowed` before being returned, because a
  search engine is exactly the mechanism an injected prompt would use to
  smuggle a hostile URL into the pipeline. Filtering here rather than only in
  ``fetch_page`` means a blocked domain never even reaches the model.

The external backends are optional on purpose. A demo that stops working when
someone's free search quota runs out is not a demo.
"""

from __future__ import annotations

import httpx

from src.config import get_settings
from src.fetch import is_domain_allowed
from src.schemas import SearchHit, SearchResult
from src.sources import match_families, tokenize


def _lexical_relevance(query_tokens: set[str], *fields: str) -> float:
    """Fraction of the query's tokens present in the given text."""
    if not query_tokens:
        return 0.0
    haystack = tokenize(" ".join(fields))
    return len(query_tokens & haystack) / len(query_tokens)


def search_curated(topic: str, query: str, *, limit: int = 8) -> SearchResult:
    """Rank the curated index against ``query`` within ``topic``'s families."""
    query_tokens = tokenize(query)
    matches = match_families(topic)

    hits: list[SearchHit] = []
    for family, family_relevance in matches:
        for url, title, description in family.sources:
            text_relevance = _lexical_relevance(query_tokens, title, description, url)
            # The family match dominates: being the right technology matters
            # more than a word from the query appearing in a page title.
            relevance = round(min(1.0, 0.7 * family_relevance + 0.3 * text_relevance), 3)
            hits.append(
                SearchHit(
                    url=url,
                    title=title,
                    snippet=description,
                    relevance=relevance,
                )
            )

    hits.sort(key=lambda hit: (-hit.relevance, hit.url))
    return SearchResult(
        ok=True,
        topic=topic,
        query=query,
        backend="curated",
        hits=hits[:limit],
        reason=(
            ""
            if hits
            else "no curated family matched this topic; try list_curated_sources for fallbacks"
        ),
    )


async def _search_tavily(query: str, api_key: str, timeout: float) -> list[SearchHit]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": query,
                "search_depth": "basic",
                "max_results": 15,
            },
        )
        response.raise_for_status()
        payload = response.json()

    return [
        SearchHit(
            url=str(item.get("url", "")),
            title=str(item.get("title", "")),
            snippet=str(item.get("content", ""))[:400],
            relevance=min(1.0, max(0.0, float(item.get("score", 0.0)))),
        )
        for item in payload.get("results", [])
        if item.get("url")
    ]


async def _search_brave(query: str, api_key: str, timeout: float) -> list[SearchHit]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": query, "count": 15},
            headers={"X-Subscription-Token": api_key, "Accept": "application/json"},
        )
        response.raise_for_status()
        payload = response.json()

    results = payload.get("web", {}).get("results", [])
    total = max(len(results), 1)
    return [
        SearchHit(
            url=str(item.get("url", "")),
            title=str(item.get("title", "")),
            snippet=str(item.get("description", ""))[:400],
            # Brave returns rank, not a score. Convert position to a relevance
            # so the shape matches the other backends.
            relevance=round(1.0 - (index / total), 3),
        )
        for index, item in enumerate(results)
        if item.get("url")
    ]


async def search_docs(topic: str, query: str, *, limit: int = 8) -> SearchResult:
    """Search documentation for ``query`` within ``topic``, allowlist-scoped."""
    settings = get_settings()
    provider = settings.search_provider.strip().lower()

    if not provider or not settings.search_api_key:
        return search_curated(topic, query, limit=limit)

    scoped = f"{topic} {query}".strip()
    try:
        if provider == "tavily":
            raw = await _search_tavily(
                scoped, settings.search_api_key, settings.search_timeout_seconds
            )
        elif provider == "brave":
            raw = await _search_brave(
                scoped, settings.search_api_key, settings.search_timeout_seconds
            )
        else:
            return SearchResult(
                ok=False,
                topic=topic,
                query=query,
                backend=provider,
                reason=f"unknown SEARCH_PROVIDER {provider!r}; expected 'tavily' or 'brave'",
            )
    except Exception as exc:
        # An external search being down must not take grounding with it: fall
        # back to the curated index and say so.
        curated = search_curated(topic, query, limit=limit)
        curated.reason = f"{provider} search failed ({exc}); served from the curated index"
        return curated

    allowed = settings.allowed_domains
    kept: list[SearchHit] = []
    filtered = 0
    for hit in raw:
        host = httpx.URL(hit.url).host
        if host and is_domain_allowed(host, allowed):
            kept.append(hit)
        else:
            filtered += 1

    if not kept:
        curated = search_curated(topic, query, limit=limit)
        curated.filtered_out = filtered
        curated.reason = (
            f"{provider} returned {filtered} result(s), none on the allowlist; "
            "served from the curated index"
        )
        return curated

    kept.sort(key=lambda hit: -hit.relevance)
    return SearchResult(
        ok=True,
        topic=topic,
        query=query,
        backend=provider,
        hits=kept[:limit],
        filtered_out=filtered,
    )
