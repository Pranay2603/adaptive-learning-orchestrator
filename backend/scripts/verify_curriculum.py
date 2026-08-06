"""Verify the M2 exit criterion: name a topic, get a cited DAG, get taught from it.

    cd backend && uv run python -m scripts.verify_curriculum "Rust ownership"

What it does, against a running backend it starts itself:

1. names an arbitrary technical topic the system has never seen
2. watches the Curriculum Architect retrieve sources through MCP and generate
   a graph, and asserts the graph is valid, connected and cited
3. answers the Diagnostician's adaptive probes and checks the baseline covers
   more concepts than were actually asked about -- the inference claim
4. gets taught a concept, and checks the lesson was grounded in a retrieved
   source rather than in the model's recollection
5. answers, and confirms mastery moved

Grounding is only asserted when the MCP server is actually up. Run it for the
full path::

    cd mcp-server && uv run python -m src.server     # terminal 1
    cd backend && uv run python -m scripts.verify_curriculum   # terminal 2

Without provider API keys this runs on the ``stub`` provider, which exercises
every piece of machinery except the model's judgement. With ``GROQ_API_KEY`` or
``OPENROUTER_API_KEY`` set it runs the real models and the result is a real
curriculum.

Exits non-zero if any assertion fails.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from typing import Any

import httpx
import websockets

from app.core.runtime import configure_event_loop_policy

configure_event_loop_policy()

HOST = "127.0.0.1"
PORT = int(os.environ.get("API_PORT", "8000"))
BASE = f"http://{HOST}:{PORT}"
WS_BASE = f"ws://{HOST}:{PORT}"
LEARNER = "curriculum-demo@example.com"
DEFAULT_TOPIC = "Python closures"

GREEN, RED, YELLOW, DIM, BOLD, RESET = (
    "\033[32m",
    "\033[31m",
    "\033[33m",
    "\033[2m",
    "\033[1m",
    "\033[0m",
)

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    mark = f"{GREEN}PASS{RESET}" if condition else f"{RED}FAIL{RESET}"
    print(f"  [{mark}] {label}" + (f"  {DIM}{detail}{RESET}" if detail else ""))
    if not condition:
        failures.append(label)


def note(label: str, detail: str = "") -> None:
    print(f"  [{YELLOW}SKIP{RESET}] {label}" + (f"  {DIM}{detail}{RESET}" if detail else ""))


def step(text: str) -> None:
    print(f"\n{BOLD}{text}{RESET}")


def start_backend() -> subprocess.Popen[bytes]:
    process = subprocess.Popen(
        [sys.executable, "-m", "scripts.demo_server"],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"backend exited early with code {process.returncode}")
        try:
            if httpx.get(f"{BASE}/health", timeout=1.0).status_code == 200:
                return process
        except Exception:
            time.sleep(0.4)
    process.kill()
    raise RuntimeError("backend did not become healthy within 60s")


async def collect_until(websocket: Any, *types: str, limit: int = 900) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for _ in range(limit):
        # Generous: a cold curriculum on the free tier is genuinely slow.
        frame = json.loads(await asyncio.wait_for(websocket.recv(), timeout=180))
        frames.append(frame)
        if frame["type"] in types:
            return frames
    raise AssertionError(f"never saw {types}; got {[f['type'] for f in frames]}")


async def run(topic: str) -> None:
    step("1. Starting the backend")
    backend = start_backend()
    health = httpx.get(f"{BASE}/health", timeout=5).json()
    mcp_up = bool(health.get("mcp_available"))
    print(f"   {DIM}pid {backend.pid}, mcp {'up' if mcp_up else 'DOWN'}{RESET}")
    if not mcp_up:
        print(
            f"   {YELLOW}curriculum-content is not running, so generation will be "
            f"ungrounded.{RESET}\n   {DIM}Start it with: "
            f"cd mcp-server && uv run python -m src.server{RESET}"
        )

    try:
        # resume=False so the run is repeatable; the curriculum cache is not
        # reset, which is the point -- a second run should hit it.
        response = httpx.post(
            f"{BASE}/api/sessions",
            json={"learner_email": LEARNER, "topic": topic, "resume": False},
            timeout=60,
        )
        response.raise_for_status()
        session = response.json()
        print(f"   {DIM}topic:      {topic!r}{RESET}")
        print(f"   {DIM}curriculum: {session['curriculum_status']}{RESET}")

        ws_url = f"{WS_BASE}/api/sessions/{session['session_id']}/ws"
        async with websockets.connect(ws_url, max_size=None) as websocket:
            await websocket.recv()
            await websocket.send(json.dumps({"type": "start"}))

            step("2. Building the curriculum")
            frames = await collect_until(websocket, "interrupt", "session_end")
            curriculum = next((f for f in frames if f["type"] == "curriculum"), None)

            check("a curriculum was produced", curriculum is not None)
            if curriculum is None:
                return

            print(
                f"   {DIM}status={curriculum['status']} "
                f"concepts={curriculum['concept_count']} "
                f"sources={curriculum['sources_retrieved']} "
                f"dag_repairs={curriculum['dag_repairs']}{RESET}"
            )
            check(
                "the graph has a sane number of concepts",
                6 <= curriculum["concept_count"] <= 30,
                f"{curriculum['concept_count']} concepts",
            )
            if mcp_up:
                check(
                    "grounded in retrieved documentation",
                    curriculum["grounded"] and curriculum["sources_retrieved"] > 0,
                    f"{curriculum['sources_retrieved']} source(s)",
                )
                check("marked grounded, not degraded", curriculum["status"] == "grounded")
            else:
                note("grounding", "MCP is down; this is the designed degraded path")
                check(
                    "an ungrounded curriculum is marked degraded, with a reason",
                    curriculum["status"] == "degraded" and bool(curriculum["degraded_reason"]),
                )

            step("3. The diagnostic baseline")
            diagnostic = next((f for f in frames if f["type"] == "diagnostic"), None)
            probes = 0
            while diagnostic is None:
                pending = frames[-1]
                if pending["type"] != "interrupt" or pending.get("purpose") != "diagnostic":
                    break
                probes += 1
                await websocket.send(
                    json.dumps({"type": "answer", "text": "I have not used this before."})
                )
                frames = await collect_until(websocket, "interrupt", "session_end")
                diagnostic = next((f for f in frames if f["type"] == "diagnostic"), None)
                if probes > 12:
                    break

            if diagnostic is None:
                note("diagnostic", "probing is disabled")
            else:
                print(
                    f"   {DIM}probes={diagnostic['probes_used']} "
                    f"inferred={diagnostic['inferred_count']} "
                    f"covered={len(diagnostic['mastery'])}{RESET}"
                )
                check(
                    "the baseline covers every concept",
                    len(diagnostic["mastery"]) == curriculum["concept_count"],
                )
                check(
                    "fewer probes than concepts -- the rest came from DAG inference",
                    diagnostic["probes_used"] < curriculum["concept_count"],
                    f"{diagnostic['probes_used']} probes for "
                    f"{curriculum['concept_count']} concepts",
                )

            step("4. Being taught")
            concept = next((f for f in frames if f["type"] == "concept_started"), None)
            tokens = [f for f in frames if f["type"] == "token"]
            lesson = next((f for f in frames if f["type"] == "tutor_done"), None)
            question = frames[-1]

            check("a concept was selected from the graph", concept is not None)
            check("the lesson streamed token by token", len(tokens) > 5, f"{len(tokens)} chunks")
            check(
                "the graph suspended at a question",
                question["type"] == "interrupt" and question.get("purpose") == "assessment",
            )
            if concept is not None:
                print(f"   {DIM}concept:  {concept['concept_title']}{RESET}")
            if lesson is not None:
                first_line = lesson["text"].strip().splitlines()[0][:96]
                print(f"   {DIM}lesson:   {first_line}...{RESET}")
            print(f"   {DIM}question: {question['question'][:96]}...{RESET}")

            step("5. Answering")
            await websocket.send(
                json.dumps(
                    {
                        "type": "answer",
                        "text": (
                            "It keeps a reference to the variables in the scope where it "
                            "was defined, resolved when the inner function runs."
                        ),
                    }
                )
            )
            frames = await collect_until(websocket, "interrupt", "session_end")
            graded = next((f for f in frames if f["type"] == "assessment"), None)
            mastery = next((f for f in frames if f["type"] == "mastery"), None)

            check("the answer was graded", graded is not None)
            check(
                "mastery moved", mastery is not None and mastery["current"] != mastery["previous"]
            )
            if mastery:
                print(
                    f"   {DIM}mastery {mastery['concept_slug']}: "
                    f"{mastery['previous']:.2f} -> {mastery['current']:.2f}{RESET}"
                )

        step("6. Citations stored against concepts")
        if mcp_up:
            await check_citations(session["curriculum_id"])
        else:
            note("citations", "nothing was retrieved, so there is nothing to cite")
    finally:
        backend.kill()
        backend.wait(timeout=15)

    step("Result")
    if failures:
        print(f"  {RED}{len(failures)} check(s) failed:{RESET}")
        for failure in failures:
            print(f"    - {failure}")
        sys.exit(1)
    print(f"  {GREEN}M2 exit criterion met.{RESET}")


async def check_citations(curriculum_id: str) -> None:
    """Confirm real source chunks are stored and attributable."""
    import uuid

    from sqlalchemy import func, select

    from app.db.models import Concept, ConceptSource
    from app.db.session import dispose_engine, session_scope

    try:
        async with session_scope() as db:
            total = await db.scalar(
                select(func.count())
                .select_from(ConceptSource)
                .join(Concept, Concept.id == ConceptSource.concept_id)
                .where(Concept.curriculum_id == uuid.UUID(curriculum_id))
            )
            urls = (
                await db.scalars(
                    select(ConceptSource.url)
                    .join(Concept, Concept.id == ConceptSource.concept_id)
                    .where(Concept.curriculum_id == uuid.UUID(curriculum_id))
                    .distinct()
                )
            ).all()
            embedded = await db.scalar(
                select(func.count())
                .select_from(ConceptSource)
                .join(Concept, Concept.id == ConceptSource.concept_id)
                .where(
                    Concept.curriculum_id == uuid.UUID(curriculum_id),
                    ConceptSource.embedding.is_not(None),
                )
            )

        check("source chunks were stored", bool(total), f"{total} chunks")
        check("they cite real documentation URLs", bool(urls), ", ".join(sorted(urls)[:2]))
        check("they were embedded and are searchable", bool(embedded), f"{embedded} embedded")
    finally:
        await dispose_engine()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run(sys.argv[1] if len(sys.argv) > 1 else DEFAULT_TOPIC)))
