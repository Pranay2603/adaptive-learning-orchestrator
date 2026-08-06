"""Graph assembly.

    START ─► plan ─┬─► teach ─► await_learner ─► assess ─► track ─┐
                   └─► END                                        │
                        ▲                                         │
                        │        ┌────────────────────────────────┘
                        │        ▼
                        └──── route_next ─┬─► teach   (remediate)
                                          ├─► plan    (advance)
                                          └─► END

The Stage 1 subset of ARCHITECTURE.md section 3. ``route_entry``, ``architect``
and ``diagnose`` arrive in Stage 2; ``recover`` is not a node here because
every node already degrades in place rather than raising (ADR-011).

``route_next`` is a conditional edge rather than a node: it makes no state
changes, so making it a node would add a checkpoint write per turn for nothing.
"""

from __future__ import annotations

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.core.logging import get_logger
from app.graph.nodes import (
    assess_node,
    await_learner_node,
    plan_node,
    route_after_plan,
    route_next,
    teach_node,
    track_node,
)
from app.graph.state import TutorState

logger = get_logger(__name__)


def build_graph() -> StateGraph:
    builder = StateGraph(TutorState)

    builder.add_node("plan", plan_node)
    builder.add_node("teach", teach_node)
    builder.add_node("await_learner", await_learner_node)
    builder.add_node("assess", assess_node)
    builder.add_node("track", track_node)

    builder.add_edge(START, "plan")
    builder.add_conditional_edges("plan", route_after_plan, {"teach": "teach", "end": END})
    builder.add_edge("teach", "await_learner")
    builder.add_edge("await_learner", "assess")
    builder.add_edge("assess", "track")
    builder.add_conditional_edges(
        "track", route_next, {"teach": "teach", "plan": "plan", "end": END}
    )

    return builder


def compile_graph(checkpointer: BaseCheckpointSaver | None = None):  # type: ignore[no-untyped-def]
    """Compile the graph against a checkpointer.

    Passing ``None`` compiles an in-memory graph with no durability. That is
    only ever right for a unit test of routing; anything that should survive a
    restart must be given the Postgres saver.
    """
    graph = build_graph().compile(checkpointer=checkpointer)
    if checkpointer is None:
        logger.warning("graph compiled without a checkpointer; state will not survive restart")
    return graph
