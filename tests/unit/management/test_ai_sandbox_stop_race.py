"""Stop requests against a concurrent change: the conditional stamp loses, and the answer follows.

The stop path reads the sandbox, then stamps it with ``_stamp_stop``, which only succeeds while the
row is running and unstamped. A rival change between the read and the stamp is simulated by
running it, on the same connection, just before the real stamp. That makes each interleaving
deterministic on the SQLite test schema, which cannot hold a second writer.
"""

from datetime import datetime

from sqlalchemy import delete, update

from services.management.app.api.v1 import ai_sandbox_sandboxes as sandboxes
from services.management.app.api.v1._ai_sandbox_common import model_table
from services.management.app.models_ai_sandbox import AISandboxInstance, AISandboxMachine
from tests.unit.management.ai_sandbox_agent_helpers import (
    _STATUS,
    _instances,
    _machine_for,
    _post,
    _sandbox,
    _status,
)
from tests.unit.management.ai_sandbox_fixtures import _BASE, _flag_on  # noqa: F401


def _stop_url(machine_id: str) -> str:
    return f"{_BASE}/machines/{machine_id}/sandboxes/s1/stop"


def _race_before_stamp(monkeypatch, rival) -> None:
    """Run ``rival(conn)`` on the request's connection just before the real stamp."""
    original = sandboxes._stamp_stop

    def racing(conn, *args, **kwargs):
        rival(conn)
        return original(conn, *args, **kwargs)

    monkeypatch.setattr(sandboxes, "_stamp_stop", racing)


async def _running_s1(client, rm_headers):
    machine_id, credential = await _machine_for(client, rm_headers(org="a"))
    resp = await _post(client, _STATUS, credential, _status(None, _sandbox("s1")))
    assert resp.status_code == 200
    return machine_id


async def test_stop_without_a_rival_is_202_control(real_db_client, rm_headers, team_world) -> None:
    """Control: with no rival change, the stop is accepted and stamped."""
    machine_id = await _running_s1(real_db_client, rm_headers)
    resp = await real_db_client.post(_stop_url(machine_id), headers=rm_headers(org="a"), json={})
    assert resp.status_code == 202
    assert _instances(team_world, machine_id)["s1"]["stop_requested_at"] is not None


async def test_rival_stamp_first_is_202_and_keeps_the_rival_stamp(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A rival stop lands first.

    Our conditional stamp loses, re-reads 'already requested' and answers 202,
    with the rival's time and actor kept.
    """
    machine_id = await _running_s1(real_db_client, rm_headers)
    rival_time = datetime(2026, 1, 1, 12, 0, 0)

    def rival(conn) -> None:
        instances = model_table(AISandboxInstance)
        conn.execute(
            update(instances)
            .where(instances.c.sandbox_id == "s1")
            .values(stop_requested_at=rival_time, stop_requested_by=99)
        )

    _race_before_stamp(monkeypatch, rival)
    resp = await real_db_client.post(_stop_url(machine_id), headers=rm_headers(org="a"), json={})
    assert resp.status_code == 202
    row = _instances(team_world, machine_id)["s1"]
    assert row["stop_requested_at"] == rival_time
    assert row["stop_requested_by"] == 99


async def test_rival_stopped_first_is_409(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """A sync or status report stops the sandbox first. The stamp loses and the answer is 409."""
    machine_id = await _running_s1(real_db_client, rm_headers)

    def rival(conn) -> None:
        instances = model_table(AISandboxInstance)
        conn.execute(
            update(instances).where(instances.c.sandbox_id == "s1").values(state="stopped")
        )

    _race_before_stamp(monkeypatch, rival)
    resp = await real_db_client.post(_stop_url(machine_id), headers=rm_headers(org="a"), json={})
    assert resp.status_code == 409
    row = _instances(team_world, machine_id)["s1"]
    assert row["state"] == "stopped"
    assert row["stop_requested_at"] is None


async def test_rival_removed_the_row_is_404(
    real_db_client, rm_headers, team_world, monkeypatch
) -> None:
    """The sandbox row disappears before the stamp. The answer is 404, not a server error."""
    machine_id = await _running_s1(real_db_client, rm_headers)

    def rival(conn) -> None:
        instances = model_table(AISandboxInstance)
        conn.execute(delete(instances).where(instances.c.sandbox_id == "s1"))

    _race_before_stamp(monkeypatch, rival)
    resp = await real_db_client.post(_stop_url(machine_id), headers=rm_headers(org="a"), json={})
    assert resp.status_code == 404


async def test_stop_locks_the_machine_before_it_reads_anything(
    real_db_client, rm_headers, team_world
) -> None:
    """Order: the first statement of a stop is the machine lock UPDATE, then the reads.

    A read before the lock can be served from a snapshot older than a rival's commit (MySQL
    REPEATABLE READ), which can turn a correct 409 into a 202. The MCP stop takes the lock first.
    """
    from sqlalchemy import event

    machine_id = await _running_s1(real_db_client, rm_headers)
    statements: list[str] = []

    def record(conn, cursor, statement, *args) -> None:
        statements.append(statement)

    engine = team_world.db.engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        resp = await real_db_client.post(
            _stop_url(machine_id), headers=rm_headers(org="a"), json={}
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert resp.status_code == 202
    table = model_table(AISandboxMachine).name
    machine_steps = [s.lstrip().upper() for s in statements if table in s]
    assert machine_steps, statements
    assert machine_steps[0].startswith("UPDATE"), statements
