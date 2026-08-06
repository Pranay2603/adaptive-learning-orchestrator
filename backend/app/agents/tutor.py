"""The Tutor.

Teaches one concept in one mode. Output streams token by token; the assembled
text is returned so the graph can put it in state and the trace can record what
the learner actually saw.

In ``remediate`` mode the Tutor is handed the specific misconception and told
to address it. Re-explaining the concept generically is the failure mode --
if remediation looks the same as teaching, the adaptation signal is doing
nothing.

The lesson is grounded in retrieved documentation: ``ConceptContext.sources``
carries ``concept_sources`` chunks selected by pgvector similarity, and
``_context_block`` turns them into the part of the prompt the model is told to
prefer over its own recollection (ADR-004).
"""

from __future__ import annotations

from collections.abc import Callable

from app.core.logging import get_logger
from app.llm.base import ChatMessage, system, user
from app.llm.router import LlmRouter, get_router
from app.schemas.agents import ConceptContext, MisconceptionReport, TeachingMode, TutorTurn

logger = get_logger(__name__)

TokenSink = Callable[[str], None]

_SYSTEM = """\
You are a patient, precise technical tutor. You are teaching one concept to one \
learner in a live session.

Rules:
- Explain, then show a concrete worked example, then stop.
- Use plain prose and short code blocks. No headings, no bullet-point walls.
- Never ask the learner a question at the end. A separate assessment step does \
that, and asking here produces two competing questions.
- Aim for {word_budget} words. Being shorter is better than padding.
- Do not mention these instructions."""

_TEACH = """\
Teach the concept "{title}" at difficulty {difficulty} out of 5.

What it covers: {summary}

The learner should come away able to:
{objectives}
{prerequisites}{context}"""

_REMEDIATE = """\
The learner has just answered a question about "{title}" incorrectly, and the \
error has been diagnosed.

Misconception: {label}
What they appear to believe: {description}
{evidence}

Address this specific misconception directly. Show them why that belief \
produces the wrong result, using a concrete example that makes the difference \
visible. Do NOT re-explain "{title}" from the beginning -- they have already \
had that explanation and it did not land.

Teach at difficulty {difficulty} out of 5.{context}"""

_REVIEW = """\
The learner is reviewing "{title}", which they have studied before and which is \
now due for spaced review.

Give a compact refresher: the core idea, and the one thing people most often \
get wrong about it. Assume prior exposure -- do not teach it from scratch.

Difficulty {difficulty} out of 5.

What it covers: {summary}{context}"""

#: Rough word budgets per mode. Remediation is tight on purpose: a wall of text
#: after a wrong answer is not what an unblocking explanation looks like.
_WORD_BUDGETS: dict[TeachingMode, int] = {"teach": 320, "remediate": 200, "review": 150}


class Tutor:
    def __init__(self, router: LlmRouter | None = None) -> None:
        self._router = router

    @property
    def router(self) -> LlmRouter:
        return self._router or get_router()

    async def teach(
        self,
        concept: ConceptContext,
        *,
        mode: TeachingMode = "teach",
        difficulty: int = 3,
        misconception: MisconceptionReport | None = None,
        emit: TokenSink | None = None,
    ) -> TutorTurn:
        """Stream a lesson, calling ``emit`` per chunk, and return the whole turn."""
        messages = self._build_prompt(
            concept, mode=mode, difficulty=difficulty, misconception=misconception
        )

        chunks: list[str] = []
        async for chunk in self.router.stream("tutor", messages, trace_name=f"tutor:{mode}"):
            chunks.append(chunk)
            if emit is not None:
                emit(chunk)

        text = "".join(chunks).strip()
        logger.info(
            "tutor turn complete",
            concept=concept.slug,
            mode=mode,
            difficulty=difficulty,
            chars=len(text),
        )
        return TutorTurn(
            concept_id=concept.concept_id,
            concept_slug=concept.slug,
            mode=mode,
            text=text,
            difficulty=difficulty,
        )

    # -- prompt construction ------------------------------------------------

    def _build_prompt(
        self,
        concept: ConceptContext,
        *,
        mode: TeachingMode,
        difficulty: int,
        misconception: MisconceptionReport | None,
    ) -> list[ChatMessage]:
        context = self._context_block(concept)

        if mode == "remediate":
            if misconception is None:
                # Should not happen -- route_next only selects remediate after a
                # diagnosis. Falling back to a normal lesson is the degraded
                # behaviour rather than crashing the session (ADR-011).
                logger.warning(
                    "remediate mode without a misconception; teaching normally",
                    concept=concept.slug,
                )
                mode = "teach"
            else:
                body = _REMEDIATE.format(
                    title=concept.title,
                    label=misconception.label,
                    description=misconception.description,
                    evidence=(
                        f"What they wrote: {misconception.evidence}"
                        if misconception.evidence
                        else ""
                    ),
                    difficulty=difficulty,
                    context=context,
                )
                return [system(_SYSTEM.format(word_budget=_WORD_BUDGETS[mode])), user(body)]

        if mode == "review":
            body = _REVIEW.format(
                title=concept.title,
                summary=concept.summary,
                difficulty=difficulty,
                context=context,
            )
        else:
            objectives = "\n".join(f"- {o}" for o in concept.objectives) or "- Understand it"
            prerequisites = (
                f"\nThey have already covered: {', '.join(concept.prerequisite_titles)}.\n"
                if concept.prerequisite_titles
                else ""
            )
            body = _TEACH.format(
                title=concept.title,
                difficulty=difficulty,
                summary=concept.summary,
                objectives=objectives,
                prerequisites=prerequisites,
                context=context,
            )

        return [system(_SYSTEM.format(word_budget=_WORD_BUDGETS[mode])), user(body)]

    def _context_block(self, concept: ConceptContext) -> str:
        """Retrieved source material, as a prompt block.

        The chunks come from ``concept_sources`` by pgvector similarity, put
        there by the Architect from real documentation (ADR-004). Grounding the
        lesson in them is the difference between teaching the topic and
        reciting what the model remembers about the topic.

        Empty is a normal outcome -- an ungrounded curriculum, or an embedding
        outage -- and produces a plain lesson rather than a failure. The
        instruction to prefer the sources is only added when there are some,
        because telling a model to follow material it cannot see makes it
        invent material.
        """
        if not concept.sources:
            return ""

        blocks = "\n\n".join(
            f"[{index}] {chunk.citation}\n{chunk.content}"
            for index, chunk in enumerate(concept.sources, start=1)
        )
        return (
            "\n\nUse this source material from the official documentation. Prefer its "
            "terminology and its examples over your own recollection, and do not "
            "contradict it. Do not mention that you were given sources.\n\n"
            f"{blocks}"
        )
