"""Acceptance: one machine's full control-plane loop, through the real routes and a real database.

Runs on file-backed SQLite by default. The PostgreSQL case starts a throwaway ``postgres:16``
container and skips with a reason when Docker is not available, so it is never silently passed.

Flow: publish policies, enroll, sync, report status, upload audit (plus a retry), request a stop,
see the stop in the next sync, report the sandbox stopped, search the audit, revoke, then 410.
"""

# ruff: noqa: S603, S607, F811 -- docker CLI with fixed argv (no shell); fixture params shadow imports
from __future__ import annotations

import re
import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa

from services.management.app.models_sqlalchemy import Base
from shared.database.models import get_db
from tests.unit.management.ai_sandbox_agent_helpers import (
    _ETAG_RE,
    _audit_body,
    _event,
    _machine_for,
    _post,
    _publish_policies,
    _sandbox,
    _status,
    _sync,
)
from tests.unit.management.ai_sandbox_fixtures import (  # noqa: F401 -- registers fixtures
    _AGENT,
    _BASE,
    _flag_on,
    rm_headers,
)
from tests.unit.management.conftest import (  # noqa: F401 -- registers fixtures
    _credential_encryption_key,
    flask_app,
    mint_token,
)
from tests.unit.management.team_fixtures import (  # noqa: F401 -- registers fixtures
    _teamless_tokens_for_mock_db_tests,
    real_db_client,
    team_headers,
)

_STATUS = f"{_AGENT}/status"
_AUDIT = f"{_AGENT}/audit"
_PG_IMAGE = "postgres:16"


def _docker_ready() -> str | None:
    """Return None when a Docker daemon answers, else the reason to skip."""
    if shutil.which("docker") is None:
        return "Docker CLI not found; PostgreSQL acceptance case not run"
    probe = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=60)
    if probe.returncode != 0:
        return "Docker daemon not reachable; PostgreSQL acceptance case not run"
    return None


@pytest.fixture(scope="module")
def _postgres_url() -> Iterator[str]:
    """Start a disposable PostgreSQL container and yield its SQLAlchemy URL."""
    reason = _docker_ready()
    if reason:
        pytest.skip(reason)
    name = f"waddleai-ai-sandbox-acc-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", "--name", name,
            "-e", "POSTGRES_PASSWORD=acc", "-e", "POSTGRES_DB=acc",
            "-p", "127.0.0.1::5432", _PG_IMAGE,
        ],
        check=True, capture_output=True, text=True, timeout=300,
    )  # fmt: skip
    try:
        mapping = subprocess.run(
            ["docker", "port", name, "5432"], check=True, capture_output=True, text=True
        ).stdout.splitlines()[0]
        url = f"postgresql://postgres:acc@127.0.0.1:{mapping.rsplit(':', 1)[1]}/acc"
        engine = sa.create_engine(url)
        deadline = time.monotonic() + 90
        while True:
            try:
                with engine.connect():
                    break
            except sa.exc.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)
        engine.dispose()
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=120)


@pytest.fixture(params=["sqlite", "postgres"])
def real_schema_db(request, tmp_path):
    """Override the root fixture: the same schema on SQLite (file) or PostgreSQL (Docker)."""
    if request.param == "sqlite":
        url = f"sqlite:///{tmp_path}/acceptance.db"
    else:
        url = request.getfixturevalue("_postgres_url")
    engine = sa.create_engine(url)
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    engine.dispose()
    return get_db(url)


async def test_machine_loop_end_to_end(
    real_db_client,
    rm_headers,
    team_world,
    team_headers,
) -> None:
    """Policy -> enroll -> sync -> status -> audit -> stop -> sync -> stopped -> revoke -> 410."""
    w = team_world
    client = real_db_client
    await _publish_policies(client, w, team_headers)

    # Enroll one machine into team a1 with a single-use token.
    machine_id, credential = await _machine_for(
        client, rm_headers(), token_kwargs={"team_id": w.t["a1"]}
    )

    # Sync: the merged policy with the fixed poll values, and an ETag.
    first = await _sync(client, credential)
    assert first.status_code == 200
    first_data = (await first.get_json())["data"]
    assert first_data["poll_interval_s"] == 300
    assert first_data["stop_sandbox_ids"] == []
    applied = first_data["etag"]  # the policy's own etag, reported back as applied_etag
    http_etag = first.headers["ETag"]  # the HTTP validator covering policy and pending stops
    assert re.fullmatch(_ETAG_RE, http_etag)
    assert (await _sync(client, credential, if_none_match=http_etag)).status_code == 304

    # Status: the machine reports one running sandbox against the applied policy.
    status = await _post(client, _STATUS, credential, _status(applied, _sandbox("s1")))
    assert status.status_code == 200

    # Audit: first upload stores the event; the same batch again is deduplicated.
    event = _event("s1")
    first_upload = await _post(client, _AUDIT, credential, _audit_body(event, dropped=0))
    assert first_upload.status_code == 200
    assert (await first_upload.get_json())["data"]["accepted"] == 1
    retry = await _post(client, _AUDIT, credential, _audit_body(event, dropped=0))
    assert (await retry.get_json())["data"]["accepted"] == 0

    # Admin requests a stop; the next sync carries it and the ETag changes (no 304).
    stop = await client.post(
        f"{_BASE}/machines/{machine_id}/sandboxes/s1/stop", headers=rm_headers()
    )
    assert stop.status_code == 202
    after_stop = await _sync(client, credential, if_none_match=http_etag)
    assert after_stop.status_code == 200
    assert (await after_stop.get_json())["data"]["stop_sandbox_ids"] == ["s1"]
    assert after_stop.headers["ETag"] != http_etag

    # The machine reports it stopped; the stop leaves the pending list.
    stopped = await _post(
        client, _STATUS, credential, _status(applied, _sandbox("s1", state="stopped"))
    )
    assert stopped.status_code == 200
    cleared = (await (await _sync(client, credential)).get_json())["data"]
    assert cleared["stop_sandbox_ids"] == []

    # The admin audit search sees the uploaded event for this machine.
    search = await client.get(f"{_BASE}/audit?machine_id={machine_id}", headers=rm_headers())
    assert search.status_code == 200
    items = (await search.get_json())["data"]
    assert [row["event_id"] for row in items] == [event["event_id"]]
    assert items[0]["machine_id"] == machine_id

    # Revoke: the same credential is now refused with 410.
    revoked = await client.post(f"{_BASE}/machines/{machine_id}/revoke", headers=rm_headers())
    assert revoked.status_code == 200
    assert (await _sync(client, credential)).status_code == 410
