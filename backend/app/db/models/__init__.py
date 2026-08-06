"""SQLAlchemy models.

Importing this package registers every model on ``Base.metadata``. Alembic's
``env.py`` relies on that -- a model that is not reachable from here is
invisible to autogenerate and will silently never get a migration.
"""

from app.db.base import Base
from app.db.models.assessment import (
    AssessmentItem,
    Attempt,
    LearnerMisconception,
    Misconception,
)
from app.db.models.curriculum import (
    EMBEDDING_DIM,
    Concept,
    ConceptEdge,
    ConceptSource,
    Curriculum,
    Topic,
)
from app.db.models.learner import Learner
from app.db.models.learning import Enrollment, Mastery, ReviewCard, Session

__all__ = [
    "EMBEDDING_DIM",
    "AssessmentItem",
    "Attempt",
    "Base",
    "Concept",
    "ConceptEdge",
    "ConceptSource",
    "Curriculum",
    "Enrollment",
    "Learner",
    "LearnerMisconception",
    "Mastery",
    "Misconception",
    "ReviewCard",
    "Session",
    "Topic",
]
