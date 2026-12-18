"""SQLAlchemy models for database schema initialization and migrations.

Use SQLAlchemy for schema creation and Alembic for migrations. Use PyDAL for
runtime database operations.
"""

import logging
import uuid
from datetime import datetime
from enum import IntEnum

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    create_engine,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, relationship

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    """Declarative base for every ORM model in the management schema.

    SQLAlchemy 2.0's class-based base, not the legacy ``declarative_base()``
    factory: the factory returns a value mypy cannot use as a base class, so
    every model below raised "Invalid base class" plus "not valid as a type".
    Runtime behaviour (``Base.metadata``, ``Column``-style attributes) is
    unchanged -- ``declarative_base()`` is itself a shim over this in 2.0.
    """


class Organization(Base):
    """A tenant: owns users, API keys, and per-org token quotas/rate limits."""

    __tablename__ = "organizations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), unique=True, nullable=False)
    description = Column(Text)
    token_quota_monthly = Column(Integer, default=1000000)
    token_quota_daily = Column(Integer, default=100000)
    default_model = Column(String(255))
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    rpm_limit = Column(Integer, nullable=True)  # Per-org Cilium edge RPM (§12.1); None = unlimited


class User(Base):
    """A login identity scoped to one organization, with role, quotas, and login-tracking fields."""

    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(255), unique=True, nullable=False)
    email = Column(String(255), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    role = Column(
        String(50), nullable=False, default="user"
    )  # admin, resource_manager, reporter, user
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    managed_orgs = Column(JSON)  # List of organization IDs for resource managers
    created_at = Column(DateTime, default=datetime.utcnow)
    token_quota_monthly = Column(Integer, default=100000)
    token_quota_daily = Column(Integer, default=10000)
    default_model = Column(String(255))
    enabled = Column(Boolean, default=True)
    # Login tracking fields
    last_login_at = Column(DateTime)
    current_login_at = Column(DateTime)
    last_login_ip = Column(String(50))
    current_login_ip = Column(String(50))
    login_count = Column(Integer, default=0)
    # Headless/service-account auth (H1, docs/superpowers/specs/2026-07-09-
    # waddleai-platform-spec.md §14.6). A service-account owner still yields
    # the same (role, organization_id, managed_orgs) claim shape --
    # shared/auth/rbac.py::_build_user_context never reads either field, so
    # scope derivation is unaffected. Both exist purely for seat-metering
    # exclusion (shared/licensing/seats.py) and audit display.
    is_service_account = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # Free-form but documented: "ci", "agent" are customer-provisioned
    # machine identities (billable seats); "health-check", "migration-runner"
    # are WaddleAI's own internal plumbing (see
    # shared/licensing/seats.py::INTERNAL_SERVICE_KINDS) and never a seat.
    service_kind = Column(String(50), nullable=True)


class Team(Base):
    """A team nested under one organization (tenant): the authz tier between org and user."""

    __tablename__ = "teams"
    __table_args__ = (UniqueConstraint("organization_id", "name", name="uq_teams_org_name"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class TeamMember(Base):
    """A user's membership and role (owner/admin/member/viewer) in exactly one team per tenant.

    ``organization_id`` is denormalized from the team purely so
    ``UNIQUE(user_id, organization_id)`` can enforce "one team per (user, tenant)" (D2).
    """

    __tablename__ = "team_members"
    __table_args__ = (
        UniqueConstraint("user_id", "organization_id", name="uq_team_members_user_org"),
        UniqueConstraint("team_id", "user_id", name="uq_team_members_team_user"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    team_role = Column(String(20), nullable=False)  # owner | admin | member | viewer
    created_at = Column(DateTime, default=datetime.utcnow)


class QuotaOrgPool(Base):
    """Per-tenant credit pool + anchored 30-day cycle start (pooled-quota spec §5, D3/D6).

    A row exists per org (migration 026 backfills it ``enabled = false``); enforcement is a
    no-op until an admin sets the anchor, pool, and enables it.
    """

    __tablename__ = "quota_org_pool"
    __table_args__ = (UniqueConstraint("org_id", name="uq_quota_org_pool_org"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    cycle_anchor_date = Column(Date, nullable=True)
    pool_credits = Column(BigInteger, nullable=False, default=0)
    enabled = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class QuotaTeamPool(Base):
    """A team's sub-pool and lendable shared buffer, in WaddleAI-token credits (spec §5, D3/D4)."""

    __tablename__ = "quota_team_pool"
    __table_args__ = (
        UniqueConstraint("team_id", name="uq_quota_team_pool_team"),
        Index("ix_quota_team_pool_org", "organization_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    pool_credits = Column(BigInteger, nullable=False, default=0)
    shared_buffer_credits = Column(BigInteger, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)


class QuotaUserReservation(Base):
    """A user's private guaranteed credits (never lent) and optional daily sub-cap (spec §5, D4)."""

    __tablename__ = "quota_user_reservation"
    __table_args__ = (
        UniqueConstraint("user_id", "organization_id", name="uq_quota_user_res_user_org"),
        Index("ix_quota_user_res_team", "team_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="CASCADE"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    guaranteed_credits = Column(BigInteger, nullable=False, default=0)
    daily_subcap = Column(BigInteger, nullable=True)


class QuotaOverride(Base):
    """A hard cap keyed by user and/or model and/or provider; further-restricts only (spec D5)."""

    __tablename__ = "quota_override"
    __table_args__ = (
        CheckConstraint(
            "user_id IS NOT NULL OR model IS NOT NULL OR provider IS NOT NULL",
            name="ck_quota_override_has_dimension",
        ),
        Index("ix_quota_override_org", "organization_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    model = Column(String(255), nullable=True)
    provider = Column(String(100), nullable=True)
    cap_credits = Column(BigInteger, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class QuotaUsageLedger(Base):
    """Durable per-scope, per-cycle credit rollup: reporting + Valkey counter rebuild (spec §5).

    ``scope_type`` is ``user`` (reservation consumption), ``team_buffer`` or ``override``.
    """

    __tablename__ = "quota_usage_ledger"
    __table_args__ = (
        UniqueConstraint(
            "scope_type", "scope_id", "organization_id", "cycle_index",
            name="uq_quota_ledger_scope_cycle",
        ),
        Index("ix_quota_ledger_org_cycle", "organization_id", "cycle_index"),
    )  # fmt: skip

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope_type = Column(String(20), nullable=False)
    scope_id = Column(Integer, nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    cycle_index = Column(Integer, nullable=False)
    credits_used = Column(BigInteger, nullable=False, default=0)
    updated_at = Column(DateTime, default=datetime.utcnow)


class APIKey(Base):
    """A hashed API credential issued to a user, carrying its own quotas, rate limit, and scopes."""

    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key_id = Column(String(255), unique=True, nullable=False)
    key_hash = Column(String(255), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    organization_id = Column(Integer, ForeignKey("organizations.id"), nullable=False)
    name = Column(String(255), nullable=False)
    token_quota_monthly = Column(Integer)
    token_quota_daily = Column(Integer)
    rate_limit_rpm = Column(Integer, default=60)
    default_model = Column(String(255))
    enabled = Column(Boolean, default=True)
    expires_at = Column(DateTime)
    last_used = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    permissions = Column(JSON)
    allowed_endpoints = Column(JSON)
    api_access_level = Column(String(50))
    # §6A.5 per-key proxy-memory config block (scratchpad/summarization/
    # embedding_cache/schema_dedup). NULL = feature defaults apply.
    # See shared/memory/config.py::resolve_proxy_memory_config.
    proxy_memory = Column(JSON, nullable=True)
    # Acting team (teams spec D3): the team a request authenticated by this key acts
    # in. NULL = teamless (legacy/unassigned). Backfilled by migration 024_teams.
    team_id = Column(
        Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True, index=True
    )


class AIProvider(Base):
    """A configured upstream LLM provider (OpenAI, Anthropic, Ollama, etc) and its routing setup."""

    __tablename__ = "ai_providers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), unique=True, nullable=False)
    provider_type = Column(String(50), nullable=False)  # openai, anthropic, ollama, etc
    endpoint_url = Column(String(512), nullable=False)
    # DEPRECATED: use provider_credentials table instead.
    # Retained for backward-compat fallback until migration 004 runs.
    api_key = Column(String(512))
    model_list = Column(JSON)
    rate_limits = Column(JSON)
    enabled = Column(Boolean, default=True)
    tls_config = Column(JSON)
    extra_config = Column(JSON)  # Provider-specific settings (replaces management_capabilities)
    ailb_sync_enabled = Column(Boolean, default=False)
    priority = Column(Integer, default=100)
    created_at = Column(DateTime, default=datetime.utcnow)

    credentials = relationship(
        "ProviderCredential",
        back_populates="provider",
        cascade="all, delete-orphan",
        lazy="select",
    )


class ProviderCredential(Base):
    """One row per API token/account for an AIProvider.

    Replaces the single api_key field on AIProvider. The pool of enabled
    credentials for a provider is selected from by LLMConnectionManager
    using a CredentialSelector strategy (round-robin by default).
    """

    __tablename__ = "provider_credentials"

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(
        Integer,
        ForeignKey("ai_providers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    label = Column(String(255), nullable=False)
    # Fernet-encrypted with enc: prefix via shared.security.credential_encryption
    api_key = Column(String(512))
    org_id = Column(String(255))  # Optional: OpenAI org, Anthropic workspace
    account_meta = Column(JSON)  # Arbitrary provider-specific account fields
    weight = Column(Integer, nullable=False, default=100)
    enabled = Column(Boolean, nullable=False, default=True)
    request_count = Column(BigInteger, nullable=False, default=0)
    token_count = Column(BigInteger, nullable=False, default=0)
    last_used_at = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    plan_budget = Column(JSON, nullable=True)  # §7.3 window-based plan budget config

    provider = relationship("AIProvider", back_populates="credentials")


class FleetBackend(Base):
    """One row per registered inference fleet backend (spec §10.1).

    ``type`` selects the concrete ``InferenceFleetBackend`` implementation
    via the ``shared.fleet.registry`` factory; ``management_scope`` controls
    whether WaddleAI lifecycles the backend's nodes (``full_lifecycle``) or
    only routes/health-checks pre-existing ones (``register_and_route``).
    """

    __tablename__ = "fleet_backends"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    type = Column(String(20), nullable=False)  # see shared.fleet.base.BackendType
    mode = Column(String(50), nullable=True)
    # register_and_route|full_lifecycle
    management_scope = Column(String(30), nullable=False, default="full_lifecycle")
    config = Column(JSON, nullable=True)
    # Fernet-encrypted with enc: prefix via shared.security.credential_encryption
    credentials_ref = Column(String(512), nullable=True)
    status = Column(String(50), nullable=False, default="pending")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_fleet_backends_org_name"),)


class GpuInventory(Base):
    """One discovered GPU on a fleet node, with vendor/class, VRAM, and schedulability."""

    __tablename__ = "gpu_inventory"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    fleet_backend_id = Column(
        Integer, ForeignKey("fleet_backends.id", ondelete="CASCADE"), nullable=False
    )
    node_uid = Column(String(255), nullable=False)
    node_name = Column(String(255), nullable=False)
    gpu_index = Column(Integer, nullable=False)
    vendor = Column(SmallInteger, nullable=False)  # shared.fleet.enums.GpuVendor
    gpu_class = Column(String(64), nullable=True)
    product_name = Column(String(255), nullable=False)
    vram_total_mb = Column(Integer, nullable=False)
    vram_used_mb = Column(Integer, nullable=False, default=0, server_default="0")
    pci_bus_id = Column(String(64), nullable=False)
    schedulable = Column(Boolean, nullable=False)
    state = Column(SmallInteger, nullable=False)  # shared.fleet.enums.InventoryState
    last_seen = Column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "fleet_backend_id", "node_uid", "gpu_index", name="uq_gpu_inventory_backend_node_gpu"
        ),
    )


class VllmDeployment(Base):
    """A vLLM-on-Ray Serve deployment: model, layout, status, pricing, and proxy exposure."""

    __tablename__ = "vllm_deployments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    public_id = Column(Uuid, unique=True, nullable=False, default=uuid.uuid4)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    fleet_backend_id = Column(
        Integer, ForeignKey("fleet_backends.id", ondelete="CASCADE"), nullable=False
    )
    name = Column(String(255), nullable=False)
    slug = Column(String(64), nullable=False)
    model_ref = Column(String(512), nullable=False)
    served_model_name = Column(String(255), nullable=False)
    vendor = Column(SmallInteger, nullable=False)  # shared.fleet.enums.GpuVendor
    gpu_class = Column(String(64), nullable=False)
    allow_mixed_class = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    quantization = Column(SmallInteger, nullable=False)  # shared.fleet.enums.Quantization
    dtype = Column(String(16), nullable=False)
    tensor_parallel = Column(Integer, nullable=False)
    pipeline_parallel = Column(Integer, nullable=False)
    replicas_min = Column(Integer, nullable=False)
    replicas_max = Column(Integer, nullable=False)
    max_model_len = Column(Integer, nullable=False)
    status = Column(SmallInteger, nullable=False)  # shared.fleet.enums.DeploymentStatus
    status_detail = Column(Text, nullable=True)
    serve_app_name = Column(String(128), nullable=False)
    endpoint_url = Column(String(1024), nullable=True)
    # connection_links is a PyDAL-managed table with no ORM model, so the FK
    # (ON DELETE SET NULL) lives in migration 028 only, not in ORM metadata.
    connection_link_id = Column(Integer, nullable=True)
    expose_via_proxy = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    prefer_local = Column(JSON, nullable=True)
    comparison_model = Column(String(255), nullable=False)
    price_mode = Column(SmallInteger, nullable=False, default=1, server_default="1")  # PriceMode
    price_breakdown = Column(JSON, nullable=True)
    observed_tokens_per_s = Column(Numeric(10, 2), nullable=True)
    price_input_per_1m = Column(Numeric(12, 6), nullable=False)
    price_output_per_1m = Column(Numeric(12, 6), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_vllm_deployments_org_name"),
        UniqueConstraint("slug", name="uq_vllm_deployments_slug"),
    )


class VllmDeploymentEvent(Base):
    """A timestamped state/message event in a vLLM deployment's history."""

    __tablename__ = "vllm_deployment_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    deployment_id = Column(
        Integer,
        ForeignKey("vllm_deployments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    ts = Column(DateTime, nullable=False)
    state = Column(SmallInteger, nullable=False)  # shared.fleet.enums.DeploymentStatus
    message = Column(Text, nullable=False)


class OllamaDeployment(Base):
    """A managed or external Ollama instance, its resource limits, and fleet-backend linkage."""

    __tablename__ = "ollama_deployments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), unique=True, nullable=False)
    endpoint_url = Column(String(512), nullable=False)
    deployment_type = Column(String(50))  # docker, kubernetes, external
    docker_compose_config = Column(JSON)
    gpu_config = Column(JSON)
    resource_limits = Column(JSON)
    status = Column(String(50))  # running, stopped, pulling, error
    health_status = Column(String(50))
    last_health_check = Column(DateTime)
    auto_start = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # InferenceFleetBackend interface columns (migration 013)
    fleet_backend_id = Column(
        Integer, ForeignKey("fleet_backends.id", ondelete="SET NULL"), nullable=True
    )
    # register_and_route|full_lifecycle
    management_scope = Column(String(30), nullable=False, default="full_lifecycle")
    node_uid = Column(String(255), nullable=True)  # Kubernetes node UID, when known
    pool_mode = Column(Boolean, nullable=False, default=False)  # pool vs DaemonSet mode

    # Kubernetes namespace for daemonset/pool manifests (migration 017)
    namespace = Column(String(255), nullable=False, default="waddleai")

    # Stable external identifier (migration 028)
    public_id = Column(Uuid, unique=True, nullable=False, default=uuid.uuid4)

    # Local-deployment pricing, shared with vLLM (migration 028, AM10)
    price_mode = Column(SmallInteger, nullable=False, default=1, server_default="1")
    price_input_per_1m = Column(Numeric(12, 6), nullable=False, default=0, server_default="0")
    price_output_per_1m = Column(Numeric(12, 6), nullable=False, default=0, server_default="0")
    price_breakdown = Column(JSON, nullable=True)
    observed_tokens_per_s = Column(Numeric(10, 2), nullable=True)
    comparison_model = Column(String(255), nullable=True)


class LlamaCppDeployment(Base):
    """A llama.cpp inference deployment (Kubernetes or remote) with model, GPU, resource config."""

    __tablename__ = "llamacpp_deployments"
    __table_args__ = (
        Index(
            "uq_llamacpp_owner_name",
            func.coalesce(text("owner_org_id"), 0),
            "name",
            unique=True,
        ),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)  # unique per owner org (migration 033)
    deployment_type = Column(String(50), nullable=False, default="kubernetes")  # kubernetes, remote
    status = Column(
        String(50), nullable=False, default="pending"
    )  # pending, deploying, running, stopped, error
    status_message = Column(Text)

    # Model
    model_name = Column(String(255), nullable=False)
    model_url = Column(String(512))  # GGUF download URL (kubernetes mode)
    model_filename = Column(String(255))  # filename inside volume

    # Inference params
    n_ctx = Column(Integer, default=4096)
    n_gpu_layers = Column(Integer, default=-1)  # -1 = all layers on GPU
    gpu_count = Column(Integer, default=1)

    # Multi-node RPC topology (migration 028, Plan F; 1=single node, 2=RPC multi node)
    topology = Column(Integer, nullable=False, default=1, server_default="1")
    rpc_workers = Column(JSON)  # [{node_uid, gpu_class, gpu_count, tensor_split_share}]
    tensor_split = Column(String(255))  # comma-joined 4-dp shares in device order
    allow_mixed_class = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    # inventory node_uid of the RPC head (migration 032); NULL for single-node rows
    rpc_head_node_uid = Column(String(255), nullable=True)
    # single-flight lease for token rotation (migration 034); NULL/expired = free
    rotation_lease_until = Column(DateTime, nullable=True)

    # Stable external identifier (migration 028)
    public_id = Column(Uuid, unique=True, nullable=False, default=uuid.uuid4)

    # Local-deployment pricing, shared with vLLM (migration 028, AM10)
    price_mode = Column(SmallInteger, nullable=False, default=1, server_default="1")
    price_input_per_1m = Column(Numeric(12, 6), nullable=False, default=0, server_default="0")
    price_output_per_1m = Column(Numeric(12, 6), nullable=False, default=0, server_default="0")
    price_breakdown = Column(JSON, nullable=True)
    observed_tokens_per_s = Column(Numeric(10, 2), nullable=True)
    comparison_model = Column(String(255), nullable=True)

    # Durable owning org (migration 031); NULL = legacy unowned, system-org visible only
    owner_org_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True
    )

    # Connection
    endpoint_url = Column(
        String(512)
    )  # set by manager after deploy, or provided directly for remote

    # Kubernetes
    k8s_namespace = Column(String(255), default="waddleai")
    k8s_daemonset_name = Column(String(255))
    node_selector = Column(JSON)  # e.g. {"waddleai/gpu-tier": "a100"}
    node_affinity = Column(JSON)  # optional advanced scheduling
    model_cache_claim = Column(String(255))  # PVC name for model cache; None = emptyDir

    # Resource limits for containers
    cpu_request = Column(String(50))  # e.g. "2000m", "2"
    cpu_limit = Column(String(50))  # e.g. "4000m", "4"
    memory_request = Column(String(50))  # e.g. "8Gi", "8192Mi"
    memory_limit = Column(String(50))  # e.g. "16Gi", "16384Mi"

    created_at = Column(DateTime, default=datetime.utcnow)
    modified_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # InferenceFleetBackend interface columns (migration 013)
    fleet_backend_id = Column(
        Integer, ForeignKey("fleet_backends.id", ondelete="SET NULL"), nullable=True
    )
    # register_and_route|full_lifecycle
    management_scope = Column(String(30), nullable=False, default="full_lifecycle")
    node_uid = Column(String(255), nullable=True)  # Kubernetes node UID, when known
    pool_mode = Column(Boolean, nullable=False, default=False)  # pool vs DaemonSet mode


class OllamaModel(Base):
    """A model pulled (or pending pull) on a given OllamaDeployment, with pull progress/status."""

    __tablename__ = "ollama_models"

    id = Column(Integer, primary_key=True, autoincrement=True)
    deployment_id = Column(Integer, ForeignKey("ollama_deployments.id"), nullable=False)
    model_name = Column(String(255), nullable=False)
    model_tag = Column(String(50), default="latest")
    status = Column(String(50), default="unknown")  # available, pulling, failed, removed
    size_bytes = Column(BigInteger)
    pull_progress = Column(JSON)
    last_updated = Column(DateTime, default=datetime.utcnow)
    auto_pull = Column(Boolean, default=False)


class VirtualKey(Base):
    """A user- or org-issued proxy key with its own model allowlist, budgets, and rate limits."""

    __tablename__ = "virtual_keys"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    name = Column(String(255), nullable=False)
    key_prefix = Column(String(20))  # wa-xxx for display
    key_hash = Column(String(255))  # Hashed full key
    allowed_models = Column(JSON)
    allowed_providers = Column(JSON)
    budget_limit_daily = Column(Integer)
    budget_limit_monthly = Column(Integer)
    tpm_limit = Column(Integer)  # Tokens per minute
    rpm_limit = Column(Integer)  # Requests per minute
    budget_monthly_tokens = Column(Integer, nullable=True)  # Monthly token limit; None = unlimited
    budget_monthly_usd = Column(
        Integer, nullable=True
    )  # Monthly USD limit in micro-USD; None = unlimited
    enabled = Column(Boolean, default=True)
    expires_at = Column(DateTime)
    last_used = Column(DateTime)
    created_at = Column(DateTime, default=datetime.utcnow)
    # The proxy-auth ``api_keys`` row minted alongside this key (teams spec D10 /
    # issue #303) so revoke/rotate/disable here can reach the credential the proxy
    # actually authenticates. NULL = legacy key that never authenticated at the proxy.
    api_key_id = Column(
        Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True, index=True
    )


class TokenUsage(Base):
    """A per-period token/cost usage rollup for a virtual key, user, or organization."""

    __tablename__ = "token_usage"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Vestigial (gh-207): points at virtual_keys, a table nothing under
    # shared/ or proxy/ ever writes through this request path -- the
    # pipeline's MeterStage/TokenBudgetStage key off ctx.user.vkey_id, an
    # attribute UserContext (shared/auth/rbac.py) never sets, so that write
    # path is inert. Left in place rather than dropped -- see migration
    # 020_token_usage_api_key_id's docstring; not removed in this PR.
    virtual_key_id = Column(Integer, ForeignKey("virtual_keys.id"))
    # The column shared/utils/token_manager.py (the live runtime writer)
    # actually reads/writes -- added by migration 020_token_usage_api_key_id.
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    date = Column(DateTime)  # Date for this usage record
    waddleai_tokens = Column(Integer, default=0)
    llm_tokens = Column(JSON)  # Breakdown by model/provider
    tokens_input_total = Column(Integer, default=0)
    tokens_output_total = Column(Integer, default=0)
    request_count = Column(Integer, default=0)
    cost_usd_total = Column(Integer, default=0)  # Store as cents
    last_updated = Column(DateTime, default=datetime.utcnow)
    source = Column(String(50), default="aiproxy")  # aiproxy, ailb_import (migration 007 fold), etc
    estimated = Column(
        Boolean, default=False
    )  # True if usage was estimated (missing from provider)
    # Response cache accounting (spec §6.4, migration 009a). cache_status is
    # one of exact|semantic|upstream|miss (None for rows predating the cache
    # feature). tokens_saved is 0 for misses and non-cache-aware rows.
    cache_status = Column(String(16), nullable=True)
    tokens_saved = Column(Integer, default=0)
    # Chargeback snapshot for locally hosted models (migration 028, AM10):
    # local_deployment_kind is shared.fleet.enums.LocalDeploymentKind; the id is
    # kind-discriminated so it carries no FK.
    local_deployment_kind = Column(Integer, nullable=True)
    local_deployment_id = Column(BigInteger, nullable=True)
    unit_price_input = Column(Numeric(12, 6), nullable=True)
    unit_price_output = Column(Numeric(12, 6), nullable=True)


class LocalGenerationSample(Base):
    """One timed local-model generation (migration 030): feeds the observed-throughput p50."""

    __tablename__ = "local_generation_samples"

    id = Column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    local_deployment_kind = Column(Integer, nullable=False)
    local_deployment_id = Column(BigInteger, nullable=False)
    output_tokens = Column(Integer, nullable=False)
    generation_ms = Column(Integer, nullable=False)
    # 1 = engine-reported decode time, 2 = proxy-measured (consumer stalls excluded)
    timing_source = Column(SmallInteger, nullable=False, default=2, server_default="2")
    user_id = Column(BigInteger, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        CheckConstraint("timing_source IN (1, 2)", name="ck_local_generation_samples_source"),
        Index(
            "ix_local_generation_samples_dep_created",
            "local_deployment_kind",
            "local_deployment_id",
            "created_at",
        ),
        CheckConstraint("output_tokens > 0", name="ck_local_generation_samples_tokens"),
        CheckConstraint("generation_ms > 0", name="ck_local_generation_samples_ms"),
    )


class UsageCache(Base):
    """A precomputed daily/monthly usage snapshot for a virtual key or organization."""

    __tablename__ = "usage_cache"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # Vestigial (gh-207) -- see the identical note on TokenUsage.virtual_key_id above.
    virtual_key_id = Column(Integer, ForeignKey("virtual_keys.id"))
    # The column shared/utils/token_manager.py actually reads/writes --
    # added by migration 020_token_usage_api_key_id.
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    period = Column(String(20), nullable=False)  # daily, monthly
    period_start = Column(DateTime, nullable=False)
    waddleai_tokens_used = Column(Integer, default=0)
    llm_tokens_used = Column(JSON)
    requests_made = Column(Integer, default=0)
    last_updated = Column(DateTime, default=datetime.utcnow)


class TokenConversionRate(Base):
    """Per-provider-model cost rates used to convert LLM tokens into WaddleAI token accounting."""

    __tablename__ = "token_conversion_rates"
    __table_args__ = (
        UniqueConstraint("provider", "model", name="uq_token_conversion_rates_provider_model"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(100), nullable=False)
    model = Column(String(255), nullable=False)
    # Float, not Integer: real rates carry sub-cent decimals (e.g. 0.00015).
    # Widened from Integer by migration 007 immediately before seeding.
    input_rate = Column(Float, nullable=False)  # Cost per token
    output_rate = Column(Float, nullable=False)  # Cost per token
    base_cost_per_waddleai_token = Column(Float, default=0.001)  # Base cost multiplier
    effective_date = Column(DateTime, default=datetime.utcnow)
    enabled = Column(Boolean, default=True)


class ModelRegistry(Base):
    """Catalog of admissible model weights (§2.2/§2.3 platform spec).

    One row per selectable model: carries the license/origin metadata the
    §2.2 PRC-origin deny-list and §2.3 dual-default license-admissibility
    test are checked against, at both registration and fleet `place_model`
    time. `is_utility` marks internal-function models (routing classifier,
    security auditor, embeddings) that are excluded from Free-tier model
    count caps (§2.4 Q#7). Seeded by migration 008 with the §2.3
    dual-default set; §7.1 `model_assignments` (migration 010) is what
    later maps a tool type to one of these rows as its active default.
    """

    __tablename__ = "model_registry"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), unique=True, nullable=False)
    role = Column(String(100), nullable=False)  # routing_classifier, security_auditor, embeddings
    license = Column(String(100), nullable=False)
    origin = Column(String(100), nullable=False)  # Org/country; checked vs. the §2.2 deny-list
    min_vram = Column(Integer, nullable=True)  # Approx. min VRAM in GB; operator-adjustable
    ollama_tag = Column(String(255), nullable=True)
    resolved_digest = Column(String(128), nullable=True)  # sha256, set once resolved at first pull
    is_utility = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    public_id = Column(Uuid, nullable=False, default=uuid.uuid4)  # migration 028
    params_b = Column(Numeric(8, 2), nullable=True)  # parameter count in billions

    __table_args__ = (UniqueConstraint("public_id", name="uq_model_registry_public_id"),)


class RoutingRule(Base):
    """A legacy priority-ordered rule matching requests to a target/fallback AIProvider."""

    __tablename__ = "routing_rules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), unique=True, nullable=False)
    priority = Column(Integer, default=100)
    match_conditions = Column(JSON)  # Model patterns, user groups, etc
    target_provider_id = Column(Integer, ForeignKey("ai_providers.id"))
    fallback_provider_id = Column(Integer, ForeignKey("ai_providers.id"))
    load_balancing_strategy = Column(String(50))  # round_robin, least_latency, cost_optimized
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class OllamaModelRoute(Base):
    """A priority-ordered regex pattern mapping model names to an OllamaDeployment."""

    __tablename__ = "ollama_model_routes"

    id = Column(Integer, primary_key=True, autoincrement=True)
    deployment_id = Column(Integer, ForeignKey("ollama_deployments.id"), nullable=False)
    model_pattern = Column(String(255), nullable=False)  # Regex pattern for model matching
    priority = Column(Integer, default=100)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class UsageLog(Base):
    """A per-request audit record of endpoint, model, token counts, latency, and outcome."""

    __tablename__ = "usage_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    api_key_id = Column(Integer, ForeignKey("api_keys.id"))
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    request_id = Column(String(255))
    endpoint = Column(String(512))
    model = Column(String(255))
    provider = Column(String(100))
    input_tokens = Column(Integer)
    output_tokens = Column(Integer)
    total_tokens = Column(Integer)
    response_time_ms = Column(Integer)
    status_code = Column(Integer)
    error_message = Column(Text)
    timestamp = Column(DateTime, default=datetime.utcnow)


class SecurityLog(Base):
    """A detected-threat audit record: matched rule, severity, and whether it was blocked."""

    __tablename__ = "security_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime, default=datetime.utcnow)
    virtual_key_id = Column(Integer, ForeignKey("virtual_keys.id"))
    # gh-213: shared/security/prompt_security.py (_log_threat / the rate-limit
    # read) and the PyDAL runtime model only ever read/write ``api_key_id``
    # (FK api_keys, same as gh-207's token_usage fix). ``virtual_key_id`` is
    # left in place, unread by any runtime path. Added by migration
    # 023_schema_drift_gh213.
    api_key_id = Column(Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    organization_id = Column(Integer, ForeignKey("organizations.id"))
    request_hash = Column(String(255))
    threat_type = Column(String(100))
    severity = Column(String(50))
    blocked = Column(Boolean, default=False)
    prompt_sample = Column(Text)
    detection_rules = Column(JSON)
    ip_address = Column(String(50))


class EmbeddingSettings(Base):
    """Per-organization (or global default) embedding backend/model configuration."""

    __tablename__ = "embedding_settings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, nullable=True)  # NULL = global default
    backend = Column(String(50), nullable=False, default="ollama")  # ollama, openai, anthropic
    model = Column(String(255), nullable=False, default="nomic-embed-text")
    ollama_host = Column(String(500), default="http://localhost:11434")
    dimensions = Column(Integer, default=768)  # nomic=768, openai-3-small=1536
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class MemoryEmbedding(Base):
    """A stored conversational memory vector, scoped to a user/org session (personal or org)."""

    __tablename__ = "memory_embeddings"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(Integer, nullable=False, index=True)
    organization_id = Column(Integer, nullable=False, index=True)
    session_id = Column(String(255), nullable=False, index=True)
    content = Column(Text, nullable=False)
    embedding_json = Column(
        Text
    )  # JSON-serialized float array; replaced by pgvector column after extension is confirmed
    # gh-213: the native ``embedding vector(768)`` column PgvectorMemoryStore
    # writes is intentionally NOT declared here -- a pgvector type would make
    # create_all() fail on a Postgres without the extension (and on SQLite).
    # init_schema() adds it via ``ALTER TABLE ... ADD COLUMN IF NOT EXISTS``
    # when pgvector is available; migration 023_schema_drift_gh213 does the
    # same for already-provisioned databases that never got it.
    role = Column(String(50), nullable=False)  # user, assistant
    created_at = Column(DateTime, default=datetime.utcnow)
    metadata_ = Column("metadata", JSON, default=dict)
    # Memory access-control scope: 'user' (personal, default) | 'org' (shared).
    # Spec §9.7 field names; v0.4 adds more scope values without renaming.
    scope_type = Column(
        String(20), nullable=False, default="user", server_default="user", index=True
    )
    author_user_id = Column(Integer, nullable=False, index=True)
    # §9.7 (migration 012): remaining scope/trust/version/status/provenance
    # columns. scope_type/author_user_id above already shipped in 006 and are
    # NOT redefined here.
    scope_ref = Column(String(255), nullable=True)
    trust_tier = Column(
        String(20), nullable=False, default="unverified", server_default="unverified"
    )
    version = Column(Integer, nullable=False, default=1, server_default="1")
    superseded_by = Column(Integer, nullable=True)
    status = Column(
        String(20), nullable=False, default="active", server_default="active", index=True
    )
    expires_at = Column(DateTime, nullable=True)


class SessionScratchpad(Base):
    """Per-(org, session, user) KV working set (§6A.1).

    Valkey holds the hot path; this table is the durable spill/re-warm
    tier. All rows are session-scoped, trust `unverified`, and pass
    through shared.memory.provenance.filter_on_write before persist.
    """

    __tablename__ = "session_scratchpad"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, nullable=False, index=True)
    user_id = Column(Integer, nullable=False, index=True)
    session_id = Column(String(255), nullable=False, index=True)
    key = Column(String(255), nullable=False)
    value = Column(Text, nullable=True)
    scope_type = Column(String(20), nullable=False, default="session", server_default="session")
    scope_ref = Column(String(255), nullable=True)
    author_user_id = Column(Integer, nullable=True)
    trust_tier = Column(
        String(20), nullable=False, default="unverified", server_default="unverified"
    )
    version = Column(Integer, nullable=False, default=1, server_default="1")
    superseded_by = Column(Integer, nullable=True)
    status = Column(String(20), nullable=False, default="active", server_default="active")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("org_id", "session_id", "user_id", "key", name="uq_scratchpad_key"),
    )


class ConversationSummary(Base):
    """Threshold-triggered rolling conversation summary (§6A.2).

    Versioned via ``superseded_by`` -- a repeat summarization never mutates
    a prior row; it writes a new version and points the old one forward.
    """

    __tablename__ = "conversation_summaries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(String(255), nullable=False, index=True)
    org_id = Column(Integer, nullable=False, index=True)
    summary = Column(Text, nullable=False)
    covers_through_turn = Column(Integer, nullable=False)
    tokens_summarized = Column(Integer, nullable=False, default=0, server_default="0")
    model_used = Column(String(255), nullable=True)
    scope_type = Column(String(20), nullable=False, default="session", server_default="session")
    scope_ref = Column(String(255), nullable=True)
    author_user_id = Column(Integer, nullable=True)
    trust_tier = Column(
        String(20), nullable=False, default="unverified", server_default="unverified"
    )
    version = Column(Integer, nullable=False, default=1, server_default="1")
    superseded_by = Column(Integer, nullable=True)
    status = Column(String(20), nullable=False, default="active", server_default="active")
    updated_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("org_id", "conversation_id", "version", name="uq_convsum_version"),
    )


class EmbeddingCacheEntry(Base):
    """Content-addressed embedding cache (§6A.3): (model, content_hash) -> vector.

    Deterministic function cache only -- no org column, no plaintext. A
    caller must already possess the content to compute the key, so no
    org-readable data can leak from this table (see shared/memory/embedding_cache.py).
    """

    __tablename__ = "embedding_cache"

    id = Column(Integer, primary_key=True, autoincrement=True)
    model = Column(String(255), nullable=False)
    content_hash = Column(String(64), nullable=False)
    # SQLite/ORM fallback; native vector(768) added on postgres only.
    embedding_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("model", "content_hash", name="uq_embcache_model_hash"),)
    provenance = Column(JSON, nullable=True)


class RAGDocument(Base):
    """A chunked, embedded document in an org's RAG collection, with §9.7 scope/trust/versioning."""

    __tablename__ = "rag_documents"

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, nullable=False, index=True)
    collection = Column(String(255), nullable=False, index=True)
    content = Column(Text, nullable=False)
    embedding_json = Column(Text)  # JSON-serialized float array
    source = Column(String(500))
    created_at = Column(DateTime, default=datetime.utcnow)
    metadata_ = Column("metadata", JSON, default=dict)
    # §9.7 (migration 012) scope/trust/version/status/provenance columns.
    scope_type = Column(String(20), nullable=False, default="org", server_default="org")
    scope_ref = Column(String(255), nullable=True)
    author_user_id = Column(Integer, nullable=True)
    trust_tier = Column(String(20), nullable=False, default="verified", server_default="verified")
    version = Column(Integer, nullable=False, default=1, server_default="1")
    superseded_by = Column(Integer, nullable=True)
    status = Column(
        String(20), nullable=False, default="active", server_default="active", index=True
    )
    expires_at = Column(DateTime, nullable=True)
    provenance = Column(JSON, nullable=True)


class CodeRepo(Base):
    """A git repository registered for CodeRAG indexing (§9.1)."""

    __tablename__ = "code_repos"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, nullable=False, index=True)
    name = Column(String(255), nullable=False)
    source_url = Column(String(1024), nullable=False)
    credentials_ref = Column(String(255), nullable=True)  # provider-credential pattern
    index_status = Column(String(50), nullable=False, default="pending", server_default="pending")
    last_commit = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (UniqueConstraint("org_id", "name", name="uq_code_repos_org_name"),)


class CodeChunk(Base):
    """A tree-sitter-chunked slice of a repo file, branch-scoped (§9.1/§9.7)."""

    __tablename__ = "code_chunks"

    id = Column(Integer, primary_key=True, autoincrement=True)
    repo_id = Column(
        Integer, ForeignKey("code_repos.id", ondelete="CASCADE"), nullable=False, index=True
    )
    path = Column(String(1024), nullable=False)
    symbol = Column(String(512), nullable=True)
    kind = Column(String(20), nullable=False)  # function|method|class|module|window
    start_line = Column(Integer, nullable=False)
    end_line = Column(Integer, nullable=False)
    content = Column(Text, nullable=False)
    embedding_json = Column(Text)  # non-Postgres fallback; real installs use the vector column
    content_hash = Column(String(64), nullable=False, index=True)
    branch_ref = Column(String(255), nullable=False, default="main", server_default="main")
    scope_type = Column(String(20), nullable=False, default="repo", server_default="repo")
    scope_ref = Column(String(255), nullable=True)
    trust_tier = Column(String(20), nullable=False, default="derived", server_default="derived")
    version = Column(Integer, nullable=False, default=1, server_default="1")
    superseded_by = Column(Integer, nullable=True)
    status = Column(
        String(20), nullable=False, default="active", server_default="active", index=True
    )
    expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        Index("idx_code_chunks_repo_branch", "repo_id", "branch_ref"),
        Index("idx_code_chunks_repo_branch_hash", "repo_id", "branch_ref", "content_hash"),
    )


class DocsSource(Base):
    """Per-ecosystem license/rate-limit config for the docs research cache (§9.2/§2.5)."""

    __tablename__ = "docs_sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ecosystem = Column(String(50), nullable=False, unique=True)
    base_url = Column(String(512), nullable=False)
    license = Column(String(100), nullable=False)
    attribution_required = Column(Boolean, nullable=False, default=False, server_default="false")
    robots_ttl = Column(Integer, nullable=False, default=86400, server_default="86400")
    rate_limit_rps = Column(Float, nullable=False, default=1.0, server_default="1.0")
    created_at = Column(DateTime, default=datetime.utcnow)


class DocsCachePage(Base):
    """A fetched-and-converted documentation page, cached with TTL (§9.2).

    No org_id by design: cached content is public, generically-licensed
    language documentation -- never org-private data -- so a shared cache is
    the point (one fetch serves every org).
    """

    __tablename__ = "docs_cache_pages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    ecosystem = Column(String(50), nullable=False, index=True)
    package = Column(String(255), nullable=True)
    version = Column(String(50), nullable=False, default="latest", server_default="latest")
    url = Column(String(1024), nullable=False)
    content_md = Column(Text, nullable=False)
    embedding_json = Column(Text)  # non-Postgres fallback
    license = Column(String(100), nullable=True)
    attribution_required = Column(Boolean, nullable=False, default=False, server_default="false")
    fetched_at = Column(DateTime, default=datetime.utcnow)
    ttl = Column(Integer, nullable=False, default=2592000, server_default="2592000")  # 30d
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("ecosystem", "package", "version", "url", name="uq_docs_cache_lookup"),
    )


class ConversationMemoryConfig(Base):
    """Per-organization conversation-summarization/memory settings (message window, similarity)."""

    __tablename__ = "conversation_memory_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, unique=True, nullable=False)
    enabled = Column(Boolean, default=True)
    max_messages = Column(Integer, default=20)
    similarity_threshold = Column(Float, default=0.7)
    created_at = Column(DateTime, default=datetime.utcnow)


class RAGConfig(Base):
    """Per-organization RAG retrieval settings (collection, top_k, similarity threshold)."""

    __tablename__ = "rag_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(Integer, unique=True, nullable=False)
    enabled = Column(Boolean, default=True)
    collection = Column(String(255), nullable=False, default="default")
    top_k = Column(Integer, default=5)
    similarity_threshold = Column(Float, default=0.7)
    created_at = Column(DateTime, default=datetime.utcnow)


class ModelAssignment(Base):
    """Tool-type -> model assignment (evolves the legacy routing_matrix, §7.1/§7.6).

    The admin's steering wheel: maps a tool type to a default model plus an
    optional escalation model, scoped global or per-org. Pre-declared rows
    seed WaddleAI's own internal functions (security-audit, routing-classifier,
    embeddings, docs-fetch, summarize) per the §2.3 dual-default pattern.
    complexity/region are retained (now nullable) for backward-compat with the
    original routing_matrix lookup shape; new rows written by the smart-routing
    engine leave them unset.
    """

    __tablename__ = "model_assignments"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tool_type = Column(String(50), nullable=False)
    complexity = Column(String(10), nullable=True)
    region = Column(String(5), nullable=True)
    model_name = Column(String(255), nullable=False)
    model_params = Column(String(50))
    vram_gb = Column(Integer)
    capability_score = Column(Float)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # Optional: pin this route to a specific provider credential by label.
    # When set, LLMConnectionManager bypasses the pool selector and uses this
    # credential directly. When None, pool selection applies normally.
    credential_label = Column(String(255), nullable=True)
    # §7.1/§7.3: escalation target for this tool type (overrides the org
    # policy's escalation_target when set); ordered cross-provider equivalents
    # for §7.3 availability failover (provider_failover=same_class).
    escalation_model = Column(String(255), nullable=True)
    fallback_models = Column(JSON, nullable=True)
    # 'global' (scope_ref NULL) or 'org' (scope_ref = organizations.id).
    scope = Column(String(10), nullable=False, default="global", server_default="global")
    scope_ref = Column(Integer, nullable=True)

    __table_args__ = (
        UniqueConstraint("tool_type", "scope", "scope_ref", name="uq_model_assignments_lookup"),
    )


class ModelConfig(Base):
    """Per-model routing metadata (§7.6: replaces the hardcoded model_configs dict).

    Mirrors shared.utils.request_router.ModelConfig: preferred providers, cost
    per token, context/max tokens, and capability tags. Read by the smart
    routing engine and (once migration 010 is live) by request_router itself
    instead of the in-process dict.
    """

    __tablename__ = "model_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    model_name = Column(String(255), nullable=False)
    preferred_providers = Column(JSON, nullable=False, default=list)
    cost_per_token = Column(JSON, nullable=False, default=dict)
    max_tokens = Column(Integer, nullable=False)
    context_length = Column(Integer, nullable=False)
    capabilities = Column(JSON, nullable=False, default=list)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # Deployment scope (migration 029): NULL for global/commercial offers. A vLLM deployment's
    # offer carries its org and public_id so only that deployment may remove or replace it.
    owner_org_id = Column(Integer, nullable=True)
    deployment_public_id = Column(Uuid, nullable=True, index=True)

    __table_args__ = (
        # Global offers are unique by name; org-owned offers are unique per (org, name).
        Index(
            "uq_model_configs_global_name", "model_name", unique=True,
            postgresql_where=text("owner_org_id IS NULL"),
            sqlite_where=text("owner_org_id IS NULL"),
        ),
        Index(
            "uq_model_configs_org_name", "owner_org_id", "model_name", unique=True,
            postgresql_where=text("owner_org_id IS NOT NULL"),
            sqlite_where=text("owner_org_id IS NOT NULL"),
        ),
    )  # fmt: skip


class ModelAlias(Base):
    """Admin-controlled model aliasing (§7.2 stage 0).

    Redirects a client-supplied model name (e.g. gpt-4o) to a target model,
    optionally pinning a target provider. NULL organization_id is a global
    rule; an org-scoped row overrides the global one for that org.
    """

    __tablename__ = "model_aliases"

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    source_model = Column(String(255), nullable=False)
    target_model = Column(String(255), nullable=False)
    target_provider = Column(String(100), nullable=True)
    enabled = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("organization_id", "source_model", name="uq_model_aliases_org_source"),
    )


class ModelAccessPolicy(Base):
    """Per-tenant model-access block rule (model-access-policy design spec §3.3).

    Every row is a deny/block rule keyed by ``scope_type``/``scope_ref``
    (``global``/``org``/``user``/``key``, same polymorphic-scope convention
    as ``CacheConfig``/``hook_rules``) plus a ``model_pattern`` (exact id or
    glob). ``action`` governs what a match does: ``reject`` (default) blocks
    the request outright; ``reroute`` serves ``fallback_model`` instead. See
    ``shared.security.model_access.ModelAccessPolicyResolver`` for the
    narrowest-scope-wins resolution logic and
    ``services.management.app.api.v1.model_access_policies`` for the CRUD
    surface. Proxy-side enforcement is a separate follow-up branch.
    """

    __tablename__ = "model_access_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope_type = Column(String(10), nullable=False)  # 'global' | 'org' | 'user' | 'key'
    scope_ref = Column(String(255), nullable=True)  # NULL only for scope_type='global'
    model_pattern = Column(String(255), nullable=False)
    action = Column(String(10), nullable=False, default="reject", server_default="reject")
    fallback_model = Column(String(255), nullable=True)
    reason = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default="true")
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (Index("idx_map_scope", "scope_type", "scope_ref", "enabled"),)


class RoutingRuleV2(Base):
    """Stage-1 heuristic routing rules (§7.2): cheap, deterministic, no LLM.

    Rules are evaluated in priority order; the first whose ``match`` predicate
    fits the request fires its ``action`` (tool_type and/or route). Replaces
    ad-hoc keyword matching in the legacy routing agent.
    """

    __tablename__ = "routing_rules_v2"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False)
    priority = Column(Integer, nullable=False, default=100)
    match = Column(JSON, nullable=False, default=dict)
    action = Column(JSON, nullable=False, default=dict)
    enabled = Column(Boolean, default=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    created_at = Column(DateTime, default=datetime.utcnow)


class RoutingPolicy(Base):
    """Per-org smart-routing policy (§7.3): mode, escalation, sensitivity, budgets.

    One row per organization; a missing row means engine defaults apply. Also
    absorbs the legacy Valkey ``routing:instructions`` NL-routing UX via
    classifier_prompt (§7.6).
    """

    __tablename__ = "routing_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    mode = Column(String(20), nullable=False, default="local_first")
    escalation_threshold = Column(Integer, nullable=False, default=3)
    escalation_target = Column(String(255), nullable=True)
    classifier_prompt = Column(Text, nullable=True)
    de_escalation = Column(String(20), nullable=False, default="idle_reset")
    idle_reset_minutes = Column(Integer, nullable=False, default=10)
    sensitivity_routing = Column(String(20), nullable=False, default="local_only")
    budget_pressure_enabled = Column(Boolean, nullable=False, default=True)
    provider_failover = Column(String(20), nullable=False, default="off")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class RoutingDecisionTrace(Base):
    """First-class routing decision trace (§7.4): the durable corpus.

    One row per routed request: requirements vector, tool-type source, rules
    fired, classifier output, assignment applied, capability vetoes, qualified
    candidates + scores, pressure signals, and the final choice. Powers the
    per-request WebUI view, aggregate tuning views, and future heuristics
    training data.
    """

    __tablename__ = "routing_decision_traces"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    request_id = Column(String(64), nullable=False, index=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    timestamp = Column(DateTime, default=datetime.utcnow, index=True)
    requirements = Column(JSON, nullable=True)
    tool_type = Column(String(50), nullable=True)
    tool_type_source = Column(String(20), nullable=True)  # explicit | heuristic | classifier
    rules_fired = Column(JSON, nullable=True)
    classifier_output = Column(JSON, nullable=True)
    assignment_model = Column(String(255), nullable=True)
    capability_veto = Column(Boolean, default=False)
    veto_reason = Column(String(255), nullable=True)
    qualified_candidates = Column(JSON, nullable=True)
    pressure_signals = Column(JSON, nullable=True)
    final_model = Column(String(255), nullable=True)
    routed_from = Column(JSON, nullable=True)
    escalated = Column(Boolean, default=False)

    __table_args__ = (Index("idx_rdt_org_timestamp", "organization_id", "timestamp"),)


class AILBUsageRecord(Base):
    """A legacy per-request usage record imported from MarchProxy AILB (pre migration 007 fold)."""

    __tablename__ = "ailb_usage_records"

    id = Column(Integer, primary_key=True, autoincrement=True)
    user_id = Column(String(255), nullable=False, index=True)
    api_key_id = Column(String(255), index=True)
    model = Column(String(255), nullable=False)
    provider = Column(String(100), nullable=False)
    input_tokens = Column(Integer, default=0)
    output_tokens = Column(Integer, default=0)
    total_tokens = Column(Integer, default=0)
    latency_ms = Column(Integer)
    request_id = Column(String(255))
    timestamp = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class ContentFilterRule(Base):
    """A PII/custom-string/regex content-filter rule, its target phase, and enforcement action."""

    __tablename__ = "content_filter_rules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    rule_type = Column(String(20), nullable=False)  # 'builtin_pii', 'custom_string', 'custom_regex'
    target = Column(String(10), nullable=False, default="both")  # 'input', 'output', 'both'
    pattern = Column(Text, nullable=False)
    action = Column(String(10), nullable=False, default="log")  # 'block', 'redact', 'log'
    redact_with = Column(String(100), nullable=True, default="[REDACTED]")
    enabled = Column(Boolean, nullable=False, default=True)
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("idx_cfr_org_enabled", "organization_id", "enabled"),
        Index("idx_cfr_target", "target"),
    )


class ContentFilterAuditLog(Base):
    """An audit record of a content-filter/security-v2 decision, incl. auditor/bypass linkage."""

    __tablename__ = "content_filter_audit_log"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    # gh-207: server_default is load-bearing, not decorative -- this table
    # is written through PyDAL against get_db()'s *reflected* Table object
    # in production (shared/security/content_filter.py), where the
    # Python-side `default=` below never applies (it only fires through the
    # SQLAlchemy ORM insert path). See migration 020_token_usage_api_key_id.
    timestamp = Column(DateTime, nullable=False, default=datetime.utcnow, server_default=func.now())
    phase = Column(String(10), nullable=False)  # 'input', 'output'
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    api_key_id = Column(
        Integer, ForeignKey("api_keys.id", ondelete="SET NULL"), nullable=True, index=True
    )
    ip_address = Column(String(45), nullable=True)
    action_taken = Column(String(10), nullable=False)  # 'allow', 'block', 'redact', 'log'
    violations_json = Column(JSON, nullable=True)
    text_sample = Column(Text, nullable=True)  # First 200 chars for audit
    auditor_used = Column(Boolean, nullable=False, default=False)
    auditor_decision = Column(String(10), nullable=True)  # 'block', 'allow', NULL if not invoked
    request_id = Column(String(64), nullable=True)  # For correlation with proxy logs
    # Security v2 (§8.9) -- migration 011
    policy_id = Column(
        Integer,
        ForeignKey("security_policies.id", ondelete="SET NULL", name="fk_cfal_policy_id"),
        nullable=True,
    )
    intent_categories = Column(JSON, nullable=True)  # Intent-classifier per-category verdicts
    # True if fail_mode=degrade fired (gh-207: server_default is load-bearing --
    # see the identical note on `timestamp` above).
    degraded = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    bypass_grant_id = Column(
        Integer,
        ForeignKey("security_bypass_grants.id", ondelete="SET NULL", name="fk_cfal_bypass_grant"),
        nullable=True,
    )
    redaction_counts = Column(JSON, nullable=True)  # Per-category counts for metering (§8.7/§8.9)

    __table_args__ = (
        Index("idx_cfal_timestamp", "timestamp"),
        Index("idx_cfal_user", "user_id", "timestamp"),
        Index("idx_cfal_org", "organization_id", "timestamp"),
        Index("idx_cfal_action", "action_taken"),
    )


class CacheConfig(Base):
    """Response-cache configuration, resolved at key > org > global precedence.

    One global default row is seeded by migration 009a (scope_type='global',
    scope_ref=NULL); org- and key-scoped rows override it. See
    shared.cache.config.CacheConfigResolver for the resolution logic and
    services.management.app.api.v1.cache_configs for the CRUD surface (§6.4).
    """

    __tablename__ = "cache_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope_type = Column(String(20), nullable=False)  # 'global' | 'org' | 'key'
    scope_ref = Column(String(255), nullable=True)  # org_id/vkey_id as string; NULL for global
    exact_enabled = Column(Boolean, nullable=False, default=True)
    semantic_enabled = Column(Boolean, nullable=False, default=False)
    semantic_threshold = Column(Float, nullable=False, default=0.95)
    ttl_seconds = Column(Integer, nullable=False, default=86400)
    max_entry_kb = Column(Integer, nullable=False, default=256)
    anthropic_cache_control = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (UniqueConstraint("scope_type", "scope_ref", name="uq_cache_configs_scope"),)


class ResponseCacheEntry(Base):
    """Restricted semantic response-cache row (spec §6.2).

    prompt_embedding_json is the portable (SQLite-safe) JSON-serialized float
    array, following the MemoryEmbedding pattern. init_schema() additionally
    adds a native pgvector `prompt_embedding vector(768)` column + HNSW index
    when running against PostgreSQL; migration 009a does the equivalent for
    already-provisioned databases.
    """

    __tablename__ = "response_cache_entries"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, nullable=False, index=True)
    scope_key = Column(String(255), nullable=True)
    model_class = Column(String(255), nullable=False)
    prompt_embedding_json = Column(Text)  # JSON-serialized float array; SQLite-safe fallback
    context_hash = Column(String(64), nullable=False)
    response = Column(JSON, nullable=False)
    hit_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)

    __table_args__ = (Index("idx_rce_org_model_expires", "org_id", "model_class", "expires_at"),)


class SecurityPolicy(Base):
    """Scoped security policy row (§8.1).

    Resolution chain is global -> org -> model -> tool/function, most-specific
    field wins (per-field merge, not whole-row replace -- see
    shared/security/policy_resolver.py::PolicyResolver).
    """

    __tablename__ = "security_policies"

    id = Column(Integer, primary_key=True, autoincrement=True)
    scope_type = Column(String(10), nullable=False)  # 'global' | 'org' | 'model' | 'tool'
    scope_ref = Column(String(255), nullable=True)  # NULL=global; else org id / model / tool name
    # Configurable columns are nullable: NULL = inherit from the
    # next-more-general scope (see migration 011 docstring). Only the
    # seeded 'global' row is fully populated.
    tier1_enabled = Column(Boolean, nullable=True)
    tier2_enabled = Column(Boolean, nullable=True)
    tier3_enabled = Column(Boolean, nullable=True)
    tier4_enabled = Column(Boolean, nullable=True)
    tier4_model = Column(String(100), nullable=True)
    intent_classifier_enabled = Column(Boolean, nullable=True)
    intent_categories = Column(JSON, nullable=True)
    direction = Column(String(10), nullable=False, default="both")  # 'input'|'output'|'both'
    block_action = Column(String(10), nullable=True)  # 'block' | 'redact' | 'flag'
    fail_mode = Column(String(10), nullable=True)  # 'open' | 'closed' | 'degrade'
    on_unclassifiable = Column(String(10), nullable=True)  # 'reject' | 'degrade'
    auditor_timeout_ms = Column(Integer, nullable=True)
    latency_budget_ms = Column(Integer, nullable=True)
    sample_rate = Column(Integer, nullable=True)
    upstream_filters = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("idx_secpol_scope", "scope_type", "scope_ref", "direction", unique=True),
    )


class SecurityBypassGrant(Base):
    """Scope-based authorized bypass grant (§8.6) -- researchers/red teams.

    Grantable per user or virtual key; never a role check. Enforcement lives
    in shared/security/bypass.py::BypassResolver, which additionally requires
    the `security:bypass` OIDC scope on the caller's token.
    """

    __tablename__ = "security_bypass_grants"

    id = Column(Integer, primary_key=True, autoincrement=True)
    subject_type = Column(String(10), nullable=False)  # 'user' | 'vkey'
    subject_ref = Column(String(255), nullable=False)
    mode = Column(String(10), nullable=False, default="shadow")  # 'shadow' | 'skip'
    scope_narrow = Column(JSON, nullable=True)
    include_upstream = Column(Boolean, nullable=False, default=False)
    granted_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("idx_secbypass_subject", "subject_type", "subject_ref"),
        Index("idx_secbypass_expires", "expires_at"),
    )


class McpEndpoint(Base):
    """Admin-registered external MCP server WaddleAI re-serves via its gateway (§11.4).

    Discovered tools are namespaced (`elder.*`) and merged into WaddleAI's
    own `/mcp` surface. `namespace` is unique per org (migration 014) so
    two endpoints registered by the same org can never collide on tool
    names at aggregation time.
    """

    __tablename__ = "mcp_endpoints"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(255), nullable=False)
    url = Column(String(1024), nullable=False)
    transport = Column(String(20), nullable=False)  # 'streamable_http', 'stdio'
    # 'none', 'header', 'oauth2_client_credentials', 'oauth2_auth_code'
    auth_type = Column(String(40), nullable=False)
    auth_config = Column(JSON, nullable=True)
    identity_mode = Column(String(20), nullable=False, default="shared")  # 'shared', 'per_user'
    namespace = Column(String(100), nullable=False)
    credentials_ref = Column(String(255), nullable=True)
    status = Column(String(20), nullable=False, default="active")  # 'active', 'disabled', 'error'
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    user_links = relationship(
        "McpUserLink", back_populates="endpoint", cascade="all, delete-orphan"
    )

    __table_args__ = (
        UniqueConstraint("org_id", "namespace", name="uq_mcp_endpoints_org_namespace"),
    )


class McpUserLink(Base):
    """Per-user encrypted OAuth token for a `per_user` identity `McpEndpoint` (§11.4/§11.5).

    Links the authenticated caller's opaque id to their own token at the
    external MCP server so calls carry the real caller's identity.
    `access_token_enc`/`refresh_token_enc` are Fernet-encrypted at rest via
    `shared.security.credential_encryption` (the same helper
    `ProviderCredential.api_key` uses) -- never plaintext, never returned
    in an API response, never logged.
    """

    __tablename__ = "mcp_user_links"

    id = Column(Integer, primary_key=True, autoincrement=True)
    endpoint_id = Column(
        Integer, ForeignKey("mcp_endpoints.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_uuid = Column(String(36), nullable=False)
    access_token_enc = Column(String(2048), nullable=True)
    refresh_token_enc = Column(String(2048), nullable=True)
    expires_at = Column(DateTime, nullable=True)
    status = Column(String(20), nullable=False, default="linked")  # 'linked', 'expired', 'revoked'
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    endpoint = relationship("McpEndpoint", back_populates="user_links")

    __table_args__ = (
        UniqueConstraint("endpoint_id", "user_uuid", name="uq_mcp_user_links_endpoint_user"),
    )


class ManagedMcpServer(Base):
    """An operator-owned immutable MCP workload and its gateway endpoint (§11/Wave 5)."""

    __tablename__ = "managed_mcp_servers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    endpoint_id = Column(
        Integer, ForeignKey("mcp_endpoints.id", ondelete="SET NULL"), nullable=True
    )
    name = Column(String(255), nullable=False)
    namespace = Column(String(255), nullable=False)
    k8s_name = Column(String(63), nullable=False)  # org-scoped K8s object name; globally unique
    image = Column(String(1024), nullable=False)  # digest-pinned; validated before persistence
    transport = Column(String(32), nullable=False)
    status = Column(String(32), nullable=False, default="pending")
    discovered_tools = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_managed_mcp_servers_org_name"),
        UniqueConstraint("namespace", "k8s_name", name="uq_managed_mcp_servers_k8s_name"),
    )


class ConfigurationRevision(Base):
    """Redacted, immutable DAC source revision; secrets are never persisted here (§20)."""

    __tablename__ = "configuration_revisions"

    id = Column(Integer, primary_key=True, autoincrement=True)
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    manifest_digest = Column(String(64), nullable=False)
    manifest_redacted = Column(JSON, nullable=False)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "org_id", "name", "manifest_digest", name="uq_configuration_revisions_identity"
        ),
    )


class ManifestApplyRun(Base):
    """Auditable reviewed DAC plan and its per-resource outcomes (§20.3)."""

    __tablename__ = "manifest_apply_runs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    revision_id = Column(
        Integer, ForeignKey("configuration_revisions.id", ondelete="SET NULL"), nullable=True
    )
    org_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    plan_id = Column(String(128), nullable=False)
    plan = Column(JSON, nullable=False)
    outcomes = Column(JSON, nullable=True)
    status = Column(String(32), nullable=False)
    actor_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class LocalVectorCollection(Base):
    """A collection registered with ``PgvectorVectorStore`` (spec §17, local-only profile).

    ``dimensions``/``embedder_id`` are the source of truth
    ``VectorCollectionMismatchError`` checks against on every
    ``ensure_collection`` call -- a reopen with either field disagreeing is
    refused rather than silently accepted. See migration 015 for why vectors
    are JSON text, not a native pgvector column.
    """

    __tablename__ = "local_vector_collections"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(255), nullable=False, unique=True)
    dimensions = Column(Integer, nullable=False)
    embedder_id = Column(String(255), nullable=False)
    distance = Column(String(20), nullable=False, default="cosine")
    created_at = Column(DateTime, default=datetime.utcnow)


class LocalVectorPoint(Base):
    """A single vector + payload within a ``LocalVectorCollection`` (spec §17)."""

    __tablename__ = "local_vector_points"

    id = Column(Integer, primary_key=True, autoincrement=True)
    collection_id = Column(
        Integer,
        ForeignKey("local_vector_collections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    external_id = Column(String(255), nullable=False)
    vector_json = Column(Text, nullable=False)  # JSON-serialized float array
    payload_json = Column(Text, nullable=False, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint(
            "collection_id", "external_id", name="uq_local_vector_points_collection_external"
        ),
    )


class AuditLog(Base):
    """Admin-action audit trail: one row per state-changing /api/v1 request (G10).

    Records who (``user_id`` -- a reference to the identity table, never the raw
    username, per the PII-tokenization boundary), what (method + path +
    resource id), when, and the outcome (HTTP status). Written by the
    ``app.audit`` after-request middleware, never by individual handlers.
    """

    __tablename__ = "audit_log"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    # server_default is load-bearing: the middleware inserts through PyDAL
    # against get_db()'s reflected Table, where the Python-side default never
    # fires (same rationale as ContentFilterAuditLog.timestamp, gh-207).
    created_at = Column(
        DateTime, nullable=False, default=datetime.utcnow, server_default=func.now()
    )
    user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    method = Column(String(10), nullable=False)  # POST | PUT | PATCH | DELETE
    path = Column(String(512), nullable=False)
    resource_id = Column(String(255), nullable=True)
    status_code = Column(Integer, nullable=False)

    __table_args__ = (
        Index("idx_audit_log_created_at", "created_at"),
        Index("idx_audit_log_user", "user_id", "created_at"),
        Index("idx_audit_log_org", "organization_id", "created_at"),
    )


class SessionStatus(IntEnum):
    """Lifecycle status codes for ``ephemeral_sessions``."""

    ACTIVE = 1
    EXPIRED = 2
    PURGED = 3


class WorkflowMode(IntEnum):
    """Execution mode codes for ``workflow_definitions``."""

    CHAT = 1
    WORKLOAD = 2


class GitSyncStatus(IntEnum):
    """Sync state codes for ``workflow_git_repos``."""

    NEVER = 1
    OK = 2
    CONFLICT = 3
    ERROR = 4


class WorkflowRunStatus(IntEnum):
    """Execution status codes for ``workflow_runs``."""

    QUEUED = 1
    RUNNING = 2
    SUCCEEDED = 3
    FAILED = 4
    CANCELLED = 5
    TIMED_OUT = 6


_BIGINT_PK = BigInteger().with_variant(Integer, "sqlite")


class EphemeralSession(Base):
    """Metadata row for a TTL-bounded Valkey-backed ephemeral chat session."""

    __tablename__ = "ephemeral_sessions"

    id = Column(_BIGINT_PK, primary_key=True, autoincrement=True)
    public_id = Column(
        String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()), index=True
    )
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    model = Column(String(255), nullable=False)
    mcp_endpoint_ids = Column(JSON, nullable=True)
    ttl_seconds = Column(Integer, nullable=False, default=3600)
    status = Column(SmallInteger, nullable=False, default=int(SessionStatus.ACTIVE))
    turn_count = Column(Integer, nullable=False, default=0)
    token_count = Column(BigInteger, nullable=False, default=0)
    expires_at = Column(DateTime, nullable=False)
    purged_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("idx_ephemeral_sessions_org_user", "organization_id", "user_id"),
        Index("idx_ephemeral_sessions_expires_status", "expires_at", "status"),
    )


class WorkflowGitRepo(Base):
    """External Git repository configuration for folder-per-workload manifests."""

    __tablename__ = "workflow_git_repos"

    id = Column(_BIGINT_PK, primary_key=True, autoincrement=True)
    public_id = Column(
        String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()), index=True
    )
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True)
    name = Column(String(255), nullable=False)
    repo_url = Column(String(1024), nullable=False)
    default_branch = Column(String(128), nullable=False, default="main")
    auth_type = Column(SmallInteger, nullable=False, default=1)
    # Fernet-encrypted with enc: prefix via shared.security.credential_encryption
    encrypted_credential = Column(String(2048), nullable=True)
    last_sync_status = Column(SmallInteger, nullable=False, default=int(GitSyncStatus.NEVER))
    last_commit_sha = Column(String(64), nullable=True)
    last_synced_at = Column(DateTime, nullable=True)
    last_error = Column(String(512), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_workflow_git_repos_org_name"),
    )


class WorkflowDefinition(Base):
    """Lightweight AgentWorkflow definition scoped to an organization and optional team."""

    __tablename__ = "workflow_definitions"

    id = Column(_BIGINT_PK, primary_key=True, autoincrement=True)
    public_id = Column(
        String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()), index=True
    )
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True)
    git_repo_id = Column(
        _BIGINT_PK, ForeignKey("workflow_git_repos.id", ondelete="SET NULL"), nullable=True
    )
    slug = Column(String(63), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    mode = Column(SmallInteger, nullable=False, default=int(WorkflowMode.WORKLOAD))
    current_revision_id = Column(_BIGINT_PK, nullable=True)
    git_commit_sha = Column(String(64), nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("organization_id", "slug", name="uq_workflow_definitions_org_slug"),
    )


class WorkflowRevision(Base):
    """Immutable secret-validated revision of an AgentWorkflow manifest and scripts."""

    __tablename__ = "workflow_revisions"

    id = Column(_BIGINT_PK, primary_key=True, autoincrement=True)
    public_id = Column(
        String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()), index=True
    )
    workflow_id = Column(
        _BIGINT_PK, ForeignKey("workflow_definitions.id", ondelete="CASCADE"), nullable=False
    )
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    version = Column(Integer, nullable=False)
    manifest_digest = Column(String(64), nullable=False)
    manifest_yaml = Column(Text, nullable=False)
    scripts_bundle = Column(JSON, nullable=True)
    source_prompt = Column(Text, nullable=True)
    created_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        UniqueConstraint("workflow_id", "version", name="uq_workflow_revisions_wf_version"),
    )


class WorkflowRun(Base):
    """Single sandboxed Kubernetes Job execution record for an AgentWorkflow revision."""

    __tablename__ = "workflow_runs"

    id = Column(_BIGINT_PK, primary_key=True, autoincrement=True)
    public_id = Column(
        String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()), index=True
    )
    workflow_id = Column(
        _BIGINT_PK, ForeignKey("workflow_definitions.id", ondelete="CASCADE"), nullable=False
    )
    revision_id = Column(
        _BIGINT_PK, ForeignKey("workflow_revisions.id", ondelete="RESTRICT"), nullable=False
    )
    organization_id = Column(
        Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False
    )
    team_id = Column(Integer, ForeignKey("teams.id", ondelete="SET NULL"), nullable=True)
    triggered_by = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    status = Column(SmallInteger, nullable=False, default=int(WorkflowRunStatus.QUEUED))
    k8s_namespace = Column(String(255), nullable=True)
    k8s_job_name = Column(String(63), nullable=True)
    input_payload = Column(JSON, nullable=True)
    output_payload = Column(JSON, nullable=True)
    step_trace = Column(JSON, nullable=True)
    error_message = Column(String(1024), nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        Index("idx_workflow_runs_org_wf_created", "organization_id", "workflow_id", "created_at"),
        Index("idx_workflow_runs_status", "status"),
    )


def init_schema(database_url: str):
    """Initialize database schema using SQLAlchemy.

    Enables the pgvector extension and creates all tables. After table creation,
    adds native vector columns (requires pgvector) and IVFFlat indexes for fast
    similarity search.
    """
    # SQLAlchemy 2.0+ requires 'postgresql://' not 'postgres://'
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)

    engine = create_engine(database_url)

    # Enable pgvector extension (optional — degrades gracefully without it)
    vector_available = False
    try:
        with engine.connect() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            conn.commit()
        vector_available = True
    except Exception as e:
        logger.warning(
            "pgvector extension not available: %s. "
            "Vector search features (memory embeddings, RAG) will be disabled.",
            e,
        )

    # Create all tables if they don't exist
    Base.metadata.create_all(engine, checkfirst=True)

    # Add native vector columns and IVFFlat indexes (pgvector-specific, idempotent)
    if vector_available:
        with engine.connect() as conn:
            # Add vector columns if not present
            conn.execute(
                text("ALTER TABLE memory_embeddings ADD COLUMN IF NOT EXISTS embedding vector(768)")
            )
            conn.execute(
                text("ALTER TABLE rag_documents ADD COLUMN IF NOT EXISTS embedding vector(768)")
            )
            # IVFFlat indexes for cosine similarity search
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS memory_embeddings_emb_idx "
                    "ON memory_embeddings USING ivfflat (embedding vector_cosine_ops) "
                    "WITH (lists = 100)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS rag_documents_emb_idx "
                    "ON rag_documents USING ivfflat (embedding vector_cosine_ops) "
                    "WITH (lists = 100)"
                )
            )
            # Response cache: native vector column + HNSW (spec §6.2). HNSW
            # (not IVFFlat) matches migration 009a's index type exactly.
            conn.execute(
                text(
                    "ALTER TABLE response_cache_entries "
                    "ADD COLUMN IF NOT EXISTS prompt_embedding vector(768)"
                )
            )
            # Knowledge layer (§9): code_chunks + docs_cache_pages vector columns.
            # Guarded the same way as above -- idempotent, skipped gracefully
            # if pgvector is unavailable. Table-level DDL/FTS for these lives
            # in migration 012; this block only adds the vector column so a
            # fresh install via create_all() gets vector search too.
            conn.execute(
                text("ALTER TABLE code_chunks ADD COLUMN IF NOT EXISTS embedding vector(768)")
            )
            conn.execute(
                text("ALTER TABLE docs_cache_pages ADD COLUMN IF NOT EXISTS embedding vector(768)")
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS code_chunks_emb_idx "
                    "ON code_chunks USING ivfflat (embedding vector_cosine_ops) "
                    "WITH (lists = 100)"
                )
            )
            # regression: headless-auth (H1) -- these two CREATE INDEX
            # statements were previously concatenated into a single `text()`
            # call with no statement separator ("...vector_cosine_ops)CREATE
            # INDEX..."), which psycopg2 rejects outright as a syntax error.
            # init_schema() is the sole schema-bootstrap path on a genuinely
            # fresh database (gh-207 defect 4), so this raised on every real
            # first-time deploy with pgvector available, aborting init_schema()
            # before it returned -- caught here only because this branch's
            # live-Postgres regression test (tests/integration/
            # test_ha_h1_service_account_seats.py) actually calls init_schema()
            # against a real Postgres container; every other caller either
            # mocks the engine or runs against sqlite (vector_available=False,
            # so this block never executed).
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_rce_prompt_embedding_hnsw "
                    "ON response_cache_entries USING hnsw (prompt_embedding vector_cosine_ops)"
                )
            )
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS docs_cache_pages_emb_idx "
                    "ON docs_cache_pages USING ivfflat (embedding vector_cosine_ops) "
                    "WITH (lists = 100)"
                )
            )
            conn.commit()

    return engine
