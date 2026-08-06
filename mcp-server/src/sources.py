"""The curated documentation index.

``list_curated_sources`` answers "where does authoritative documentation for
this topic family live?" without a network call. That matters for three
reasons: it is the fastest path to grounding, it never rate-limits, and every
URL in here is already inside the allowlist by construction.

Matching is lexical and deliberately simple -- token overlap against a family's
keyword set, with a bonus for a keyword appearing as a whole word. A model
would be slower, non-reproducible, and no better at deciding that "asyncio"
means Python.

**When nothing matches** the result is marked ``fallback=True`` rather than
silently returning plausible-looking neighbours. A curriculum grounded in
unrelated documentation is worse than an honestly ungrounded one, and the
Architect needs to be able to tell the difference.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from src.schemas import CuratedSource, CuratedSourcesResult


@dataclass(frozen=True, slots=True)
class Family:
    """A topic family and where its documentation lives."""

    name: str
    #: Lowercased match terms. Multi-word terms are matched as substrings of
    #: the normalized topic; single words are matched as whole tokens.
    keywords: tuple[str, ...]
    sources: tuple[tuple[str, str, str], ...] = ()  # (url, title, description)
    #: Families that are usually worth including alongside this one. 'react'
    #: pulls in 'javascript' because a React curriculum needs both.
    related: tuple[str, ...] = field(default=())


FAMILIES: tuple[Family, ...] = (
    Family(
        name="python",
        keywords=(
            "python",
            "py",
            "cpython",
            "pip",
            "decorator",
            "decorators",
            "generator",
            "generators",
            "comprehension",
            "comprehensions",
            "closure",
            "closures",
            "gil",
            "dataclass",
            "dataclasses",
            "metaclass",
            "metaclasses",
            "iterator",
            "iterators",
            "context manager",
            "type hints",
            "typing",
        ),
        sources=(
            (
                "https://docs.python.org/3/tutorial/index.html",
                "The Python Tutorial",
                "Official introductory tour of the language, in teaching order.",
            ),
            (
                "https://docs.python.org/3/reference/index.html",
                "The Python Language Reference",
                "Precise semantics: scoping, execution model, data model.",
            ),
            (
                "https://docs.python.org/3/library/index.html",
                "The Python Standard Library",
                "Module-by-module reference for everything shipped with Python.",
            ),
            (
                "https://peps.python.org/pep-0008/",
                "PEP 8 - Style Guide for Python Code",
                "The conventions the ecosystem actually follows.",
            ),
        ),
    ),
    Family(
        name="python-async",
        keywords=(
            "asyncio",
            "async",
            "await",
            "coroutine",
            "coroutines",
            "event loop",
            "concurrency",
            "asynchronous",
        ),
        sources=(
            (
                "https://docs.python.org/3/library/asyncio.html",
                "asyncio - Asynchronous I/O",
                "Event loop, tasks, and the async/await execution model.",
            ),
            (
                "https://docs.python.org/3/library/asyncio-task.html",
                "Coroutines and Tasks",
                "How coroutines are scheduled, awaited, cancelled and gathered.",
            ),
        ),
        related=("python",),
    ),
    Family(
        name="javascript",
        keywords=(
            "javascript",
            "js",
            "ecmascript",
            "promise",
            "promises",
            "prototype",
            "prototypes",
            "closure",
            "closures",
            "dom",
            "es6",
            "esm",
            "node",
        ),
        sources=(
            (
                "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Guide",
                "JavaScript Guide - MDN",
                "Language guide from values and grammar through to modules.",
            ),
            (
                "https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference",
                "JavaScript Reference - MDN",
                "Built-in objects, operators, statements and their exact behaviour.",
            ),
        ),
    ),
    Family(
        name="typescript",
        keywords=(
            "typescript",
            "ts",
            "type narrowing",
            "generics",
            "structural typing",
            "tsconfig",
        ),
        sources=(
            (
                "https://www.typescriptlang.org/docs/handbook/intro.html",
                "The TypeScript Handbook",
                "Types, narrowing, generics and the module system.",
            ),
            (
                "https://www.typescriptlang.org/docs/handbook/2/everyday-types.html",
                "Everyday Types - TypeScript",
                "The type vocabulary most code is actually written in.",
            ),
        ),
        related=("javascript",),
    ),
    Family(
        name="react",
        keywords=(
            "react",
            "jsx",
            "hooks",
            "usestate",
            "useeffect",
            "usememo",
            "component",
            "components",
            "next.js",
            "nextjs",
        ),
        sources=(
            (
                "https://react.dev/learn",
                "Learn React",
                "State, effects, rendering and composition, in teaching order.",
            ),
            (
                "https://react.dev/reference/react",
                "React Reference",
                "Exact semantics of every hook and built-in component.",
            ),
        ),
        related=("javascript",),
    ),
    Family(
        name="web-platform",
        keywords=(
            "html",
            "css",
            "flexbox",
            "grid",
            "accessibility",
            "a11y",
            "aria",
            "dom",
            "browser",
            "web",
            "responsive",
            "selector",
            "selectors",
        ),
        sources=(
            (
                "https://developer.mozilla.org/en-US/docs/Web/CSS",
                "CSS - MDN",
                "Selectors, the cascade, layout, and every property.",
            ),
            (
                "https://developer.mozilla.org/en-US/docs/Web/HTML",
                "HTML - MDN",
                "Elements, semantics and document structure.",
            ),
            (
                "https://developer.mozilla.org/en-US/docs/Web/Accessibility/ARIA",
                "ARIA - MDN",
                "Accessible roles, states and properties.",
            ),
        ),
    ),
    Family(
        name="http",
        keywords=(
            "http",
            "https",
            "rest",
            "api",
            "cors",
            "cookie",
            "cookies",
            "caching",
            "status code",
            "tls",
            "websocket",
            "websockets",
        ),
        sources=(
            (
                "https://developer.mozilla.org/en-US/docs/Web/HTTP",
                "HTTP - MDN",
                "Methods, headers, status codes, caching and CORS.",
            ),
            (
                "https://www.rfc-editor.org/rfc/rfc9110.html",
                "RFC 9110 - HTTP Semantics",
                "The normative definition of HTTP semantics.",
            ),
        ),
    ),
    Family(
        name="nodejs",
        keywords=("node", "nodejs", "npm", "express", "commonjs", "streams", "libuv"),
        sources=(
            (
                "https://nodejs.org/docs/latest/api/",
                "Node.js API Documentation",
                "Modules, streams, the event loop and the standard library.",
            ),
            (
                "https://expressjs.com/en/guide/routing.html",
                "Express Routing Guide",
                "Routing, middleware and request handling in Express.",
            ),
        ),
        related=("javascript",),
    ),
    Family(
        name="postgresql",
        keywords=(
            "postgres",
            "postgresql",
            "psql",
            "pgvector",
            "index",
            "indexes",
            "indexing",
            "transaction",
            "transactions",
            "mvcc",
            "vacuum",
            "query planner",
            "explain",
        ),
        sources=(
            (
                "https://www.postgresql.org/docs/current/tutorial.html",
                "PostgreSQL Tutorial",
                "Tables, queries and the relational model, from the start.",
            ),
            (
                "https://www.postgresql.org/docs/current/indexes.html",
                "PostgreSQL Indexes",
                "Index types, when the planner uses them, and what they cost.",
            ),
            (
                "https://www.postgresql.org/docs/current/mvcc.html",
                "Concurrency Control",
                "MVCC, isolation levels and locking.",
            ),
        ),
        related=("sql",),
    ),
    Family(
        name="sql",
        keywords=(
            "sql",
            "join",
            "joins",
            "query",
            "queries",
            "database",
            "databases",
            "normalization",
            "relational",
            "window function",
            "cte",
            "sqlite",
        ),
        sources=(
            (
                "https://www.postgresql.org/docs/current/sql.html",
                "The SQL Language - PostgreSQL",
                "Syntax and semantics of SQL as implemented by PostgreSQL.",
            ),
            (
                "https://www.sqlite.org/lang.html",
                "SQLite Query Language",
                "A compact, complete SQL grammar reference.",
            ),
        ),
    ),
    Family(
        name="sqlalchemy",
        keywords=("sqlalchemy", "orm", "alembic", "session", "declarative"),
        sources=(
            (
                "https://docs.sqlalchemy.org/en/20/orm/quickstart.html",
                "SQLAlchemy ORM Quickstart",
                "Declarative models, sessions and the unit of work.",
            ),
            (
                "https://docs.sqlalchemy.org/en/20/orm/session_basics.html",
                "Session Basics - SQLAlchemy",
                "Identity map, flushing, and transaction boundaries.",
            ),
        ),
        related=("python", "sql"),
    ),
    Family(
        name="docker",
        keywords=(
            "docker",
            "container",
            "containers",
            "containerization",
            "dockerfile",
            "image",
            "images",
            "compose",
        ),
        sources=(
            (
                "https://docs.docker.com/get-started/docker-overview/",
                "Docker Overview",
                "Images, containers, layers and the daemon model.",
            ),
            (
                "https://docs.docker.com/build/building/best-practices/",
                "Dockerfile Best Practices",
                "Layer caching, build context and image size.",
            ),
        ),
    ),
    Family(
        name="kubernetes",
        keywords=("kubernetes", "k8s", "pod", "pods", "kubectl", "helm", "deployment"),
        sources=(
            (
                "https://kubernetes.io/docs/concepts/",
                "Kubernetes Concepts",
                "Pods, controllers, services and the declarative model.",
            ),
        ),
        related=("docker",),
    ),
    Family(
        name="git",
        keywords=(
            "git",
            "version control",
            "rebase",
            "merge",
            "branch",
            "branching",
            "commit",
            "github",
        ),
        sources=(
            (
                "https://git-scm.com/book/en/v2",
                "Pro Git",
                "The canonical book: objects, refs, branching and history rewriting.",
            ),
            (
                "https://git-scm.com/docs",
                "Git Reference Manual",
                "Exact behaviour of every porcelain and plumbing command.",
            ),
        ),
    ),
    Family(
        name="rust",
        keywords=("rust", "cargo", "borrow", "borrowing", "ownership", "lifetime", "lifetimes"),
        sources=(
            (
                "https://doc.rust-lang.org/book/",
                "The Rust Programming Language",
                "Ownership, borrowing, traits and error handling, in teaching order.",
            ),
            (
                "https://doc.rust-lang.org/std/",
                "Rust Standard Library",
                "Reference for std types and their guarantees.",
            ),
        ),
    ),
    Family(
        name="go",
        keywords=("go", "golang", "goroutine", "goroutines", "channel", "channels"),
        sources=(
            (
                "https://go.dev/doc/effective_go",
                "Effective Go",
                "Idiomatic Go: interfaces, concurrency, error handling.",
            ),
            (
                "https://go.dev/ref/spec",
                "The Go Programming Language Specification",
                "Normative language semantics.",
            ),
        ),
    ),
    Family(
        name="cpp",
        keywords=("c++", "cpp", "stl", "raii", "template", "templates", "move semantics"),
        sources=(
            (
                "https://en.cppreference.com/w/cpp",
                "C++ Reference",
                "Language and standard-library reference with version annotations.",
            ),
        ),
    ),
    Family(
        name="fastapi",
        keywords=("fastapi", "pydantic", "uvicorn", "starlette", "dependency injection"),
        sources=(
            (
                "https://fastapi.tiangolo.com/tutorial/",
                "FastAPI Tutorial",
                "Path operations, validation, dependencies and async handlers.",
            ),
            (
                "https://docs.pydantic.dev/latest/concepts/models/",
                "Pydantic Models",
                "Validation, serialisation and the v2 type system.",
            ),
        ),
        related=("python", "http"),
    ),
    Family(
        name="django",
        keywords=("django", "drf"),
        sources=(
            (
                "https://docs.djangoproject.com/en/stable/intro/tutorial01/",
                "Django Tutorial",
                "Models, views, templates and the request cycle.",
            ),
            (
                "https://docs.djangoproject.com/en/stable/topics/db/models/",
                "Django Models",
                "ORM fields, relations, migrations and querysets.",
            ),
        ),
        related=("python", "sql"),
    ),
    Family(
        name="flask",
        keywords=("flask", "jinja", "werkzeug", "blueprint", "blueprints"),
        sources=(
            (
                "https://flask.palletsprojects.com/en/stable/quickstart/",
                "Flask Quickstart",
                "Routing, templates, request context and blueprints.",
            ),
        ),
        related=("python", "http"),
    ),
    Family(
        name="redis",
        keywords=("redis", "cache", "caching", "pub/sub", "key-value"),
        sources=(
            (
                "https://redis.io/docs/latest/develop/",
                "Redis Developer Documentation",
                "Data types, expiry, persistence and access patterns.",
            ),
        ),
    ),
    Family(
        name="kafka",
        keywords=("kafka", "streaming", "event streaming", "broker", "partition", "partitions"),
        sources=(
            (
                "https://kafka.apache.org/documentation/",
                "Apache Kafka Documentation",
                "Topics, partitions, consumer groups and delivery semantics.",
            ),
        ),
    ),
    Family(
        name="graphql",
        keywords=("graphql", "schema", "resolver", "resolvers", "apollo"),
        sources=(
            (
                "https://graphql.org/learn/",
                "Introduction to GraphQL",
                "Schemas, types, queries, mutations and execution.",
            ),
        ),
        related=("http",),
    ),
    Family(
        name="data-science",
        keywords=(
            "numpy",
            "pandas",
            "dataframe",
            "dataframes",
            "array",
            "arrays",
            "vectorization",
            "data analysis",
        ),
        sources=(
            (
                "https://numpy.org/doc/stable/user/absolute_beginners.html",
                "NumPy: the absolute basics",
                "ndarray, shapes, broadcasting and vectorised operations.",
            ),
            (
                "https://pandas.pydata.org/docs/user_guide/index.html",
                "pandas User Guide",
                "Indexing, grouping, joining and reshaping tabular data.",
            ),
        ),
        related=("python",),
    ),
    Family(
        name="machine-learning",
        keywords=(
            "machine learning",
            "ml",
            "scikit-learn",
            "sklearn",
            "regression",
            "classification",
            "clustering",
            "overfitting",
            "cross-validation",
            "feature engineering",
        ),
        sources=(
            (
                "https://scikit-learn.org/stable/user_guide.html",
                "scikit-learn User Guide",
                "Estimators, model selection, metrics and preprocessing.",
            ),
            (
                "https://scikit-learn.org/stable/common_pitfalls.html",
                "Common Pitfalls and Recommended Practices",
                "Leakage, improper validation and how to avoid both.",
            ),
        ),
        related=("data-science",),
    ),
    Family(
        name="testing",
        keywords=("pytest", "testing", "unit test", "fixture", "fixtures", "mocking", "tdd"),
        sources=(
            (
                "https://docs.pytest.org/en/stable/getting-started.html",
                "pytest: Get Started",
                "Test discovery, assertions and the fixture model.",
            ),
            (
                "https://docs.pytest.org/en/stable/how-to/fixtures.html",
                "How to use fixtures",
                "Scopes, dependency injection and teardown.",
            ),
        ),
        related=("python",),
    ),
    Family(
        name="vue",
        keywords=("vue", "vuejs", "composition api", "pinia"),
        sources=(
            (
                "https://vuejs.org/guide/introduction.html",
                "Vue.js Guide",
                "Reactivity, components and the composition API.",
            ),
        ),
        related=("javascript",),
    ),
    Family(
        name="tailwind",
        keywords=("tailwind", "tailwindcss", "utility css"),
        sources=(
            (
                "https://tailwindcss.com/docs",
                "Tailwind CSS Documentation",
                "Utility classes, theming and responsive design.",
            ),
        ),
        related=("web-platform",),
    ),
    Family(
        name="linux",
        keywords=(
            "linux",
            "bash",
            "shell",
            "unix",
            "posix",
            "process",
            "processes",
            "signal",
            "signals",
            "filesystem",
            "permissions",
        ),
        sources=(
            (
                "https://man7.org/linux/man-pages/dir_section_2.html",
                "Linux System Calls",
                "Section 2 manual pages: the kernel interface.",
            ),
            (
                "https://man7.org/linux/man-pages/man7/credentials.7.html",
                "credentials(7)",
                "Process and user credentials, the basis of Unix permissions.",
            ),
        ),
    ),
    Family(
        name="terraform",
        keywords=("terraform", "infrastructure as code", "iac", "hcl", "provisioning"),
        sources=(
            (
                "https://developer.hashicorp.com/terraform/docs",
                "Terraform Documentation",
                "Configuration language, state, providers and modules.",
            ),
        ),
    ),
)

FAMILIES_BY_NAME: dict[str, Family] = {f.name: f for f in FAMILIES}

#: Returned, marked ``fallback=True``, when nothing in the index matches. These
#: are broad enough to be defensible for an unknown topic and are never
#: presented as a real match.
_FALLBACK_FAMILIES = ("http", "linux", "git")

_TOKEN = re.compile(r"[a-z0-9+#.]+")


def normalize(text: str) -> str:
    return " ".join(_TOKEN.findall(text.lower()))


def tokenize(text: str) -> set[str]:
    return set(_TOKEN.findall(text.lower()))


def score_family(family: Family, topic: str) -> float:
    """How well ``family`` matches ``topic``, in 0..1.

    Whole-token hits count more than substring hits, so "gone" does not match
    "go" and "description" does not match "script".
    """
    normalized = normalize(topic)
    tokens = tokenize(topic)
    if not tokens:
        return 0.0

    hits = 0.0
    for keyword in family.keywords:
        # Multi-word keywords ("event loop") can only match as a substring of
        # the normalized topic. Single words must match a whole token, or "go"
        # matches "going" and "ts" matches "tests".
        if " " in keyword or "-" in keyword:
            if keyword in normalized:
                hits += 1.5
        elif keyword in tokens:
            hits += 1.0

    if not hits:
        return 0.0
    # Saturating rather than linear: three keyword hits is a confident match and
    # a fourth should not push a broad family past a precise one.
    return min(1.0, hits / 3.0)


def match_families(topic: str, *, limit: int = 3) -> list[tuple[Family, float]]:
    """Rank families against a topic, pulling in related families behind them."""
    scored = [(f, score_family(f, topic)) for f in FAMILIES]
    matched = sorted(
        ((f, s) for f, s in scored if s > 0.0),
        key=lambda pair: (-pair[1], pair[0].name),
    )
    if not matched:
        return []

    chosen: dict[str, tuple[Family, float]] = {}
    for family, relevance in matched[:limit]:
        chosen[family.name] = (family, relevance)

    # Related families ride along at reduced relevance: a React curriculum needs
    # JavaScript sources, but they are supporting material, not the match.
    for family, relevance in list(chosen.values()):
        for related_name in family.related:
            if related_name in chosen:
                continue
            related = FAMILIES_BY_NAME.get(related_name)
            if related is not None:
                chosen[related_name] = (related, round(relevance * 0.5, 3))

    return sorted(chosen.values(), key=lambda pair: (-pair[1], pair[0].name))


def list_curated_sources(topic: str, *, limit: int = 8) -> CuratedSourcesResult:
    """Known-good documentation roots for a topic family."""
    cleaned = topic.strip()
    if not cleaned:
        return CuratedSourcesResult(
            ok=False, topic=topic, reason="topic must not be empty", fallback=False
        )

    matches = match_families(cleaned)
    fallback = not matches
    if fallback:
        matches = [
            (FAMILIES_BY_NAME[name], 0.0) for name in _FALLBACK_FAMILIES if name in FAMILIES_BY_NAME
        ]

    sources: list[CuratedSource] = []
    for family, relevance in matches:
        for url, title, description in family.sources:
            sources.append(
                CuratedSource(
                    url=url,
                    title=title,
                    family=family.name,
                    description=description,
                    relevance=relevance,
                )
            )

    return CuratedSourcesResult(
        ok=True,
        topic=cleaned,
        sources=sources[:limit],
        fallback=fallback,
        reason=(
            "no curated family matched; these are general fallbacks and should not be "
            "treated as topic-specific grounding"
            if fallback
            else ""
        ),
    )
