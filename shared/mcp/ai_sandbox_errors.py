"""Errors the AI sandbox admin adapter raises, and the driver conflict test.

Messages name the scope or field and never carry a document, a hash or driver text.
"""

from __future__ import annotations

from shared.ai_sandbox import MAX_ERROR_FIELD_CHARS, is_expected_conflict

__all__ = [
    "AiSandboxConflictError",
    "AiSandboxNotFoundError",
    "AiSandboxStoredPolicyError",
    "is_expected_conflict",
]


class AiSandboxNotFoundError(LookupError):
    """The named organisation, team, machine, sandbox or policy does not exist."""


class AiSandboxConflictError(RuntimeError):
    """A write cannot apply: a stale revision, a stopped or revoked target, or a race."""


class AiSandboxStoredPolicyError(RuntimeError):
    """A stored policy no longer parses. The layer is never skipped, so the read fails."""

    def __init__(self, scope_key: str, path: str) -> None:
        """Name the stored scope and the field path, never the value."""
        self.path = path[:MAX_ERROR_FIELD_CHARS]
        super().__init__(f"stored ai sandbox policy {scope_key} is invalid at {self.path}")
        self.scope_key = scope_key
