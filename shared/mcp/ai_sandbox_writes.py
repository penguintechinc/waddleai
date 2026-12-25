"""Write operations for the AI sandbox MCP admin tools.

Each write runs in one transaction with its audit row (``ai_sandbox_audit.write_audit_row``).
If the audit insert fails, the change rolls back. Every public method is wrapped by
``guard_driver_errors``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import sqlalchemy as sa
from sqlalchemy.exc import SQLAlchemyError

from shared.ai_sandbox import MAX_ERROR_FIELD_CHARS, PolicyError, parse_policy
from shared.mcp.adapters import _DbHelperMixin
from shared.mcp.ai_sandbox_audit import write_audit_row
from shared.mcp.ai_sandbox_errors import (
    AiSandboxConflictError,
    AiSandboxNotFoundError,
    is_expected_conflict,
)
from shared.mcp.ai_sandbox_guard import guard_driver_errors
from shared.mcp.ai_sandbox_rows import (
    GLOBAL_SCOPE_KEY,
    iso,
    policy_out,
    require_org,
    require_team,
    utc_now,
)
from shared.mcp.ai_sandbox_tables import (
    ai_sandbox_instances,
    ai_sandbox_machines,
    ai_sandbox_policies,
    ai_sandbox_policy_revisions,
)

_REVISION_CONFLICT = "revision conflict; reload and retry"
_TOOL_MANAGE = "manage_ai_sandbox_policy"
_TOOL_REVOKE = "revoke_ai_sandbox_machine"
_TOOL_STOP = "stop_ai_sandbox"


def _validate_document(document: dict[str, Any]) -> None:
    """Run the shared parser. A PolicyError keeps a bounded path and never the value."""
    try:
        parse_policy(document)
    except PolicyError as exc:
        path = exc.path[:MAX_ERROR_FIELD_CHARS]
        raise PolicyError(path, "invalid policy document") from None


def _next_revision(conn: sa.Connection, rev: Any, scope_key: str) -> int:
    """Return one past the highest revision recorded for ``scope_key``, tombstones included.

    Read inside the create transaction. A scope with no history starts at 1.
    """
    top = conn.execute(
        sa.select(sa.func.max(rev.c.revision)).where(rev.c.scope_key == scope_key)
    ).scalar()
    return int(top or 0) + 1


class AiSandboxWritesMixin(_DbHelperMixin):
    """The write tools' queries. Mixed into ``DbAiSandboxAdminService``."""

    @guard_driver_errors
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
        """Validation and existence come before any write."""
        if scope_type == "global":
            scope_key = GLOBAL_SCOPE_KEY
        elif scope_type == "org":
            scope_key = f"org:{org_id}"
        else:
            scope_key = f"team:{team_id}"
        if action == "put":
            if document is None:
                raise ValueError("document is required for a put")
            _validate_document(document)
        with self._engine.connect() as conn:
            if org_id is not None:
                require_org(conn, org_id)
            if team_id is not None and org_id is not None:
                require_team(conn, team_id, org_id)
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
        """Create after the highest recorded revision, or update at the expected revision."""
        t = ai_sandbox_policies
        rev = ai_sandbox_policy_revisions
        now = utc_now()
        with self._engine.begin() as conn:
            existing = (
                conn.execute(sa.select(t).where(t.c.scope_key == scope_key)).mappings().first()
            )
            if existing is None:
                if expected_revision not in (None, 0):
                    raise AiSandboxConflictError(_REVISION_CONFLICT)
                revision = _next_revision(conn, rev, scope_key)
                result = conn.execute(
                    t.insert().values(
                        scope_type=scope_type,
                        scope_key=scope_key,
                        organization_id=org_id,
                        team_id=team_id,
                        document=document,
                        revision=revision,
                        updated_by=actor,
                        created_at=now,
                        updated_at=now,
                    )
                )
                pk = result.inserted_primary_key
                if pk is None:
                    raise RuntimeError("policy insert returned no key")
                policy_id = int(pk[0])
                action = "created"
                status = 201
            else:
                # An update must name the revision it replaces. Missing, null and 0 only create.
                if expected_revision in (None, 0) or expected_revision != existing["revision"]:
                    raise AiSandboxConflictError(_REVISION_CONFLICT)
                expected = expected_revision
                policy_id = int(existing["id"])
                revision = int(existing["revision"]) + 1
                result = conn.execute(
                    t.update()
                    .where(t.c.id == policy_id, t.c.revision == expected)
                    .values(document=document, revision=revision, updated_by=actor, updated_at=now)
                )
                if result.rowcount != 1:
                    raise AiSandboxConflictError(_REVISION_CONFLICT)
                action = "updated"
                status = 200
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
            write_audit_row(
                conn,
                tool=_TOOL_MANAGE,
                status_code=status,
                user_id=actor,
                organization_id=org_id,
                resource_id=scope_key,
            )
            row = conn.execute(sa.select(t).where(t.c.id == policy_id)).mappings().first()
        return {"action": action, "policy": policy_out(row)}

    def _delete(
        self, scope_key: str, expected_revision: int | None, actor: int | None
    ) -> dict[str, Any]:
        """Remove the policy and write a tombstone and an audit row. Conditional on the revision."""
        if expected_revision is None or expected_revision < 1:
            # A delete must name the revision it removes, as the HTTP route requires.
            raise ValueError("expected_revision is required to delete a policy")
        t = ai_sandbox_policies
        rev = ai_sandbox_policy_revisions
        with self._engine.begin() as conn:
            row = conn.execute(sa.select(t).where(t.c.scope_key == scope_key)).mappings().first()
            if row is None:
                raise AiSandboxNotFoundError("policy not found")
            if expected_revision != row["revision"]:
                raise AiSandboxConflictError(_REVISION_CONFLICT)
            deleted = conn.execute(
                t.delete().where(t.c.id == row["id"], t.c.revision == row["revision"])
            )
            if deleted.rowcount != 1:
                raise AiSandboxConflictError(_REVISION_CONFLICT)
            tombstone = expected_revision + 1
            conn.execute(
                rev.insert().values(
                    policy_id=int(row["id"]),
                    organization_id=row["organization_id"],
                    scope_key=scope_key,
                    revision=tombstone,
                    document=None,
                    deleted=True,
                    changed_by=actor,
                    created_at=utc_now(),
                )
            )
            write_audit_row(
                conn,
                tool=_TOOL_MANAGE,
                status_code=200,
                user_id=actor,
                organization_id=row["organization_id"],
                resource_id=scope_key,
            )
        return {"action": "deleted", "scope_key": scope_key, "revision": tombstone}

    @guard_driver_errors
    async def revoke_machine(self, *, machine_id: str, actor: int | None) -> dict[str, Any]:
        """Revoke a machine. Idempotent: the first ``revoked_at`` is kept; each call is audited."""
        return await asyncio.to_thread(self._revoke_machine, machine_id, actor)

    def _revoke_machine(self, machine_id: str, actor: int | None) -> dict[str, Any]:
        """Stamp ``revoked_at`` only where it is unset, return the stored value, and audit it."""
        m = ai_sandbox_machines
        with self._engine.begin() as conn:
            conn.execute(
                m.update()
                .where(m.c.public_id == machine_id, m.c.revoked_at.is_(None))
                .values(revoked_at=utc_now())
            )
            row = conn.execute(
                sa.select(m.c.public_id, m.c.revoked_at, m.c.organization_id).where(
                    m.c.public_id == machine_id
                )
            ).first()
            if row is None:
                raise AiSandboxNotFoundError("machine not found")
            write_audit_row(
                conn,
                tool=_TOOL_REVOKE,
                status_code=200,
                user_id=actor,
                organization_id=int(row.organization_id),
                resource_id=machine_id,
            )
        return {
            "machine_id": row.public_id,
            "status": "revoked",
            "revoked_at": iso(row.revoked_at),
        }

    @guard_driver_errors
    async def stop_sandbox(
        self, *, machine_id: str, sandbox_id: str, actor: int | None
    ) -> dict[str, Any]:
        """Ask a running sandbox to stop. The first requester is kept. Repeats are audited."""
        return await asyncio.to_thread(self._stop_sandbox, machine_id, sandbox_id, actor)

    def _stop_sandbox(self, machine_id: str, sandbox_id: str, actor: int | None) -> dict[str, Any]:
        """Lock the machine row first, then read, then stamp only an unrequested running sandbox.

        ``updated_at`` is not touched: a stop request is recorded in the stop fields only.
        """
        m = ai_sandbox_machines
        i = ai_sandbox_instances
        now = utc_now()
        with self._engine.begin() as conn:
            # Lock the machine row before anything is read, so a concurrent revoke or stop
            # serialises behind this transaction. The self-assignment changes nothing.
            locked = conn.execute(
                m.update().where(m.c.public_id == machine_id).values(revoked_at=m.c.revoked_at)
            )
            if locked.rowcount != 1:
                raise AiSandboxNotFoundError("machine not found")
            machine = conn.execute(
                sa.select(m.c.id, m.c.revoked_at, m.c.organization_id).where(
                    m.c.public_id == machine_id
                )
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
                    .values(stop_requested_at=now, stop_requested_by=actor)
                )
                instance = (
                    conn.execute(sa.select(i).where(i.c.id == instance["id"])).mappings().first()
                )
                if instance is None or instance["state"] != "running":
                    raise AiSandboxConflictError("sandbox is already stopped")
            write_audit_row(
                conn,
                tool=_TOOL_STOP,
                status_code=202,
                user_id=actor,
                organization_id=int(machine.organization_id),
                resource_id=f"{machine_id}/{sandbox_id}",
            )
        return {
            "machine_id": machine_id,
            "sandbox_id": sandbox_id,
            "status": "accepted",
            "stop_requested_at": iso(instance["stop_requested_at"]),
            "stop_requested_by": instance["stop_requested_by"],
        }
