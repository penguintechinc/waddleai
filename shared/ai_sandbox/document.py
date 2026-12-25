"""Stored sandbox policy document: parsing, validation, and the effective rendering.

A stored document is untrusted input. :func:`parse_policy` validates every field,
rejects unknown keys at every level, and returns a canonical :class:`SandboxPolicy`
in which ``None`` means "not set at this scope" (inherit). :func:`effective_document`
renders the result for gshell; its output is never parsed again because it carries
the non-configurable gVisor safety switches.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

#: Maximum size of the canonical JSON form of a stored document.
MAX_DOCUMENT_BYTES = 256 * 1024

#: Resource defaults applied by :func:`effective_document` when a field is unset.
RESOURCE_DEFAULTS: Mapping[str, int] = {
    "cpus": 4,
    "mem_mib": 4096,
    "pids_max": 1024,
    "nofile": 65536,
}

_TOP_LEVEL_KEYS = frozenset(
    {"version", "network", "filesystem", "env", "credentials", "mcp_servers", "resources"}
)
_NETWORK_KEYS = frozenset({"endpoints"})
_ENDPOINT_KEYS = frozenset({"host", "port", "binaries", "allow_private"})
_FILESYSTEM_KEYS = frozenset({"read_only", "read_write", "deny"})
_ENV_KEYS = frozenset({"pass_through"})
_RESOURCE_KEYS = frozenset(RESOURCE_DEFAULTS)

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"^(?:\*\.)?{_HOST_LABEL}(?:\.{_HOST_LABEL})*$")


class PolicyError(ValueError):
    """A stored policy document is invalid.

    ``path`` is the dotted location of the offending value, such as
    ``"network.endpoints[0].port"``. It is empty for document-wide failures.
    """

    def __init__(self, path: str, message: str) -> None:
        """Build an error for ``path`` with a human-readable ``message``."""
        super().__init__(f"{path}: {message}" if path else message)
        self.path = path


@dataclass(slots=True, frozen=True)
class Endpoint:
    """One network destination. An empty ``binaries`` tuple means any program."""

    host: str
    port: int
    binaries: tuple[str, ...]
    allow_private: bool


@dataclass(slots=True, frozen=True)
class SandboxPolicy:
    """A canonical policy layer. ``None`` means the field is not set at this scope."""

    endpoints: tuple[Endpoint, ...] | None = None
    read_only: tuple[str, ...] | None = None
    read_write: tuple[str, ...] | None = None
    deny: tuple[str, ...] = ()
    env_pass_through: tuple[str, ...] | None = None
    credentials: tuple[str, ...] | None = None
    mcp_servers: tuple[str, ...] | None = None
    cpus: int | None = None
    mem_mib: int | None = None
    pids_max: int | None = None
    nofile: int | None = None


def _join(prefix: str, key: str) -> str:
    """Append a mapping key to a dotted path."""
    return f"{prefix}.{key}" if prefix else key


def _index(prefix: str, i: int) -> str:
    """Append a list index to a dotted path."""
    return f"{prefix}[{i}]"


def _mapping(value: object, path: str, allowed: frozenset[str]) -> dict[str, Any]:
    """Require a JSON object whose keys are all in ``allowed``."""
    if not isinstance(value, dict):
        raise PolicyError(path, "must be an object")
    for key in value:
        if not isinstance(key, str):
            raise PolicyError(path, "keys must be strings")
        if key not in allowed:
            raise PolicyError(_join(path, key), "unknown key")
    return value


def _list(value: object, path: str) -> list[Any]:
    """Require a JSON array."""
    if not isinstance(value, list):
        raise PolicyError(path, "must be a list")
    return value


def _string(value: object, path: str) -> str:
    """Require a string."""
    if not isinstance(value, str):
        raise PolicyError(path, "must be a string")
    return value


def _int(value: object, path: str) -> int:
    """Require a positive integer. ``bool`` is rejected even though it subclasses ``int``."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError(path, "must be an integer")
    if value < 1:
        raise PolicyError(path, "must be at least 1")
    return value


def _bool(value: object, path: str) -> bool:
    """Require a JSON boolean."""
    if not isinstance(value, bool):
        raise PolicyError(path, "must be a boolean")
    return value


def _name(value: object, path: str) -> str:
    """Require a secret or MCP server name."""
    text = _string(value, path)
    if not _NAME_RE.match(text):
        raise PolicyError(path, "invalid name")
    return text


def _env_name(value: object, path: str) -> str:
    """Require an environment variable name."""
    text = _string(value, path)
    if not _ENV_NAME_RE.match(text):
        raise PolicyError(path, "invalid environment variable name")
    return text


def _host(value: object, path: str) -> str:
    """Normalise and validate a host or ``*.`` wildcard host."""
    text = _string(value, path).lower()
    if text.endswith("."):
        text = text[:-1]
    if not _HOST_RE.match(text):
        raise PolicyError(path, "invalid host")
    return text


def _port(value: object, path: str) -> int:
    """Require a TCP port in 1..65535."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError(path, "must be an integer")
    if not 1 <= value <= 65535:
        raise PolicyError(path, "must be between 1 and 65535")
    return value


def _segments_ok(rest: str, path: str) -> None:
    """Reject empty, ``.`` and ``..`` path segments."""
    if not rest:
        return
    for segment in rest.split("/"):
        if segment in ("", ".", ".."):
            raise PolicyError(path, "path segments must be non-empty and not '.' or '..'")


def _absolute_path(value: object, path: str) -> str:
    """Require an absolute filesystem path, normalised to drop one trailing slash."""
    text = _string(value, path)
    if not text.startswith("/") or "\x00" in text:
        raise PolicyError(path, "must be an absolute path")
    if len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    _segments_ok(text[1:], path)
    return text


def _sandbox_path(value: object, path: str) -> str:
    """Require an absolute path or a ``~/`` path, normalised as in :func:`_absolute_path`."""
    text = _string(value, path)
    if "\x00" in text:
        raise PolicyError(path, "must not contain NUL")
    if text.startswith("~/"):
        if len(text) > 2 and text.endswith("/"):
            text = text[:-1]
        _segments_ok(text[2:], path)
        return text
    if text.startswith("/"):
        return _absolute_path(text, path)
    raise PolicyError(path, "must be absolute or start with ~/")


def _string_list(value: object, path: str, item: Any) -> tuple[str, ...]:
    """Validate each element with ``item`` and return a sorted, de-duplicated tuple."""
    items = _list(value, path)
    return tuple(sorted({item(v, _index(path, i)) for i, v in enumerate(items)}))


def _endpoint(value: object, path: str) -> Endpoint:
    """Validate one network endpoint."""
    doc = _mapping(value, path, _ENDPOINT_KEYS)
    if "host" not in doc:
        raise PolicyError(_join(path, "host"), "is required")
    if "port" not in doc:
        raise PolicyError(_join(path, "port"), "is required")
    binaries: tuple[str, ...] = ()
    if "binaries" in doc:
        binaries = _string_list(doc["binaries"], _join(path, "binaries"), _absolute_path)
    private = False
    if "allow_private" in doc:
        private = _bool(doc["allow_private"], _join(path, "allow_private"))
    return Endpoint(
        host=_host(doc["host"], _join(path, "host")),
        port=_port(doc["port"], _join(path, "port")),
        binaries=binaries,
        allow_private=private,
    )


def _endpoints(value: object, path: str) -> tuple[Endpoint, ...]:
    """Validate the endpoint list and return it in canonical order without duplicates."""
    items = _list(value, path)
    parsed = {_endpoint(v, _index(path, i)) for i, v in enumerate(items)}
    return canonical_endpoints(parsed)


def canonical_endpoints(endpoints: set[Endpoint] | list[Endpoint]) -> tuple[Endpoint, ...]:
    """Return endpoints de-duplicated and sorted by (host, port, binaries, allow_private)."""
    unique = set(endpoints)
    return tuple(sorted(unique, key=lambda e: (e.host, e.port, e.binaries, e.allow_private)))


def _network(value: object, path: str) -> tuple[Endpoint, ...] | None:
    """Validate the ``network`` section and return its endpoints if set."""
    doc = _mapping(value, path, _NETWORK_KEYS)
    if "endpoints" not in doc:
        return None
    return _endpoints(doc["endpoints"], _join(path, "endpoints"))


def _filesystem(
    value: object, path: str
) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None, tuple[str, ...]]:
    """Validate the ``filesystem`` section: read_only, read_write, and deny."""
    doc = _mapping(value, path, _FILESYSTEM_KEYS)
    read_only = read_write = None
    deny: tuple[str, ...] = ()
    if "read_only" in doc:
        read_only = _string_list(doc["read_only"], _join(path, "read_only"), _sandbox_path)
    if "read_write" in doc:
        read_write = _string_list(doc["read_write"], _join(path, "read_write"), _sandbox_path)
    if "deny" in doc:
        deny = _string_list(doc["deny"], _join(path, "deny"), _sandbox_path)
    return read_only, read_write, deny


def _env(value: object, path: str) -> tuple[str, ...] | None:
    """Validate the ``env`` section and return ``pass_through`` if set."""
    doc = _mapping(value, path, _ENV_KEYS)
    if "pass_through" not in doc:
        return None
    return _string_list(doc["pass_through"], _join(path, "pass_through"), _env_name)


def _resources(value: object, path: str) -> dict[str, int]:
    """Validate the ``resources`` section and return the fields that are set."""
    doc = _mapping(value, path, _RESOURCE_KEYS)
    return {key: _int(doc[key], _join(path, key)) for key in RESOURCE_DEFAULTS if key in doc}


def parse_policy(document: object) -> SandboxPolicy:
    """Validate a stored policy document and return its canonical form.

    Raises:
        PolicyError: if the document is oversized, not JSON-serialisable, or invalid.
            The error names the offending field path.
    """
    try:
        encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PolicyError("", "document must be JSON-serialisable") from exc
    if len(encoded.encode("utf-8")) > MAX_DOCUMENT_BYTES:
        raise PolicyError("", "document exceeds 256 KiB")

    doc = _mapping(document, "", _TOP_LEVEL_KEYS)
    if "version" not in doc:
        raise PolicyError("version", "is required")
    if isinstance(doc["version"], bool) or doc["version"] != 1:
        raise PolicyError("version", "must be 1")

    endpoints = None
    if "network" in doc:
        endpoints = _network(doc["network"], "network")
    read_only = read_write = None
    deny: tuple[str, ...] = ()
    if "filesystem" in doc:
        read_only, read_write, deny = _filesystem(doc["filesystem"], "filesystem")
    env_pass = _env(doc["env"], "env") if "env" in doc else None
    credentials = None
    if "credentials" in doc:
        credentials = _string_list(doc["credentials"], "credentials", _name)
    mcp_servers = None
    if "mcp_servers" in doc:
        mcp_servers = _string_list(doc["mcp_servers"], "mcp_servers", _name)
    res = _resources(doc["resources"], "resources") if "resources" in doc else {}

    return SandboxPolicy(
        endpoints=endpoints,
        read_only=read_only,
        read_write=read_write,
        deny=deny,
        env_pass_through=env_pass,
        credentials=credentials,
        mcp_servers=mcp_servers,
        cpus=res.get("cpus"),
        mem_mib=res.get("mem_mib"),
        pids_max=res.get("pids_max"),
        nofile=res.get("nofile"),
    )


def _sorted_or_empty(values: tuple[str, ...] | None) -> list[str]:
    """Render an optional list as a sorted, de-duplicated JSON list (unset becomes empty)."""
    return sorted(set(values or ()))


def _resource(value: int | None, name: str) -> int:
    """Render a resource value, substituting the gshell default when unset."""
    return RESOURCE_DEFAULTS[name] if value is None else value


def effective_document(policy: SandboxPolicy) -> dict[str, Any]:
    """Render a merged policy as the document gshell consumes.

    Unset lists render as empty, which allows nothing. Unset resources render as the
    gshell defaults. The gVisor safety switches are always emitted as ``True``. The
    output is not valid input to :func:`parse_policy`.
    """
    endpoints = [
        {
            "host": e.host,
            "port": e.port,
            "binaries": sorted(set(e.binaries)),
            "allow_private": e.allow_private,
        }
        for e in canonical_endpoints(list(policy.endpoints or ()))
    ]
    return {
        "version": 1,
        "network": {"endpoints": endpoints},
        "filesystem": {
            "read_only": _sorted_or_empty(policy.read_only),
            "read_write": _sorted_or_empty(policy.read_write),
            "deny": _sorted_or_empty(policy.deny),
        },
        "env": {"pass_through": _sorted_or_empty(policy.env_pass_through)},
        "credentials": _sorted_or_empty(policy.credentials),
        "mcp_servers": _sorted_or_empty(policy.mcp_servers),
        "resources": {
            "cpus": _resource(policy.cpus, "cpus"),
            "mem_mib": _resource(policy.mem_mib, "mem_mib"),
            "pids_max": _resource(policy.pids_max, "pids_max"),
            "nofile": _resource(policy.nofile, "nofile"),
        },
        "gvisor": {
            "enforce_tls_sni": True,
            "enforce_binary_identity": True,
            "guest_landlock": True,
            "filesystem.protect_git_hooks": True,
        },
    }


def policy_etag(document: Mapping[str, Any]) -> str:
    """Return the SHA-256 hex digest of the canonical JSON form of ``document``."""
    canonical = json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
