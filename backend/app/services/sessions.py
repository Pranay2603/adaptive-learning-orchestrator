"""Session lifecycle.

Creates the rows that bind a learner to a curriculum and a LangGraph thread.
``sessions.thread_id`` is the join between the two persistence layers of
ADR-012 -- given a session row the graph can be resumed, and given a session
row the dashboard can report without touching a checkpoint.

Authentication is M6. Until then a session is started for a learner identified
by email, created on demand. Nothing here should survive that change unmodified
and it is marked accordingly.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.architect import ensure_curriculum, normalize_topic
from app.core.exceptions import SessionNotFoundError
from app.core.logging import get_logger
from app.db.models import Concept, Curriculum, Enrollment, Learner, Mastery, Session, Topic

logger = get_logger(__name__)

#: Placeholder identity used until JWT auth lands in M6.
DEV_LEARNER_EMAIL = "learner@localhost"
DEV_LEARNER_NAME = "Local Learner"

#: Used when a caller supplies no topic. Only a default -- any topic is legal
#: (ADR-002), and this one exists so the demo scripts have something to name.
DEFAULT_TOPIC = "Python closures"


@dataclass(frozen=True, slots=True)
class StartedSession:
    session_id: uuid.UUID
    thread_id: str
    learner_id: uuid.UUID
    enrollment_id: uuid.UUID
    curriculum_id: uuid.UUID
    curriculum_status: str
    topic: str
    difficulty_level: int
    mastery: dict[str, float]
    #: True when an existing suspended session was picked up rather than a new
    #: one created. The product claim lives here.
    resumed: bool


async def ensure_learner(session: AsyncSession, email: str | None = None) -> Learner:
    """Fetch or create a learner. Replaced by real auth in M6."""
    address = (email or DEV_LEARNER_EMAIL).strip().lower()
    learner = await session.scalar(select(Learner).where(Learner.email == address))
    if learner is not None:
        return learner

    learner = Learner(
        email=address,
        display_name=DEV_LEARNER_NAME if address == DEV_LEARNER_EMAIL else address.split("@")[0],
    )
    session.add(learner)
    await session.flush()
    logger.info("learner created", learner_id=str(learner.id), email=address)
    return learner


async def ensure_enrollment(
    session: AsyncSession, *, learner: Learner, curriculum: Curriculum
) -> Enrollment:
    """Fetch or create the learner's enrollment on a curriculum.

    ADR-017 allows several concurrent enrollments per learner; the unique
    constraint is per (learner, curriculum), not per learner.
    """
    enrollment = await session.scalar(
        select(Enrollment).where(
            Enrollment.learner_id == learner.id,
            Enrollment.curriculum_id == curriculum.id,
        )
    )
    if enrollment is not None:
        return enrollment

    enrollment = Enrollment(
        learner_id=learner.id,
        curriculum_id=curriculum.id,
        status="active",
        difficulty_level=3,
        last_active_at=datetime.now(UTC),
    )
    session.add(enrollment)
    await session.flush()
    logger.info(
        "enrollment created",
        enrollment_id=str(enrollment.id),
        learner_id=str(learner.id),
        curriculum_id=str(curriculum.id),
    )
    return enrollment


async def load_mastery_map(session: AsyncSession, enrollment_id: uuid.UUID) -> dict[str, float]:
    """Mastery by concept slug, for seeding the graph's working copy."""
    rows = (
        await session.execute(
            select(Concept.slug, Mastery.score)
            .join(Mastery, Mastery.concept_id == Concept.id)
            .where(Mastery.enrollment_id == enrollment_id)
        )
    ).all()
    return {slug: score for slug, score in rows}


async def start_session(
    session: AsyncSession,
    *,
    learner_email: str | None = None,
    topic: str | None = None,
    resume: bool = True,
) -> StartedSession:
    """Start a tutoring session on any topic, resuming a suspended one if there is one.

    The curriculum row is created here as ``pending`` when the topic is new
    (ADR-002/ADR-003). It is deliberately **not** generated here: generation
    takes tens of seconds on the free tier, and doing it inside this request
    would mean a blocked POST with nothing to show for it. The ``architect``
    graph node fills it in once the learner is attached to the WebSocket and
    can watch it happen.

    Resumption is scoped to the enrollment, so a learner with three topics in
    flight (ADR-017) resumes the one they asked for rather than the most recent.
    """
    learner = await ensure_learner(session, learner_email)
    raw_topic = (topic or DEFAULT_TOPIC).strip() or DEFAULT_TOPIC
    curriculum = await ensure_curriculum(session, raw_topic)
    enrollment = await ensure_enrollment(session, learner=learner, curriculum=curriculum)

    topic_row = await session.get(Topic, curriculum.topic_id)
    topic_label = topic_row.raw_label if topic_row else raw_topic

    existing: Session | None = None
    if resume:
        existing = await session.scalar(
            select(Session)
            .where(
                Session.learner_id == learner.id,
                Session.enrollment_id == enrollment.id,
                Session.status.in_(("active", "suspended")),
            )
            .order_by(Session.created_at.desc())
            .limit(1)
        )

    mastery = await load_mastery_map(session, enrollment.id)

    if existing is not None:
        existing.status = "active"
        enrollment.last_active_at = datetime.now(UTC)
        logger.info(
            "session resumed",
            session_id=str(existing.id),
            thread_id=existing.thread_id,
            turn_count=existing.turn_count,
        )
        return StartedSession(
            session_id=existing.id,
            thread_id=existing.thread_id,
            learner_id=learner.id,
            enrollment_id=enrollment.id,
            curriculum_id=curriculum.id,
            curriculum_status=curriculum.status,
            topic=topic_label,
            difficulty_level=enrollment.difficulty_level,
            mastery=mastery,
            resumed=True,
        )

    record = Session(
        learner_id=learner.id,
        enrollment_id=enrollment.id,
        # Prefixed and unique. This is the LangGraph thread id, and it is the
        # only handle needed to resume the graph.
        thread_id=f"session-{uuid.uuid4()}",
        status="active",
        started_at=datetime.now(UTC),
    )
    session.add(record)
    await session.flush()

    logger.info(
        "session created",
        session_id=str(record.id),
        thread_id=record.thread_id,
        topic=normalize_topic(raw_topic),
        curriculum_status=curriculum.status,
    )
    return StartedSession(
        session_id=record.id,
        thread_id=record.thread_id,
        learner_id=learner.id,
        enrollment_id=enrollment.id,
        curriculum_id=curriculum.id,
        curriculum_status=curriculum.status,
        topic=topic_label,
        difficulty_level=enrollment.difficulty_level,
        mastery=mastery,
        resumed=False,
    )


async def get_session(session: AsyncSession, session_id: uuid.UUID) -> Session:
    record = await session.get(Session, session_id)
    if record is None:
        raise SessionNotFoundError("no such session", session_id=str(session_id))
    return record


async def mark_suspended(session: AsyncSession, session_id: uuid.UUID, turn_count: int) -> None:
    """Record that the socket went away with the thread still mid-flight.

    Not a failure. The checkpoint already holds everything needed to resume
    (ARCHITECTURE.md section 7); this only keeps the application tables honest
    about what the learner will see on the dashboard.
    """
    record = await session.get(Session, session_id)
    if record is None:
        return
    record.status = "suspended"
    record.turn_count = turn_count


async def mark_completed(
    session: AsyncSession,
    session_id: uuid.UUID,
    *,
    turn_count: int,
    summary: str | None = None,
) -> None:
    record = await session.get(Session, session_id)
    if record is None:
        return
    record.status = "completed"
    record.turn_count = turn_count
    record.ended_at = datetime.now(UTC)
    if summary:
        record.summary = summary
