"""Schema-constrained generation: call, validate, repair, fall back.

This is the module that makes ADR-008 survivable. The Architect runs on a
free-tier model that produces malformed JSON often enough to matter, so
correctness comes from validating in code and re-asking with the *specific*
error, not from trusting the model or from a bare retry (ADR-009).

The escalation order is deliberate::

    primary route ── invalid ──► repair prompt (x LLM_MAX_REPAIR_RETRIES)
                                        │
                                    still invalid
                                        ▼
    fallback route ── invalid ──► repair prompt (x LLM_MAX_REPAIR_RETRIES)
                                        │
                                    still invalid
                                        ▼
                              StructuredOutputError

A repair prompt keeps the model's own failed answer in the conversation and
names what was wrong with it. A blind retry at the same temperature usually
reproduces the same malformed output; being told "field 'difficulty' must be
<= 5, you sent 7" usually does not.

Provider-level failures -- a 429, a timeout, a retired model id -- skip the
repair loop entirely and go straight to the fallback route. There is nothing to
repair when no answer arrived.

:class:`StructuredResult` carries the attempt and repair counts back to the
caller because they are worth persisting: ``curricula.generation_metadata``
stores them, and the M2 resume number is computed from them.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.config import LlmNode, get_settings
from app.core.exceptions import LLMError, StructuredOutputError
from app.core.logging import get_logger
from app.llm import tracing
from app.llm.base import ChatMessage, Messages, RouteSpec, assistant, system, user
from app.llm.router import LlmRouter, get_router

logger = get_logger(__name__)

_SCHEMA_INSTRUCTION = """\
You must reply with a single JSON object and nothing else.

Do not wrap it in markdown code fences. Do not add commentary before or after \
it. Do not explain your reasoning. The entire reply must parse as JSON.

It must conform to this JSON Schema:

{schema}"""

_REPAIR_INSTRUCTION = """\
Your previous reply was not valid for the required schema.

{errors}

Reply again with the corrected JSON object only. Keep everything that was \
already correct; change only what the errors above identify. Output nothing \
except the JSON object."""


@dataclass(slots=True)
class StructuredResult[TModel: BaseModel]:
    """A validated model output plus how much work it took to get it."""

    value: TModel
    route: RouteSpec
    #: Total model calls made, across every route tried.
    attempts: int = 1
    #: Calls that followed a validation failure. ``0`` means first-time valid.
    repairs: int = 0
    used_fallback: bool = False
    #: Validation errors seen along the way, oldest first.
    errors: list[str] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return self.repairs == 0 and not self.used_fallback

    def as_metadata(self) -> dict[str, Any]:
        """Shape suitable for storing on a row or attaching to a trace."""
        return {
            "route": str(self.route),
            "attempts": self.attempts,
            "repairs": self.repairs,
            "used_fallback": self.used_fallback,
            "clean": self.clean,
        }


def extract_json_object(text: str) -> str:
    """Pull the outermost JSON object out of a model reply.

    Models decorate JSON in predictable ways -- markdown fences, a preamble
    sentence, a trailing "Let me know if..." -- and none of that is worth
    burning a repair attempt on. Anything more confused than this is a genuine
    failure and should reach the validator.
    """
    cleaned = text.strip()

    if cleaned.startswith("```"):
        # ```json\n{...}\n```  or  ```\n{...}\n```
        fence_end = cleaned.find("\n")
        if fence_end != -1:
            cleaned = cleaned[fence_end + 1 :]
        if cleaned.rstrip().endswith("```"):
            cleaned = cleaned.rstrip()[: -len("```")]
        cleaned = cleaned.strip()

    start = cleaned.find("{")
    if start == -1:
        return cleaned

    # Bracket matching rather than a regex, because nested objects and braces
    # inside string literals both break the naive version.
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(cleaned)):
        char = cleaned[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return cleaned[start : index + 1]
    # Unbalanced -- almost always a response truncated at max_tokens. Hand it
    # to the validator so the error message says so.
    return cleaned[start:]


def _format_errors(exc: Exception) -> str:
    """Render a validation failure as instructions a model can act on."""
    if isinstance(exc, ValidationError):
        lines = []
        for err in exc.errors():
            location = ".".join(str(part) for part in err["loc"]) or "(root)"
            lines.append(f"- field '{location}': {err['msg']}")
            if "input" in err:
                shown = repr(err["input"])
                if len(shown) > 120:
                    shown = shown[:117] + "..."
                lines[-1] += f" (you sent {shown})"
        return "\n".join(lines)
    if isinstance(exc, json.JSONDecodeError):
        return f"- the reply was not valid JSON: {exc.msg} at line {exc.lineno} column {exc.colno}"
    return f"- {exc}"


async def generate_structured[TModel: BaseModel](
    node: LlmNode,
    schema: type[TModel],
    messages: Messages,
    *,
    router: LlmRouter | None = None,
    max_repair_retries: int | None = None,
    use_fallback: bool = True,
    temperature: float | None = None,
    max_tokens: int | None = None,
    trace_name: str | None = None,
) -> StructuredResult[TModel]:
    """Call ``node``'s model and return a validated ``schema`` instance.

    Raises :class:`StructuredOutputError` only once every route and every
    repair attempt has been spent.
    """
    router = router or get_router()
    settings = get_settings()
    retries = settings.llm_max_repair_retries if max_repair_retries is None else max_repair_retries

    primary = router.route(node)
    routes = [primary]
    if use_fallback:
        fallback = router.fallback
        # Retrying an identical route after a validation failure adds latency
        # and cost for no new information.
        if (fallback.provider, fallback.model) != (primary.provider, primary.model):
            routes.append(fallback)

    schema_json = json.dumps(schema.model_json_schema(), indent=2)
    base: list[ChatMessage] = [
        *messages,
        system(_SCHEMA_INSTRUCTION.format(schema=schema_json)),
    ]

    attempts = 0
    repairs = 0
    errors: list[str] = []
    last_raw: str | None = None
    last_exc: Exception | None = None

    for route_index, route in enumerate(routes):
        is_fallback = route_index > 0
        if is_fallback:
            logger.warning(
                "promoting to fallback route",
                node=node,
                primary=str(primary),
                fallback=str(route),
                repairs_spent=repairs,
            )
            tracing.record_event(
                "fallback_promoted",
                node=node,
                primary=str(primary),
                fallback=str(route),
                repairs_spent=repairs,
            )

        conversation: list[ChatMessage] = list(base)

        for attempt in range(retries + 1):
            attempts += 1
            try:
                completion = await router.complete(
                    node,
                    conversation,
                    spec=route,
                    json_mode=True,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    trace_name=trace_name or f"{node}:structured",
                )
            except LLMError as exc:
                # Nothing came back, so there is nothing to repair. Abandon
                # this route and let the loop try the next one.
                last_exc = exc
                errors.append(f"{type(exc).__name__}: {exc}")
                logger.warning(
                    "structured call failed at provider",
                    node=node,
                    route=str(route),
                    attempt=attempt + 1,
                    error=str(exc),
                )
                break

            last_raw = completion.text
            candidate = extract_json_object(completion.text)

            try:
                value = schema.model_validate_json(candidate)
            except (ValidationError, ValueError) as exc:
                rendered = _format_errors(exc)
                errors.append(rendered)
                last_exc = exc

                if attempt == retries:
                    logger.warning(
                        "repair retries exhausted for route",
                        node=node,
                        route=str(route),
                        attempts_on_route=attempt + 1,
                    )
                    break

                repairs += 1
                logger.info(
                    "structured output invalid; repairing",
                    node=node,
                    route=str(route),
                    attempt=attempt + 1,
                    schema=schema.__name__,
                )
                tracing.record_event(
                    "repair_attempt",
                    node=node,
                    route=str(route),
                    schema=schema.__name__,
                    attempt=attempt + 1,
                    errors=rendered,
                )
                conversation = [
                    *base,
                    assistant(completion.text),
                    user(_REPAIR_INSTRUCTION.format(errors=rendered)),
                ]
                continue

            if repairs or is_fallback:
                logger.info(
                    "structured output recovered",
                    node=node,
                    route=str(route),
                    repairs=repairs,
                    used_fallback=is_fallback,
                )
            return StructuredResult(
                value=value,
                route=route,
                attempts=attempts,
                repairs=repairs,
                used_fallback=is_fallback,
                errors=errors,
            )

    tracing.record_event(
        "structured_output_failed",
        node=node,
        schema=schema.__name__,
        attempts=attempts,
    )
    raise StructuredOutputError(
        f"{node} could not produce valid {schema.__name__} after {attempts} attempt(s)",
        schema=schema.__name__,
        attempts=attempts,
        last_error=errors[-1] if errors else (str(last_exc) if last_exc else None),
        raw_output=last_raw,
        node=node,
    )
