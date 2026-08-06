"""The curated index and its search backend.

The interesting property is not that "python" finds the Python docs -- it is
that an unrecognised topic says so instead of returning something plausible.
Grounding a curriculum in unrelated documentation is worse than admitting the
curriculum is ungrounded, because only one of those is visible downstream.
"""

from __future__ import annotations

import pytest

from src.config import get_settings
from src.fetch import is_domain_allowed
from src.search import search_curated
from src.sources import FAMILIES, list_curated_sources, score_family


@pytest.mark.parametrize(
    ("topic", "expected_family"),
    [
        ("Python closures", "python"),
        ("asyncio event loop", "python-async"),
        ("React hooks", "react"),
        ("PostgreSQL indexing", "postgresql"),
        ("Rust ownership and borrowing", "rust"),
        ("git rebase", "git"),
        ("Docker containers", "docker"),
        ("TypeScript generics", "typescript"),
        ("CSS flexbox", "web-platform"),
        ("pandas dataframes", "data-science"),
    ],
)
def test_topics_match_their_family(topic: str, expected_family: str) -> None:
    result = list_curated_sources(topic)
    assert result.ok is True
    assert result.fallback is False
    assert expected_family in {s.family for s in result.sources}


def test_an_unknown_topic_is_marked_as_a_fallback_not_passed_off_as_a_match() -> None:
    result = list_curated_sources("Erlang OTP supervision trees")

    assert result.ok is True
    assert result.fallback is True
    # It still returns something usable, but it says what it is.
    assert result.sources
    assert all(s.relevance == 0.0 for s in result.sources)
    assert "fallback" in result.reason


def test_an_empty_topic_is_refused() -> None:
    assert list_curated_sources("   ").ok is False


def test_every_curated_url_is_inside_the_allowlist() -> None:
    """The index must not be able to hand out a URL that fetch_page then refuses.

    This is a consistency check between two files that are edited separately,
    and it is exactly the kind of drift nobody notices until a demo.
    """
    import httpx

    allowed = get_settings().allowed_domains
    offenders = [
        url
        for family in FAMILIES
        for url, _title, _description in family.sources
        if not is_domain_allowed(httpx.URL(url).host or "", allowed)
    ]
    assert offenders == []


def test_every_curated_url_is_https() -> None:
    import httpx

    assert [
        url
        for family in FAMILIES
        for url, _t, _d in family.sources
        if httpx.URL(url).scheme != "https"
    ] == []


def test_whole_token_matching_does_not_fire_on_substrings() -> None:
    """ "go" must not match "going", and "ts" must not match "tests"."""
    go = next(f for f in FAMILIES if f.name == "go")
    assert score_family(go, "going to the shops") == 0.0
    assert score_family(go, "golang channels") > 0.0


def test_related_families_ride_along_at_reduced_relevance() -> None:
    result = list_curated_sources("React hooks")
    by_family = {s.family: s.relevance for s in result.sources}

    assert "react" in by_family
    assert "javascript" in by_family
    # Supporting material, not the match.
    assert by_family["javascript"] < by_family["react"]


def test_curated_search_ranks_within_the_matched_family() -> None:
    result = search_curated("PostgreSQL", "how do indexes affect query planning")

    assert result.ok is True
    assert result.backend == "curated"
    assert result.hits
    assert "postgresql.org" in result.hits[0].url
    # Sorted, best first.
    assert result.hits == sorted(result.hits, key=lambda h: (-h.relevance, h.url))
