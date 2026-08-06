"""The curriculum-content MCP server (ADR-014).

Standalone process. Imports nothing from ``backend/`` by design -- it is meant
to be runnable, and attachable to any MCP client, on its own.
"""
