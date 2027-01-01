"""Which policy fields a set of layers leaves unset. Pure, shared by the HTTP API and MCP."""

from __future__ import annotations

from collections.abc import Sequence

from shared.ai_sandbox.document import SandboxPolicy

#: Dotted name of each settable policy field, with its attribute on ``SandboxPolicy``.
FIELD_PATHS: tuple[tuple[str, str], ...] = (
    ("network.endpoints", "endpoints"),
    ("filesystem.read_only", "read_only"),
    ("filesystem.read_write", "read_write"),
    ("filesystem.deny", "deny"),
    ("env.pass_through", "env_pass_through"),
    ("credentials", "credentials"),
    ("mcp_servers", "mcp_servers"),
    ("resources.cpus", "cpus"),
    ("resources.mem_mib", "mem_mib"),
    ("resources.pids_max", "pids_max"),
    ("resources.nofile", "nofile"),
)


def is_unset(value: object, attr: str) -> bool:
    """True when a layer does not set a field. An empty ``deny`` tuple is the unset default."""
    if attr == "deny":
        return not value
    return value is None


def unset_fields(layers: Sequence[SandboxPolicy]) -> list[str]:
    """Sorted dotted names of the fields that none of ``layers`` sets.

    Callers pass the global and org layers only, so a field that only a team layer sets is
    still reported as unset at the org level.
    """
    names = [
        dotted
        for dotted, attr in FIELD_PATHS
        if all(is_unset(getattr(layer, attr), attr) for layer in layers)
    ]
    return sorted(names)
