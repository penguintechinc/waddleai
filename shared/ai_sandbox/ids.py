"""Well-formed sandbox ids. Shared so the HTTP API and MCP refuse the same values."""

from __future__ import annotations

import re

_SANDBOX_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}")


def sandbox_id_ok(value: object) -> bool:
    """True when ``value`` is a well-formed sandbox id: lowercase, dotted or dashed, path-safe."""
    return type(value) is str and _SANDBOX_ID_RE.fullmatch(value) is not None
