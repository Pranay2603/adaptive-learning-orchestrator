"""Graph nodes.

    plan ─► teach ─► await_learner ─► assess ─► track ─► route_next
                     (interrupt)                            │
                        ┌───────────────────────────────────┤
                        ├─► teach   remediation on the same concept
                        ├─► plan    advance
                        └─► END     turn budget spent, or nothing left to do

**Why ``await_learner`` is its own node.** LangGraph re-executes a node from its
first line when a thread resumes, so an ``interrupt()`` placed at the end of
``teach`` would re-run the lesson generation on every resume -- two LLM calls
and a second copy of the lesson streamed to the learner. Isolating the
interrupt in a node that does nothing else makes resuming free and idempotent.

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

from app.agents.assessor import get_assessor
from app.agents.planner import Planner
from app.agents.tutor import Tutor
from app.core.config import get_settings
from app.core.exceptions import AloError
from app.core.logging import get_logger, log_exception
from app.db.models import AssessmentItem, Attempt, Concept, ConceptEdge, Enrollment, Mastery
from app.db.session import session_scope
from app.graph.state import TutorState, current_plan_item
from app.llm import tracing
from app.schemas.agents import (
    AssessmentResult,
    ConceptContext,
    MisconceptionReport,
    NodeError,
    PlanItem,
)
from app.schemas.events import (
    AssessmentEvent,
    ConceptStartedEvent,
    DegradedEvent,
    InterruptEvent,
    MasteryEvent,
    NodeEnterEvent,
    TokenEvent,
    TutorDoneEvent,
)
from app.services.mastery import MASTERY_THRESHOLD, next_difficulty, update_mastery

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


async def load_concept_context(concept_id: uuid.UUID, topic: str) -> ConceptContext:
    """Build the Tutor/Assessor input contract for one concept.

    Agents get this rather than an ORM object, so they hold no database session
    and stay testable without one.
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

        return ConceptContext(
            concept_id=concept.id,
            slug=concept.slug,
            title=concept.title,
            summary=concept.summary,
            objectives=list(concept.objectives or []),
            difficulty=concept.difficulty,
            topic=topic,
            prerequisite_titles=list(prerequisite_titles),
        )


# ---------------------------------------------------------------------------
# Nodes
# ---------------------------------------------------------------------------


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
    "assess_node",
    "await_learner_node",
    "plan_node",
    "route_after_plan",
    "route_next",
    "teach_node",
    "track_node",
]
