"""Unified dormant-when-idle Connive Swarm MCP server (`connive mcp-bridge`)."""

from .clients import BoardClient, GiteaClient, MattermostClient
from .notices import NoticeInjector
from .server import SwarmBridgeServer, load_session, serve_stdio

__all__ = [
    "BoardClient",
    "GiteaClient",
    "MattermostClient",
    "NoticeInjector",
    "SwarmBridgeServer",
    "load_session",
    "serve_stdio",
]
