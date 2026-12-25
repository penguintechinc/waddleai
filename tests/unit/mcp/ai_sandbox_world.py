"""Seeded real-schema database for the AI sandbox MCP admin tests.

Built on the ``real_schema_db`` fixture from ``tests/conftest.py``: SQLite created from
``Base.metadata`` with no mocks, so the tables and constraints are the production ones.
Rows are inserted through the real model tables. Hash values are distinctive markers so a
test can prove they never reach a tool output.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import sqlalchemy as sa

from services.management.app.models_sqlalchemy import Base
from shared.ai_sandbox import effective_document, merge_policies, parse_policy

CREDENTIAL_HASH = "c1" * 32
PENDING_HASH = "d2" * 32
TOKEN_HASH = "e3" * 32
ALL_HASHES = (CREDENTIAL_HASH, PENDING_HASH, TOKEN_HASH)
ADMIN_USER_ID = 7

GOOD_DOC: dict[str, Any] = {
    "version": 1,
    "network": {
        "endpoints": [
            {
                "host": "api.example.com",
                "port": 443,
                "binaries": ["/usr/bin/curl"],
                "allow_private": False,
            }
        ]
    },
    "credentials": ["github-token"],
    "resources": {"cpus": 4},
}


def _now() -> datetime:
    """Naive UTC now, as the schema stores timestamps."""
    return datetime.now(UTC).replace(tzinfo=None)


@dataclasses.dataclass
class World:
    """Ids and public machine ids of the seeded rows."""

    db: Any
    org_a: int
    org_b: int
    team_a1: int
    team_b1: int
    machine_a: str
    machine_b: str
    token_a: int


def _table(name: str) -> sa.Table:
    """A real model table by name."""
    return Base.metadata.tables[name]


def seed_world(db: Any) -> World:
    """Two organisations, a team in each, one machine and one token per organisation.

    Machine ``machine_a`` runs a sandbox ``sbx-1`` that is running and unstamped. Machine
    ``machine_b`` belongs to organisation B and is unseen, so it reads as stale.
    """
    now = _now()
    org_a = int(db.organizations.insert(name="alpha", enabled=True))
    org_b = int(db.organizations.insert(name="beta", enabled=True))
    team_a1 = int(db.teams.insert(organization_id=org_a, name="a1", enabled=True))
    team_b1 = int(db.teams.insert(organization_id=org_b, name="b1", enabled=True))
    machine_a = "11111111-1111-4111-8111-111111111111"
    machine_b = "22222222-2222-4222-8222-222222222222"
    machines = _table("ai_sandbox_machines")
    instances = _table("ai_sandbox_instances")
    tokens = _table("ai_sandbox_enrollment_tokens")
    with db.engine.begin() as conn:
        for public_id, org_id, team_id, seen in (
            (machine_a, org_a, team_a1, now),
            (machine_b, org_b, team_b1, None),
        ):
            result = conn.execute(
                machines.insert().values(
                    public_id=public_id,
                    organization_id=org_id,
                    team_id=team_id,
                    name=f"box-{org_id}",
                    platform="linux",
                    module_version="1.0.0",
                    credential_hash=CREDENTIAL_HASH,
                    pending_credential_hash=PENDING_HASH,
                    credential_expires_at=now + timedelta(days=30),
                    last_seen_at=seen,
                    created_at=now - timedelta(hours=1),
                )
            )
            if public_id == machine_a:
                machine_a_id = int(result.inserted_primary_key[0])
        conn.execute(
            instances.insert().values(
                machine_id=machine_a_id,
                sandbox_id="sbx-1",
                agent="claude-code",
                state="running",
                started_at=now,
                updated_at=now,
            )
        )
        token_result = conn.execute(
            tokens.insert().values(
                organization_id=org_a,
                team_id=None,
                token_hash=TOKEN_HASH,
                label="laptop",
                created_by=ADMIN_USER_ID,
                expires_at=now + timedelta(hours=1),
                created_at=now,
            )
        )
        token_a = int(token_result.inserted_primary_key[0])
    return World(
        db=db,
        org_a=org_a,
        org_b=org_b,
        team_a1=team_a1,
        team_b1=team_b1,
        machine_a=machine_a,
        machine_b=machine_b,
        token_a=token_a,
    )


def insert_raw_policy(db: Any, scope_key: str, document: Any, org_id: int | None) -> None:
    """Store a policy row without validation, to model a document that no longer parses."""
    now = _now()
    with db.engine.begin() as conn:
        conn.execute(
            _table("ai_sandbox_policies")
            .insert()
            .values(
                scope_type=scope_key.split(":")[0],
                scope_key=scope_key,
                organization_id=org_id,
                team_id=None,
                document=document,
                revision=1,
                updated_by=ADMIN_USER_ID,
                created_at=now,
                updated_at=now,
            )
        )


def expected_effective(layers: list[Any]) -> dict[str, Any]:
    """The effective document built from shared functions, for parity checks."""
    return effective_document(merge_policies([parse_policy(d) for d in layers]))


@pytest.fixture
def world(real_schema_db) -> World:
    """A seeded real-schema world."""
    return seed_world(real_schema_db)
