"""Embeddings for ``concept_sources`` retrieval.

pgvector has two real jobs in this system (ARCHITECTURE.md section 5): Tutor
retrieval over source chunks, which lands here in Stage 2, and misconception
deduplication, which lands in Stage 3. Both need vectors from somewhere.

**Neither model provider offers one.** Groq has no embeddings endpoint, and the
free OpenRouter tier does not either -- so the routing layer of ADR-008 has
nothing to route. Rather than bolt a heavyweight local model onto a project that
otherwise runs on two API keys, embeddings get their own small provider seam
with two implementations:

``hashing`` (default)
    A deterministic hashed bag-of-tokens projection. No network, no API key, no
    model download. It is *lexical*, not semantic -- it will match "closure"
    to "closures" but not to "captured variable" -- and it is chosen as the
    default because it makes the whole system runnable offline, which the M1
    resume demonstration and the M5b frontend both depend on. It is honest
    about what it is; see ADR-029.

``openai``
    Any OpenAI-compatible ``/embeddings`` endpoint, configured by
    ``EMBEDDING_BASE_URL`` / ``EMBEDDING_API_KEY`` / ``EMBEDDING_MODEL``. That
    covers OpenAI itself, and equally a local Ollama or LM Studio, so upgrading
    to real semantic retrieval is a configuration change rather than a code
    change -- the same promise ADR-008 makes for chat models.

Both produce ``EMBEDDING_DIM`` floats, L2-normalised, because the HNSW index on
``concept_sources.embedding`` is built for cosine distance.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from typing import Protocol, runtime_checkable

from openai import AsyncOpenAI

from app.core.config import Settings, get_settings
from app.core.exceptions import ConfigurationError, EmbeddingError
from app.core.logging import get_logger

logger = get_logger(__name__)

_TOKEN = re.compile(r"[a-z0-9_]+")


@runtime_checkable
class Embedder(Protocol):
    name: str
    dim: int

    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    async def aclose(self) -> None: ...


def normalize_vector(values: list[float]) -> list[float]:
    """Scale to unit length so cosine distance is a dot product."""
    norm = math.sqrt(sum(v * v for v in values))
    if norm == 0.0:
        # An all-zero vector has no direction; cosine distance against it is
        # undefined and pgvector would return NaN. Park it on one axis instead.
        return [1.0] + [0.0] * (len(values) - 1)
    return [v / norm for v in values]


# ---------------------------------------------------------------------------
# Offline, deterministic
# ---------------------------------------------------------------------------


class HashingEmbedder:
    """Hashed bag-of-tokens, projected into ``dim`` dimensions.

    Each token is hashed to a bucket and a sign, and contributes its
    sublinear term frequency to that bucket -- the "hashing trick", which is a
    real technique rather than a placeholder, and behaves like a sparse TF
    vector under cosine similarity. It retrieves on lexical overlap, which for
    documentation chunks that share the concept's own vocabulary is a good deal
    better than nothing and entirely reproducible.

    What it cannot do is match paraphrases. That is the whole reason the
    ``openai`` provider exists alongside it.
    """

    name = "hashing"

    def __init__(self, dim: int) -> None:
        self.dim = dim

    def _vector(self, text: str) -> list[float]:
        counts = Counter(_TOKEN.findall(text.lower()))
        if not counts:
            return normalize_vector([0.0] * self.dim)

        vector = [0.0] * self.dim
        for token, count in counts.items():
            # blake2b rather than hash(): Python's string hash is randomised per
            # process, which would make stored vectors meaningless after a
            # restart. This must be stable forever.
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dim
            sign = 1.0 if digest[4] & 1 else -1.0
            # Sublinear scaling, so a chunk repeating one word does not dominate.
            vector[index] += sign * (1.0 + math.log(count))
        return normalize_vector(vector)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(text) for text in texts]

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# OpenAI-compatible
# ---------------------------------------------------------------------------


class OpenAICompatibleEmbedder:
    """Any service exposing OpenAI's ``/embeddings`` route."""

    name = "openai"

    def __init__(self, *, model: str, base_url: str, api_key: str, dim: int, batch_size: int):
        if not model:
            raise ConfigurationError(
                "EMBEDDING_PROVIDER=openai requires EMBEDDING_MODEL", provider="openai"
            )
        self.dim = dim
        self._model = model
        self._batch_size = max(1, batch_size)
        self._client = AsyncOpenAI(
            api_key=api_key or "not-needed",  # local servers often want no key
            base_url=base_url or "https://api.openai.com/v1",
            max_retries=1,
        )

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            try:
                response = await self._client.embeddings.create(model=self._model, input=batch)
            except Exception as exc:
                raise EmbeddingError(f"embedding request failed: {exc}", model=self._model) from exc

            for item in response.data:
                values = list(item.embedding)
                if len(values) != self.dim:
                    raise EmbeddingError(
                        f"model {self._model!r} returned {len(values)} dimensions but "
                        f"concept_sources.embedding is {self.dim}-wide",
                        model=self._model,
                    )
                vectors.append(normalize_vector(values))
        return vectors

    async def aclose(self) -> None:
        await self._client.close()


# ---------------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------------


def build_embedder(settings: Settings | None = None) -> Embedder:
    settings = settings or get_settings()
    provider = (settings.embedding_provider or "hashing").strip().lower()

    if provider in ("", "hashing", "stub"):
        return HashingEmbedder(dim=settings.embedding_dim)
    if provider == "openai":
        return OpenAICompatibleEmbedder(
            model=settings.embedding_model,
            base_url=settings.embedding_base_url,
            api_key=settings.embedding_api_key,
            dim=settings.embedding_dim,
            batch_size=settings.embedding_batch_size,
        )
    raise ConfigurationError(
        f"unknown EMBEDDING_PROVIDER {provider!r}; expected 'hashing' or 'openai'",
        provider=provider,
    )


_embedder: Embedder | None = None


def get_embedder() -> Embedder:
    global _embedder
    if _embedder is None:
        _embedder = build_embedder()
        logger.info("embedder ready", provider=_embedder.name, dim=_embedder.dim)
    return _embedder


def set_embedder(embedder: Embedder | None) -> None:
    global _embedder
    _embedder = embedder


async def close_embedder() -> None:
    global _embedder
    if _embedder is not None:
        await _embedder.aclose()
    _embedder = None
