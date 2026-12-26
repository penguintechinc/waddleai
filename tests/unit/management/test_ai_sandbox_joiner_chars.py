"""Joiner characters pass in text; format controls with no joining role stay unsafe.

U+200C (zero-width non-joiner) and U+200D (zero-width joiner) are needed in Persian, Indic and
Sinhala scripts and in joined emoji, so they are allowed. U+200B, U+200E, U+200F and U+061C have
no such role and stay unsafe. Free text from the sandbox is scrubbed, not rejected, and audit
fields keep joiners as sent.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from services.management.app.api.v1._ai_sandbox_common import (
    BadFieldError,
    scrub_unsafe,
    strict_text,
)
from services.management.app.api.v1.ai_sandbox_agent_validate import validate_audit, validate_status
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _enroll,
    _flag_on,
    _issue_enrollment_token,
)

JOINED = [
    "کاربر\u200cمن",  # Persian: user, ZWNJ, my
    "क्\u200dष",  # Hindi: ksha written with a ZWJ
    "ශ්\u200dර",  # Sinhala: sra written with a ZWJ
    "👩\u200d💻",  # joined emoji: woman technologist
]
FORMAT_CONTROLS = ["\u200b", "\u200e", "\u200f", "\u061c"]


@pytest.mark.parametrize("text", JOINED)
def test_joiners_survive_strict_text(text: str) -> None:
    """A required text field keeps a joiner, unchanged."""
    assert strict_text("name", text, 255) == text


@pytest.mark.parametrize("text", JOINED)
def test_joiners_survive_scrub(text: str) -> None:
    """Scrubbing leaves a joiner in place."""
    assert scrub_unsafe(text) == text


@pytest.mark.parametrize("char", FORMAT_CONTROLS)
def test_format_controls_are_still_refused(char: str) -> None:
    """U+200B, U+200E, U+200F and U+061C are refused by strict text and replaced by scrubbing."""
    assert scrub_unsafe(f"a{char}b") == "a?b"
    with pytest.raises(BadFieldError):
        strict_text("name", f"a{char}b", 255)


def test_status_agent_name_keeps_joiners() -> None:
    """A sandbox's agent name in a status report keeps its joiners."""
    now = datetime.now(UTC) - timedelta(minutes=1)
    body = {
        "applied_etag": None,
        "last_error": None,
        "sandboxes": [
            {
                "sandbox_id": "sb-1",
                "agent": JOINED[0],
                "state": "running",
                "started_at": now.isoformat(),
            }
        ],
    }
    _, rows, _ = validate_status(body)
    assert rows[0]["agent"] == JOINED[0]


def test_audit_free_text_keeps_joiners_unchanged() -> None:
    """Audit host, path, rule and reason keep joiners exactly as the sandbox sent them."""
    now = datetime.now(UTC) - timedelta(minutes=1)
    event = {
        "event_id": str(uuid4()),
        "occurred_at": now.isoformat(),
        "sandbox_id": "sb-1",
        "host": "a\u200db.example",
        "port": 443,
        "binary_path": "/opt/क्\u200dष",
        "allowed": True,
        "matched_rule": "کاربر\u200cمن",
        "reason": "👩\u200d💻 allowed",
    }
    events, _ = validate_audit({"events": [event], "dropped": 0})
    out = events[0]
    assert out["host"] == "a\u200db.example"
    assert out["binary_path"] == "/opt/क्\u200dष"
    assert out["matched_rule"] == "کاربر\u200cمن"
    assert out["reason"] == "👩\u200d💻 allowed"


async def test_enroll_name_with_joiner_is_accepted(real_db_client, rm_headers, team_world) -> None:
    """An enrollment name with a ZWNJ is a valid name: 201."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    resp = await _enroll(real_db_client, token, name=JOINED[0])
    assert resp.status_code == 201


async def test_enroll_name_with_zero_width_space_is_refused(
    real_db_client, rm_headers, team_world
) -> None:
    """A zero-width space in the enrollment name is still refused, naming the field."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    resp = await _enroll(real_db_client, token, name="a\u200bb")
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "name"


async def test_enrollment_label_with_joiner_is_accepted(
    real_db_client, rm_headers, team_world
) -> None:
    """An enrollment token label with a ZWJ is accepted when the token is created."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"), label="ਪੰਜਾਬੀ\u200dਸ")
    assert token


async def test_enroll_name_of_only_joiners_is_refused(
    real_db_client, rm_headers, team_world
) -> None:
    """A name made only of joiners would display blank, so it is refused, naming the field."""
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    resp = await _enroll(real_db_client, token, name="\u200c\u200d")
    assert resp.status_code == 400
    assert (await resp.get_json())["field"] == "name"


BLANK_WITH_JOINERS = ["\u200c \u200d", "\u200d\t\u200c", " \u200c \u200c "]


@pytest.mark.parametrize("text", BLANK_WITH_JOINERS)
def test_joiners_with_only_spaces_are_refused_as_blank(text: str) -> None:
    """A value made only of joiners and whitespace is blank, so a required text field refuses it."""
    with pytest.raises(BadFieldError):
        strict_text("name", text, 255)
