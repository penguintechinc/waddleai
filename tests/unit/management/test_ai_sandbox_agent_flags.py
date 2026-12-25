"""Per-organisation flag gating on the agent routes.

The flag is checked for the organisation a request resolves to, and for the constant agent id
only when no organisation resolves. Each test stubs ``is_feature_enabled`` per distinct id.
"""

import pytest

from services.management.app.api.v1 import ai_sandbox_agent as agent
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _AGENT,
    _enroll,
    _flag_on,
    _issue_enrollment_token,
    _rotate,
    _rows,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _enrolled, _set

_CONSTANT_ID = agent._AGENT_FLAG_DISTINCT_ID
_OFF = {"error": "feature_disabled"}


def _enable_only(monkeypatch, *distinct_ids: str) -> None:
    """Make the flag on for exactly these distinct ids, and off for everything else."""
    enabled = set(distinct_ids)

    def fake(flag, distinct_id=None, default=False):
        return distinct_id in enabled

    monkeypatch.setattr(agent, "is_feature_enabled", fake)


def _snapshot(w) -> tuple:
    """Every machine and enrollment token row, so a test can prove nothing was written."""
    return (_rows(w, "ai_sandbox_machines"), _rows(w, "ai_sandbox_enrollment_tokens"))


async def test_only_organisation_a_enabled_serves_organisation_a(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """With the flag on for organisation A alone, its enrollment and its machine both work."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _enable_only(monkeypatch, str(w.org["a"]))
    _, credential, _ = await _enrolled(real_db_client, token)
    resp = await _rotate(real_db_client, credential)
    assert resp.status_code == 200


async def test_other_organisations_get_503_and_nothing_is_written(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """Organisation B is off while A is on: its token and its machine both answer 503."""
    w = team_world
    machine_token = await _issue_enrollment_token(real_db_client, rm_headers(org="b"))
    _, credential_b, _ = await _enrolled(real_db_client, machine_token)
    unused_token = await _issue_enrollment_token(real_db_client, rm_headers(org="b"))
    _enable_only(monkeypatch, str(w.org["a"]))
    before = _snapshot(w)

    enrolled = await _enroll(real_db_client, unused_token)
    assert enrolled.status_code == 503
    assert await enrolled.get_json() == _OFF
    rotated = await _rotate(real_db_client, credential_b)
    assert rotated.status_code == 503
    assert await rotated.get_json() == _OFF
    assert _snapshot(w) == before


async def test_organisation_a_token_is_refused_when_only_b_is_enabled(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """The mirror case: a token for an off organisation is refused and stays unused."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _enable_only(monkeypatch, str(w.org["b"]))
    before = _snapshot(w)
    resp = await _enroll(real_db_client, token)
    assert resp.status_code == 503
    assert await resp.get_json() == _OFF
    assert _snapshot(w) == before


@pytest.mark.parametrize(
    ("enabled", "rotate_status", "enroll_status"),
    [
        pytest.param((), 503, 503, id="constant-off"),
        pytest.param((_CONSTANT_ID,), 401, 401, id="constant-on"),
    ],
)
async def test_unresolved_credentials_follow_the_constant_flag(
    real_db_client, monkeypatch, enabled, rotate_status, enroll_status
) -> None:
    """No organisation resolves for a bogus credential or token, so the constant id decides."""
    _enable_only(monkeypatch, *enabled)
    rotated = await _rotate(real_db_client, "wasm_bad.credential")
    assert rotated.status_code == rotate_status
    enrolled = await _enroll(real_db_client, "wase_" + "a" * 43)
    assert enrolled.status_code == enroll_status


async def test_wrong_secret_on_a_real_machine_follows_the_constant_flag(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A wrong secret resolves no organisation: off gives 503, constant on gives 401."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    wrong = credential[:-1] + ("A" if credential[-1] != "A" else "B")
    _enable_only(monkeypatch, str(w.org["a"]))
    assert (await _rotate(real_db_client, wrong)).status_code == 503
    _enable_only(monkeypatch, str(w.org["a"]), _CONSTANT_ID)
    assert (await _rotate(real_db_client, wrong)).status_code == 401


async def test_revoked_machine_follows_its_organisation(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A correct credential on a revoked machine: 503 while its organisation is off, 410 once on."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    _set(w, "UPDATE ai_sandbox_machines SET revoked_at = :t", t=_now())
    before = _snapshot(w)
    _enable_only(monkeypatch, _CONSTANT_ID)
    resp = await _rotate(real_db_client, credential)
    assert resp.status_code == 503
    assert await resp.get_json() == _OFF
    assert _snapshot(w) == before
    _enable_only(monkeypatch, str(w.org["a"]))
    resp = await _rotate(real_db_client, credential)
    assert resp.status_code == 410
    assert await resp.get_json() == {"error": "Machine revoked"}


async def test_bad_enroll_body_is_503_while_off_and_400_while_on(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A bad body reveals nothing while off (503). While on it is a 400 and the token is kept."""
    w = team_world
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    headers = {"Authorization": f"Bearer {token}"}
    body = {"platform": "linux", "module_version": "1"}
    before = _snapshot(w)
    _enable_only(monkeypatch)
    off = await real_db_client.post(f"{_AGENT}/enroll", headers=headers, json=body)
    assert off.status_code == 503
    assert await off.get_json() == _OFF
    _enable_only(monkeypatch, str(w.org["a"]))
    on = await real_db_client.post(f"{_AGENT}/enroll", headers=headers, json=body)
    assert on.status_code == 400
    assert _snapshot(w) == before


def _now():
    from datetime import datetime

    return datetime.utcnow()
