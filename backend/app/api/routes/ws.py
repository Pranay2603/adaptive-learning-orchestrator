"""WebSocket: run a tutoring session.

The socket is a *view* onto a durable graph thread, not the thing holding the
session together. Everything that matters is in the checkpoint before the
learner is ever asked a question, so a disconnect -- a closed tab, a dropped
network, a killed backend process -- costs nothing. Reconnecting replays the
outstanding question and carries on.

That is the whole product claim, and it is why this handler is written the way
it is: it never holds session state in local variables across an await that the
learner controls. The only state is the checkpoint.

Frames in both directions are typed envelopes (ADR-025); see
:mod:`app.schemas.events`.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy import select

from app.core.logging import bind_context, clear_context, get_logger, log_exception
from app.db.models import Concept, Curriculum, Enrollment, Mastery, Session, Topic
from app.db.session import session_scope
from app.graph.build import compile_graph
from app.graph.checkpointer import get_checkpointer
from app.graph.runner import (
    describe_pause,
    resume_with,
    snapshot_of,
    stream_until_pause,
    thread_config,
)
from app.graph.state import initial_state
from app.llm import tracing
from app.schemas.events import (
    AnswerCommand,
    EndCommand,
    ErrorEvent,
    PingCommand,
    ServerEvent,
    SessionEndEvent,
    SessionStartedEvent,
    StartCommand,
    parse_client_event,
)
from app.services.sessions import mark_completed, mark_suspended

logger = get_logger(__name__)

router = APIRouter(prefix="/api/sessions", tags=["tutoring"])


async def _send(websocket: WebSocket, event: Any) -> None:
    await websocket.send_json(event.model_dump(mode="json"))


async def _load_context(session_id: uuid.UUID) -> dict[str, Any] | None:
    """Everything needed to seed a fresh thread, in one place."""
    async with session_scope() as db:
        record = await db.get(Session, session_id)
        if record is None:
            return None
        enrollment = await db.get(Enrollment, record.enrollment_id)
        if enrollment is None:
            return None
        curriculum = await db.get(Curriculum, enrollment.curriculum_id)
        topic = await db.get(Topic, curriculum.topic_id) if curriculum else None

        rows = (
            await db.execute(
                select(Concept.slug, Mastery.score)
                .join(Mastery, Mastery.concept_id == Concept.id)
                .where(Mastery.enrollment_id == enrollment.id)
            )
        ).all()

        # A curriculum row exists from the moment the session is created, but it
        # is 'pending' until the Architect fills it in. Reporting 'pending'
        # rather than an empty graph is what tells the entry router to build it.
        populated = await db.scalar(
            select(Concept.id).where(Concept.curriculum_id == enrollment.curriculum_id).limit(1)
        )
        status = (curriculum.status if curriculum else "pending") if populated else "pending"

        return {
            "learner_id": record.learner_id,
            "session_id": record.id,
            "enrollment_id": enrollment.id,
            "thread_id": record.thread_id,
            "curriculum_id": enrollment.curriculum_id,
            "curriculum_status": status,
            "topic": topic.raw_label if topic else "",
            "difficulty_level": enrollment.difficulty_level,
            "mastery": {slug: score for slug, score in rows},
            # No mastery row means nobody has measured this learner on this
            # curriculum yet, so the Diagnostician runs before teaching.
            "diagnostic_complete": bool(rows),
        }


@router.websocket("/{session_id}/ws")
async def tutoring_socket(websocket: WebSocket, session_id: uuid.UUID) -> None:
    await websocket.accept()
    bind_context(session_id=str(session_id))

    context = await _load_context(session_id)
    if context is None:
        await _send(
            websocket,
            ErrorEvent(code="session_not_found", message="no such session", recoverable=False),
        )
        await websocket.close()
        clear_context()
        return

    thread_id = context["thread_id"]
    bind_context(thread_id=thread_id)

    graph = compile_graph(get_checkpointer())
    config = thread_config(thread_id)

    snapshot = await snapshot_of(graph, config)
    pause = describe_pause(snapshot)
    has_checkpoint = snapshot is not None and bool(snapshot.values)

    turn_count = (
        int((snapshot.values or {}).get("turn_count", 0))
        if has_checkpoint and snapshot is not None
        else 0
    )

    await _send(
        websocket,
        SessionStartedEvent(
            session_id=session_id,
            thread_id=thread_id,
            topic=context["topic"],
            resumed=has_checkpoint,
            resumed_at_node=pause.next_nodes[0] if pause.next_nodes else None,
            curriculum_status=context["curriculum_status"],
        ),
    )
    logger.info(
        "socket attached",
        resumed=has_checkpoint,
        next_nodes=pause.next_nodes,
        turn_count=turn_count,
    )

    with tracing.trace_session(
        "tutoring_session",
        session_id=str(session_id),
        user_id=str(context["learner_id"]),
        metadata={"thread_id": thread_id, "resumed": has_checkpoint},
        tags=["m1"],
    ):
        try:
            await _run(websocket, graph, config, context, pause, has_checkpoint, turn_count)
        except WebSocketDisconnect:
            # Expected. The checkpoint already holds everything.
            async with session_scope() as db:
                await mark_suspended(db, session_id, turn_count)
            logger.info("socket disconnected; session suspended", thread_id=thread_id)
        except Exception as exc:
            log_exception(logger, exc, "websocket handler failed", thread_id=thread_id)
            try:
                await _send(
                    websocket,
                    ErrorEvent(code="internal_error", message=str(exc), recoverable=True),
                )
            except Exception as send_failure:
                # The socket is already gone. Nothing left to tell anyone, and
                # the checkpoint is intact regardless.
                logger.debug("could not deliver error frame", error=str(send_failure))
        finally:
            clear_context()


async def _run(
    websocket: WebSocket,
    graph: Any,
    config: dict[str, Any],
    context: dict[str, Any],
    pause: Any,
    has_checkpoint: bool,
    turn_count: int,
) -> None:
    session_id: uuid.UUID = context["session_id"]

    # Wait for an explicit start, so a client can attach its listeners before
    # tokens begin arriving.
    if not await _await_start(websocket):
        await _suspend(session_id, turn_count)
        return

    if has_checkpoint and pause.finished:
        await _send(
            websocket,
            SessionEndEvent(reason="completed", turn_count=turn_count),
        )
        return

    awaiting_answer = pause.awaiting_answer
    if awaiting_answer and pause.interrupt_payload:
        # Replay the outstanding question. This is what a learner returning
        # days later sees, and it comes from the checkpoint, not from memory.
        await websocket.send_json(pause.interrupt_payload)
        logger.info("replayed pending interrupt")

    payload: Any = (
        None
        if has_checkpoint
        else initial_state(
            learner_id=context["learner_id"],
            session_id=context["session_id"],
            enrollment_id=context["enrollment_id"],
            topic=context["topic"],
            curriculum_id=context["curriculum_id"],
            curriculum_status=context["curriculum_status"],
            difficulty_level=context["difficulty_level"],
            mastery=context["mastery"],
            diagnostic_complete=context["diagnostic_complete"],
        )
    )

    while True:
        if awaiting_answer:
            answer = await _await_answer(websocket)
            if answer is None:
                await _suspend(session_id, turn_count)
                return
            payload = resume_with(answer)
            awaiting_answer = False

        async for event in stream_until_pause(graph, config, payload):
            await websocket.send_json(event)
        payload = None

        snapshot = await snapshot_of(graph, config)
        pause = describe_pause(snapshot)
        values = snapshot.values if snapshot else {}
        turn_count = int(values.get("turn_count", turn_count))

        if pause.awaiting_answer and pause.interrupt_payload:
            await websocket.send_json(pause.interrupt_payload)
            awaiting_answer = True
            continue

        if not pause.finished:
            # Paused with work still queued and nothing to ask for. Treat it as
            # a suspension rather than looping: something upstream degraded.
            logger.warning("graph paused without an interrupt", next_nodes=pause.next_nodes)
            await _suspend(session_id, turn_count)
            return

        reason = values.get("end_reason") or "completed"
        async with session_scope() as db:
            await mark_completed(db, session_id, turn_count=turn_count)
        await _send(websocket, SessionEndEvent(reason=reason, turn_count=turn_count))
        logger.info("session complete", reason=reason, turn_count=turn_count)
        return


async def _await_start(websocket: WebSocket) -> bool:
    """Block until the client sends ``start``. False means it gave up."""
    while True:
        event = await _receive(websocket)
        if event is None:
            continue
        if isinstance(event, StartCommand):
            return True
        if isinstance(event, EndCommand):
            return False
        if isinstance(event, PingCommand):
            continue
        await _send(
            websocket,
            ErrorEvent(code="unexpected_event", message="send {'type': 'start'} first"),
        )


async def _await_answer(websocket: WebSocket) -> str | None:
    """Block until the client answers. None means it disconnected or ended."""
    while True:
        event = await _receive(websocket)
        if event is None:
            continue
        if isinstance(event, AnswerCommand):
            return event.text
        if isinstance(event, EndCommand):
            return None
        if isinstance(event, PingCommand | StartCommand):
            continue


async def _receive(websocket: WebSocket) -> ServerEvent | Any | None:
    """Read one client frame. Returns None for anything unparseable."""
    raw = await websocket.receive_json()
    try:
        return parse_client_event(raw)
    except ValidationError as exc:
        await _send(
            websocket,
            ErrorEvent(code="invalid_event", message=exc.errors()[0]["msg"]),
        )
        return None


async def _suspend(session_id: uuid.UUID, turn_count: int) -> None:
    async with session_scope() as db:
        await mark_suspended(db, session_id, turn_count)
