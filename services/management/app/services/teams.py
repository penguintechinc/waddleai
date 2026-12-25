"""Team and membership business rules (teams spec §5, §10; D2/D3/D7).

Pure database logic with no HTTP: the routes in ``api/v1/teams.py`` authorize first, then call
these. Every mutator that changes who acts in which team returns the user ids whose proxy
auth-cache entries it staled, so the caller can invalidate them (D7).

Decisions encoded here (each has a test in ``test_team_service.py``):

* D2 -- one team per (user, tenant): checked here for a clear 409 and enforced again by the
  ``UNIQUE(user_id, organization_id)`` constraint, which also closes a concurrent-add race.
* No explicit rollback after a caught ``IntegrityError``: penguin-dal runs every statement in
  its own ``engine.begin()`` transaction (``DB`` has no ``rollback()``), so the failed statement
  is already rolled back and no aborted transaction can leak into the next call. The exception
  is ``delete_team``, which runs every statement it issues on one connection in one transaction
  (see its docstring); other mutators still commit statement by statement.
* D3 -- joining a team adopts the user's unbound (NULL-team) keys; leaving or deleting unbinds.
* A team that has an owner always keeps one; only an owner (or org admin) may grant, hold, edit
  or remove ``owner`` -- a team Admin cannot escalate.
"""

from datetime import datetime
from typing import Any

from penguin_dal.db import DB
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from shared.auth.rbac import ROLE_PERMISSIONS, Permission, Role, TeamRole

from ..models_ai_sandbox import (
    AISandboxEnrollmentToken,
    AISandboxMachine,
    AISandboxPolicy,
    AISandboxPolicyRevision,
)

_ROLES = frozenset(r.value for r in TeamRole)
_MAX_NAME = 255

#: Name of the team every organization gets (migration 024 seeds it for existing orgs;
#: the org-create route and the bootstrap seed it for new ones).
DEFAULT_TEAM_NAME = "Default"


class TeamError(Exception):
    """A team rule violation; carries the HTTP status the route should answer with."""

    def __init__(self, message: str, status: int) -> None:
        """Record the user-facing message and the HTTP status to answer with."""
        super().__init__(message)
        self.message = message
        self.status = status


def _clean_name(name: object) -> str:
    """Trim a team name and enforce 1-255 characters."""
    cleaned = name.strip() if isinstance(name, str) else ""
    if not cleaned or len(cleaned) > _MAX_NAME:
        raise TeamError(f"name must be 1-{_MAX_NAME} characters", 400)
    return cleaned


def _managed_orgs(user: Any) -> list[int]:
    """Normalize ``users.managed_orgs`` (JSON list, CSV string or None) to ``list[int]``."""
    raw = user.managed_orgs
    if not raw:
        return []
    if isinstance(raw, str):
        return [int(x) for x in raw.replace("|", ",").split(",") if x.strip().isdigit()]
    return [int(x) for x in raw]


def get_member(database: DB, team_id: int, user_id: int) -> Any:
    """Return the ``team_members`` row for (team, user), or ``None``."""
    return (
        database(
            (database.team_members.team_id == team_id) & (database.team_members.user_id == user_id)
        )
        .select()
        .first()
    )


def member_user_ids(database: DB, team_id: int) -> list[int]:
    """Return the user ids of every member of ``team_id``."""
    rows = database(database.team_members.team_id == team_id).select()
    return [int(r.user_id) for r in rows]


def _owner_ids(database: DB, team_id: int) -> list[int]:
    """Return the user ids currently holding ``owner`` in ``team_id``."""
    rows = database(
        (database.team_members.team_id == team_id) & (database.team_members.team_role == "owner")
    ).select()
    return [int(r.user_id) for r in rows]


def _name_taken(database: DB, org_id: int, name: str, exclude_id: int | None = None) -> bool:
    """True if another team in ``org_id`` already uses ``name``."""
    query = (database.teams.organization_id == org_id) & (database.teams.name == name)
    if exclude_id is not None:
        query = query & (database.teams.id != exclude_id)
    return bool(database(query).count())


def create_team(database: DB, org_id: int, name: object) -> int:
    """Create an enabled team in ``org_id`` and return its id (409 on a duplicate name)."""
    cleaned = _clean_name(name)
    if _name_taken(database, org_id, cleaned):
        raise TeamError("A team with that name already exists in this organization", 409)
    try:
        team_id = database.teams.insert(
            organization_id=org_id, name=cleaned, enabled=True, created_at=datetime.utcnow()
        )
    except IntegrityError as exc:
        raise TeamError("A team with that name already exists in this organization", 409) from exc
    database.commit()
    return int(team_id)


def update_team(database: DB, team: Any, *, name: object | None, enabled: bool | None) -> list[int]:
    """Rename and/or enable/disable ``team``; return members staled by an enabled change."""
    fields: dict[str, Any] = {}
    if name is not None:
        cleaned = _clean_name(name)
        if cleaned != team.name and _name_taken(database, team.organization_id, cleaned, team.id):
            raise TeamError("A team with that name already exists in this organization", 409)
        fields["name"] = cleaned
    was_enabled = team.enabled is not False
    if enabled is not None and enabled != was_enabled:
        fields["enabled"] = enabled
    if fields:
        try:
            database(database.teams.id == team.id).update(**fields)
        except IntegrityError as exc:  # rename lost a race to UNIQUE(organization_id, name)
            raise TeamError(
                "A team with that name already exists in this organization", 409
            ) from exc
        database.commit()
    return member_user_ids(database, team.id) if "enabled" in fields else []


def _live_machine_count(conn: Any, team_id: int) -> int:
    """Count ``team_id``'s machines that are not revoked, on the caller's connection."""
    # Local import: the API package's __init__ imports the route modules, which import this one.
    from ..api.v1._ai_sandbox_common import model_table

    machines = model_table(AISandboxMachine)
    query = select(func.count()).select_from(machines).where(
        machines.c.team_id == team_id, machines.c.revoked_at.is_(None)
    )  # fmt: skip
    return int(conn.execute(query).scalar_one())


def _refuse_while_machines_live(conn: Any, team_id: int) -> None:
    """Raise a 409 TeamError when ``team_id`` still has an enrolled, unrevoked machine."""
    live = _live_machine_count(conn, team_id)
    if live:
        raise TeamError(
            f"This team still has {live} enrolled sandbox machine(s); revoke them before "
            "deleting the team",
            409,
        )


def _unbind_sandbox_for_team(conn: Any, team_id: int, changed_by: int | None) -> None:
    """Detach the AI sandbox rows that point at ``team_id``, before the team itself goes.

    No-op when the team has no sandbox rows, and it never reads the feature flag, because rows
    can outlive the flag. Order: refuse while a live machine exists; delete the team's
    enrollment tokens so nothing new can enroll; re-check, because an enrollment may have raced
    the token delete; detach only the revoked machines (live ones never reach here) so their audit
    history survives; then tombstone (recording ``changed_by``) and delete the team policy, if
    any. Runs on ``conn`` so the whole delete is one transaction, which is why it uses SQLAlchemy
    Core rather than the DAL.
    """
    _refuse_while_machines_live(conn, team_id)
    # Local import: the API package's __init__ imports the route modules, which import this one.
    from ..api.v1._ai_sandbox_common import model_table

    tokens = model_table(AISandboxEnrollmentToken)
    conn.execute(delete(tokens).where(tokens.c.team_id == team_id))
    _refuse_while_machines_live(conn, team_id)
    machines = model_table(AISandboxMachine)
    conn.execute(
        update(machines)
        .where(machines.c.team_id == team_id, machines.c.revoked_at.is_not(None))
        .values(team_id=None)
    )
    policies = model_table(AISandboxPolicy)
    policy = conn.execute(select(policies).where(policies.c.team_id == team_id)).mappings().first()
    if policy is None:
        return
    revisions = model_table(AISandboxPolicyRevision)
    conn.execute(
        insert(revisions).values(
            policy_id=policy["id"],
            organization_id=policy["organization_id"],
            scope_key=policy["scope_key"],
            revision=policy["revision"] + 1,
            document=policy["document"],
            deleted=True,
            changed_by=changed_by,
            created_at=datetime.utcnow(),
        )
    )
    conn.execute(delete(policies).where(policies.c.id == policy["id"]))


def delete_team(database: DB, team: Any, *, changed_by: int | None = None) -> list[int]:
    """Delete ``team``; return the members it staled.

    Runs as one transaction on one connection (``database.engine.begin()``), so a failure at any
    step rolls back every earlier step. The team's AI sandbox rows are handled first (see
    ``_unbind_sandbox_for_team``), which can raise ``TeamError`` 409 before anything is written.
    Then keys are unbound, memberships and quotas dropped, and the team row deleted. A database
    ``IntegrityError`` (for example a row that appeared between the checks and the final delete)
    rolls the whole block back and is reported as ``TeamError`` 409 asking the caller to retry.
    ``changed_by`` is the acting user id, recorded on the policy's deleted revision.

    Only SQLAlchemy Core statements on this connection belong in this block: a penguin-dal
    call here would open a second connection outside the rollback and can lock SQLite.
    """
    stale = member_user_ids(database, team.id)
    tables = database.metadata.tables
    try:
        with database.engine.begin() as conn:
            _unbind_sandbox_for_team(conn, team.id, changed_by)
            api_keys = tables["api_keys"]
            conn.execute(update(api_keys).where(api_keys.c.team_id == team.id).values(team_id=None))
            for name in ("team_members", "quota_user_reservation", "quota_team_pool"):
                table = tables[name]
                conn.execute(delete(table).where(table.c.team_id == team.id))
            teams_table = tables["teams"]
            conn.execute(delete(teams_table).where(teams_table.c.id == team.id))
    except IntegrityError as exc:
        raise TeamError(
            "The team could not be deleted because it changed while deleting; retry the request",
            409,
        ) from exc
    return stale


def ensure_default_team(database: DB, org_id: int) -> int:
    """Return the id of ``org_id``'s Default team, creating it if absent (idempotent).

    Used for organizations created after migration 024. A concurrent creator that wins the
    ``UNIQUE(organization_id, name)`` race is handled by re-reading instead of failing.
    """
    query = (database.teams.organization_id == org_id) & (database.teams.name == DEFAULT_TEAM_NAME)
    existing = database(query).select().first()
    if existing is not None:
        return int(existing.id)
    try:
        return create_team(database, org_id, DEFAULT_TEAM_NAME)
    except TeamError:
        raced = database(query).select().first()
        if raced is None:
            raise
        return int(raced.id)


def default_team_role(org_role: str) -> str:
    """Team role a newly seated user gets: ``admin`` for org-admin-scope holders, else ``member``.

    The same rule migration 024 applies to existing users; never ``owner`` (an org admin
    designates one explicitly). An unrecognized org role is a plain member.
    """
    try:
        role = Role(org_role)
    except ValueError:
        return "member"
    return "admin" if Permission.ORG_ADMIN_UPDATE in ROLE_PERMISSIONS[role] else "member"


def seat_new_user(database: DB, user_id: int, org_id: int, org_role: str) -> int:
    """Seat a just-created user in their organization's Default team; return the team id.

    A brand-new user has no membership and no keys, so this skips ``add_member``'s
    validation and adoption steps and inserts the membership directly. Idempotent: a user who
    already has a membership in this org (a retried create) keeps it and its team is returned,
    honouring ``UNIQUE(user_id, organization_id)`` instead of inserting a duplicate.
    """
    existing = (
        database(
            (database.team_members.user_id == user_id)
            & (database.team_members.organization_id == org_id)
        )
        .select()
        .first()
    )
    if existing is not None:
        return int(existing.team_id)
    team_id = ensure_default_team(database, org_id)
    database.team_members.insert(
        team_id=team_id,
        user_id=user_id,
        organization_id=org_id,
        team_role=default_team_role(org_role),
        created_at=datetime.utcnow(),
    )
    database.commit()
    return team_id


def add_member(
    database: DB, team: Any, user_id: int, team_role: object, *, can_manage_owner: bool = False
) -> list[int]:
    """Add ``user_id`` to ``team`` (D2: 409 if they already have a team in this tenant).

    Granting ``owner`` needs an owner-capable actor (``can_manage_owner``), like role edits.
    """
    if not isinstance(team_role, str) or team_role not in _ROLES:
        raise TeamError(f"team_role must be one of {sorted(_ROLES)}", 400)
    if team_role == "owner" and not can_manage_owner:
        raise TeamError("Only a team owner or organization admin may grant owner", 403)
    user = database(database.users.id == user_id).select().first()
    if user is None:
        raise TeamError("User not found", 404)
    if user.enabled is False:
        raise TeamError("User is disabled", 400)
    if user.organization_id != team.organization_id and team.organization_id not in _managed_orgs(
        user
    ):
        raise TeamError("User does not belong to this team's organization", 400)

    clash = (
        database(
            (database.team_members.user_id == user_id)
            & (database.team_members.organization_id == team.organization_id)
        )
        .select()
        .first()
    )
    if clash is not None:
        raise TeamError(
            f"User is already a member of team {clash.team_id} in this organization; "
            "remove them from it first (one team per user per organization)",
            409,
        )
    try:
        database.team_members.insert(
            team_id=team.id,
            user_id=user_id,
            organization_id=team.organization_id,
            team_role=team_role,
            created_at=datetime.utcnow(),
        )
    except IntegrityError as exc:  # lost a concurrent-add race to the UNIQUE constraint
        raise TeamError("User is already a member of a team in this organization", 409) from exc
    # D3: keys the user already owns in this tenant with no acting team now act in this one.
    database(
        (database.api_keys.user_id == user_id)
        & (database.api_keys.organization_id == team.organization_id)
        & (database.api_keys.team_id == None)  # noqa: E711 -- SQL IS NULL, not a Python compare
    ).update(team_id=team.id)
    database.commit()
    return [user_id]


def set_member_role(
    database: DB, team: Any, user_id: int, new_role: object, *, can_manage_owner: bool
) -> list[int]:
    """Change a member's role; ``owner`` is granted/edited only by an owner-capable actor."""
    if not isinstance(new_role, str) or new_role not in _ROLES:
        raise TeamError(f"team_role must be one of {sorted(_ROLES)}", 400)
    member = get_member(database, team.id, user_id)
    if member is None:
        raise TeamError("User is not a member of this team", 404)
    touches_owner = new_role == "owner" or member.team_role == "owner"
    if touches_owner and not can_manage_owner:
        raise TeamError("Only a team owner or organization admin may grant or change owner", 403)
    last_owner = len(_owner_ids(database, team.id)) <= 1
    if member.team_role == "owner" and new_role != "owner" and last_owner:
        raise TeamError("A team must keep an owner; transfer ownership instead", 409)
    database(database.team_members.id == member.id).update(team_role=new_role)
    database.commit()
    return [user_id]


def remove_member(database: DB, team: Any, user_id: int, *, can_manage_owner: bool) -> list[int]:
    """Remove a member and unbind the keys they had bound to this team."""
    member = get_member(database, team.id, user_id)
    if member is None:
        raise TeamError("User is not a member of this team", 404)
    if member.team_role == "owner":
        if not can_manage_owner:
            raise TeamError("Only a team owner or organization admin may remove an owner", 403)
        if len(_owner_ids(database, team.id)) <= 1:
            raise TeamError("A team must keep an owner; transfer ownership instead", 409)
    database(
        (database.api_keys.user_id == user_id) & (database.api_keys.team_id == team.id)
    ).update(team_id=None)
    database(
        (database.quota_user_reservation.team_id == team.id)
        & (database.quota_user_reservation.user_id == user_id)
    ).delete()
    database(database.team_members.id == member.id).delete()
    database.commit()
    return [user_id]


def transfer_ownership(database: DB, team: Any, new_owner_id: int) -> list[int]:
    """Make ``new_owner_id`` the sole owner; every previous owner becomes admin."""
    member = get_member(database, team.id, new_owner_id)
    if member is None:
        raise TeamError("New owner must already be a member of this team", 404)
    previous = [u for u in _owner_ids(database, team.id) if u != new_owner_id]
    for user_id in previous:
        database(
            (database.team_members.team_id == team.id) & (database.team_members.user_id == user_id)
        ).update(team_role="admin")
    database(database.team_members.id == member.id).update(team_role="owner")
    database.commit()
    return [new_owner_id, *previous]
