"""Pure validators for machine report bodies, and If-None-Match matching for sync.

Nothing here touches the database or the request. Structured fields are strict: a bad one raises
``BadFieldError`` naming the field (never its value). Free text from the sandboxed process is
cleaned instead, so odd values never reject a batch. ``TooLargeError`` marks a list over its cap.
"""

import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from shared.ai_sandbox.ids import sandbox_id_ok

from ._ai_sandbox_common import BadFieldError, scrub_unsafe, strict_text

#: Most sandboxes one status report may carry.
MAX_SANDBOXES = 200

#: Most audit events one upload may carry.
MAX_EVENTS = 500

_MAX_INT32 = 2**31 - 1

#: Timestamps may run this far ahead of the server clock, to allow for machine clock skew.
MAX_AHEAD = timedelta(hours=24)

_STATES = frozenset({"running", "stopped"})
_MAX_LAST_ERROR = 500
_ETAG_FORMAT = re.compile(r"[0-9a-f]{64}")
_ELLIPSIS = "…"


class TooLargeError(Exception):
    """A list in the body exceeds its contract cap. Answered 413 before any row is checked."""


def parse_aware_time(name: str, value: object, *, ahead: timedelta | None = None) -> datetime:
    """An offset-aware ISO 8601 time, returned as naive UTC for storage.

    A naive value, an unparseable one, a time whose UTC form falls outside the datetime range, or
    one further ahead of now than ``ahead`` is refused.
    """
    if type(value) is not str:
        raise BadFieldError(name)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise BadFieldError(name) from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BadFieldError(name)
    try:
        utc = parsed.astimezone(UTC)
    except OverflowError as exc:
        raise BadFieldError(name) from exc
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


def _sandbox_id(name: str, value: object) -> str:
    if not sandbox_id_ok(value):
        raise BadFieldError(name)
    if not isinstance(value, str):  # sandbox_id_ok already requires str
        raise BadFieldError(name)
    return value


def _free_text(name: str, value: object, max_len: int) -> str | None:
    """Free text from the sandboxed process: scrubbed, emptied to None, and cut visibly.

    A value over ``max_len`` is cut to ``max_len`` characters, the last one an ellipsis, so the
    cut shows. A wrong JSON type is still refused.
    """
    if value is None:
        return None
    if type(value) is not str:
        raise BadFieldError(name)
    cleaned = scrub_unsafe(value)
    if cleaned == "":
        return None
    if len(cleaned) > max_len:
        return cleaned[: max_len - 1] + _ELLIPSIS
    return cleaned


def _applied_etag(value: object) -> str | None:
    """The etag a machine reports as applied: null, or exactly one policy etag.

    A policy etag is the SHA-256 hex digest, so anything else is refused with 400 naming the
    field. The value comes from the machine, so it is never trusted as more than a string.
    """
    if value is None:
        return None
    if type(value) is not str or not _ETAG_FORMAT.fullmatch(value):
        raise BadFieldError("applied_etag")
    return value


def _clean_error(value: object) -> str | None:
    """A reported error: unsafe characters become '?', and the text is cut to 500 characters."""
    if value is None:
        return None
    if type(value) is not str:
        raise BadFieldError("last_error")
    return scrub_unsafe(value)[:_MAX_LAST_ERROR]


def validate_status(body: dict[str, Any]) -> tuple[str | None, list[dict[str, Any]], str | None]:
    """Check a status report. Returns ``(applied_etag, sandboxes, last_error)``.

    Sandboxes are checked in order, and a repeated sandbox id is a 400 at the later index.
    """
    applied = _applied_etag(body.get("applied_etag"))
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
    """Check an audit upload. Returns ``(events, dropped)``. One bad structured field refuses it."""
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


_REQUIRED_EVENT_KEYS = ("host", "port", "reason")


def _validate_event(prefix: str, item: object) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise BadFieldError(prefix)
    for key in _REQUIRED_EVENT_KEYS:
        if key not in item:
            raise BadFieldError(f"{prefix}.{key}")
    allowed = item.get("allowed")
    if type(allowed) is not bool:
        raise BadFieldError(f"{prefix}.allowed")
    port = item.get("port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise BadFieldError(f"{prefix}.port")
    return {
        "event_id": _canonical_uuid(f"{prefix}.event_id", item.get("event_id")),
        "occurred_at": parse_aware_time(
            f"{prefix}.occurred_at", item.get("occurred_at"), ahead=MAX_AHEAD
        ),
        "sandbox_id": _sandbox_id(f"{prefix}.sandbox_id", item.get("sandbox_id")),
        "host": _free_text(f"{prefix}.host", item.get("host"), 253),
        "port": port,
        "binary_path": _free_text(f"{prefix}.binary_path", item.get("binary_path"), 1024),
        "allowed": allowed,
        "matched_rule": _free_text(f"{prefix}.matched_rule", item.get("matched_rule"), 255),
        "reason": _free_text(f"{prefix}.reason", item.get("reason"), 500),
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
