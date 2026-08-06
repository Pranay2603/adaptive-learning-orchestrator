"""The Diagnostician: adaptive selection, inference, and the probing cycle.

Split the way the agent is: selection and propagation are deterministic graph
arithmetic and are tested as pure functions, while the probing loop is tested
end to end through the real graph with a stubbed model.

The property worth protecting is the second one -- prerequisite inference from
DAG position. Without it the diagnostic is a quiz that has to ask about every
concept, and the prerequisite graph is decoration.
"""

from __future__ import annotations

import uuid

import pytest

from app.agents.diagnostician import (
    DiagnosticState,
    build_nodes,
    finalize,
    propagate,
    select_probe,
)
from app.graph.build import compile_graph
from app.graph.checkpointer import close_checkpointer, open_checkpointer
from app.graph.runner import describe_pause, resume_with, stream_until_pause, thread_config
from app.graph.state import initial_state
from tests.conftest import STUB_ORDER, script_agents

# ---------------------------------------------------------------------------
# A graph to probe
# ---------------------------------------------------------------------------

#     basics ─┬─► scope ─► closures ─► decorators
#             └─► generators ─► context-managers
CONCEPTS = [
    ("basics", 1, 0),
    ("scope", 2, 1),
    ("generators", 3, 2),
    ("closures", 3, 3),
    ("context-managers", 4, 4),
    ("decorators", 4, 5),
]
EDGES = [
    ("basics", "scope"),
    ("basics", "generators"),
    ("scope", "closures"),
    ("closures", "decorators"),
    ("generators", "context-managers"),
]


@pytest.fixture
def nodes():
    rows = [
        (uuid.uuid4(), slug, slug.title(), f"About {slug}", difficulty, position)
        for slug, difficulty, position in CONCEPTS
    ]
    return build_nodes(rows, EDGES)


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def test_the_first_probe_starts_near_the_middle_of_the_graph(nodes) -> None:
    """Probing an entry or a leaf first tells you the least.

    A mid-position concept splits the remaining graph roughly in half whichever
    way the answer goes, which is what makes four probes cover twelve concepts.
    """
    first = select_probe(nodes, DiagnosticState())

    assert first is not None
    assert first.slug not in ("basics", "decorators", "context-managers")


def test_a_correct_answer_probes_something_that_depends_on_it(nodes) -> None:
    state = DiagnosticState()
    propagate(nodes, state, slug="scope", score=1.0)

    nxt = select_probe(nodes, state)

    assert nxt is not None
    assert nxt.slug == "closures"


def test_a_wrong_answer_probes_something_it_depends_on(nodes) -> None:
    state = DiagnosticState()
    propagate(nodes, state, slug="closures", score=0.1)

    nxt = select_probe(nodes, state)

    assert nxt is not None
    assert nxt.slug == "scope"


def test_probing_stops_when_every_concept_has_an_estimate(nodes) -> None:
    state = DiagnosticState(estimates={slug: 0.5 for slug, _, _ in CONCEPTS})

    assert select_probe(nodes, state) is None


def test_selection_never_repeats_a_concept(nodes) -> None:
    """A probe that re-asks about something already measured wastes the budget."""
    state = DiagnosticState()
    asked: list[str] = []

    for _ in range(len(CONCEPTS)):
        candidate = select_probe(nodes, state)
        if candidate is None:
            break
        asked.append(candidate.slug)
        propagate(nodes, state, slug=candidate.slug, score=0.5)

    assert len(asked) == len(set(asked))


# ---------------------------------------------------------------------------
# Inference from DAG position -- the reason the graph exists
# ---------------------------------------------------------------------------


def test_a_correct_answer_grants_transitive_prerequisites_partial_credit(nodes) -> None:
    """Knowing closures says something definite about scope, and about functions.

    Decaying with distance: closer prerequisites are implied more strongly.
    """
    state = DiagnosticState()
    changed = propagate(nodes, state, slug="closures", score=1.0)

    assert changed["closures"] == 1.0
    assert 0.0 < changed["basics"] < changed["scope"] < 1.0


def test_a_wrong_answer_says_nothing_about_prerequisites(nodes) -> None:
    """Failing closures does not mean the learner cannot define a function.

    Propagating failure backwards would erase knowledge the learner has, and
    make the Planner re-teach things they already know.
    """
    state = DiagnosticState()
    changed = propagate(nodes, state, slug="closures", score=0.1)

    assert "scope" not in changed
    assert "basics" not in changed


def test_a_wrong_answer_marks_its_dependents_as_not_demonstrated(nodes) -> None:
    state = DiagnosticState()
    changed = propagate(nodes, state, slug="closures", score=0.1)

    assert changed["decorators"] == 0.0


def test_inference_never_overwrites_a_direct_measurement(nodes) -> None:
    """A probed answer outranks anything derived from a neighbour."""
    state = DiagnosticState()
    propagate(nodes, state, slug="scope", score=0.2)  # measured: weak
    propagate(nodes, state, slug="closures", score=1.0)  # would imply scope is strong

    assert state.estimates["scope"] == 0.2


def test_inference_never_lowers_an_existing_estimate(nodes) -> None:
    state = DiagnosticState()
    propagate(nodes, state, slug="decorators", score=1.0)
    high = state.estimates["basics"]

    propagate(nodes, state, slug="generators", score=0.9)

    assert state.estimates["basics"] >= high


def test_finalize_gives_every_concept_an_estimate(nodes) -> None:
    """The Planner must never have to distinguish 'no row' from 'scored zero'."""
    state = DiagnosticState()
    propagate(nodes, state, slug="scope", score=1.0)

    estimates = finalize(nodes, state)

    assert set(estimates) == {slug for slug, _, _ in CONCEPTS}
    assert all(0.0 <= score <= 1.0 for score in estimates.values())


def test_probing_covers_the_whole_graph_in_fewer_probes_than_concepts(nodes) -> None:
    """The claim this whole design rests on, asserted as a number.

    Six concepts, and the baseline is complete in strictly fewer than six
    questions because inference fills in the rest.
    """
    state = DiagnosticState()
    probes = 0

    while (candidate := select_probe(nodes, state)) is not None:
        probes += 1
        propagate(nodes, state, slug=candidate.slug, score=0.1)

    assert probes < len(CONCEPTS)
    assert len(finalize(nodes, state)) == len(CONCEPTS)


# ---------------------------------------------------------------------------
# The probing cycle, through the real graph
# ---------------------------------------------------------------------------


@pytest.fixture
async def checkpointer():
    saver = await open_checkpointer()
    yield saver
    await close_checkpointer()


async def _seed(topic: str = "Python closures", email: str | None = None) -> dict:
    from app.db.session import session_scope
    from app.services.sessions import start_session

    address = email or f"{uuid.uuid4().hex[:8]}@example.com"
    async with session_scope() as db:
        started = await start_session(db, learner_email=address, topic=topic)
        return {
            "email": address,
            "learner_id": started.learner_id,
            "session_id": started.session_id,
            "enrollment_id": started.enrollment_id,
            "curriculum_id": started.curriculum_id,
            "curriculum_status": started.curriculum_status,
            "topic": started.topic,
            "thread_id": started.thread_id,
        }


def _start(context: dict):
    return initial_state(
        learner_id=context["learner_id"],
        session_id=context["session_id"],
        enrollment_id=context["enrollment_id"],
        topic=context["topic"],
        curriculum_id=context["curriculum_id"],
        curriculum_status=context["curriculum_status"],
    )


async def _drain(graph, config, payload) -> list[dict]:
    return [event async for event in stream_until_pause(graph, config, payload)]


async def test_the_diagnostic_probes_then_teaches(clean_db, stub_router, checkpointer) -> None:
    """The full entry path: build, probe until covered, then plan and teach."""
    script_agents(stub_router, diagnostic_score=0.0)
    context = await _seed()
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    events = await _drain(graph, config, _start(context))

    # It stops on the first probe, which is an interrupt like any other -- and
    # is labelled so the client does not present it as a graded question.
    pause = describe_pause(await graph.aget_state(config))
    assert pause.awaiting_answer is True
    assert pause.interrupt_payload["purpose"] == "diagnostic"
    assert [e["node"] for e in events if e.get("type") == "node_enter"] == [
        "entry",
        "architect",
        "diagnose",
    ]

    probes = 0
    while True:
        events = await _drain(graph, config, resume_with("no idea"))
        pause = describe_pause(await graph.aget_state(config))
        probes += 1
        if pause.interrupt_payload is None or pause.interrupt_payload["purpose"] != "diagnostic":
            break
        assert probes < 10, "the probing loop must terminate"

    done = next(e for e in events if e["type"] == "diagnostic")
    assert done["probes_used"] == probes
    # Fewer probes than concepts: the rest came from prerequisite inference.
    assert probes < len(STUB_ORDER)
    assert set(done["mastery"]) == set(STUB_ORDER)

    # And it carried straight on into teaching.
    assert pause.interrupt_payload["purpose"] == "assessment"
    assert (await graph.aget_state(config)).values["diagnostic_complete"] is True


async def test_the_probe_budget_is_a_hard_stop(
    clean_db, stub_router, checkpointer, settings_env
) -> None:
    """Adaptive stopping is the normal case; the budget is the guarantee."""
    settings_env(diagnostic_probe_budget=1)
    script_agents(stub_router, diagnostic_score=0.5)

    context = await _seed("Budget Topic")
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    await _drain(graph, config, _start(context))
    events = await _drain(graph, config, resume_with("something"))

    done = next(e for e in events if e["type"] == "diagnostic")
    assert done["probes_used"] == 1
    assert describe_pause(await graph.aget_state(config)).interrupt_payload["purpose"] == (
        "assessment"
    )


async def test_a_strong_baseline_is_written_through_to_the_mastery_table(
    clean_db, stub_router, checkpointer
) -> None:
    """ADR-012: the checkpoint is not the system of record.

    A baseline that vanished when the thread was pruned would be worthless, and
    the dashboard has to be able to read it without instantiating a graph.
    """
    from sqlalchemy import select

    from app.db.models import Concept, Mastery
    from app.db.session import session_scope

    script_agents(stub_router, diagnostic_score=1.0)
    context = await _seed("Known Topic")
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    await _drain(graph, config, _start(context))
    for _ in range(6):
        await _drain(graph, config, resume_with("a confident correct answer"))
        pause = describe_pause(await graph.aget_state(config))
        if pause.interrupt_payload is None or pause.interrupt_payload["purpose"] != "diagnostic":
            break

    async with session_scope() as db:
        rows = (
            await db.execute(
                select(Concept.slug, Mastery.score)
                .join(Mastery, Mastery.concept_id == Concept.id)
                .where(Mastery.enrollment_id == context["enrollment_id"])
            )
        ).all()

    scores = {slug: score for slug, score in rows}
    assert set(scores) == set(STUB_ORDER)
    # Concepts that were never asked about still carry inferred credit.
    assert any(0.0 < score < 1.0 for score in scores.values())


async def test_a_returning_learner_is_not_re_diagnosed(clean_db, stub_router, checkpointer) -> None:
    """Mastery rows are the evidence, so the flag cannot disagree with the data."""
    script_agents(stub_router, diagnostic_score=0.0)
    context = await _seed("Repeat Topic")
    graph = compile_graph(checkpointer)

    config = thread_config(context["thread_id"])
    await _drain(graph, config, _start(context))
    for _ in range(6):
        await _drain(graph, config, resume_with("no idea"))
        pause = describe_pause(await graph.aget_state(config))
        if pause.interrupt_payload is None or pause.interrupt_payload["purpose"] != "diagnostic":
            break

    # A brand new session for the same learner and enrollment.
    from app.db.session import session_scope
    from app.services.sessions import start_session

    async with session_scope() as db:
        again = await start_session(
            db, learner_email=context["email"], topic="Repeat Topic", resume=False
        )

    second = compile_graph(checkpointer)
    second_config = thread_config(again.thread_id)
    events = await _drain(
        second,
        second_config,
        initial_state(
            learner_id=again.learner_id,
            session_id=again.session_id,
            enrollment_id=again.enrollment_id,
            topic=again.topic,
            curriculum_id=again.curriculum_id,
            curriculum_status=again.curriculum_status,
        ),
    )

    nodes_seen = [e["node"] for e in events if e.get("type") == "node_enter"]
    assert "diagnose" not in nodes_seen
    assert nodes_seen[:2] == ["entry", "plan"]


async def test_a_failing_probe_generator_ends_the_diagnostic_instead_of_the_session(
    clean_db, stub_router, checkpointer
) -> None:
    """ADR-011. A broken diagnostic means teach from zero, not stop."""
    from app.core.exceptions import ProviderUnavailableError

    script_agents(stub_router)
    base = stub_router.stub._default

    def respond(request):
        if "diagnostic questions" in request.prompt:
            raise ProviderUnavailableError("diagnostician is down")
        return base(request)

    stub_router.stub.set_default(respond)

    context = await _seed("Broken Diagnostic")
    graph = compile_graph(checkpointer)
    config = thread_config(context["thread_id"])

    events = await _drain(graph, config, _start(context))

    assert any(e["type"] == "degraded" and e["node"] == "diagnose" for e in events)
    # Still teaching, from a zeroed baseline.
    assert describe_pause(await graph.aget_state(config)).interrupt_payload["purpose"] == (
        "assessment"
    )
    values = (await graph.aget_state(config)).values
    assert values["diagnostic_complete"] is True
    assert values["current_concept_slug"] == "function-basics"
