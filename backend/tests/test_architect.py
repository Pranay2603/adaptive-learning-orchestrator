"""The Curriculum Architect: retrieval, the DAG repair loop, and degradation.

The validator has its own module (``test_dag_validator.py``); this is about the
machinery around it. The important tests here are the ones that prove the repair
loop **terminates** and that every failure mode produces a teachable curriculum
rather than an exception -- because ADR-008 puts this node on the weakest model
in the system and ADR-011 says it may degrade but must not crash.
"""

from __future__ import annotations

import json

import pytest

from app.agents.architect import CurriculumArchitect, normalize_topic
from app.core.exceptions import CurriculumGenerationError, McpUnavailableError
from app.schemas.mcp import CuratedSourcesResult, FetchResult, SearchResult
from app.services.dag import validate_dag
from tests.conftest import STUB_CURRICULUM

# ---------------------------------------------------------------------------
# Topic normalization -- the cache key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("React Hooks", "react-hooks"),
        ("react  hooks", "react-hooks"),
        ("  React hooks!  ", "react-hooks"),
        ("React/Hooks", "react-hooks"),
        ("C++ templates", "c-templates"),
        ("", "untitled-topic"),
        ("!!!", "untitled-topic"),
    ],
)
def test_topics_normalize_onto_one_cache_key(raw: str, expected: str) -> None:
    """ADR-003. Phrasing must not multiply the most expensive call in the system."""
    assert normalize_topic(raw) == expected


# ---------------------------------------------------------------------------
# Retrieval
# ---------------------------------------------------------------------------


class _FakeMcp:
    """Stands in for the MCP client at the ``McpClient`` interface."""

    def __init__(self, *, sources=None, hits=None, pages=None, down: bool = False) -> None:
        self._sources = sources or []
        self._hits = hits or []
        self._pages = pages or {}
        self._down = down
        self.fetched: list[str] = []

    async def list_curated_sources(self, topic: str) -> CuratedSourcesResult:
        if self._down:
            raise McpUnavailableError("curriculum-content is not reachable")
        return CuratedSourcesResult(ok=True, topic=topic, sources=self._sources)

    async def search_docs(self, topic: str, query: str) -> SearchResult:
        if self._down:
            raise McpUnavailableError("curriculum-content is not reachable")
        return SearchResult(ok=True, topic=topic, query=query, hits=self._hits)

    async def fetch_page(self, url: str) -> FetchResult:
        self.fetched.append(url)
        page = self._pages.get(url)
        if page is None:
            return FetchResult(ok=False, url=url, error_code="domain_not_allowed", reason="no")
        return FetchResult(
            ok=True, url=url, final_url=url, title="Doc", content=page, char_count=len(page)
        )


def _source(url: str, relevance: float = 0.9) -> dict:
    return {"url": url, "title": "Doc", "family": "python", "relevance": relevance}


async def test_sources_are_retrieved_and_ranked(stub_router) -> None:
    url = "https://docs.python.org/3/tutorial/index.html"
    mcp = _FakeMcp(sources=[_source(url)], pages={url: "Functions bind names."})

    retrieval = await CurriculumArchitect(router=stub_router, mcp=mcp).retrieve_sources("Python")

    assert retrieval.grounded is True
    assert retrieval.pages[0].url == url
    assert "Functions bind names." in retrieval.pages[0].content


async def test_an_unreachable_mcp_returns_an_empty_retrieval_rather_than_raising(
    stub_router,
) -> None:
    """ADR-011's headline case. Ungrounded is a designed outcome, not a crash."""
    architect = CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True))

    retrieval = await architect.retrieve_sources("Python")

    assert retrieval.grounded is False
    assert "MCP unavailable" in retrieval.reason


async def test_refused_sources_are_skipped_and_the_rest_are_kept(stub_router) -> None:
    """The allowlist doing its job must not cost the whole curriculum."""
    good = "https://docs.python.org/3/tutorial/index.html"
    blocked = "https://evil.example.com/payload"
    mcp = _FakeMcp(
        sources=[_source(blocked, 0.95), _source(good, 0.9)],
        pages={good: "Real documentation."},
    )

    retrieval = await CurriculumArchitect(router=stub_router, mcp=mcp).retrieve_sources("Python")

    assert retrieval.refused == 1
    assert [page.url for page in retrieval.pages] == [good]


async def test_every_source_refused_degrades_to_ungrounded(stub_router) -> None:
    blocked = "https://evil.example.com/payload"
    mcp = _FakeMcp(sources=[_source(blocked)])

    retrieval = await CurriculumArchitect(router=stub_router, mcp=mcp).retrieve_sources("Python")

    assert retrieval.grounded is False
    assert "refused" in retrieval.reason


# ---------------------------------------------------------------------------
# Generation and the DAG repair loop
# ---------------------------------------------------------------------------


def _cyclic(n: int = 6) -> dict:
    """Schema-valid, structurally impossible: every node depends on the next."""
    return {
        "topic": "Cyclic",
        "rationale": "",
        "concepts": [
            {
                "slug": f"node-{i}",
                "title": f"Node {i}",
                "summary": "x",
                "objectives": [],
                "difficulty": (i % 5) + 1,
                "prerequisite_slugs": [f"node-{(i + 1) % n}"],
                "source_citations": [],
            }
            for i in range(n)
        ],
    }


def _orphaned() -> dict:
    payload = json.loads(json.dumps(STUB_CURRICULUM))
    payload["concepts"].append(
        {
            "slug": "floating",
            "title": "Floating Concept",
            "summary": "Attached to nothing.",
            "objectives": [],
            "difficulty": 2,
            "prerequisite_slugs": [],
            "source_citations": [],
        }
    )
    return payload


async def _generate(architect: CurriculumArchitect, topic: str = "Python"):
    retrieval = await architect.retrieve_sources(topic)
    return await architect.generate(topic, retrieval)


async def test_a_valid_dag_needs_no_repair(stub_router) -> None:
    stub_router.stub.set_default(lambda _r: json.dumps(STUB_CURRICULUM))

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))

    assert generated.result.dag_repairs == 0
    assert generated.result.first_pass_valid is True
    assert generated.result.used_flat_fallback is False
    assert generated.validation.ok is True
    assert len(generated.concepts) == 6


async def test_an_invalid_dag_is_repaired_and_the_prompt_names_the_violation(
    stub_router,
) -> None:
    """The repair prompt is the whole mechanism. A generic retry reproduces the
    same output at the same temperature."""
    stub_router.stub.queue(
        "architect",
        json.dumps(_cyclic()),
        json.dumps(STUB_CURRICULUM),
    )

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))

    assert generated.result.dag_repairs == 1
    # A graph that is entirely one cycle also has no entry concept; both are
    # reported, so the repair prompt describes the whole problem at once.
    assert generated.result.first_pass_violations == ("cycle", "no_entry_concept")
    assert generated.result.used_flat_fallback is False
    assert generated.validation.ok is True

    repair_prompt = stub_router.stub.calls[1].prompt
    assert "cycle" in repair_prompt
    assert "node-0" in repair_prompt
    # The model's own failed graph stays in the conversation, so the titles and
    # citations that were already right are not rewritten from scratch.
    assert "Node 1" in repair_prompt


async def test_an_orphan_is_repaired_and_named(stub_router) -> None:
    stub_router.stub.queue(
        "architect",
        json.dumps(_orphaned()),
        json.dumps(STUB_CURRICULUM),
    )

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))

    assert generated.result.first_pass_violations == ("orphan_concept",)
    assert generated.result.dag_repairs == 1
    assert "floating" in stub_router.stub.calls[1].prompt


async def test_the_repair_loop_terminates_and_falls_back(stub_router) -> None:
    """MANDATORY. An unbounded repair loop against a model that cannot produce a
    valid graph is an unbounded spend.

    The model returns a cycle every single time. The loop must stop at
    LLM_MAX_REPAIR_RETRIES and hand over to the flat fallback -- with a
    curriculum still on the other side, because the learner is waiting.
    """
    from app.core.config import get_settings

    stub_router.stub.set_default(lambda _r: json.dumps(_cyclic()))
    limit = get_settings().llm_max_repair_retries

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))

    assert generated.result.dag_repairs == limit
    assert generated.result.used_flat_fallback is True
    assert generated.result.status == "degraded"
    assert "repair exhausted" in generated.result.degraded_reason

    # And what came out is a curriculum the Planner can actually walk.
    assert validate_dag(generated.concepts, min_concepts=1).ok is True
    assert len(generated.concepts) == 6

    architect_calls = sum(
        1 for call in stub_router.stub.calls if "curriculum architect" in call.prompt
    )
    # Bounded: one generation plus `limit` repairs, and nothing beyond.
    assert architect_calls == limit + 1


async def test_a_model_that_cannot_produce_the_schema_raises_a_typed_error(
    stub_router,
) -> None:
    """The one failure the Architect cannot degrade its way out of.

    There is no partial graph left to feed the flat fallback, so it raises --
    and the graph node turns that into a degraded session, not a crash.
    """
    stub_router.stub.set_default(lambda _r: "I am afraid I cannot do that")

    with pytest.raises(CurriculumGenerationError) as exc_info:
        await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))

    assert exc_info.value.degradable is True


async def test_a_repair_attempt_that_returns_garbage_stops_the_loop(stub_router) -> None:
    """A repair that produces nothing parseable must not spin.

    The loop gives up and hands the best graph it has to the flat fallback.
    """
    stub_router.stub.queue("architect", json.dumps(_cyclic()))
    stub_router.stub.set_default(lambda _r: "not json at all")

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))

    assert generated.result.used_flat_fallback is True
    assert validate_dag(generated.concepts, min_concepts=1).ok is True


# ---------------------------------------------------------------------------
# Grounding
# ---------------------------------------------------------------------------


async def test_a_grounded_run_is_marked_grounded_and_puts_sources_in_the_prompt(
    stub_router,
) -> None:
    url = "https://docs.python.org/3/tutorial/index.html"
    mcp = _FakeMcp(
        sources=[_source(url)],
        pages={url: "A function definition binds a name. Marker: quicksilver-lantern."},
    )
    stub_router.stub.set_default(lambda _r: json.dumps(STUB_CURRICULUM))

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=mcp))

    assert generated.result.grounded is True
    assert generated.result.status == "grounded"
    assert generated.result.sources_retrieved == 1

    prompt = stub_router.stub.calls[0].prompt
    assert "quicksilver-lantern" in prompt
    assert url in prompt
    # And it is told not to invent citations, which is the failure that makes a
    # "grounded" curriculum worse than an honest ungrounded one.
    assert "only URLs that appear above" in prompt


async def test_an_ungrounded_run_is_told_not_to_invent_citations(stub_router) -> None:
    stub_router.stub.set_default(lambda _r: json.dumps(STUB_CURRICULUM))

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))

    assert generated.result.grounded is False
    assert generated.result.status == "degraded"
    assert "do not invent" in stub_router.stub.calls[0].prompt.lower()


async def test_the_generation_metadata_carries_the_decision_gate_numbers(
    stub_router,
) -> None:
    """ADR-008's revisit trigger is computed from these, so they must be stored."""
    stub_router.stub.queue("architect", json.dumps(_cyclic()), json.dumps(STUB_CURRICULUM))

    generated = await _generate(CurriculumArchitect(router=stub_router, mcp=_FakeMcp(down=True)))
    metadata = generated.result.as_metadata()

    assert metadata["first_pass_valid"] is False
    assert metadata["first_pass_violations"] == ["cycle", "no_entry_concept"]
    assert metadata["dag_repairs"] == 1
    assert metadata["used_flat_fallback"] is False
    assert metadata["route"].startswith("stub:")
