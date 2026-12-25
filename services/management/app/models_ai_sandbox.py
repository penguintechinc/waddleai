"""SQLAlchemy models for the AI sandbox subsystem (gVisor sandbox policies and enrolled machines).

WaddleAI centrally manages sandbox policies (global, org and team scopes) and the machines that
enrolled to receive them. Policies hold secret *names* only, never values. Workspace paths and
user names are deliberately not stored in the audit events.

This module shares ``Base`` with ``models_sqlalchemy`` so ``init_schema()`` and
``Base.metadata`` include these tables. ``models_sqlalchemy`` imports this module at the bottom
of the file, after ``Base`` is defined, so either module may be imported first.
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)

from .models_sqlalchemy import Base


class AISandboxPolicy(Base):
    """A sandbox policy at one scope: ``global``, ``org:<id>`` or ``team:<id>``.

    Lower scopes may only tighten the policy above them (global -> org -> team). ``revision``
    counts edits; the history lives in ``AISandboxPolicyRevision``.
    """

    __tablename__ = "ai_sandbox_policies"
    __table_args__ = (
        UniqueConstraint("scope_key", name="uq_ai_sandbox_policies_scope_key"),
        Index("ix_ai_sandbox_policies_organization_id", "organization_id"),
        Index("ix_ai_sandbox_policies_team_id", "team_id"),
        # SQLite reuses the rowid of a deleted max row unless AUTOINCREMENT is set. A recreated
        # scope must get a fresh id, or its revision 1 would collide with the old tombstone.
        {"sqlite_autoincrement": True},
    )  # fmt: skip

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope_type = Column(String(255), nullable=False)  # global | org | team
    scope_key = Column(String(255), nullable=False)  # global | org:<id> | team:<id>
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True)
    document = Column(JSON, nullable=False)
    revision = Column(Integer, nullable=False)
    updated_by = Column(Integer, nullable=True)  # user id; no FK, history must outlive users
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AISandboxPolicyRevision(Base):
    """One immutable revision of a policy document.

    ``policy_id``, ``organization_id`` and ``scope_key`` have no foreign keys on purpose: the
    history outlives a deleted policy and its organisation. ``organization_id`` is NULL for the
    global policy. A deletion is recorded as a revision with ``deleted`` set.
    """

    __tablename__ = "ai_sandbox_policy_revisions"
    __table_args__ = (
        UniqueConstraint(
            "policy_id", "revision", name="uq_ai_sandbox_policy_revisions_policy_revision"
        ),
        Index("ix_ai_sandbox_policy_revisions_organization_id", "organization_id"),
        Index("ix_ai_sandbox_policy_revisions_scope_key", "scope_key"),
    )  # fmt: skip

    id = Column(Integer, primary_key=True, autoincrement=True)
    policy_id = Column(Integer, nullable=False)  # deliberately no ForeignKey
    organization_id = Column(Integer, nullable=True)  # deliberately no ForeignKey; NULL = global
    scope_key = Column(String(255), nullable=False)  # global | org:<id> | team:<id> at the time
    revision = Column(Integer, nullable=False)
    document = Column(JSON, nullable=True)
    deleted = Column(Boolean, nullable=False, default=False)
    changed_by = Column(Integer, nullable=True)  # user id
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AISandboxEnrollmentToken(Base):
    """A single-use enrollment token; only its hash is stored."""

    __tablename__ = "ai_sandbox_enrollment_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_ai_sandbox_enrollment_tokens_hash"),
        Index("ix_ai_sandbox_enrollment_tokens_organization_id", "organization_id"),
        Index("ix_ai_sandbox_enrollment_tokens_team_id", "team_id"),
    )  # fmt: skip

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True)
    token_hash = Column(String(64), nullable=False)
    label = Column(String(255), nullable=False)
    created_by = Column(Integer, nullable=True)  # user id
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AISandboxMachine(Base):
    """An enrolled machine that runs the sandbox agent and pulls its policy."""

    __tablename__ = "ai_sandbox_machines"
    __table_args__ = (
        UniqueConstraint("public_id", name="uq_ai_sandbox_machines_public_id"),
        Index("ix_ai_sandbox_machines_organization_id", "organization_id"),
        Index("ix_ai_sandbox_machines_team_id", "team_id"),
    )  # fmt: skip

    id = Column(Integer, primary_key=True, autoincrement=True)
    public_id = Column(String(36), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True)
    name = Column(String(255), nullable=False)
    platform = Column(String(255), nullable=False)
    module_version = Column(String(255), nullable=False)
    credential_hash = Column(String(64), nullable=False)
    pending_credential_hash = Column(String(64), nullable=True)
    credential_expires_at = Column(DateTime, nullable=False)
    applied_etag = Column(String(255), nullable=True)
    last_error = Column(String(500), nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AISandboxInstance(Base):
    """A sandbox running (or asked to stop) on a machine."""

    __tablename__ = "ai_sandbox_instances"
    __table_args__ = (
        UniqueConstraint(
            "machine_id", "sandbox_id", name="uq_ai_sandbox_instances_machine_sandbox"
        ),
    )  # fmt: skip

    id = Column(Integer, primary_key=True, autoincrement=True)
    machine_id = Column(
        Integer, ForeignKey("ai_sandbox_machines.id", ondelete="CASCADE"), nullable=False
    )
    sandbox_id = Column(String(255), nullable=False)
    agent = Column(String(255), nullable=False)
    state = Column(String(255), nullable=False)  # running | stopped
    started_at = Column(DateTime, nullable=False)
    stop_requested_at = Column(DateTime, nullable=True)
    stop_requested_by = Column(Integer, nullable=True)  # user id
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class AISandboxAuditEvent(Base):
    """One allow or deny decision reported by a machine's sandbox proxy."""

    __tablename__ = "ai_sandbox_audit_events"
    __table_args__ = (
        UniqueConstraint("machine_id", "event_id", name="uq_ai_sandbox_audit_events_machine_event"),
        Index("ix_ai_sandbox_audit_events_org_occurred", "organization_id", "occurred_at"),
        Index("ix_ai_sandbox_audit_events_machine_received", "machine_id", "received_at"),
    )  # fmt: skip

    id = Column(Integer, primary_key=True, autoincrement=True)
    machine_id = Column(
        Integer, ForeignKey("ai_sandbox_machines.id", ondelete="CASCADE"), nullable=False
    )
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    event_id = Column(String(255), nullable=False)
    occurred_at = Column(DateTime, nullable=False)
    sandbox_id = Column(String(255), nullable=False)
    host = Column(String(253), nullable=True)
    port = Column(Integer, nullable=True)
    binary_path = Column(String(1024), nullable=True)
    allowed = Column(Boolean, nullable=False)
    matched_rule = Column(String(255), nullable=True)
    reason = Column(String(500), nullable=True)
    received_at = Column(DateTime, nullable=False, default=datetime.utcnow)
