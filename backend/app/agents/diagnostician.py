"""The Diagnostician.

Establishes a mastery baseline before teaching starts, so a learner who already
knows half the topic is not walked through it from scratch
(ARCHITECTURE.md section 2.2).

**Adaptive probing, not a fixed quiz.** Start at a mid-difficulty concept; on a
correct answer probe something that depends on it, on a wrong answer probe
something it depends on. Stop when the probe budget is spent or when every
concept already has an estimate. Four probes over a twelve-concept graph is the
normal case, and it is only useful because of the second half:

**Prerequisite inference from DAG position.** Mastery of a concept implies
partial mastery of everything it transitively depends on -- you cannot answer a
question about closures without knowing what a function is. Conversely, failing
a concept implies nothing good about what depends on it. That is what turns a
handful of probes into an estimate over the whole graph, and it is the reason
the prerequisite graph is worth generating at all.

**The split of responsibilities is deliberate.** Which concept to probe next,
and how the results propagate, are graph arithmetic and live in Python -- the
same reasoning as ADR-013. The model writes the probe question and grades the
answer, which is the part that actually needs a model.
"""

from __future__ import annotations

import uuid
from collections import deque
from dataclasses import dataclass, field

from app.core.logging import get_logger
from app.llm.base import system, user
from app.llm.router import LlmRouter
from app.llm.structured import generate_structured
from app.schemas.agents import (
    AssessmentItemSpec,
    ConceptContext,
    DiagnosticGrade,
    DiagnosticProbeSpec,
)
from app.services.mastery import MASTERY_THRESHOLD, infer_prerequisite_credit

logger = get_logger(__name__)

#: Mastery assigned to a concept whose *dependent* was answered correctly, via
#: infer_prerequisite_credit. Below this the inference is not worth recording.
_MIN_INFERRED = 0.05

_PROBE_SYSTEM = """\
You write short diagnostic questions. The purpose is not to teach or to grade \
fairly -- it is to find out, in one question, whether this learner already \
understands a concept.

A good diagnostic probe:
- can be answered in one or two sentences by someone who knows the concept
- cannot be answered by someone who has only heard the term
- targets the single thing people most often get wrong about it
- does not hint at its own answer

Keep it to one question. No preamble, no encouragement, no multi-part questions."""

_PROBE_USER = """\
Topic: {topic}
Concept: {title}
What it covers: {summary}
{objectives}
Write one diagnostic question about "{title}" at difficulty {difficulty} out of 5."""

_GRADE_SYSTEM = """\
You are assessing whether a learner already knows a concept, before any \
teaching has happened. This is a baseline measurement, not an exam.

Score what the answer demonstrates:
- 0.9-1.0 clearly knows it, including the subtlety the question targeted
- 0.6-0.8 broadly correct with a gap
- 0.3-0.5 partial or muddled understanding
- 0.0-0.2 does not know it, or did not engage ("no idea", blank, off-topic)

"I don't know" is a perfectly good diagnostic signal. Score it low and set \
confidence high -- you have learned something definite.

Set confidence to how much this one answer tells you about the learner's grasp \
of the concept. A detailed answer is informative whether it is right or wrong; \
a one-word answer is not."""

_GRADE_USER = """\
Concept: {title}
What it covers: {summary}

Question asked: {prompt}

The learner answered:
\"\"\"
{answer}
\"\"\""""


# ---------------------------------------------------------------------------
# The graph, as the Diagnostician sees it
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DiagnosticNode:
    concept_id: uuid.UUID
    slug: str
    title: str
    summary: str
    difficulty: int
    position: int
    prerequisite_slugs: tuple[str, ...] = ()
    dependent_slugs: tuple[str, ...] = ()


@dataclass(slots=True)
class DiagnosticState:
    """What probing has established so far.

    Lives in graph state between the probe and the answer, so it survives the
    interrupt like everything else.
    """

    #: slug -> estimated mastery. Directly probed and inferred together.
    estimates: dict[str, float] = field(default_factory=dict)
    #: Slugs actually asked about, in order.
    probed: list[str] = field(default_factory=list)
    #: How the last probe went, driving the next selection.
    last_correct: bool | None = None
    last_slug: str | None = None

    def covered(self, slug: str) -> bool:
        return slug in self.estimates


def build_nodes(
    rows: list[tuple[uuid.UUID, str, str, str, int, int]],
    edges: list[tuple[str, str]],
) -> dict[str, DiagnosticNode]:
    """Index concepts and edges. ``edges`` are ``(prerequisite_slug, slug)``."""
    prerequisites: dict[str, list[str]] = {row[1]: [] for row in rows}
    dependents: dict[str, list[str]] = {row[1]: [] for row in rows}
    for prerequisite, dependent in edges:
        if prerequisite in prerequisites and dependent in prerequisites:
            prerequisites[dependent].append(prerequisite)
            dependents[prerequisite].append(dependent)

    return {
        slug: DiagnosticNode(
            concept_id=concept_id,
            slug=slug,
            title=title,
            summary=summary,
            difficulty=difficulty,
            position=position,
            prerequisite_slugs=tuple(prerequisites[slug]),
            dependent_slugs=tuple(dependents[slug]),
        )
        for concept_id, slug, title, summary, difficulty, position in rows
    }


# ---------------------------------------------------------------------------
# Selection and propagation -- deterministic
# ---------------------------------------------------------------------------


def select_probe(nodes: dict[str, DiagnosticNode], state: DiagnosticState) -> DiagnosticNode | None:
    """Pick the next concept to probe, or None when probing is done.

    The adaptive rule of section 2.2, as graph movement rather than as a
    difficulty dial: after a success, look at what the answered concept
    unlocks; after a failure, look at what it rests on. Both fall back to the
    most informative uncovered concept -- the one nearest the middle of the
    graph, because probing the first or last node tells you the least.
    """
    uncovered = [node for node in nodes.values() if not state.covered(node.slug)]
    if not uncovered:
        return None

    if state.last_slug is not None and state.last_slug in nodes:
        anchor = nodes[state.last_slug]
        # Move outward from the anchor: forward on success, back on failure.
        direction = anchor.dependent_slugs if state.last_correct else anchor.prerequisite_slugs
        neighbours = [
            nodes[slug] for slug in direction if slug in nodes and not state.covered(slug)
        ]
        if neighbours:
            # Hardest unlocked concept on success, easiest unmet one on failure:
            # in both directions, the most informative next question.
            neighbours.sort(
                key=lambda n: (n.difficulty, n.position),
                reverse=bool(state.last_correct),
            )
            return neighbours[0]

    # No usable neighbour. Take the uncovered concept closest to the middle of
    # the topological order, which splits the remaining graph most evenly.
    midpoint = (len(nodes) - 1) / 2
    uncovered.sort(key=lambda n: (abs(n.position - midpoint), n.position))
    return uncovered[0]


def propagate(
    nodes: dict[str, DiagnosticNode],
    state: DiagnosticState,
    *,
    slug: str,
    score: float,
) -> dict[str, float]:
    """Record a probe result and infer across the graph. Returns what changed.

    A correct answer grants transitive prerequisites partial credit, decaying
    with distance -- knowing closures says a lot about scope and rather less
    about what a function is. A wrong answer says nothing definite about
    prerequisites (the learner may know them perfectly well), so it propagates
    only *forward*, marking dependents as not yet demonstrated.

    Inference never overwrites a direct measurement, and never lowers an
    existing estimate. Both would let a guess undo an observation.
    """
    changed: dict[str, float] = {slug: score}
    state.estimates[slug] = score
    if slug not in state.probed:
        state.probed.append(slug)
    state.last_slug = slug
    state.last_correct = score >= MASTERY_THRESHOLD

    if state.last_correct:
        credit = infer_prerequisite_credit(score)
        queue = deque((prerequisite, credit) for prerequisite in nodes[slug].prerequisite_slugs)
        visited: set[str] = {slug}
        while queue:
            current, value = queue.popleft()
            if current in visited or current not in nodes or value < _MIN_INFERRED:
                continue
            visited.add(current)
            if current not in state.probed and value > state.estimates.get(current, 0.0):
                state.estimates[current] = value
                changed[current] = value
            queue.extend(
                (prerequisite, infer_prerequisite_credit(value))
                for prerequisite in nodes[current].prerequisite_slugs
            )
    else:
        for dependent in nodes[slug].dependent_slugs:
            if dependent not in state.probed and dependent not in state.estimates:
                state.estimates[dependent] = 0.0
                changed[dependent] = 0.0

    return changed


def finalize(nodes: dict[str, DiagnosticNode], state: DiagnosticState) -> dict[str, float]:
    """Fill in every concept still without an estimate.

    Anything untouched by probing or inference starts at zero -- unknown until
    demonstrated. Being explicit means the Planner sees a complete mastery map
    and never has to distinguish "no row" from "scored zero".
    """
    return {slug: state.estimates.get(slug, 0.0) for slug in nodes}


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------


class Diagnostician:
    """Writes probe questions and grades them. The model half of the job."""

    def __init__(self, router: LlmRouter | None = None) -> None:
        self._router = router

    async def write_probe(
        self, concept: ConceptContext, *, difficulty: int | None = None
    ) -> AssessmentItemSpec:
        objectives = "\n".join(f"- {o}" for o in concept.objectives)
        target = difficulty or concept.difficulty
        result = await generate_structured(
            "diagnostician",
            DiagnosticProbeSpec,
            [
                system(_PROBE_SYSTEM),
                user(
                    _PROBE_USER.format(
                        topic=concept.topic,
                        title=concept.title,
                        summary=concept.summary,
                        objectives=(
                            f"They should be able to:\n{objectives}\n" if objectives else ""
                        ),
                        difficulty=target,
                    )
                ),
            ],
            router=self._router,
            trace_name="diagnostician:write_probe",
        )
        probe = result.value
        logger.info(
            "diagnostic probe written",
            concept=concept.slug,
            difficulty=target,
            repairs=result.repairs,
        )
        # Reuses the assessment item contract so the WebSocket envelope, the
        # interrupt payload and the attempts table need no probe-specific path.
        return AssessmentItemSpec(
            prompt=probe.question,
            kind="conceptual",
            difficulty=max(1, min(5, target)),
            criteria=[],
            reference_answer=probe.reference_answer,
        )

    async def grade_probe(
        self, item: AssessmentItemSpec, answer: str, *, concept: ConceptContext
    ) -> DiagnosticGrade:
        result = await generate_structured(
            "diagnostician",
            DiagnosticGrade,
            [
                system(_GRADE_SYSTEM),
                user(
                    _GRADE_USER.format(
                        title=concept.title,
                        summary=concept.summary,
                        prompt=item.prompt,
                        answer=answer or "(no answer given)",
                    )
                ),
            ],
            router=self._router,
            trace_name="diagnostician:grade_probe",
        )
        grade = result.value
        logger.info(
            "diagnostic probe graded",
            concept=concept.slug,
            score=grade.score,
            confidence=grade.confidence,
        )
        return grade
