"""Per-node model routing.

The single place that turns "which node is asking" into "which model answers".
Every model call in the system goes through here, which is what makes ADR-008's
promise real: promoting only the Architect to a stronger model is a change to
``LLM_ROUTE_ARCHITECT`` and nothing else.

Tracing lives here too, rather than in each provider, so that adding a provider
later cannot accidentally ship untraced calls.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from app.core.config import LlmNode, Settings, get_settings
from app.core.exceptions import RouteNotConfiguredError
from app.core.logging import get_logger
from app.llm import tracing
from app.llm.base import ChatProvider, Completion, Messages, RouteSpec
from app.llm.providers import OpenAICompatibleProvider, StubProvider

logger = get_logger(__name__)


class LlmRouter:
    def __init__(
        self,
        settings: Settings | None = None,
        providers: dict[str, ChatProvider] | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._providers: dict[str, ChatProvider] = providers or _default_providers(self.settings)

    # -- routing ------------------------------------------------------------

    def route(self, node: LlmNode) -> RouteSpec:
        return RouteSpec.parse(node, self.settings.route_for(node))

    @property
    def fallback(self) -> RouteSpec:
        return self.route("fallback")

    def provider_for(self, spec: RouteSpec) -> ChatProvider:
        provider = self._providers.get(spec.provider)
        if provider is None:
            raise RouteNotConfiguredError(
                f"no provider registered under {spec.provider!r}",
                node=spec.node,
                known=sorted(self._providers),
            )
        return provider

    def register_provider(self, name: str, provider: ChatProvider) -> None:
        self._providers[name] = provider

    @property
    def stub(self) -> StubProvider:
        """The stub provider, for scripting in tests."""
        provider = self._providers.get("stub")
        if not isinstance(provider, StubProvider):
            raise RouteNotConfiguredError("stub provider is not registered")
        return provider

    # -- calls --------------------------------------------------------------

    async def complete(
        self,
        node: LlmNode,
        messages: Messages,
        *,
        spec: RouteSpec | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        trace_name: str | None = None,
    ) -> Completion:
        """One non-streamed call, traced.

        ``spec`` overrides the configured route; the structured-output helper
        uses it to retry the same request against the fallback model.
        """
        spec = spec or self.route(node)
        provider = self.provider_for(spec)
        settings = self.settings

        handle = tracing.start_generation(
            trace_name or f"{node}:{spec.provider}",
            model=spec.model,
            provider=spec.provider,
            input=[m.as_dict() for m in messages],
            metadata={"node": node, "json_mode": json_mode},
        )
        try:
            completion = await provider.complete(
                model=spec.model,
                messages=messages,
                temperature=(settings.llm_temperature if temperature is None else temperature),
                max_tokens=max_tokens or settings.llm_max_tokens,
                timeout=settings.llm_request_timeout_seconds,
                json_mode=json_mode,
            )
        except Exception as exc:
            handle.fail(str(exc), metadata={"node": node})
            logger.warning(
                "llm call failed",
                node=node,
                provider=spec.provider,
                model=spec.model,
                error=str(exc),
            )
            raise

        handle.end(
            output=completion.text,
            prompt_tokens=completion.usage.prompt_tokens,
            completion_tokens=completion.usage.completion_tokens,
            metadata={"finish_reason": completion.finish_reason},
        )
        if completion.truncated:
            # Not an error, but it is the usual cause of unparseable JSON a
            # moment later, so make it visible before the repair loop reacts.
            logger.warning(
                "llm response truncated at max_tokens",
                node=node,
                model=spec.model,
                max_tokens=max_tokens or settings.llm_max_tokens,
            )
            tracing.record_event("response_truncated", node=node, model=spec.model)
        return completion

    async def stream(
        self,
        node: LlmNode,
        messages: Messages,
        *,
        spec: RouteSpec | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        trace_name: str | None = None,
    ) -> AsyncIterator[str]:
        """Stream tokens, traced.

        The full text is assembled as it goes purely so the trace records what
        the learner actually saw.
        """
        spec = spec or self.route(node)
        provider = self.provider_for(spec)
        settings = self.settings

        handle = tracing.start_generation(
            trace_name or f"{node}:{spec.provider}:stream",
            model=spec.model,
            provider=spec.provider,
            input=[m.as_dict() for m in messages],
            metadata={"node": node, "streamed": True},
        )
        chunks: list[str] = []
        try:
            async for chunk in provider.stream(
                model=spec.model,
                messages=messages,
                temperature=(settings.llm_temperature if temperature is None else temperature),
                max_tokens=max_tokens or settings.llm_max_tokens,
                timeout=settings.llm_request_timeout_seconds,
            ):
                chunks.append(chunk)
                yield chunk
        except Exception as exc:
            handle.fail(str(exc), metadata={"node": node, "partial_chars": len("".join(chunks))})
            raise
        handle.end(output="".join(chunks), metadata={"chunks": len(chunks)})

    async def aclose(self) -> None:
        for provider in self._providers.values():
            close = getattr(provider, "aclose", None)
            if close is not None:
                await close()


def _default_providers(settings: Settings) -> dict[str, ChatProvider]:
    return {
        "groq": OpenAICompatibleProvider(
            name="groq",
            api_key=settings.groq_api_key,
            base_url=settings.groq_base_url,
            supports_json_mode=True,
        ),
        "openrouter": OpenAICompatibleProvider(
            name="openrouter",
            api_key=settings.openrouter_api_key,
            base_url=settings.openrouter_base_url,
            # Free models vary in whether they honour response_format. The
            # structured-output helper does not rely on it -- the schema is in
            # the prompt and the result is validated in code either way.
            supports_json_mode=True,
            default_headers={
                # OpenRouter attributes usage with these; harmless elsewhere.
                "HTTP-Referer": settings.frontend_origin,
                "X-Title": "adaptive-learning-orchestrator",
            },
        ),
        "stub": StubProvider(),
    }


_router: LlmRouter | None = None


def get_router() -> LlmRouter:
    global _router
    if _router is None:
        _router = LlmRouter()
    return _router


def set_router(router: LlmRouter | None) -> None:
    """Install a router explicitly. Used by tests and by the demo script."""
    global _router
    _router = router


def reset_router() -> None:
    set_router(None)
