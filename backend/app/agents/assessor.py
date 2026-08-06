"""The Assessor: generate items, grade attempts, name misconceptions.

**The seam this module exists to establish.** ADR-006 grades code-bearing items
by executing them and conceptual items against a rubric, both behind one
interface. ADR-010 defers the executor to M4. So the interface has to be right
now, or the M4 change spreads into the graph.

The shape::

    Assessor (Protocol)          <- what the graph depends on
      +- RubricAssessor          <- M1: LLM rubric grading, the only path today
      +- ExecutionAssessor       <- M4: runs code against generated tests
      +- RoutingAssessor         <- M4: dispatches on item.kind, wraps both

The graph calls :func:`get_assessor` and never names a concrete class. Adding
M4 therefore means writing ``ExecutionAssessor``, writing ``RoutingAssessor``,
and changing the factory -- three things in this file and nothing in
``app/graph/``. ``AssessmentItemSpec.kind`` already carries the routing key,
and ``attempts.grading_method`` already records which path graded a given
answer, so the M4 "percentage graded by execution" number is computable from
data the M1 schema is already collecting.

Grading failures return ``grading_method='could_not_evaluate'`` rather than
raising. ADR-011: a grader that cannot grade must not fail the session, and
must not be recorded as a wrong answer either.
"""

from __future__ import annotations

import time
from typing import Protocol, runtime_checkable

from app.core.config import get_settings
from app.core.exceptions import LLMError
from app.core.logging import get_logger
from app.llm.base import system, user
from app.llm.router import LlmRouter, get_router
from app.llm.structured import generate_structured
from app.schemas.agents import (
    AssessmentItemSpec,
    AssessmentResult,
    ConceptContext,
    GradeOutput,
    TeachingMode,
)

logger = get_logger(__name__)


@runtime_checkable
class Assessor(Protocol):
    """What the graph depends on. Both the M1 and M4 paths satisfy this."""

    async def generate_item(
        self,
        concept: ConceptContext,
        *,
        difficulty: int,
        mode: TeachingMode = "teach",
        lesson: str = "",
    ) -> AssessmentItemSpec: ...

    async def grade(
        self,
        item: AssessmentItemSpec,
        answer: str,
        *,
        concept: ConceptContext,
        mode: TeachingMode = "teach",
    ) -> AssessmentResult: ...


_ITEM_SYSTEM = """\
You write assessment questions for a technical tutoring system.

A good question here:
- targets one specific misunderstanding, not broad recall
- can be answered in a few sentences, or a few lines of code
- has an unambiguous correct answer
- does not give away its own answer

Set "kind" to "code" only if answering it requires writing code that could be \
executed. Otherwise use "conceptual"."""

_ITEM_USER = """\
Write one question about "{title}" at difficulty {difficulty} out of 5.

What the concept covers: {summary}

The learner should be able to:
{objectives}
{lesson}
Also provide 2-4 grading criteria and a reference answer. Criteria weights \
should sum to roughly 1.0."""

_GRADE_SYSTEM = """\
You grade a learner's answer against explicit criteria. You are strict but fair.

Scoring:
- 1.0 fully correct
- 0.6-0.9 correct core idea with a gap or imprecision
- 0.3-0.5 partially correct, with a real misunderstanding
- 0.0-0.2 wrong, or does not engage with the question

Set "is_correct" true only for a score of 0.7 or above.

If the answer is wrong, diagnose WHY: name the specific false belief that would \
produce this answer. "The learner is confused" is not a diagnosis. If the \
answer is correct, or if it is wrong in a way that reveals nothing (blank, \
off-topic, "I don't know"), set "misconception" to null. Do not invent one -- \
a fabricated misconception is worse than none, because it becomes something \
the system then tries to remediate.

Address feedback to the learner, in the second person."""

_GRADE_USER = """\
Concept: {title}
Question: {prompt}

Grading criteria:
{criteria}

Reference answer: {reference}

The learner answered:
\"\"\"
{answer}
\"\"\""""


class RubricAssessor:
    """LLM grading against a structured rubric. The M1 and M2-M3 path."""

    #: What lands in ``attempts.grading_method`` for answers this graded.
    grading_method = "rubric"

    def __init__(self, router: LlmRouter | None = None) -> None:
        self._router = router

    @property
    def router(self) -> LlmRouter:
        return self._router or get_router()

    async def generate_item(
        self,
        concept: ConceptContext,
        *,
        difficulty: int,
        mode: TeachingMode = "teach",
        lesson: str = "",
    ) -> AssessmentItemSpec:
        objectives = "\n".join(f"- {o}" for o in concept.objectives) or "- Understand it"
        lesson_block = (
            f'\nThe learner was just taught this:\n"""\n{lesson[:2000]}\n"""\n' if lesson else ""
        )
        result = await generate_structured(
            "assessor",
            AssessmentItemSpec,
            [
                system(_ITEM_SYSTEM),
                user(
                    _ITEM_USER.format(
                        title=concept.title,
                        difficulty=difficulty,
                        summary=concept.summary,
                        objectives=objectives,
                        lesson=lesson_block,
                    )
                ),
            ],
            router=self._router,
            trace_name="assessor:generate_item",
        )
        item = result.value
        # The model is asked for a difficulty but the Planner's target wins --
        # difficulty modulation is the tracker's job, not the item writer's.
        item.difficulty = max(1, min(5, difficulty))
        logger.info(
            "assessment item generated",
            concept=concept.slug,
            kind=item.kind,
            difficulty=item.difficulty,
            repairs=result.repairs,
        )
        return item

    async def grade(
        self,
        item: AssessmentItemSpec,
        answer: str,
        *,
        concept: ConceptContext,
        mode: TeachingMode = "teach",
    ) -> AssessmentResult:
        started = time.perf_counter()
        criteria = (
            "\n".join(f"- {c.name} (weight {c.weight}): {c.description}" for c in item.criteria)
            or "- Correctness of the core idea"
        )

        try:
            result = await generate_structured(
                "assessor",
                GradeOutput,
                [
                    system(_GRADE_SYSTEM),
                    user(
                        _GRADE_USER.format(
                            title=concept.title,
                            prompt=item.prompt,
                            criteria=criteria,
                            reference=item.reference_answer or "(none provided)",
                            answer=answer,
                        )
                    ),
                ],
                router=self._router,
                trace_name="assessor:grade",
            )
        except LLMError as exc:
            # ADR-011. Not a wrong answer, and not a dead session.
            logger.warning(
                "grading failed; recording could_not_evaluate",
                concept=concept.slug,
                error=str(exc),
            )
            return AssessmentResult(
                concept_id=concept.concept_id,
                item_id=item.item_id,
                score=0.0,
                is_correct=False,
                feedback=(
                    "That answer could not be graded automatically just now. "
                    "It has been recorded and will not count against you."
                ),
                grading_method="could_not_evaluate",
                mode=mode,
                difficulty=item.difficulty,
                latency_ms=int((time.perf_counter() - started) * 1000),
            )

        grade = result.value
        logger.info(
            "answer graded",
            concept=concept.slug,
            score=grade.score,
            correct=grade.is_correct,
            misconception=grade.misconception.label if grade.misconception else None,
            repairs=result.repairs,
        )
        return AssessmentResult(
            concept_id=concept.concept_id,
            item_id=item.item_id,
            score=grade.score,
            is_correct=grade.is_correct,
            feedback=grade.feedback,
            grading_method=self.grading_method,
            misconception=grade.misconception,
            mode=mode,
            difficulty=item.difficulty,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )


def get_assessor(router: LlmRouter | None = None) -> Assessor:
    """Return the configured Assessor.

    The graph's only entry point into assessment. In M4 this grows a branch on
    ``settings.sandbox_enabled`` returning a ``RoutingAssessor`` that sends
    code items to the executor and conceptual items here -- which is why the
    graph must never construct ``RubricAssessor`` directly.
    """
    settings = get_settings()
    if settings.sandbox_enabled:
        # M4. Failing loudly beats silently rubric-grading code that the
        # operator has explicitly asked to have executed.
        raise NotImplementedError(
            "SANDBOX_ENABLED is set, but the sandboxed executor arrives in M4. "
            "Set SANDBOX_ENABLED=false to use rubric grading."
        )
    return RubricAssessor(router)
