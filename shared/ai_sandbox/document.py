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

#: Upper bound accepted for each resource field.
RESOURCE_MAXIMA: Mapping[str, int] = {
    "cpus": 1024,
    "mem_mib": 16777216,
    "pids_max": 4194304,
    "nofile": 1048576,
}

#: Maximum number of endpoints in one stored document.
MAX_ENDPOINTS = 500

#: Maximum number of programs named by one endpoint.
MAX_PROGRAMS_PER_ENDPOINT = 200

#: Maximum length of a host name, in characters.
MAX_HOST_LENGTH = 253

#: Maximum number of entries in each of filesystem read_only, read_write and deny.
MAX_PATH_ENTRIES = 500

#: Maximum length of one filesystem path, in characters.
MAX_PATH_LENGTH = 4096

_TOP_LEVEL_KEYS = frozenset(
    {"version", "network", "filesystem", "env", "credentials", "mcp_servers", "resources"}
)
_NETWORK_KEYS = frozenset({"endpoints"})
_ENDPOINT_KEYS = frozenset({"host", "port", "binaries", "allow_private"})
_FILESYSTEM_KEYS = frozenset({"read_only", "read_write", "deny"})
_ENV_KEYS = frozenset({"pass_through"})
_RESOURCE_KEYS = frozenset(RESOURCE_DEFAULTS)

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_HOST_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"(?:\*\.)?{_HOST_LABEL}(?:\.{_HOST_LABEL})*")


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


def _int(value: object, path: str, maximum: int) -> int:
    """Require an integer from 1 to ``maximum``. ``bool`` is rejected."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError(path, "must be an integer")
    if value < 1:
        raise PolicyError(path, "must be at least 1")
    if value > maximum:
        raise PolicyError(path, f"must be at most {maximum}")
    return value


def _bool(value: object, path: str) -> bool:
    """Require a JSON boolean."""
    if not isinstance(value, bool):
        raise PolicyError(path, "must be a boolean")
    return value


def _name(value: object, path: str) -> str:
    """Require a secret or MCP server name."""
    text = _string(value, path)
    if not _NAME_RE.fullmatch(text):
        raise PolicyError(path, "invalid name")
    return text


def _env_name(value: object, path: str) -> str:
    """Require an environment variable name."""
    text = _string(value, path)
    if not _ENV_NAME_RE.fullmatch(text):
        raise PolicyError(path, "invalid environment variable name")
    return text


def _host(value: object, path: str) -> str:
    """Normalise and validate a host or ``*.`` wildcard host.

    The host must be ASCII before lowercasing, is limited to 253 characters, and a
    wildcard over all-numeric labels (such as ``*.0.1``) is rejected.
    """
    raw = _string(value, path)
    if not raw.isascii():
        raise PolicyError(path, "host must be ASCII")
    text = raw.lower()
    if text.endswith("."):
        text = text[:-1]
    if len(text) > MAX_HOST_LENGTH or not _HOST_RE.fullmatch(text):
        raise PolicyError(path, "invalid host")
    if text.startswith("*.") and all(label.isdigit() for label in text[2:].split(".")):
        raise PolicyError(path, "wildcard over numeric labels is not allowed")
    return text


def _port(value: object, path: str) -> int:
    """Require a TCP port in 1..65535."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise PolicyError(path, "must be an integer")
    if not 1 <= value <= 65535:
        raise PolicyError(path, "must be between 1 and 65535")
    return value


def _no_double_slash(text: str, path: str) -> None:
    """Reject ``//`` before normalisation can collapse it."""
    if "//" in text:
        raise PolicyError(path, "must not contain '//'")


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
    _no_double_slash(text, path)
    if len(text) > 1 and text.endswith("/"):
        text = text[:-1]
    _segments_ok(text[1:], path)
    return text


def _sandbox_path(value: object, path: str) -> str:
    """Require an absolute path or a ``~/`` path, normalised as in :func:`_absolute_path`."""
    text = _string(value, path)
    if len(text) > MAX_PATH_LENGTH:
        raise PolicyError(path, f"must be at most {MAX_PATH_LENGTH} characters")
    if "\x00" in text:
        raise PolicyError(path, "must not contain NUL")
    _no_double_slash(text, path)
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
        binaries_path = _join(path, "binaries")
        if len(_list(doc["binaries"], binaries_path)) > MAX_PROGRAMS_PER_ENDPOINT:
            raise PolicyError(
                binaries_path, f"at most {MAX_PROGRAMS_PER_ENDPOINT} programs per endpoint"
            )
        binaries = _string_list(doc["binaries"], binaries_path, _absolute_path)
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
    if len(items) > MAX_ENDPOINTS:
        raise PolicyError(path, f"at most {MAX_ENDPOINTS} endpoints are allowed")
    parsed = {_endpoint(v, _index(path, i)) for i, v in enumerate(items)}
    return canonical_endpoints(parsed)


def host_subset(inner: str, outer: str) -> bool:
    """Return True if every host matched by pattern ``inner`` is matched by ``outer``.

    Hosts are exact names or ``*.domain`` wildcards that match any name ending in
    ``.domain``. ``*.x.com`` does not match ``x.com``.
    """
    if not outer.startswith("*."):
        return inner == outer
    outer_domain = outer[2:]
    if inner.startswith("*."):
        inner_domain = inner[2:]
        return inner_domain == outer_domain or inner_domain.endswith("." + outer_domain)
    return inner.endswith("." + outer_domain)


def _endpoint_order(e: Endpoint) -> tuple[bool, str, int, tuple[str, ...]]:
    """Sort key that lists restricted (allow_private false) entries first.

    gshell takes allow_private from the first matching entry, so false entries must
    come before any overlapping true entry.
    """
    return (e.allow_private, e.host, e.port, e.binaries)


# An atom is (allow_private, host, port, program). A program of None means any program.
_Atom = tuple[bool, str, int, str | None]


def _candidate_hosts(host: str) -> list[str]:
    """Return the host patterns that can cover ``host``: itself and wildcards over its suffixes."""
    base = host[2:] if host.startswith("*.") else host
    labels = base.split(".")
    return [host, *("*." + ".".join(labels[i:]) for i in range(1, len(labels)))]


def _is_covered(
    atom: _Atom,
    index: dict[tuple[bool, int, str], set[str | None]],
    candidates: list[str],
) -> bool:
    """Return True if another atom with the same flag and port covers ``atom``.

    A covering atom has a host that covers this host, and a program equal to this program
    or the any-program. Covering is transitive, so the full index gives the same answer as
    the maximal atoms alone.
    """
    flag, host, port, prog = atom
    for candidate in candidates:
        progs = index.get((flag, port, candidate))
        if not progs:
            continue
        same_host = candidate == host
        if None in progs and not (same_host and prog is None):
            return True
        if prog is not None and not same_host and prog in progs:
            return True
    return False


def canonical_endpoints(endpoints: set[Endpoint] | list[Endpoint]) -> tuple[Endpoint, ...]:
    """Return endpoints in canonical form, independent of how they were combined.

    Each entry is split into atoms (allow_private, host, port, program), where an empty
    program list is the single any-program atom. An atom is dropped when another atom
    with the same flag and port covers it. The rest are regrouped by (allow_private,
    host, port), and an any-program atom becomes an empty binaries list on its own. The
    kept atoms are the maximal ones, so the result is idempotent and associative. The
    result is sorted with restricted entries first.
    """
    atoms: set[_Atom] = set()
    for e in endpoints:
        if e.binaries:
            atoms.update((e.allow_private, e.host, e.port, b) for b in e.binaries)
        else:
            atoms.add((e.allow_private, e.host, e.port, None))
    index: dict[tuple[bool, int, str], set[str | None]] = {}
    for flag, host, port, prog in atoms:
        index.setdefault((flag, port, host), set()).add(prog)
    candidates = {host: _candidate_hosts(host) for host in {atom[1] for atom in atoms}}
    groups: dict[tuple[bool, str, int], set[str] | None] = {}
    for atom in atoms:
        if _is_covered(atom, index, candidates[atom[1]]):
            continue
        flag, host, port, prog = atom
        key = (flag, host, port)
        if prog is None:
            groups[key] = None
            continue
        if key not in groups:
            groups[key] = set()
        current = groups[key]
        if current is not None:
            current.add(prog)
    kept = [
        Endpoint(
            host=host,
            port=port,
            binaries=tuple(sorted(progs)) if progs is not None else (),
            allow_private=flag,
        )
        for (flag, host, port), progs in groups.items()
    ]
    return tuple(sorted(kept, key=_endpoint_order))


def _network(value: object, path: str) -> tuple[Endpoint, ...] | None:
    """Validate the ``network`` section and return its endpoints if set."""
    doc = _mapping(value, path, _NETWORK_KEYS)
    if "endpoints" not in doc:
        return None
    return _endpoints(doc["endpoints"], _join(path, "endpoints"))


def _path_list(value: object, path: str) -> tuple[str, ...]:
    """Validate one filesystem path list, capped at :data:`MAX_PATH_ENTRIES` entries."""
    if len(_list(value, path)) > MAX_PATH_ENTRIES:
        raise PolicyError(path, f"at most {MAX_PATH_ENTRIES} entries are allowed")
    return _string_list(value, path, _sandbox_path)


def _filesystem(
    value: object, path: str
) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None, tuple[str, ...]]:
    """Validate the ``filesystem`` section: read_only, read_write, and deny."""
    doc = _mapping(value, path, _FILESYSTEM_KEYS)
    read_only = read_write = None
    deny: tuple[str, ...] = ()
    if "read_only" in doc:
        read_only = _path_list(doc["read_only"], _join(path, "read_only"))
    if "read_write" in doc:
        read_write = _path_list(doc["read_write"], _join(path, "read_write"))
    if "deny" in doc:
        deny = _path_list(doc["deny"], _join(path, "deny"))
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
    return {
        key: _int(doc[key], _join(path, key), RESOURCE_MAXIMA[key])
        for key in RESOURCE_DEFAULTS
        if key in doc
    }


def parse_policy(document: object) -> SandboxPolicy:
    """Validate a stored policy document and return its canonical form.

    Raises:
        PolicyError: if the document is oversized, not JSON-serialisable, or invalid.
            The error names the offending field path.
    """
    try:
        encoded = json.dumps(
            document, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise PolicyError("", "document must be JSON-serialisable UTF-8") from exc
    if len(encoded) > MAX_DOCUMENT_BYTES:
        raise PolicyError("", "document exceeds 256 KiB")

    doc = _mapping(document, "", _TOP_LEVEL_KEYS)
    if "version" not in doc:
        raise PolicyError("version", "is required")
    if type(doc["version"]) is not int or doc["version"] != 1:
        raise PolicyError("version", "must be the integer 1")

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
            "protect_git_hooks": True,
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
        },
    }


def policy_etag(document: Mapping[str, Any]) -> str:
    """Return the SHA-256 hex digest of the canonical JSON form of ``document``."""
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
