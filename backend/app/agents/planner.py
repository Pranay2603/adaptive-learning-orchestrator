"""The Planner.

Decides what happens next by selecting from the concept DAG. It never modifies
the graph -- ADR-005 put path re-sequencing out of scope, and the honest claim
is queue merging over a fixed graph, not "dynamic curriculum restructuring".

Stage 1 implements one of the three queues from ARCHITECTURE.md section 2.3:

* **DAG frontier** -- concepts whose prerequisites are met and whose mastery is
  below threshold.  *implemented here*
* FSRS due queue -- Stage 3 (ADR-018)
* Open misconceptions -- Stage 3 (ADR-007)

Deliberately deterministic. Selecting from a graph by prerequisite satisfaction
and mastery is a traversal, and an LLM would make it non-reproducible for no
gain -- the same reasoning that keeps the Progress Tracker out of the model
(ADR-013). Stage 2 keeps this traversal and adds the merge across all three
queues.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.models import Concept, ConceptEdge, Mastery
from app.schemas.agents import PlanItem
from app.services.mastery import MASTERY_THRESHOLD, prerequisites_met

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ConceptNode:
    """A DAG node with the learner's standing on it."""

    concept: Concept
    score: float
    is_blocked: bool
    prerequisite_ids: tuple[uuid.UUID, ...]


async def load_graph(
    session: AsyncSession,
    *,
    curriculum_id: uuid.UUID,
    enrollment_id: uuid.UUID,
) -> dict[uuid.UUID, ConceptNode]:
    """Load the whole curriculum plus this learner's mastery in three queries.

    Small graphs, so loading it all beats a recursive CTE and keeps the
    traversal in readable Python.
    """
    concepts = (
        await session.scalars(
            select(Concept)
            .where(Concept.curriculum_id == curriculum_id)
            .order_by(Concept.position, Concept.difficulty)
        )
    ).all()

    edges = (
        await session.scalars(select(ConceptEdge).where(ConceptEdge.curriculum_id == curriculum_id))
    ).all()

    mastery_rows = (
        await session.scalars(select(Mastery).where(Mastery.enrollment_id == enrollment_id))
    ).all()

    prerequisites: dict[uuid.UUID, list[uuid.UUID]] = {c.id: [] for c in concepts}
    for edge in edges:
        prerequisites.setdefault(edge.concept_id, []).append(edge.prerequisite_id)

    by_concept = {row.concept_id: row for row in mastery_rows}

    return {
        concept.id: ConceptNode(
            concept=concept,
            score=by_concept[concept.id].score if concept.id in by_concept else 0.0,
            is_blocked=by_concept[concept.id].is_blocked if concept.id in by_concept else False,
            prerequisite_ids=tuple(prerequisites.get(concept.id, ())),
        )
        for concept in concepts
    }


def frontier(nodes: dict[uuid.UUID, ConceptNode]) -> list[ConceptNode]:
    """Concepts that are ready to be taught, in teaching order.

    Ready means: not already mastered, not blocked by the escalation guard, and
    every prerequisite at threshold. Ordering follows the topological position
    the validator assigned, so the learner walks the graph in a sensible order
    rather than an arbitrary one.
    """
    ready: list[ConceptNode] = []
    for node in nodes.values():
        if node.score >= MASTERY_THRESHOLD or node.is_blocked:
            continue
        prerequisite_scores = [nodes[pid].score for pid in node.prerequisite_ids if pid in nodes]
        if prerequisites_met(prerequisite_scores):
            ready.append(node)

    ready.sort(key=lambda n: (n.concept.position, n.concept.difficulty, n.concept.slug))
    return ready


class Planner:
    """Builds the ordered session plan."""

    async def plan(
        self,
        session: AsyncSession,
        *,
        curriculum_id: uuid.UUID,
        enrollment_id: uuid.UUID,
        difficulty_level: int,
        limit: int = 10,
    ) -> list[PlanItem]:
        nodes = await load_graph(session, curriculum_id=curriculum_id, enrollment_id=enrollment_id)
        ready = frontier(nodes)

        items = [
            PlanItem(
                concept_id=node.concept.id,
                concept_slug=node.concept.slug,
                concept_title=node.concept.title,
                mode="teach",
                # The concept's intrinsic difficulty bounds the learner's
                # current level: an entry concept should not be delivered at
                # difficulty 5 just because the learner is on a streak.
                target_difficulty=max(1, min(difficulty_level, node.concept.difficulty + 1)),
                source="frontier",
                reason=(
                    f"prerequisites met, mastery {node.score:.2f} below {MASTERY_THRESHOLD:.2f}"
                ),
            )
            for node in ready[:limit]
        ]

        logger.info(
            "plan built",
            curriculum_id=str(curriculum_id),
            enrollment_id=str(enrollment_id),
            total_concepts=len(nodes),
            frontier_size=len(ready),
            planned=len(items),
        )
        return items
