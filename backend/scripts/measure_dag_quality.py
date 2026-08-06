"""The ADR-008 decision gate.

    cd backend && uv run python -m scripts.measure_dag_quality

ADR-008 routes the Curriculum Architect at a free-tier model and records that
this is the largest risk in the project. Its revisit trigger is a number:

    if the DAG validation failure rate exceeds ~20% at M2, promote
    LLM_ROUTE_ARCHITECT to a stronger model.

This measures that number rather than estimating it. For each topic it runs the
real Architect -- real MCP retrieval if the server is up, the real prompt, the
real validator, the real repair loop -- and records what happened. **Nothing is
written to the database**: ``CurriculumArchitect.generate`` deliberately does no
persistence, so this can be run repeatedly without polluting the curriculum
cache or being distorted by it.

The headline is **first-pass failure rate**: the fraction of topics whose very
first generated graph failed validation. That is the number ADR-008 turns on,
because the repair loop's job is precisely to rescue those -- so measuring
post-repair success would measure the mitigation rather than the risk.

Also reported, because they are what the mitigation is worth:

* **unrecovered rate** -- topics that were still invalid after every repair
  attempt and fell back to flat difficulty ordering. This is what a learner
  would actually feel.
* **violation histogram** -- which invariants a weak model breaks. If one code
  dominates, the fix is usually a sentence in the prompt, not a bigger model.

Options::

    --topics FILE     newline-separated topics (default: the built-in set)
    --repeats N       runs per topic; >1 measures run-to-run variance
    --route SPEC      override LLM_ROUTE_ARCHITECT for this run, e.g.
                      groq:llama-3.3-70b-versatile -- how you compare tiers
    --no-mcp          force ungrounded generation
    --json FILE       write the full per-run record
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

from app.core.runtime import configure_event_loop_policy

# Before anything reads settings or opens a loop.
configure_event_loop_policy()

#: Deliberately varied: different ecosystems, different shapes of subject, and
#: a couple that are broad enough to tempt a model into a 40-concept sprawl.
#: Ten topics is the smallest set that makes a 20% threshold meaningful at all
#: -- see the caveat printed with the result.
DEFAULT_TOPICS = [
    "Python closures",
    "PostgreSQL indexing",
    "React hooks",
    "Rust ownership and borrowing",
    "Git branching and rebasing",
    "Docker image layers",
    "TypeScript generics",
    "HTTP caching",
    "Asyncio concurrency in Python",
    "SQL window functions",
]


@dataclass
class Run:
    topic: str
    ok: bool
    first_pass_valid: bool
    violations: list[str] = field(default_factory=list)
    dag_repairs: int = 0
    used_flat_fallback: bool = False
    concept_count: int = 0
    grounded: bool = False
    sources_retrieved: int = 0
    llm_attempts: int = 0
    llm_repairs: int = 0
    used_fallback_model: bool = False
    status: str = ""
    seconds: float = 0.0
    error: str = ""


async def measure_topic(topic: str) -> Run:
    from app.agents.architect import CurriculumArchitect

    architect = CurriculumArchitect()
    started = time.perf_counter()
    try:
        retrieval = await architect.retrieve_sources(topic)
        generated = await architect.generate(topic, retrieval)
    except Exception as exc:
        # A total failure counts as a first-pass failure. Excluding it would
        # flatter the number the gate turns on.
        return Run(
            topic=topic,
            ok=False,
            first_pass_valid=False,
            violations=["generation_failed"],
            seconds=time.perf_counter() - started,
            error=f"{type(exc).__name__}: {exc}",
        )

    result = generated.result
    return Run(
        topic=topic,
        ok=True,
        first_pass_valid=result.first_pass_valid,
        violations=list(result.first_pass_violations),
        dag_repairs=result.dag_repairs,
        used_flat_fallback=result.used_flat_fallback,
        concept_count=result.concept_count,
        grounded=result.grounded,
        sources_retrieved=result.sources_retrieved,
        llm_attempts=result.llm_attempts,
        llm_repairs=result.llm_repairs,
        used_fallback_model=result.used_fallback_model,
        status=result.status,
        seconds=time.perf_counter() - started,
    )


def report(runs: list[Run], route: str) -> int:
    total = len(runs)
    if not total:
        print("no runs")
        return 1

    first_pass_failures = [r for r in runs if not r.first_pass_valid]
    unrecovered = [r for r in runs if r.used_flat_fallback or not r.ok]
    grounded = [r for r in runs if r.grounded]

    failure_rate = 100.0 * len(first_pass_failures) / total
    unrecovered_rate = 100.0 * len(unrecovered) / total

    print()
    print("=" * 72)
    print("  ADR-008 decision gate: DAG validation failure rate")
    print("=" * 72)
    print(f"  route            {route}")
    print(f"  runs             {total}")
    print(f"  grounded         {len(grounded)}/{total} had retrieved sources")
    print()
    print(
        f"  FIRST-PASS FAILURE RATE   {failure_rate:5.1f}%   "
        f"({len(first_pass_failures)}/{total} invalid before repair)"
    )
    print(
        f"  unrecovered rate          {unrecovered_rate:5.1f}%   "
        f"({len(unrecovered)}/{total} fell back to flat ordering)"
    )
    print()

    repairs = [r.dag_repairs for r in runs]
    concepts = [r.concept_count for r in runs if r.concept_count]
    seconds = [r.seconds for r in runs]
    print(f"  DAG repairs      total {sum(repairs)}, mean {statistics.mean(repairs):.2f}")
    if concepts:
        print(
            f"  concepts         mean {statistics.mean(concepts):.1f}, "
            f"range {min(concepts)}-{max(concepts)}"
        )
    print(f"  seconds/topic    mean {statistics.mean(seconds):.1f}, max {max(seconds):.1f}")
    schema_repairs = sum(r.llm_repairs for r in runs)
    print(f"  schema repairs   {schema_repairs} (a different loop; see app/llm/structured.py)")
    print(f"  fallback model   {sum(1 for r in runs if r.used_fallback_model)}/{total} runs")

    histogram = Counter(code for run in runs for code in run.violations)
    if histogram:
        print()
        print("  first-pass violations, most common first:")
        for code, count in histogram.most_common():
            print(f"    {count:>3}  {code}")

    print()
    print("  per topic:")
    for run in runs:
        mark = "ok  " if run.first_pass_valid else "FAIL"
        detail = ",".join(run.violations) or "-"
        note = "  [flat fallback]" if run.used_flat_fallback else ""
        print(
            f"    {mark}  {run.topic:<36} repairs={run.dag_repairs} "
            f"concepts={run.concept_count:<3} {detail}{note}"
        )
        if run.error:
            print(f"          error: {run.error}")

    print()
    print("-" * 72)
    triggered = failure_rate > 20.0
    if triggered:
        print(f"  TRIGGER MET: {failure_rate:.1f}% > 20%.")
        print("  ADR-008 says promote LLM_ROUTE_ARCHITECT to a stronger model and")
        print("  record the change in DECISIONS.md.")
    else:
        print(f"  Trigger NOT met: {failure_rate:.1f}% <= 20%.")
        print("  ADR-008 stands; the Architect stays on the free tier.")
    print()
    print(f"  Caveat worth stating: n={total}. At this sample size the 95% interval")
    print("  around the rate is roughly +/-25 points, so this decides the gate but")
    print("  does not pin the true rate. Re-run with --repeats to narrow it.")
    print("-" * 72)
    return 0


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topics", type=Path, help="file of newline-separated topics")
    parser.add_argument("--repeats", type=int, default=1, help="runs per topic")
    parser.add_argument("--route", help="override LLM_ROUTE_ARCHITECT for this run")
    parser.add_argument("--no-mcp", action="store_true", help="force ungrounded generation")
    parser.add_argument("--json", type=Path, dest="json_out", help="write the full record")
    args = parser.parse_args()

    if args.route:
        os.environ["LLM_ROUTE_ARCHITECT"] = args.route
    if args.no_mcp:
        os.environ["MCP_ENABLED"] = "false"

    from app.core.config import get_settings

    get_settings.cache_clear()
    settings = get_settings()

    provider = settings.llm_route_architect.split(":", 1)[0]
    key = {"groq": settings.groq_api_key, "openrouter": settings.openrouter_api_key}.get(
        provider, "stub"
    )
    if provider != "stub" and not key:
        print(
            f"LLM_ROUTE_ARCHITECT points at '{provider}' but {provider.upper()}_API_KEY is "
            "empty.\nThe gate measures a real model; there is nothing to measure without a "
            "key.\nSet one in .env, or pass --route stub:architect to check the harness "
            "itself.",
            file=sys.stderr,
        )
        return 2

    topics = (
        [
            line.strip()
            for line in args.topics.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        if args.topics
        else DEFAULT_TOPICS
    )

    from app.mcp import close_mcp_client, open_mcp_client

    mcp = await open_mcp_client()
    print(f"route={settings.llm_route_architect}  mcp={'up' if mcp.available else 'DOWN'}")
    if not mcp.available:
        print("  (curricula will be generated ungrounded; start mcp-server for the real path)")

    runs: list[Run] = []
    try:
        for repeat in range(args.repeats):
            for index, topic in enumerate(topics, start=1):
                label = f"[{repeat * len(topics) + index}/{len(topics) * args.repeats}]"
                print(f"{label} {topic} ... ", end="", flush=True)
                run = await measure_topic(topic)
                runs.append(run)
                print(
                    f"{'ok' if run.first_pass_valid else 'FAIL'} "
                    f"({run.seconds:.1f}s, {run.concept_count} concepts"
                    f"{', ' + ','.join(run.violations) if run.violations else ''})"
                )
    finally:
        await close_mcp_client()
        from app.llm.embeddings import close_embedder
        from app.llm.router import get_router

        await close_embedder()
        await get_router().aclose()

    if args.json_out:
        args.json_out.write_text(json.dumps([asdict(r) for r in runs], indent=2), encoding="utf-8")
        print(f"\nwrote {args.json_out}")

    return report(runs, settings.llm_route_architect)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
