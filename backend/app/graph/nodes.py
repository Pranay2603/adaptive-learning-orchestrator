"""Graph nodes.

    entry ─┬─► architect ─► diagnose        (topic not yet built)
           ├─► diagnose                     (cached graph, new learner)
           └─► plan                         (returning learner)

    diagnose ─┬─► await_probe ─► score_probe ─► diagnose      (probing loop)
              └─► plan                                        (baseline done)

    plan ─► teach ─► await_learner ─► assess ─► track ─► route_next
                     (interrupt)                            │
                        ┌───────────────────────────────────┤
                        ├─► teach   remediation on the same concept
                        ├─► plan    advance
                        └─► END     turn budget spent, or nothing left to do

**Why the interrupts are their own nodes.** LangGraph re-executes a node from
its first line when a thread resumes, so an ``interrupt()`` placed at the end of
``teach`` would re-run the lesson generation on every resume -- two LLM calls
and a second copy of the lesson streamed to the learner. Isolating the interrupt
in a node that does nothing else makes resuming free and idempotent (ADR-026).
``await_probe`` exists for the same reason and follows the same shape.

**Why the diagnostic is a three-node cycle** rather than a loop inside one node:
each probe suspends on a real interrupt, so re-entering the node on resume must
not re-generate the question. ``diagnose`` decides and writes the probe,
``await_probe`` waits, ``score_probe`` grades and propagates, and control
returns to ``diagnose`` to decide again.

Nodes never raise into the graph. A failure becomes a ``NodeError`` in state
and a ``degraded`` event to the client (ADR-011): the learner should always end
a session with something, and the state must always be resumable.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from langgraph.config import get_stream_writer
from langgraph.types import interrupt
from pydantic import BaseModel
from sqlalchemy import select

from app.agents.architect import build_curriculum
from app.agents.assessor import get_assessor
from app.agents.diagnostician import (
    Diagnostician,
    DiagnosticState,
    build_nodes,
    finalize,
    propagate,
    select_probe,
)
from app.agents.planner import Planner
from app.agents.tutor import Tutor
from app.core.config import get_settings
from app.core.exceptions import AloError
from app.core.logging import get_logger, log_exception
from app.db.models import (
    AssessmentItem,
    Attempt,
    Concept,
    ConceptEdge,
    Curriculum,
    Enrollment,
    Mastery,
    Topic,
)
from app.db.session import session_scope
from app.graph.state import TutorState, current_plan_item
from app.llm import tracing
from app.schemas.agents import (
    AssessmentResult,
    ConceptContext,
    MisconceptionReport,
    NodeError,
    PlanItem,
    RetrievedChunk,
)
from app.schemas.events import (
    AssessmentEvent,
    ConceptStartedEvent,
    CurriculumEvent,
    DegradedEvent,
    DiagnosticEvent,
    InterruptEvent,
    MasteryEvent,
    NodeEnterEvent,
    TokenEvent,
    TutorDoneEvent,
)
from app.services.mastery import MASTERY_THRESHOLD, next_difficulty, update_mastery
from app.services.retrieval import retrieve_for_concept

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


def _emitter() -> Callable[[Any], None]:
    """Return the custom-stream writer, or a sink when nothing is listening.

    ``get_stream_writer`` raises outside a streaming invocation, which is
    exactly what happens in unit tests and when the graph is driven by a script
    rather than a WebSocket. Nodes should not care.
    """
    try:
        return get_stream_writer()
    except Exception:
        return lambda _: None


def emit(event: BaseModel) -> None:
    _emitter()(event.model_dump(mode="json"))


def _degrade(node: str, exc: Exception) -> dict[str, Any]:
    """Turn an exception into a recorded, surfaced degradation."""
    code = exc.code if isinstance(exc, AloError) else "unhandled"
    message = exc.message if isinstance(exc, AloError) else str(exc)
    log_exception(logger, exc, f"node degraded: {node}", node=node)
    tracing.record_event("node_degraded", node=node, code=code)
    emit(DegradedEvent(node=node, code=code, message=message))
    return {"errors": [NodeError(node=node, code=code, message=message)]}


# ---------------------------------------------------------------------------
# Shared loaders
# ---------------------------------------------------------------------------


async def load_concept_context(
    concept_id: uuid.UUID, topic: str, *, retrieve: bool = True
) -> ConceptContext:
    """Build the Tutor/Assessor input contract for one concept.

    Agents get this rather than an ORM object, so they hold no database session
    and stay testable without one.

    ``retrieve`` pulls the nearest ``concept_sources`` chunks by pgvector
    similarity (ADR-004). It is skipped for diagnostic probes: a probe asks
    what the learner already knows, and handing the model the documentation
    would produce a question written from the source rather than from the
    concept.
    """
    async with session_scope() as session:
        concept = await session.get(Concept, concept_id)
        if concept is None:
            raise AloError("concept disappeared from the curriculum", concept_id=str(concept_id))

        prerequisite_titles = (
            await session.scalars(
                select(Concept.title)
                .join(ConceptEdge, ConceptEdge.prerequisite_id == Concept.id)
                .where(ConceptEdge.concept_id == concept_id)
                .order_by(Concept.position)
            )
        ).all()

        sources: list[RetrievedChunk] = []
        if retrieve:
            objectives = " ".join(concept.objectives or [])
            chunks = await retrieve_for_concept(
                session,
                concept_id=concept_id,
                query=f"{concept.title}. {concept.summary} {objectives}".strip(),
            )
            sources = [
                RetrievedChunk(
                    url=chunk.url,
                    title=chunk.title,
                    content=chunk.content,
                    similarity=chunk.similarity,
                )
                for chunk in chunks
            ]

        return ConceptContext(
            concept_id=concept.id,
            slug=concept.slug,
            title=concept.title,
            summary=concept.summary,
            objectives=list(concept.objectives or []),
            difficulty=concept.difficulty,
            topic=topic,
            prerequisite_titles=list(prerequisite_titles),
            sources=sources,
        )


async def _load_diagnostic_graph(
    curriculum_id: uuid.UUID,
) -> dict[str, Any]:
    """Concepts plus edges, keyed by slug, for the Diagnostician."""
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(
                    Concept.id,
                    Concept.slug,
                    Concept.title,
                    Concept.summary,
                    Concept.difficulty,
                    Concept.position,
                )
                .where(Concept.curriculum_id == curriculum_id)
                .order_by(Concept.position)
            )
        ).all()

        prerequisite = Concept.__table__.alias("prerequisite")
        dependent = Concept.__table__.alias("dependent")
        edges = (
            await session.execute(
                select(prerequisite.c.slug, dependent.c.slug)
                .select_from(ConceptEdge)
                .join(prerequisite, prerequisite.c.id == ConceptEdge.prerequisite_id)
                .join(dependent, dependent.c.id == ConceptEdge.concept_id)
                .where(ConceptEdge.curriculum_id == curriculum_id)
            )
        ).all()

    return build_nodes(
        [(r[0], r[1], r[2], r[3], r[4], r[5]) for r in rows],
        [(e[0], e[1]) for e in edges],
    )


def _diagnostic_state(state: TutorState) -> DiagnosticState:
    """Rebuild the probing state from the checkpoint.

    Held as plain dicts and lists in :class:`TutorState` rather than as the
    dataclass, because everything in state has to survive a round trip through
    LangGraph's serialiser.
    """
    return DiagnosticState(
        estimates=dict(state.get("diagnostic_estimates") or {}),
        probed=list(state.get("diagnostic_probed") or []),
        last_correct=state.get("diagnostic_last_correct"),
        last_slug=state.get("diagnostic_last_slug"),
    )


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------


async def entry_node(state: TutorState) -> dict[str, Any]:
    """Load the facts the entry router branches on.

    A node rather than a bare conditional edge because it reads the database.
    Keeping the I/O here leaves :func:`route_entry` a pure function of state,
    which is what makes the three-way entry branch testable without Postgres.
    """
    emit(NodeEnterEvent(node="entry"))

    try:
        async with session_scope() as session:
            enrollment = await session.get(Enrollment, state["enrollment_id"])
            if enrollment is None:
                raise AloError("enrollment missing", enrollment_id=str(state["enrollment_id"]))

            curriculum = await session.get(Curriculum, enrollment.curriculum_id)
            if curriculum is None:
                raise AloError("curriculum missing", id=str(enrollment.curriculum_id))

            topic_row = await session.get(Topic, curriculum.topic_id)
            populated = await session.scalar(
                select(Concept.id).where(Concept.curriculum_id == curriculum.id).limit(1)
            )
            # No mastery row for this enrollment means nobody has measured this
            # learner on this curriculum yet. Cheaper and more honest than a
            # "diagnosed" flag that could disagree with the data it describes.
            measured = await session.scalar(
                select(Mastery.concept_id).where(Mastery.enrollment_id == enrollment.id).limit(1)
            )
            rows = (
                await session.execute(
                    select(Concept.slug, Mastery.score)
                    .join(Mastery, Mastery.concept_id == Concept.id)
                    .where(Mastery.enrollment_id == enrollment.id)
                )
            ).all()
    except Exception as exc:
        return {**_degrade("entry", exc), "end_reason": "plan_exhausted"}

    status = curriculum.status if populated is not None else "pending"
    mastery = {slug: score for slug, score in rows}

    if populated is not None:
        # A cache hit skips the architect node entirely (ADR-003), so this is
        # the only place the client would otherwise learn what it is being
        # taught from -- including whether the stored graph is degraded.
        metadata = curriculum.generation_metadata or {}
        emit(
            CurriculumEvent(
                curriculum_id=curriculum.id,
                topic=topic_row.raw_label if topic_row else state.get("topic", ""),
                status=status,
                concept_count=curriculum.concept_count,
                cached=True,
                grounded=bool(metadata.get("grounded", status == "grounded")),
                sources_retrieved=int(metadata.get("sources_retrieved", 0)),
                dag_repairs=int(metadata.get("dag_repairs", 0)),
                degraded_reason=str(metadata.get("degraded_reason", "")),
            )
        )

    return {
        "curriculum_id": curriculum.id,
        "curriculum_status": status,
        "topic": (topic_row.raw_label if topic_row else state.get("topic", "")),
        "diagnostic_complete": measured is not None,
        "mastery": mastery,
        "diagnostic_estimates": dict(mastery),
        "difficulty_level": enrollment.difficulty_level,
    }


async def architect_node(state: TutorState) -> dict[str, Any]:
    """Build the concept DAG for a topic nobody has studied yet.

    Runs once per normalized topic; every later learner takes the cached graph
    (ADR-003). This is the expensive, unreliable call the whole validation and
    repair apparatus exists to survive, so it degrades in three stages rather
    than failing: ungrounded if MCP is unreachable, flat difficulty ordering if
    the DAG cannot be repaired, and a clean end-of-session if the model cannot
    produce anything parseable at all.
    """
    emit(NodeEnterEvent(node="architect"))

    topic = state.get("topic", "")
    curriculum_id = state.get("curriculum_id")
    if curriculum_id is None:
        return {
            **_degrade("architect", AloError("no curriculum row to fill", topic=topic)),
            "end_reason": "plan_exhausted",
        }

    with tracing.trace_span("architect", input={"topic": topic}):
        try:
            async with session_scope() as session:
                result = await build_curriculum(
                    session, curriculum_id=curriculum_id, raw_topic=topic
                )
        except Exception as exc:
            # Nothing to teach from. End the session with the reason surfaced
            # rather than leaving the learner at a spinner (ADR-011).
            return {
                **_degrade("architect", exc),
                "curriculum_status": "degraded",
                "end_reason": "plan_exhausted",
            }

    emit(
        CurriculumEvent(
            curriculum_id=curriculum_id,
            topic=topic,
            status=result.status,
            concept_count=result.concept_count,
            cached=result.cached,
            grounded=result.grounded,
            sources_retrieved=result.sources_retrieved,
            dag_repairs=result.dag_repairs,
            degraded_reason=result.degraded_reason,
        )
    )
    if result.status == "degraded":
        # Loud, not silent (ADR-011). The learner is told the curriculum is
        # weaker than it should be, and why.
        emit(
            DegradedEvent(
                node="architect",
                code="curriculum_degraded",
                message=result.degraded_reason or "curriculum was generated without sources",
            )
        )

    logger.info(
        "curriculum ready",
        topic=topic,
        status=result.status,
        concepts=result.concept_count,
        grounded=result.grounded,
        dag_repairs=result.dag_repairs,
        first_pass_valid=result.first_pass_valid,
        cached=result.cached,
    )

    if result.concept_count == 0:
        return {
            **_degrade("architect", AloError("curriculum has no concepts", topic=topic)),
            "curriculum_status": "degraded",
            "end_reason": "plan_exhausted",
        }

    return {"curriculum_status": result.status, "curriculum_id": curriculum_id}


# ---------------------------------------------------------------------------
# Diagnostic probing (ARCHITECTURE.md section 2.2)
# ---------------------------------------------------------------------------


async def diagnose_node(state: TutorState) -> dict[str, Any]:
    """Choose the next probe, or finish the baseline and write it through.

    Selection and propagation are deterministic graph arithmetic; only the
    question itself comes from a model. Ending is decided here so that
    ``route_after_diagnose`` stays a pure function of state.
    """
    emit(NodeEnterEvent(node="diagnose"))

    settings = get_settings()
    curriculum_id = state.get("curriculum_id")
    if curriculum_id is None:
        return {"diagnostic_complete": True, "pending_probe": None}

    try:
        nodes = await _load_diagnostic_graph(curriculum_id)
    except Exception as exc:
        # A failed diagnostic is not a failed session: everything starts at
        # zero and the Planner teaches from the beginning.
        return {**_degrade("diagnose", exc), "diagnostic_complete": True, "pending_probe": None}

    if not nodes:
        return {"diagnostic_complete": True, "pending_probe": None}

    diagnostic = _diagnostic_state(state)
    probe_count = state.get("probe_count", 0)
    budget_spent = probe_count >= settings.diagnostic_probe_budget

    candidate = None if budget_spent else select_probe(nodes, diagnostic)

    if candidate is None:
        return await _finish_diagnostic(state, nodes, diagnostic, probe_count)

    with tracing.trace_span("diagnose", input={"concept": candidate.slug, "probe": probe_count}):
        try:
            # No retrieval: a probe measures what the learner already knows, and
            # writing it from the documentation produces a reading-comprehension
            # question instead of a diagnostic one.
            concept = await load_concept_context(
                candidate.concept_id, state.get("topic", ""), retrieve=False
            )
            item = await Diagnostician().write_probe(concept, difficulty=candidate.difficulty)
        except Exception as exc:
            logger.warning(
                "probe generation failed; ending the diagnostic early",
                concept=candidate.slug,
                error=str(exc),
            )
            degraded = _degrade("diagnose", exc)
            finished = await _finish_diagnostic(state, nodes, diagnostic, probe_count)
            return {**degraded, **finished}

    return {
        "pending_probe": item,
        "probe_concept_id": candidate.concept_id,
        "probe_concept_slug": candidate.slug,
    }


async def _finish_diagnostic(
    state: TutorState,
    nodes: dict[str, Any],
    diagnostic: DiagnosticState,
    probe_count: int,
) -> dict[str, Any]:
    """Fill in every unprobed concept and write the baseline through.

    The estimates are persisted to the ``mastery`` table, not just left in the
    checkpoint: ADR-012 makes the application tables the system of record, and
    a baseline that vanished when the thread was pruned would be worthless.
    """
    estimates = finalize(nodes, diagnostic)
    inferred = sum(
        1 for slug, score in estimates.items() if slug not in diagnostic.probed and score > 0.0
    )

    try:
        async with session_scope() as session:
            for slug, score in estimates.items():
                node = nodes[slug]
                row = await session.get(Mastery, (state["enrollment_id"], node.concept_id))
                if row is None:
                    session.add(
                        Mastery(
                            enrollment_id=state["enrollment_id"],
                            concept_id=node.concept_id,
                            score=score,
                            attempt_count=1 if slug in diagnostic.probed else 0,
                            correct_count=0,
                            streak=0,
                        )
                    )
                elif score > row.score:
                    # Never lower an existing measurement with an inference.
                    row.score = score
    except Exception as exc:
        log_exception(logger, exc, "could not persist the diagnostic baseline")

    emit(
        DiagnosticEvent(
            probes_used=probe_count,
            probed_slugs=list(diagnostic.probed),
            inferred_count=inferred,
            mastery=estimates,
            skipped=probe_count == 0,
        )
    )
    logger.info(
        "diagnostic complete",
        probes=probe_count,
        concepts=len(estimates),
        inferred=inferred,
        probed=diagnostic.probed,
    )

    return {
        "diagnostic_complete": True,
        "pending_probe": None,
        "probe_concept_id": None,
        "probe_concept_slug": None,
        "diagnostic_estimates": estimates,
        "mastery": estimates,
    }


def await_probe_node(state: TutorState) -> dict[str, Any]:
    """Suspend until the learner answers a diagnostic probe.

    Side-effect free and synchronous, exactly like ``await_learner`` and for
    the same reason (ADR-026): on resume LangGraph replays this node from its
    first line, and anything expensive here would be paid again per reconnect.
    """
    item = state.get("pending_probe")
    if item is None:
        return {}

    concept_id = state.get("probe_concept_id")
    payload = InterruptEvent(
        question=item.prompt,
        concept_id=concept_id if concept_id else uuid.UUID(int=0),
        kind=item.kind,
        difficulty=item.difficulty,
        purpose="diagnostic",
        concept_title=state.get("probe_concept_slug") or "",
    ).model_dump(mode="json")

    answer = interrupt(payload)
    return {"last_learner_input": str(answer) if answer is not None else ""}


async def score_probe_node(state: TutorState) -> dict[str, Any]:
    """Grade one probe and propagate the result across the DAG."""
    emit(NodeEnterEvent(node="score_probe"))

    item = state.get("pending_probe")
    slug = state.get("probe_concept_slug")
    concept_id = state.get("probe_concept_id")
    probe_count = state.get("probe_count", 0) + 1

    if item is None or slug is None or concept_id is None:
        return {"pending_probe": None, "probe_count": probe_count}

    curriculum_id = state.get("curriculum_id")
    diagnostic = _diagnostic_state(state)

    with tracing.trace_span("score_probe", input={"concept": slug}):
        try:
            nodes = await _load_diagnostic_graph(curriculum_id) if curriculum_id else {}
            concept = await load_concept_context(concept_id, state.get("topic", ""), retrieve=False)
            grade = await Diagnostician().grade_probe(
                item, state.get("last_learner_input") or "", concept=concept
            )
            score = grade.score
        except Exception as exc:
            # An ungradeable probe is not evidence of anything, but it must not
            # stall the loop either -- record nothing, count the probe, move on.
            logger.warning(
                "probe grading failed; skipping this probe", concept=slug, error=str(exc)
            )
            return {
                **_degrade("score_probe", exc),
                "pending_probe": None,
                "probe_concept_id": None,
                "probe_concept_slug": None,
                "probe_count": probe_count,
                "diagnostic_estimates": {**diagnostic.estimates, slug: 0.0},
                "diagnostic_probed": [*diagnostic.probed, slug],
                "diagnostic_last_slug": slug,
                "diagnostic_last_correct": False,
            }

    if slug in nodes:
        propagate(nodes, diagnostic, slug=slug, score=score)
    else:  # pragma: no cover -- the graph changed under us
        diagnostic.estimates[slug] = score
        diagnostic.probed.append(slug)
        diagnostic.last_slug = slug
        diagnostic.last_correct = score >= MASTERY_THRESHOLD

    logger.info(
        "probe scored",
        concept=slug,
        score=score,
        confidence=grade.confidence,
        probe=probe_count,
        covered=len(diagnostic.estimates),
    )

    return {
        "pending_probe": None,
        "probe_concept_id": None,
        "probe_concept_slug": None,
        "probe_count": probe_count,
        "last_learner_input": None,
        "diagnostic_estimates": dict(diagnostic.estimates),
        "diagnostic_probed": list(diagnostic.probed),
        "diagnostic_last_slug": diagnostic.last_slug,
        "diagnostic_last_correct": diagnostic.last_correct,
    }


async def plan_node(state: TutorState) -> dict[str, Any]:
    """Select what to work on next from the DAG frontier."""
    emit(NodeEnterEvent(node="plan"))

    with tracing.trace_span("plan", input={"topic": state.get("topic")}):
        try:
            async with session_scope() as session:
                enrollment = await session.get(Enrollment, state["enrollment_id"])
                if enrollment is None:
                    raise AloError("enrollment missing", enrollment_id=str(state["enrollment_id"]))

                items = await Planner().plan(
                    session,
                    curriculum_id=enrollment.curriculum_id,
                    enrollment_id=enrollment.id,
                    difficulty_level=enrollment.difficulty_level,
                )
                difficulty_level = enrollment.difficulty_level
        except Exception as exc:
            return {**_degrade("plan", exc), "end_reason": "plan_exhausted"}

    if not items:
        logger.info("plan empty; nothing left to teach", session_id=str(state["session_id"]))
        return {"plan": [], "plan_cursor": 0, "end_reason": "plan_exhausted"}

    first = items[0]
    return {
        "plan": items,
        "plan_cursor": 0,
        "current_concept_id": first.concept_id,
        "current_concept_slug": first.concept_slug,
        "mode": first.mode,
        "difficulty_level": difficulty_level,
        # A fresh plan supersedes any outstanding remediation decision.
        "end_reason": None,
    }


async def teach_node(state: TutorState) -> dict[str, Any]:
    """Stream a lesson, then produce the question the learner will answer.

    Item generation lives here rather than in ``assess`` because the question
    has to exist before the interrupt -- ``await_learner`` needs something to
    show, and by the time ``assess`` runs the answer has already been given.
    """
    emit(NodeEnterEvent(node="teach"))

    concept_id = state.get("current_concept_id")
    if concept_id is None:
        return {
            **_degrade("teach", AloError("no concept selected")),
            "end_reason": "plan_exhausted",
        }

    mode = state.get("mode", "teach")
    item = current_plan_item(state)
    difficulty = item.target_difficulty if item else state.get("difficulty_level", 3)

    with tracing.trace_span("teach", input={"concept_id": str(concept_id), "mode": mode}):
        try:
            concept = await load_concept_context(concept_id, state.get("topic", ""))

            emit(
                ConceptStartedEvent(
                    concept_id=concept.concept_id,
                    concept_slug=concept.slug,
                    concept_title=concept.title,
                    mode=mode,
                    difficulty=difficulty,
                    source=item.source if item else "frontier",
                    reason=item.reason if item else "",
                )
            )

            misconception = _latest_misconception(state) if mode == "remediate" else None

            turn = await Tutor().teach(
                concept,
                mode=mode,
                difficulty=difficulty,
                misconception=misconception,
                emit=lambda chunk: emit(TokenEvent(text=chunk)),
            )
            emit(TutorDoneEvent(concept_id=concept.concept_id, text=turn.text))

            spec = await get_assessor().generate_item(
                concept, difficulty=difficulty, mode=mode, lesson=turn.text
            )
            spec.item_id = await _persist_item(concept.concept_id, spec)
        except Exception as exc:
            # Nothing to ask, so nothing to wait for. End cleanly with the
            # degradation recorded rather than interrupting on an empty prompt.
            return {**_degrade("teach", exc), "end_reason": "completed"}

    return {
        "last_tutor_output": turn.text,
        "pending_item": spec,
        "last_learner_input": None,
        "last_assessment": None,
    }


def await_learner_node(state: TutorState) -> dict[str, Any]:
    """Suspend until the learner answers.

    Everything before this line in the turn is already checkpointed. Once
    ``interrupt`` is reached the thread is durable: the socket can drop, the
    process can be killed, and the session resumes here with full context.

    Deliberately synchronous and side-effect free -- see the module docstring.
    """
    item = state.get("pending_item")
    if item is None:
        return {"end_reason": "completed"}

    concept_id = state.get("current_concept_id")
    payload = InterruptEvent(
        question=item.prompt,
        item_id=item.item_id,
        concept_id=concept_id if concept_id else uuid.UUID(int=0),
        kind=item.kind,
        difficulty=item.difficulty,
    ).model_dump(mode="json")

    answer = interrupt(payload)

    return {"last_learner_input": str(answer) if answer is not None else ""}


async def assess_node(state: TutorState) -> dict[str, Any]:
    """Grade the answer and, when it is wrong, name the misconception."""
    emit(NodeEnterEvent(node="assess"))

    item = state.get("pending_item")
    answer = state.get("last_learner_input")
    concept_id = state.get("current_concept_id")

    if item is None or concept_id is None:
        return {**_degrade("assess", AloError("nothing to assess")), "end_reason": "completed"}

    mode = state.get("mode", "teach")

    with tracing.trace_span("assess", input={"concept_id": str(concept_id), "mode": mode}):
        try:
            concept = await load_concept_context(concept_id, state.get("topic", ""))
            result = await get_assessor().grade(item, answer or "", concept=concept, mode=mode)
        except Exception as exc:
            # A grader that cannot grade is not a failed session (ADR-011).
            degraded = _degrade("assess", exc)
            return {
                **degraded,
                "last_assessment": AssessmentResult(
                    concept_id=concept_id,
                    item_id=item.item_id,
                    grading_method="could_not_evaluate",
                    feedback="That answer could not be graded just now.",
                    mode=mode,
                    difficulty=item.difficulty,
                ),
            }

    emit(
        AssessmentEvent(
            concept_id=result.concept_id,
            score=result.score,
            is_correct=result.is_correct,
            feedback=result.feedback,
            grading_method=result.grading_method,
            misconception=result.misconception,
        )
    )
    return {"last_assessment": result}


async def track_node(state: TutorState) -> dict[str, Any]:
    """The Progress Tracker. Deterministic -- ADR-013.

    Mastery, difficulty modulation and the escalation guard are arithmetic and
    stay that way. The only model call anywhere near progress is the end-of-
    session summary, which is not this node.

    Writes through to the application tables, because the checkpoint is not the
    system of record for learner state (ADR-012).
    """
    emit(NodeEnterEvent(node="track"))

    settings = get_settings()
    result = state.get("last_assessment")
    slug = state.get("current_concept_slug") or ""
    concept_id = state.get("current_concept_id")
    turn_count = state.get("turn_count", 0) + 1

    updates: dict[str, Any] = {"turn_count": turn_count}

    if result is None or concept_id is None:
        updates["end_reason"] = "completed"
        return updates

    remediation_count = dict(state.get("remediation_count", {}))
    mastery_map = dict(state.get("mastery", {}))
    misconceptions = list(state.get("open_misconceptions", []))

    with tracing.trace_span("track", input={"concept": slug, "score": result.score}):
        try:
            async with session_scope() as session:
                enrollment = await session.get(Enrollment, state["enrollment_id"])
                if enrollment is None:
                    raise AloError("enrollment missing")

                row = await session.get(Mastery, (enrollment.id, concept_id))
                if row is None:
                    row = Mastery(
                        enrollment_id=enrollment.id,
                        concept_id=concept_id,
                        score=0.0,
                        attempt_count=0,
                        correct_count=0,
                        streak=0,
                    )
                    session.add(row)
                    await session.flush()

                previous = row.score

                # 'could_not_evaluate' must move nothing: it is neither
                # evidence of knowing nor of not knowing.
                if result.evaluated:
                    outcome = update_mastery(
                        previous,
                        score=result.score,
                        is_correct=result.is_correct,
                        streak=row.streak,
                    )
                    row.score = outcome.score
                    row.streak = outcome.streak
                    row.attempt_count += 1
                    row.correct_count += 1 if result.is_correct else 0
                    row.last_assessed_at = datetime.now(UTC)

                    enrollment.difficulty_level = next_difficulty(
                        enrollment.difficulty_level, streak=outcome.streak
                    )
                    enrollment.last_active_at = datetime.now(UTC)

                    if not result.is_correct:
                        remediation_count[slug] = remediation_count.get(slug, 0) + 1
                        # Escalation guard: without this, route_next can send a
                        # struggling learner back to the same concept forever.
                        if remediation_count[slug] >= settings.max_remediation_attempts:
                            row.is_blocked = True
                            logger.info(
                                "escalation guard fired; concept blocked",
                                concept=slug,
                                attempts=remediation_count[slug],
                            )
                            tracing.record_event(
                                "escalation_guard",
                                concept=slug,
                                attempts=remediation_count[slug],
                            )
                    else:
                        remediation_count.pop(slug, None)

                    mastery_map[slug] = row.score
                    current_score = row.score
                    streak = row.streak
                    is_blocked = row.is_blocked
                else:
                    current_score = previous
                    streak = row.streak
                    is_blocked = row.is_blocked

                session.add(
                    Attempt(
                        session_id=state["session_id"],
                        enrollment_id=enrollment.id,
                        concept_id=concept_id,
                        item_id=result.item_id,
                        learner_answer=state.get("last_learner_input") or "",
                        score=result.score,
                        is_correct=result.is_correct,
                        grading_method=result.grading_method,
                        feedback=result.feedback,
                        mode=result.mode,
                        difficulty=result.difficulty,
                        latency_ms=result.latency_ms,
                    )
                )
                difficulty_level = enrollment.difficulty_level
        except Exception as exc:
            return {**updates, **_degrade("track", exc)}

    emit(
        MasteryEvent(
            concept_id=concept_id,
            concept_slug=slug,
            previous=previous,
            current=current_score,
            streak=streak,
            is_blocked=is_blocked,
        )
    )

    if result.misconception is not None:
        # Stage 3 embeds this and deduplicates it against the canonical ledger.
        # For now it rides in state so the Tutor can remediate against it.
        misconceptions = [*misconceptions[-4:], result.misconception]

    mastered = current_score >= MASTERY_THRESHOLD
    should_remediate = (
        result.evaluated
        and not result.is_correct
        and not mastered
        and not is_blocked
        and remediation_count.get(slug, 0) < settings.max_remediation_attempts
    )

    updates.update(
        {
            "mastery": mastery_map,
            "remediation_count": remediation_count,
            "open_misconceptions": misconceptions,
            "difficulty_level": difficulty_level,
            "mode": "remediate" if should_remediate else "teach",
        }
    )

    if turn_count >= settings.session_turn_budget:
        logger.info("turn budget reached", turn_count=turn_count)
        updates["end_reason"] = "turn_budget"

    return updates


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def route_entry(state: TutorState) -> str:
    """The three-way entry branch of ARCHITECTURE.md section 3.

    Pure function of state -- ``entry_node`` already did the reading -- so the
    branch can be tested without a database or a model.
    """
    if state.get("end_reason"):
        return "end"
    if state.get("curriculum_status") == "pending":
        return "architect"
    if not state.get("diagnostic_complete") and get_settings().diagnostic_enabled:
        return "diagnose"
    return "plan"


def route_after_architect(state: TutorState) -> str:
    """Diagnose a freshly built curriculum unless something already failed."""
    if state.get("end_reason"):
        return "end"
    if not state.get("diagnostic_complete") and get_settings().diagnostic_enabled:
        return "diagnose"
    return "plan"


def route_after_diagnose(state: TutorState) -> str:
    """Ask the probe that was just written, or start teaching.

    ``diagnose`` decides whether probing continues by either producing a
    ``pending_probe`` or not, so this only has to read the outcome.
    """
    if state.get("end_reason"):
        return "end"
    if state.get("pending_probe") is not None:
        return "await_probe"
    return "plan"


def route_after_plan(state: TutorState) -> str:
    """Teach what was planned, or end if the frontier is empty."""
    if state.get("end_reason"):
        return "end"
    if not state.get("plan"):
        return "end"
    return "teach"


def route_next(state: TutorState) -> str:
    """The loop decision of ARCHITECTURE.md section 3.

    Reads only state, so it is fully testable without a database or a model.
    ``track`` has already decided whether remediation is warranted and applied
    the escalation guard; this function just follows that decision.
    """
    if state.get("end_reason"):
        return "end"
    if state.get("mode") == "remediate":
        return "teach"
    return "plan"


def _latest_misconception(state: TutorState) -> MisconceptionReport | None:
    misconceptions = state.get("open_misconceptions") or []
    return misconceptions[-1] if misconceptions else None


async def _persist_item(concept_id: uuid.UUID, spec: Any) -> uuid.UUID:
    """Store a generated item so attempts can reference it."""
    async with session_scope() as session:
        row = AssessmentItem(
            concept_id=concept_id,
            kind=spec.kind,
            difficulty=spec.difficulty,
            prompt=spec.prompt,
            rubric={"criteria": [c.model_dump() for c in spec.criteria]},
            reference_answer=spec.reference_answer,
        )
        session.add(row)
        await session.flush()
        return row.id


__all__ = [
    "PlanItem",
    "architect_node",
    "assess_node",
    "await_learner_node",
    "await_probe_node",
    "diagnose_node",
    "entry_node",
    "plan_node",
    "route_after_architect",
    "route_after_diagnose",
    "route_after_plan",
    "route_entry",
    "route_next",
    "score_probe_node",
    "teach_node",
    "track_node",
]
