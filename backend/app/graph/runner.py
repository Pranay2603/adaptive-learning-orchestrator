"""Driving the compiled graph.

Wraps the two things a transport needs and should not have to know how to do:
run the graph until it pauses, and work out *why* it paused.

Keeping this out of the WebSocket handler means the resume path is testable
without a socket -- which matters, because the resume path is the stage's exit
criterion.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, cast

from langgraph.types import Command, StateSnapshot

from app.core.config import get_settings
from app.core.logging import get_logger
from app.graph.state import TutorState

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Pause:
    """Why the graph stopped.

    ``interrupt_payload`` is the :class:`~app.schemas.events.InterruptEvent`
    dict that ``await_learner`` handed to ``interrupt()``. On resume it is
    replayed to the client, so a learner returning days later sees the question
    they were on rather than a blank screen.
    """

    finished: bool
    interrupt_payload: dict[str, Any] | None = None
    next_nodes: tuple[str, ...] = ()

    @property
    def awaiting_answer(self) -> bool:
        return self.interrupt_payload is not None


def thread_config(thread_id: str) -> dict[str, Any]:
    settings = get_settings()
    return {
        "configurable": {"thread_id": thread_id},
        # Hard cap on node executions per invocation. Independent of the turn
        # budget: this one catches a routing bug, that one caps session length.
        "recursion_limit": settings.graph_recursion_limit,
    }


def pending_interrupt(snapshot: StateSnapshot | None) -> dict[str, Any] | None:
    """Extract the outstanding interrupt payload from a state snapshot."""
    if snapshot is None:
        return None
    for task in snapshot.tasks or ():
        for item in getattr(task, "interrupts", ()) or ():
            value = getattr(item, "value", None)
            if isinstance(value, dict):
                return value
    return None


def describe_pause(snapshot: StateSnapshot | None) -> Pause:
    payload = pending_interrupt(snapshot)
    next_nodes = tuple(snapshot.next) if snapshot is not None and snapshot.next else ()
    return Pause(
        finished=not next_nodes and payload is None,
        interrupt_payload=payload,
        next_nodes=next_nodes,
    )


async def stream_until_pause(
    graph: Any,
    config: dict[str, Any],
    payload: TutorState | Command | None,
) -> AsyncIterator[dict[str, Any]]:
    """Run the graph, yielding the events nodes emit, until it pauses.

    Uses the ``custom`` stream mode: nodes push already-shaped
    :mod:`app.schemas.events` payloads through the stream writer, so the
    transport forwards them without knowing what any of them mean.
    """
    async for chunk in graph.astream(payload, config, stream_mode="custom"):
        if isinstance(chunk, dict):
            yield chunk


async def snapshot_of(graph: Any, config: dict[str, Any]) -> StateSnapshot | None:
    try:
        return cast("StateSnapshot", await graph.aget_state(config))
    except Exception as exc:
        logger.warning("could not read graph state", error=str(exc))
        return None


async def current_state(graph: Any, config: dict[str, Any]) -> TutorState | None:
    snapshot = await snapshot_of(graph, config)
    if snapshot is None or not snapshot.values:
        return None
    return cast("TutorState", snapshot.values)


def resume_with(answer: str) -> Command:
    """Build the resume command for an outstanding interrupt."""
    return Command(resume=answer)
