"""Structured logging.

Console-rendered and human-readable locally; JSON everywhere else, because the
hosted instance in M7 ships logs to something that parses them.

Three things are worth knowing:

* ``structlog`` and the stdlib ``logging`` module share one pipeline, so
  uvicorn's and SQLAlchemy's records come out in the same shape as ours instead
  of interleaving two formats.
* Context is bound to :mod:`contextvars`, so a ``session_id`` bound once at the
  top of a WebSocket handler appears on every line emitted anywhere beneath it,
  including inside graph nodes, without being threaded through call signatures.
* :func:`log_exception` renders :class:`~app.core.exceptions.AloError` context
  as real fields rather than flattening it into the message string.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog
from structlog.types import EventDict, Processor

from app.core.config import get_settings
from app.core.exceptions import AloError

_configured = False


def _drop_color_message(_: object, __: str, event_dict: EventDict) -> EventDict:
    """uvicorn duplicates its message into ``color_message``. Drop the copy."""
    event_dict.pop("color_message", None)
    return event_dict


def configure_logging(*, level: str | None = None, force_json: bool | None = None) -> None:
    """Install the logging pipeline. Idempotent; safe to call from tests."""
    global _configured

    settings = get_settings()
    log_level = (level or settings.log_level).upper()
    as_json = force_json if force_json is not None else not settings.is_local

    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        _drop_color_message,
    ]

    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if as_json
        else structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    )

    structlog.configure(
        processors=[
            *shared,
            # Exception rendering differs between the two sinks: JSON wants a
            # string field, the console wants a formatted traceback.
            structlog.processors.format_exc_info if as_json else structlog.dev.set_exc_info,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    # Replace rather than append, so repeated calls do not double every line.
    root.handlers = [handler]
    root.setLevel(log_level)

    # uvicorn installs its own handlers; strip them so records propagate into
    # ours instead of being printed twice in two different formats.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers = []
        logger.propagate = True

    # Noisy at DEBUG and rarely what we are actually debugging.
    logging.getLogger("sqlalchemy.engine").setLevel(
        logging.INFO if settings.db_echo else logging.WARNING
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)

    _configured = True


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound logger, configuring the pipeline on first use."""
    if not _configured:
        configure_logging()
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger


def bind_context(**kwargs: Any) -> None:
    """Bind fields onto every subsequent log line in this async task."""
    structlog.contextvars.bind_contextvars(**kwargs)


def clear_context() -> None:
    structlog.contextvars.clear_contextvars()


@contextmanager
def log_context(**kwargs: Any) -> Iterator[None]:
    """Scoped :func:`bind_context`, restoring the previous values on exit."""
    tokens = structlog.contextvars.bind_contextvars(**kwargs)
    try:
        yield
    finally:
        structlog.contextvars.reset_contextvars(**tokens)


def log_exception(
    logger: structlog.stdlib.BoundLogger,
    exc: Exception,
    /,
    message: str | None = None,
    **extra: Any,
) -> None:
    """Log an exception with an :class:`AloError`'s structured context expanded.

    Keeping ``code`` and ``degradable`` as fields is what makes degradation
    countable later -- the M2/M3 resume numbers come from querying these, not
    from grepping message text.
    """
    fields: dict[str, Any] = dict(extra)
    if isinstance(exc, AloError):
        fields.setdefault("error_code", exc.code)
        fields.setdefault("degradable", exc.degradable)
        fields.update(exc.context)
        text = message or exc.message
    else:
        fields.setdefault("error_code", "unhandled")
        fields.setdefault("error_type", type(exc).__name__)
        text = message or str(exc)

    logger.error(text, exc_info=exc, **fields)
