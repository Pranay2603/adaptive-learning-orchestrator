"""Verify the M1 exit criterion: kill the backend mid-lesson, resume the session.

    uv run python -m scripts.verify_resume

What it does:

1. starts the backend as a child process
2. starts a session, is taught a concept, and stops at the question
3. **hard-kills the backend** -- TerminateProcess / SIGKILL, no shutdown hook,
   no chance to flush anything
4. starts a *new* backend process
5. reconnects knowing only the session id, and asserts it comes back to the
   same question with the same context
6. answers it and confirms the session carries on and mastery moves

Step 3 is the point. A graceful stop would prove nothing: anything held in
memory could have been written out on the way down. Killing the process means
the only thing that can possibly bridge the two halves is the checkpoint in
Postgres.

Exits non-zero if any assertion fails, so it can be wired into CI later.
"""

from __future__ import annotations

import asyncio
import contextlib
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
LEARNER = "resume-demo@example.com"
TOPIC = "Python functions"

GREEN, RED, DIM, BOLD, RESET = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    mark = f"{GREEN}PASS{RESET}" if condition else f"{RED}FAIL{RESET}"
    print(f"  [{mark}] {label}" + (f"  {DIM}{detail}{RESET}" if detail else ""))
    if not condition:
        failures.append(label)


def step(text: str) -> None:
    print(f"\n{BOLD}{text}{RESET}")


def start_backend() -> subprocess.Popen[bytes]:
    # Diagnostic probing is switched off for this run. It is not what is being
    # verified here, and its probes would put several extra interrupts between
    # the start of the session and the lesson this script kills the process in
    # the middle of. `scripts/verify_curriculum.py` covers the M2 path.
    environment = {**os.environ, "DIAGNOSTIC_ENABLED": "false"}
    process = subprocess.Popen(
        [sys.executable, "-m", "scripts.demo_server"],
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=environment,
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


def hard_kill(process: subprocess.Popen[bytes]) -> None:
    """No SIGTERM, no shutdown hook, no flush. Straight to the floor."""
    process.kill()
    process.wait(timeout=15)


async def collect_until(websocket: Any, *types: str, limit: int = 500) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for _ in range(limit):
        frame = json.loads(await asyncio.wait_for(websocket.recv(), timeout=90))
        frames.append(frame)
        if frame["type"] in types:
            return frames
    raise AssertionError(f"never saw {types}; got {[f['type'] for f in frames]}")


async def run() -> None:
    step("1. Starting the backend")
    backend = start_backend()
    print(f"   {DIM}pid {backend.pid}{RESET}")

    # A fresh thread every run, so the demonstration is repeatable.
    response = httpx.post(
        f"{BASE}/api/sessions",
        json={"learner_email": LEARNER, "topic": TOPIC, "resume": False},
        timeout=30,
    )
    response.raise_for_status()
    session = response.json()
    session_id = session["session_id"]
    thread_id = session["thread_id"]
    print(f"   {DIM}session {session_id}{RESET}")
    print(f"   {DIM}thread  {thread_id}{RESET}")

    step("2. Teaching, up to the question")
    ws_url = f"{WS_BASE}/api/sessions/{session_id}/ws"
    async with websockets.connect(ws_url, max_size=None) as websocket:
        hello = json.loads(await websocket.recv())
        check("fresh session, no checkpoint yet", hello["resumed"] is False)

        await websocket.send(json.dumps({"type": "start"}))
        frames = await collect_until(websocket, "interrupt")

        tokens = [f for f in frames if f["type"] == "token"]
        concept = next(f for f in frames if f["type"] == "concept_started")
        curriculum = next((f for f in frames if f["type"] == "curriculum"), None)
        question = frames[-1]

        check(
            "curriculum built or reused for the topic",
            curriculum is not None and curriculum["concept_count"] > 0,
            f"{curriculum['concept_count']} concepts" if curriculum else "no curriculum event",
        )
        check("lesson streamed token by token", len(tokens) > 5, f"{len(tokens)} chunks")
        check("taught the entry concept first", concept["concept_slug"] == "function-basics")
        check("graph suspended at a question", question["type"] == "interrupt")
        print(f"   {DIM}concept:  {concept['concept_title']}{RESET}")
        print(f"   {DIM}question: {question['question'][:96]}...{RESET}")

    step("3. Hard-killing the backend, mid-lesson")
    hard_kill(backend)
    check("backend process is dead", backend.poll() is not None, f"exit {backend.returncode}")
    with contextlib.suppress(Exception):
        httpx.get(f"{BASE}/health", timeout=2)
        failures.append("backend still answering after kill")

    step("4. Starting a brand new backend process")
    backend = start_backend()
    print(f"   {DIM}pid {backend.pid} (was a different process){RESET}")

    step("5. Reconnecting with nothing but the session id")
    try:
        async with websockets.connect(ws_url, max_size=None) as websocket:
            hello = json.loads(await websocket.recv())
            check("session recognised as resumed", hello["resumed"] is True)
            check(
                "resumed at the interrupt node",
                hello["resumed_at_node"] == "await_learner",
                f"node={hello['resumed_at_node']}",
            )
            check("same thread", hello["thread_id"] == thread_id)

            await websocket.send(json.dumps({"type": "start"}))
            replayed = json.loads(await websocket.recv())

            check("replayed a question", replayed["type"] == "interrupt")
            check(
                "it is the SAME question, not a new one",
                replayed["question"] == question["question"],
            )
            check("same assessment item id", replayed["item_id"] == question["item_id"])
            check("same concept", replayed["concept_id"] == question["concept_id"])

            step("6. Answering it -- the session carries on")
            await websocket.send(
                json.dumps(
                    {
                        "type": "answer",
                        "text": (
                            "The local name is discarded when the function returns; "
                            "the call evaluates to the returned value."
                        ),
                    }
                )
            )
            frames = await collect_until(websocket, "interrupt", "session_end")

            graded = next((f for f in frames if f["type"] == "assessment"), None)
            mastery = next((f for f in frames if f["type"] == "mastery"), None)

            check("the answer was graded", graded is not None)
            if graded:
                check("graded correct", graded["is_correct"] is True, f"score {graded['score']}")
            check("mastery moved", mastery is not None and mastery["current"] > mastery["previous"])
            if mastery:
                print(
                    f"   {DIM}mastery {mastery['concept_slug']}: "
                    f"{mastery['previous']:.2f} -> {mastery['current']:.2f}{RESET}"
                )
    finally:
        hard_kill(backend)

    step("Result")
    if failures:
        print(f"  {RED}{len(failures)} check(s) failed:{RESET}")
        for failure in failures:
            print(f"    - {failure}")
        sys.exit(1)
    print(f"  {GREEN}EXIT CRITERION MET{RESET}")
    print(
        f"  {DIM}The backend was killed mid-lesson and a different process "
        f"resumed the same session at the same node.{RESET}"
    )


if __name__ == "__main__":
    asyncio.run(run())
