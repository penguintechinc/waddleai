"""Database adapter for the AI sandbox MCP admin tools.

Every query is a SQLAlchemy Core expression with bound parameters, so the same code runs on
PostgreSQL, MariaDB/MySQL and SQLite. Writes are synchronous and run in a thread. A policy and
its revision row are written in one transaction. The stop transaction locks the machine row
before it reads anything.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from shared.ai_sandbox import (
    PolicyError,
    effective_document,
    merge_policies,
    parse_policy,
    policy_etag,
)
from shared.ai_sandbox.layers import unset_fields
from shared.mcp.adapters import _DbHelperMixin
from shared.mcp.ai_sandbox_errors import (
    AiSandboxConflictError,
    AiSandboxNotFoundError,
    AiSandboxStoredPolicyError,
    is_expected_conflict,
)
from shared.mcp.ai_sandbox_tables import (
    ai_sandbox_audit_events,
    ai_sandbox_instances,
    ai_sandbox_machines,
    ai_sandbox_policies,
    ai_sandbox_policy_revisions,
    organizations,
    teams,
)

GLOBAL_SCOPE_KEY = "global"
STALE_AFTER = timedelta(minutes=15)


def _now() -> datetime:
    """Naive UTC now, as the schema stores timestamps."""
    return datetime.now(UTC).replace(tzinfo=None)


def _iso(value: datetime | None) -> str | None:
    """ISO 8601 text, or None when unset."""
    return value.isoformat() if value is not None else None


def _json(value: Any) -> Any:
    """A JSON column read back as text on some drivers, as a mapping everywhere else."""
    return json.loads(value) if isinstance(value, str) else value


def _policy_out(row: Any) -> dict[str, Any]:
    """The public shape of one policy. Never a hash."""
    return {
        "id": int(row["id"]),
        "scope_type": row["scope_type"],
        "scope_key": row["scope_key"],
        "organization_id": row["organization_id"],
        "team_id": row["team_id"],
        "revision": int(row["revision"]),
        "document": _json(row["document"]),
        "updated_by": row["updated_by"],
        "updated_at": _iso(row["updated_at"]),
    }


def _machine_status(row: Any, now: datetime) -> str:
    """Revoked, else stale when last contact is old, else active. Matches the HTTP routes."""
    if row["revoked_at"] is not None:
        return "revoked"
    last_contact = row["last_seen_at"] or row["created_at"]
    return "stale" if last_contact < now - STALE_AFTER else "active"


class DbAiSandboxAdminService(_DbHelperMixin):
    """Reads and writes the AI sandbox tables for the MCP admin tools."""

    def __init__(self, db: Any) -> None:
        """Bind to the database engine behind ``db``."""
        super().__init__(db)

    # --- policies ----------------------------------------------------

    async def list_policies(self, *, org_id: int | None, limit: int, offset: int) -> dict[str, Any]:
        """Policies visible to ``org_id``, or every policy when it is None."""
        return await asyncio.to_thread(self._list_policies, org_id, limit, offset)

    def _list_policies(self, org_id: int | None, limit: int, offset: int) -> dict[str, Any]:
        """Sync body of ``list_policies``. An org sees its own policies and the global one."""
        t = ai_sandbox_policies
        cond = (
            sa.true()
            if org_id is None
            else sa.or_(t.c.organization_id == org_id, t.c.scope_key == GLOBAL_SCOPE_KEY)
        )
        with self._engine.connect() as conn:
            total = conn.execute(sa.select(sa.func.count()).select_from(t).where(cond)).scalar_one()
            rows = (
                conn.execute(sa.select(t).where(cond).order_by(t.c.id).limit(limit).offset(offset))
                .mappings()
                .all()
            )
        return {"total": int(total), "items": [_policy_out(r) for r in rows]}

    async def effective_policy(self, *, org_id: int, team_id: int | None) -> dict[str, Any]:
        """The merged policy for an org, optionally narrowed to a team, as the HTTP route serves."""
        return await asyncio.to_thread(self._effective_policy, org_id, team_id)

    def _effective_policy(self, org_id: int, team_id: int | None) -> dict[str, Any]:
        """Resolve tenancy, parse each stored layer, merge, and hash the result."""
        with self._engine.connect() as conn:
            self._require_org(conn, org_id)
            if team_id is not None:
                self._require_team(conn, team_id, org_id)
            keys = [GLOBAL_SCOPE_KEY, f"org:{org_id}"]
            if team_id is not None:
                keys.append(f"team:{team_id}")
            t = ai_sandbox_policies
            stored = {
                row.scope_key: row.document
                for row in conn.execute(
                    sa.select(t.c.scope_key, t.c.document).where(t.c.scope_key.in_(keys))
                )
            }
        layers = []
        org_layers = []
        for key in keys:
            if key not in stored:
                continue
            try:
                policy = parse_policy(_json(stored[key]))
            except PolicyError as exc:
                raise AiSandboxStoredPolicyError(key, exc.path or "document") from None
            layers.append(policy)
            if not key.startswith("team:"):
                org_layers.append(policy)
        document = effective_document(merge_policies(layers))
        return {
            "document": document,
            "etag": policy_etag(document),
            "unset_fields": unset_fields(org_layers),
        }

    async def manage_policy(
        self,
        *,
        action: str,
        scope_type: str,
        org_id: int | None,
        team_id: int | None,
        document: dict[str, Any] | None,
        expected_revision: int | None,
        actor: int | None,
    ) -> dict[str, Any]:
        """Create, update or delete one policy scope, as the HTTP routes do."""
        return await asyncio.to_thread(
            self._manage_policy,
            action,
            scope_type,
            org_id,
            team_id,
            document,
            expected_revision,
            actor,
        )

    def _manage_policy(
        self,
        action: str,
        scope_type: str,
        org_id: int | None,
        team_id: int | None,
        document: dict[str, Any] | None,
        expected_revision: int | None,
        actor: int | None,
    ) -> dict[str, Any]:
        """Sync body of ``manage_policy``. Validation and existence come before any write."""
        if scope_type == "global":
            scope_key = GLOBAL_SCOPE_KEY
        elif scope_type == "org":
            scope_key = f"org:{org_id}"
        else:
            scope_key = f"team:{team_id}"
        if action == "put":
            if document is None:
                raise ValueError("document is required for a put")
            parse_policy(document)
        with self._engine.connect() as conn:
            if org_id is not None:
                self._require_org(conn, org_id)
            if team_id is not None and org_id is not None:
                self._require_team(conn, team_id, org_id)
        try:
            if action == "put":
                return self._put(
                    scope_type, scope_key, org_id, team_id, document, expected_revision, actor
                )
            return self._delete(scope_key, expected_revision, actor)
        except SQLAlchemyError as exc:
            if is_expected_conflict(exc):
                raise AiSandboxConflictError("policy write conflicts with stored data") from None
            raise RuntimeError("ai sandbox policy write failed") from None

    def _put(
        self,
        scope_type: str,
        scope_key: str,
        org_id: int | None,
        team_id: int | None,
        document: dict[str, Any] | None,
        expected_revision: int | None,
        actor: int | None,
    ) -> dict[str, Any]:
        """Create at revision 1 or update at the expected revision, with its revision row."""
        t = ai_sandbox_policies
        rev = ai_sandbox_policy_revisions
        now = _now()
        with self._engine.begin() as conn:
            existing = (
                conn.execute(sa.select(t).where(t.c.scope_key == scope_key)).mappings().first()
            )
            if existing is None:
                if expected_revision not in (None, 0):
                    raise AiSandboxConflictError("revision conflict; reload and retry")
                result = conn.execute(
                    t.insert().values(
                        scope_type=scope_type,
                        scope_key=scope_key,
                        organization_id=org_id,
                        team_id=team_id,
                        document=document,
                        revision=1,
                        updated_by=actor,
                        created_at=now,
                        updated_at=now,
                    )
                )
                pk = result.inserted_primary_key
                if pk is None:
                    raise RuntimeError("policy insert returned no key")
                policy_id = int(pk[0])
                revision = 1
                action = "created"
            else:
                expected = existing["revision"] if expected_revision is None else expected_revision
                if expected != existing["revision"]:
                    raise AiSandboxConflictError("revision conflict; reload and retry")
                policy_id = int(existing["id"])
                revision = int(existing["revision"]) + 1
                result = conn.execute(
                    t.update()
                    .where(t.c.id == policy_id, t.c.revision == expected)
                    .values(document=document, revision=revision, updated_by=actor, updated_at=now)
                )
                if result.rowcount != 1:
                    raise AiSandboxConflictError("revision conflict; reload and retry")
                action = "updated"
            conn.execute(
                rev.insert().values(
                    policy_id=policy_id,
                    organization_id=org_id,
                    scope_key=scope_key,
                    revision=revision,
                    document=document,
                    deleted=False,
                    changed_by=actor,
                    created_at=now,
                )
            )
            row = conn.execute(sa.select(t).where(t.c.id == policy_id)).mappings().first()
        return {"action": action, "policy": _policy_out(row)}

    def _delete(
        self, scope_key: str, expected_revision: int | None, actor: int | None
    ) -> dict[str, Any]:
        """Remove the policy and write a tombstone. Conditional on the revision just read."""
        t = ai_sandbox_policies
        rev = ai_sandbox_policy_revisions
        with self._engine.begin() as conn:
            row = conn.execute(sa.select(t).where(t.c.scope_key == scope_key)).mappings().first()
            if row is None:
                raise AiSandboxNotFoundError("policy not found")
            if expected_revision is not None and expected_revision != row["revision"]:
                raise AiSandboxConflictError("revision conflict; reload and retry")
            deleted = conn.execute(
                t.delete().where(t.c.id == row["id"], t.c.revision == row["revision"])
            )
            if deleted.rowcount != 1:
                raise AiSandboxConflictError("revision conflict; reload and retry")
            tombstone = int(row["revision"]) + 1
            conn.execute(
                rev.insert().values(
                    policy_id=int(row["id"]),
                    organization_id=row["organization_id"],
                    scope_key=scope_key,
                    revision=tombstone,
                    document=None,
                    deleted=True,
                    changed_by=actor,
                    created_at=_now(),
                )
            )
        return {"action": "deleted", "scope_key": scope_key, "revision": tombstone}

    # --- machines ----------------------------------------------------

    async def list_machines(
        self,
        *,
        org_id: int | None,
        team_id: int | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Machines in scope, with status computed as the HTTP route computes it."""
        return await asyncio.to_thread(self._list_machines, org_id, team_id, status, limit, offset)

    def _list_machines(
        self,
        org_id: int | None,
        team_id: int | None,
        status: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Sync body of ``list_machines``. The status filter mirrors ``_machine_status``."""
        m = ai_sandbox_machines
        now = _now()
        cutoff = now - STALE_AFTER
        conds: list[Any] = []
        if org_id is not None:
            conds.append(m.c.organization_id == org_id)
        if team_id is not None:
            conds.append(m.c.team_id == team_id)
        never_old = sa.and_(m.c.last_seen_at.is_(None), m.c.created_at < cutoff)
        never_recent = sa.and_(m.c.last_seen_at.is_(None), m.c.created_at >= cutoff)
        stale = sa.or_(m.c.last_seen_at < cutoff, never_old)
        active = sa.or_(m.c.last_seen_at >= cutoff, never_recent)
        if status == "revoked":
            conds.append(m.c.revoked_at.is_not(None))
        elif status == "active":
            conds.append(sa.and_(m.c.revoked_at.is_(None), active))
        elif status == "stale":
            conds.append(sa.and_(m.c.revoked_at.is_(None), stale))
        where = sa.and_(sa.true(), *conds)
        with self._engine.connect() as conn:
            total = conn.execute(
                sa.select(sa.func.count()).select_from(m).where(where)
            ).scalar_one()
            rows = (
                conn.execute(sa.select(m).where(where).order_by(m.c.id).limit(limit).offset(offset))
                .mappings()
                .all()
            )
        items = [
            {
                "machine_id": r["public_id"],
                "name": r["name"],
                "platform": r["platform"],
                "module_version": r["module_version"],
                "organization_id": int(r["organization_id"]),
                "team_id": None if r["team_id"] is None else int(r["team_id"]),
                "status": _machine_status(r, now),
                "last_seen_at": _iso(r["last_seen_at"]),
                "created_at": _iso(r["created_at"]),
                "revoked_at": _iso(r["revoked_at"]),
            }
            for r in rows
        ]
        return {"total": int(total), "items": items}

    async def revoke_machine(self, *, machine_id: str) -> dict[str, Any]:
        """Revoke a machine. Idempotent: the first ``revoked_at`` is kept."""
        return await asyncio.to_thread(self._revoke_machine, machine_id)

    def _revoke_machine(self, machine_id: str) -> dict[str, Any]:
        """Stamp ``revoked_at`` only where it is unset, then return the stored value."""
        m = ai_sandbox_machines
        with self._engine.begin() as conn:
            conn.execute(
                m.update()
                .where(m.c.public_id == machine_id, m.c.revoked_at.is_(None))
                .values(revoked_at=_now())
            )
            row = conn.execute(
                sa.select(m.c.public_id, m.c.revoked_at).where(m.c.public_id == machine_id)
            ).first()
        if row is None:
            raise AiSandboxNotFoundError("machine not found")
        return {
            "machine_id": row.public_id,
            "status": "revoked",
            "revoked_at": _iso(row.revoked_at),
        }

    # --- sandboxes ---------------------------------------------------

    async def list_sandboxes(
        self,
        *,
        org_id: int | None,
        machine_id: str | None,
        state: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Sandbox instances, newest first by id, with their machine's public id."""
        return await asyncio.to_thread(
            self._list_sandboxes, org_id, machine_id, state, limit, offset
        )

    def _list_sandboxes(
        self,
        org_id: int | None,
        machine_id: str | None,
        state: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Sync body of ``list_sandboxes``."""
        i = ai_sandbox_instances
        m = ai_sandbox_machines
        conds: list[Any] = [i.c.machine_id == m.c.id]
        if org_id is not None:
            conds.append(m.c.organization_id == org_id)
        if machine_id is not None:
            conds.append(m.c.public_id == machine_id)
        if state is not None:
            conds.append(i.c.state == state)
        where = sa.and_(*conds)
        with self._engine.connect() as conn:
            total = conn.execute(
                sa.select(sa.func.count())
                .select_from(i)
                .join(m, i.c.machine_id == m.c.id)
                .where(where)
            ).scalar_one()
            rows = (
                conn.execute(
                    sa.select(i, m.c.public_id)
                    .select_from(i.join(m, i.c.machine_id == m.c.id))
                    .where(where)
                    .order_by(i.c.id)
                    .limit(limit)
                    .offset(offset)
                )
                .mappings()
                .all()
            )
        items = [
            {
                "machine_id": r["public_id"],
                "sandbox_id": r["sandbox_id"],
                "agent": r["agent"],
                "state": r["state"],
                "started_at": _iso(r["started_at"]),
                "stop_requested_at": _iso(r["stop_requested_at"]),
                "stop_requested_by": r["stop_requested_by"],
                "updated_at": _iso(r["updated_at"]),
            }
            for r in rows
        ]
        return {"total": int(total), "items": items}

    async def stop_sandbox(
        self, *, machine_id: str, sandbox_id: str, actor: int | None
    ) -> dict[str, Any]:
        """Ask a running sandbox to stop. The first requester is kept."""
        return await asyncio.to_thread(self._stop_sandbox, machine_id, sandbox_id, actor)

    def _stop_sandbox(self, machine_id: str, sandbox_id: str, actor: int | None) -> dict[str, Any]:
        """Lock the machine row first, then read, then stamp only an unrequested running sandbox."""
        m = ai_sandbox_machines
        i = ai_sandbox_instances
        now = _now()
        with self._engine.begin() as conn:
            # Lock the machine row before anything is read, so a concurrent revoke or stop
            # serialises behind this transaction. The self-assignment changes nothing.
            locked = conn.execute(
                m.update().where(m.c.public_id == machine_id).values(revoked_at=m.c.revoked_at)
            )
            if locked.rowcount != 1:
                raise AiSandboxNotFoundError("machine not found")
            machine = conn.execute(
                sa.select(m.c.id, m.c.revoked_at).where(m.c.public_id == machine_id)
            ).first()
            if machine is None:
                raise AiSandboxNotFoundError("machine not found")
            if machine.revoked_at is not None:
                raise AiSandboxConflictError("machine is revoked")
            instance = (
                conn.execute(
                    sa.select(i).where(i.c.machine_id == machine.id, i.c.sandbox_id == sandbox_id)
                )
                .mappings()
                .first()
            )
            if instance is None:
                raise AiSandboxNotFoundError("sandbox not found")
            if instance["state"] != "running":
                raise AiSandboxConflictError("sandbox is already stopped")
            if instance["stop_requested_at"] is None:
                conn.execute(
                    i.update()
                    .where(
                        i.c.id == instance["id"],
                        i.c.state == "running",
                        i.c.stop_requested_at.is_(None),
                    )
                    .values(stop_requested_at=now, stop_requested_by=actor, updated_at=now)
                )
                instance = (
                    conn.execute(sa.select(i).where(i.c.id == instance["id"])).mappings().first()
                )
                if instance is None or instance["state"] != "running":
                    raise AiSandboxConflictError("sandbox is already stopped")
        return {
            "machine_id": machine_id,
            "sandbox_id": sandbox_id,
            "status": "accepted",
            "stop_requested_at": _iso(instance["stop_requested_at"]),
            "stop_requested_by": instance["stop_requested_by"],
        }

    # --- audit -------------------------------------------------------

    async def search_audit(
        self,
        *,
        org_id: int | None,
        machine_id: str | None,
        sandbox_id: str | None,
        allowed: bool | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Audit decisions, newest first. Host and path fields are untrusted text."""
        return await asyncio.to_thread(
            self._search_audit,
            org_id,
            machine_id,
            sandbox_id,
            allowed,
            since,
            until,
            limit,
            offset,
        )

    def _search_audit(
        self,
        org_id: int | None,
        machine_id: str | None,
        sandbox_id: str | None,
        allowed: bool | None,
        since: datetime | None,
        until: datetime | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Sync body of ``search_audit``. ``since`` is inclusive, ``until`` exclusive."""
        a = ai_sandbox_audit_events
        m = ai_sandbox_machines
        conds: list[Any] = [a.c.machine_id == m.c.id]
        if org_id is not None:
            conds.append(a.c.organization_id == org_id)
        if machine_id is not None:
            conds.append(m.c.public_id == machine_id)
        if sandbox_id is not None:
            conds.append(a.c.sandbox_id == sandbox_id)
        if allowed is not None:
            conds.append(a.c.allowed == allowed)
        if since is not None:
            conds.append(a.c.occurred_at >= since)
        if until is not None:
            conds.append(a.c.occurred_at < until)
        where = sa.and_(*conds)
        join = a.join(m, a.c.machine_id == m.c.id)
        with self._engine.connect() as conn:
            total = conn.execute(
                sa.select(sa.func.count()).select_from(join).where(where)
            ).scalar_one()
            rows = (
                conn.execute(
                    sa.select(a, m.c.public_id)
                    .select_from(join)
                    .where(where)
                    .order_by(a.c.occurred_at.desc(), a.c.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
                .mappings()
                .all()
            )
        items = [
            {
                "event_id": r["event_id"],
                "machine_id": r["public_id"],
                "sandbox_id": r["sandbox_id"],
                "occurred_at": _iso(r["occurred_at"]),
                "host": r["host"],
                "port": r["port"],
                "binary_path": r["binary_path"],
                "allowed": bool(r["allowed"]),
                "matched_rule": r["matched_rule"],
                "reason": r["reason"],
            }
            for r in rows
        ]
        return {"total": int(total), "items": items}

    # --- shared checks -----------------------------------------------

    @staticmethod
    def _require_org(conn: sa.Connection, org_id: int) -> None:
        """Raise NotFound unless the organisation exists."""
        if (
            conn.execute(sa.select(organizations.c.id).where(organizations.c.id == org_id)).first()
            is None
        ):
            raise AiSandboxNotFoundError("organization not found")

    @staticmethod
    def _require_team(conn: sa.Connection, team_id: int, org_id: int) -> None:
        """Raise NotFound unless the team exists and belongs to ``org_id``."""
        found = conn.execute(
            sa.select(teams.c.id).where(teams.c.id == team_id, teams.c.organization_id == org_id)
        ).first()
        if found is None:
            raise AiSandboxNotFoundError("team not found in organization")
