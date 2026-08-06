"""REST: start a session.

One endpoint, per the Stage 1 scope. Everything else about running a session
happens over the WebSocket.

No authentication yet -- JWT is M6. The learner is identified by an email in
the request body and created on demand, which is fine for local development and
is called out in the response model so nobody mistakes it for a design.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.db.session import get_db
from app.services.sessions import start_session

logger = get_logger(__name__)

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


class StartSessionRequest(BaseModel):
    #: M6 replaces this with the subject of a verified JWT.
    learner_email: EmailStr | None = Field(
        default=None,
        description="Identifies the learner. Created on first use. Temporary until M6 auth.",
    )
    topic: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Any technical topic, e.g. 'Rust ownership' or 'PostgreSQL indexing'. "
            "Normalized and used as the curriculum cache key, so two learners naming "
            "the same topic share one generated graph. A topic nobody has studied "
            "yet is built by the Curriculum Architect on the WebSocket, not here."
        ),
    )
    resume: bool = Field(
        default=True,
        description=(
            "Resume the most recent unfinished session for this learner instead of "
            "starting a new thread. Set false to force a fresh one."
        ),
    )


class StartSessionResponse(BaseModel):
    session_id: uuid.UUID
    #: The LangGraph thread. Also the WebSocket's identity for this session.
    thread_id: str
    learner_id: uuid.UUID
    enrollment_id: uuid.UUID
    topic: str
    #: 'pending' means the Curriculum Architect has not run for this topic yet.
    #: It runs on the WebSocket, so the client should connect and watch.
    curriculum_status: str
    curriculum_id: uuid.UUID
    difficulty_level: int
    mastery: dict[str, float]
    resumed: bool
    #: Where to connect to actually run the session.
    websocket_url: str


@router.post(
    "",
    response_model=StartSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start or resume a tutoring session",
)
async def create_session(
    payload: StartSessionRequest,
    db: AsyncSession = Depends(get_db),
) -> StartSessionResponse:
    started = await start_session(
        db,
        learner_email=payload.learner_email,
        topic=payload.topic,
        resume=payload.resume,
    )
    return StartSessionResponse(
        session_id=started.session_id,
        thread_id=started.thread_id,
        learner_id=started.learner_id,
        enrollment_id=started.enrollment_id,
        topic=started.topic,
        curriculum_status=started.curriculum_status,
        curriculum_id=started.curriculum_id,
        difficulty_level=started.difficulty_level,
        mastery=started.mastery,
        resumed=started.resumed,
        websocket_url=f"/api/sessions/{started.session_id}/ws",
    )
