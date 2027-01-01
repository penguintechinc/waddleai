"""Database adapter for the AI sandbox MCP admin tools.

The class is the union of two responsibilities: ``ai_sandbox_reads`` answers the five read
tools and ``ai_sandbox_writes`` runs the three write tools, each with its audit row. Every query
is SQLAlchemy Core with bound parameters, so the same code runs on PostgreSQL, MariaDB/MySQL and
SQLite. Sync bodies run in a thread.
"""

from __future__ import annotations

from typing import Any

from shared.mcp.ai_sandbox_reads import AiSandboxReadsMixin
from shared.mcp.ai_sandbox_writes import AiSandboxWritesMixin


class DbAiSandboxAdminService(AiSandboxReadsMixin, AiSandboxWritesMixin):
    """Reads and writes the AI sandbox tables for the MCP admin tools."""

    def __init__(self, db: Any) -> None:
        """Bind to the database engine behind ``db``."""
        super().__init__(db)
