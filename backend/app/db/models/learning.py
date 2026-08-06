"""Durable learner state: enrollments, mastery, FSRS cards, sessions.

This is the half of ADR-012 that the dashboard queries. None of it may live
only in a LangGraph checkpoint -- the graph holds a working copy, the Progress
Tracker writes through to here, and here is the system of record.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, Timestamps, UuidPk

if TYPE_CHECKING:
    from app.db.models.assessment import Attempt
    from app.db.models.curriculum import Curriculum
    from app.db.models.learner import Learner

ENROLLMENT_STATUSES = ("active", "paused", "completed")
SESSION_STATUSES = ("active", "suspended", "completed", "abandoned")
#: FSRS card states. 'new' means never reviewed.
CARD_STATES = ("new", "learning", "review", "relearning")


class Enrollment(UuidPk, Timestamps, Base):
    """A learner working through one curriculum.

    ADR-017: a learner may hold several of these at once, and the FSRS due
    queue spans all of them.
    """

    __tablename__ = "enrollments"
    __table_args__ = (
        UniqueConstraint(
            "learner_id",
            "curriculum_id",
            name="uq_enrollments_learner_id_curriculum_id",
        ),
        CheckConstraint(
            "status IN ('active', 'paused', 'completed')",
            name="status_valid",
        ),
        CheckConstraint("difficulty_level BETWEEN 1 AND 5", name="difficulty_in_range"),
    )

    learner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("learners.id", ondelete="CASCADE"),
        index=True,
    )
    curriculum_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("curricula.id", ondelete="CASCADE"),
        index=True,
    )

    status: Mapped[str] = mapped_column(String(20), server_default=text("'active'"))

    #: The pace/difficulty adaptation signal of ADR-007. Raised on a success
    #: streak, lowered on repeated failure, by the deterministic tracker.
    difficulty_level: Mapped[int] = mapped_column(Integer, server_default=text("3"))

    last_active_at: Mapped[datetime | None] = mapped_column(default=None)

    learner: Mapped[Learner] = relationship(back_populates="enrollments")
    curriculum: Mapped[Curriculum] = relationship(back_populates="enrollments")
    mastery_records: Mapped[list[Mastery]] = relationship(
        back_populates="enrollment",
        cascade="all, delete-orphan",
    )
    review_cards: Mapped[list[ReviewCard]] = relationship(
        back_populates="enrollment",
        cascade="all, delete-orphan",
    )


class Mastery(Timestamps, Base):
    """Per-concept mastery estimate, 0..1.

    Composite primary key rather than a surrogate id: there is exactly one
    mastery row per (enrollment, concept), and making that a key rather than a
    unique constraint means an upsert cannot create a duplicate.
    """

    __tablename__ = "mastery"
    __table_args__ = (
        CheckConstraint("score >= 0 AND score <= 1", name="score_in_unit_interval"),
        Index("ix_mastery_enrollment_id_score", "enrollment_id", "score"),
    )

    enrollment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("enrollments.id", ondelete="CASCADE"),
        primary_key=True,
    )
    concept_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
        primary_key=True,
    )

    score: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    attempt_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    correct_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    #: Consecutive successes/failures, feeding difficulty modulation.
    streak: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    #: Set by the escalation guard when remediation on this concept has been
    #: attempted too many times (ARCHITECTURE.md section 3). The Planner skips
    #: blocked concepts instead of ping-ponging on them.
    is_blocked: Mapped[bool] = mapped_column(server_default=text("false"))

    last_assessed_at: Mapped[datetime | None] = mapped_column(default=None)

    enrollment: Mapped[Enrollment] = relationship(back_populates="mastery_records")


class ReviewCard(UuidPk, Timestamps, Base):
    """FSRS scheduling state for one concept (ADR-018)."""

    __tablename__ = "review_cards"
    __table_args__ = (
        UniqueConstraint(
            "enrollment_id",
            "concept_id",
            name="uq_review_cards_enrollment_id_concept_id",
        ),
        CheckConstraint(
            "state IN ('new', 'learning', 'review', 'relearning')",
            name="state_valid",
        ),
        # The due-queue query: "everything due for this learner, right now,
        # across every enrollment". This index is the reason learner_id is
        # denormalized onto this table.
        Index("ix_review_cards_learner_id_due_at", "learner_id", "due_at"),
    )

    #: Denormalized from ``enrollments.learner_id``. The due queue is
    #: cross-enrollment by design (ADR-017), and joining through enrollments on
    #: every dashboard load to recover a column we already know is wasteful.
    #: Kept consistent by only ever writing cards through the tracker.
    learner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("learners.id", ondelete="CASCADE"),
    )
    enrollment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("enrollments.id", ondelete="CASCADE"),
        index=True,
    )
    concept_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
    )

    # --- FSRS state. Names match the algorithm's own terminology. ---
    #: Days until retrievability decays to the target threshold.
    stability: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    #: FSRS difficulty, 1..10. Distinct from the 1..5 pedagogical difficulty on
    #: concepts and enrollments -- same word, different scale, do not conflate.
    difficulty: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    state: Mapped[str] = mapped_column(String(20), server_default=text("'new'"))
    reps: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    lapses: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    due_at: Mapped[datetime | None] = mapped_column(default=None, index=True)
    last_review_at: Mapped[datetime | None] = mapped_column(default=None)

    enrollment: Mapped[Enrollment] = relationship(back_populates="review_cards")


class Session(UuidPk, Timestamps, Base):
    """One tutoring session.

    ``thread_id`` is the join between the two persistence layers: it is the
    LangGraph thread whose checkpoints hold the conversation and current node.
    Given a session row, the graph can be resumed; given a checkpoint, nothing
    can be reported on. Hence both.
    """

    __tablename__ = "sessions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'suspended', 'completed', 'abandoned')",
            name="status_valid",
        ),
        Index("ix_sessions_learner_id_created_at", "learner_id", "created_at"),
    )

    learner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("learners.id", ondelete="CASCADE"),
        index=True,
    )
    enrollment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("enrollments.id", ondelete="CASCADE"),
        index=True,
    )

    #: LangGraph thread id. Unique, and the only handle needed to resume.
    thread_id: Mapped[str] = mapped_column(String(100), unique=True, index=True)

    status: Mapped[str] = mapped_column(String(20), server_default=text("'active'"))
    turn_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    started_at: Mapped[datetime | None] = mapped_column(default=None)
    ended_at: Mapped[datetime | None] = mapped_column(default=None)

    #: The one LLM-written artefact the otherwise-deterministic tracker
    #: produces (ADR-013).
    summary: Mapped[str | None] = mapped_column(Text, default=None)

    learner: Mapped[Learner] = relationship(back_populates="sessions")
    attempts: Mapped[list[Attempt]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
    )
