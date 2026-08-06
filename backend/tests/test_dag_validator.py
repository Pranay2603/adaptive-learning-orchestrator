"""The DAG validator.

CLAUDE.md makes the cycle-rejection test mandatory, and this is it. The
Curriculum Architect runs on the weakest model tier in the system and produces
the structure everything downstream depends on, so these tests are written as
the specific malformed graphs a weak model actually emits -- not as coverage of
the happy path.

No database, no model, no fixtures: the validator is pure Python and stays that
way, which is the point of ADR-009.
"""

from __future__ import annotations

import pytest

from app.schemas.agents import GeneratedConcept, SourceCitation
from app.services.dag import (
    flat_fallback,
    repair_instructions,
    validate_dag,
)

BOUNDS = {"min_concepts": 3, "max_concepts": 10}


def concept(slug: str, *prerequisites: str, difficulty: int = 3) -> GeneratedConcept:
    return GeneratedConcept(
        slug=slug,
        title=slug.replace("-", " ").title(),
        summary=f"About {slug}.",
        objectives=[f"Explain {slug}"],
        difficulty=difficulty,
        prerequisite_slugs=list(prerequisites),
        source_citations=[SourceCitation(url="https://docs.python.org/3/", title="Docs")],
    )


def chain() -> list[GeneratedConcept]:
    """A minimal valid curriculum: a -> b -> c."""
    return [
        concept("alpha", difficulty=1),
        concept("beta", "alpha", difficulty=2),
        concept("gamma", "beta", difficulty=3),
    ]


# ---------------------------------------------------------------------------
# The happy path, so the failure cases mean something
# ---------------------------------------------------------------------------


def test_a_valid_chain_passes_and_is_topologically_ordered() -> None:
    result = validate_dag(chain(), **BOUNDS)

    assert result.ok is True
    assert result.violations == ()
    assert result.order == ("alpha", "beta", "gamma")
    assert result.entry_slugs == ("alpha",)
    assert result.positions == {"alpha": 0, "beta": 1, "gamma": 2}


def test_a_diamond_is_valid_and_ordered_consistently() -> None:
    """A prerequisite graph is a DAG, not a tree: shared prerequisites are fine."""
    concepts = [
        concept("basics", difficulty=1),
        concept("left", "basics", difficulty=2),
        concept("right", "basics", difficulty=2),
        concept("advanced", "left", "right", difficulty=4),
    ]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is True
    order = list(result.order)
    assert order.index("basics") < order.index("left")
    assert order.index("left") < order.index("advanced")
    assert order.index("right") < order.index("advanced")


# ---------------------------------------------------------------------------
# Cycles -- the mandatory test
# ---------------------------------------------------------------------------


def test_a_cycle_is_rejected() -> None:
    """MANDATORY (CLAUDE.md). A cycle means no concept in it can ever start."""
    concepts = [
        concept("alpha", "gamma"),
        concept("beta", "alpha"),
        concept("gamma", "beta"),
    ]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    assert "cycle" in result.codes
    # No topological order exists, and claiming one would be worse than none.
    assert result.order == ()


def test_a_two_node_cycle_is_rejected() -> None:
    concepts = [*chain(), concept("delta", "epsilon"), concept("epsilon", "delta")]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    assert "cycle" in result.codes


def test_a_self_prerequisite_is_rejected_as_such_not_as_a_cycle() -> None:
    """Reported specifically, because the fix is specific: delete one edge."""
    concepts = [*chain(), concept("delta", "delta", "gamma")]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    assert "self_prerequisite" in result.codes
    assert "delta" in result.violations[0].slugs


def test_the_cycle_violation_names_the_actual_cycle() -> None:
    """The whole value of the validator is in this message.

    "the graph is invalid" reproduces the same output at the same temperature.
    "alpha requires gamma requires beta requires alpha" is fixable.
    """
    concepts = [
        concept("alpha", "gamma"),
        concept("beta", "alpha"),
        concept("gamma", "beta"),
        concept("unrelated-entry", difficulty=1),
        concept("unrelated-leaf", "unrelated-entry", difficulty=2),
    ]

    result = validate_dag(concepts, **BOUNDS)
    cycle_violation = next(v for v in result.violations if v.code == "cycle")

    assert set(cycle_violation.slugs) == {"alpha", "beta", "gamma"}
    # Every member named, and none of the concepts outside the cycle blamed.
    for slug in ("alpha", "beta", "gamma"):
        assert slug in cycle_violation.message
    assert "unrelated-entry" not in cycle_violation.message


def test_a_cycle_also_removes_every_entry_concept() -> None:
    """A graph that is entirely one cycle has nothing to start from."""
    concepts = [
        concept("alpha", "gamma"),
        concept("beta", "alpha"),
        concept("gamma", "beta"),
    ]

    result = validate_dag(concepts, **BOUNDS)

    assert "cycle" in result.codes
    assert "no_entry_concept" in result.codes


# ---------------------------------------------------------------------------
# Unresolved prerequisites
# ---------------------------------------------------------------------------


def test_a_prerequisite_naming_an_undeclared_concept_is_rejected() -> None:
    concepts = [*chain(), concept("delta", "does-not-exist")]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    violation = next(v for v in result.violations if v.code == "unresolved_prerequisite")
    assert "does-not-exist" in violation.message
    # The dangling edge is named in full, so the model knows which to remove.
    assert "delta -> does-not-exist" in violation.message


def test_an_unresolved_prerequisite_does_not_cascade_into_bogus_findings() -> None:
    """One hallucinated slug must produce one violation, not four.

    If the unresolvable edge were kept, ``delta`` would also look like an orphan
    and the repair prompt would send the model chasing a problem it does not
    have.
    """
    concepts = [*chain(), concept("delta", "gamma", "ghost")]

    result = validate_dag(concepts, **BOUNDS)

    assert result.codes == ("unresolved_prerequisite",)


def test_a_duplicate_slug_is_rejected() -> None:
    """Prerequisites resolve by slug, so a duplicate makes every edge ambiguous."""
    concepts = [*chain(), concept("beta", "gamma", difficulty=4)]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    assert "duplicate_slug" in result.codes


# ---------------------------------------------------------------------------
# Orphans and connectivity
# ---------------------------------------------------------------------------


def test_an_orphan_concept_is_rejected() -> None:
    """No prerequisites and no dependents: attached to nothing."""
    concepts = [*chain(), concept("floating", difficulty=2)]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    violation = next(v for v in result.violations if v.code == "orphan_concept")
    assert violation.slugs == ("floating",)


def test_an_entry_concept_is_not_an_orphan() -> None:
    """Designated entry concepts are the legal exception (section 2.1).

    ``alpha`` has no prerequisites, exactly like ``floating`` above. The
    difference is that something depends on it.
    """
    result = validate_dag(chain(), **BOUNDS)

    assert result.ok is True
    assert "alpha" in result.entry_slugs


def test_two_entry_concepts_are_allowed() -> None:
    concepts = [
        concept("first-root", difficulty=1),
        concept("second-root", difficulty=1),
        concept("joins-them", "first-root", "second-root", difficulty=3),
    ]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is True
    assert set(result.entry_slugs) == {"first-root", "second-root"}


def test_a_disconnected_curriculum_is_rejected() -> None:
    """Two islands, each internally well-formed: two curricula sharing a name."""
    concepts = [
        concept("island-a-root", difficulty=1),
        concept("island-a-leaf", "island-a-root", difficulty=2),
        concept("island-b-root", difficulty=1),
        concept("island-b-leaf", "island-b-root", difficulty=2),
    ]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    assert "disconnected_component" in result.codes


def test_a_single_concept_curriculum_is_not_an_orphan() -> None:
    """With one node there is nothing to be disconnected from."""
    result = validate_dag([concept("only-one")], min_concepts=1, max_concepts=10)

    assert result.ok is True


# ---------------------------------------------------------------------------
# Count bounds
# ---------------------------------------------------------------------------


def test_too_few_concepts_is_rejected() -> None:
    result = validate_dag([concept("alpha")], **BOUNDS)

    assert result.ok is False
    assert "too_few" in result.codes


def test_too_many_concepts_is_rejected() -> None:
    concepts = [concept("root", difficulty=1)]
    concepts += [concept(f"node-{i}", "root") for i in range(20)]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is False
    assert "too_many" in result.codes


# ---------------------------------------------------------------------------
# Warnings must not fail a graph
# ---------------------------------------------------------------------------


def test_a_harder_prerequisite_warns_but_does_not_fail() -> None:
    """Pedagogical taste, not a structural defect.

    Failing here would spend repair attempts on something that is sometimes a
    legitimate judgement call.
    """
    concepts = [
        concept("hard-first", difficulty=5),
        concept("easy-second", "hard-first", difficulty=1),
        concept("third", "easy-second", difficulty=2),
    ]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is True
    assert any("hard-first" in warning for warning in result.warnings)


def test_missing_citations_warn_but_do_not_fail() -> None:
    concepts = [
        GeneratedConcept(slug="alpha", title="Alpha", difficulty=1),
        GeneratedConcept(slug="beta", title="Beta", difficulty=2, prerequisite_slugs=["alpha"]),
        GeneratedConcept(slug="gamma", title="Gamma", difficulty=3, prerequisite_slugs=["beta"]),
    ]

    result = validate_dag(concepts, **BOUNDS)

    assert result.ok is True
    assert any("citation" in warning for warning in result.warnings)


# ---------------------------------------------------------------------------
# Repair prompt
# ---------------------------------------------------------------------------


def test_the_repair_prompt_names_every_violation() -> None:
    concepts = [
        concept("alpha", "gamma"),
        concept("beta", "alpha"),
        concept("gamma", "beta"),
        concept("floating"),
    ]

    result = validate_dag(concepts, **BOUNDS)
    prompt = repair_instructions(result)

    assert "cycle" in prompt
    assert "floating" in prompt
    # It must also say what to preserve, or the model rewrites the whole thing
    # and loses the titles and citations that were already correct.
    assert "Keep every concept" in prompt


# ---------------------------------------------------------------------------
# The degraded fallback
# ---------------------------------------------------------------------------


def test_the_flat_fallback_turns_any_wreckage_into_a_valid_dag() -> None:
    """The last resort of section 2.1, reached when repairs are exhausted.

    Whatever came back -- cycles, orphans, duplicates -- must become something
    the Planner can walk, because the alternative is a dead session.
    """
    wreckage = [
        concept("alpha", "gamma", difficulty=3),
        concept("beta", "alpha", difficulty=1),
        concept("gamma", "beta", difficulty=5),
        concept("floating", difficulty=2),
        concept("beta", difficulty=4),  # duplicate slug
    ]

    fallback = flat_fallback(wreckage, max_concepts=10)
    result = validate_dag(fallback, min_concepts=1, max_concepts=10)

    assert result.ok is True
    # Easiest first, chained, exactly one entry point.
    assert [c.slug for c in fallback] == ["beta", "floating", "alpha", "gamma"]
    assert result.entry_slugs == ("beta",)
    assert [c.difficulty for c in fallback] == [1, 2, 3, 5]


def test_the_flat_fallback_preserves_titles_and_citations() -> None:
    """The prerequisite structure is thrown away; the content is not.

    That distinction is why the result is marked 'degraded' rather than
    'grounded' -- the sources are still real, the ordering is no longer
    reasoned.
    """
    fallback = flat_fallback(chain(), max_concepts=10)

    assert [c.title for c in fallback] == ["Alpha", "Beta", "Gamma"]
    assert all(c.source_citations for c in fallback)


def test_the_flat_fallback_respects_the_maximum() -> None:
    concepts = [concept(f"node-{i}", difficulty=(i % 5) + 1) for i in range(40)]

    fallback = flat_fallback(concepts, max_concepts=10)

    assert len(fallback) == 10
    assert validate_dag(fallback, min_concepts=1, max_concepts=10).ok is True


@pytest.mark.parametrize("size", [1, 2, 5, 30])
def test_the_flat_fallback_is_always_valid_whatever_the_size(size: int) -> None:
    concepts = [concept(f"n-{i}", f"n-{(i + 1) % size}") for i in range(size)]

    fallback = flat_fallback(concepts, max_concepts=30)

    assert validate_dag(fallback, min_concepts=1, max_concepts=30).ok is True
