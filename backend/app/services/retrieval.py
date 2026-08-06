"""Chunking, storage, and pgvector retrieval over ``concept_sources``.

The path a documentation page takes: fetched by the Architect through MCP,
split here, embedded, stored against the concept that cited it, and later pulled
back by cosine similarity when the Tutor teaches that concept
(ARCHITECTURE.md section 5).

Two decisions worth naming:

* **Chunks are split on paragraph boundaries, not at a fixed offset.** A chunk
  cut mid-sentence retrieves badly and teaches worse, and fenced code blocks in
  particular become unusable when bisected. Overlap carries the tail of one
  chunk into the next so a fact spanning a boundary is still findable.
* **Chunks are stored per concept, not per curriculum.** Retrieval is always
  "material for *this* concept", so the concept filter does most of the work and
  the vector search only has to order what is left. It also means an unembedded
  chunk (`embedding IS NULL`) is invisible to search but still available as a
  citation, which is what makes :class:`EmbeddingError` survivable.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import EmbeddingError
from app.core.logging import get_logger
from app.db.models import ConceptSource
from app.llm.embeddings import Embedder, get_embedder

logger = get_logger(__name__)

#: Split on blank lines first, then on single newlines, then on sentence ends.
#: Ordered widest-boundary-first so a chunk breaks at the least damaging place
#: available.
_PARAGRAPH = re.compile(r"\n\s*\n")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


@dataclass(frozen=True, slots=True)
class SourceChunk:
    """A retrieved chunk, as agents receive it."""

    url: str
    title: str
    content: str
    chunk_index: int
    #: Cosine similarity in 0..1. 1.0 means identical direction.
    similarity: float = 0.0

    @property
    def citation(self) -> str:
        return f"{self.title or self.url} <{self.url}>"


def _split_oversized(block: str, size: int) -> list[str]:
    """Break a single over-long block on sentence ends, then hard-cut."""
    if len(block) <= size:
        return [block]

    pieces: list[str] = []
    current = ""
    for sentence in _SENTENCE.split(block):
        if current and len(current) + len(sentence) + 1 > size:
            pieces.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        pieces.append(current)

    # A single sentence longer than the budget (a minified code block, usually)
    # has no natural boundary left. Cut it.
    out: list[str] = []
    for piece in pieces:
        if len(piece) <= size:
            out.append(piece)
        else:
            out.extend(piece[i : i + size] for i in range(0, len(piece), size))
    return out


def chunk_text(text: str, *, size: int | None = None, overlap: int | None = None) -> list[str]:
    """Split ``text`` into overlapping chunks on the widest boundary available."""
    settings = get_settings()
    size = size or settings.chunk_size_chars
    overlap = settings.chunk_overlap_chars if overlap is None else overlap
    overlap = max(0, min(overlap, size // 2))

    cleaned = text.strip()
    if not cleaned:
        return []

    blocks: list[str] = []
    for paragraph in _PARAGRAPH.split(cleaned):
        stripped = paragraph.strip()
        if stripped:
            blocks.extend(_split_oversized(stripped, size))

    chunks: list[str] = []
    current = ""
    for block in blocks:
        if current and len(current) + len(block) + 2 > size:
            chunks.append(current)
            # Carry the tail forward so a fact spanning the boundary is still
            # retrievable from the following chunk.
            tail = current[-overlap:] if overlap else ""
            current = f"{tail}\n\n{block}".strip() if tail else block
        else:
            current = f"{current}\n\n{block}".strip() if current else block
    if current:
        chunks.append(current)

    return chunks


async def store_chunks(
    session: AsyncSession,
    *,
    concept_id: uuid.UUID,
    url: str,
    title: str,
    chunks: list[str],
    embedder: Embedder | None = None,
) -> int:
    """Embed and persist chunks for one (concept, page). Returns rows written.

    Idempotent on ``(concept_id, url, chunk_index)``: re-running the Architect
    for a topic updates the stored text rather than accumulating duplicates.

    An embedding failure is **not** fatal. The chunks are stored without vectors
    so the citation survives, retrieval quietly skips them, and the Tutor falls
    back to the concept's own summary (ADR-011).
    """
    if not chunks:
        return 0

    embedder = embedder or get_embedder()
    vectors: list[list[float] | None]
    try:
        vectors = list(await embedder.embed(chunks))
    except EmbeddingError as exc:
        logger.warning(
            "embedding failed; storing chunks without vectors",
            concept_id=str(concept_id),
            url=url,
            error=str(exc),
        )
        vectors = [None] * len(chunks)

    now = datetime.now(UTC)
    rows = [
        {
            "concept_id": concept_id,
            "url": url[:2048],
            "title": title[:500],
            "chunk_index": index,
            "content": content,
            "embedding": vector,
            "retrieved_at": now,
        }
        for index, (content, vector) in enumerate(zip(chunks, vectors, strict=True))
    ]

    statement = pg_insert(ConceptSource).values(rows)
    await session.execute(
        statement.on_conflict_do_update(
            constraint="uq_concept_sources_concept_id_url_chunk_index",
            set_={
                "content": statement.excluded.content,
                "embedding": statement.excluded.embedding,
                "title": statement.excluded.title,
                "retrieved_at": statement.excluded.retrieved_at,
            },
        )
    )
    return len(rows)


async def retrieve_for_concept(
    session: AsyncSession,
    *,
    concept_id: uuid.UUID,
    query: str,
    top_k: int | None = None,
    embedder: Embedder | None = None,
) -> list[SourceChunk]:
    """Nearest source chunks for a concept, by cosine distance.

    Returns an empty list rather than raising when there is nothing stored, when
    nothing was embedded, or when the embedder is unavailable. Every caller
    treats retrieval as an enhancement -- a lesson without sources is a worse
    lesson, not a failed one.
    """
    settings = get_settings()
    top_k = top_k or settings.retrieval_top_k
    if top_k <= 0 or not query.strip():
        return []

    embedder = embedder or get_embedder()
    try:
        query_vector = (await embedder.embed([query]))[0]
    except EmbeddingError as exc:
        logger.warning("retrieval skipped; embedder unavailable", error=str(exc))
        return []

    distance = ConceptSource.embedding.cosine_distance(query_vector)
    rows = (
        await session.execute(
            select(
                ConceptSource.url,
                ConceptSource.title,
                ConceptSource.content,
                ConceptSource.chunk_index,
                distance.label("distance"),
            )
            .where(
                ConceptSource.concept_id == concept_id,
                # Chunks stored during an embedding outage. Present as
                # citations, invisible to search -- ordering by a NULL distance
                # would put them first, which is exactly backwards.
                ConceptSource.embedding.is_not(None),
            )
            .order_by(distance)
            .limit(top_k)
        )
    ).all()

    return [
        SourceChunk(
            url=url,
            title=title,
            content=content,
            chunk_index=chunk_index,
            # pgvector's cosine distance is 1 - similarity, for normalised
            # vectors in [0, 2]. Clamped because floating point occasionally
            # produces -1e-17.
            similarity=max(0.0, min(1.0, 1.0 - float(dist))),
        )
        for url, title, content, chunk_index, dist in rows
    ]
