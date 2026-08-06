"""Learner accounts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import String, text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, Timestamps, UuidPk

if TYPE_CHECKING:
    from app.db.models.assessment import LearnerMisconception
    from app.db.models.learning import Enrollment, Session


class Learner(UuidPk, Timestamps, Base):
    __tablename__ = "learners"

    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(120))

    # Nullable until M6 wires up real authentication. A learner seeded for
    # local development has no credentials at all.
    password_hash: Mapped[str | None] = mapped_column(String(255), default=None)
    is_active: Mapped[bool] = mapped_column(server_default=text("true"))

    preferences: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    enrollments: Mapped[list[Enrollment]] = relationship(
        back_populates="learner",
        cascade="all, delete-orphan",
    )
    sessions: Mapped[list[Session]] = relationship(
        back_populates="learner",
        cascade="all, delete-orphan",
    )
    misconceptions: Mapped[list[LearnerMisconception]] = relationship(
        back_populates="learner",
        cascade="all, delete-orphan",
    )
