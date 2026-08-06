"""Graph assembly.

    START ─► entry ─┬─► architect ─┬─► diagnose ──┐
                    ├─► diagnose ──────────────────┤
                    ├─► plan ◄─────────────────────┘
                    └─► END

    diagnose ─┬─► await_probe ─► score_probe ─► diagnose
              └─► plan

    plan ─┬─► teach ─► await_learner ─► assess ─► track ─► route_next
          └─► END                                             │
               ▲                                              │
               │      ┌───────────────────────────────────────┘
               │      ▼
               └── ┬─► teach   (remediate, same concept)
                   ├─► plan    (advance)
                   └─► END

ARCHITECTURE.md section 3, now complete apart from ``recover``, which is not a
node because every node already degrades in place rather than raising (ADR-011).

The conditional edges are functions of state alone. Anything that needs to read
the database happens in a node first -- ``entry_node`` is the clearest case --
so routing stays testable without Postgres or a model.
"""

from __future__ import annotations

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from app.core.logging import get_logger
from app.graph.nodes import (
    architect_node,
    assess_node,
    await_learner_node,
    await_probe_node,
    diagnose_node,
    entry_node,
    plan_node,
    route_after_architect,
    route_after_diagnose,
    route_after_plan,
    route_entry,
    route_next,
    score_probe_node,
    teach_node,
    track_node,
)
from app.graph.state import TutorState

logger = get_logger(__name__)


def build_graph() -> StateGraph:
    builder = StateGraph(TutorState)

    builder.add_node("entry", entry_node)
    builder.add_node("architect", architect_node)
    builder.add_node("diagnose", diagnose_node)
    builder.add_node("await_probe", await_probe_node)
    builder.add_node("score_probe", score_probe_node)
    builder.add_node("plan", plan_node)
    builder.add_node("teach", teach_node)
    builder.add_node("await_learner", await_learner_node)
    builder.add_node("assess", assess_node)
    builder.add_node("track", track_node)

    builder.add_edge(START, "entry")
    builder.add_conditional_edges(
        "entry",
        route_entry,
        {"architect": "architect", "diagnose": "diagnose", "plan": "plan", "end": END},
    )
    builder.add_conditional_edges(
        "architect",
        route_after_architect,
        {"diagnose": "diagnose", "plan": "plan", "end": END},
    )

    # The probing cycle. Three nodes rather than a loop inside one, because
    # each probe suspends on a real interrupt and a resumed node re-runs from
    # its first line (ADR-026).
    builder.add_conditional_edges(
        "diagnose",
        route_after_diagnose,
        {"await_probe": "await_probe", "plan": "plan", "end": END},
    )
    builder.add_edge("await_probe", "score_probe")
    builder.add_edge("score_probe", "diagnose")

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
