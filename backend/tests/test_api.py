"""API tests: the REST endpoint and the WebSocket channel.

Driven through ``TestClient``, so the FastAPI lifespan runs for real -- the
checkpointer pool is opened the same way it is in production. The LLM is the
stub provider; nothing else is faked.

These are synchronous tests on purpose. ``TestClient`` owns its own event loop,
and its ``websocket_connect`` is the only straightforward way to drive a
WebSocket end to end.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from app.llm.router import LlmRouter, set_router
from app.main import create_app


def _unique_email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.com"


def _script_stub(router: LlmRouter) -> None:
    def respond(request):
        prompt = request.prompt
        if "assessment questions" in prompt:
            return json.dumps(
                {
                    "prompt": "What does a closure capture?",
                    "kind": "conceptual",
                    "difficulty": 2,
                    "criteria": [
                        {"name": "accuracy", "description": "names the scope", "weight": 1.0}
                    ],
                    "reference_answer": "The enclosing scope.",
                }
            )
        if "grade a learner" in prompt:
            return json.dumps(
                {
                    "score": 1.0,
                    "is_correct": True,
                    "feedback": "Exactly right.",
                    "misconception": None,
                }
            )
        return "Functions bind arguments to parameters and return a value."

    router.stub.set_default(respond)


@pytest.fixture
def client() -> Iterator[TestClient]:
    router = LlmRouter()
    set_router(router)
    router.stub.reset()
    _script_stub(router)
    with TestClient(create_app()) as test_client:
        yield test_client


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


def test_health(client: TestClient) -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_start_session_creates_a_thread(client: TestClient) -> None:
    response = client.post("/api/sessions", json={"learner_email": _unique_email()})

    assert response.status_code == 201
    body = response.json()
    assert body["resumed"] is False
    assert body["thread_id"].startswith("session-")
    assert body["topic"]
    # The seed curriculum is explicitly not grounded -- nothing was retrieved.
    assert body["curriculum_status"] == "degraded"
    assert body["websocket_url"] == f"/api/sessions/{body['session_id']}/ws"
    assert body["mastery"] == {}


def test_starting_twice_resumes_the_same_thread(client: TestClient) -> None:
    """Returning to an unfinished session must not orphan its checkpoint."""
    email = _unique_email()
    first = client.post("/api/sessions", json={"learner_email": email}).json()
    second = client.post("/api/sessions", json={"learner_email": email}).json()

    assert second["session_id"] == first["session_id"]
    assert second["thread_id"] == first["thread_id"]
    assert second["resumed"] is True


def test_resume_false_forces_a_new_thread(client: TestClient) -> None:
    email = _unique_email()
    first = client.post("/api/sessions", json={"learner_email": email}).json()
    second = client.post("/api/sessions", json={"learner_email": email, "resume": False}).json()

    assert second["session_id"] != first["session_id"]
    assert second["thread_id"] != first["thread_id"]
    assert second["resumed"] is False


def test_two_learners_get_separate_enrollments(client: TestClient) -> None:
    one = client.post("/api/sessions", json={"learner_email": _unique_email()}).json()
    two = client.post("/api/sessions", json={"learner_email": _unique_email()}).json()

    assert one["learner_id"] != two["learner_id"]
    assert one["enrollment_id"] != two["enrollment_id"]
    # ...but they share the cached curriculum (ADR-003).
    assert one["topic"] == two["topic"]


def test_start_session_rejects_a_malformed_email(client: TestClient) -> None:
    response = client.post("/api/sessions", json={"learner_email": "not-an-email"})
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


def test_websocket_teaches_then_waits_for_an_answer(client: TestClient) -> None:
    started = client.post("/api/sessions", json={"learner_email": _unique_email()}).json()

    with client.websocket_connect(started["websocket_url"]) as websocket:
        hello = websocket.receive_json()
        assert hello["type"] == "session_started"
        assert hello["resumed"] is False
        assert hello["thread_id"] == started["thread_id"]

        websocket.send_json({"type": "start"})
        frames = _drain_until(websocket, "interrupt")

        kinds = [f["type"] for f in frames]
        assert "concept_started" in kinds
        assert kinds.count("token") > 1
        assert "tutor_done" in kinds

        question = frames[-1]
        assert question["type"] == "interrupt"
        assert question["question"]
        assert question["kind"] == "conceptual"


def test_websocket_grades_an_answer_and_reports_mastery(client: TestClient) -> None:
    started = client.post("/api/sessions", json={"learner_email": _unique_email()}).json()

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
    """The stage's exit criterion, over the transport.

    The first socket is closed mid-lesson. The second one is a brand new
    connection that knows only the session id, and it must come back to the
    same question.
    """
    started = client.post("/api/sessions", json={"learner_email": _unique_email()}).json()

    with client.websocket_connect(started["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "start"})
        first_question = _drain_until(websocket, "interrupt")[-1]

    with client.websocket_connect(started["websocket_url"]) as websocket:
        hello = websocket.receive_json()
        assert hello["type"] == "session_started"
        assert hello["resumed"] is True
        assert hello["resumed_at_node"] == "await_learner"

        websocket.send_json({"type": "start"})
        replayed = websocket.receive_json()

    assert replayed["type"] == "interrupt"
    assert replayed["question"] == first_question["question"]
    assert replayed["item_id"] == first_question["item_id"]


def test_websocket_rejects_an_unknown_event_type(client: TestClient) -> None:
    started = client.post("/api/sessions", json={"learner_email": _unique_email()}).json()

    with client.websocket_connect(started["websocket_url"]) as websocket:
        websocket.receive_json()
        websocket.send_json({"type": "nonsense"})
        error = websocket.receive_json()

    assert error["type"] == "error"
    assert error["code"] == "invalid_event"


def test_websocket_rejects_an_empty_answer(client: TestClient) -> None:
    started = client.post("/api/sessions", json={"learner_email": _unique_email()}).json()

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
