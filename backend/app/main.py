"""FastAPI application.

The lifespan owns three long-lived resources:

* the checkpointer's connection pool, opened once and shared -- opening one per
  request would exhaust Postgres and re-run the checkpointer's setup every time
* the MCP client session (ADR-014), shared across requests; per-request would be
  a connection storm against a server whose job is to fetch web pages
* the LLM router's provider clients, closed on shutdown so the HTTP connection
  pools drain cleanly

Startup ordering encodes ADR-011. The checkpointer is required -- without it
nothing is resumable and the process should not pretend to be up. The MCP client
is not: it starts, and if the curriculum-content server is down the app comes up
anyway and curricula are generated ungrounded and marked degraded.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import sessions as sessions_routes
from app.api.routes import ws as ws_routes
from app.core.config import get_settings
from app.core.exceptions import AloError
from app.core.logging import configure_logging, get_logger, log_exception
from app.core.runtime import configure_event_loop_policy
from app.db.session import dispose_engine
from app.graph.checkpointer import close_checkpointer, open_checkpointer
from app.llm import tracing
from app.llm.embeddings import close_embedder
from app.llm.router import get_router
from app.mcp import close_mcp_client, open_mcp_client

# Applied at import time so it takes effect before uvicorn builds its loop when
# the app is started via `python -m app`. psycopg's async mode cannot run on
# the Windows default ProactorEventLoop.
configure_event_loop_policy()

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    settings = get_settings()
    logger.info(
        "starting",
        env=settings.app_env,
        tracing=settings.tracing_enabled,
        turn_budget=settings.session_turn_budget,
    )

    await open_checkpointer()
    mcp = await open_mcp_client()
    logger.info("started", mcp_available=mcp.available, mcp_url=mcp.url)
    try:
        yield
    finally:
        logger.info("shutting down")
        tracing.flush()
        await close_mcp_client()
        await close_embedder()
        await get_router().aclose()
        await close_checkpointer()
        await dispose_engine()


def create_app() -> FastAPI:
    settings = get_settings()

    app = FastAPI(
        title="adaptive-learning-orchestrator",
        version="0.1.0",
        summary="Multi-agent adaptive tutoring backend",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(AloError)
    async def handle_alo_error(request: Request, exc: AloError) -> JSONResponse:
        """Render our exception hierarchy as a consistent error body.

        ``code`` is stable and machine-readable, so clients branch on it rather
        than on message text.
        """
        log_exception(logger, exc, path=request.url.path)
        return JSONResponse(status_code=exc.http_status, content=exc.to_dict())

    @app.get("/health", tags=["meta"])
    async def health() -> dict[str, Any]:
        """Liveness, plus whether grounding is currently possible.

        ``mcp_available: false`` is not unhealthy -- it is the degraded path
        (ADR-011) and it means new curricula will be generated ungrounded. It
        is reported because a silently ungrounded curriculum is the failure
        this project most wants to avoid.
        """
        from app.mcp import get_mcp_client

        return {
            "status": "ok",
            "env": settings.app_env,
            "mcp_available": get_mcp_client().available,
        }

    app.include_router(sessions_routes.router)
    app.include_router(ws_routes.router)

    return app


app = create_app()
