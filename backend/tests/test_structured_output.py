"""The structured-output repair loop.

This is what makes a weak free-tier model usable (ADR-008/ADR-009), so it is
tested for the failure paths rather than the happy one: malformed JSON, a wrong
field value, exhaustion, promotion to the fallback route, and the guarantee
that the loop terminates instead of retrying forever.
"""

from __future__ import annotations

import json

import pytest
from pydantic import BaseModel, Field

from app.core.exceptions import RateLimitedError, StructuredOutputError
from app.llm.base import user
from app.llm.structured import extract_json_object, generate_structured


class Answer(BaseModel):
    label: str
    score: float = Field(ge=0.0, le=1.0)


PROMPT = [user("give me an answer")]


# ---------------------------------------------------------------------------
# JSON extraction
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('{"a": 1}', '{"a": 1}'),
        ('```json\n{"a": 1}\n```', '{"a": 1}'),
        ('```\n{"a": 1}\n```', '{"a": 1}'),
        ('Sure! Here you go:\n{"a": 1}\nHope that helps.', '{"a": 1}'),
        ('{"a": {"b": 2}}', '{"a": {"b": 2}}'),
        # A closing brace inside a string must not end the object.
        ('{"a": "}"}', '{"a": "}"}'),
        ('{"a": "\\""}', '{"a": "\\""}'),
    ],
)
def test_extract_json_object_strips_decoration(raw: str, expected: str) -> None:
    assert extract_json_object(raw) == expected


def test_extract_json_object_returns_truncated_tail_for_the_validator() -> None:
    """A response cut off at max_tokens should reach the validator as-is.

    Silently repairing it here would hide the real problem, which is a token
    budget rather than a confused model.
    """
    assert extract_json_object('{"a": 1, "b": ') == '{"a": 1, "b":'


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------


async def test_valid_first_response_needs_no_repair(stub_router) -> None:
    stub_router.stub.queue("tutor", json.dumps({"label": "ok", "score": 0.5}))

    result = await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    assert result.value.label == "ok"
    assert result.attempts == 1
    assert result.repairs == 0
    assert result.clean is True
    assert result.used_fallback is False


async def test_malformed_json_is_repaired(stub_router) -> None:
    stub_router.stub.queue(
        "tutor",
        "here you go: {label: ok, score: 0.5",  # not JSON at all
        json.dumps({"label": "repaired", "score": 0.5}),
    )

    result = await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    assert result.value.label == "repaired"
    assert result.attempts == 2
    assert result.repairs == 1
    assert result.clean is False


async def test_schema_violation_is_repaired_and_the_error_is_fed_back(stub_router) -> None:
    stub_router.stub.queue(
        "tutor",
        json.dumps({"label": "too high", "score": 7.0}),  # score must be <= 1
        json.dumps({"label": "fixed", "score": 1.0}),
    )

    result = await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    assert result.value.score == 1.0
    assert result.repairs == 1

    # The repair prompt must name the specific violation. A generic "that was
    # invalid, try again" reproduces the same output at the same temperature.
    repair_prompt = stub_router.stub.calls[1].prompt
    assert "score" in repair_prompt
    assert "less than or equal to 1" in repair_prompt
    # The model's own failed answer stays in the conversation.
    assert "7.0" in repair_prompt


async def test_extra_fields_are_rejected_not_silently_dropped(stub_router) -> None:
    """``extra='forbid'`` on the contract, exercised end to end."""

    class Strict(BaseModel):
        model_config = {"extra": "forbid"}
        label: str

    stub_router.stub.queue(
        "tutor",
        json.dumps({"label": "a", "invented_field": True}),
        json.dumps({"label": "a"}),
    )

    result = await generate_structured("tutor", Strict, PROMPT, router=stub_router)

    assert result.repairs == 1
    assert "invented_field" in stub_router.stub.calls[1].prompt


async def test_exhausting_repairs_promotes_to_the_fallback_route(stub_router, monkeypatch) -> None:
    monkeypatch.setenv("LLM_ROUTE_FALLBACK", "stub:rescue")
    from app.core.config import get_settings

    get_settings.cache_clear()
    stub_router.settings = get_settings()

    # Primary never recovers: 1 initial + 2 repairs, all invalid.
    stub_router.stub.queue("tutor", "nonsense", "still nonsense", "nope")
    stub_router.stub.queue("rescue", json.dumps({"label": "from fallback", "score": 0.9}))

    result = await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    assert result.value.label == "from fallback"
    assert result.used_fallback is True
    assert result.route.model == "rescue"
    assert result.attempts == 4  # 3 on primary, 1 on the fallback

    get_settings.cache_clear()


async def test_loop_terminates_and_raises_when_nothing_works(stub_router, monkeypatch) -> None:
    """The loop must be bounded. An unbounded repair loop against a model that
    cannot produce the schema is an infinite spend."""
    monkeypatch.setenv("LLM_ROUTE_FALLBACK", "stub:rescue")
    from app.core.config import get_settings

    get_settings.cache_clear()
    stub_router.settings = get_settings()

    def always_garbage(_request):
        return "I cannot do that"

    stub_router.stub.set_default(always_garbage)

    with pytest.raises(StructuredOutputError) as exc_info:
        await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    error = exc_info.value
    # 3 on the primary route + 3 on the fallback, then stop.
    assert error.attempts == 6
    assert error.schema == "Answer"
    assert error.last_error is not None
    assert error.raw_output == "I cannot do that"
    assert error.degradable is True

    get_settings.cache_clear()


async def test_provider_failure_skips_repair_and_goes_straight_to_fallback(
    stub_router, monkeypatch
) -> None:
    """There is nothing to repair when no answer arrived.

    A 429 on the free tier is expected (ADR-008); burning repair attempts on it
    would just rate-limit harder.
    """
    monkeypatch.setenv("LLM_ROUTE_FALLBACK", "stub:rescue")
    from app.core.config import get_settings

    get_settings.cache_clear()
    stub_router.settings = get_settings()

    def rate_limited(_request):
        raise RateLimitedError("429 from the free tier", retry_after=30.0)

    stub_router.stub.register("tutor", rate_limited)
    stub_router.stub.queue("rescue", json.dumps({"label": "rescued", "score": 0.1}))

    result = await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    assert result.value.label == "rescued"
    assert result.used_fallback is True
    # One call to the primary, one to the fallback: no repair attempts spent.
    assert result.attempts == 2
    assert result.repairs == 0

    get_settings.cache_clear()


async def test_fallback_is_skipped_when_it_is_the_same_model(stub_router, monkeypatch) -> None:
    """Retrying an identical route adds latency and cost for no new information."""
    monkeypatch.setenv("LLM_ROUTE_FALLBACK", "stub:tutor")
    from app.core.config import get_settings

    get_settings.cache_clear()
    stub_router.settings = get_settings()

    stub_router.stub.set_default(lambda _r: "never valid")

    with pytest.raises(StructuredOutputError) as exc_info:
        await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    assert exc_info.value.attempts == 3  # primary only

    get_settings.cache_clear()


async def test_schema_is_included_in_the_first_prompt(stub_router) -> None:
    stub_router.stub.queue("tutor", json.dumps({"label": "x", "score": 0.0}))

    await generate_structured("tutor", Answer, PROMPT, router=stub_router)

    prompt = stub_router.stub.calls[0].prompt
    assert "JSON Schema" in prompt
    assert '"score"' in prompt
    assert stub_router.stub.calls[0].json_mode is True
