"""Concrete providers.

Groq and OpenRouter both speak the OpenAI chat-completions wire format, so one
client class serves both and they differ only in base URL, API key and a couple
of capability flags (ADR-024). A third provider, ``stub``, returns scripted
responses and never touches the network -- it is what makes graph tests and
offline development possible without mocking internals.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, cast

import openai
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam

from app.core.exceptions import (
    ConfigurationError,
    ModelTimeoutError,
    ProviderUnavailableError,
    RateLimitedError,
)
from app.core.logging import get_logger
from app.llm.base import Completion, Messages, Usage, messages_to_wire

logger = get_logger(__name__)


def _wire(messages: Messages) -> list[ChatCompletionMessageParam]:
    """Our role/content pairs in the shape the OpenAI SDK's types want.

    A cast rather than a conversion: the dicts are already correct at runtime,
    but ``role`` is a plain ``str`` on our side and a ``Literal`` on theirs.
    """
    return cast("list[ChatCompletionMessageParam]", messages_to_wire(messages))


class OpenAICompatibleProvider:
    """Chat completions against any OpenAI-compatible endpoint."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        base_url: str,
        supports_json_mode: bool = True,
        default_headers: dict[str, str] | None = None,
    ) -> None:
        self.name = name
        self.base_url = base_url
        self.supports_json_mode = supports_json_mode
        self._api_key = api_key
        self._default_headers = default_headers or {}
        self._client: AsyncOpenAI | None = None

    # -- client -------------------------------------------------------------

    @property
    def configured(self) -> bool:
        return bool(self._api_key)

    def _get_client(self) -> AsyncOpenAI:
        if not self._api_key:
            raise ConfigurationError(
                f"{self.name.upper()}_API_KEY is not set but a route points at '{self.name}'",
                provider=self.name,
            )
        if self._client is None:
            self._client = AsyncOpenAI(
                api_key=self._api_key,
                base_url=self.base_url,
                default_headers=self._default_headers,
                # Retries are handled by our own repair/fallback loop, which
                # can also switch models. Letting the SDK retry underneath it
                # would multiply the two and blow past the request timeout.
                max_retries=0,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None

    # -- calls --------------------------------------------------------------

    async def complete(
        self,
        *,
        model: str,
        messages: Messages,
        temperature: float,
        max_tokens: int,
        timeout: float,
        json_mode: bool = False,
    ) -> Completion:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": _wire(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "timeout": timeout,
        }
        if json_mode and self.supports_json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        started = time.perf_counter()
        try:
            response = await client.chat.completions.create(**kwargs)
        except Exception as exc:
            raise _translate(exc, provider=self.name, model=model) from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        choice = response.choices[0] if response.choices else None
        text = (choice.message.content or "") if choice else ""
        reported = response.usage
        usage = Usage(
            prompt_tokens=getattr(reported, "prompt_tokens", None) if reported else None,
            completion_tokens=getattr(reported, "completion_tokens", None) if reported else None,
        )
        return Completion(
            text=text,
            model=model,
            provider=self.name,
            usage=usage,
            finish_reason=choice.finish_reason if choice else None,
            latency_ms=latency_ms,
        )

    async def stream(
        self,
        *,
        model: str,
        messages: Messages,
        temperature: float,
        max_tokens: int,
        timeout: float,
    ) -> AsyncIterator[str]:
        client = self._get_client()
        try:
            response = await client.chat.completions.create(
                model=model,
                messages=_wire(messages),
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
                stream=True,
            )
        except Exception as exc:
            raise _translate(exc, provider=self.name, model=model) from exc

        try:
            async for chunk in response:
                if not chunk.choices:
                    continue
                delta = chunk.choices[0].delta
                content = getattr(delta, "content", None)
                if content:
                    yield content
        except Exception as exc:
            # A stream can fail partway through, after tokens have already
            # reached the learner. The caller keeps what it received.
            raise _translate(exc, provider=self.name, model=model) from exc


def _translate(exc: Exception, *, provider: str, model: str) -> Exception:
    """Map an OpenAI SDK exception onto our hierarchy.

    Rate limiting is separated from generic unavailability because free
    OpenRouter models 429 routinely (ADR-008) and the caller reacts to that
    differently from a provider being down.
    """
    ctx = {"provider": provider, "model": model}

    if isinstance(exc, openai.RateLimitError):
        retry_after: float | None = None
        header = getattr(getattr(exc, "response", None), "headers", None)
        if header is not None:
            raw = header.get("retry-after")
            if raw:
                try:
                    retry_after = float(raw)
                except ValueError:
                    retry_after = None
        return RateLimitedError(
            f"{provider} rate-limited model {model}", retry_after=retry_after, **ctx
        )
    if isinstance(exc, openai.APITimeoutError):
        return ModelTimeoutError(f"{provider} timed out for model {model}", **ctx)
    if isinstance(exc, openai.AuthenticationError | openai.PermissionDeniedError):
        return ConfigurationError(f"{provider} rejected the API key", **ctx)
    if isinstance(exc, openai.NotFoundError):
        # Overwhelmingly a retired free-tier model id rather than a bad URL.
        return ProviderUnavailableError(
            f"{provider} does not know model {model!r}; free model ids rotate",
            **ctx,
        )
    if isinstance(exc, openai.APIConnectionError | openai.APIStatusError | openai.APIError):
        return ProviderUnavailableError(f"{provider} call failed: {exc}", **ctx)
    return ProviderUnavailableError(f"unexpected {provider} failure: {exc}", **ctx)


# ---------------------------------------------------------------------------
# Stub provider
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StubRequest:
    """What a stub handler is given when deciding what to return."""

    model: str
    messages: Messages
    json_mode: bool

    @property
    def last_user_message(self) -> str:
        for message in reversed(list(self.messages)):
            if message.role == "user":
                return message.content
        return ""

    @property
    def prompt(self) -> str:
        return "\n".join(m.content for m in self.messages)


StubHandler = Callable[[StubRequest], str]


class StubProvider:
    """A provider that returns scripted responses and never opens a socket.

    Selected by routing a node at ``stub:<model>``, so tests exercise the real
    router, the real repair loop and the real graph -- only the network is
    replaced. That is a materially stronger test than patching an agent's
    internals, because a wiring mistake still fails.

    Responses are resolved in order: a queued response for the model, then a
    registered handler for the model, then the default handler.
    """

    name = "stub"
    supports_json_mode = True
    configured = True

    def __init__(self) -> None:
        self._handlers: dict[str, StubHandler] = {}
        self._queued: dict[str, deque[str]] = defaultdict(deque)
        self._default: StubHandler | None = None
        #: Every request seen, for assertions about what an agent actually sent.
        self.calls: list[StubRequest] = []
        self.stream_chunk_size = 12

    # -- scripting ----------------------------------------------------------

    def register(self, model: str, handler: StubHandler) -> None:
        self._handlers[model] = handler

    def set_default(self, handler: StubHandler) -> None:
        self._default = handler

    def queue(self, model: str, *responses: str) -> None:
        """Queue responses consumed one per call.

        This is how the repair loop gets tested: queue an invalid response
        followed by a valid one and assert the second is what comes back.
        """
        self._queued[model].extend(responses)

    def reset(self) -> None:
        self._handlers.clear()
        self._queued.clear()
        self._default = None
        self.calls.clear()

    # -- provider interface -------------------------------------------------

    def _resolve(self, request: StubRequest) -> str:
        self.calls.append(request)
        queued = self._queued.get(request.model)
        if queued:
            return queued.popleft()
        handler = self._handlers.get(request.model) or self._default
        if handler is None:
            raise ConfigurationError(
                f"stub provider has no response for model {request.model!r}; "
                "queue one or register a handler",
                model=request.model,
            )
        return handler(request)

    async def complete(
        self,
        *,
        model: str,
        messages: Messages,
        temperature: float,
        max_tokens: int,
        timeout: float,
        json_mode: bool = False,
    ) -> Completion:
        text = self._resolve(StubRequest(model=model, messages=messages, json_mode=json_mode))
        return Completion(
            text=text,
            model=model,
            provider=self.name,
            usage=Usage(prompt_tokens=0, completion_tokens=0),
            finish_reason="stop",
            latency_ms=0,
        )

    async def stream(
        self,
        *,
        model: str,
        messages: Messages,
        temperature: float,
        max_tokens: int,
        timeout: float,
    ) -> AsyncIterator[str]:
        text = self._resolve(StubRequest(model=model, messages=messages, json_mode=False))
        # Chunked rather than yielded whole, so streaming consumers are
        # genuinely exercised.
        for start in range(0, len(text), self.stream_chunk_size):
            yield text[start : start + self.stream_chunk_size]

    async def aclose(self) -> None:
        return None
