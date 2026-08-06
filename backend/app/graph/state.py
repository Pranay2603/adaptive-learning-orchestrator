"""Graph state.

Mirrors ARCHITECTURE.md section 4. This is what the checkpointer serialises, so
two rules apply to anything added here:

* It must survive a round trip through LangGraph's serialiser. UUIDs and
  Pydantic models do; arbitrary objects, open connections and ORM instances do
  not. Never put a SQLAlchemy model in state.
* ``mastery`` and ``open_misconceptions`` are **working copies**. The Progress
  Tracker writes through to the application tables, and those tables are the
  system of record (ADR-012). Treating the checkpoint as authoritative for
  learner progress is the mistake this design exists to avoid.
"""

from __future__ import annotations

import operator
import uuid
from typing import Annotated, Literal, TypedDict

from app.schemas.agents import (
    AssessmentItemSpec,
    AssessmentResult,
    MisconceptionReport,
    NodeError,
    PlanItem,
)

CurriculumStatus = Literal["grounded", "degraded", "pending"]
TeachingMode = Literal["teach", "remediate", "review"]
EndReason = Literal["completed", "turn_budget", "plan_exhausted", "client_closed"]


class TutorState(TypedDict, total=False):
    """State carried through the graph and checkpointed at every step."""

    # -- identity -----------------------------------------------------------
    learner_id: uuid.UUID
    session_id: uuid.UUID
    enrollment_id: uuid.UUID

    # -- curriculum ---------------------------------------------------------
    topic: str
    curriculum_id: uuid.UUID | None
    curriculum_status: CurriculumStatus

    # -- diagnostic (ARCHITECTURE.md section 2.2) ---------------------------
    #: True once a baseline exists, so a resumed or returning session goes
    #: straight to planning instead of re-probing someone it already measured.
    diagnostic_complete: bool
    #: slug -> estimate, from probes and from DAG-position inference. Written
    #: through to the mastery table when probing finishes; this is the working
    #: copy (ADR-012).
    diagnostic_estimates: dict[str, float]
    diagnostic_probed: list[str]
    #: The last probe's outcome, which is what makes selection adaptive:
    #: forward through the graph on success, back on failure.
    diagnostic_last_slug: str | None
    diagnostic_last_correct: bool | None
    probe_count: int
    pending_probe: AssessmentItemSpec | None
    probe_concept_id: uuid.UUID | None
    probe_concept_slug: str | None

    # -- position -----------------------------------------------------------
    plan: list[PlanItem]
    #: Index into ``plan``. Advancing this rather than popping keeps the whole
    #: plan visible in the checkpoint, which makes a resumed session
    #: explainable ("you were on 2 of 3").
    plan_cursor: int
    current_concept_id: uuid.UUID | None
    current_concept_slug: str | None
    mode: TeachingMode
    difficulty_level: int

    # -- learner model (working copies; see module docstring) ---------------
    #: Keyed by concept slug rather than UUID: state is JSON in the checkpoint,
    #: and slugs stay readable when inspecting one by hand.
    mastery: dict[str, float]
    open_misconceptions: list[MisconceptionReport]

    # -- turn ---------------------------------------------------------------
    last_tutor_output: str | None
    pending_item: AssessmentItemSpec | None
    last_learner_input: str | None
    last_assessment: AssessmentResult | None

    # -- control ------------------------------------------------------------
    turn_count: int
    #: Remediation attempts per concept slug, driving the escalation guard.
    remediation_count: dict[str, int]
    end_reason: EndReason | None
    #: Appended to, never replaced -- a later node must not erase an earlier
    #: node's degradation record.
    errors: Annotated[list[NodeError], operator.add]


def initial_state(
    *,
    learner_id: uuid.UUID,
    session_id: uuid.UUID,
    enrollment_id: uuid.UUID,
    topic: str,
    curriculum_id: uuid.UUID | None,
    curriculum_status: CurriculumStatus,
    difficulty_level: int = 3,
    mastery: dict[str, float] | None = None,
    diagnostic_complete: bool = False,
) -> TutorState:
    """Build the state a fresh thread starts from.

    Every key is set explicitly. A ``total=False`` TypedDict tolerates missing
    keys, but a node reading one that was never written gets a KeyError at
    runtime rather than a type error at check time.
    """
    return TutorState(
        learner_id=learner_id,
        session_id=session_id,
        enrollment_id=enrollment_id,
        topic=topic,
        curriculum_id=curriculum_id,
        curriculum_status=curriculum_status,
        diagnostic_complete=diagnostic_complete,
        diagnostic_estimates=dict(mastery or {}),
        diagnostic_probed=[],
        diagnostic_last_slug=None,
        diagnostic_last_correct=None,
        probe_count=0,
        pending_probe=None,
        probe_concept_id=None,
        probe_concept_slug=None,
        plan=[],
        plan_cursor=0,
        current_concept_id=None,
        current_concept_slug=None,
        mode="teach",
        difficulty_level=difficulty_level,
        mastery=dict(mastery or {}),
        open_misconceptions=[],
        last_tutor_output=None,
        pending_item=None,
        last_learner_input=None,
        last_assessment=None,
        turn_count=0,
        remediation_count={},
        end_reason=None,
        errors=[],
    )


def current_plan_item(state: TutorState) -> PlanItem | None:
    plan = state.get("plan") or []
    cursor = state.get("plan_cursor", 0)
    if 0 <= cursor < len(plan):
        return plan[cursor]
    return None
