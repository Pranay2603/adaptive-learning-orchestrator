"""Provider-independent types for the LLM layer.

Every agent talks to models through these. Nothing above this module imports a
provider SDK, which is what makes per-node routing a configuration change
rather than a code change (ADR-008).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from app.core.config import LlmNode
from app.core.exceptions import RouteNotConfiguredError

Role = Literal["system", "user", "assistant"]


@dataclass(frozen=True, slots=True)
class ChatMessage:
    role: Role
    content: str

    def as_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


Messages = Sequence[ChatMessage]


@dataclass(frozen=True, slots=True)
class RouteSpec:
    """A parsed ``LLM_ROUTE_*`` value."""

    node: LlmNode
    provider: str
    model: str

    @classmethod
    def parse(cls, node: LlmNode, spec: str) -> RouteSpec:
        provider, sep, model = spec.partition(":")
        if not sep or not provider.strip() or not model.strip():
            raise RouteNotConfiguredError(
                f"LLM_ROUTE_{node.upper()} must be 'provider:model-id'",
                node=node,
                spec=spec,
            )
        # partition() on the FIRST colon only: free OpenRouter ids carry their
        # own ':free' suffix, e.g. meta-llama/llama-3.3-70b-instruct:free.
        return cls(node=node, provider=provider.strip(), model=model.strip())

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


@dataclass(frozen=True, slots=True)
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None

    @property
    def total_tokens(self) -> int | None:
        if self.prompt_tokens is None or self.completion_tokens is None:
            return None
        return self.prompt_tokens + self.completion_tokens


@dataclass(slots=True)
class Completion:
    """One non-streamed model response."""

    text: str
    model: str
    provider: str
    usage: Usage = field(default_factory=Usage)
    finish_reason: str | None = None
    latency_ms: int = 0

    @property
    def truncated(self) -> bool:
        """Whether the model stopped because it ran out of tokens.

        Worth checking before parsing: a truncated response is the most common
        cause of "invalid JSON" and needs a bigger budget, not a repair prompt.
        """
        return self.finish_reason == "length"


@runtime_checkable
class ChatProvider(Protocol):
    """What every provider must implement.

    Deliberately narrow. Tool calling, embeddings and vision are not here
    because nothing in this system needs them through this seam; the MCP tools
    are called by our own code, not by the model.
    """

    name: str

    async def complete(
        self,
        *,
        model: str,
        messages: Messages,
        temperature: float,
        max_tokens: int,
        timeout: float,
        json_mode: bool = False,
    ) -> Completion: ...

    def stream(
        self,
        *,
        model: str,
        messages: Messages,
        temperature: float,
        max_tokens: int,
        timeout: float,
    ) -> AsyncIterator[str]: ...


def system(content: str) -> ChatMessage:
    return ChatMessage(role="system", content=content)


def user(content: str) -> ChatMessage:
    return ChatMessage(role="user", content=content)


def assistant(content: str) -> ChatMessage:
    return ChatMessage(role="assistant", content=content)


def messages_to_wire(messages: Messages) -> list[dict[str, Any]]:
    return [m.as_dict() for m in messages]
