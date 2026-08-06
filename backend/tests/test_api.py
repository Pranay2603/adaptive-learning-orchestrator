"""API tests: the REST endpoint and the WebSocket channel.

Driven through ``TestClient``, so the FastAPI lifespan runs for real -- the
checkpointer pool and the MCP client are opened the same way they are in
production. The LLM is the stub provider; nothing else is faked.

These are synchronous tests on purpose. ``TestClient`` owns its own event loop,
and its ``websocket_connect`` is the only straightforward way to drive a
WebSocket end to end.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.llm.router import LlmRouter, set_router
from app.main import create_app
from tests.conftest import script_agents


def _unique_email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.com"


def _unique_topic() -> str:
    """A topic no other test has built.

    Curricula are cached across the whole run by design (ADR-003), so a shared
    literal topic would make "is this the first learner of this topic?" depend
    on test ordering. Tests that need two learners on *one* topic pass the same
    value explicitly.
    """
    return f"Widget internals {uuid.uuid4().hex[:8]}"


@pytest.fixture
def client(no_diagnostic) -> Iterator[TestClient]:
    """A live app with the LLM stubbed.

    Diagnostic probing is off here so these tests stay about the transport. The
    probing loop has its own coverage in ``test_diagnostician.py``.
    """
    router = LlmRouter()
    set_router(router)
    router.stub.reset()
    script_agents(router)
    with TestClient(create_app()) as test_client:
        yield test_client


def _start(client: TestClient, **body) -> dict:
    payload = {"learner_email": _unique_email(), "topic": _unique_topic(), **body}
    response = client.post("/api/sessions", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def test_health(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    # Reported, because a silently ungrounded curriculum is the failure this
    # project most wants to avoid. False is degraded, not unhealthy.
    assert body["mcp_available"] is False


def test_start_session_creates_a_thread(client: TestClient) -> None:
    body = _start(client)

    assert body["resumed"] is False
    assert body["thread_id"].startswith("session-")
    assert body["topic"]
    # Nobody has studied this topic yet, so the graph does not exist. It is
    # built on the WebSocket rather than here: generation takes tens of seconds
    # and a blocked POST would have nothing to show for it.
    assert body["curriculum_status"] == "pending"
    assert body["websocket_url"] == f"/api/sessions/{body['session_id']}/ws"
    assert body["mastery"] == {}


def test_any_topic_is_accepted(client: TestClient) -> None:
    """ADR-002: open domain. There is no fixed subject."""
    for topic in ("Rust ownership", "PostgreSQL indexing", "git rebase"):
        # Suffixed so the assertion is about a topic no earlier test has built.
        named = f"{topic} {uuid.uuid4().hex[:6]}"
        body = _start(client, topic=named)
        assert body["topic"] == named
        assert body["curriculum_status"] == "pending"


def test_the_same_topic_phrased_differently_shares_one_curriculum(client: TestClient) -> None:
    """ADR-003. The cache key is the normalized topic, not the raw string."""
    suffix = uuid.uuid4().hex[:6]
    one = _start(client, topic=f"React Hooks {suffix}")
    two = _start(client, topic=f"react  hooks!  {suffix}")

    assert one["curriculum_id"] == two["curriculum_id"]


def test_one_learner_can_hold_several_topics_at_once(client: TestClient) -> None:
    """ADR-017: multiple concurrent enrollments."""
    email = _unique_email()
    one = _start(client, learner_email=email, topic=_unique_topic())
    two = _start(client, learner_email=email, topic=_unique_topic())

    assert one["learner_id"] == two["learner_id"]
    assert one["curriculum_id"] != two["curriculum_id"]
    assert one["enrollment_id"] != two["enrollment_id"]
    assert one["session_id"] != two["session_id"]


def test_starting_twice_resumes_the_same_thread(client: TestClient) -> None:
    """Returning to an unfinished session must not orphan its checkpoint."""
    email = _unique_email()
    topic = _unique_topic()
    first = _start(client, learner_email=email, topic=topic)
    second = _start(client, learner_email=email, topic=topic)

    assert second["session_id"] == first["session_id"]
    assert second["thread_id"] == first["thread_id"]
    assert second["resumed"] is True


def test_resuming_is_scoped_to_the_topic(client: TestClient) -> None:
    """With several topics in flight, resuming must pick the one asked for."""
    email = _unique_email()
    first_topic, second_topic = _unique_topic(), _unique_topic()
    rust = _start(client, learner_email=email, topic=first_topic)
    _start(client, learner_email=email, topic=second_topic)
    again = _start(client, learner_email=email, topic=first_topic)

    assert again["session_id"] == rust["session_id"]
    assert again["resumed"] is True


def test_resume_false_forces_a_new_thread(client: TestClient) -> None:
    email = _unique_email()
    topic = _unique_topic()
    first = _start(client, learner_email=email, topic=topic)
    second = _start(client, learner_email=email, topic=topic, resume=False)

    assert second["session_id"] != first["session_id"]
    assert second["thread_id"] != first["thread_id"]
    assert second["resumed"] is False


def test_two_learners_get_separate_enrollments(client: TestClient) -> None:
    topic = _unique_topic()
    one = _start(client, topic=topic)
    two = _start(client, topic=topic)

    assert one["learner_id"] != two["learner_id"]
    assert one["enrollment_id"] != two["enrollment_id"]
    # ...but they share the cached curriculum (ADR-003).
    assert one["curriculum_id"] == two["curriculum_id"]


def test_start_session_rejects_a_malformed_email(client: TestClient) -> None:
    response = client.post("/api/sessions", json={"learner_email": "not-an-email"})
    assert response.status_code == 422


def test_start_session_rejects_an_overlong_topic(client: TestClient) -> None:
    response = client.post("/api/sessions", json={"topic": "x" * 500})
    assert response.status_code == 422


def test_start_session_accepts_an_empty_body(client: TestClient) -> None:
    """Everything is optional until M6 auth makes identity mandatory."""
    assert client.post("/api/sessions", json={}).status_code == 201


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------


def _drain_until(websocket, *types: str, limit: int = 400) -> list[dict]:
    """Collect frames until one of ``types`` arrives."""
    collected: list[dict] = []
    for _ in range(limit):
        frame = websocket.receive_json()
        collected.append(frame)
        if frame["type"] in types:
            return collected
    raise AssertionError(f"never saw any of {types}; got {[f['type'] for f in collected]}")


def test_websocket_builds_the_curriculum_then_teaches(client: TestClient) -> None:
    """The Stage 2 exit criterion, over the transport.

    Name a topic, watch it get built, and get taught from it.
    """
    started = _start(client)

    with client.websocket_connect(started["websocket_url"]) as websocket:
        hello = websocket.receive_json()
        assert hello["type"] == "session_started"
        assert hello["resumed"] is False
        assert hello["curriculum_status"] == "pending"

        websocket.send_json({"type": "start"})
        frames = _drain_until(websocket, "interrupt")

    kinds = [f["type"] for f in frames]
    assert "curriculum" in kinds
    assert "concept_started" in kinds
    assert kinds.count("token") > 1
    assert "tutor_done" in kinds

    curriculum = next(f for f in frames if f["type"] == "curriculum")
    assert curriculum["concept_count"] == 6
    assert curriculum["cached"] is False

    question = frames[-1]
    assert question["type"] == "interrupt"
    assert question["question"]
    assert question["purpose"] == "assessment"


def test_a_degraded_curriculum_is_surfaced_to_the_learner(client: TestClient) -> None:
    """ADR-011: degradation is loud, never silent.

    MCP is off in tests, so nothing can be retrieved and the curriculum is
    ungrounded. The learner is told, with a reason.
    """
    started = _start(client)

    with client.websocket_connect(started["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "start"})
        frames = _drain_until(websocket, "interrupt")

    curriculum = next(f for f in frames if f["type"] == "curriculum")
    assert curriculum["status"] == "degraded"
    assert curriculum["grounded"] is False
    assert curriculum["degraded_reason"]

    banner = next(f for f in frames if f["type"] == "degraded")
    assert banner["code"] == "curriculum_degraded"


def test_websocket_grades_an_answer_and_reports_mastery(client: TestClient) -> None:
    started = _start(client)

    with client.websocket_connect(started["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "start"})
        _drain_until(websocket, "interrupt")

        websocket.send_json({"type": "answer", "text": "The enclosing scope, by reference."})
        frames = _drain_until(websocket, "interrupt", "session_end")

    graded = next(f for f in frames if f["type"] == "assessment")
    assert graded["is_correct"] is True
    assert graded["grading_method"] == "rubric"

    mastery = next(f for f in frames if f["type"] == "mastery")
    assert mastery["current"] > mastery["previous"]
    assert mastery["concept_slug"] == "function-basics"


def test_reconnecting_replays_the_outstanding_question(client: TestClient) -> None:
    """The M1 exit criterion, over the transport, still holding after M2.

    The first socket is closed mid-lesson. The second is a brand new connection
    that knows only the session id, and it must come back to the same question.
    """
    started = _start(client)

    with client.websocket_connect(started["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "start"})
        first_question = _drain_until(websocket, "interrupt")[-1]

    with client.websocket_connect(started["websocket_url"]) as websocket:
        hello = websocket.receive_json()
        assert hello["type"] == "session_started"
        assert hello["resumed"] is True
        assert hello["resumed_at_node"] == "await_learner"
        # The curriculum exists now, so the reconnect reports it rather than
        # 'pending' -- and the Architect will not run again.
        assert hello["curriculum_status"] == "degraded"

        websocket.send_json({"type": "start"})
        replayed = websocket.receive_json()

    assert replayed["type"] == "interrupt"
    assert replayed["question"] == first_question["question"]
    assert replayed["item_id"] == first_question["item_id"]


def test_a_second_learner_on_a_built_topic_skips_the_architect(client: TestClient) -> None:
    """ADR-003, over the transport: the expensive call happens once."""
    topic = _unique_topic()
    first = _start(client, topic=topic)
    with client.websocket_connect(first["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "start"})
        _drain_until(websocket, "interrupt")

    second = _start(client, topic=topic)
    assert second["curriculum_status"] == "degraded"  # built, not pending

    with client.websocket_connect(second["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "start"})
        frames = _drain_until(websocket, "interrupt")

    nodes = [f["node"] for f in frames if f["type"] == "node_enter"]
    assert "architect" not in nodes
    assert nodes[:2] == ["entry", "plan"]


def test_websocket_rejects_an_unknown_event_type(client: TestClient) -> None:
    started = _start(client)

    with client.websocket_connect(started["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "nonsense"})
        error = websocket.receive_json()

    assert error["type"] == "error"
    assert error["code"] == "invalid_event"


def test_websocket_rejects_an_empty_answer(client: TestClient) -> None:
    started = _start(client)

    with client.websocket_connect(started["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "start"})
        _drain_until(websocket, "interrupt")

        websocket.send_json({"type": "answer", "text": ""})
        error = websocket.receive_json()

    assert error["type"] == "error"
    assert error["code"] == "invalid_event"


def test_websocket_reports_an_unknown_session(client: TestClient) -> None:
    with client.websocket_connect(f"/api/sessions/{uuid.uuid4()}/ws") as websocket:
        error = websocket.receive_json()

    assert error["type"] == "error"
    assert error["code"] == "session_not_found"
    assert error["recoverable"] is False
