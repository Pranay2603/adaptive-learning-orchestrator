"""The Curriculum Architect.

Turns a raw topic string into a validated, cited concept DAG persisted in
Postgres. Runs **once per normalized topic**, then every later learner of that
topic reuses the stored graph (ADR-003) -- which matters because this is the
most expensive and least reliable call in the system.

The pipeline, matching ARCHITECTURE.md section 2.1::

    normalize topic
        -> list_curated_sources + search_docs   (MCP)
        -> fetch_page for the top sources       (MCP, allowlist-enforced)
        -> generate the DAG with a strict schema
        -> validate in Python
        -> repair, naming the specific violation      x LLM_MAX_REPAIR_RETRIES
        -> flat difficulty ordering, status='degraded'      (last resort)
        -> persist concepts, edges, and embedded source chunks

**Two independent repair loops, and they are not the same thing.**
:mod:`app.llm.structured` repairs *schema* failures -- malformed JSON, a
difficulty of 7, an invented field. This module repairs *semantic graph*
failures -- cycles, orphans, dangling prerequisites -- which are perfectly
valid JSON and which no schema can express. A weak model fails at both, in
different ways, so both loops exist.

**Every failure has a designed answer** (ADR-011), and none of them is an
exception escaping this module:

* MCP unreachable, or every fetch refused -> generate ungrounded, mark the
  curriculum ``degraded``, record why in ``generation_metadata``
* DAG invalid after every repair attempt -> flat difficulty chain, ``degraded``
* the model cannot produce the schema at all -> :class:`CurriculumGenerationError`,
  which the graph node turns into a degraded session rather than a crash
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    CurriculumGenerationError,
    McpError,
    StructuredOutputError,
)
from app.core.logging import get_logger
from app.db.models import Concept, ConceptEdge, ConceptSource, Curriculum, Topic
from app.llm.base import ChatMessage, assistant, system, user
from app.llm.router import LlmRouter
from app.llm.structured import generate_structured
from app.mcp import McpClient, get_mcp_client
from app.schemas.agents import GeneratedConcept, GeneratedCurriculum
from app.schemas.mcp import RetrievedPage
from app.services.dag import DagValidation, flat_fallback, repair_instructions, validate_dag
from app.services.retrieval import chunk_text, store_chunks

logger = get_logger(__name__)

_PUNCTUATION = re.compile(r"[^a-z0-9]+")


# ---------------------------------------------------------------------------
# Topic normalization -- the cache key
# ---------------------------------------------------------------------------


def normalize_topic(raw: str) -> str:
    """Reduce a topic to its cache key (ADR-003).

    "React Hooks", "react  hooks" and "React hooks!" must all resolve to one
    curriculum, or the expensive call is paid once per phrasing and the cache
    is decorative.
    """
    slug = _PUNCTUATION.sub("-", raw.strip().lower()).strip("-")
    return slug[:200] or "untitled-topic"


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------

_SYSTEM = """\
You are a curriculum architect. You decompose a technical topic into a \
prerequisite graph of concepts that a learner works through in order.

Hard rules about the graph, which are checked in code and will be rejected:
- It must be a DAG. No concept may depend, directly or transitively, on itself.
- Every slug in prerequisite_slugs must be the slug of a concept in this same list.
- At least one concept must have an empty prerequisite_slugs list. That is where \
the learner starts.
- Every concept must be connected to the rest: it either has a prerequisite, or \
something has it as a prerequisite. No floating concepts, and no two separate \
groups of concepts.
- Between {minimum} and {maximum} concepts.

What makes this good rather than merely valid:
- Prerequisites express what a learner must *understand first*, not what is \
merely related. If someone could learn B without knowing A, A is not a \
prerequisite of B.
- Difficulty rises along the edges. A prerequisite should not be harder than \
what it unlocks.
- Concepts are specific enough to teach in one sitting and assess with one \
question. "Functions" is too broad; "how default argument values are evaluated" \
is right.
- Slugs are lowercase and hyphenated, e.g. "variable-scope"."""

_GROUNDED = """\
Build a curriculum for: {topic}

Base it on this source material, which was retrieved from official \
documentation. Use it to decide what the real concepts are and in what order \
they depend on each other -- prefer the vocabulary and the structure the \
documentation itself uses.

{sources}

For each concept, cite the source URLs it came from in source_citations. Cite \
only URLs that appear above. If a concept is not covered by the material, leave \
its citations empty rather than inventing a URL."""

_UNGROUNDED = """\
Build a curriculum for: {topic}

No source material could be retrieved for this topic, so rely on your own \
knowledge. Leave source_citations empty for every concept -- do not invent \
URLs, because a fabricated citation is worse than none."""

_SOURCE_BLOCK = """\
=== SOURCE {index}: {title} ===
URL: {url}

{content}
"""


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ArchitectResult:
    """What generation produced, and how much work it took.

    The counters are not decoration: ``curricula.generation_metadata`` stores
    them, and the ADR-008 decision gate is computed from them across a set of
    topics.
    """

    #: None until the graph is persisted. ``generate`` deliberately runs
    #: without touching the database so it can be measured in bulk.
    curriculum_id: uuid.UUID | None
    topic_slug: str
    #: 'grounded' | 'degraded'. 'degraded' means either no sources or the flat
    #: fallback, and ADR-011 requires it be visible to the learner.
    status: str
    concept_count: int
    cached: bool = False
    grounded: bool = False
    #: Pages actually retrieved through MCP.
    sources_retrieved: int = 0
    sources_refused: int = 0
    chunks_stored: int = 0
    #: DAG-level repair attempts. 0 means the model produced a valid graph
    #: first time -- the number the decision gate turns on.
    dag_repairs: int = 0
    #: Violation codes seen on the FIRST attempt, before any repair.
    first_pass_violations: tuple[str, ...] = ()
    used_flat_fallback: bool = False
    #: Schema-level counters from app.llm.structured, which is a different loop.
    llm_attempts: int = 0
    llm_repairs: int = 0
    used_fallback_model: bool = False
    warnings: tuple[str, ...] = ()
    degraded_reason: str = ""
    route: str = ""

    @property
    def first_pass_valid(self) -> bool:
        return not self.first_pass_violations

    def as_metadata(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "grounded": self.grounded,
            "sources_retrieved": self.sources_retrieved,
            "sources_refused": self.sources_refused,
            "chunks_stored": self.chunks_stored,
            "dag_repairs": self.dag_repairs,
            "first_pass_valid": self.first_pass_valid,
            "first_pass_violations": list(self.first_pass_violations),
            "used_flat_fallback": self.used_flat_fallback,
            "llm_attempts": self.llm_attempts,
            "llm_repairs": self.llm_repairs,
            "used_fallback_model": self.used_fallback_model,
            "warnings": list(self.warnings),
            "degraded_reason": self.degraded_reason,
            "route": self.route,
            "generated_at": datetime.now(UTC).isoformat(),
        }


@dataclass(slots=True)
class GeneratedGraph:
    """A finished generation: the concepts, their validation, and the counters."""

    concepts: list[GeneratedConcept]
    validation: DagValidation
    result: ArchitectResult


@dataclass(slots=True)
class _Retrieval:
    pages: list[RetrievedPage] = field(default_factory=list)
    refused: int = 0
    reason: str = ""

    @property
    def grounded(self) -> bool:
        return bool(self.pages)


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------


class CurriculumArchitect:
    def __init__(
        self,
        *,
        router: LlmRouter | None = None,
        mcp: McpClient | None = None,
    ) -> None:
        self._router = router
        self._mcp = mcp

    @property
    def mcp(self) -> McpClient:
        return self._mcp or get_mcp_client()

    # -- retrieval ----------------------------------------------------------

    async def retrieve_sources(self, topic: str) -> _Retrieval:
        """Fetch real documentation for ``topic`` (ADR-004).

        Never raises. Every failure mode here -- server down, nothing curated,
        every fetch refused by the allowlist -- returns an empty retrieval with
        a reason, and the caller generates ungrounded and says so.
        """
        settings = get_settings()
        retrieval = _Retrieval()

        try:
            curated = await self.mcp.list_curated_sources(topic)
        except McpError as exc:
            retrieval.reason = f"MCP unavailable: {exc}"
            logger.warning("mcp unavailable; curriculum will be ungrounded", topic=topic)
            return retrieval

        candidates: list[tuple[str, str, str, float]] = [
            (source.url, source.title, source.family, source.relevance)
            for source in curated.sources
        ]

        # search_docs narrows within the family. A failure here is not fatal --
        # the curated roots alone are enough to ground a curriculum.
        try:
            found = await self.mcp.search_docs(topic, f"{topic} concepts and prerequisites")
            known = {url for url, _, _, _ in candidates}
            candidates.extend(
                (hit.url, hit.title, "", hit.relevance)
                for hit in found.hits
                if hit.url not in known
            )
        except McpError as exc:
            logger.info("search_docs unavailable; using curated roots only", error=str(exc))

        if not candidates:
            retrieval.reason = "no curated or searched sources matched this topic"
            return retrieval

        candidates.sort(key=lambda item: -item[3])

        for url, title, family, relevance in candidates[: settings.architect_max_sources]:
            try:
                page = await self.mcp.fetch_page(url)
            except McpError as exc:
                retrieval.refused += 1
                logger.info("fetch failed; skipping source", url=url, error=str(exc))
                continue

            if not page.ok or not page.content.strip():
                # An allowlist refusal is expected and survivable: skip the
                # source, continue with the rest (ARCHITECTURE.md section 7).
                retrieval.refused += 1
                logger.info("source skipped", url=url, code=page.error_code, reason=page.reason)
                continue

            retrieval.pages.append(
                RetrievedPage(
                    url=page.final_url or page.url,
                    title=page.title or title,
                    content=page.content,
                    family=family,
                    relevance=relevance,
                )
            )

        if not retrieval.pages:
            retrieval.reason = (
                f"all {retrieval.refused} candidate source(s) were unavailable or refused"
            )
        if curated.fallback and retrieval.pages:
            retrieval.reason = (
                "sources are general-purpose fallbacks; no curated family matched this topic"
            )
        return retrieval

    # -- generation ---------------------------------------------------------

    def _prompt(self, topic: str, retrieval: _Retrieval) -> list[ChatMessage]:
        settings = get_settings()
        header = system(
            _SYSTEM.format(
                minimum=settings.curriculum_min_concepts,
                maximum=settings.curriculum_max_concepts,
            )
        )
        if not retrieval.grounded:
            return [header, user(_UNGROUNDED.format(topic=topic))]

        blocks = "\n".join(
            _SOURCE_BLOCK.format(
                index=index + 1,
                title=page.title or page.url,
                url=page.url,
                content=page.content[: settings.architect_max_source_chars],
            )
            for index, page in enumerate(retrieval.pages)
        )
        return [header, user(_GROUNDED.format(topic=topic, sources=blocks))]

    async def generate(self, topic: str, retrieval: _Retrieval) -> GeneratedGraph:
        """Generate and validate a DAG, repairing and then degrading as needed.

        Touches no database, so the ADR-008 decision gate can run this across a
        set of topics without writing anything (see
        ``scripts/measure_dag_quality.py``).
        """
        messages = self._prompt(topic, retrieval)

        try:
            structured = await generate_structured(
                "architect",
                GeneratedCurriculum,
                messages,
                router=self._router,
                trace_name="architect:generate_dag",
            )
        except StructuredOutputError as exc:
            # Not even parseable output. There is no partial graph to salvage,
            # so this is the one case the Architect cannot degrade its way out
            # of; the graph node turns it into a degraded session.
            raise CurriculumGenerationError(
                f"the architect model could not produce a curriculum for {topic!r}",
                topic=topic,
                attempts=exc.attempts,
            ) from exc

        concepts = list(structured.value.concepts)
        validation = validate_dag(concepts)
        first_pass = validation.codes

        result = ArchitectResult(
            curriculum_id=None,
            topic_slug=normalize_topic(topic),
            status="grounded" if retrieval.grounded else "degraded",
            concept_count=len(concepts),
            grounded=retrieval.grounded,
            sources_retrieved=len(retrieval.pages),
            sources_refused=retrieval.refused,
            first_pass_violations=first_pass,
            llm_attempts=structured.attempts,
            llm_repairs=structured.repairs,
            used_fallback_model=structured.used_fallback,
            route=str(structured.route),
            degraded_reason="" if retrieval.grounded else (retrieval.reason or "no sources"),
        )

        if first_pass:
            logger.info(
                "dag invalid on first pass",
                topic=topic,
                violations=list(first_pass),
                concepts=len(concepts),
            )

        concepts, validation, repairs = await self._repair_loop(
            topic, messages, structured.value, validation
        )
        result.dag_repairs = repairs

        if not validation.ok:
            # Repairs exhausted. Keep the concepts, throw away the model's
            # prerequisite structure, and be loud about it (ADR-011).
            concepts = flat_fallback(concepts)
            validation = validate_dag(concepts, min_concepts=1)
            result.used_flat_fallback = True
            result.status = "degraded"
            result.degraded_reason = (
                f"DAG repair exhausted after {repairs} attempt(s); "
                f"fell back to flat difficulty ordering"
            )
            logger.warning(
                "dag repair exhausted; flat fallback",
                topic=topic,
                repairs=repairs,
                concepts=len(concepts),
            )
            if not validation.ok:  # pragma: no cover -- flat_fallback is total
                raise CurriculumGenerationError(
                    f"even the flat fallback failed validation for {topic!r}",
                    topic=topic,
                    violations=list(validation.codes),
                )

        result.concept_count = len(concepts)
        result.warnings = validation.warnings
        return GeneratedGraph(concepts=concepts, validation=validation, result=result)

    async def _repair_loop(
        self,
        topic: str,
        messages: list[ChatMessage],
        curriculum: GeneratedCurriculum,
        validation: DagValidation,
    ) -> tuple[list[GeneratedConcept], DagValidation, int]:
        """Re-ask, naming the specific violation, up to the configured limit.

        Bounded by construction. An unbounded loop against a model that cannot
        produce a valid graph is an unbounded spend, which is the same reason
        the schema repair loop in :mod:`app.llm.structured` is bounded.
        """
        settings = get_settings()
        concepts = list(curriculum.concepts)
        repairs = 0
        previous = curriculum

        while not validation.ok and repairs < settings.llm_max_repair_retries:
            repairs += 1
            logger.info(
                "repairing dag",
                topic=topic,
                attempt=repairs,
                violations=list(validation.codes),
            )

            try:
                structured = await generate_structured(
                    "architect",
                    GeneratedCurriculum,
                    [
                        *messages,
                        # The model's own failed graph stays in the conversation.
                        # Re-asking from scratch discards the titles, summaries
                        # and citations that were already correct.
                        assistant(previous.model_dump_json()),
                        user(repair_instructions(validation)),
                    ],
                    router=self._router,
                    trace_name="architect:repair_dag",
                )
            except StructuredOutputError:
                # The repair attempt produced nothing parseable. Stop repairing
                # and let the caller fall back to what we already have.
                logger.warning("dag repair produced no valid schema", topic=topic, attempt=repairs)
                break

            previous = structured.value
            candidate = list(structured.value.concepts)
            candidate_validation = validate_dag(candidate)

            if candidate_validation.ok:
                logger.info("dag repaired", topic=topic, attempts=repairs)
                return candidate, candidate_validation, repairs

            # Keep the newest attempt even when it is still wrong: it is what
            # the next repair prompt argues against, and it is usually closer.
            concepts, validation = candidate, candidate_validation

        return concepts, validation, repairs

    # -- persistence --------------------------------------------------------

    async def persist(
        self,
        session: AsyncSession,
        *,
        curriculum: Curriculum,
        concepts: list[GeneratedConcept],
        validation: DagValidation,
        retrieval: _Retrieval,
        result: ArchitectResult,
    ) -> int:
        """Write the graph and its source chunks. Returns chunks stored.

        Replaces any previous contents of the curriculum, so a regeneration is
        idempotent rather than additive.
        """
        settings = get_settings()

        await session.execute(delete(ConceptEdge).where(ConceptEdge.curriculum_id == curriculum.id))
        await session.execute(delete(Concept).where(Concept.curriculum_id == curriculum.id))
        await session.flush()

        positions = validation.positions
        entry = set(validation.entry_slugs)
        rows: dict[str, Concept] = {}
        for index, generated in enumerate(concepts):
            row = Concept(
                curriculum_id=curriculum.id,
                slug=generated.slug,
                title=generated.title,
                summary=generated.summary,
                objectives=list(generated.objectives),
                difficulty=generated.difficulty,
                is_entry=generated.slug in entry,
                # The validator's topological position, cached so the Planner
                # never has to re-sort the graph.
                position=positions.get(generated.slug, index),
            )
            session.add(row)
            rows[generated.slug] = row
        await session.flush()

        for generated in concepts:
            for prerequisite in dict.fromkeys(generated.prerequisite_slugs):
                if prerequisite in rows and prerequisite != generated.slug:
                    session.add(
                        ConceptEdge(
                            prerequisite_id=rows[prerequisite].id,
                            concept_id=rows[generated.slug].id,
                            curriculum_id=curriculum.id,
                        )
                    )
        await session.flush()

        chunks_stored = 0
        if retrieval.pages:
            by_url = {page.url: page for page in retrieval.pages}
            for generated in concepts:
                cited = [
                    by_url[citation.url]
                    for citation in generated.source_citations
                    if citation.url in by_url
                ]
                # A concept the model forgot to cite still deserves material to
                # be taught from, so fall back to the most relevant page.
                if not cited and retrieval.pages:
                    cited = [retrieval.pages[0]]

                for page in cited:
                    chunks = chunk_text(page.content)[: settings.architect_max_chunks_per_concept]
                    chunks_stored += await store_chunks(
                        session,
                        concept_id=rows[generated.slug].id,
                        url=page.url,
                        title=page.title,
                        chunks=chunks,
                    )

        curriculum.status = result.status
        curriculum.concept_count = len(concepts)
        result.chunks_stored = chunks_stored
        curriculum.generation_metadata = result.as_metadata()
        await session.flush()

        logger.info(
            "curriculum persisted",
            curriculum_id=str(curriculum.id),
            status=result.status,
            concepts=len(concepts),
            edges=sum(len(c.prerequisite_slugs) for c in concepts),
            chunks=chunks_stored,
        )
        return chunks_stored


# ---------------------------------------------------------------------------
# Entry point: cache, lock, generate, persist
# ---------------------------------------------------------------------------


async def ensure_topic(session: AsyncSession, raw_topic: str) -> Topic:
    """Fetch or create the normalized topic row -- the cache key of ADR-003."""
    slug = normalize_topic(raw_topic)
    topic = await session.scalar(select(Topic).where(Topic.slug == slug))
    if topic is not None:
        return topic

    topic = Topic(raw_label=raw_topic.strip()[:200] or slug, slug=slug)
    session.add(topic)
    await session.flush()
    return topic


async def ensure_curriculum(session: AsyncSession, raw_topic: str) -> Curriculum:
    """Return the curriculum row for a topic, creating it ``pending`` if new.

    A 'pending' curriculum is a placeholder with no concepts. Creating it here
    rather than inside the graph is what lets an enrollment and a session exist
    before generation has happened, so the learner can watch the Architect work
    over the WebSocket instead of staring at a blocked HTTP request.
    """
    topic = await ensure_topic(session, raw_topic)
    curriculum = await session.scalar(
        select(Curriculum)
        .where(Curriculum.topic_id == topic.id)
        .order_by(Curriculum.version.desc())
        .limit(1)
    )
    if curriculum is not None:
        return curriculum

    curriculum = Curriculum(
        topic_id=topic.id,
        version=1,
        status="pending",
        concept_count=0,
        generation_metadata={},
    )
    session.add(curriculum)
    await session.flush()
    logger.info("curriculum placeholder created", topic=topic.slug, id=str(curriculum.id))
    return curriculum


async def is_populated(session: AsyncSession, curriculum_id: uuid.UUID) -> bool:
    """Whether a curriculum already has a usable graph (the cache hit)."""
    count = await session.scalar(
        select(Concept.id).where(Concept.curriculum_id == curriculum_id).limit(1)
    )
    return count is not None


async def build_curriculum(
    session: AsyncSession,
    *,
    curriculum_id: uuid.UUID,
    raw_topic: str,
    architect: CurriculumArchitect | None = None,
    force: bool = False,
) -> ArchitectResult:
    """Generate a curriculum for a topic, or return the cached one.

    Serialised with a transaction-scoped advisory lock keyed on the curriculum.
    Two learners naming the same new topic at the same moment would otherwise
    both pay for generation and race to write the same concept slugs; the
    second waits and finds the first one's graph.
    """
    architect = architect or CurriculumArchitect()

    # Transaction-scoped: released on commit or rollback, so a crash mid-
    # generation cannot leave the topic permanently locked.
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"curriculum:{curriculum_id}"},
    )

    curriculum = await session.get(Curriculum, curriculum_id)
    if curriculum is None:
        raise CurriculumGenerationError(
            "curriculum row disappeared", curriculum_id=str(curriculum_id)
        )

    if not force and await is_populated(session, curriculum_id):
        count = await session.scalar(
            select(Curriculum.concept_count).where(Curriculum.id == curriculum_id)
        )
        logger.info(
            "curriculum cache hit",
            curriculum_id=str(curriculum_id),
            topic=normalize_topic(raw_topic),
            status=curriculum.status,
        )
        return ArchitectResult(
            curriculum_id=curriculum_id,
            topic_slug=normalize_topic(raw_topic),
            status=curriculum.status,
            concept_count=int(count or 0),
            cached=True,
            grounded=curriculum.status == "grounded",
        )

    retrieval = await architect.retrieve_sources(raw_topic)
    generated = await architect.generate(raw_topic, retrieval)
    result = generated.result
    result.curriculum_id = curriculum_id

    if force:
        await session.execute(
            delete(ConceptSource).where(
                ConceptSource.concept_id.in_(
                    select(Concept.id).where(Concept.curriculum_id == curriculum_id)
                )
            )
        )

    await architect.persist(
        session,
        curriculum=curriculum,
        concepts=generated.concepts,
        validation=generated.validation,
        retrieval=retrieval,
        result=result,
    )
    return result
