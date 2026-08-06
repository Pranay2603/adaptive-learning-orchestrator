"""Server entry point for the resume demonstration.

Identical to ``python -m app`` except for one thing: if no provider API key is
configured it routes every node at the ``stub`` provider and installs a
scripted responder, so the demonstration runs offline.

That substitution is deliberately narrow. The checkpointer, Postgres, the
graph, ``interrupt()``, the WebSocket and the application tables are all the
real thing -- only the network call to a model is replaced. Nothing about what
the demonstration proves depends on where the lesson text came from.

With ``GROQ_API_KEY`` set in ``.env`` this runs the real models instead, and
the flow is byte-for-byte the same.

    uv run python -m scripts.demo_server
"""

from __future__ import annotations

import json
import os

from app.core.runtime import configure_event_loop_policy

configure_event_loop_policy()

STUB_NODES = (
    "ARCHITECT",
    "DIAGNOSTICIAN",
    "PLANNER",
    "TUTOR",
    "ASSESSOR",
    "MISCONCEPTION",
    "SUMMARIZER",
    "FALLBACK",
)

LESSON = (
    "A function in Python is defined with `def`, and calling it binds the "
    "arguments you pass to the parameter names in its signature. Those names "
    "live only for the duration of the call: when the function returns, its "
    "local namespace is discarded.\n\n"
    "For example:\n\n"
    "    def greet(name, greeting='Hello'):\n"
    "        message = f'{greeting}, {name}!'\n"
    "        return message\n\n"
    "Calling `greet('Ada')` binds `name` to 'Ada' and leaves `greeting` at its "
    "default. The call expression evaluates to whatever `return` handed back -- "
    "here, the string 'Hello, Ada!'. The local name `message` is gone the "
    "instant the function returns; only the returned value survives."
)


#: The offline demo needs a curriculum too, now that there is no hardcoded one.
#: A real six-concept DAG, so the Architect node, the validator and the Planner
#: all do their actual work -- only the model call is replaced.
CURRICULUM = {
    "topic": "Python functions",
    "rationale": "Calling before scope, scope before closures.",
    "concepts": [
        {
            "slug": "function-basics",
            "title": "Defining and Calling Functions",
            "summary": "How def binds arguments to parameters and returns a value.",
            "objectives": [
                "Define a function with positional and keyword parameters",
                "Predict the value a call expression evaluates to",
            ],
            "difficulty": 1,
            "prerequisite_slugs": [],
            "source_citations": [
                {"url": "https://docs.python.org/3/tutorial/index.html", "title": "Tutorial"}
            ],
        },
        {
            "slug": "default-arguments",
            "title": "Default Argument Evaluation",
            "summary": "When a default value is evaluated, and why mutable defaults surprise.",
            "objectives": ["Explain when a default argument is evaluated"],
            "difficulty": 2,
            "prerequisite_slugs": ["function-basics"],
            "source_citations": [],
        },
        {
            "slug": "variable-scope",
            "title": "Variable Scope and the LEGB Rule",
            "summary": "How Python resolves a name through Local, Enclosing, Global, Builtin.",
            "objectives": ["Resolve a name using the LEGB rule"],
            "difficulty": 2,
            "prerequisite_slugs": ["function-basics"],
            "source_citations": [],
        },
        {
            "slug": "closures",
            "title": "Closures and Captured Variables",
            "summary": "How a nested function keeps access to its enclosing scope.",
            "objectives": ["Explain what a closure captures, and when"],
            "difficulty": 3,
            "prerequisite_slugs": ["variable-scope"],
            "source_citations": [],
        },
        {
            "slug": "decorators",
            "title": "Decorators",
            "summary": "How a decorator wraps a function using a closure.",
            "objectives": ["Write a decorator that preserves the signature"],
            "difficulty": 4,
            "prerequisite_slugs": ["closures"],
            "source_citations": [],
        },
        {
            "slug": "generators",
            "title": "Generators and Lazy Evaluation",
            "summary": "How yield suspends a function and resumes it later.",
            "objectives": ["Explain what yield does to a call"],
            "difficulty": 3,
            "prerequisite_slugs": ["function-basics"],
            "source_citations": [],
        },
    ],
}


def _install_stub() -> None:
    from app.llm.providers import StubRequest
    from app.llm.router import LlmRouter, set_router

    router = LlmRouter()

    def respond(request: StubRequest) -> str:
        prompt = request.prompt
        if "curriculum architect" in prompt:
            return json.dumps(CURRICULUM)
        if "diagnostic questions" in prompt:
            return json.dumps(
                {
                    "question": "What does calling a function do to its parameter names?",
                    "reference_answer": "Binds the arguments to them for the duration of the call.",
                }
            )
        if "already knows a concept" in prompt:
            return json.dumps(
                {"score": 0.0, "confidence": 0.9, "rationale": "No prior exposure demonstrated."}
            )
        if "assessment questions" in prompt:
            return json.dumps(
                {
                    "prompt": (
                        "In `def greet(name, greeting='Hello')`, what happens to the "
                        "local variable `message` after the function returns, and what "
                        "does the call expression evaluate to?"
                    ),
                    "kind": "conceptual",
                    "difficulty": 2,
                    "criteria": [
                        {
                            "name": "locals discarded",
                            "description": "says the local name goes away on return",
                            "weight": 0.5,
                        },
                        {
                            "name": "return value",
                            "description": "says the call evaluates to the returned value",
                            "weight": 0.5,
                        },
                    ],
                    "reference_answer": (
                        "`message` is discarded with the function's local namespace; "
                        "the call evaluates to the returned string."
                    ),
                }
            )
        if "grade a learner" in prompt:
            answer = request.last_user_message.lower()
            good = "discard" in answer or "gone" in answer or "return" in answer
            return json.dumps(
                {
                    "score": 1.0 if good else 0.2,
                    "is_correct": bool(good),
                    "feedback": (
                        "Right -- the local namespace is discarded on return, and the "
                        "call evaluates to the returned value."
                        if good
                        else "Not quite. Think about what happens to local names when "
                        "a function returns."
                    ),
                    "misconception": None
                    if good
                    else {
                        "label": "locals persist after return",
                        "description": (
                            "Believes a function's local variables remain accessible "
                            "once the call has finished."
                        ),
                        "evidence": request.last_user_message[:200],
                    },
                }
            )
        return LESSON

    router.stub.set_default(respond)
    set_router(router)


def main() -> None:
    from app.__main__ import serve
    from app.core.config import get_settings

    if not (os.environ.get("GROQ_API_KEY") or os.environ.get("OPENROUTER_API_KEY")):
        for node in STUB_NODES:
            os.environ[f"LLM_ROUTE_{node}"] = f"stub:{node.lower()}"
        get_settings.cache_clear()
        _install_stub()

    serve("127.0.0.1", get_settings().api_port)


if __name__ == "__main__":
    main()
