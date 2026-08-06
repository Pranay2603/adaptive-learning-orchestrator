"""Mastery arithmetic and pace modulation.

Pure functions, so they get exhaustive tests. ADR-013 keeps this out of an LLM
precisely so it can be pinned down like this.
"""

from __future__ import annotations

import pytest

from app.services.mastery import (
    MASTERY_THRESHOLD,
    next_difficulty,
    prerequisites_met,
    update_mastery,
)


def test_correct_answers_raise_mastery_toward_the_score() -> None:
    outcome = update_mastery(0.0, score=1.0, is_correct=True, streak=0)
    assert 0.0 < outcome.score < 1.0
    assert outcome.streak == 1


def test_three_correct_answers_clear_the_threshold_from_zero() -> None:
    """Calibration check: mastery must be reachable in a sane number of turns.

    Too slow and a session never completes a concept; too fast and one lucky
    guess counts as understanding.
    """
    score, streak = 0.0, 0
    for _ in range(3):
        outcome = update_mastery(score, score=1.0, is_correct=True, streak=streak)
        score, streak = outcome.score, outcome.streak
    assert score >= MASTERY_THRESHOLD


def test_one_correct_answer_does_not_clear_the_threshold() -> None:
    assert update_mastery(0.0, score=1.0, is_correct=True, streak=0).score < MASTERY_THRESHOLD


def test_failures_cost_more_than_successes_gain() -> None:
    gain = update_mastery(0.5, score=1.0, is_correct=True, streak=0).score - 0.5
    loss = 0.5 - update_mastery(0.5, score=0.0, is_correct=False, streak=0).score
    assert loss > gain


def test_partial_credit_moves_mastery_less_than_a_full_score() -> None:
    partial = update_mastery(0.2, score=0.65, is_correct=False, streak=0)
    full = update_mastery(0.2, score=1.0, is_correct=True, streak=0)
    assert partial.score < full.score


@pytest.mark.parametrize(
    ("previous", "score", "is_correct"),
    [(0.0, 0.0, False), (1.0, 1.0, True), (0.5, 1.0, True), (0.99, 0.0, False)],
)
def test_mastery_stays_in_the_unit_interval(previous, score, is_correct) -> None:
    """The column has a check constraint; violating it would be a 500."""
    outcome = update_mastery(previous, score=score, is_correct=is_correct, streak=0)
    assert 0.0 <= outcome.score <= 1.0


def test_streak_flips_sign_rather_than_accumulating_across_a_change() -> None:
    after_wins = update_mastery(0.5, score=1.0, is_correct=True, streak=3)
    assert after_wins.streak == 4

    after_loss = update_mastery(0.5, score=0.0, is_correct=False, streak=3)
    assert after_loss.streak == -1  # not 2

    after_recovery = update_mastery(0.5, score=1.0, is_correct=True, streak=-2)
    assert after_recovery.streak == 1


# ---------------------------------------------------------------------------
# Difficulty modulation -- the third adaptation signal (ADR-007)
# ---------------------------------------------------------------------------


def test_difficulty_rises_on_a_streak_and_falls_on_repeated_failure() -> None:
    assert next_difficulty(3, streak=2) == 4
    assert next_difficulty(3, streak=-2) == 2


def test_difficulty_holds_on_a_single_result() -> None:
    """Difficulty that moves on every answer reads as arbitrary to a learner."""
    assert next_difficulty(3, streak=1) == 3
    assert next_difficulty(3, streak=-1) == 3
    assert next_difficulty(3, streak=0) == 3


@pytest.mark.parametrize("streak", [2, 5, 50])
def test_difficulty_is_capped_at_five(streak: int) -> None:
    assert next_difficulty(5, streak=streak) == 5


@pytest.mark.parametrize("streak", [-2, -5, -50])
def test_difficulty_is_floored_at_one(streak: int) -> None:
    assert next_difficulty(1, streak=streak) == 1


# ---------------------------------------------------------------------------
# Prerequisites
# ---------------------------------------------------------------------------


def test_every_prerequisite_must_clear_the_threshold() -> None:
    assert prerequisites_met([0.9, 0.85]) is True
    assert prerequisites_met([]) is True  # entry concept


def test_a_strong_prerequisite_cannot_mask_a_missing_one() -> None:
    """Averaging would pass this. The whole point of a prerequisite graph is
    that it does not."""
    scores = [1.0, 0.1]
    assert sum(scores) / len(scores) >= 0.5
    assert prerequisites_met(scores) is False
