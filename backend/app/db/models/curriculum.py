"""Topics, curricula, and the concept DAG.

The DAG lives in two tables -- :class:`Concept` for nodes and
:class:`ConceptEdge` for prerequisite edges. Storing edges as rows rather than
as a JSON blob on the curriculum is what lets the Planner compute a frontier in
SQL, and lets the Stage 2 validator check the graph without deserialising it.

Structural correctness is enforced in Python (ARCHITECTURE.md section 2.1), not
here: Postgres cannot express acyclicity as a constraint. The one thing it can
catch cheaply -- a self-referential edge -- it does.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    CheckConstraint,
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
    from app.db.models.assessment import AssessmentItem
    from app.db.models.learning import Enrollment

#: Dimension of the stored embeddings. A pgvector column has a fixed width, so
#: this cannot be read from EMBEDDING_DIM at runtime -- changing it is a
#: migration, and re-embedding every stored chunk.
EMBEDDING_DIM = 768

CURRICULUM_STATUSES = ("pending", "grounded", "degraded")


class Topic(UuidPk, Timestamps, Base):
    """A normalized topic string. The cache key for curriculum reuse (ADR-003)."""

    __tablename__ = "topics"

    # What the learner actually typed, kept for display and for debugging the
    # normalizer.
    raw_label: Mapped[str] = mapped_column(String(200))
    # Normalized form: lowercased, trimmed, punctuation collapsed. Two learners
    # asking for "React Hooks" and "react  hooks" share one curriculum.
    slug: Mapped[str] = mapped_column(String(200), unique=True, index=True)

    curricula: Mapped[list[Curriculum]] = relationship(
        back_populates="topic",
        cascade="all, delete-orphan",
    )


class Curriculum(UuidPk, Timestamps, Base):
    """One generated concept graph for a topic."""

    __tablename__ = "curricula"
    __table_args__ = (
        UniqueConstraint("topic_id", "version", name="uq_curricula_topic_id_version"),
        CheckConstraint(
            "status IN ('pending', 'grounded', 'degraded')",
            name="status_valid",
        ),
        CheckConstraint("concept_count >= 0", name="concept_count_non_negative"),
    )

    topic_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("topics.id", ondelete="CASCADE"),
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))

    #: 'degraded' means the DAG was produced without grounding, or by the flat
    #: difficulty-ordering fallback after repair retries were exhausted. ADR-011
    #: requires this be visible to the learner, never silent.
    status: Mapped[str] = mapped_column(String(20), server_default=text("'pending'"))

    concept_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    #: Which model produced it, how many repair attempts it took, which sources
    #: were retrieved. The repair-attempt count here is the M2 resume number.
    generation_metadata: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    topic: Mapped[Topic] = relationship(back_populates="curricula")
    concepts: Mapped[list[Concept]] = relationship(
        back_populates="curriculum",
        cascade="all, delete-orphan",
    )
    enrollments: Mapped[list[Enrollment]] = relationship(back_populates="curriculum")

    @property
    def is_degraded(self) -> bool:
        return self.status == "degraded"


class Concept(UuidPk, Timestamps, Base):
    """A node in the prerequisite DAG."""

    __tablename__ = "concepts"
    __table_args__ = (
        UniqueConstraint("curriculum_id", "slug", name="uq_concepts_curriculum_id_slug"),
        CheckConstraint("difficulty BETWEEN 1 AND 5", name="difficulty_in_range"),
    )

    curriculum_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("curricula.id", ondelete="CASCADE"),
        index=True,
    )

    #: Stable within a curriculum. The model emits prerequisites by slug, so
    #: this is what the validator resolves against.
    slug: Mapped[str] = mapped_column(String(120))
    title: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(Text, server_default=text("''"))

    objectives: Mapped[list[str]] = mapped_column(server_default=text("'[]'::jsonb"))
    difficulty: Mapped[int] = mapped_column(Integer, server_default=text("3"))

    #: In-degree zero. Entry concepts are the only legal orphans (section 2.1).
    is_entry: Mapped[bool] = mapped_column(server_default=text("false"), index=True)
    #: Topological position, cached by the validator so the Planner can order
    #: the frontier without re-sorting the graph on every call.
    position: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    curriculum: Mapped[Curriculum] = relationship(back_populates="concepts")
    sources: Mapped[list[ConceptSource]] = relationship(
        back_populates="concept",
        cascade="all, delete-orphan",
    )
    assessment_items: Mapped[list[AssessmentItem]] = relationship(
        back_populates="concept",
        cascade="all, delete-orphan",
    )


class ConceptEdge(Base):
    """A prerequisite edge: ``prerequisite_id`` must be learned before ``concept_id``."""

    __tablename__ = "concept_edges"
    __table_args__ = (
        # The only structural invariant Postgres can enforce. Acyclicity in
        # general needs the Python validator.
        CheckConstraint("prerequisite_id <> concept_id", name="no_self_edge"),
        Index("ix_concept_edges_concept_id", "concept_id"),
        Index("ix_concept_edges_curriculum_id", "curriculum_id"),
    )

    prerequisite_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    concept_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
        primary_key=True,
    )
    # Denormalized from both endpoints so the whole graph loads in one query.
    curriculum_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("curricula.id", ondelete="CASCADE"),
    )


class ConceptSource(UuidPk, Timestamps, Base):
    """A retrieved, chunked and embedded piece of source material.

    Populated by the Architect in Stage 2 and searched by the Tutor. Empty
    through Stage 1, which teaches from the hardcoded curriculum.
    """

    __tablename__ = "concept_sources"
    __table_args__ = (
        UniqueConstraint(
            "concept_id",
            "url",
            "chunk_index",
            name="uq_concept_sources_concept_id_url_chunk_index",
        ),
        # HNSW rather than IVFFlat: it needs no training pass, which matters
        # because chunks are inserted per curriculum rather than in one bulk
        # load. Cosine distance to match the embedding models in use.
        Index(
            "ix_concept_sources_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )

    concept_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("concepts.id", ondelete="CASCADE"),
        index=True,
    )

    url: Mapped[str] = mapped_column(String(2048))
    title: Mapped[str] = mapped_column(String(500), server_default=text("''"))
    chunk_index: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    content: Mapped[str] = mapped_column(Text)

    # Nullable: a chunk is stored on retrieval and embedded afterwards, so
    # there is a window where the row exists without a vector.
    embedding: Mapped[Any | None] = mapped_column(Vector(EMBEDDING_DIM), default=None)

    retrieved_at: Mapped[datetime | None] = mapped_column(default=None)

    concept: Mapped[Concept] = relationship(back_populates="sources")
