"""Assessment items, attempts, and the misconception ledger.

The misconception tables carry the richest adaptation signal in the system
(ADR-007). Two tables rather than one, deliberately:

``misconceptions``
    Canonical, shared across every learner. "Thinks a Python closure captures
    by value" is one row no matter how many learners exhibit it. Carries the
    embedding used to collapse near-duplicate reports.

``learner_misconceptions``
    The per-learner ledger pointing at canonical entries: open or closed, how
    often, first and last seen.

Collapsing these into one table is what produces a ledger of thousands of
near-identical rows that nobody can read -- exactly what the pgvector dedup
step exists to prevent.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pgvector.sqlalchemy import Vector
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
from app.db.models.curriculum import EMBEDDING_DIM

if TYPE_CHECKING:
    from app.db.models.curriculum import Concept
    from app.db.models.learner import Learner
    from app.db.models.learning import Session

#: How an attempt was graded. 'could_not_evaluate' is a first-class outcome,
#: not an error state -- ADR-011 requires a failed grader never fail a session.
GRADING_METHODS = ("rubric", "execution", "could_not_evaluate")
#: 'code' items route to the sandbox from M4; 'conceptual' keep the rubric path.
ITEM_KINDS = ("conceptual", "code")
MISCONCEPTION_STATUSES = ("open", "closed")


class AssessmentItem(UuidPk, Timestamps, Base):
    """A generated question, cached per concept and difficulty."""

    __tablename__ = "assessment_items"
    __table_args__ = (
        CheckConstraint("kind IN ('conceptual', 'code')", name="kind_valid"),
        CheckConstraint("difficulty BETWEEN 1 AND 5", name="difficulty_in_range"),
        Index("ix_assessment_items_concept_id_difficulty", "concept_id", "difficulty"),
    )

    concept_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
    )

    kind: Mapped[str] = mapped_column(String(20), server_default=text("'conceptual'"))
    difficulty: Mapped[int] = mapped_column(Integer, server_default=text("3"))

    prompt: Mapped[str] = mapped_column(Text)
    #: Structured grading criteria. The Assessor grades against this rather
    #: than against free-form "is this right?", which is what makes rubric
    #: grading reproducible enough to test.
    rubric: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    reference_answer: Mapped[str | None] = mapped_column(Text, default=None)

    #: Populated in M4 for code items, alongside the item so generation happens
    #: once. Null for conceptual items and for everything created before M4.
    test_cases: Mapped[list[dict[str, Any]] | None] = mapped_column(default=None)

    concept: Mapped[Concept] = relationship(back_populates="assessment_items")


class Misconception(UuidPk, Timestamps, Base):
    """A canonical, named misconception shared across learners."""

    __tablename__ = "misconceptions"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_misconceptions_slug"),
        Index(
            "ix_misconceptions_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    slug: Mapped[str] = mapped_column(String(160))
    #: Human-readable name. This is the "named" in "named misconception" -- the
    #: whole point is that a wrong answer produces this rather than "incorrect".
    label: Mapped[str] = mapped_column(String(300))
    description: Mapped[str] = mapped_column(Text, server_default=text("''"))

    #: Nullable: a misconception can span concepts, and the same one may recur
    #: across curricula for different topics.
    concept_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("concepts.id", ondelete="SET NULL"),
        default=None,
        index=True,
    )

    #: Embedding of label + description, used to match a newly classified
    #: misconception against existing canonical entries by cosine similarity.
    embedding: Mapped[Any | None] = mapped_column(Vector(EMBEDDING_DIM), default=None)

    #: How many learner reports collapsed into this entry. The ratio of the sum
    #: of these to the row count is the M3 dedup number.
    occurrence_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))


class LearnerMisconception(UuidPk, Timestamps, Base):
    """One learner's standing on one canonical misconception."""

    __tablename__ = "learner_misconceptions"
    __table_args__ = (
        # Named by hand: the naming convention would generate a 66-character
        # identifier and Postgres truncates at 63.
        UniqueConstraint(
            "learner_id",
            "misconception_id",
            "concept_id",
            name="uq_learner_misconceptions_learner_misconception_concept",
        ),
        CheckConstraint("status IN ('open', 'closed')", name="status_valid"),
        # The Planner's remediation queue: open entries for this learner.
        Index("ix_learner_misconceptions_learner_id_status", "learner_id", "status"),
    )

    learner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("learners.id", ondelete="CASCADE"),
    )
    enrollment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("enrollments.id", ondelete="CASCADE"),
        index=True,
    )
    misconception_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("misconceptions.id", ondelete="CASCADE"),
        index=True,
    )
    concept_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
    )

    status: Mapped[str] = mapped_column(String(20), server_default=text("'open'"))
    occurrences: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    #: Remediation attempts spent on this entry, feeding the escalation guard.
    remediation_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    first_seen_at: Mapped[datetime | None] = mapped_column(default=None)
    last_seen_at: Mapped[datetime | None] = mapped_column(default=None)
    resolved_at: Mapped[datetime | None] = mapped_column(default=None)

    learner: Mapped[Learner] = relationship(back_populates="misconceptions")


class Attempt(UuidPk, Timestamps, Base):
    """Every answer a learner has ever given, with its grade.

    Append-only. This is the analytics substrate: mastery and FSRS state are
    both derived, and both can be recomputed from here if a rule changes.
    """

    __tablename__ = "attempts"
    __table_args__ = (
        CheckConstraint(
            "grading_method IN ('rubric', 'execution', 'could_not_evaluate')",
            name="grading_method_valid",
        ),
        CheckConstraint("score >= 0 AND score <= 1", name="score_in_unit_interval"),
        Index("ix_attempts_enrollment_id_created_at", "enrollment_id", "created_at"),
        Index("ix_attempts_concept_id_created_at", "concept_id", "created_at"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("sessions.id", ondelete="CASCADE"),
        index=True,
    )
    enrollment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("enrollments.id", ondelete="CASCADE"),
    )
    concept_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
    )
    #: Nullable so an attempt survives its item being regenerated or pruned.
    item_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("assessment_items.id", ondelete="SET NULL"),
        default=None,
    )

    learner_answer: Mapped[str] = mapped_column(Text)
    score: Mapped[float] = mapped_column(Float, server_default=text("0.0"))
    is_correct: Mapped[bool] = mapped_column(server_default=text("false"))
    grading_method: Mapped[str] = mapped_column(String(30), server_default=text("'rubric'"))
    feedback: Mapped[str] = mapped_column(Text, server_default=text("''"))

    #: Set when grading classified a named misconception.
    misconception_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("misconceptions.id", ondelete="SET NULL"),
        default=None,
    )

    #: Which mode the learner was in when this was answered.
    mode: Mapped[str] = mapped_column(String(20), server_default=text("'teach'"))
    difficulty: Mapped[int] = mapped_column(Integer, server_default=text("3"))
    latency_ms: Mapped[int | None] = mapped_column(Integer, default=None)

    session: Mapped[Session] = relationship(back_populates="attempts")
