"""Agent routes under the admin audit middleware: audited, with no secret in any audit row.

The middleware writes one ``audit_log`` row per mutating ``/api/v1/`` request. The agent requests
carry no ``g.user``, so their rows have no user or organisation, and must not hold a token,
credential, hash or Authorization header.
"""

from services.management.app import audit
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401
    _flag_on,
    _issue_enrollment_token,
    _rotate,
)
from tests.unit.management.test_ai_sandbox_agent_auth import _enrolled, _sha


async def test_agent_requests_are_audited_without_secrets(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """Enroll and rotate each produce one audit record for the org, with no secret in it.

    The records are captured at the single write point. The SQLite test schema cannot store
    the audit row (its BigInteger primary key is not an autoincrement rowid there), so the row
    itself is not read back.
    """
    records: list[audit.AuditRecord] = []
    monkeypatch.setattr(audit, "_write_audit_row", records.append)
    token = await _issue_enrollment_token(real_db_client, rm_headers(org="a"))
    _, credential, _ = await _enrolled(real_db_client, token)
    assert (await _rotate(real_db_client, credential)).status_code == 200

    by_path = {r.path: r for r in records}
    enroll = by_path["/api/v1/ai-sandbox/agent/enroll"]
    rotate = by_path["/api/v1/ai-sandbox/agent/credential/rotate"]
    assert enroll.status_code == 201
    assert rotate.status_code == 200
    assert enroll.user_id is None and rotate.user_id is None
    assert enroll.organization_id == team_world.org["a"]
    assert rotate.organization_id == team_world.org["a"]

    blob = repr(records)
    for secret in (token, credential, _sha(token), _sha(credential), "Bearer", "Authorization"):
        assert secret not in blob
