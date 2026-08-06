"""Agent input/output contracts.

ADR-009: every agent has a Pydantic contract and none returns a free-form dict
into state. Tests assert against these types rather than against prose, which
is what makes an agent testable with a stub model.

One deliberate exception, worth naming: the Tutor's lesson body is prose, and
:class:`TutorTurn` carries it as a string. That is not a hole in ADR-009 --
``last_tutor_output`` is declared as text in the state schema
(ARCHITECTURE.md section 4) because the lesson *is* the product. What ADR-009
forbids is an agent returning an unstructured blob that other nodes then have
to parse for decisions, and nothing here does that.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

TeachingMode = Literal["teach", "remediate", "review"]
ItemKind = Literal["conceptual", "code"]
GradingMethod = Literal["rubric", "execution", "could_not_evaluate"]

Difficulty = Annotated[int, Field(ge=1, le=5)]
UnitInterval = Annotated[float, Field(ge=0.0, le=1.0)]


class StrictModel(BaseModel):
    """Base for every agent contract.

    ``extra='forbid'`` is load-bearing: a model that invents a plausible extra
    field should fail validation and get a repair prompt naming it, rather than
    having it silently dropped.
    """

    model_config = ConfigDict(extra="forbid", frozen=False)


# ---------------------------------------------------------------------------
# Planner
# ---------------------------------------------------------------------------


class PlanItem(StrictModel):
    """One unit of work the Planner has scheduled."""

    concept_id: uuid.UUID
    concept_slug: str
    concept_title: str
    mode: TeachingMode = "teach"
    target_difficulty: Difficulty = 3
    #: Which queue this came from. Surfaced to the learner so the session is
    #: legible ("reviewing this because it is due") rather than arbitrary.
    source: Literal["frontier", "review", "remediation"] = "frontier"
    reason: str = ""


# ---------------------------------------------------------------------------
# Tutor
# ---------------------------------------------------------------------------


class ConceptContext(StrictModel):
    """Everything an agent needs to know about the concept it is working on.

    A plain contract rather than an ORM object, so agents never hold a database
    session and can be tested without one. In Stage 2 this grows a
    ``sources`` field carrying retrieved chunks.
    """

    concept_id: uuid.UUID
    slug: str
    title: str
    summary: str = ""
    objectives: list[str] = Field(default_factory=list)
    difficulty: Difficulty = 3
    topic: str = ""
    prerequisite_titles: list[str] = Field(default_factory=list)


class TutorTurn(StrictModel):
    """What the Tutor contributed to a turn."""

    concept_id: uuid.UUID
    concept_slug: str
    mode: TeachingMode
    #: The streamed lesson body, assembled. Already sent to the learner
    #: token-by-token by the time this exists.
    text: str
    difficulty: Difficulty = 3


# ---------------------------------------------------------------------------
# Assessor
# ---------------------------------------------------------------------------


class RubricCriterion(StrictModel):
    name: str
    description: str
    weight: UnitInterval = 1.0


class AssessmentItemSpec(StrictModel):
    """A generated question.

    ``kind`` is the routing key for the M4 sandbox: 'code' items go to
    execution, 'conceptual' items keep the rubric path (ADR-006). It is carried
    from M1 so the seam does not need retrofitting.
    """

    prompt: str
    kind: ItemKind = "conceptual"
    difficulty: Difficulty = 3
    criteria: list[RubricCriterion] = Field(default_factory=list)
    reference_answer: str = ""

    #: Persisted id, set once the item is written to assessment_items. Not
    #: produced by the model.
    item_id: uuid.UUID | None = None


class MisconceptionReport(StrictModel):
    """A *named* misconception, not "the answer was wrong".

    Stage 3 embeds this and deduplicates it against the canonical ledger. In
    Stage 1 it is recorded on the attempt and otherwise unused -- the contract
    exists now so the Assessor prompt and its tests do not change later.
    """

    label: str = Field(description="Short name, e.g. 'closures capture by value'")
    description: str = Field(description="What the learner appears to believe, and why it is wrong")
    evidence: str = Field(default="", description="The part of the answer that shows it")


class GradeOutput(StrictModel):
    """Exactly what the grading model is asked to return."""

    score: UnitInterval
    is_correct: bool
    feedback: str
    #: Null when the answer was correct, or when nothing diagnosable is visible.
    #: A wrong answer with no identifiable misconception is a legitimate result;
    #: inventing one would poison the ledger.
    misconception: MisconceptionReport | None = None


class AssessmentResult(StrictModel):
    """The graded outcome, as it enters graph state and the attempts table."""

    concept_id: uuid.UUID
    item_id: uuid.UUID | None = None
    score: UnitInterval = 0.0
    is_correct: bool = False
    feedback: str = ""
    grading_method: GradingMethod = "rubric"
    misconception: MisconceptionReport | None = None
    mode: TeachingMode = "teach"
    difficulty: Difficulty = 3
    latency_ms: int | None = None

    @property
    def evaluated(self) -> bool:
        """False when grading could not be performed at all.

        ADR-011: this is a real outcome that must not fail the session, and it
        must not be treated as a wrong answer either -- the tracker skips
        mastery updates for it.
        """
        return self.grading_method != "could_not_evaluate"


# ---------------------------------------------------------------------------
# Progress tracker (deterministic -- ADR-013)
# ---------------------------------------------------------------------------


class MasteryUpdate(StrictModel):
    """One concept's mastery change, computed in plain Python."""

    concept_id: uuid.UUID
    concept_slug: str
    previous: UnitInterval
    current: UnitInterval
    streak: int
    is_blocked: bool = False

    @property
    def delta(self) -> float:
        return self.current - self.previous


class NodeError(StrictModel):
    """A degradation, recorded in state rather than raised.

    ADR-011 requires degradation be visible. This is how a node says "I could
    not do my job, here is what I did instead" without ending the session.
    """

    node: str
    code: str
    message: str
    degraded: bool = True
