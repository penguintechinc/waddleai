"""Tenancy boundaries that a single-organisation test cannot prove.

Two organisations hold machines that report the same sandbox id. Each read and each stop must stay
on its own side. These tests are written to fail if the organisation or machine filter is removed.
"""

from tests.unit.management.ai_sandbox_agent_helpers import (
    _STATUS,
    _machine_for,
    _post,
    _sandbox,
    _status,
    _sync,
)
from tests.unit.management.ai_sandbox_fixtures import _BASE, _flag_on  # noqa: F401


async def test_sandbox_list_is_scoped_to_the_callers_organisation(
    real_db_client, rm_headers
) -> None:
    """Organisation a sees only its own sandboxes, and organisation b sees only its own."""
    _, cred_a = await _machine_for(real_db_client, rm_headers(org="a"), name="a")
    _, cred_b = await _machine_for(real_db_client, rm_headers(org="b"), name="b")
    await _post(real_db_client, _STATUS, cred_a, _status(None, _sandbox("only-a")))
    await _post(real_db_client, _STATUS, cred_b, _status(None, _sandbox("only-b")))

    async def listed(org: str) -> list[str]:
        resp = await real_db_client.get(f"{_BASE}/sandboxes", headers=rm_headers(org=org))
        assert resp.status_code == 200
        return sorted(item["sandbox_id"] for item in (await resp.get_json())["data"])

    assert await listed("a") == ["only-a"]
    assert await listed("b") == ["only-b"]


async def test_same_sandbox_id_in_two_organisations_stops_only_its_own_machine(
    real_db_client, rm_headers
) -> None:
    """Both machines run sandbox s1. Only org b's stop is pending, so only org b's sync lists it."""
    machine_a, cred_a = await _machine_for(real_db_client, rm_headers(org="a"), name="a")
    machine_b, cred_b = await _machine_for(real_db_client, rm_headers(org="b"), name="b")
    await _post(real_db_client, _STATUS, cred_a, _status(None, _sandbox("s1")))
    await _post(real_db_client, _STATUS, cred_b, _status(None, _sandbox("s1")))
    stop = await real_db_client.post(
        f"{_BASE}/machines/{machine_b}/sandboxes/s1/stop", headers=rm_headers(org="b"), json={}
    )
    assert stop.status_code == 202
    sync_a = await (await _sync(real_db_client, cred_a)).get_json()
    sync_b = await (await _sync(real_db_client, cred_b)).get_json()
    assert sync_a["data"]["stop_sandbox_ids"] == []
    assert sync_b["data"]["stop_sandbox_ids"] == ["s1"]
    assert machine_a != machine_b
