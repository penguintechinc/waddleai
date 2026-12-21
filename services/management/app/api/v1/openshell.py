"""WaddleAI Management API v1 - Bundled OpenShell Server & Client Configuration.

Flag-gated (``waddleai.openshell``, default OFF -> 404 on config/profile routes;
``GET /api/v1/openshell/flags`` reports the resolved flag state so the WebUI can
hide or show the OpenShell configuration page).

Base defaults mirror PenguinTech's ``admin/config/openshell/{gateway.toml,
agent-policy.yaml}`` (Schema v2 + Agent VMM Policy v1), with every field and
toggle editable via API, WebUI, MCP, and CLI.

Tenant isolation: organization scope is derived strictly from the validated JWT
(``g.user.get("organization_id")``), never from request params or body. Every
response is an explicit dataclass DTO under ``@validate_response``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from quart import g, jsonify, request
from quart_schema import validate_response

from shared.auth.rbac import Permission
from shared.utils.feature_flags import is_feature_enabled
from shared.utils.openshell_config import (
    default_openshell_config,
    lint_agent_policy_yaml,
    merge_openshell_config,
    render_agent_policy_yaml,
    render_gateway_toml,
    validate_openshell_config,
)

from ... import extensions
from . import api_v1_bp
from .auth import require_auth, require_scope

logger = logging.getLogger(__name__)

OPENSHELL_FLAG = "waddleai.openshell"
OPENSHELL_SERVICE_FLAG = "waddleai.service.openshell"
OPENSHELL_APP_FLAG = "waddleai.app.openshell"
_MAX_POLICY_YAML_BYTES = 65_536


# ---------------------------------------------------------------------------
# DTOs
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class OpenShellFlagsResponse:
    """Feature-flag status for the OpenShell UI surface."""

    openshell: bool


@dataclass(slots=True)
class OpenShellConfigResponse:
    """Response body for GET/PUT /api/v1/openshell/config and POST .../reset."""

    public_id: str
    bundled_gateway_url: str
    configured: bool
    enabled: bool
    gateway_url: str
    policy_name: str
    schema_version: int
    policy_version: str
    compute_driver: str
    allow_unauthenticated_users: bool
    max_sandboxes_per_tenant: int
    sandbox_idle_timeout_seconds: int
    policy_prover_enabled: bool
    enforce_waddleai_proxy: bool
    client_bootstrap_enabled: bool
    compute: dict[str, Any] = field(default_factory=dict)
    network: dict[str, Any] = field(default_factory=dict)
    credentials: dict[str, Any] = field(default_factory=dict)
    filesystem: dict[str, Any] = field(default_factory=dict)
    landlock: dict[str, Any] = field(default_factory=dict)
    display: dict[str, Any] = field(default_factory=dict)
    safe_fetch: dict[str, Any] = field(default_factory=dict)
    sandbox_runtime: dict[str, Any] = field(default_factory=dict)
    allowed_binaries: list[str] = field(default_factory=list)
    custom_policy_yaml: str = ""
    gateway_toml: str = ""
    agent_policy_yaml: str = ""
    updated_at: str | None = None


@dataclass(slots=True)
class OpenShellClientProfileResponse:
    """Machine-readable client bootstrap profile consumed by penguind / CLI / MCP."""

    public_id: str
    enabled: bool
    gateway_url: str
    spiffe_id: str
    policy_name: str
    compute_driver: str
    enforce_waddleai_proxy: bool
    compute: dict[str, Any] = field(default_factory=dict)
    network: dict[str, Any] = field(default_factory=dict)
    credentials: dict[str, Any] = field(default_factory=dict)
    filesystem: dict[str, Any] = field(default_factory=dict)
    landlock: dict[str, Any] = field(default_factory=dict)
    display: dict[str, Any] = field(default_factory=dict)
    safe_fetch: dict[str, Any] = field(default_factory=dict)
    sandbox_runtime: dict[str, Any] = field(default_factory=dict)
    allowed_binaries: list[str] = field(default_factory=list)
    gateway_toml: str = ""
    agent_policy_yaml: str = ""


@dataclass(slots=True)
class OpenShellPolicyLintResponse:
    """Response body for POST /api/v1/openshell/policy/lint."""

    valid: bool
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class OpenShellBundleInfo:
    """Metadata and resolved flag state for one Foundation v0.8 OpenShell bundle."""

    id: str
    kind: str
    target: str
    wit_package: str
    feature_flag: str
    enabled: bool


@dataclass(slots=True)
class OpenShellBundlesResponse:
    """Response body for GET /api/v1/openshell/bundles."""

    openshell_flag_enabled: bool
    bundles: list[OpenShellBundleInfo] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bundled_gateway_url() -> str:
    """Return the cluster-bundled OpenShell gateway URL from env, if wired."""
    return os.getenv("OPENSHELL_GATEWAY_URL", "http://waddleai-openshell:17670").strip()


def _spiffe_id() -> str:
    """Return the reserved SPIFFE ID for the bundled OpenShell server."""
    env = os.getenv("WADDLEAI_ENV", "alpha").strip() or "alpha"
    return f"spiffe://penguintech.io/{env}/waddleai-openshell"


def _openshell_enabled(org_id: int) -> bool:
    """Check whether the ``waddleai.openshell`` feature flag is enabled for the org."""
    return bool(is_feature_enabled(OPENSHELL_FLAG, str(org_id)))


def _gate(org_id: int) -> tuple[Any, int] | None:
    """Return a 404 response tuple when the OpenShell feature flag is OFF."""
    if not _openshell_enabled(org_id):
        return jsonify({"status": "error", "error": "not_found"}), 404
    return None


def _internal_error(operation: str, exc: Exception) -> tuple[Any, int]:
    """Log full error server-side and return a safe 500 envelope with correlation id."""
    error_id = uuid.uuid4().hex
    logger.error("%s failed [error_id=%s]", operation, error_id, exc_info=exc)
    return jsonify({"error": "Internal server error", "error_id": error_id}), 500


def _resolve_row_config(row: Any, *, bundled: str) -> tuple[str, dict[str, Any], bool, str | None]:
    """Hydrate a full OpenShell config dict from a DB row (or base defaults when absent)."""
    defaults = default_openshell_config(bundled_gateway_url=bundled)
    if row is None:
        return str(uuid.uuid4()), defaults, False, None

    stored_json = getattr(row, "config_json", None) or {}
    cfg = merge_openshell_config(defaults, stored_json if isinstance(stored_json, dict) else {})
    # Keep top-level columns authoritative if stored_json was sparse
    cfg["enabled"] = bool(row.enabled)
    if row.gateway_url:
        cfg["gateway_url"] = row.gateway_url
    updated = row.updated_at.isoformat() if getattr(row, "updated_at", None) else None
    return str(row.public_id), cfg, True, updated


def _build_config_response(
    public_id: str,
    cfg: dict[str, Any],
    *,
    bundled: str,
    configured: bool,
    updated_at: str | None,
) -> OpenShellConfigResponse:
    """Build an explicit OpenShellConfigResponse DTO including rendered TOML & YAML."""
    return OpenShellConfigResponse(
        public_id=public_id,
        bundled_gateway_url=bundled,
        configured=configured,
        enabled=bool(cfg["enabled"]),
        gateway_url=str(cfg["gateway_url"] or bundled),
        policy_name=str(cfg["policy_name"]),
        schema_version=int(cfg["schema_version"]),
        policy_version=str(cfg["policy_version"]),
        compute_driver=str(cfg["compute_driver"]),
        allow_unauthenticated_users=bool(cfg["allow_unauthenticated_users"]),
        max_sandboxes_per_tenant=int(cfg["max_sandboxes_per_tenant"]),
        sandbox_idle_timeout_seconds=int(cfg["sandbox_idle_timeout_seconds"]),
        policy_prover_enabled=bool(cfg["policy_prover_enabled"]),
        enforce_waddleai_proxy=bool(cfg["enforce_waddleai_proxy"]),
        client_bootstrap_enabled=bool(cfg["client_bootstrap_enabled"]),
        compute=dict(cfg["compute"]),
        network=dict(cfg["network"]),
        credentials=dict(cfg["credentials"]),
        filesystem=dict(cfg["filesystem"]),
        landlock=dict(cfg["landlock"]),
        display=dict(cfg["display"]),
        safe_fetch=dict(cfg["safe_fetch"]),
        sandbox_runtime=dict(cfg["sandbox_runtime"]),
        allowed_binaries=list(cfg["allowed_binaries"]),
        custom_policy_yaml=str(cfg["custom_policy_yaml"]),
        gateway_toml=render_gateway_toml(cfg),
        agent_policy_yaml=render_agent_policy_yaml(cfg),
        updated_at=updated_at,
    )


def _db() -> Any:
    """Return the initialized penguin-dal handle or fail loud."""
    if extensions.db is None:
        raise RuntimeError("database not initialized")
    return extensions.db


def _persist_org_config(org_id: int, cfg: dict[str, Any]) -> Any:
    """Upsert an organization's OpenShell config row in penguin-dal."""
    now = datetime.utcnow()
    dal = _db()
    existing = dal(dal.openshell_configs.organization_id == org_id).select().first()
    row_fields = {
        "enabled": bool(cfg["enabled"]),
        "gateway_url": str(cfg["gateway_url"]),
        "sandbox_driver": str(cfg["compute_driver"]),
        "default_network_policy": str(cfg["network"].get("default_egress", "deny")),
        "max_sandboxes_per_tenant": int(cfg["max_sandboxes_per_tenant"]),
        "sandbox_idle_timeout_seconds": int(cfg["sandbox_idle_timeout_seconds"]),
        "policy_prover_enabled": bool(cfg["policy_prover_enabled"]),
        "enforce_waddleai_proxy": bool(cfg["enforce_waddleai_proxy"]),
        "client_bootstrap_enabled": bool(cfg["client_bootstrap_enabled"]),
        "allowed_egress_domains": list(cfg["network"].get("allow_domains") or []),
        "allowed_binaries": list(cfg["allowed_binaries"]),
        "policy_yaml": str(cfg["custom_policy_yaml"]),
        "config_json": cfg,
        "updated_at": now,
    }
    if existing:
        dal(dal.openshell_configs.id == existing.id).update(**row_fields)
    else:
        dal.openshell_configs.insert(
            public_id=str(uuid.uuid4()),
            organization_id=org_id,
            **row_fields,
        )
    dal.commit()
    return dal(dal.openshell_configs.organization_id == org_id).select().first()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@api_v1_bp.route("/openshell/flags", methods=["GET"])
@require_auth
@validate_response(OpenShellFlagsResponse, 200)
async def get_openshell_flags():
    """Return whether OpenShell is enabled for the caller's organization."""
    org_id = int(g.user.get("organization_id") or 0)
    enabled = await asyncio.to_thread(_openshell_enabled, org_id)
    return OpenShellFlagsResponse(openshell=enabled)


@api_v1_bp.route("/openshell/config", methods=["GET"])
@require_auth
@require_scope(Permission.OPENSHELL_ADMIN)
@validate_response(OpenShellConfigResponse, 200)
async def get_openshell_config():
    """Get the OpenShell server configuration for the caller's organization."""
    org_id = int(g.user.get("organization_id") or 0)
    gated = await asyncio.to_thread(_gate, org_id)
    if gated is not None:
        return gated

    bundled = _bundled_gateway_url()
    try:

        def _fetch():
            dal = _db()
            return dal(dal.openshell_configs.organization_id == org_id).select().first()

        row = await asyncio.to_thread(_fetch)
        public_id, cfg, configured, updated_at = _resolve_row_config(row, bundled=bundled)
        return _build_config_response(
            public_id, cfg, bundled=bundled, configured=configured, updated_at=updated_at
        )
    except Exception as exc:
        return _internal_error("get_openshell_config", exc)


@api_v1_bp.route("/openshell/config", methods=["PUT"])
@require_auth
@require_scope(Permission.OPENSHELL_ADMIN)
@validate_response(OpenShellConfigResponse, 200)
async def update_openshell_config():
    """Create or partially/fully update the organization's OpenShell configuration."""
    org_id = int(g.user.get("organization_id") or 0)
    gated = await asyncio.to_thread(_gate, org_id)
    if gated is not None:
        return gated

    body = await request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "JSON object body required"}), 400

    bundled = _bundled_gateway_url()
    try:

        def _load_and_save():
            dal = _db()
            existing = dal(dal.openshell_configs.organization_id == org_id).select().first()
            _, current, _, _ = _resolve_row_config(existing, bundled=bundled)
            merged = merge_openshell_config(current, body)
            err = validate_openshell_config(merged)
            if err:
                return {"error": err}, None
            custom_yaml = (merged.get("custom_policy_yaml") or "").strip()
            if custom_yaml:
                lint_errors = lint_agent_policy_yaml(custom_yaml)
                if lint_errors:
                    return {
                        "error": "invalid custom_policy_yaml",
                        "errors": lint_errors,
                    }, None
            saved = _persist_org_config(org_id, merged)
            return None, saved

        err_payload, row = await asyncio.to_thread(_load_and_save)
        if err_payload:
            return jsonify(err_payload), 400
        public_id, cfg, configured, updated_at = _resolve_row_config(row, bundled=bundled)
        return _build_config_response(
            public_id, cfg, bundled=bundled, configured=configured, updated_at=updated_at
        )
    except Exception as exc:
        return _internal_error("update_openshell_config", exc)


@api_v1_bp.route("/openshell/config/reset", methods=["POST"])
@require_auth
@require_scope(Permission.OPENSHELL_ADMIN)
@validate_response(OpenShellConfigResponse, 200)
async def reset_openshell_config():
    """Reset the organization's OpenShell configuration to PenguinTech base defaults."""
    org_id = int(g.user.get("organization_id") or 0)
    gated = await asyncio.to_thread(_gate, org_id)
    if gated is not None:
        return gated

    bundled = _bundled_gateway_url()
    try:

        def _reset():
            defaults = default_openshell_config(bundled_gateway_url=bundled)
            return _persist_org_config(org_id, defaults)

        row = await asyncio.to_thread(_reset)
        public_id, cfg, configured, updated_at = _resolve_row_config(row, bundled=bundled)
        return _build_config_response(
            public_id, cfg, bundled=bundled, configured=configured, updated_at=updated_at
        )
    except Exception as exc:
        return _internal_error("reset_openshell_config", exc)


@api_v1_bp.route("/openshell/client-profile", methods=["GET"])
@require_auth
@validate_response(OpenShellClientProfileResponse, 200)
async def get_openshell_client_profile():
    """Return the OpenShell client bootstrap profile for penguind / CLI / MCP."""
    org_id = int(g.user.get("organization_id") or 0)
    gated = await asyncio.to_thread(_gate, org_id)
    if gated is not None:
        return gated

    bundled = _bundled_gateway_url()
    try:

        def _fetch():
            dal = _db()
            return dal(dal.openshell_configs.organization_id == org_id).select().first()

        row = await asyncio.to_thread(_fetch)
        public_id, cfg, _, _ = _resolve_row_config(row, bundled=bundled)
        if not cfg.get("client_bootstrap_enabled", True):
            return jsonify({"error": "Client bootstrap is disabled for this organization"}), 403

        return OpenShellClientProfileResponse(
            public_id=public_id,
            enabled=bool(cfg["enabled"]),
            gateway_url=str(cfg["gateway_url"] or bundled),
            spiffe_id=_spiffe_id(),
            policy_name=str(cfg["policy_name"]),
            compute_driver=str(cfg["compute_driver"]),
            enforce_waddleai_proxy=bool(cfg["enforce_waddleai_proxy"]),
            compute=dict(cfg["compute"]),
            network=dict(cfg["network"]),
            credentials=dict(cfg["credentials"]),
            filesystem=dict(cfg["filesystem"]),
            landlock=dict(cfg["landlock"]),
            display=dict(cfg["display"]),
            safe_fetch=dict(cfg["safe_fetch"]),
            sandbox_runtime=dict(cfg["sandbox_runtime"]),
            allowed_binaries=list(cfg["allowed_binaries"]),
            gateway_toml=render_gateway_toml(cfg),
            agent_policy_yaml=render_agent_policy_yaml(cfg),
        )
    except Exception as exc:
        return _internal_error("get_openshell_client_profile", exc)


@api_v1_bp.route("/openshell/policy/lint", methods=["POST"])
@require_auth
@require_scope(Permission.OPENSHELL_READ)
@validate_response(OpenShellPolicyLintResponse, 200)
async def lint_openshell_policy():
    """Lint a supplied Policy Schema v1 YAML document or the active org's rendered policy."""
    org_id = int(g.user.get("organization_id") or 0)
    gated = await asyncio.to_thread(_gate, org_id)
    if gated is not None:
        return gated

    body = await request.get_json(silent=True)
    if body is not None and not isinstance(body, dict):
        return jsonify({"error": "JSON object body required"}), 400

    raw_policy = body.get("policy_yaml") if isinstance(body, dict) else None
    if raw_policy is not None and not isinstance(raw_policy, str):
        return jsonify({"error": "policy_yaml must be a string"}), 400
    if isinstance(raw_policy, str) and len(raw_policy.encode("utf-8")) > _MAX_POLICY_YAML_BYTES:
        return (
            jsonify(
                {"error": f"policy_yaml exceeds maximum size of {_MAX_POLICY_YAML_BYTES} bytes"}
            ),
            400,
        )

    bundled = _bundled_gateway_url()
    try:
        if raw_policy and raw_policy.strip():
            policy_yaml = raw_policy
        else:

            def _fetch():
                dal = _db()
                return dal(dal.openshell_configs.organization_id == org_id).select().first()

            row = await asyncio.to_thread(_fetch)
            _, cfg, _, _ = _resolve_row_config(row, bundled=bundled)
            policy_yaml = render_agent_policy_yaml(cfg)

        errors = lint_agent_policy_yaml(policy_yaml)
        return OpenShellPolicyLintResponse(valid=len(errors) == 0, errors=errors)
    except Exception as exc:
        return _internal_error("lint_openshell_policy", exc)


@api_v1_bp.route("/openshell/bundles", methods=["GET"])
@require_auth
@require_scope(Permission.OPENSHELL_READ)
@validate_response(OpenShellBundlesResponse, 200)
async def get_openshell_bundles():
    """Return Foundation v0.8 OpenShell bundle metadata and resolved feature-flag states."""
    org_id = int(g.user.get("organization_id") or 0)
    gated = await asyncio.to_thread(_gate, org_id)
    if gated is not None:
        return gated

    def _resolve_flags() -> tuple[bool, bool, bool]:
        did = str(org_id)
        return (
            bool(is_feature_enabled(OPENSHELL_FLAG, did)),
            bool(is_feature_enabled(OPENSHELL_SERVICE_FLAG, did)),
            bool(is_feature_enabled(OPENSHELL_APP_FLAG, did)),
        )

    openshell_enabled, service_enabled, app_enabled = await asyncio.to_thread(_resolve_flags)
    return OpenShellBundlesResponse(
        openshell_flag_enabled=openshell_enabled,
        bundles=[
            OpenShellBundleInfo(
                id="openshell-service",
                kind="service",
                target="svc-openshell",
                wit_package="penguin:openshell-service@1.0.0",
                feature_flag=OPENSHELL_SERVICE_FLAG,
                enabled=service_enabled,
            ),
            OpenShellBundleInfo(
                id="openshell-app",
                kind="app",
                target="svc-openshell",
                wit_package="penguin:openshell-app@1.0.0",
                feature_flag=OPENSHELL_APP_FLAG,
                enabled=app_enabled,
            ),
        ],
    )
