"""The MCP surface. Thin: the work is in core.py, and no SQL here."""

import inspect
import os
from typing import Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from agent_memory import __version__, core
from agent_memory.store import StoreError

Kind = Literal[core.KINDS]


def remember(
    key: str,
    kind: Kind,
    title: str,
    body: str,
    supersedes: int | None = None,
    agent: str | None = None,
    commit: str | None = None,
    scope: str = "auto",
) -> dict[str, Any]:
    return _call(
        core.remember, key=key, kind=kind, title=title, body=body, supersedes=supersedes,
        agent=agent, commit=commit, scope=scope,
    )


def recall(
    id: int | None = None,
    query: str | None = None,
    key_prefix: str | None = None,
    kind: Kind | None = None,
    scope: str = "auto",
    limit: int = core.MAX_LINES,
    include_retired: bool = False,
    key: str | None = None,
) -> dict[str, Any]:
    return _call(
        core.recall, id=id, query=query, key_prefix=key_prefix, kind=kind, scope=scope,
        limit=limit, include_retired=include_retired, key=key,
    )


def forget(
    id: int, reason: str | None = None, agent: str | None = None, scope: str = "auto"
) -> dict[str, Any]:
    return _call(core.forget, id=id, reason=reason, agent=agent, scope=scope)


def _call(tool, **arguments):
    # The client starts the server in the project folder, and that folder decides the scope.
    try:
        return tool(os.getcwd(), **arguments)
    except StoreError as error:
        # The SDK hides the text of any other exception, and these messages are for the agent.
        raise ToolError(str(error)) from error


def build_server():
    server = MCPServer(name="agent-memory", version=__version__, log_level="WARNING")
    for tool in (remember, recall, forget):
        description = inspect.getdoc(getattr(core, tool.__name__))
        # Text only. A structured copy would send every note twice.
        server.tool(description=description, structured_output=False)(tool)
    return server
