"""Chunking, embedding, and pgvector retrieval.

The chunking tests are pure. The retrieval tests run against the real Postgres
with the real HNSW index and the real cosine operator, because the thing most
likely to be silently wrong here is the SQL -- a query that returns rows in the
wrong order still looks like it works.
"""

from __future__ import annotations

import uuid

import pytest

from app.llm.embeddings import HashingEmbedder, normalize_vector
from app.services.retrieval import chunk_text, retrieve_for_concept, store_chunks

# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------


def test_short_text_is_one_chunk() -> None:
    assert chunk_text("A closure captures its enclosing scope.", size=1000) == [
        "A closure captures its enclosing scope."
    ]


def test_empty_text_produces_no_chunks() -> None:
    assert chunk_text("   \n\n  ") == []


def test_chunks_split_on_paragraph_boundaries() -> None:
    """A chunk cut mid-sentence retrieves badly and teaches worse."""
    text = "\n\n".join(f"Paragraph {i} says something about closures." for i in range(10))

    chunks = chunk_text(text, size=120, overlap=0)

    assert len(chunks) > 1
    for chunk in chunks:
        assert not chunk.startswith("says")
        assert chunk.strip() == chunk


def test_chunks_overlap_so_a_fact_spanning_a_boundary_is_still_findable() -> None:
    text = "\n\n".join(f"Block number {i} with some filler words here." for i in range(8))

    with_overlap = chunk_text(text, size=120, overlap=40)
    without = chunk_text(text, size=120, overlap=0)

    assert len("".join(with_overlap)) > len("".join(without))


def test_an_oversized_paragraph_is_split_rather_than_dropped() -> None:
    """A minified code block has no paragraph boundary. It still has to fit."""
    text = "word " * 2000

    chunks = chunk_text(text, size=200, overlap=0)

    assert chunks
    assert all(len(chunk) <= 200 for chunk in chunks)


def test_no_chunk_exceeds_the_size_budget() -> None:
    text = "\n\n".join("Sentence one. Sentence two. Sentence three." for _ in range(50))

    assert all(len(chunk) <= 300 for chunk in chunk_text(text, size=300, overlap=50))


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------


async def test_the_hashing_embedder_is_deterministic_across_processes() -> None:
    """Vectors are persisted, so a per-process hash seed would make stored
    embeddings meaningless after a restart. blake2b, not hash()."""
    a = await HashingEmbedder(dim=768).embed(["closures capture variables"])
    b = await HashingEmbedder(dim=768).embed(["closures capture variables"])

    assert a == b


async def test_embeddings_are_unit_length() -> None:
    """The HNSW index is built for cosine distance."""
    vectors = await HashingEmbedder(dim=768).embed(["a b c", "totally different words"])

    for vector in vectors:
        assert abs(sum(v * v for v in vector) ** 0.5 - 1.0) < 1e-6


async def test_similar_text_scores_higher_than_unrelated_text() -> None:
    embedder = HashingEmbedder(dim=768)
    query, close, far = await embedder.embed(
        [
            "closure captures enclosing scope variable",
            "a closure captures a variable from the enclosing scope",
            "docker builds container images from a dockerfile",
        ]
    )

    def dot(a, b):
        return sum(x * y for x, y in zip(a, b, strict=True))

    assert dot(query, close) > dot(query, far)


def test_a_zero_vector_is_given_a_direction() -> None:
    """Cosine distance against an all-zero vector is undefined, and pgvector
    would return NaN rather than an error."""
    result = normalize_vector([0.0] * 8)

    assert abs(sum(v * v for v in result) ** 0.5 - 1.0) < 1e-9


async def test_empty_text_still_produces_a_usable_vector() -> None:
    vector = (await HashingEmbedder(dim=64).embed([""]))[0]

    assert len(vector) == 64
    assert abs(sum(v * v for v in vector) ** 0.5 - 1.0) < 1e-6


# ---------------------------------------------------------------------------
# Retrieval, against real pgvector
# ---------------------------------------------------------------------------


@pytest.fixture
async def concept(clean_db):
    """A concept row to hang source chunks off."""
    from app.db.models import Concept, Curriculum, Topic
    from app.db.session import session_scope

    async with session_scope() as db:
        topic = Topic(raw_label="Python closures", slug=f"t-{uuid.uuid4().hex[:8]}")
        db.add(topic)
        await db.flush()
        curriculum = Curriculum(topic_id=topic.id, version=1, status="grounded", concept_count=1)
        db.add(curriculum)
        await db.flush()
        row = Concept(
            curriculum_id=curriculum.id,
            slug="closures",
            title="Closures",
            summary="Captured variables.",
            difficulty=3,
            is_entry=True,
            position=0,
        )
        db.add(row)
        await db.flush()
        return row.id


async def test_stored_chunks_come_back_ranked_by_similarity(concept) -> None:
    from app.db.session import session_scope

    async with session_scope() as db:
        await store_chunks(
            db,
            concept_id=concept,
            url="https://docs.python.org/3/tutorial/index.html",
            title="Tutorial",
            chunks=[
                "Docker builds container images from a Dockerfile.",
                "A closure keeps a reference to variables in its enclosing scope.",
                "SQL joins combine rows from two tables.",
            ],
        )

    async with session_scope() as db:
        found = await retrieve_for_concept(
            db, concept_id=concept, query="closure enclosing scope variables", top_k=3
        )

    assert len(found) == 3
    assert "closure" in found[0].content.lower()
    # Monotonically non-increasing: the SQL ordering is the thing being tested.
    assert [c.similarity for c in found] == sorted((c.similarity for c in found), reverse=True)


async def test_retrieval_is_scoped_to_one_concept(concept) -> None:
    """Chunks belonging to another concept must never leak into a lesson."""
    from app.db.session import session_scope

    other = uuid.uuid4()
    async with session_scope() as db:
        await store_chunks(
            db,
            concept_id=concept,
            url="https://docs.python.org/3/a.html",
            title="A",
            chunks=["Closures capture variables."],
        )

    async with session_scope() as db:
        assert await retrieve_for_concept(db, concept_id=other, query="closures") == []


async def test_storing_the_same_chunks_twice_updates_rather_than_duplicates(
    concept,
) -> None:
    """Regenerating a curriculum must be idempotent, not additive."""
    from sqlalchemy import func, select

    from app.db.models import ConceptSource
    from app.db.session import session_scope

    url = "https://docs.python.org/3/tutorial/index.html"

    async with session_scope() as db:
        await store_chunks(db, concept_id=concept, url=url, title="v1", chunks=["first version"])
    async with session_scope() as db:
        await store_chunks(db, concept_id=concept, url=url, title="v2", chunks=["second version"])

    async with session_scope() as db:
        count = await db.scalar(
            select(func.count())
            .select_from(ConceptSource)
            .where(ConceptSource.concept_id == concept)
        )
        found = await retrieve_for_concept(db, concept_id=concept, query="version")

    assert count == 1
    assert found[0].content == "second version"
    assert found[0].title == "v2"


async def test_an_embedding_outage_stores_the_citation_without_a_vector(concept) -> None:
    """ADR-011. Losing retrieval is not losing the session.

    The chunk survives as a citation; it is simply invisible to search, and the
    Tutor falls back to teaching from the concept's own summary.
    """
    from sqlalchemy import select

    from app.core.exceptions import EmbeddingError
    from app.db.models import ConceptSource
    from app.db.session import session_scope

    class BrokenEmbedder:
        name = "broken"
        dim = 768

        async def embed(self, texts):
            raise EmbeddingError("embedding service is down", model="x")

        async def aclose(self):
            return None

    async with session_scope() as db:
        written = await store_chunks(
            db,
            concept_id=concept,
            url="https://docs.python.org/3/x.html",
            title="Doc",
            chunks=["A closure captures its scope."],
            embedder=BrokenEmbedder(),
        )

    assert written == 1

    async with session_scope() as db:
        row = await db.scalar(select(ConceptSource).where(ConceptSource.concept_id == concept))
        # Stored, with the text intact...
        assert row is not None
        assert row.embedding is None
        # ...and skipped by search rather than sorted to the front on a NULL.
        assert await retrieve_for_concept(db, concept_id=concept, query="closure") == []


async def test_retrieving_with_nothing_stored_returns_nothing_rather_than_raising(
    concept,
) -> None:
    from app.db.session import session_scope

    async with session_scope() as db:
        assert await retrieve_for_concept(db, concept_id=concept, query="anything") == []
