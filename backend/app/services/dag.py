"""The DAG validator.

**This is the most important code in Stage 2.** The Curriculum Architect runs on
the weakest model tier in the system (ADR-008) and produces the structure that
every other component depends on: the Planner walks it, the Diagnostician infers
across it, mastery propagates along its edges. A model that emits a cycle, or a
prerequisite pointing at a concept it never declared, would take all of that
down with it.

So correctness is established here, in Python, and never delegated to the model
(ADR-009). Seven checks:

===========================  ==========================================================
``too_few`` / ``too_many``   Concept count outside CURRICULUM_MIN/MAX_CONCEPTS. A
                             3-node "curriculum" is a list; a 400-node one is a model
                             that lost the plot.
``duplicate_slug``           Two concepts sharing a slug. Prerequisites resolve by
                             slug, so a duplicate makes every edge ambiguous.
``self_prerequisite``        A concept requiring itself. Trivially unlearnable.
``unresolved_prerequisite``  An edge pointing at a slug that was never declared.
``cycle``                    A prerequisite loop, found by topological sort. The
                             violation names the *actual* cycle, in order.
``no_entry_concept``         No concept with in-degree zero: nothing can be started.
                             Implied by a cycle, reported separately when it is not.
``orphan_concept``           A concept with no edges at all, in a graph that has some.
``disconnected_component``   The graph splits into unreachable islands -- two
                             curricula wearing one name.
===========================  ==========================================================

Every violation carries the specific slugs involved, because that is what makes
the repair prompt work: "there is a cycle: a -> b -> c -> a" is fixable, "the
graph is invalid" is not, and re-asking without saying what was wrong just
reproduces the same output at the same temperature.

Warnings are collected but never fail a graph. A prerequisite harder than the
concept that depends on it is usually a mistake, but occasionally it is a
judgement call, and failing a structurally sound curriculum over pedagogical
taste would spend repair attempts on nothing.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.core.config import get_settings
from app.schemas.agents import GeneratedConcept

# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Violation:
    """One structural failure, phrased so a model can act on it."""

    #: Stable machine code. Counted for the ADR-008 decision gate, so it must
    #: not drift with the wording of ``message``.
    code: str
    message: str
    slugs: tuple[str, ...] = ()

    def __str__(self) -> str:
        return self.message


@dataclass(frozen=True, slots=True)
class DagValidation:
    ok: bool
    violations: tuple[Violation, ...] = ()
    warnings: tuple[str, ...] = ()
    #: Slugs in topological order. Empty when validation failed -- there is no
    #: meaningful order for a graph with a cycle.
    order: tuple[str, ...] = ()
    #: In-degree zero. The only legal orphans (ARCHITECTURE.md section 2.1).
    entry_slugs: tuple[str, ...] = ()

    @property
    def positions(self) -> dict[str, int]:
        """Topological position per slug, cached onto ``concepts.position``.

        Storing it means the Planner can order the frontier without re-sorting
        the graph on every call.
        """
        return {slug: index for index, slug in enumerate(self.order)}

    @property
    def codes(self) -> tuple[str, ...]:
        return tuple(v.code for v in self.violations)


@dataclass(slots=True)
class _Graph:
    slugs: list[str]
    #: slug -> the slugs it depends on. Only resolvable edges.
    prerequisites: dict[str, list[str]] = field(default_factory=dict)
    #: slug -> the slugs that depend on it.
    dependents: dict[str, list[str]] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _build_graph(concepts: Sequence[GeneratedConcept], known: set[str]) -> _Graph:
    """Index the resolvable edges.

    Unresolvable edges are reported as their own violation and then excluded, so
    that a single hallucinated slug does not also produce a cascade of bogus
    orphan and cycle findings.
    """
    graph = _Graph(slugs=[c.slug for c in concepts])
    graph.prerequisites = {c.slug: [] for c in concepts}
    graph.dependents = {c.slug: [] for c in concepts}

    for concept in concepts:
        seen: set[str] = set()
        for prerequisite in concept.prerequisite_slugs:
            if prerequisite == concept.slug or prerequisite not in known:
                continue
            if prerequisite in seen:  # duplicate edge; harmless, deduplicated
                continue
            seen.add(prerequisite)
            graph.prerequisites[concept.slug].append(prerequisite)
            graph.dependents[prerequisite].append(concept.slug)
    return graph


def _topological_order(graph: _Graph) -> tuple[list[str], list[str]]:
    """Kahn's algorithm. Returns ``(order, unresolved)``.

    ``unresolved`` is non-empty exactly when the graph has a cycle: those are
    the nodes whose in-degree never reached zero.
    """
    in_degree = {slug: len(graph.prerequisites[slug]) for slug in graph.slugs}
    # Seeded in declaration order so the resulting topological order is stable
    # for a given input -- the positions get persisted, and a reproducible
    # curriculum is worth more than a marginally prettier one.
    queue = deque(slug for slug in graph.slugs if in_degree[slug] == 0)

    order: list[str] = []
    while queue:
        slug = queue.popleft()
        order.append(slug)
        for dependent in graph.dependents[slug]:
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                queue.append(dependent)

    unresolved = [slug for slug in graph.slugs if slug not in set(order)]
    return order, unresolved


def _find_cycle(graph: _Graph, candidates: list[str]) -> list[str]:
    """Return one concrete cycle, in prerequisite order.

    Kahn tells us a cycle exists and which nodes are involved; it does not say
    what the cycle *is*. A depth-first walk does, and naming it is the whole
    difference between a repair prompt that works and one that does not.
    """
    within = set(candidates)
    state: dict[str, int] = {}  # 0 unvisited, 1 on the stack, 2 done
    stack: list[str] = []

    def walk(slug: str) -> list[str] | None:
        state[slug] = 1
        stack.append(slug)
        for prerequisite in graph.prerequisites[slug]:
            if prerequisite not in within:
                continue
            colour = state.get(prerequisite, 0)
            if colour == 1:
                start = stack.index(prerequisite)
                return stack[start:]
            if colour == 0:
                found = walk(prerequisite)
                if found is not None:
                    return found
        stack.pop()
        state[slug] = 2
        return None

    for slug in candidates:
        if state.get(slug, 0) == 0:
            cycle = walk(slug)
            if cycle is not None:
                return cycle
    return []


def validate_dag(
    concepts: Sequence[GeneratedConcept],
    *,
    min_concepts: int | None = None,
    max_concepts: int | None = None,
) -> DagValidation:
    """Check every structural invariant. Never raises; returns findings."""
    settings = get_settings()
    minimum = settings.curriculum_min_concepts if min_concepts is None else min_concepts
    maximum = settings.curriculum_max_concepts if max_concepts is None else max_concepts

    violations: list[Violation] = []
    warnings: list[str] = []

    # -- count ---------------------------------------------------------------
    count = len(concepts)
    if count < minimum:
        violations.append(
            Violation(
                code="too_few",
                message=(
                    f"the curriculum has {count} concepts but needs at least {minimum}; "
                    f"break the material into more, smaller concepts"
                ),
            )
        )
    elif count > maximum:
        violations.append(
            Violation(
                code="too_many",
                message=(
                    f"the curriculum has {count} concepts but must have at most {maximum}; "
                    f"merge the most granular ones"
                ),
            )
        )

    # -- slug uniqueness -----------------------------------------------------
    seen: set[str] = set()
    duplicates: list[str] = []
    for concept in concepts:
        if concept.slug in seen and concept.slug not in duplicates:
            duplicates.append(concept.slug)
        seen.add(concept.slug)
    if duplicates:
        violations.append(
            Violation(
                code="duplicate_slug",
                message=(
                    "these slugs are used by more than one concept, which makes every "
                    f"prerequisite referring to them ambiguous: {', '.join(sorted(duplicates))}"
                ),
                slugs=tuple(sorted(duplicates)),
            )
        )

    # -- edges resolve -------------------------------------------------------
    self_referential = sorted({c.slug for c in concepts if c.slug in c.prerequisite_slugs})
    if self_referential:
        violations.append(
            Violation(
                code="self_prerequisite",
                message=(
                    "these concepts list themselves as their own prerequisite, which "
                    f"makes them unlearnable: {', '.join(self_referential)}"
                ),
                slugs=tuple(self_referential),
            )
        )

    unresolved_edges: list[str] = []
    for concept in concepts:
        for prerequisite in concept.prerequisite_slugs:
            if prerequisite != concept.slug and prerequisite not in seen:
                unresolved_edges.append(f"{concept.slug} -> {prerequisite}")
    if unresolved_edges:
        missing = sorted({edge.split(" -> ")[1] for edge in unresolved_edges})
        violations.append(
            Violation(
                code="unresolved_prerequisite",
                message=(
                    "these prerequisites name concepts that were never declared "
                    f"({', '.join(missing)}); either add them as concepts or remove the "
                    f"references: {', '.join(sorted(unresolved_edges))}"
                ),
                slugs=tuple(missing),
            )
        )

    if not concepts:
        return DagValidation(ok=False, violations=tuple(violations), warnings=tuple(warnings))

    graph = _build_graph(concepts, seen)
    order, in_cycle = _topological_order(graph)

    # -- acyclicity ----------------------------------------------------------
    if in_cycle:
        cycle = _find_cycle(graph, in_cycle)
        if cycle:
            # Rendered as a prerequisite chain that closes on itself, which is
            # how a reader (and a model) can actually see the problem.
            rendered = " -> ".join([*reversed(cycle), cycle[-1]])
            detail = f"{rendered} (each arrow means 'requires')"
        else:  # pragma: no cover -- Kahn found one, DFS must too
            detail = ", ".join(sorted(in_cycle))
        violations.append(
            Violation(
                code="cycle",
                message=(
                    "the prerequisite graph contains a cycle, so no concept in it can "
                    f"ever be started: {detail}. Break the loop by removing one of "
                    "those prerequisite links"
                ),
                slugs=tuple(cycle or sorted(in_cycle)),
            )
        )

    # -- entry concepts ------------------------------------------------------
    entry = [slug for slug in graph.slugs if not graph.prerequisites[slug]]
    if not entry:
        violations.append(
            Violation(
                code="no_entry_concept",
                message=(
                    "every concept has at least one prerequisite, so there is nowhere "
                    "to start; at least one concept must have an empty "
                    "prerequisite_slugs list"
                ),
            )
        )

    # -- orphans and connectivity -------------------------------------------
    if len(graph.slugs) > 1:
        orphans = sorted(
            slug
            for slug in graph.slugs
            if not graph.prerequisites[slug] and not graph.dependents[slug]
        )
        if orphans:
            violations.append(
                Violation(
                    code="orphan_concept",
                    message=(
                        "these concepts have no prerequisites and nothing depends on "
                        "them, leaving them disconnected from the curriculum: "
                        f"{', '.join(orphans)}. Give each one a prerequisite, or make "
                        "it a prerequisite of something"
                    ),
                    slugs=tuple(orphans),
                )
            )

        components = _weakly_connected_components(graph)
        if len(components) > 1 and not orphans:
            rendered = "; ".join(
                "{" + ", ".join(sorted(component)) + "}" for component in components
            )
            violations.append(
                Violation(
                    code="disconnected_component",
                    message=(
                        f"the curriculum splits into {len(components)} unconnected groups, "
                        f"which is two curricula sharing one name: {rendered}. Connect "
                        "them with prerequisite links"
                    ),
                    slugs=tuple(sorted(components[-1])),
                )
            )

    # -- warnings (never fail a graph) --------------------------------------
    by_slug = {c.slug: c for c in concepts}
    for concept in concepts:
        for prerequisite in graph.prerequisites[concept.slug]:
            previous = by_slug.get(prerequisite)
            if previous is not None and previous.difficulty > concept.difficulty:
                warnings.append(
                    f"{prerequisite} (difficulty {previous.difficulty}) is a prerequisite "
                    f"of the easier {concept.slug} (difficulty {concept.difficulty})"
                )
    uncited = [c.slug for c in concepts if not c.source_citations]
    if uncited:
        warnings.append(f"{len(uncited)} of {count} concepts carry no source citation")

    ok = not violations
    return DagValidation(
        ok=ok,
        violations=tuple(violations),
        warnings=tuple(warnings),
        order=tuple(order) if ok else (),
        entry_slugs=tuple(entry),
    )


def _weakly_connected_components(graph: _Graph) -> list[set[str]]:
    """Connected components, ignoring edge direction.

    Direction is ignored on purpose: a curriculum whose halves are joined by a
    single edge is connected regardless of which way that edge points.
    """
    adjacency: dict[str, set[str]] = {slug: set() for slug in graph.slugs}
    for slug, prerequisites in graph.prerequisites.items():
        for prerequisite in prerequisites:
            adjacency[slug].add(prerequisite)
            adjacency[prerequisite].add(slug)

    remaining = set(graph.slugs)
    components: list[set[str]] = []
    while remaining:
        seed = next(iter(sorted(remaining)))
        component: set[str] = set()
        queue = deque([seed])
        while queue:
            slug = queue.popleft()
            if slug in component:
                continue
            component.add(slug)
            queue.extend(adjacency[slug] - component)
        components.append(component)
        remaining -= component
    return components


# ---------------------------------------------------------------------------
# Repair and fallback
# ---------------------------------------------------------------------------


def repair_instructions(validation: DagValidation) -> str:
    """Render violations as a targeted correction the model can apply.

    Deliberately *not* "that was invalid, try again". The repair loop in
    :mod:`app.llm.structured` exists for the same reason and works the same
    way: name the specific violation, keep everything that was already correct.
    """
    lines = [f"- {violation.message}" for violation in validation.violations]
    return (
        "The concept graph you produced is structurally invalid. "
        "Fix exactly these problems:\n\n"
        + "\n".join(lines)
        + "\n\nKeep every concept, title, summary and citation that was already correct. "
        "Change only the prerequisite_slugs (and the concept list itself, if a count "
        "problem is listed above). Reply with the corrected JSON object only."
    )


def flat_fallback(
    concepts: Sequence[GeneratedConcept], *, max_concepts: int | None = None
) -> list[GeneratedConcept]:
    """Force a valid graph out of an invalid one: a difficulty-ordered chain.

    The last resort of ARCHITECTURE.md section 2.1, reached when the repair
    attempts are spent. It throws away the model's prerequisite structure --
    which is the interesting part, and which is why the curriculum is marked
    ``degraded`` afterwards -- and keeps the concepts themselves, chained
    easiest to hardest.

    Chaining rather than leaving them unlinked is what makes the result a valid
    DAG: exactly one entry concept, no cycles, no orphans, everything reachable.
    """
    settings = get_settings()
    limit = settings.curriculum_max_concepts if max_concepts is None else max_concepts

    # Deduplicate by slug, keeping the first, so a duplicate-slug violation
    # cannot survive into the fallback.
    unique: list[GeneratedConcept] = []
    seen: set[str] = set()
    for concept in concepts:
        if concept.slug not in seen:
            seen.add(concept.slug)
            unique.append(concept)

    ordered = sorted(enumerate(unique), key=lambda pair: (pair[1].difficulty, pair[0]))
    chained: list[GeneratedConcept] = []
    previous: str | None = None
    for _, concept in ordered[:limit]:
        chained.append(
            concept.model_copy(
                update={"prerequisite_slugs": [previous] if previous is not None else []}
            )
        )
        previous = concept.slug
    return chained
