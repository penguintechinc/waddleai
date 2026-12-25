"""Pure validation of machine reports: every refusal names its field, and no value is echoed.

These tests call the validators directly, with no database or HTTP, so each branch is pinned on
its own. The routes are covered by the management tests.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from services.management.app.api.v1 import ai_sandbox_agent_validate as v
from services.management.app.api.v1._ai_sandbox_common import BadFieldError

_NOW = datetime.now(UTC).isoformat()
_EVENT_ID = str(uuid.uuid4())


def _event(**overrides) -> dict:
    base = {
        "event_id": _EVENT_ID,
        "occurred_at": _NOW,
        "sandbox_id": "s1",
        "host": "api.example.com",
        "port": 443,
        "allowed": True,
        "reason": "policy",
    }
    return {**base, **overrides}


def _sandbox(**overrides) -> dict:
    base = {"sandbox_id": "s1", "agent": "claude", "state": "running", "started_at": _NOW}
    return {**base, **overrides}


# ----------------------------------------------------------------------- parse_aware_time


def test_parse_aware_time_returns_naive_utc() -> None:
    """An offset-aware time is converted to UTC and returned without a zone."""
    parsed = v.parse_aware_time("t", "2026-12-24T12:00:00+02:00")
    assert parsed == datetime(2026, 12, 24, 10, 0, 0)
    assert parsed.tzinfo is None


@pytest.mark.parametrize("value", [None, 12, "not a time", "2026-12-24T10:00:00"])
def test_parse_aware_time_refuses_non_strings_garbage_and_naive(value) -> None:
    """Non-strings, unparseable text and naive times are refused, naming the field."""
    with pytest.raises(BadFieldError) as info:
        v.parse_aware_time("when", value)
    assert info.value.name == "when"


def test_parse_aware_time_refuses_times_beyond_the_bound() -> None:
    """A time further ahead than ``ahead`` is refused; one inside the bound is accepted."""
    far = (datetime.now(UTC) + timedelta(days=3)).isoformat()
    with pytest.raises(BadFieldError):
        v.parse_aware_time("when", far, ahead=v.MAX_AHEAD)
    near = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
    assert v.parse_aware_time("when", near, ahead=v.MAX_AHEAD)


# ----------------------------------------------------------------------- ids and text


def test_canonical_uuid_accepts_only_the_lowercase_form() -> None:
    """Upper case or braces are a different spelling of the same id, so they are refused."""
    lower = str(uuid.uuid4())
    assert v._canonical_uuid("id", lower) == lower
    for bad in (lower.upper(), "{" + lower + "}", "nope", 5):
        with pytest.raises(BadFieldError):
            v._canonical_uuid("id", bad)


def test_sandbox_id_ok_matches_the_path_safe_form() -> None:
    """Lowercase letters, digits, dot, underscore and dash, up to 128 characters, starting alnum."""
    assert v.sandbox_id_ok("s1-a_b")
    assert v.sandbox_id_ok("svc.v1")
    assert v.sandbox_id_ok("a" * 128)
    assert not v.sandbox_id_ok("a" * 129)
    assert not v.sandbox_id_ok("-leading")
    assert not v.sandbox_id_ok(".leading")
    assert not v.sandbox_id_ok("Upper")
    assert not v.sandbox_id_ok("a/b")
    assert not v.sandbox_id_ok(7)


def test_clean_error_replaces_lone_surrogates() -> None:
    """A lone surrogate from a JSON escape becomes '?', so the text can always be stored."""
    assert v._clean_error("boom \ud800 end") == "boom ? end"


def test_free_text_cleaning_replaces_unsafe_characters_and_cuts_visibly() -> None:
    """Control characters and surrogates become '?'. Empty becomes None. Long values end in '…'."""
    assert v._free_text("host", "a\x00b\ud800c", 253) == "a?b?c"
    assert v._free_text("host", "", 253) is None
    assert v._free_text("host", None, 253) is None
    assert v._free_text("host", "x" * 300, 253) == "x" * 252 + "…"
    cut = v._free_text("host", "x" * 300, 253)
    assert cut is not None
    assert len(cut) == 253
    with pytest.raises(BadFieldError) as info:
        v._free_text("host", 5, 253)
    assert info.value.name == "host"


def test_clean_error_replaces_control_characters_and_truncates() -> None:
    """Control characters become '?', and the text is cut to 500 characters."""
    assert v._clean_error(None) is None
    assert v._clean_error("a\nb\x00c") == "a?b?c"
    clipped = v._clean_error("x" * 900)
    assert clipped is not None
    assert len(clipped) == 500
    with pytest.raises(BadFieldError) as info:
        v._clean_error(["not", "text"])
    assert info.value.name == "last_error"


# ----------------------------------------------------------------------- validate_status


def test_validate_status_accepts_a_full_report() -> None:
    """A well-formed report returns its etag, parsed rows and cleaned error."""
    applied, rows, last_error = v.validate_status(
        {"applied_etag": "a" * 64, "sandboxes": [_sandbox()], "last_error": "boom"}
    )
    assert applied == "a" * 64
    assert rows[0]["sandbox_id"] == "s1" and rows[0]["state"] == "running"
    assert last_error == "boom"


@pytest.mark.parametrize(
    "etag",
    ["a" * 63, "a" * 65, "A" * 64, "g" * 64, "a" * 64 + "\n", "", 7, ["a" * 64]],
    ids=["short", "long", "upper", "non-hex", "newline", "empty", "int", "list"],
)
def test_validate_status_refuses_an_etag_that_is_not_a_policy_digest(etag) -> None:
    """applied_etag is a SHA-256 hex digest or null; anything else names the field."""
    with pytest.raises(BadFieldError) as exc:
        v.validate_status({"applied_etag": etag, "sandboxes": []})
    assert exc.value.name == "applied_etag"


def test_validate_status_accepts_a_null_etag() -> None:
    """A machine that has applied nothing yet reports null, which stays allowed."""
    applied, _rows, _err = v.validate_status({"applied_etag": None, "sandboxes": []})
    assert applied is None


def test_validate_status_rejects_a_non_list_and_a_non_object_row() -> None:
    """The sandboxes field must be a list, and each entry an object."""
    with pytest.raises(BadFieldError) as info:
        v.validate_status({"sandboxes": "nope"})
    assert info.value.name == "sandboxes"
    with pytest.raises(BadFieldError) as info:
        v.validate_status({"sandboxes": ["nope"]})
    assert info.value.name == "sandboxes[0]"


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"state": "paused"}, "sandboxes[0].state"),
        ({"state": None}, "sandboxes[0].state"),
        ({"agent": ""}, "sandboxes[0].agent"),
        ({"started_at": "yesterday"}, "sandboxes[0].started_at"),
        ({"sandbox_id": "BAD"}, "sandboxes[0].sandbox_id"),
    ],
)
def test_validate_status_names_the_bad_field(override, field) -> None:
    """Each bad row field is refused with its own name."""
    with pytest.raises(BadFieldError) as info:
        v.validate_status({"sandboxes": [_sandbox(**override)]})
    assert info.value.name == field


def test_validate_status_over_the_cap_is_too_large() -> None:
    """More than MAX_SANDBOXES rows is TooLargeError, checked before any row."""
    rows = [_sandbox(sandbox_id=f"s{i}") for i in range(v.MAX_SANDBOXES + 1)]
    with pytest.raises(v.TooLargeError):
        v.validate_status({"sandboxes": rows})


# ----------------------------------------------------------------------- validate_audit


def test_validate_audit_returns_events_and_dropped() -> None:
    """A well-formed upload returns each event parsed and the dropped count."""
    events, dropped = v.validate_audit({"events": [_event()], "dropped": 2})
    assert dropped == 2
    assert events[0]["event_id"] == _EVENT_ID
    assert events[0]["allowed"] is True


def test_validate_audit_rejects_non_list_events_and_bad_dropped() -> None:
    """Events must be a list; dropped must be an int from 0 to 2^31 - 1, not a bool."""
    with pytest.raises(BadFieldError) as info:
        v.validate_audit({"events": {}, "dropped": 0})
    assert info.value.name == "events"
    for bad in (True, -1, 2**31, "3", None):
        with pytest.raises(BadFieldError) as info:
            v.validate_audit({"events": [], "dropped": bad})
        assert info.value.name == "dropped"


def test_validate_audit_over_the_cap_is_too_large() -> None:
    """More than MAX_EVENTS events is TooLargeError."""
    with pytest.raises(v.TooLargeError):
        v.validate_audit({"events": [_event()] * (v.MAX_EVENTS + 1), "dropped": 0})


@pytest.mark.parametrize(
    ("override", "field"),
    [
        ({"allowed": "yes"}, "events[0].allowed"),
        ({"port": 0}, "events[0].port"),
        ({"port": 70000}, "events[0].port"),
        ({"port": True}, "events[0].port"),
        ({"event_id": "not-a-uuid"}, "events[0].event_id"),
        ({"occurred_at": "soon"}, "events[0].occurred_at"),
        ({"sandbox_id": "BAD"}, "events[0].sandbox_id"),
    ],
)
def test_validate_audit_names_the_bad_event_field(override, field) -> None:
    """Each bad event field is refused with its own index and name."""
    with pytest.raises(BadFieldError) as info:
        v.validate_audit({"events": [_event(**override)], "dropped": 0})
    assert info.value.name == field


def test_validate_audit_refuses_a_non_object_event() -> None:
    """A non-object event names its index."""
    with pytest.raises(BadFieldError) as info:
        v.validate_audit({"events": ["nope"], "dropped": 0})
    assert info.value.name == "events[0]"


def test_validate_audit_host_and_reason_may_be_null() -> None:
    """Host and reason keys must be present but may be null; they come back as None."""
    nulls = {**_event(), "host": None, "reason": None}
    events, _ = v.validate_audit({"events": [nulls], "dropped": 0})
    assert events[0]["host"] is None and events[0]["reason"] is None


@pytest.mark.parametrize("missing", ["host", "port", "reason"])
def test_validate_audit_required_keys_must_be_present(missing) -> None:
    """Dropping host, port or reason is a 400 naming that key."""
    event = _event()
    del event[missing]
    with pytest.raises(BadFieldError) as info:
        v.validate_audit({"events": [event], "dropped": 0})
    assert info.value.name == f"events[0].{missing}"


# ----------------------------------------------------------------------- etag_matches


@pytest.mark.parametrize(
    "header",
    ['"abc"', 'W/"abc"', '"x", "abc"', "*", '  "abc"  '],
)
def test_etag_matches_accepts_each_legal_form(header) -> None:
    """Quoted, weak, listed and wildcard If-None-Match values all match."""
    assert v.etag_matches(header, '"abc"')


@pytest.mark.parametrize("header", [None, "", '"other"', '"abc'])
def test_etag_matches_refuses_absent_empty_and_different_tags(header) -> None:
    """No header, an empty value and a different tag never match."""
    assert not v.etag_matches(header, '"abc"')
