"""Read queries for the AI sandbox MCP admin tools. Every query is bound, never string-built.

Each public method is wrapped by ``guard_driver_errors``, so a driver failure reaches the
client as a fixed message.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import sqlalchemy as sa

from shared.ai_sandbox import (
    PolicyError,
    effective_document,
    layers_etag,
    merge_policies,
    parse_policy,
)
from shared.ai_sandbox.applied import etag_from_stored, policy_current
from shared.ai_sandbox.layers import unset_fields
from shared.mcp.adapters import _DbHelperMixin
from shared.mcp.ai_sandbox_errors import AiSandboxStoredPolicyError
from shared.mcp.ai_sandbox_guard import guard_driver_errors
from shared.mcp.ai_sandbox_rows import (
    GLOBAL_SCOPE_KEY,
    STALE_AFTER,
    iso,
    json_value,
    machine_status,
    policy_out,
    require_org,
    require_team,
    utc_now,
)
from shared.mcp.ai_sandbox_tables import (
    ai_sandbox_audit_events,
    ai_sandbox_instances,
    ai_sandbox_machines,
    ai_sandbox_policies,
)

logger = logging.getLogger(__name__)


def _log_invalid_layers(keys: list[str], stored: dict[str, Any]) -> None:
    """Log which stored policy will not parse, by scope key only.

    Field paths and values come from the stored document, so neither is logged.
    """
    for key in keys:
        if key not in stored:
            continue
        try:
            parse_policy(json_value(stored[key]))
        except (PolicyError, ValueError):
            logger.warning("ai sandbox stored policy %s will not parse; its etag is null", key)


class AiSandboxReadsMixin(_DbHelperMixin):
    """The read tools' queries. Mixed into ``DbAiSandboxAdminService``."""

    @guard_driver_errors
    async def list_policies(self, *, org_id: int | None, limit: int, offset: int) -> dict[str, Any]:
        """Policies visible to ``org_id``, or every policy when it is None."""
        return await asyncio.to_thread(self._list_policies, org_id, limit, offset)

    def _list_policies(self, org_id: int | None, limit: int, offset: int) -> dict[str, Any]:
        """An org sees its own policies and the global one."""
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
        return {"total": int(total), "items": [policy_out(r) for r in rows]}

    @guard_driver_errors
    async def effective_policy(self, *, org_id: int, team_id: int | None) -> dict[str, Any]:
        """The merged policy for an org, optionally narrowed to a team, as the HTTP route serves."""
        return await asyncio.to_thread(self._effective_policy, org_id, team_id)

    def _effective_policy(self, org_id: int, team_id: int | None) -> dict[str, Any]:
        """Resolve tenancy, parse each stored layer, merge, and hash the result.

        ``unset_fields`` looks at the global and org layers only, as the HTTP route does, so a
        team-only field still reads as unset for the org view.
        """
        with self._engine.connect() as conn:
            require_org(conn, org_id)
            if team_id is not None:
                require_team(conn, team_id, org_id)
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
                policy = parse_policy(json_value(stored[key]))
            except PolicyError as exc:
                raise AiSandboxStoredPolicyError(key, exc.path or "document") from None
            layers.append(policy)
            if not key.startswith("team:"):
                org_layers.append(policy)
        document = effective_document(merge_policies(layers))
        return {
            "document": document,
            "etag": layers_etag(layers),
            "unset_fields": unset_fields(org_layers),
        }

    @guard_driver_errors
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
        """The status filter mirrors ``machine_status``."""
        m = ai_sandbox_machines
        now = utc_now()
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
            etags = self._pair_etags(conn, rows)
        items = []
        for r in rows:
            pair = (int(r["organization_id"]), None if r["team_id"] is None else int(r["team_id"]))
            revoked = r["revoked_at"] is not None
            items.append(
                {
                    "machine_id": r["public_id"],
                    "name": r["name"],
                    "platform": r["platform"],
                    "module_version": r["module_version"],
                    "organization_id": pair[0],
                    "team_id": pair[1],
                    "status": machine_status(r, now),
                    "last_seen_at": iso(r["last_seen_at"]),
                    "created_at": iso(r["created_at"]),
                    "revoked_at": iso(r["revoked_at"]),
                    "applied_etag": r["applied_etag"],
                    "last_error": r["last_error"],
                    "policy_current": policy_current(
                        r["applied_etag"], etags.get(pair), revoked=revoked
                    ),
                }
            )
        return {"total": int(total), "items": items}

    @staticmethod
    def _pair_etags(conn: Any, rows: Any) -> dict[tuple[int, int | None], str | None]:
        """One effective etag per (organisation, team) among rows that applied one, read once each.

        The layers are the global, org and team policies in that order, the same ones the HTTP
        list reads. An invalid stored layer gives None for that pair, never an error.
        """
        pairs = {
            (int(r["organization_id"]), None if r["team_id"] is None else int(r["team_id"]))
            for r in rows
            if r["applied_etag"] is not None and r["revoked_at"] is None
        }
        t = ai_sandbox_policies
        etags: dict[tuple[int, int | None], str | None] = {}
        for org_id, team_id in pairs:
            keys = [GLOBAL_SCOPE_KEY, f"org:{org_id}"]
            if team_id is not None:
                keys.append(f"team:{team_id}")
            stored = {
                row.scope_key: row.document
                for row in conn.execute(
                    sa.select(t.c.scope_key, t.c.document).where(t.c.scope_key.in_(keys))
                )
            }
            etag = etag_from_stored([stored[k] for k in keys if k in stored])
            if etag is None:
                _log_invalid_layers(keys, stored)
            etags[(org_id, team_id)] = etag
        return etags

    @guard_driver_errors
    async def list_sandboxes(
        self,
        *,
        org_id: int | None,
        machine_id: str | None,
        state: str | None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """Sandbox instances, newest update first, with their machine's public id."""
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
        """Newest ``updated_at`` first, with ``id`` as the tiebreak, as the HTTP route orders."""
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
        join = i.join(m, i.c.machine_id == m.c.id)
        with self._engine.connect() as conn:
            total = conn.execute(
                sa.select(sa.func.count()).select_from(join).where(where)
            ).scalar_one()
            rows = (
                conn.execute(
                    sa.select(i, m.c.public_id)
                    .select_from(join)
                    .where(where)
                    .order_by(i.c.updated_at.desc(), i.c.id.desc())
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
                "started_at": iso(r["started_at"]),
                "stop_requested_at": iso(r["stop_requested_at"]),
                "stop_requested_by": r["stop_requested_by"],
                "updated_at": iso(r["updated_at"]),
            }
            for r in rows
        ]
        return {"total": int(total), "items": items}

    @guard_driver_errors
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
        """``since`` is inclusive, ``until`` exclusive. The org filter is always applied."""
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
                "occurred_at": iso(r["occurred_at"]),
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
