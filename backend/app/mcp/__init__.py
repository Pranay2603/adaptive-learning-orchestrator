"""MCP client wiring.

The session is created once in FastAPI's ``lifespan`` and shared across
requests (ARCHITECTURE.md section 6). See :mod:`app.mcp.client` for why it is
owned by a dedicated task rather than by the lifespan's own exit stack.
"""

from app.mcp.client import (
    McpClient,
    close_mcp_client,
    get_mcp_client,
    open_mcp_client,
    set_mcp_client,
)

__all__ = [
    "McpClient",
    "close_mcp_client",
    "get_mcp_client",
    "open_mcp_client",
    "set_mcp_client",
]
