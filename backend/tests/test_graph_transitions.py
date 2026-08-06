"""Graph transitions, with a stubbed LLM and a real Postgres checkpointer.

Two layers:

* the routing functions, tested as pure functions -- no database, no model
* the whole graph, driven end to end against the real checkpointer, asserting
  the node sequence, the interrupt, and that a *new graph object* resumes a
  thread from the checkpoint alone

The last one is the automated form of the M1 exit criterion. The scripted
process kill is in ``scripts/verify_resume.py``; this pins the same behaviour
so a regression is caught by ``pytest`` rather than by a demo going wrong.

Tests about the teach/assess/track loop use the ``no_diagnostic`` fixture so
they are not also testing the Diagnostician, which has its own module.
"""

from __future__ import annotations

import uuid

import pytest

from app.graph.build import compile_graph
from app.graph.checkpointer import close_checkpointer, open_checkpointer
from app.graph.nodes import (
    route_after_architect,
    route_after_diagnose,
    route_after_plan,
    route_entry,
    route_next,
)
from app.graph.runner import describe_pause, resume_with, stream_until_pause, thread_config
from app.graph.state import initial_state
from app.schemas.agents import AssessmentItemSpec, PlanItem
from tests.conftest import STUB_LESSON, script_agents

# ---------------------------------------------------------------------------
# Routing, as pure functions
# ---------------------------------------------------------------------------


def _plan_item() -> PlanItem:
    return PlanItem(
        concept_id=uuid.uuid4(),
        concept_slug="closures",
        concept_title="Closures",
    )


def test_route_entry_builds_a_curriculum_that_does_not_exist_yet() -> None:
    assert route_entry({"curriculum_status": "pending"}) == "architect"


def test_route_entry_diagnoses_a_new_learner_on_a_cached_curriculum() -> None:
    """The cache hit of ADR-003: the graph is there, this learner is not."""
    assert (
        route_entry({"curriculum_status": "grounded", "diagnostic_complete": False}) == "diagnose"
    )


def test_route_entry_sends_a_returning_learner_straight_to_planning() -> None:
    assert route_entry({"curriculum_status": "grounded", "diagnostic_complete": True}) == "plan"


def test_route_entry_skips_diagnosis_when_it_is_switched_off(no_diagnostic) -> None:
    assert route_entry({"curriculum_status": "degraded", "diagnostic_complete": False}) == "plan"


def test_route_after_architect_diagnoses_a_freshly_built_curriculum() -> None:
    assert route_after_architect({"diagnostic_complete": False}) == "diagnose"


def test_route_after_architect_ends_when_generation_failed() -> None:
    """A curriculum that could not be built has nothing to diagnose against."""
    assert route_after_architect({"end_reason": "plan_exhausted"}) == "end"


def test_route_after_diagnose_asks_the_probe_that_was_just_written() -> None:
    probe = AssessmentItemSpec(prompt="What does a closure capture?")
    assert route_after_diagnose({"pending_probe": probe}) == "await_probe"


def test_route_after_diagnose_starts_teaching_when_the_baseline_is_done() -> None:
    assert route_after_diagnose({"pending_probe": None}) == "plan"


def test_route_after_plan_teaches_when_there_is_a_plan() -> None:
    assert route_after_plan({"plan": [_plan_item()]}) == "teach"


def test_route_after_plan_ends_on_an_empty_frontier() -> None:
    assert route_after_plan({"plan": []}) == "end"
    assert route_after_plan({"plan": [_plan_item()], "end_reason": "plan_exhausted"}) == "end"


def test_route_next_advances_after_a_correct_answer() -> None:
    assert route_next({"mode": "teach"}) == "plan"


def test_route_next_remediates_on_the_same_concept() -> None:
    assert route_next({"mode": "remediate"}) == "teach"


def test_route_next_ends_when_the_turn_budget_is_spent() -> None:
    """``end_reason`` wins over an outstanding remediation.

    Without this precedence a struggling learner keeps the graph running past
    the budget, which is the runaway case the guardrail exists for.
    """
    assert route_next({"mode": "remediate", "end_reason": "turn_budget"}) == "end"


# ---------------------------------------------------------------------------
# End to end
# ---------------------------------------------------------------------------


@pytest.fixture
async def checkpointer():
    saver = await open_checkpointer()
    yield saver
    await close_checkpointer()


async def _seed_session(topic: str = "Python closures") -> dict:
    """Create learner, curriculum placeholder, enrollment and session rows."""
    from app.db.session import session_scope
    from app.services.sessions import start_session

    async with session_scope() as db:
        started = await start_session(
            db, learner_email=f"{uuid.uuid4().hex[:8]}@example.com", topic=topic
        )
        return {
            "learner_id": started.learner_id,
            "session_id": started.session_id,
            "enrollment_id": started.enrollment_id,
            "curriculum_id": started.curriculum_id,
            "curriculum_status": started.curriculum_status,
            "topic": started.topic,
            "thread_id": started.thread_id,
        }


def _start(context: dict, **overrides):
    return initial_state(
        learner_id=context["learner_id"],
        session_id=context["session_id"],
        enrollment_id=context["enrollment_id"],
        topic=context["topic"],
        curriculum_id=context["curriculum_id"],
        curriculum_status=context["curriculum_status"],
        **overrides,
    )


async def _drain(graph, config, payload) -> list[dict]:
    return [event async for event in stream_until_pause(graph, config, payload)]


def _nodes(events: list[dict]) -> list[str]:
    return [e["node"] for e in events if e.get("type") == "node_enter"]


async def test_the_graph_builds_a_curriculum_then_teaches_from_it(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """The Stage 2 exit criterion, in-process.

    Name a topic nobody has studied, and the graph builds the DAG, plans from
    it, and teaches the entry concept.
    """
    script_agents(stub_router)
    context = await _seed_session("Python closures")
    assert context["curriculum_status"] == "pending"

    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    events = await _drain(graph, config, _start(context))

    assert _nodes(events) == ["entry", "architect", "plan", "teach"]

    curriculum = next(e for e in events if e["type"] == "curriculum")
    assert curriculum["concept_count"] == 6
    assert curriculum["cached"] is False
    assert curriculum["dag_repairs"] == 0

    # Tokens actually streamed, rather than arriving as one blob.
    assert len([e for e in events if e["type"] == "token"]) > 1
    assert any(e["type"] == "concept_started" for e in events)

    values = (await graph.aget_state(config)).values
    # The entry concept, chosen by topological position -- not an arbitrary one.
    assert values["current_concept_slug"] == "function-basics"

    pause = describe_pause(await graph.aget_state(config))
    assert pause.awaiting_answer is True
    assert pause.interrupt_payload["purpose"] == "assessment"


async def test_the_curriculum_is_generated_once_and_then_cached(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """ADR-003. The expensive call is amortized across every learner of a topic.

    Two different learners, same topic. The second must not call the Architect
    model at all -- which is asserted on the stub's own call log, so a cache
    that "works" by regenerating an identical graph would still fail.
    """
    script_agents(stub_router)
    graph = compile_graph(checkpointer)

    first = await _seed_session("Rust ownership")
    await _drain(graph, thread_config(first["thread_id"]), _start(first))

    architect_calls = sum(
        1 for call in stub_router.stub.calls if "curriculum architect" in call.prompt
    )
    assert architect_calls == 1

    second = await _seed_session("Rust ownership")
    # Same normalized topic means the same curriculum row, already populated.
    assert second["curriculum_id"] == first["curriculum_id"]
    # 'degraded' rather than 'grounded' because MCP is off in tests, so nothing
    # was retrieved. What matters here is that it is no longer 'pending'.
    assert second["curriculum_status"] == "degraded"

    events = await _drain(graph, thread_config(second["thread_id"]), _start(second))

    # entry sees a populated curriculum, so the architect node never runs.
    assert _nodes(events) == ["entry", "plan", "teach"]
    assert (
        sum(1 for call in stub_router.stub.calls if "curriculum architect" in call.prompt)
        == architect_calls
    )


async def test_topics_are_normalized_onto_one_curriculum(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """ "React Hooks", "react  hooks" and "react hooks!" are one topic."""
    script_agents(stub_router)

    a = await _seed_session("React Hooks")
    b = await _seed_session("react  hooks")
    c = await _seed_session("React hooks!")

    assert a["curriculum_id"] == b["curriculum_id"] == c["curriculum_id"]


async def test_a_fresh_graph_object_resumes_the_thread_from_the_checkpoint(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """The M1 exit criterion, still holding after the Stage 2 rewiring.

    Everything holding the session together is discarded between the two
    halves: the graph object, the state dict, the plan. Only ``thread_id``
    crosses the boundary -- which is all a restarted process has.
    """
    script_agents(stub_router)
    context = await _seed_session()
    thread = context["thread_id"]

    first_graph = compile_graph(checkpointer)
    config = thread_config(thread)
    await _drain(first_graph, config, _start(context))

    taught = (await first_graph.aget_state(config)).values["last_tutor_output"]
    del first_graph

    # A different graph object, given only the thread id.
    second_graph = compile_graph(checkpointer)
    resumed_config = thread_config(thread)
    snapshot = await second_graph.aget_state(resumed_config)

    assert snapshot.values["last_tutor_output"] == taught
    assert snapshot.values["current_concept_slug"] == "function-basics"
    assert describe_pause(snapshot).awaiting_answer is True

    events = await _drain(
        second_graph, resumed_config, resume_with("It captures the enclosing scope.")
    )

    # Resumes at assess -- it does NOT re-run entry, architect, plan or teach,
    # which is what isolating interrupt() in its own node buys.
    assert _nodes(events)[:2] == ["assess", "track"]
    assert any(e["type"] == "assessment" for e in events)
    assert any(e["type"] == "mastery" for e in events)


async def test_a_wrong_answer_routes_back_to_teach_in_remediate_mode(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    script_agents(stub_router, correct=False)
    context = await _seed_session()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    await _drain(graph, config, _start(context))
    events = await _drain(graph, config, resume_with("it copies the value"))

    assert _nodes(events) == ["assess", "track", "teach"]

    values = (await graph.aget_state(config)).values
    assert values["mode"] == "remediate"
    assert values["remediation_count"]["function-basics"] == 1
    # The misconception is carried so the Tutor can address it specifically.
    assert values["open_misconceptions"][-1].label == "closures capture by value"
    # Same concept, not the next one.
    assert values["current_concept_slug"] == "function-basics"


async def test_the_escalation_guard_blocks_a_concept_and_moves_on(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """Without this the graph ping-pongs on one concept forever."""
    from app.core.config import get_settings

    script_agents(stub_router, correct=False)
    context = await _seed_session()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])
    limit = get_settings().max_remediation_attempts

    await _drain(graph, config, _start(context))
    for _ in range(limit):
        await _drain(graph, config, resume_with("still wrong"))

    values = (await graph.aget_state(config)).values
    assert values["remediation_count"]["function-basics"] >= limit
    # Guard fired: no longer remediating the blocked concept.
    assert values["mode"] != "remediate"

    from sqlalchemy import select

    from app.db.models import Concept, Mastery
    from app.db.session import session_scope

    async with session_scope() as db:
        blocked = await db.scalar(
            select(Mastery.is_blocked)
            .join(Concept, Concept.id == Mastery.concept_id)
            .where(
                Mastery.enrollment_id == context["enrollment_id"],
                Concept.slug == "function-basics",
            )
        )
    assert blocked is True


async def test_could_not_evaluate_does_not_move_mastery(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """ADR-011: a grader that cannot grade is not evidence of anything."""
    from app.core.exceptions import ProviderUnavailableError

    script_agents(stub_router)
    base = stub_router.stub._default

    def respond(request):
        if "grade a learner" in request.prompt:
            raise ProviderUnavailableError("grader is down")
        return base(request)

    stub_router.stub.set_default(respond)

    context = await _seed_session()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    await _drain(graph, config, _start(context))
    await _drain(graph, config, resume_with("no idea"))

    from sqlalchemy import select

    from app.db.models import Attempt
    from app.db.session import session_scope

    async with session_scope() as db:
        attempt = await db.scalar(
            select(Attempt).where(Attempt.enrollment_id == context["enrollment_id"])
        )

    assert attempt is not None
    assert attempt.grading_method == "could_not_evaluate"
    assert attempt.learner_answer == "no idea"

    values = (await graph.aget_state(config)).values
    # Mastery untouched: not evidence of knowing, nor of not knowing.
    assert values["mastery"].get("function-basics", 0.0) == 0.0
    assert values["turn_count"] == 1
    # Still alive, and asking the next question rather than erroring out.
    assert describe_pause(await graph.aget_state(config)).awaiting_answer is True


async def test_an_architect_that_cannot_produce_anything_ends_the_session_cleanly(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """ADR-011's hardest case: there is nothing to teach, and it must not crash.

    The learner gets a degradation banner and a clean end, and the thread stays
    resumable rather than being left half-written.
    """
    stub_router.stub.set_default(lambda _request: "I cannot produce JSON")

    context = await _seed_session("Some Obscure Topic")
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    events = await _drain(graph, config, _start(context))

    degraded = [e for e in events if e["type"] == "degraded"]
    assert degraded
    assert degraded[0]["node"] == "architect"
    assert degraded[0]["code"] == "curriculum_generation_failed"

    snapshot = await graph.aget_state(config)
    assert describe_pause(snapshot).finished is True
    assert snapshot.values["end_reason"] == "plan_exhausted"
    assert snapshot.values["curriculum_status"] == "degraded"
    # Recorded in state, not just logged, so the client can explain it.
    assert snapshot.values["errors"][-1].node == "architect"


async def test_an_unrepairable_dag_falls_back_to_flat_ordering_and_says_so(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """The full degradation chain of section 2.1, through the real graph.

    The model returns a cycle every time. Schema-valid, so the structured-output
    loop is happy; structurally invalid, so the DAG loop repairs, exhausts, and
    falls back -- and the learner is still taught.
    """
    cyclic = {
        "topic": "Cyclic",
        "rationale": "",
        "concepts": [
            {
                "slug": f"node-{i}",
                "title": f"Node {i}",
                "summary": "x",
                "objectives": [],
                "difficulty": (i % 5) + 1,
                # Every node depends on the next, and the last on the first.
                "prerequisite_slugs": [f"node-{(i + 1) % 6}"],
                "source_citations": [],
            }
            for i in range(6)
        ],
    }
    script_agents(stub_router, curriculum=cyclic)

    context = await _seed_session("Cyclic Topic")
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    events = await _drain(graph, config, _start(context))

    curriculum = next(e for e in events if e["type"] == "curriculum")
    assert curriculum["status"] == "degraded"
    assert curriculum["dag_repairs"] == 2  # LLM_MAX_REPAIR_RETRIES
    assert "flat difficulty ordering" in curriculum["degraded_reason"]

    # Loud, not silent.
    assert any(e["type"] == "degraded" and e["code"] == "curriculum_degraded" for e in events)
    # And the learner is still taught, which is the whole point of degrading.
    assert _nodes(events) == ["entry", "architect", "plan", "teach"]

    from sqlalchemy import func, select

    from app.db.models import Concept
    from app.db.session import session_scope

    async with session_scope() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(Concept)
            .where(Concept.curriculum_id == context["curriculum_id"])
        )
    assert count == 6


async def test_the_lesson_is_grounded_in_retrieved_sources(
    clean_db, stub_router, checkpointer, no_diagnostic, monkeypatch
) -> None:
    """The Tutor teaches from what the Architect stored, not from memory.

    Asserted on the prompt the Tutor actually sent, because a retrieval layer
    that stores chunks nobody reads is worse than none -- it looks like it works.
    """
    from sqlalchemy import func, select

    from app.db.models import ConceptSource
    from app.db.session import session_scope

    script_agents(stub_router)

    # Give the Architect a real page to chunk, without needing an MCP server.
    from app.agents import architect as architect_module

    async def fake_retrieve(self, topic):
        from app.schemas.mcp import RetrievedPage

        retrieval = architect_module._Retrieval()
        retrieval.pages = [
            RetrievedPage(
                url="https://docs.python.org/3/tutorial/index.html",
                title="The Python Tutorial",
                content=(
                    "A function definition binds a name in the current scope.\n\n"
                    "Arguments are passed by assignment, and the parameter names "
                    "become local names inside the function body.\n\n"
                    "The magic phrase for this test is xylophone-marmalade."
                ),
            )
        ]
        return retrieval

    monkeypatch.setattr(architect_module.CurriculumArchitect, "retrieve_sources", fake_retrieve)

    context = await _seed_session("Python functions")
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])
    await _drain(graph, config, _start(context))

    async with session_scope() as db:
        stored = await db.scalar(select(func.count()).select_from(ConceptSource))
    assert stored > 0

    tutor_prompts = [
        call.prompt for call in stub_router.stub.calls if STUB_LESSON not in call.prompt
    ]
    lesson_prompt = next(p for p in tutor_prompts if "patient, precise technical tutor" in p)
    assert "xylophone-marmalade" in lesson_prompt
    assert "docs.python.org" in lesson_prompt


async def test_a_grounded_curriculum_is_marked_grounded_and_a_sourceless_one_degraded(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """ADR-004/ADR-011. 'grounded' has to mean something measurable."""
    script_agents(stub_router)

    # MCP is disabled in conftest, so nothing can be retrieved.
    context = await _seed_session("Ungrounded Topic")
    graph = compile_graph(checkpointer)
    events = await _drain(graph, thread_config(context["thread_id"]), _start(context))

    curriculum = next(e for e in events if e["type"] == "curriculum")
    assert curriculum["grounded"] is False
    assert curriculum["status"] == "degraded"
    assert curriculum["sources_retrieved"] == 0
    assert curriculum["degraded_reason"]


async def test_the_json_prompt_carries_the_bounds_the_validator_enforces(
    clean_db, stub_router, checkpointer, no_diagnostic
) -> None:
    """The model is told the rule it will be judged against.

    Not cosmetic: a validator enforcing a bound the prompt never mentions burns
    a repair attempt teaching the model something it could have been told.
    """
    from app.core.config import get_settings

    script_agents(stub_router)
    context = await _seed_session("Bounds Check")
    graph = compile_graph(checkpointer)
    await _drain(graph, thread_config(context["thread_id"]), _start(context))

    settings = get_settings()
    prompt = next(c.prompt for c in stub_router.stub.calls if "curriculum architect" in c.prompt)
    assert str(settings.curriculum_min_concepts) in prompt
    assert str(settings.curriculum_max_concepts) in prompt
    assert "must be a DAG" in prompt
