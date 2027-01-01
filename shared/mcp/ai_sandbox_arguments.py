"""Argument checks for the AI sandbox admin tools, run after their feature gates.

FastMCP checks required arguments and parses values before the tool body runs. A missing or
misspelled argument would then come back as pydantic text that quotes the whole call, and a
string such as ``"null"`` or a JSON document would be turned into a value. This guard sits in
front of the admin server's ``call_tool`` handler and acts only on the eight AI sandbox tool
names. Every other tool is delegated unchanged.

Order for these eight: both feature flags and freshness (the same gate the tool body uses),
then the declared-argument checks, then the raw string refusal. Messages name declared
parameters only and never echo a value.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import mcp.types as types
from mcp.server.fastmcp import FastMCP
from shared.mcp.tools import AdminTools

AI_SANDBOX_READ_TOOLS: frozenset[str] = frozenset(
    {
        "list_ai_sandbox_policies",
        "get_ai_sandbox_effective_policy",
        "list_ai_sandbox_machines",
        "list_ai_sandboxes",
        "search_ai_sandbox_audit",
    }
)
AI_SANDBOX_WRITE_TOOLS: frozenset[str] = frozenset(
    {"manage_ai_sandbox_policy", "revoke_ai_sandbox_machine", "stop_ai_sandbox"}
)
AI_SANDBOX_TOOLS: frozenset[str] = AI_SANDBOX_READ_TOOLS | AI_SANDBOX_WRITE_TOOLS

_UNKNOWN_ARGUMENT = "unknown argument"


_TYPE_PHRASES: dict[str, str] = {
    "string": "a string",
    "integer": "an integer",
    "boolean": "a boolean",
    "object": "an object",
}


def _declared_types(schema: dict[str, Any]) -> list[str]:
    """The advertised JSON types of a property, without ``null``."""
    declared = schema.get("type")
    types_ = declared if isinstance(declared, list) else [declared]
    return [str(t) for t in types_ if t != "null"]


def _expected_phrase(schema: dict[str, Any]) -> str:
    """How the advertised type reads in a message, for example ``an object``."""
    for declared in _declared_types(schema):
        if declared in _TYPE_PHRASES:
            return _TYPE_PHRASES[declared]
    return "a valid value"


def argument_error(schema: dict[str, Any], arguments: dict[str, Any]) -> str | None:
    """The first argument problem, as a fixed message, or ``None`` when the call is well formed.

    Checks run in this order: unknown names (reported without the name), missing required
    names (the declared name is safe to repeat), then any string sent for a parameter whose
    advertised type is not string. That last message names the declared type, for example
    ``document must be an object``, and never the value.
    """
    properties: dict[str, Any] = schema.get("properties", {})
    if any(key not in properties for key in arguments):
        return _UNKNOWN_ARGUMENT
    for key in schema.get("required", []):
        if key not in arguments:
            return f"{key} is required"
    for key, value in arguments.items():
        if isinstance(value, str) and "string" not in _declared_types(properties[key]):
            return f"{key} must be {_expected_phrase(properties[key])}"
    return None


def _error_result(name: str, message: str) -> types.CallToolResult:
    """An error result shaped like FastMCP's own tool-body errors."""
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"Error executing tool {name}: {message}")],
        isError=True,
    )


def install_ai_sandbox_argument_guard(mcp: FastMCP, tools: AdminTools) -> None:
    """Route ``tools/call`` for the eight AI sandbox tools through the gates and checks first.

    Re-registers the low-level handler with ``validate_input=False`` (as FastMCP does) so the
    wrapper sees the raw arguments, and delegates every other name to ``mcp.call_tool``.
    """
    delegate: Callable[[str, dict[str, Any]], Awaitable[Any]] = mcp.call_tool

    async def guarded(name: str, arguments: dict[str, Any]) -> Any:
        if name not in AI_SANDBOX_TOOLS:
            return await delegate(name, arguments)
        gate = tools._ai_sandbox_write if name in AI_SANDBOX_WRITE_TOOLS else tools._ai_sandbox_read
        try:
            gate()
        except Exception as exc:
            return _error_result(name, str(exc))
        tool = mcp._tool_manager.get_tool(name)
        if tool is None:  # pragma: no cover - registered in build_admin_server
            return await delegate(name, arguments)
        message = argument_error(tool.parameters, arguments)
        if message is not None:
            return _error_result(name, message)
        return await delegate(name, arguments)

    mcp._mcp_server.call_tool(validate_input=False)(guarded)
