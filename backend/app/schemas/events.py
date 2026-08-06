"""WebSocket protocol.

Every frame in both directions is a JSON object with a ``type`` discriminator
(ADR-025). The tutoring channel carries far more than tokens -- interrupt
prompts, grades, mastery deltas, degradation banners, session lifecycle -- and
a raw token stream cannot express any of it without a parallel REST poll.

These models are the source of truth for the TypeScript discriminated union
generated in M5b. Adding a variant means adding it here, not in the frontend.

Naming convention: ``ServerEvent`` goes backend -> client, ``ClientEvent`` goes
client -> backend.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from app.schemas.agents import MisconceptionReport, TeachingMode


class EventBase(BaseModel):
    pass


# ---------------------------------------------------------------------------
# Server -> client
# ---------------------------------------------------------------------------


class SessionStartedEvent(EventBase):
    type: Literal["session_started"] = "session_started"
    session_id: uuid.UUID
    thread_id: str
    topic: str
    #: True when the graph picked up an existing checkpoint rather than
    #: starting fresh. The whole product claim rests on this being visible.
    resumed: bool = False
    #: The node the thread was suspended at, when resuming.
    resumed_at_node: str | None = None
    curriculum_status: Literal["grounded", "degraded", "pending"] = "pending"


class NodeEnterEvent(EventBase):
    """Emitted as each graph node begins.

    Primarily an observability and UI-affordance signal: it is what lets the
    frontend show which agent is currently working.
    """

    type: Literal["node_enter"] = "node_enter"
    node: str


class CurriculumEvent(EventBase):
    """The Curriculum Architect finished, or a cached graph was reused.

    ``status='degraded'`` is the ADR-011 banner: it means the graph was built
    without sources, or by the flat difficulty-ordering fallback after repair
    attempts were exhausted. ``degraded_reason`` says which. The learner is told
    rather than quietly taught from a worse curriculum.
    """

    type: Literal["curriculum"] = "curriculum"
    curriculum_id: uuid.UUID
    topic: str
    status: Literal["grounded", "degraded", "pending"]
    concept_count: int = 0
    #: True when the stored graph was reused instead of regenerated (ADR-003).
    cached: bool = False
    grounded: bool = False
    sources_retrieved: int = 0
    dag_repairs: int = 0
    degraded_reason: str = ""


class ArchitectProgressEvent(EventBase):
    """Progress while a new topic is being built.

    Generation takes tens of seconds on the free tier, and the learner is
    already connected. Silence for that long reads as a hang.
    """

    type: Literal["architect_progress"] = "architect_progress"
    phase: Literal["retrieving", "generating", "validating", "repairing", "persisting"]
    detail: str = ""


class DiagnosticEvent(EventBase):
    """The baseline is established (ARCHITECTURE.md section 2.2)."""

    type: Literal["diagnostic"] = "diagnostic"
    probes_used: int = 0
    probed_slugs: list[str] = Field(default_factory=list)
    #: Concepts whose estimate came from prerequisite inference rather than an
    #: answer. The number that justifies having a prerequisite graph at all.
    inferred_count: int = 0
    mastery: dict[str, float] = Field(default_factory=dict)
    skipped: bool = False


class ConceptStartedEvent(EventBase):
    type: Literal["concept_started"] = "concept_started"
    concept_id: uuid.UUID
    concept_slug: str
    concept_title: str
    mode: TeachingMode
    difficulty: int
    source: str = "frontier"
    reason: str = ""


class TokenEvent(EventBase):
    """One chunk of streamed tutor prose."""

    type: Literal["token"] = "token"
    text: str


class TutorDoneEvent(EventBase):
    type: Literal["tutor_done"] = "tutor_done"
    concept_id: uuid.UUID
    #: The assembled lesson, so a client that connected late or dropped a frame
    #: can render the whole thing without replaying tokens.
    text: str


class InterruptEvent(EventBase):
    """The graph has suspended and is waiting for an answer.

    Once this is sent the checkpoint is durable: the socket may close, the
    process may be killed, and the session resumes here.
    """

    type: Literal["interrupt"] = "interrupt"
    question: str
    item_id: uuid.UUID | None = None
    concept_id: uuid.UUID
    kind: Literal["conceptual", "code"] = "conceptual"
    difficulty: int = 3
    #: Which loop is waiting. A diagnostic probe is not graded against a rubric
    #: and does not count toward mastery the same way, and the UI should not
    #: present it as an exam question the learner has just been taught for.
    purpose: Literal["assessment", "diagnostic"] = "assessment"
    concept_title: str = ""


class AssessmentEvent(EventBase):
    type: Literal["assessment"] = "assessment"
    concept_id: uuid.UUID
    score: float
    is_correct: bool
    feedback: str
    grading_method: str = "rubric"
    misconception: MisconceptionReport | None = None


class MasteryEvent(EventBase):
    type: Literal["mastery"] = "mastery"
    concept_id: uuid.UUID
    concept_slug: str
    previous: float
    current: float
    streak: int
    is_blocked: bool = False


class DegradedEvent(EventBase):
    """A node degraded but the session continues (ADR-011).

    Surfaced rather than logged quietly, because silent degradation is worse
    than loud degradation.
    """

    type: Literal["degraded"] = "degraded"
    node: str
    code: str
    message: str


class ErrorEvent(EventBase):
    """Terminal for this turn. ``recoverable`` says whether the client may
    retry on the same thread."""

    type: Literal["error"] = "error"
    code: str
    message: str
    recoverable: bool = True


class SessionEndEvent(EventBase):
    type: Literal["session_end"] = "session_end"
    reason: Literal["completed", "turn_budget", "plan_exhausted", "client_closed"]
    turn_count: int = 0
    summary: str | None = None


ServerEvent = Annotated[
    SessionStartedEvent
    | NodeEnterEvent
    | CurriculumEvent
    | ArchitectProgressEvent
    | DiagnosticEvent
    | ConceptStartedEvent
    | TokenEvent
    | TutorDoneEvent
    | InterruptEvent
    | AssessmentEvent
    | MasteryEvent
    | DegradedEvent
    | ErrorEvent
    | SessionEndEvent,
    Field(discriminator="type"),
]


# ---------------------------------------------------------------------------
# Client -> server
# ---------------------------------------------------------------------------


class StartCommand(EventBase):
    """Begin, or resume, the session bound to this socket."""

    type: Literal["start"] = "start"


class AnswerCommand(EventBase):
    """The learner's reply to the outstanding interrupt."""

    type: Literal["answer"] = "answer"
    text: str = Field(min_length=1, max_length=20_000)


class PingCommand(EventBase):
    type: Literal["ping"] = "ping"


class EndCommand(EventBase):
    type: Literal["end"] = "end"


ClientEvent = Annotated[
    StartCommand | AnswerCommand | PingCommand | EndCommand,
    Field(discriminator="type"),
]


class ClientEnvelope(BaseModel):
    """Parse wrapper for inbound frames.

    Pydantic needs a model to attach the discriminated union to; validating
    ``ClientEnvelope`` gives a precise error for an unknown ``type`` instead of
    a bare KeyError somewhere in the handler.
    """

    event: ClientEvent


def parse_client_event(payload: dict[str, object]) -> ClientEvent:
    return ClientEnvelope.model_validate({"event": payload}).event
