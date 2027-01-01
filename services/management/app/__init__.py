"""WaddleAI Management Server - Quart Application Factory.

Manages AI providers, Ollama deployments, usage tracking, and MarchProxy AILB integration.
"""

import asyncio
import logging
import os
import time
from datetime import datetime

import quart_cors
from quart import Quart, Response

from .config import Config
from .extensions import db, init_extensions, redis_client

# Process start time for uptime metric
_START_TIME = time.time()


def _auto_register_k8s_ollama_sync(app):
    """Auto-register the in-cluster Ollama DaemonSet when OLLAMA_HOST is set by Helm.

    When ollama.enabled=true in the Helm chart, OLLAMA_HOST is injected pointing
    to the waddleai-ollama ClusterIP Service. This registers it as a managed
    kubernetes-daemonset deployment so WaddleAI can track health and models.

    This performs blocking DB I/O and must only be invoked via
    `asyncio.to_thread(...)` from an async context (see `_auto_register_k8s_ollama`).
    """
    ollama_host = os.environ.get("OLLAMA_HOST")
    mode = app.config.get("OLLAMA_MANAGEMENT_MODE", "both")

    if not ollama_host or mode == "manual":
        return

    try:
        from .extensions import db as _db

        existing = _db(_db.ollama_deployments.endpoint_url == ollama_host).select().first()
        if existing:
            return

        _db.ollama_deployments.insert(
            name="k8s-gpu-pool",
            endpoint_url=ollama_host,
            deployment_type="kubernetes-daemonset",
            gpu_config={
                "gpu_count": 1,
                "node_selector": {"gpu": "true"},
                "tolerations": [
                    {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}
                ],
            },
            resource_limits={
                "cpu_limit": "4",
                "memory_limit": "16Gi",
                "shared_storage_size": "200Gi",
            },
            status="running",
            health_status="unknown",
            auto_start=False,
            created_at=datetime.utcnow(),
        )
        _db.commit()
        app.logger.info(f"Auto-registered in-cluster Ollama DaemonSet at {ollama_host}")
    except Exception as e:
        app.logger.warning(f"Failed to auto-register Ollama deployment: {e}")


def _bootstrap_cilium_reconcile_sync(app):
    """Run one bootstrap Cilium policy reconcile at startup.

    Non-blocking (invoked via asyncio.to_thread), swallow-and-log — startup
    must succeed even when Cilium is absent, the flag is off, or the k8s API
    is unreachable. The reconciler itself never raises; this wrapper exists
    only to guard against an unexpected import-time failure.
    """
    try:
        from .extensions import db as _db
        from .services.cilium_policy import CiliumPolicyReconciler

        status = CiliumPolicyReconciler(_db).reconcile()
        app.logger.info(
            "Bootstrap Cilium reconcile: skipped=%s reason=%s applied=%d degraded=%s",
            status.skipped,
            status.reason,
            len(status.applied),
            status.degraded,
        )
    except Exception as e:
        app.logger.warning(f"Bootstrap Cilium reconcile failed (non-fatal): {e}")


def build_vllm_reconciler(app):
    """Build the vLLM lifecycle reconciler, or None when it is disabled or has no engine.

    ``WADDLEAI_VLLM_RECONCILER=0`` disables it. The prefer-local rule factory is looked up from
    ``shared.routing.prefer_local``; the reconciler defaults to its real
    ``create_prefer_local_rule``, so a deployment requesting ``prefer_local`` gets its rule.
    """
    import os

    if os.environ.get("WADDLEAI_VLLM_RECONCILER", "1") == "0":
        app.logger.info("vLLM reconciler disabled by WADDLEAI_VLLM_RECONCILER=0")
        return None
    from .extensions import db as _db

    engine = getattr(_db, "engine", None)
    if _db is None or engine is None:
        app.logger.warning("vLLM reconciler not started: no database engine for the leader lock")
        return None
    from .services.model_store import PullPoller
    from .services.vllm_reconciler import PgAdvisoryLeaderGuard, VllmReconciler

    return VllmReconciler(
        _db,
        guard=PgAdvisoryLeaderGuard(engine),
        pull_poller=PullPoller(),
    )


def build_llamacpp_rpc_reconciler(app):
    """Build the llama.cpp RPC status reconciler, or None when disabled or without an engine.

    ``WADDLEAI_LLAMACPP_RPC_RECONCILER=0`` disables it. It has its own leader lock (distinct from
    the vLLM loop's), so each loop elects one management replica independently.
    """
    import os

    if os.environ.get("WADDLEAI_LLAMACPP_RPC_RECONCILER", "1") == "0":
        app.logger.info("llama.cpp RPC reconciler disabled by WADDLEAI_LLAMACPP_RPC_RECONCILER=0")
        return None
    from .extensions import db as _db

    engine = getattr(_db, "engine", None)
    if _db is None or engine is None:
        app.logger.warning("llama.cpp RPC reconciler not started: no database engine")
        return None
    from .services.llamacpp_rpc_reconcile import RPC_ADVISORY_LOCK_KEY, LlamaCppRpcReconciler
    from .services.vllm_reconciler import PgAdvisoryLeaderGuard

    return LlamaCppRpcReconciler(_db, guard=PgAdvisoryLeaderGuard(engine, RPC_ADVISORY_LOCK_KEY))


def _assert_credential_encryption_configured(app) -> None:
    """Refuse to boot when provider-credential encryption is unconfigured.

    This service stores provider API keys, so a missing
    CREDENTIAL_ENCRYPTION_KEY is a deployment misconfiguration, not a runtime
    condition. Checking it at startup rather than at first write is the whole
    point: a per-request failure surfaces as a 500 buried in logs, at an
    arbitrary later moment, precisely when a secret was about to be written.
    A boot failure is loud, immediate, and attributable to the deploy that
    caused it (regression: audit-2026-09-14).
    """
    from shared.security.credential_encryption import (
        KEY_ENV_VAR,
        PLAINTEXT_OPT_IN_ENV_VAR,
        CredentialEncryptionNotConfiguredError,
        get_encryption_config,
    )

    try:
        encryption_config = get_encryption_config()
    except CredentialEncryptionNotConfiguredError as err:
        message = (
            f"Refusing to start: {KEY_ENV_VAR} is not set. The management "
            "service stores provider API keys and will not run without "
            f"credential encryption. Set {KEY_ENV_VAR} (the Helm chart "
            "generates one on first install), or set "
            f"{PLAINTEXT_OPT_IN_ENV_VAR}=1 to accept plaintext credential "
            "storage in a development environment."
        )
        app.logger.critical(message)
        raise CredentialEncryptionNotConfiguredError(message) from err

    if encryption_config.enabled:
        app.logger.info("Provider-credential encryption enabled (%s is set).", KEY_ENV_VAR)
    else:
        app.logger.warning(
            "INSECURE: starting with provider credentials stored as PLAINTEXT — "
            "%s is unset and %s permits it. Development only.",
            KEY_ENV_VAR,
            PLAINTEXT_OPT_IN_ENV_VAR,
        )


def create_app(config_class=Config):
    """Quart application factory."""
    # This service publishes /.well-known/jwks.json (well_known.py) for
    # every other validator to consume, so an ephemeral, per-replica signing
    # keystore is a real outage here, not a tolerable dev default -- opt into
    # shared.auth.penguin_auth.create_oidc_provider()'s hard-fail guard
    # instead of its (backward-compatible, proxy-preserving) warn-only
    # default. setdefault, not a plain assignment, so an operator/test
    # harness can still force it off explicitly. Set before anything else so
    # it is in place before the first lazily-created OIDC provider call.
    os.environ.setdefault("OIDC_REQUIRE_DURABLE_KEYSTORE", "true")

    app = Quart(__name__)
    app.config.from_object(config_class)

    # Configure logging explicitly rather than via logging.basicConfig(), which
    # silently no-ops once any handler already exists on the root logger (a
    # footgun against init_observability()'s own OTel LoggingHandler, added
    # later in this factory) and is the exact hand-rolled pattern
    # testing.md's smoke-test logging-conformance gate forbids
    # (tests/smoke/test_telemetry_emission.py, gh-finding-O3).
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.DEBUG if app.config["DEBUG"] else logging.INFO)
    if not root_logger.handlers:
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(
            logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
        )
        root_logger.addHandler(console_handler)
    app.logger.info("Initializing WaddleAI Management Server")

    # Fail closed before anything is served: a missing credential-encryption
    # key must stop the deploy, not wait to become a 500 on the first write.
    _assert_credential_encryption_configured(app)

    # Initialize extensions
    init_extensions(app)

    # Enable CORS
    app = quart_cors.cors(app, allow_origin=app.config.get("CORS_ORIGINS", ["*"]))

    # OpenAPI schema generation (see .api.v1.openapi for the public/full split
    # and why quart-schema's default unauthenticated mount is disabled).
    from .api.v1.openapi import init_openapi

    init_openapi(app)

    # Register blueprints
    register_blueprints(app)

    # Register error handlers
    register_error_handlers(app)

    # Auto-register in-cluster Ollama when deployed via Helm with ollama.enabled=true
    @app.before_serving
    async def _auto_register_k8s_ollama():
        await asyncio.to_thread(_auto_register_k8s_ollama_sync, app)

    # Bootstrap Cilium policy reconcile (control-plane only; never in the
    # AIProxy request path). No-ops cleanly when the flag is off or Cilium
    # CRDs are absent (§12.3).
    @app.before_serving
    async def _bootstrap_cilium_reconcile():
        await asyncio.to_thread(_bootstrap_cilium_reconcile_sync, app)

    # vLLM-on-Ray fleet lifecycle (leader-guarded; a no-op for orgs with the flags off).
    @app.before_serving
    async def _start_vllm_reconciler():
        reconciler = build_vllm_reconciler(app)
        if reconciler is not None:
            app.extensions["vllm_reconciler"] = reconciler
            app.extensions["vllm_reconciler_task"] = asyncio.ensure_future(reconciler.run_forever())

    @app.after_serving
    async def _stop_vllm_reconciler():
        task = app.extensions.pop("vllm_reconciler_task", None)
        app.extensions.pop("vllm_reconciler", None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # llama.cpp multi-node (RPC) status loop: sibling of the vLLM loop under its own leader lock.
    @app.before_serving
    async def _start_llamacpp_rpc_reconciler():
        reconciler = build_llamacpp_rpc_reconciler(app)
        if reconciler is not None:
            app.extensions["llamacpp_rpc_reconciler"] = reconciler
            app.extensions["llamacpp_rpc_reconciler_task"] = asyncio.ensure_future(
                reconciler.run_forever()
            )

    @app.after_serving
    async def _stop_llamacpp_rpc_reconciler():
        task = app.extensions.pop("llamacpp_rpc_reconciler_task", None)
        app.extensions.pop("llamacpp_rpc_reconciler", None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # Health check endpoint
    @app.route("/healthz")
    async def healthz():
        """Kubernetes-style health check - tolerant of transient DB issues."""
        # During startup, DB connections may not be immediately available in all workers
        # Return 200 if app is running, even if DB connection fails temporarily
        return "healthy", 200

    @app.route("/readyz")
    async def readyz():
        """Kubernetes-style readiness check."""
        from . import extensions as _ext

        checks = {"database": False, "redis": False}

        try:
            from sqlalchemy import text

            with _ext.db.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            checks["database"] = True
        except Exception as exc:
            # Expected/ignorable: readiness probe reports "not ready" on a down
            # dependency rather than raising -- the DB being unreachable IS the
            # signal this endpoint exists to report, not a bug to surface here.
            app.logger.debug("Readiness DB check failed: %s", exc)

        try:
            if _ext.redis_client:
                _ext.redis_client.ping()
                checks["redis"] = True
        except Exception as exc:
            # Expected/ignorable: same rationale as the DB check above.
            app.logger.debug("Readiness Redis check failed: %s", exc)

        all_ready = all(checks.values())
        return {"ready": all_ready, "checks": checks}, 200 if all_ready else 503

    @app.route("/livez")
    async def livez():
        """Kubernetes-style liveness check — always 200 while process is running."""
        return "alive", 200

    @app.route("/metrics")
    async def metrics():
        """Prometheus scrape surface: real RED metrics + availability gauges.

        The RED counters/histogram (``waddleai_requests_total`` /
        ``waddleai_request_duration_seconds``) are recorded on every request by
        the OTel ASGI middleware (``app.observability``); this endpoint renders
        the full prometheus_client registry via ``generate_latest()`` -- no
        longer the four hand-rolled static gauges that never reflected traffic.
        OTLP export is the primary telemetry path; this is the secondary
        HPA/ServiceMonitor scrape surface (critical-rules Observability).
        """
        from prometheus_client import CONTENT_TYPE_LATEST

        from shared.utils.metrics import get_management_metrics

        from . import extensions as _ext
        from .observability import DB_UP, REDIS_UP, UPTIME

        db_up = 0
        redis_up = 0

        try:
            from sqlalchemy import text

            with _ext.db.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            db_up = 1
        except Exception as exc:
            # Expected/ignorable: a down dependency reports as a 0-valued gauge,
            # not a scrape failure -- that is the metric's entire purpose.
            app.logger.debug("Metrics DB check failed: %s", exc)

        try:
            if _ext.redis_client:
                _ext.redis_client.ping()
                redis_up = 1
        except Exception as exc:
            # Expected/ignorable: same rationale as the DB check above.
            app.logger.debug("Metrics Redis check failed: %s", exc)

        DB_UP.set(db_up)
        REDIS_UP.set(redis_up)
        UPTIME.set(time.time() - _START_TIME)

        return Response(get_management_metrics().get_metrics(), mimetype=CONTENT_TYPE_LATEST)

    # Audit trail (G10): one after-request hook writes an audit_log row for
    # every state-changing /api/v1 request -- who/what/when/outcome, user id
    # only (never raw username). Registered before OTel wraps the ASGI app so
    # the hook runs inside the request context where g.user is available.
    from .audit import register_audit_middleware

    register_audit_middleware(app)

    # OpenTelemetry (O1): traces + metrics + logs bootstrap, ASGI request spans,
    # RED metrics, and SQLAlchemy query spans. No-op without an OTLP endpoint.
    from .observability import init_observability

    init_observability(app)

    app.logger.info("WaddleAI Management Server initialized successfully")
    return app


def register_blueprints(app):
    """Register API blueprints."""
    from .api.v1 import (
        ai_sandbox_agent_reports,  # noqa: F401 -- registers /agent/status and /agent/audit
        ai_sandbox_agent_sync,  # noqa: F401 -- registers /agent/sync
        ai_sandbox_audit_admin,  # noqa: F401 -- registers GET /audit onto ai_sandbox_bp
        ai_sandbox_machines,  # noqa: F401 -- registers machine routes onto ai_sandbox_bp
        ai_sandbox_sandboxes,  # noqa: F401 -- registers sandbox reads and stop onto ai_sandbox_bp
        api_v1_bp,
        hook_metrics,  # noqa: F401 -- registers GET /hooks/metrics onto hooks_bp
        hook_rules,  # noqa: F401 -- registers admin CRUD routes onto hooks_bp
    )
    from .api.v1.ai_sandbox_agent import ai_sandbox_agent_bp
    from .api.v1.ai_sandbox_policies import ai_sandbox_bp
    from .api.v1.hooks import hooks_bp
    from .api.v1.manifests import manifests_bp
    from .api.v1.model_access_policies import model_access_policies_bp
    from .api.v1.model_aliases import model_aliases_bp
    from .api.v1.openapi import openapi_bp
    from .api.v1.routing_assignments import routing_assignments_bp
    from .api.v1.routing_decisions import routing_decisions_bp
    from .api.v1.routing_dry_run import routing_dry_run_bp
    from .api.v1.routing_policies import routing_policies_bp
    from .api.v1.routing_rules import routing_rules_bp
    from .api.v1.security_policies import security_policies_bp
    from .api.v1.well_known import well_known_bp

    app.register_blueprint(api_v1_bp, url_prefix="/api/v1")
    app.register_blueprint(openapi_bp)
    app.register_blueprint(well_known_bp)
    app.register_blueprint(routing_assignments_bp)
    app.register_blueprint(routing_policies_bp)
    app.register_blueprint(routing_rules_bp)
    app.register_blueprint(model_aliases_bp)
    app.register_blueprint(model_access_policies_bp)
    app.register_blueprint(manifests_bp)
    app.register_blueprint(routing_decisions_bp)
    app.register_blueprint(routing_dry_run_bp)
    app.register_blueprint(security_policies_bp)
    app.register_blueprint(ai_sandbox_bp)
    app.register_blueprint(ai_sandbox_agent_bp)
    app.register_blueprint(hooks_bp)

    app.logger.info("Registered API v1 blueprints")


def register_error_handlers(app):
    """Register error handlers."""
    from quart import jsonify

    @app.errorhandler(400)
    async def bad_request(error):
        return (
            jsonify(
                {
                    "error": "Bad Request",
                    "message": str(error.description)
                    if hasattr(error, "description")
                    else str(error),
                }
            ),
            400,
        )

    @app.errorhandler(401)
    async def unauthorized(error):
        return jsonify({"error": "Unauthorized", "message": "Authentication required"}), 401

    @app.errorhandler(403)
    async def forbidden(error):
        return jsonify({"error": "Forbidden", "message": "Insufficient permissions"}), 403

    @app.errorhandler(404)
    async def not_found(error):
        return jsonify({"error": "Not Found", "message": "Resource not found"}), 404

    @app.errorhandler(413)
    async def payload_too_large(error):
        """Werkzeug raises this when a request body exceeds MAX_CONTENT_LENGTH."""
        return (
            jsonify(
                {
                    "error": "Payload Too Large",
                    "message": (
                        "Request body exceeds the maximum allowed size "
                        f"({app.config['MAX_CONTENT_LENGTH']} bytes)"
                    ),
                }
            ),
            413,
        )

    @app.errorhandler(500)
    async def internal_error(error):
        app.logger.error(f"Internal server error: {error}")
        return jsonify(
            {"error": "Internal Server Error", "message": "An unexpected error occurred"}
        ), 500
