"""Exception hierarchy.

Every failure this system raises deliberately descends from :class:`AloError`.
Bare ``Exception`` is never raised (see CLAUDE.md).

Two attributes carry across the whole tree:

``code``
    A stable, machine-readable slug. It goes into log lines, WebSocket error
    envelopes and REST error bodies, so clients branch on it instead of parsing
    prose. Never change one without treating it as an API change.

``degradable``
    Whether the graph may absorb this failure and continue in a reduced mode
    rather than aborting the session. This encodes ADR-011 ("degrade, never
    crash") as data rather than as a pile of ``except`` clauses scattered
    through the nodes: the recovery path inspects the flag instead of
    enumerating types it happens to know about.
"""

from __future__ import annotations

from typing import Any


class AloError(Exception):
    """Base class for every error raised by this application."""

    code: str = "internal_error"
    http_status: int = 500
    degradable: bool = False

    def __init__(self, message: str, /, **context: Any) -> None:
        super().__init__(message)
        self.message = message
        # Arbitrary structured context, emitted with the log record. Keep it
        # JSON-serialisable -- it ends up in Langfuse and in log aggregation.
        self.context = context

    def __str__(self) -> str:
        if not self.context:
            return self.message
        rendered = " ".join(f"{k}={v!r}" for k, v in sorted(self.context.items()))
        return f"{self.message} ({rendered})"

    def to_dict(self) -> dict[str, Any]:
        """Serialise for an API or WebSocket error payload."""
        return {"code": self.code, "message": self.message, "context": self.context}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class ConfigurationError(AloError):
    """Invalid or missing configuration. Always fatal -- fail fast at startup."""

    code = "configuration_error"


class RouteNotConfiguredError(ConfigurationError):
    """An LLM_ROUTE_* variable is missing or malformed."""

    code = "route_not_configured"


# ---------------------------------------------------------------------------
# LLM layer
# ---------------------------------------------------------------------------


class LLMError(AloError):
    """Base for anything that goes wrong talking to a model provider."""

    code = "llm_error"
    degradable = True


class ProviderUnavailableError(LLMError):
    """Transport failure, 5xx, or a provider that is simply down."""

    code = "provider_unavailable"


class RateLimitedError(LLMError):
    """HTTP 429.

    Expected rather than exceptional on the free OpenRouter tier (ADR-008),
    which is why the fallback route exists.
    """

    code = "rate_limited"

    def __init__(self, message: str, /, retry_after: float | None = None, **context: Any) -> None:
        super().__init__(message, retry_after=retry_after, **context)
        self.retry_after = retry_after


class ModelTimeoutError(LLMError):
    """The provider did not respond inside LLM_REQUEST_TIMEOUT_SECONDS."""

    code = "model_timeout"


class EmbeddingError(LLMError):
    """An embedding could not be produced.

    Degradable: a chunk stored without a vector is invisible to retrieval but
    still a valid citation, and the Tutor falls back to teaching from the
    concept's own summary. Losing retrieval is not losing the session.
    """

    code = "embedding_failed"


class StructuredOutputError(LLMError):
    """The model could not be coaxed into the required schema.

    Raised only once the repair retries *and* the fallback route are exhausted;
    a single validation failure is an internal event, not this exception.
    """

    code = "structured_output_failed"

    def __init__(
        self,
        message: str,
        /,
        *,
        schema: str,
        attempts: int,
        last_error: str | None = None,
        raw_output: str | None = None,
        **context: Any,
    ) -> None:
        super().__init__(
            message,
            schema=schema,
            attempts=attempts,
            last_error=last_error,
            **context,
        )
        self.schema = schema
        self.attempts = attempts
        self.last_error = last_error
        # Deliberately kept off ``context`` -- raw model output can be long and
        # does not belong in every log line. Available for debugging.
        self.raw_output = raw_output


# ---------------------------------------------------------------------------
# Graph / orchestration
# ---------------------------------------------------------------------------


class GraphError(AloError):
    """Base for state-machine failures."""

    code = "graph_error"


class NodeExecutionError(GraphError):
    """A node raised. Carries the node name so ``recover`` can route on it."""

    code = "node_execution_failed"
    degradable = True

    def __init__(self, message: str, /, *, node: str, **context: Any) -> None:
        super().__init__(message, node=node, **context)
        self.node = node


class StateValidationError(GraphError):
    """A checkpoint could not be read back into the current state schema.

    Per the failure table in ARCHITECTURE.md section 7 this refuses the resume
    and starts a fresh thread, preserving the old one for debugging. It is not
    degradable: silently continuing on corrupt state is worse than restarting.
    """

    code = "state_invalid"


class TurnBudgetExceededError(GraphError):
    """SESSION_TURN_BUDGET hit. A clean stop, not a crash."""

    code = "turn_budget_exceeded"
    degradable = True


class SessionNotFoundError(GraphError):
    """No thread exists for the requested session."""

    code = "session_not_found"
    http_status = 404


# ---------------------------------------------------------------------------
# Curriculum  (the validator lands in Stage 2; the types are declared here so
# the hierarchy is settled in one place)
# ---------------------------------------------------------------------------


class CurriculumError(AloError):
    code = "curriculum_error"


class DagValidationError(CurriculumError):
    """The generated concept graph failed a structural invariant.

    ``violations`` is the list fed verbatim into the repair prompt -- a generic
    "invalid graph" message does not give the model enough to fix anything.
    """

    code = "dag_invalid"
    degradable = True

    def __init__(self, message: str, /, *, violations: list[str], **context: Any) -> None:
        super().__init__(message, violations=violations, **context)
        self.violations = violations


class CurriculumGenerationError(CurriculumError):
    """The Architect could not produce a curriculum at all.

    Reached only when the model failed to emit parseable output across every
    repair attempt and both routes -- there is no partial graph left to salvage
    with the flat fallback. Degradable, because the graph turns it into a
    session that ends with an explanation rather than a stack trace.
    """

    code = "curriculum_generation_failed"
    degradable = True


class CurriculumNotFoundError(CurriculumError):
    code = "curriculum_not_found"
    http_status = 404


# ---------------------------------------------------------------------------
# Assessment
# ---------------------------------------------------------------------------


class AssessmentError(AloError):
    code = "assessment_error"


class CouldNotEvaluateError(AssessmentError):
    """Grading was impossible -- rubric call failed, or (from M4) the sandbox
    timed out or crashed.

    ADR-011 is explicit that this grades as "could not evaluate" and must never
    fail the session, hence ``degradable``.
    """

    code = "could_not_evaluate"
    degradable = True


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------


class PersistenceError(AloError):
    code = "persistence_error"


class LearnerNotFoundError(PersistenceError):
    code = "learner_not_found"
    http_status = 404


class EnrollmentNotFoundError(PersistenceError):
    code = "enrollment_not_found"
    http_status = 404


# ---------------------------------------------------------------------------
# MCP  (Stage 2; declared now so the tree does not get rearranged later)
# ---------------------------------------------------------------------------


class McpError(AloError):
    code = "mcp_error"
    degradable = True


class McpUnavailableError(McpError):
    """The curriculum-content server is unreachable.

    Degrades to ungrounded generation with ``curriculum_status='degraded'``.
    """

    code = "mcp_unavailable"


class McpToolError(McpError):
    """A tool ran and reported failure, as opposed to the server being down.

    Distinct from :class:`McpUnavailableError` because the responses differ: an
    unreachable server means degrade the whole curriculum to ungrounded, while
    one failing tool means skip that source and carry on.
    """

    code = "mcp_tool_failed"


class DomainNotAllowedError(McpError):
    """A fetch was attempted against a domain outside MCP_ALLOWED_DOMAINS.

    Not degradable in the "carry on regardless" sense: the individual fetch is
    refused. Skipping the source and continuing is the caller's decision.
    """

    code = "domain_not_allowed"
    http_status = 403
    degradable = False
