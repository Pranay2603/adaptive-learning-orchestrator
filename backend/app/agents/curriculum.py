"""The Stage 1 stand-in for the Curriculum Architect.

A hardcoded three-concept curriculum, seeded into the same tables the generated
one will occupy. There is no Architect agent here and no DAG generation --
that is Stage 2 (ADR-003).

Seeding into the real schema rather than holding the curriculum in memory is
the point: the graph, the Planner and the attempts table all work with concept
UUIDs and foreign keys, so when Stage 2 replaces this module nothing
downstream changes shape.

The three concepts form a genuine prerequisite chain rather than a flat list,
so the Planner's frontier logic and the eventual graph visualisation have
something real to work with::

    function-basics ──► variable-scope ──► closures
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Concept, ConceptEdge, Curriculum, Topic

logger = get_logger(__name__)

SEED_TOPIC_LABEL = "Python Closures"
SEED_TOPIC_SLUG = "python-closures"


@dataclass(frozen=True, slots=True)
class SeedConcept:
    slug: str
    title: str
    summary: str
    difficulty: int
    objectives: list[str] = field(default_factory=list)
    prerequisites: tuple[str, ...] = ()


SEED_CONCEPTS: tuple[SeedConcept, ...] = (
    SeedConcept(
        slug="function-basics",
        title="Defining and Calling Functions",
        summary=(
            "How a function is defined with def, how arguments are bound to "
            "parameters, and how a return value leaves the function."
        ),
        difficulty=1,
        objectives=[
            "Define a function with positional and keyword parameters",
            "Explain what happens to a local name when the function returns",
            "Predict the value a call expression evaluates to",
        ],
    ),
    SeedConcept(
        slug="variable-scope",
        title="Variable Scope and the LEGB Rule",
        summary=(
            "How Python resolves a name through Local, Enclosing, Global and "
            "Builtin scopes, and what global and nonlocal actually change."
        ),
        difficulty=2,
        objectives=[
            "Resolve a name using the LEGB rule",
            "Explain why assignment makes a name local for the whole function",
            "Use nonlocal to rebind a name in an enclosing scope",
        ],
        prerequisites=("function-basics",),
    ),
    SeedConcept(
        slug="closures",
        title="Closures and Captured Variables",
        summary=(
            "How a nested function keeps access to its enclosing scope after "
            "that scope has returned, and what it actually captures."
        ),
        difficulty=3,
        objectives=[
            "Explain what a closure captures, and when it is evaluated",
            "Predict the output of closures created inside a loop",
            "Use a closure to build a function factory",
        ],
        prerequisites=("variable-scope",),
    ),
)


async def ensure_seed_curriculum(session: AsyncSession) -> Curriculum:
    """Return the seed curriculum, creating it on first call.

    Idempotent: keyed on the topic slug, so repeated calls across processes and
    restarts converge on one curriculum rather than accumulating duplicates.
    """
    existing = await session.scalar(
        select(Curriculum)
        .join(Topic, Curriculum.topic_id == Topic.id)
        .where(Topic.slug == SEED_TOPIC_SLUG)
    )
    if existing is not None:
        return existing

    topic = await session.scalar(select(Topic).where(Topic.slug == SEED_TOPIC_SLUG))
    if topic is None:
        topic = Topic(raw_label=SEED_TOPIC_LABEL, slug=SEED_TOPIC_SLUG)
        session.add(topic)
        await session.flush()

    curriculum = Curriculum(
        topic_id=topic.id,
        version=1,
        # Not 'grounded': nothing was retrieved and nothing is cited. Claiming
        # otherwise here would make the Stage 2 grounding metric meaningless.
        status="degraded",
        concept_count=len(SEED_CONCEPTS),
        generation_metadata={
            "source": "hardcoded_seed",
            "stage": "M1",
            "note": "Stage 1 placeholder; replaced by the Curriculum Architect in Stage 2",
        },
    )
    session.add(curriculum)
    await session.flush()

    by_slug: dict[str, Concept] = {}
    for position, seed in enumerate(SEED_CONCEPTS):
        concept = Concept(
            curriculum_id=curriculum.id,
            slug=seed.slug,
            title=seed.title,
            summary=seed.summary,
            objectives=list(seed.objectives),
            difficulty=seed.difficulty,
            is_entry=not seed.prerequisites,
            position=position,
        )
        session.add(concept)
        by_slug[seed.slug] = concept
    await session.flush()

    for seed in SEED_CONCEPTS:
        for prerequisite_slug in seed.prerequisites:
            session.add(
                ConceptEdge(
                    prerequisite_id=by_slug[prerequisite_slug].id,
                    concept_id=by_slug[seed.slug].id,
                    curriculum_id=curriculum.id,
                )
            )
    await session.flush()

    logger.info(
        "seeded curriculum",
        topic=SEED_TOPIC_SLUG,
        curriculum_id=str(curriculum.id),
        concepts=len(SEED_CONCEPTS),
    )
    return curriculum
