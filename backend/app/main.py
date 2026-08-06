"""FastAPI application.

The lifespan owns two long-lived resources:

* the checkpointer's connection pool, opened once and shared -- opening one per
  request would exhaust Postgres and re-run the checkpointer's setup every time
* the LLM router's provider clients, closed on shutdown so the HTTP connection
  pools drain cleanly

Stage 2 adds the MCP client session here too (ADR-014): created in the
lifespan, shared across requests, never per-request.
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
from app.llm.router import get_router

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
    try:
        yield
    finally:
        logger.info("shutting down")
        tracing.flush()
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
        return {"status": "ok", "env": settings.app_env}

    app.include_router(sessions_routes.router)
    app.include_router(ws_routes.router)

    return app


app = create_app()
