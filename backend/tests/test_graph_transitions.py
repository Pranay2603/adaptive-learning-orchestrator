"""Graph transitions, with a stubbed LLM and a real Postgres checkpointer.

Two layers:

* the routing functions, tested as pure functions -- no database, no model
* the whole graph, driven end to end against the real checkpointer, asserting
  the node sequence, the interrupt, and that a *new graph object* resumes a
  thread from the checkpoint alone

The last one is the automated form of the stage's exit criterion. The scripted
process kill is in ``scripts/verify_resume.py``; this pins the same behaviour
so a regression is caught by ``pytest`` rather than by a demo going wrong.
"""

from __future__ import annotations

import json
import uuid

import pytest

from app.graph.build import compile_graph
from app.graph.checkpointer import close_checkpointer, open_checkpointer
from app.graph.nodes import route_after_plan, route_next
from app.graph.runner import describe_pause, resume_with, stream_until_pause, thread_config
from app.graph.state import initial_state
from app.schemas.agents import PlanItem

# ---------------------------------------------------------------------------
# Routing, as pure functions
# ---------------------------------------------------------------------------


def _plan_item() -> PlanItem:
    return PlanItem(
        concept_id=uuid.uuid4(),
        concept_slug="closures",
        concept_title="Closures",
    )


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


def _script_stub(router, *, correct: bool = True) -> None:
    """Wire the stub provider to behave like a competent tutor and grader."""
    score = 1.0 if correct else 0.1

    def respond(request):
        prompt = request.prompt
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
        return "A closure keeps a reference to its enclosing scope."

    router.stub.set_default(respond)


@pytest.fixture
async def checkpointer():
    saver = await open_checkpointer()
    yield saver
    await close_checkpointer()


async def _seed_session() -> dict:
    """Create learner, curriculum, enrollment and session rows."""
    from app.db.session import session_scope
    from app.services.sessions import start_session

    async with session_scope() as db:
        started = await start_session(db, learner_email=f"{uuid.uuid4().hex[:8]}@example.com")
        return {
            "learner_id": started.learner_id,
            "session_id": started.session_id,
            "enrollment_id": started.enrollment_id,
            "curriculum_id": started.curriculum_id,
            "curriculum_status": started.curriculum_status,
            "topic": started.topic,
            "thread_id": started.thread_id,
        }


async def test_graph_runs_plan_teach_interrupt_and_suspends(
    clean_db, stub_router, checkpointer
) -> None:
    _script_stub(stub_router)
    context = await _seed_session()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    events = [
        event
        async for event in stream_until_pause(
            graph,
            config,
            initial_state(
                learner_id=context["learner_id"],
                session_id=context["session_id"],
                enrollment_id=context["enrollment_id"],
                topic=context["topic"],
                curriculum_id=context["curriculum_id"],
                curriculum_status=context["curriculum_status"],
            ),
        )
    ]

    nodes = [e["node"] for e in events if e.get("type") == "node_enter"]
    assert nodes == ["plan", "teach"]

    # Tokens actually streamed, rather than arriving as one blob.
    assert len([e for e in events if e["type"] == "token"]) > 1
    assert any(e["type"] == "concept_started" for e in events)
    assert any(e["type"] == "tutor_done" for e in events)

    # The graph is now suspended at the interrupt, with the question durable.
    pause = describe_pause(await graph.aget_state(config))
    assert pause.awaiting_answer is True
    assert pause.finished is False
    assert pause.interrupt_payload is not None
    assert pause.interrupt_payload["type"] == "interrupt"
    assert "closure" in pause.interrupt_payload["question"].lower()

    # The first concept taught is the entry concept, not an arbitrary one.
    values = (await graph.aget_state(config)).values
    assert values["current_concept_slug"] == "function-basics"


async def test_a_fresh_graph_object_resumes_the_thread_from_the_checkpoint(
    clean_db, stub_router, checkpointer
) -> None:
    """The exit criterion, in-process.

    Everything holding the session together is discarded between the two
    halves: the graph object, the state dict, the plan. Only ``thread_id``
    crosses the boundary -- which is all a restarted process has.
    """
    _script_stub(stub_router)
    context = await _seed_session()
    thread = context["thread_id"]

    first_graph = compile_graph(checkpointer)
    config = thread_config(thread)
    async for _ in stream_until_pause(
        first_graph,
        config,
        initial_state(
            learner_id=context["learner_id"],
            session_id=context["session_id"],
            enrollment_id=context["enrollment_id"],
            topic=context["topic"],
            curriculum_id=context["curriculum_id"],
            curriculum_status=context["curriculum_status"],
        ),
    ):
        pass

    taught = (await first_graph.aget_state(config)).values["last_tutor_output"]
    del first_graph

    # A different graph object, given only the thread id.
    second_graph = compile_graph(checkpointer)
    resumed_config = thread_config(thread)
    snapshot = await second_graph.aget_state(resumed_config)

    assert snapshot.values["last_tutor_output"] == taught
    assert snapshot.values["current_concept_slug"] == "function-basics"
    pause = describe_pause(snapshot)
    assert pause.awaiting_answer is True

    events = [
        event
        async for event in stream_until_pause(
            second_graph, resumed_config, resume_with("It captures the enclosing scope.")
        )
    ]

    nodes = [e["node"] for e in events if e.get("type") == "node_enter"]
    # Resumes at assess -- it does NOT re-run plan or teach, which is what
    # isolating interrupt() in its own node buys.
    assert nodes[:2] == ["assess", "track"]
    assert any(e["type"] == "assessment" for e in events)
    assert any(e["type"] == "mastery" for e in events)


async def test_a_wrong_answer_routes_back_to_teach_in_remediate_mode(
    clean_db, stub_router, checkpointer
) -> None:
    _script_stub(stub_router, correct=False)
    context = await _seed_session()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    async for _ in stream_until_pause(
        graph,
        config,
        initial_state(
            learner_id=context["learner_id"],
            session_id=context["session_id"],
            enrollment_id=context["enrollment_id"],
            topic=context["topic"],
            curriculum_id=context["curriculum_id"],
            curriculum_status=context["curriculum_status"],
        ),
    ):
        pass

    events = [
        event
        async for event in stream_until_pause(graph, config, resume_with("it copies the value"))
    ]

    nodes = [e["node"] for e in events if e.get("type") == "node_enter"]
    assert nodes == ["assess", "track", "teach"]

    values = (await graph.aget_state(config)).values
    assert values["mode"] == "remediate"
    assert values["remediation_count"]["function-basics"] == 1
    # The misconception is carried so the Tutor can address it specifically.
    assert values["open_misconceptions"][-1].label == "closures capture by value"
    # Same concept, not the next one.
    assert values["current_concept_slug"] == "function-basics"


async def test_the_escalation_guard_blocks_a_concept_and_moves_on(
    clean_db, stub_router, checkpointer
) -> None:
    """Without this the graph ping-pongs on one concept forever."""
    from app.core.config import get_settings

    _script_stub(stub_router, correct=False)
    context = await _seed_session()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])
    limit = get_settings().max_remediation_attempts

    async for _ in stream_until_pause(
        graph,
        config,
        initial_state(
            learner_id=context["learner_id"],
            session_id=context["session_id"],
            enrollment_id=context["enrollment_id"],
            topic=context["topic"],
            curriculum_id=context["curriculum_id"],
            curriculum_status=context["curriculum_status"],
        ),
    ):
        pass

    for _ in range(limit):
        async for _event in stream_until_pause(graph, config, resume_with("still wrong")):
            pass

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
    clean_db, stub_router, checkpointer
) -> None:
    """ADR-011: a grader that cannot grade is not evidence of anything."""
    from app.core.exceptions import ProviderUnavailableError

    def respond(request):
        prompt = request.prompt
        if "assessment questions" in prompt:
            return json.dumps(
                {
                    "prompt": "Explain closures.",
                    "kind": "conceptual",
                    "difficulty": 3,
                    "criteria": [],
                    "reference_answer": "x",
                }
            )
        if "grade a learner" in prompt:
            raise ProviderUnavailableError("grader is down")
        return "A lesson about closures."

    stub_router.stub.set_default(respond)
    context = await _seed_session()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    async for _ in stream_until_pause(
        graph,
        config,
        initial_state(
            learner_id=context["learner_id"],
            session_id=context["session_id"],
            enrollment_id=context["enrollment_id"],
            topic=context["topic"],
            curriculum_id=context["curriculum_id"],
            curriculum_status=context["curriculum_status"],
        ),
    ):
        pass

    async for _ in stream_until_pause(graph, config, resume_with("no idea")):
        pass

    # The attempt is the durable record. In-flight state has already moved on:
    # the session carried straight into the next turn, which is the point --
    # a grader outage must not end the session.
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
