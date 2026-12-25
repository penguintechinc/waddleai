"""Pure validators for machine report bodies, and If-None-Match matching for sync.

Nothing here touches the database or the request. Each validator takes plain values and returns
normalised data, or raises ``BadFieldError`` naming the offending field (never its value), or
``TooLargeError`` when a list exceeds its contract cap.
"""

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from ._ai_sandbox_common import BadFieldError, strict_text

#: Most sandboxes one status report may carry.
MAX_SANDBOXES = 200

#: Most audit events one upload may carry.
MAX_EVENTS = 500

_MAX_INT32 = 2**31 - 1

#: Timestamps may run this far ahead of the server clock, to allow for machine clock skew.
MAX_AHEAD = timedelta(hours=24)

_SANDBOX_ID_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,127}")
_STATES = frozenset({"running", "stopped"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_LAST_ERROR = 500
_MAX_ETAG = 255


class TooLargeError(Exception):
    """A list in the body exceeds its contract cap. Answered 413 before any row is checked."""


def parse_aware_time(name: str, value: object, *, ahead: timedelta | None = None) -> datetime:
    """An offset-aware ISO 8601 time, returned as naive UTC for storage.

    A naive value, an unparseable one, or one further ahead of now than ``ahead`` is refused.
    """
    if type(value) is not str:
        raise BadFieldError(name)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise BadFieldError(name) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BadFieldError(name)
    utc = parsed.astimezone(UTC)
    if ahead is not None and utc > datetime.now(UTC) + ahead:
        raise BadFieldError(name)
    return utc.replace(tzinfo=None)


def _canonical_uuid(name: str, value: object) -> str:
    """A lowercase canonical UUID string. Any other spelling is refused, so one id has one form."""
    if type(value) is not str:
        raise BadFieldError(name)
    try:
        canonical = str(uuid.UUID(value))
    except ValueError as exc:
        raise BadFieldError(name) from exc
    if canonical != value:
        raise BadFieldError(name)
    return canonical


def sandbox_id_ok(value: object) -> bool:
    """True when ``value`` is a well-formed sandbox id: lowercase, short, path-safe."""
    return type(value) is str and _SANDBOX_ID_RE.fullmatch(value) is not None


def _sandbox_id(name: str, value: object) -> str:
    if not sandbox_id_ok(value):
        raise BadFieldError(name)
    if not isinstance(value, str):  # sandbox_id_ok already requires str
        raise BadFieldError(name)
    return value


def _optional_text(name: str, value: object, max_len: int) -> str | None:
    if value is None:
        return None
    return strict_text(name, value, max_len)


def _clean_error(value: object) -> str | None:
    """A reported error: control characters become ``?`` and the text is cut to 500 characters."""
    if value is None:
        return None
    if type(value) is not str:
        raise BadFieldError("last_error")
    return _CONTROL_CHARS_RE.sub("?", value)[:_MAX_LAST_ERROR]


def validate_status(body: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]], str | None]:
    """Check a status report. Returns ``(applied_etag, sandboxes, last_error)``.

    Sandboxes are checked in order, and a repeated sandbox id is a 400 at the later index.
    """
    applied = _optional_text("applied_etag", body.get("applied_etag"), _MAX_ETAG)
    sandboxes = body.get("sandboxes")
    if not isinstance(sandboxes, list):
        raise BadFieldError("sandboxes")
    if len(sandboxes) > MAX_SANDBOXES:
        raise TooLargeError
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(sandboxes):
        prefix = f"sandboxes[{index}]"
        if not isinstance(item, dict):
            raise BadFieldError(prefix)
        sandbox_id = _sandbox_id(f"{prefix}.sandbox_id", item.get("sandbox_id"))
        if sandbox_id in seen:
            raise BadFieldError(f"{prefix}.sandbox_id")
        seen.add(sandbox_id)
        state = item.get("state")
        if type(state) is not str or state not in _STATES:
            raise BadFieldError(f"{prefix}.state")
        rows.append(
            {
                "sandbox_id": sandbox_id,
                "agent": strict_text(f"{prefix}.agent", item.get("agent"), 255),
                "state": state,
                "started_at": parse_aware_time(
                    f"{prefix}.started_at", item.get("started_at"), ahead=MAX_AHEAD
                ),
            }
        )
    return applied, rows, _clean_error(body.get("last_error"))


def validate_audit(body: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Check an audit upload. Returns ``(events, dropped)``. One bad event refuses the batch."""
    events = body.get("events")
    if not isinstance(events, list):
        raise BadFieldError("events")
    if len(events) > MAX_EVENTS:
        raise TooLargeError
    dropped = body.get("dropped")
    if type(dropped) is not int or not 0 <= dropped <= _MAX_INT32:
        raise BadFieldError("dropped")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(events):
        out.append(_validate_event(f"events[{index}]", item))
    return out, dropped


def _validate_event(prefix: str, item: object) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise BadFieldError(prefix)
    allowed = item.get("allowed")
    if type(allowed) is not bool:
        raise BadFieldError(f"{prefix}.allowed")
    port = item.get("port")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise BadFieldError(f"{prefix}.port")
    return {
        "event_id": _canonical_uuid(f"{prefix}.event_id", item.get("event_id")),
        "occurred_at": parse_aware_time(
            f"{prefix}.occurred_at", item.get("occurred_at"), ahead=MAX_AHEAD
        ),
        "sandbox_id": _sandbox_id(f"{prefix}.sandbox_id", item.get("sandbox_id")),
        "host": _optional_text(f"{prefix}.host", item.get("host"), 253),
        "port": port,
        "binary_path": _optional_text(f"{prefix}.binary_path", item.get("binary_path"), 1024),
        "allowed": allowed,
        "matched_rule": _optional_text(f"{prefix}.matched_rule", item.get("matched_rule"), 255),
        "reason": _optional_text(f"{prefix}.reason", item.get("reason"), 500),
    }


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """True when an If-None-Match header names ``etag``.

    Accepts a quoted tag, a weak ``W/`` tag, a comma-separated list, and ``*``. An empty header
    or a different tag does not match.
    """
    if if_none_match is None:
        return False
    value = if_none_match.strip()
    if value == "*":
        return True
    for part in value.split(","):
        candidate = part.strip()
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate and candidate == etag:
            return True
    return False


__all__ = [
    "MAX_EVENTS",
    "MAX_SANDBOXES",
    "TooLargeError",
    "etag_matches",
    "parse_aware_time",
    "sandbox_id_ok",
    "validate_audit",
    "validate_status",
]
