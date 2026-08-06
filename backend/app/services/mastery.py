"""Mastery arithmetic and difficulty modulation.

Pure functions, no database, no model. ADR-013: this is arithmetic, and an LLM
would make it slower, costlier and non-reproducible. Keeping it here means the
rules can be unit-tested exhaustively without mocking anything.

FSRS scheduling joins this module in M3 (ADR-018). The mastery rule below is
deliberately independent of it: mastery answers "do they know it", FSRS answers
"when should they see it again", and conflating the two is how spaced-repetition
systems end up unable to explain either number.
"""

from __future__ import annotations

from dataclasses import dataclass

#: At or above this, a concept counts as learned: the Planner stops scheduling
#: it on the frontier and its dependents become available.
MASTERY_THRESHOLD = 0.8

#: How far mastery moves toward the newest score. High enough that three good
#: answers clear the threshold from zero, low enough that one lucky guess does
#: not. Applied to the graded score, not to a correct/incorrect bit, so a 0.65
#: "nearly right" moves mastery less than a 1.0.
LEARNING_RATE = 0.45

#: A lapse costs more than a success gains. Forgetting is faster than learning,
#: and a system that lets one correct answer erase a demonstrated gap will
#: schedule badly.
FAILURE_MULTIPLIER = 1.25

MIN_DIFFICULTY = 1
MAX_DIFFICULTY = 5

#: Consecutive successes before difficulty is raised.
PROMOTE_AFTER_STREAK = 2
#: Consecutive failures before difficulty is lowered.
DEMOTE_AFTER_FAILURES = 2


@dataclass(frozen=True, slots=True)
class MasteryOutcome:
    score: float
    streak: int

    @property
    def is_mastered(self) -> bool:
        return self.score >= MASTERY_THRESHOLD


def update_mastery(
    previous: float, *, score: float, is_correct: bool, streak: int
) -> MasteryOutcome:
    """Apply one graded attempt to a mastery estimate.

    An exponential moving average toward the graded score, asymmetric so that
    failures bite harder than successes reward. Bounded to [0, 1] because the
    column has a check constraint and because an unbounded score means nothing.

    ``streak`` counts consecutive successes when positive and consecutive
    failures when negative, which lets one integer drive difficulty modulation
    in both directions.
    """
    previous = _clamp(previous, 0.0, 1.0)
    score = _clamp(score, 0.0, 1.0)

    rate = LEARNING_RATE * (FAILURE_MULTIPLIER if not is_correct else 1.0)
    updated = previous + rate * (score - previous)

    if is_correct:
        next_streak = streak + 1 if streak >= 0 else 1
    else:
        next_streak = streak - 1 if streak <= 0 else -1

    return MasteryOutcome(score=_clamp(updated, 0.0, 1.0), streak=next_streak)


def next_difficulty(current: int, *, streak: int) -> int:
    """Pace modulation: the third adaptation signal of ADR-007.

    Raise after a run of successes, lower after a run of failures, hold
    otherwise. Deliberately sluggish -- difficulty that moves on every answer
    feels arbitrary to the learner and makes mastery estimates noisy.
    """
    if streak >= PROMOTE_AFTER_STREAK:
        return min(current + 1, MAX_DIFFICULTY)
    if streak <= -DEMOTE_AFTER_FAILURES:
        return max(current - 1, MIN_DIFFICULTY)
    return current


def prerequisites_met(prerequisite_scores: list[float]) -> bool:
    """Whether a concept's prerequisites are cleared.

    Every prerequisite must be at threshold, not the average. Averaging lets a
    strong prerequisite mask a missing one, which is exactly the situation a
    prerequisite graph exists to prevent.
    """
    return all(score >= MASTERY_THRESHOLD for score in prerequisite_scores)


def infer_prerequisite_credit(score: float) -> float:
    """Partial credit granted to a concept's prerequisites.

    ARCHITECTURE.md section 2.2: mastering a concept implies partial mastery of
    what it depends on. Used by the Diagnostician in Stage 2 to avoid probing
    every node; exposed here so the rule lives with the other mastery rules.
    """
    return _clamp(score * 0.75, 0.0, 1.0)


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))
