"""Server entry point: ``python -m app``.

Preferred over invoking uvicorn directly, and on Windows it is not optional.

uvicorn selects its event loop with an explicit ``loop_factory`` that returns
``ProactorEventLoop`` on Windows, ignoring whatever policy the process has
installed. psycopg's async mode cannot run on that loop, so both the
checkpointer pool and the SQLAlchemy engine fail to connect -- and they fail as
a pool timeout, which points nowhere near the real cause.

So the server is built and run here instead of handed to ``uvicorn.run``:
constructing ``Server`` and awaiting ``serve()`` inside our own
``asyncio.run`` keeps the loop we chose. The ``--reload`` path is left to
uvicorn, which runs the worker in a subprocess and already picks a selector
loop for it.

    uv run python -m app                # serve
    uv run python -m app --reload       # serve with autoreload
"""

from __future__ import annotations

import argparse
import asyncio

import uvicorn

from app.core.config import get_settings
from app.core.runtime import configure_event_loop_policy


def serve(host: str, port: int, *, reload: bool = False) -> None:
    configure_event_loop_policy()

    if reload:
        # Reload runs the app in a subprocess, for which uvicorn already
        # chooses a selector loop.
        uvicorn.run("app.main:app", host=host, port=port, reload=True, log_config=None)
        return

    config = uvicorn.Config(
        "app.main:app",
        host=host,
        port=port,
        # Our structlog pipeline owns the handlers; uvicorn's own config would
        # replace them and print half the lines in a different format.
        log_config=None,
    )
    asyncio.run(uvicorn.Server(config).serve())


def main() -> None:
    settings = get_settings()

    parser = argparse.ArgumentParser(prog="python -m app")
    parser.add_argument("--host", default=settings.api_host)
    parser.add_argument("--port", type=int, default=settings.api_port)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()

    serve(args.host, args.port, reload=args.reload)


if __name__ == "__main__":
    main()
