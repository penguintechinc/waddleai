"""WaddleAI Proxy Server: OpenAI-compatible API proxy with routing, security, and token management.

Quart-based async HTTP server with a gRPC sidecar (routing/security/memory
evaluation) for tool callers.
"""

import os
import sys

sys.path.append(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
# grpc_server.py does `from grpc_proto.waddleai.v1 import ...` (bare import,
# no `apps.proxy_server.` prefix) -- that package only resolves when this
# directory itself is on sys.path. Production's Docker WORKDIR happens to be
# here; the contract-test harness launches with cwd=proxy (one level up), so
# add it explicitly rather than depending on invocation-specific cwd.
sys.path.append(os.path.dirname(__file__))

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiohttp
import jwt
import structlog
from jwt import PyJWKClientError, PyJWKSet
from penguin_aaa.audit.emitter import Emitter
from penguin_aaa.audit.sinks import StdoutSink
from penguin_aaa.middleware import AuditMiddleware, OIDCAuthMiddleware
from prometheus_client import CONTENT_TYPE_LATEST
from quart import Quart, Response, abort, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from shared.agents import SecurityAgent, UsageTracker
from shared.auth.jwks_verifier import JWKSVerifier, JWKSVerifierConfig, create_jwks_verifier
from shared.auth.penguin_auth import (
    build_rbac_enforcer,
    claims_dict_to_user_context,
    create_jwks_oidc_rp,
    create_oidc_provider,
    issue_token,
    user_context_to_claims_dict,
    verify_token_via_jwks,
)
from shared.auth.rbac import (
    ROLE_PERMISSIONS,
    AuthenticationError,
    Permission,
    RBACManager,
    Role,
    UserContext,
)
from shared.cache.response_cache import RESPONSE_CACHE_FLAG, create_response_cache
from shared.database.models import get_db
from shared.routing.classifier_connector import LLMConnectorClassifierClient
from shared.routing.engine import RoutingEngine
from shared.routing.grpc_adapter import RoutingEngineRouteEvaluator
from shared.security.content_filter import ContentFilter
from shared.security.prompt_security import create_security_scanner
from shared.utils.feature_flags import is_feature_enabled
from shared.utils.health_checks import WaddleAIHealthMonitor
from shared.utils.llm_connectors import create_llm_connection_manager
from shared.utils.memory_integration import create_memory_manager
from shared.utils.metrics import get_proxy_metrics
from shared.utils.ollama_endpoint import resolve_ollama_url
from shared.utils.request_router import RoutingStrategy, create_request_router
from shared.utils.token_manager import create_token_manager

from . import streaming
from .feature_flag_cache import FeatureFlagsHelper
from .grpc_server import CallerIdentity, ServerComponents, run_grpc_in_thread
from .mcp_mount import MCPMount, McpServiceFactory
from .mem0_api import mem0_bp, set_memory_manager
from .pipeline import (
    METERING_FLAG,
    AuthStage,
    CacheStage,
    DispatchStage,
    MeterStage,
    PipelineContext,
    ProxyPipeline,
    RoutingStage,
    SecurityInStage,
    SecurityOutStage,
    Stage,
    TokenBudgetStage,
)
from .pipeline.knowledge_stage import (
    KNOWLEDGE_INJECT_FLAG,
    KnowledgeInjectStage,
)
from .pipeline.memory_stages import (
    DedupStage,
    ScratchpadStage,
    SummarizationStage,
)
from .pipeline.quota_stage import QuotaStage
from .quota_hooks import build_quota_engine, reconcile_quota, release_held_quota
from .quota_sweeper import run_quota_sweeper, stop_quota_sweeper, sweeper_interval_s

# Configure structured logging
structlog.configure(
    processors=[structlog.processors.TimeStamper(fmt="ISO"), structlog.processors.JSONRenderer()],
    wrapper_class=structlog.stdlib.BoundLogger,
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger(__name__)

# Initialize metrics
proxy_metrics = get_proxy_metrics()

_license_client: Any = None


def _get_license_client() -> Any:
    """Lazily construct + cache the shared ``penguin_licensing.LicenseClient`` (product="waddleai").

    Same pattern as ``services/management/app/api/v1/fleet.py``'s
    ``_get_license_client`` -- one client per process, reused by every
    licence-gated feature (currently ``ContentFilter``'s NER tier) rather
    than a new client per call site.
    """
    global _license_client
    if _license_client is None:
        from penguin_licensing import LicenseClient

        from shared.licensing.domain_bypass import apply_deployment_host

        _license_client = LicenseClient(
            license_key=os.environ.get("LICENSE_KEY", ""),
            product="waddleai",
            base_url=os.environ.get("LICENSE_SERVER_URL", "https://license.penguintech.io"),
        )
        apply_deployment_host(_license_client)
    return _license_client


# ---------------------------------------------------------------------------
# Contract-test mode (WADDLEAI_STUB_UPSTREAM=1)
#
# Single flag, reused everywhere a test-only accommodation is needed (per
# tests/contract/conftest.py's proxy_url fixture). Every block gated on this
# flag is inert in production; see docs/../task-A3-report.md for the full
# rationale behind each gate.
# ---------------------------------------------------------------------------
_TEST_MODE = os.getenv("WADDLEAI_STUB_UPSTREAM") == "1"
_TEST_AUTH_ROUTE = "/_contract_test/token"
# wa-{key_id}-{secret}: the middle segment MUST be a single dash-free token
# equal to the api_keys.key_id column below -- fix/mgmt-auth-scale parses key_id
# via split("-")[1] for O(1) API-key auth, so a dashed middle segment breaks it.
_TEST_API_KEY_VALUE = "wa-contracttestkey-secretvalue"
_STUB_COMPLETION_TEXT = "This is a deterministic stub completion for WaddleAI contract tests."


class _InProcessJWKSClient:
    """Adapts an in-process ``OIDCProvider``'s JWKS document to ``PyJWKClient``'s interface.

    WADDLEAI_STUB_UPSTREAM=1 only (see ``ProxyServer.startup()``): the proxy
    is both issuer and validator for its own seeded contract-test tokens,
    with no live external JWKS endpoint to fetch from. Reads
    ``OIDCProvider.jwks()`` directly -- the exact same document management's
    ``/.well-known/jwks.json`` route serves in production (both delegate to
    the same ``KeyStore.get_jwks()``) -- instead of making an HTTP round
    trip back to this same single-worker hypercorn process, which would
    block the only event-loop thread on the very connection it is waiting
    to accept.
    """

    def __init__(self, provider: Any) -> None:
        """Bind this adapter to *provider* (the process's own OIDCProvider)."""
        self._provider = provider

    def get_signing_key_from_jwt(self, token: str) -> Any:
        """Return the ``PyJWK`` matching *token*'s ``kid`` header, or raise."""
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            raise PyJWKClientError(f"Malformed token header: {exc}") from exc
        for jwk in self._provider.jwks().get("keys", []):
            if jwk.get("kid") == kid:
                return PyJWKSet.from_dict({"keys": [jwk]}).keys[0]
        raise PyJWKClientError(f'Unable to find a signing key that matches: "{kid}"')


def _stub_llm_response(model: str, messages: list) -> tuple:
    """Deterministic fixed completion (WADDLEAI_STUB_UPSTREAM=1 only).

    Brief Step 1: bypass the real connector/provider dispatch so golden
    snapshots are stable across runs. Only the network call to an actual LLM
    provider is skipped — token accounting, memory storage, content
    filtering, and the response envelope are all still the real code path.
    """
    return (
        _STUB_COMPLETION_TEXT,
        {"provider": "stub", "input_tokens": 12, "output_tokens": 11},
    )


def _cache_flag_enabled(distinct_id: str) -> bool:
    """Whether waddleai.response_cache is on for this caller (spec §14.5, fail-safe OFF)."""
    return is_feature_enabled(RESPONSE_CACHE_FLAG, distinct_id, default=False)


# Opt-out kill-switch (ops O7-b): unseen/OFF (default) means true SSE
# streaming is ON; flipping this ON falls back to the pre-existing
# fully-buffered-JSON behavior for `stream: true` requests, as a rollback
# lever if the new streaming path misbehaves in production.
_DISABLE_SSE_STREAMING_FLAG = "waddleai.disable-sse-streaming"


def _sse_streaming_disabled(distinct_id: str) -> bool:
    """Whether the true-SSE-streaming kill-switch is ON (legacy buffered JSON) for this caller."""
    return is_feature_enabled(_DISABLE_SSE_STREAMING_FLAG, distinct_id, default=False)


def _build_waddleai_cache_usage(ctx: PipelineContext) -> dict:
    """Additive `usage.waddleai` block (spec §6.4): cache status + tokens saved.

    Response-shape-additive only: existing usage fields are never touched.
    On an exact/semantic hit, CacheStage already populated
    ctx.cache_status/ctx.tokens_saved. On a miss, checks whether the
    *upstream* provider itself reported prompt-cache usage (Anthropic
    cache_read_input_tokens, OpenAI cached_tokens, Gemini
    cached_content_token_count) and reports status="upstream" if so.
    """
    if ctx.cache_status in ("exact", "semantic"):
        return {
            "cache": ctx.cache_status,
            "cached_tokens": ctx.tokens_saved,
            "tokens_saved": ctx.tokens_saved,
        }

    usage = ctx.usage or {}
    from shared.cache.upstream import (
        AnthropicPromptCacheOrchestrator,
        extract_gemini_cached_tokens,
        extract_openai_cached_tokens,
    )

    cached_tokens = 0
    if ctx.provider == "anthropic":
        _creation, cached_tokens = AnthropicPromptCacheOrchestrator.extract_cache_usage(usage)
    elif ctx.provider in ("openai", "xai"):
        cached_tokens = extract_openai_cached_tokens(usage)
    elif ctx.provider == "gemini":
        cached_tokens = extract_gemini_cached_tokens(usage)

    if cached_tokens > 0:
        return {"cache": "upstream", "cached_tokens": cached_tokens, "tokens_saved": cached_tokens}

    return {"cache": "miss", "cached_tokens": 0, "tokens_saved": 0}


def _maybe_write_back_cache(ctx: PipelineContext, response_dict: dict, usage: dict) -> None:
    """Fire the CacheStage-provided write-back, if any, once the response is known safe to cache.

    Poisoning defense (spec §3.6): called only from route handlers, only
    after `pipeline.run()` has returned with ctx.blocked == False -- i.e.
    only after SecurityOutStage has already passed. A cache hit is never
    re-written (ctx.cache_hit).
    """
    if ctx.cache_hit or ctx.cache_write_back is None:
        return
    asyncio.ensure_future(ctx.cache_write_back(response_dict, usage))


def _waddleai_usage_meta(ctx: PipelineContext) -> dict | None:
    """Build the additive `usage.waddleai` object from ctx.usage_meta (§6A.5).

    Returns None when there is nothing to report (flag off, or the memory
    stages ran but had no effect) so callers omit the key entirely rather
    than adding an empty/zeroed object to every response -- additive-only,
    never renames or removes an existing usage field (§14.2).
    """
    if not ctx.usage_meta:
        return None
    result: dict = {}
    if "summarized" in ctx.usage_meta:
        result["summarized"] = ctx.usage_meta["summarized"]
    if ctx.usage_meta.get("tokens_elided"):
        result["tokens_elided"] = ctx.usage_meta["tokens_elided"]
    if ctx.usage_meta.get("tokens_saved"):
        result["tokens_saved"] = ctx.usage_meta["tokens_saved"]
    if ctx.usage_meta.get("scratchpad_substitutions"):
        result["scratchpad_substitutions"] = ctx.usage_meta["scratchpad_substitutions"]
    return result or None


def _merge_waddleai_usage(cache_meta: dict | None, memory_meta: dict | None) -> dict | None:
    """Combine §6.4 cache accounting and §6A.5 proxy-memory accounting into one `usage.waddleai`.

    Both features report a `tokens_saved` figure; spec §6A.4 has memory
    savings "surface in usage.waddleai.tokens_saved alongside cache
    savings", so the two are summed into a single field rather than one
    clobbering the other. Every other key is disjoint between the two
    inputs. Returns None only when both inputs are None, so a flag-off,
    no-memory-activity response omits the `waddleai` key entirely (§14.2)
    instead of adding an empty object.
    """
    if cache_meta is None and memory_meta is None:
        return None
    merged: dict = dict(cache_meta or {})
    for key, value in (memory_meta or {}).items():
        if key == "tokens_saved" and "tokens_saved" in merged:
            merged["tokens_saved"] += value
        else:
            merged[key] = value
    return merged


# ---------------------------------------------------------------------------
# Request-body validation (OpenAI / Anthropic wire-format sensitive)
#
# Both chat_completions() and claude_messages() read an untyped JSON body.
# These helpers reject a malformed body with a 400 in the format-correct error
# envelope BEFORE any pipeline work, replacing the pre-existing behaviour where
# a bad body raised inside the handler and surfaced as a generic 500. They stay
# deliberately permissive of the many optional OpenAI/Anthropic params: only the
# genuinely required `messages` array (non-empty, objects) and the type of an
# optional `model` are enforced, so no valid upstream request is rejected.
# ---------------------------------------------------------------------------


def _validate_chat_completions_body(body: Any) -> tuple[dict, int] | None:
    """Validate a parsed /v1/chat/completions body; return an (envelope, 400) or None if valid."""

    def err(message: str) -> tuple[dict, int]:
        return {"error": {"message": message, "type": "invalid_request_error"}}, 400

    if not isinstance(body, dict):
        return err("Request body must be a JSON object.")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return err("'messages' is required and must be a non-empty array.")
    if not all(isinstance(m, dict) for m in messages):
        return err("Each item in 'messages' must be an object.")
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        return err("'model' must be a string when provided.")
    return None


def _validate_messages_body(body: Any) -> tuple[dict, int] | None:
    """Validate a parsed /v1/messages body; return an (envelope, 400) or None if valid.

    Preserves Anthropic fidelity: message `content` may be a string OR a content
    array, so only the outer shape (non-empty array of objects) is enforced.
    """

    def err(message: str) -> tuple[dict, int]:
        return {"error": {"type": "invalid_request_error", "message": message}}, 400

    if not isinstance(body, dict):
        return err("Request body must be a JSON object.")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        return err("'messages' is required and must be a non-empty array.")
    if not all(isinstance(m, dict) for m in messages):
        return err("Each item in 'messages' must be an object.")
    model = body.get("model")
    if model is not None and not isinstance(model, str):
        return err("'model' must be a string when provided.")
    return None


# ---------------------------------------------------------------------------
# Response-shape projection (output-validation: no unintended field escapes)
#
# The WaddleAI-proprietary stats endpoints return dicts assembled elsewhere.
# Projecting each onto an explicit, reviewed key set at the handler boundary
# means a field later added to the source aggregate cannot silently leak out.
# ---------------------------------------------------------------------------


def _usage_stats_response(stats: dict[str, Any]) -> dict[str, Any]:
    """Project TokenManager.get_usage_stats() onto its reviewed public key set."""
    return {
        "total_waddleai_tokens": stats.get("total_waddleai_tokens", 0),
        "total_llm_input_tokens": stats.get("total_llm_input_tokens", 0),
        "total_llm_output_tokens": stats.get("total_llm_output_tokens", 0),
        "total_requests": stats.get("total_requests", 0),
        "llm_breakdown": stats.get("llm_breakdown", {}),
        "daily_usage": stats.get("daily_usage", {}),
        "average_daily": stats.get("average_daily", 0),
    }


def _memory_stats_response(stats: dict[str, Any]) -> dict[str, Any]:
    """Project WaddleAIMemoryManager.get_memory_stats() onto its reviewed public key set."""
    return {
        "total_memories": stats.get("total_memories", 0),
        "average_content_length": stats.get("average_content_length", 0),
        "daily_counts": stats.get("daily_counts", {}),
        "oldest_memory": stats.get("oldest_memory"),
        "newest_memory": stats.get("newest_memory"),
    }


def _quota_response(quota_ok: bool, quota_info: dict[str, Any]) -> dict[str, Any]:
    """Build the /api/quota response from an explicit key allowlist (no `**` splat)."""
    response: dict[str, Any] = {"quota_ok": quota_ok}
    for key in ("daily", "monthly", "error"):
        if key in quota_info:
            response[key] = quota_info[key]
    return response


# ---------------------------------------------------------------------------
# Credential verification (shared by the REST surface and the gRPC surface)
# ---------------------------------------------------------------------------


def authenticate_credential(credential: str) -> UserContext:
    """Verify a raw WaddleAI credential and return its authenticated context.

    ``grpc_identity_resolver`` ONLY. The gRPC servicer runs on its own
    ``futures.ThreadPoolExecutor`` thread (``grpc_server.py``), never the
    Hypercorn event loop, so a direct, synchronous
    ``RBACManager.authenticate_api_key`` call here is not an event-loop
    blocker -- the fix release-audit-2026-10-02 O7-a actually needs is on
    the HTTP-facing path, :func:`authenticate_credential_async`, below.

    Args:
        credential: A raw ``wa-``/``sk-`` API key, or ``Bearer <jwt>``.

    Returns:
        The :class:`UserContext` the credential belongs to.

    Raises:
        AuthenticationError: The credential is malformed, unknown, or expired.

    """
    if credential.startswith("sk-") or credential.startswith("wa-"):
        return proxy_server.rbac.authenticate_api_key(credential)
    if credential.startswith("Bearer "):
        # RS256 JWT, verified against the issuer's published JWKS by `kid`
        # (headless-auth H4) -- never against this process's own keystore.
        return verify_token_via_jwks(credential[7:], proxy_server.jwks_verifier)
    raise AuthenticationError("Invalid authorization format")


async def authenticate_credential_async(credential: str) -> UserContext:
    """Verify a raw WaddleAI credential on the HTTP (Hypercorn event-loop) path.

    The counterpart to :func:`authenticate_credential` used by every
    ASGI-facing caller (``_api_key_verifier``, ``get_current_user``'s
    fallback): for a ``wa-``/``sk-`` credential, both the PyDAL lookup and
    the bcrypt verify now run through :class:`ApiKeyAuthenticator`
    (``auth_cache.py``) -- cache-fronted and executor-offloaded, never
    inline on this coroutine (release-audit-2026-10-02 O7-a/O11). The
    ``Bearer`` JWT branch is unchanged: JWKS verification is already
    cached and was not flagged as blocking.

    Args:
        credential: A raw ``wa-``/``sk-`` API key, or ``Bearer <jwt>``.

    Returns:
        The :class:`UserContext` the credential belongs to.

    Raises:
        AuthenticationError: The credential is malformed, unknown, or expired.

    """
    if credential.startswith("sk-") or credential.startswith("wa-"):
        return await proxy_server.auth_cache.authenticate(credential)
    if credential.startswith("Bearer "):
        return verify_token_via_jwks(credential[7:], proxy_server.jwks_verifier)
    raise AuthenticationError("Invalid authorization format")


def grpc_identity_resolver(credential: str) -> CallerIdentity:
    """Resolve a gRPC per-caller credential to a verified :class:`CallerIdentity`.

    Wired into :class:`ServerComponents` so the memory/usage RPCs derive
    ``user_id``/``organization_id`` from a proven credential instead of from
    attacker-controlled request-body fields.
    """
    user_context = authenticate_credential(credential)
    # Identity carried across the gRPC boundary is UUID/id-only -- the raw
    # username is never propagated (release-audit-2026-09-23, G4 PII
    # tokenization boundary).
    return CallerIdentity(
        user_id=user_context.user_id,
        organization_id=user_context.organization_id,
        api_key_id=user_context.api_key_id,
    )


@dataclass(slots=True)
class ConcurrencyLimiter:
    """In-flight request gate for the data-plane proxy (release-audit-2026-09-23, ops O10).

    ``proxy.max_concurrent_requests`` was read into config but never enforced, so
    a burst could open unbounded upstream/DB work. This gate sheds load with a
    429 rather than queueing unboundedly. Under a single asyncio event loop the
    check-and-increment in :meth:`try_enter` never yields, so it is race-free
    without a lock; ``limit <= 0`` disables the gate (unlimited).

    IMPORTANT: ``limit`` is enforced PER HYPERCORN WORKER PROCESS, not
    cluster- or pod-wide -- each worker gets its own instance (release-audit
    -2026-10-02, ops O10-low). With N Hypercorn workers the real ceiling is
    ``limit * N``; see ``PROXY_MAX_CONCURRENT_PER_WORKER`` below and
    ``waddleai_proxy_inflight_requests``/``waddleai_proxy_concurrency_rejections_total``
    for observing the actual, multi-process behavior.
    """

    limit: int
    _active: int = 0

    def try_enter(self) -> bool:
        """Reserve a slot; return ``False`` (shed) when at capacity."""
        if self.limit > 0 and self._active >= self.limit:
            return False
        self._active += 1
        return True

    def leave(self) -> None:
        """Release a previously reserved slot."""
        if self._active > 0:
            self._active -= 1

    @property
    def active(self) -> int:
        """Number of in-flight requests currently holding a slot."""
        return self._active


def _overloaded_response(endpoint: str, start_time: float) -> tuple[Any, int, dict[str, str]]:
    """Shared 429 body + latency/rejection accounting + Retry-After for a shed request.

    ``PROXY_OVERLOAD_RETRY_AFTER_SECONDS`` (release-audit-2026-09-23, ops
    O10 follow-up) is this gate's own tunable rather than a reused window
    value -- ``ConcurrencyLimiter`` is an in-flight slot count, not a
    sliding-window rate limiter, so it has no natural "window" duration;
    the default (1s) just reflects how quickly an in-flight slot typically
    frees up under normal request latency.
    """
    proxy_server.metrics.record_concurrency_rejection(endpoint=endpoint)
    proxy_server.metrics.record_request(
        endpoint=endpoint, method="POST", status_code=429, duration=time.time() - start_time
    )
    retry_after = proxy_server.config["overload_retry_after_seconds"]
    return (
        jsonify(
            {
                "error": {
                    "message": "Too many concurrent requests; retry shortly",
                    "type": "overloaded_error",
                }
            }
        ),
        429,
        {"Retry-After": str(retry_after)},
    )


def _valkey_client_kwargs() -> dict[str, Any]:
    """Bounded connection-pool kwargs shared by every `redis.from_url(...)` call in this module.

    `redis.from_url` with no `max_connections` opens an effectively
    unbounded pool under load (release-audit-2026-10-02, ops O4). All four
    knobs are env-tunable with sane defaults rather than hardcoded in the
    hot path; `health_check_interval` keeps idle pooled connections from
    going stale against Valkey.
    """
    return {
        "max_connections": int(os.getenv("PROXY_VALKEY_MAX_CONNECTIONS", "50")),
        "socket_timeout": float(os.getenv("PROXY_VALKEY_SOCKET_TIMEOUT_SECONDS", "5")),
        "socket_connect_timeout": float(
            os.getenv("PROXY_VALKEY_SOCKET_CONNECT_TIMEOUT_SECONDS", "5")
        ),
        "health_check_interval": int(os.getenv("PROXY_VALKEY_HEALTH_CHECK_INTERVAL_SECONDS", "30")),
    }


class ProxyServer:
    """WaddleAI Proxy Server."""

    def __init__(self):
        """Declare component slots as unset; real instances are wired in `startup()`."""
        self.db = None
        self.rbac = None
        self.auth_cache = None  # ApiKeyAuthenticator (auth_cache.py), built in startup()
        self.security_scanner = None
        self.content_filter = None
        self.token_manager = None
        self.llm_manager = None
        self.request_router = None
        self.routing_engine = None  # RoutingEngine (§7), built in _build_pipeline()
        self.memory_manager = None
        self.health_monitor = None
        self.http_session = None
        self.metrics = proxy_metrics
        self.grpc_server = None
        self.pipeline = None  # Built once in startup
        self.quota_engine = None  # QuotaEngine (pooled quota), built in _build_pipeline()
        self.quota_limiter = None  # its QuotaLimiter (also driven by the expiry sweeper)
        self._quota_sweeper_task: asyncio.Task | None = None
        self._quota_sweeper_stop: asyncio.Event | None = None
        self.features = None  # Feature flag helper for pipeline
        self.response_cache = None  # ResponseCache facade (shared.cache), built in startup
        self.memory_valkey = None  # §6A proxy memory layers' shared Valkey client
        self.mcp_server = None  # §6A scratchpad MCP tool registry

        # penguin-aaa components
        self.oidc_provider = None
        self.oidc_rp = None
        self.jwks_verifier = None
        self.rbac_enforcer = None

        # Contract-test only (WADDLEAI_STUB_UPSTREAM=1) -- see _seed_contract_test_data()
        self.contract_test_bearer_token = None
        self.contract_test_api_key = None
        self.contract_test_member_token = None

        # Configuration
        self.config = {
            "management_server_url": os.getenv("MANAGEMENT_SERVER_URL", "http://localhost:8001"),
            "security_policy": os.getenv("SECURITY_POLICY", "balanced"),
            # PER-WORKER ceiling, not cluster-wide -- see ConcurrencyLimiter's
            # docstring (release-audit-2026-10-02, ops O10-low). The old
            # MAX_CONCURRENT_REQUESTS name is still honored as a fallback so
            # an existing deployment's env doesn't silently revert to the
            # default on upgrade.
            "max_concurrent_requests": int(
                os.getenv(
                    "PROXY_MAX_CONCURRENT_PER_WORKER", os.getenv("MAX_CONCURRENT_REQUESTS", "100")
                )
            ),
            # Retry-After (seconds) advertised on the 429 shed response
            # (release-audit-2026-09-23, ops O10 follow-up) -- see
            # _overloaded_response's docstring for why this has its own
            # tunable rather than reusing a rate-limiter window.
            "overload_retry_after_seconds": int(
                os.getenv("PROXY_OVERLOAD_RETRY_AFTER_SECONDS", "1")
            ),
        }

        # Enforce the configured in-flight ceiling on the data-plane dispatch
        # endpoints (release-audit-2026-09-23, ops O10) -- previously read but
        # never applied.
        self.request_limiter = ConcurrencyLimiter(self.config["max_concurrent_requests"])

    async def startup(self):
        """Initialize server components."""
        logger.info("Starting WaddleAI Proxy Server")

        # Initialize database (pgvector-enabled PostgreSQL primary).
        #
        # get_db() (shared.database.models) is the penguin-dal connection that
        # RBACManager, TokenManager, PromptSecurityScanner, ContentFilter, and
        # LLMConnectionManager are all actually written against (synchronous
        # `self.db(query).select()` / `self.db(condition).update(**kwargs)`
        # calls -- see the module docstring in shared/database/models.py.
        # NOTE: penguin_dal's Row has no `.update_record()` -- that's classic
        # PyDAL API; writes always go through `db(condition).update(...)`).
        # penguin-dal exposes DAL/Field directly, not a `get_dal` factory.
        # `migrate=True` only in contract-test mode, so the harness's empty
        # per-session sqlite file gets real tables; production keeps
        # migrate=False (Alembic/management remains schema authority).
        database_url = os.getenv(
            "DATABASE_URL", "postgresql://waddleai:password@localhost:5432/waddleai"
        )
        self.db = get_db(database_url, migrate=_TEST_MODE)

        # Initialize components
        self.rbac = RBACManager(self.db)

        # Initialize penguin-aaa OIDC provider, relying party, and RBAC enforcer
        #
        # headless-auth H4: the ASGI middleware's RP validates Bearer tokens
        # against the issuer's *published JWKS* (kid-selected, cached,
        # rotation-safe -- see shared.auth.jwks_verifier.JWKSVerifier), not
        # against this process's own keystore. `self.oidc_provider` is still
        # constructed unconditionally: WADDLEAI_STUB_UPSTREAM=1 uses it to
        # both mint (issue_token) and locally rotate contract-test tokens
        # (see _seed_contract_test_data()); a durable-keystore-backed
        # instance would additionally be needed if this process ever issues
        # tokens outside of tests (it does not today -- management does).
        self.oidc_provider = create_oidc_provider()
        if _TEST_MODE:
            # No live external JWKS endpoint reachable in the contract-test
            # subprocess harness (tests/contract/conftest.py boots the proxy
            # and management as independent processes on independent,
            # dynamically-chosen ports with no shared OIDC_ISSUER_URL) --
            # this process is both issuer and validator for its own seeded
            # tokens (_seed_contract_test_data()). Read this same process's
            # OIDCProvider.jwks() directly through _InProcessJWKSClient
            # rather than looping an HTTP fetch back to itself: hypercorn
            # runs a single worker here, so a blocking self-directed fetch
            # on the only event-loop thread would stall waiting on the very
            # connection it needs that thread free to accept.
            issuer = os.getenv("OIDC_ISSUER_URL", "https://waddleai.localhost.local")
            self.jwks_verifier = JWKSVerifier(
                JWKSVerifierConfig(
                    issuer=issuer,
                    audience=os.getenv("OIDC_CLIENT_ID", "waddleai-api"),
                    jwks_url=issuer.rstrip("/") + "/.well-known/jwks.json",
                ),
                jwks_client=_InProcessJWKSClient(self.oidc_provider),
            )
        else:
            self.jwks_verifier = create_jwks_verifier()
        self.oidc_rp = create_jwks_oidc_rp(self.jwks_verifier)
        self.rbac_enforcer = build_rbac_enforcer()
        logger.info("penguin-aaa OIDC provider and JWKS-backed RP initialized")

        # Feature flags (moved ahead of memory-manager construction below --
        # the §6A embedding/retrieval caches need self.features to resolve
        # their startup-time enable gate). FeatureFlagsHelper caches last-known
        # values, resolves off the event loop, and fails CLOSED for security
        # flags on a PostHog outage (release-audit-2026-09-23, ops O3/O7).
        self.features = FeatureFlagsHelper()

        self.security_scanner = create_security_scanner(self.db, self.config["security_policy"])
        # ollama_base_url resolves via the canonical Ollama-endpoint chain
        # (config-hygiene ops-audit 2026-10-09; see
        # shared/utils/ollama_endpoint.py's module docstring) --
        # WADDLEAI_OLLAMA_URL (canonical) > legacy OLLAMA_API_URL/OLLAMA_URL/
        # OLLAMA_HOST/OLLAMA_BASE_URL (this proxy's own prior, undocumented
        # spelling, kept working) > localhost default.
        self.content_filter = ContentFilter(
            db=self.db,
            ollama_base_url=resolve_ollama_url(),
            auditor_model=os.getenv("SECURITY_AUDITOR_MODEL", "shieldgemma:2b"),
            license_client=_get_license_client(),
            features=self.features,
            # "open" (default) preserves the historical availability
            # trade-off (a dead auditor never blocks by itself); "closed"
            # blocks instead when the auditor is degraded. See
            # shared/security/content_filter.py's ContentFilter docstring
            # and docs/operations/MONITORING.md.
            auditor_fail_mode=os.getenv("SECURITY_AUDITOR_FAIL_MODE", "open"),
        )
        self.token_manager = create_token_manager(self.db)
        self.llm_manager = create_llm_connection_manager(self.db)
        self.request_router = create_request_router(self.llm_manager, self.db)
        from shared.utils.memory_integration import ReadReplicaPool

        replica_pool = ReadReplicaPool.from_env("DATABASE_REPLICA_URL")

        # Shared Valkey client for the §6A proxy memory layers (scratchpad,
        # summarizer, embedding/retrieval caches, dedup store) -- constructed
        # once here rather than per-pipeline-build so memory_manager and the
        # pipeline stages (built later, see _build_pipeline) share one
        # connection. redis.from_url is lazy (no I/O at construction), so
        # this is safe even when Valkey isn't actually reachable in this
        # environment (e.g. contract-test mode) -- the flag defaults OFF,
        # so nothing calls into it unless waddleai.proxy_memory is enabled.
        try:
            import redis.asyncio as redis

            self.memory_valkey = redis.from_url(
                os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                decode_responses=True,
                **_valkey_client_kwargs(),
            )
        except Exception as e:
            logger.warning("Memory-layer Valkey client init failed: %s", e)
            self.memory_valkey = None

        # API-key auth-lookup cache (release-audit-2026-10-02 O7-a/O11).
        # Reuses `self.memory_valkey` -- the proxy's one shared Valkey
        # connection -- rather than opening a second `redis.from_url()`
        # pool; `ApiKeyAuthCache` falls back to an in-process cache when
        # this is None (Valkey never configured/reachable), and `authenticate()`
        # always falls through to the DB either way, so auth keeps working
        # with no Valkey at all, just without cross-process cache sharing.
        from .auth_cache import ApiKeyAuthCache, ApiKeyAuthenticator

        self.auth_cache = ApiKeyAuthenticator(
            rbac=self.rbac,
            cache=ApiKeyAuthCache(valkey=self.memory_valkey),
            metrics=self.metrics,
            features=self.features,
        )

        # §6A.3 embedding/retrieval caches (fail-safe: enabled only when the
        # whole-feature flag is on at startup). Per-key `embedding_cache`/
        # `schema_dedup` config narrows further at the pipeline-stage layer
        # (DedupStage, and the memory-manager paths this backs); this
        # startup-time gate is coarser -- WaddleAIMemoryManager is a single
        # shared instance with no per-request org context threaded through
        # it today, so a per-org check isn't wired at this layer yet.
        from shared.memory.config import PROXY_MEMORY_FLAG

        proxy_memory_flag_on = self.features.is_feature_enabled(
            PROXY_MEMORY_FLAG, distinct_id="server"
        )

        from shared.utils.embedding_manager import create_embedding_manager

        # ollama_host resolves via the Ollama-embedding bulkhead (ops-audit
        # O10/O5): OLLAMA_EMBEDDING_URL if set, else OLLAMA_HOST, else
        # localhost -- see create_embedding_manager's docstring.
        embedding_manager = create_embedding_manager()

        embed_cache = None
        retrieval_cache = None
        if self.memory_valkey is not None:
            from shared.memory.embedding_cache import CachedEmbedder
            from shared.memory.retrieval_cache import RetrievalResultCache

            embed_cache = CachedEmbedder(
                self.memory_valkey, self.db, embedding_manager, enabled=proxy_memory_flag_on
            )
            retrieval_cache = RetrievalResultCache(self.memory_valkey, enabled=proxy_memory_flag_on)

        self.memory_manager = create_memory_manager(
            backend="pgvector",
            write_db=self.db,
            replica_pool=replica_pool,
            embedding_manager=embedding_manager,
            embed_cache=embed_cache,
            retrieval_cache=retrieval_cache,
        )

        # Initialize HTTP session for external requests
        self.http_session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=300), connector=aiohttp.TCPConnector(limit=100)
        )

        # Initialize health monitoring
        self.health_monitor = WaddleAIHealthMonitor("proxy")
        self.health_monitor.add_database_check("database", self.db)

        # Add redis check (skip in test mode if REDIS_URL not configured)
        redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        if redis_url:  # Skip if empty (typical in test mode)
            self.health_monitor.add_redis_check("redis", redis_url)

        self.health_monitor.add_system_resources_check()
        self.health_monitor.add_llm_providers_check("llm_providers", self.llm_manager)

        # Add management server check (skip in test mode - no mgmt server running)
        if not _TEST_MODE:
            mgmt_url = f"{self.config['management_server_url']}/healthz"
            self.health_monitor.add_http_service_check("management_server", mgmt_url)

        # Initialize memory manager.
        #
        # No test-mode gate needed here: PgvectorMemoryStore.initialize() is a
        # no-op, and every data method (store_memory/search_memories/
        # get_conversation_history/clear_memories/get_memory_stats) already
        # wraps its Postgres-specific SQL in try/except and degrades to
        # False/[]/{} on failure. Against sqlite (no memory_embeddings table,
        # no pgvector) it fails closed deterministically without an
        # additional test-only backend swap.
        await self.memory_manager.initialize()

        # Wire memory manager into mem0-compatible API
        set_memory_manager(self.memory_manager)

        # In test mode (SQLite, no Postgres/pgvector), wrap memory_store so
        # contract-test endpoints degrade deterministically while production
        # PgvectorMemoryStore remains fail-loud (gh-334).
        if _TEST_MODE and self.memory_manager.memory_store is not None:
            inner_store = self.memory_manager.memory_store

            class _TestModeMemoryStore:
                """Test-mode SQLite wrapper preserving write_db while returning empty results."""

                def __init__(self, wrapped):
                    self._wrapped = wrapped
                    self.write_db = wrapped.write_db

                async def initialize(self) -> None:
                    return None

                async def store_memory(self, *_args, **_kwargs) -> bool:
                    return False

                async def search_memories(self, *_args, **_kwargs) -> list:
                    return []

                async def get_conversation_history(self, *_args, **_kwargs) -> list:
                    return []

                async def get_recent_memories(self, *_args, **_kwargs) -> list:
                    return []

                async def clear_memories(self, *_args, **_kwargs) -> bool:
                    return False

                async def delete_memory(self, *_args, **_kwargs) -> bool:
                    return False

                async def cleanup_old_memories(self, *_args, **_kwargs) -> int:
                    return 0

                async def get_memory_stats(self, *_args, **_kwargs) -> dict:
                    return {"total_memories": 0, "backend": "sqlite-test"}

            self.memory_manager.memory_store = _TestModeMemoryStore(inner_store)

        # In test mode, add stub connector to llm_manager so pipeline dispatch works
        if _TEST_MODE:
            from shared.utils.llm_connectors import LLMConnector, StreamChunk

            class StubConnector(LLMConnector):
                """Stub connector for test mode that returns deterministic responses."""

                async def chat_completion(self, messages, model=None, **kwargs):
                    # Return appropriate finish_reason based on model
                    finish_reason = "end_turn" if "claude" in str(model or "").lower() else "stop"
                    return (
                        _STUB_COMPLETION_TEXT,
                        {
                            "provider": "stub",
                            "input_tokens": 12,
                            "output_tokens": 11,
                            "finish_reason": finish_reason,
                        },
                    )

                async def stream_chat_completion(self, messages, model=None, **kwargs):
                    # Return appropriate finish_reason based on model
                    finish_reason = "end_turn" if "claude" in str(model or "").lower() else "stop"
                    # Simple streaming implementation
                    yield StreamChunk(delta=_STUB_COMPLETION_TEXT, done=False)
                    yield StreamChunk(
                        delta="",
                        usage={
                            "provider": "stub",
                            "input_tokens": 12,
                            "output_tokens": 11,
                            "finish_reason": finish_reason,
                        },
                        done=True,
                    )

                async def count_tokens(self, messages, model=None, **kwargs):
                    return 12  # Stub token count

                async def health_check(self):
                    return {"status": "healthy"}

                async def list_models(self):
                    # Return empty list so stub doesn't pollute the models endpoint
                    # The stub connector is only used for request dispatch in tests, not
                    # for model listing
                    return []

            stub = StubConnector(name="stub", config={})
            self.llm_manager.connectors["stub"] = stub
            logger.info("Stub LLM connector registered for test mode")

        # Build the ProxyPipeline once (reused for all requests).
        # Stages execute in order: auth → token_budget → security_in →
        # scratchpad → summarize → knowledge → dedup → cache → routing →
        # dispatch → security_out → meter
        self.pipeline = self._build_pipeline()
        logger.info("ProxyPipeline built with %d stages", len(self.pipeline.stages))
        # §6A.1 scratchpad MCP tools (scratchpad_put/get/list) -- registered
        # whenever the store was constructed (_build_pipeline always builds
        # one; it's simply unreachable when the flag is off, per
        # resolve_proxy_memory_config's fail-safe-OFF default).
        from shared.utils.mcp_interface import MCPServer

        self.mcp_server = MCPServer(
            scratchpad_store=self.scratchpad_store,
            proxy_memory_config_resolver=self.proxy_memory_config_resolver,
        )

        if _TEST_MODE:
            # Skip gRPC (external sidecar port bind, irrelevant to the HTTP
            # contract surface being snapshotted).
            logger.info("Skipping gRPC server startup (WADDLEAI_STUB_UPSTREAM=1)")
            self._seed_contract_test_data()
        else:
            # Start gRPC server in a daemon thread (routing/security/memory RPCs)
            grpc_port = int(os.getenv("GRPC_PORT", "50051"))
            grpc_auth_token = os.getenv("PROXY_GRPC_AUTH_TOKEN")
            components = ServerComponents(
                # RoutingEngine-backed (§7.6) -- the retired RoutingAgent
                # wiring here was always None in practice (LLMRequestRouter
                # never set a routing_agent attribute), so EvaluateRoute
                # unconditionally returned UNAVAILABLE; this repoints it at
                # the real engine instead of leaving it permanently broken.
                routing_agent=(
                    RoutingEngineRouteEvaluator(self.routing_engine, self.db)
                    if self.routing_engine is not None
                    else None
                ),
                # Real components, not getattr(..., None) probes for attributes
                # that nothing ever assigns -- those made EvaluateSecurity and
                # ReportUsage return UNAVAILABLE on every call, permanently.
                security_agent=self._build_security_agent(embedding_manager),
                usage_tracker=UsageTracker(self.db, license_client=_get_license_client()),
                memory_manager=self.memory_manager,
                identity_resolver=grpc_identity_resolver,
            )
            self.grpc_server = run_grpc_in_thread(
                port=grpc_port,
                components=components,
                grpc_auth_token=grpc_auth_token,
            )
            logger.info("gRPC server started", port=grpc_port)

        # Started last so a failed startup above cannot orphan the sweeper task.
        if self.quota_limiter is not None:
            self._quota_sweeper_stop = asyncio.Event()
            self._quota_sweeper_task = asyncio.create_task(
                run_quota_sweeper(
                    self.quota_limiter,
                    interval_s=sweeper_interval_s(),
                    stop=self._quota_sweeper_stop,
                )
            )

        logger.info("Proxy server initialized successfully")

    def _build_security_agent(self, embedding_manager: Any) -> SecurityAgent | None:
        """Construct the gRPC ``EvaluateSecurity`` backend, or None if it cannot start.

        Failure is logged at ERROR rather than swallowed: the RPC degrading to
        UNAVAILABLE must be a visible, explained event, never the silent
        default it used to be.
        """
        try:
            return SecurityAgent(self.db, embedding_manager)
        except Exception as exc:
            logger.error(
                "SecurityAgent unavailable -- gRPC EvaluateSecurity will return UNAVAILABLE",
                error=str(exc),
            )
            return None

    def _seed_contract_test_data(self) -> None:
        """Seed one deterministic org/user/api_key and mint a real Bearer JWT.

        WADDLEAI_STUB_UPSTREAM=1 only. Exercises the real schema/auth code
        paths (RBACManager.authenticate_api_key does a genuine bcrypt verify
        against this seeded api_keys row; issue_token/verify_token do genuine
        RS256 sign/verify) instead of faking a UserContext in-process.
        """
        from datetime import datetime

        from passlib.hash import bcrypt

        org_id = self.db.organizations.insert(
            name="contract-test-org",
            description="Seeded for tests/contract/test_proxy_contract.py",
            token_quota_monthly=1000000,
            token_quota_daily=100000,
            enabled=True,
            created_at=datetime.utcnow(),
        )
        user_id = self.db.users.insert(
            username="contract-test-user",
            email="contract-test@example.com",
            password_hash=bcrypt.hash("unused-not-a-real-login"),
            role="admin",
            organization_id=org_id,
            token_quota_monthly=1000000,
            token_quota_daily=100000,
            enabled=True,
            created_at=datetime.utcnow(),
        )
        api_key_id = self.db.api_keys.insert(
            # Must equal _TEST_API_KEY_VALUE's middle segment (dash-free) so
            # fix/mgmt-auth-scale's split("-")[1] O(1) key_id lookup resolves it.
            key_id="contracttestkey",
            key_hash=bcrypt.hash(_TEST_API_KEY_VALUE),
            user_id=user_id,
            organization_id=org_id,
            name="Contract Test Key",
            enabled=True,
            api_access_level="proxy_api",
            created_at=datetime.utcnow(),
        )
        self.db.commit()

        user_context = UserContext(
            user_id=user_id,
            username="contract-test-user",
            role=Role.ADMIN,
            organization_id=org_id,
            managed_orgs=[],
            permissions=ROLE_PERMISSIONS[Role.ADMIN],
            api_key_id=api_key_id,
        )
        self.contract_test_bearer_token = issue_token(user_context, self.oidc_provider)
        self.contract_test_api_key = _TEST_API_KEY_VALUE

        # Second same-org user with role 'user' (NOT a moderator) — lets
        # contract tests prove org-moderation denials and personal isolation.
        member_id = self.db.users.insert(
            username="contract-test-member",
            email="contract-test-member@example.com",
            password_hash=bcrypt.hash("unused-not-a-real-login"),
            role="user",
            organization_id=org_id,
            token_quota_monthly=1000000,
            token_quota_daily=100000,
            enabled=True,
            created_at=datetime.utcnow(),
        )
        self.db.commit()
        member_context = UserContext(
            user_id=member_id,
            username="contract-test-member",
            role=Role.USER,
            organization_id=org_id,
            managed_orgs=[],
            permissions=ROLE_PERMISSIONS[Role.USER],
            api_key_id=None,
        )
        self.contract_test_member_token = issue_token(member_context, self.oidc_provider)
        logger.info(
            "Seeded contract-test org/user/api_key",
            org_id=org_id,
            user_id=user_id,
            api_key_id=api_key_id,
        )

    def _build_pipeline(self) -> ProxyPipeline:
        """Build the ProxyPipeline with all stages in standard order.

        Stages execute in order:
          1. AuthStage: validate user/tenant
          2. TokenBudgetStage: check token quotas (skipped in test mode)
          3. SecurityInStage: scan for prompt injection + content filter input
          4. ScratchpadStage / SummarizationStage / KnowledgeInjectStage /
             DedupStage: §6A/§9 context assembly (post-security-filter content)
          5. CacheStage: exact/semantic response cache lookup
          6. RoutingStage: model/provider routing decision
          7. DispatchStage: route to provider + call connector
          8. SecurityOutStage: content filter output
          9. MeterStage: record usage + reconcile reservations (skipped in test mode)

        Returns:
            Initialized ProxyPipeline instance.

        """
        from shared.utils.metering import (
            AggregatedMetrics,
            MeteringBuffer,
            MeteringEvent,
            PenguinDALUsageWriter,
        )
        from shared.utils.token_limiter import GateDecision, KeyLimits, TokenLimiter

        # Get connectors dict from llm_manager
        connectors_dict = {}
        if hasattr(self.llm_manager, "connectors"):
            connectors_dict = self.llm_manager.connectors

        # Build stage list - TokenBudgetStage and MeterStage may be skipped in test mode
        # where Redis/Valkey is unavailable
        stages: list[Stage] = [
            AuthStage(name="auth", flag=None),
        ]

        # Shared Valkey client for TokenBudgetStage and CacheStage. redis.asyncio
        # clients are lazy (from_url never blocks/connects), so it's always safe
        # to construct one -- CacheStage is flag-gated OFF by default (spec §14.5)
        # and never issues a command unless waddleai.response_cache is enabled.
        import redis.asyncio as redis

        valkey_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")
        try:
            valkey = redis.from_url(valkey_url, decode_responses=True, **_valkey_client_kwargs())
        except Exception as e:
            logger.warning("Valkey client initialization failed: %s", e)
            valkey = None

        # Token budget stage - requires Redis/Valkey client
        # In test mode (_TEST_MODE), use a mock limiter regardless of
        # whether a real Valkey client is available -- token-budget
        # accounting isn't what test mode is proving.
        #
        # Note: this deliberately does NOT null out the shared `valkey`
        # variable when test mode is on. CacheStage/RoutingEngine (below)
        # read the same `valkey` and need the real client constructed above
        # when a caller has pointed REDIS_URL at a live backend and turned
        # on waddleai.response_cache/waddleai.smart_routing specifically to
        # test them (see tests/e2e/test_response_cache_e2e.py) -- previously
        # this branch reset `valkey = None` unconditionally whenever
        # _TEST_MODE was true, which made the response-cache flag silently
        # non-functional (every request 500'd on `self.valkey.get(...)`
        # against a None client) under WADDLEAI_STUB_UPSTREAM=1 even with a
        # live redis, exactly backwards from what test mode is for. Contract
        # tests (tests/contract/conftest.py) are unaffected: they never set
        # REDIS_URL, so `valkey` construction above already failed and is
        # None regardless of this branch.
        if _TEST_MODE or valkey is None:
            # Mock token limiter for test mode / Valkey unavailable. Subclasses
            # TokenLimiter (rather than duck-typing) so it satisfies
            # TokenBudgetStage/MeterStage's nominal `TokenLimiter` parameter;
            # reserve/reconcile are overridden and never touch Valkey.
            class MockTokenLimiter(TokenLimiter):
                """Always-allow TokenLimiter stand-in; never calls Valkey."""

                def __init__(self) -> None:
                    """Skip TokenLimiter's Valkey/features wiring -- unused here."""
                    super().__init__(valkey=None, features=None)

                async def reserve(
                    self,
                    vkey_id: int,
                    estimated_tokens: int,
                    estimated_usd: float,
                    limits: KeyLimits,
                    *,
                    now: datetime | None = None,
                ) -> GateDecision:
                    """Always allow; test-mode/no-Valkey path enforces no budget."""
                    return GateDecision(allowed=True, reason=None, reservation_id=f"mock-{vkey_id}")

                async def reconcile(
                    self, reservation_id: str, actual_tokens: int, actual_usd: float
                ) -> None:
                    """No-op; nothing was reserved to reconcile."""

            token_limiter: TokenLimiter = MockTokenLimiter()
        else:
            # `valkey` was already constructed above (shared by TokenBudgetStage
            # and CacheStage); TokenLimiter never issues a call on a client that
            # failed to construct in the first place (that path takes the
            # MockTokenLimiter branch above via `valkey is None`).
            token_limiter = TokenLimiter(valkey=valkey, features=self.features)

        stages.append(
            TokenBudgetStage(
                name="token_budget",
                token_limiter=token_limiter,
                features=self.features,
                flag=None,
            )
        )

        # Response cache (spec §6) -- flag-gated on waddleai.response_cache,
        # default OFF. Built even when Valkey is unreachable/test-mode; the
        # stage never issues a call unless the flag is on (see CacheStage).
        embedder = None
        try:
            from shared.utils.embedding_manager import create_embedding_manager

            # Same Ollama-embedding bulkhead resolution as above (ops-audit O10/O5).
            embedder = create_embedding_manager()
        except Exception as e:  # pragma: no cover - optional dependency path
            logger.warning("Embedding manager unavailable; semantic cache layer disabled: %s", e)
        self.response_cache = create_response_cache(
            db=self.db, valkey=valkey, embedder=embedder, features=self.features
        )

        # RoutingEngine (§7): built once here, alongside the token limiter's
        # valkey client, so it shares the same cache/sticky-escalation store.
        # classifier_client wires the real stage-2 guard model (gemma4:e4b,
        # §2.3) through the same LLMConnectionManager used for provider
        # dispatch -- heuristics + explicit signals still resolve first
        # (cascade is cheapest-first); a classifier call failure degrades to
        # the safe "general" fallback rather than breaking the request.
        classifier_client = LLMConnectorClassifierClient(self.llm_manager)
        self.routing_engine = RoutingEngine(
            self.db, valkey=valkey, classifier_client=classifier_client
        )

        # Security-in stage
        stages.append(
            SecurityInStage(
                name="security_in",
                scanner=self.security_scanner,
                content_filter=self.content_filter,
                flag=None,
            )
        )

        # §6A proxy memory layers -- inserted after SecurityInStage, before
        # CacheStage/DispatchStage: context assembly runs on post-security-filter
        # content (poisoning defense §3.6). Order: scratchpad -> summarize ->
        # knowledge (§9.5/§9.6) -> dedup -> cache. Memory/knowledge assembly runs
        # before CacheStage (settled per memory_stages.py's module docstring) so
        # cache keys hash the fully-assembled dispatch context rather than the
        # raw request -- KnowledgeInjectStage mutates ctx.messages exactly like
        # the memory stages do, so the same argument places it before cache too.
        #
        # KnowledgeInjectStage specifically lands between summarize and dedup,
        # not merely "somewhere before cache":
        #   - after scratchpad: its query is `_last_user_message_content`, so it
        #     must run after any `waddleai://scratchpad/...` marker in the last
        #     user turn has already been resolved to real text -- otherwise the
        #     retrieval query is the literal marker string, not the user's intent.
        #   - after summarize: retrieved context is ephemeral, per-request,
        #     "unverified" reference material (§9.6), not conversation history --
        #     it must never be folded into the persisted session summary
        #     ConversationSummarizer writes, and running before summarize risks
        #     exactly that (or the injected block being discarded immediately by
        #     summarization before ever reaching the model).
        #   - before dedup: so DedupStage's intra-request elision and §6.3
        #     stable-block observation also apply to the injected block, letting
        #     recurring retrieved chunks (e.g. the same doc pulled repeatedly in
        #     a session) get deduped/observed like any other large content.
        from shared.memory.config import PROXY_MEMORY_FLAG, build_config_resolver
        from shared.memory.dedup_store import DedupStore
        from shared.memory.scratchpad import ScratchpadStore
        from shared.memory.summarizer import ConversationSummarizer
        from shared.memory.token_len_cache import TokenLenCache

        config_resolver = build_config_resolver(self.db, self.features)
        token_len_cache = TokenLenCache(self.memory_valkey)
        self.scratchpad_store = ScratchpadStore(
            self.memory_valkey, self.db, self.security_scanner, self.content_filter
        )
        summarizer = ConversationSummarizer(
            self.db, self.llm_manager, token_len_cache, self.security_scanner, self.content_filter
        )
        dedup_store = DedupStore(self.memory_valkey)
        self.proxy_memory_config_resolver = config_resolver

        # KnowledgeRetriever (§9.5): no concrete KnowledgeSourceBackend
        # implementations (code/docs/uploaded/memory) exist in this repo yet --
        # only the CodeSearchBackend protocol and the mcp-v2-facing pull-path
        # functions in shared.knowledge.retriever. `sources={}` wires the stage
        # in as a real, flag-gated pipeline member (ready to activate the moment
        # a backend lands) while remaining a documented no-op today: __call__
        # still resolves per-key/per-source flags, but retrieve() has nothing
        # to query and returns no blocks.
        from shared.knowledge.retriever import KnowledgeRetriever

        self.knowledge_retriever = KnowledgeRetriever(
            sources={}, scanner=self.security_scanner, content_filter=self.content_filter
        )

        # RoutingStage (§7) is stage 5 per its own docstring, landing after any
        # CacheStage slot and before DispatchStage: security_in -> scratchpad ->
        # summarize -> knowledge -> dedup -> cache -> routing -> dispatch. A
        # cache hit still short-circuits DispatchStage before any routing-engine
        # work runs, and routing sees the fully-assembled dispatch context (post
        # memory-layer substitutions and knowledge injection) rather than the
        # raw request.
        stages.extend(
            [
                ScratchpadStage(
                    name="scratchpad",
                    store=self.scratchpad_store,
                    config_resolver=config_resolver,
                    scanner=self.security_scanner,
                    content_filter=self.content_filter,
                    flag=PROXY_MEMORY_FLAG,
                ),
                SummarizationStage(
                    name="summarize",
                    summarizer=summarizer,
                    config_resolver=config_resolver,
                    scanner=self.security_scanner,
                    content_filter=self.content_filter,
                    flag=PROXY_MEMORY_FLAG,
                ),
                KnowledgeInjectStage(
                    name="knowledge",
                    retriever=self.knowledge_retriever,
                    features=self.features,
                    flag=KNOWLEDGE_INJECT_FLAG,
                ),
                DedupStage(
                    name="dedup",
                    dedup_store=dedup_store,
                    token_len_cache=token_len_cache,
                    config_resolver=config_resolver,
                    flag=PROXY_MEMORY_FLAG,
                ),
                CacheStage(
                    name="cache",
                    response_cache=self.response_cache,
                ),
                RoutingStage(
                    name="routing",
                    engine=self.routing_engine,
                    db=self.db,
                    flag="waddleai.smart_routing",
                ),
            ]
        )

        # Elastic pooled quota: engine is None without Valkey / on build failure (stage no-op).
        self.quota_engine, self.quota_limiter = build_quota_engine(
            valkey, db=self.db, token_manager=self.token_manager
        )

        stages.extend(
            [
                # Reserve pooled-quota credits before dispatch (provider unknown here; reconcile
                # in _finalize is authoritative).
                QuotaStage(
                    name="quota",
                    engine=self.quota_engine,
                    features=self.features,
                    flag=None,
                ),
                DispatchStage(
                    name="dispatch",
                    router=self.request_router,
                    connectors=connectors_dict,
                    flag=None,
                    local_rate_guard=self.token_manager.local_rate_present,
                ),
                SecurityOutStage(
                    name="security_out",
                    content_filter=self.content_filter,
                    flag=None,
                ),
            ]
        )

        # Metering stage - requires Redis/Valkey and database
        if _TEST_MODE:
            # In test mode, use a mock metering buffer. Subclasses MeteringBuffer
            # (rather than duck-typing) so it satisfies MeterStage's nominal
            # `MeteringBuffer` parameter; record() is overridden to no-op and
            # the buffer/flush machinery is never started (start() unused).
            class _NoOpUsageWriter:
                """No-op UsageWriter; MockMeteringBuffer.record() never buffers."""

                def write_aggregated_row(self, agg: AggregatedMetrics) -> None:
                    """Discard; never reached since record() below is a no-op."""

            class MockMeteringBuffer(MeteringBuffer):
                """Always-discard MeteringBuffer stand-in; never writes to the DB."""

                def __init__(self) -> None:
                    """Wire a no-op writer; record() is overridden so it's unused."""
                    super().__init__(writer=_NoOpUsageWriter())

                def record(self, event: MeteringEvent) -> None:
                    """No-op; test mode does not persist usage."""

            metering_buffer: MeteringBuffer = MockMeteringBuffer()
        else:
            usage_writer = PenguinDALUsageWriter(db=self.db)
            metering_buffer = MeteringBuffer(writer=usage_writer, interval=1.0)

        # gh-216: MeterStage gates on ctx.user.vkey_id, which UserContext never
        # carries -- it was a permanently silent no-op. Per the #216 decision it
        # is now explicitly gated OFF behind waddleai.metering (default OFF,
        # non-security -> fails to OFF on a flag-store outage, resolved through
        # feature_flag_cache like every other flag) so the disable is visible
        # ("skipped:meter" in stage_log) and reversible. TokenBudgetStage
        # (flag=None above) shares the same vkey_id dead-gate root cause; its
        # fix is deferred under the same issue.
        stages.append(
            MeterStage(
                name="meter",
                metering_buffer=metering_buffer,
                token_limiter=token_limiter,
                flag=METERING_FLAG,
            )
        )

        return ProxyPipeline(stages=stages, features=self.features)

    async def shutdown(self):
        """Cleanup server components."""
        await stop_quota_sweeper(self._quota_sweeper_task, self._quota_sweeper_stop)
        if self.grpc_server:
            # O5-a: was hardcoded `grace=5`, racing a pod's
            # terminationGracePeriodSeconds on any environment that sets it
            # tighter/looser than 5s. Values-driven via
            # PROXY_GRPC_SHUTDOWN_GRACE_SECONDS (see
            # k8s/helm/waddleai/values.yaml proxy.grpcShutdownGraceSeconds).
            grpc_shutdown_grace = float(os.environ.get("PROXY_GRPC_SHUTDOWN_GRACE_SECONDS", "5"))
            self.grpc_server.stop(grace=grpc_shutdown_grace)
            logger.info("gRPC server stopped", grace=grpc_shutdown_grace)

        if self.http_session:
            await self.http_session.close()

        if self.llm_manager:
            await self.llm_manager.close_all()

        from .auth_cache import get_auth_executor

        get_auth_executor().shutdown(wait=False, cancel_futures=True)

        logger.info("Proxy server shutdown complete")


# Global server instance
proxy_server = ProxyServer()


# API key verifier for penguin-aaa OIDCAuthMiddleware (defined at module level)
async def _api_key_verifier(credential: str) -> dict:
    """Verify an API key and return a claims dict for the OIDC middleware.

    Returns a plain dict (AuditMiddleware reads scope["state"]["claims"].get("sub"))
    carrying the full user context. Raises AuthenticationError on an invalid key,
    which the middleware catches and turns into a 401.

    This callback is invoked by ``OIDCAuthMiddleware`` on *every* authenticated
    HTTP request, directly on the Hypercorn event loop -- it is the actual hot
    path release-audit-2026-10-02 O7-a/O11 targets. The PyDAL lookup and bcrypt
    verify now run through :class:`~proxy.apps.proxy_server.auth_cache.ApiKeyAuthenticator`,
    cache-fronted by ``key_id`` and executor-offloaded, never inline here.
    """
    uc = await proxy_server.auth_cache.authenticate(credential)
    return user_context_to_claims_dict(uc)


# ---------------------------------------------------------------------------
# CORS policy
# ---------------------------------------------------------------------------

#: Comma-separated allowlist, same env-var name/shape the management service
#: uses (``services/management/app/config.py``). Unlike that service the proxy
#: does NOT default to ``*``: the proxy is the credential-bearing surface, so
#: an unset value means "no cross-origin access" rather than "any origin".
CORS_ORIGINS_ENV_VAR = "CORS_ORIGINS"

#: Comma-separated override for the request-header allowlist below, for
#: deployments whose browser clients send headers the proxy itself does not
#: read (a gateway-injected trace header, say).
CORS_ALLOW_HEADERS_ENV_VAR = "CORS_ALLOW_HEADERS"

#: Explicit request-header allowlist, never ``*``. The Fetch spec ignores a
#: wildcard ``Access-Control-Allow-Headers`` on a credentialed request, so a
#: wildcard silently breaks the clients it appears to be permissive toward.
#: Contents: every header this service or its auth middleware reads, plus
#: the conventional correlation header ingress injects.
_DEFAULT_CORS_ALLOW_HEADERS: tuple[str, ...] = (
    "Authorization",
    "Content-Type",
    "X-API-Key",
    "X-Preferred-Model",
    "X-Request-ID",
    "X-Session-ID",
    "X-WaddleAI-Escalate",
    "X-WaddleAI-Session",
    "X-WaddleAI-Tool-Type",
)

_DEFAULT_CORS_METHODS: tuple[str, ...] = ("GET", "POST", "PUT", "DELETE", "OPTIONS")


@dataclass(slots=True, frozen=True)
class CORSPolicy:
    """Resolved cross-origin policy for the proxy's HTTP surface.

    Encodes the one invariant the old handler broke: a literal ``*`` origin and
    ``Access-Control-Allow-Credentials: true`` are mutually exclusive, so an
    allowlisted origin is echoed back verbatim and only then may credentials
    be advertised.
    """

    origins: tuple[str, ...] = ()
    methods: tuple[str, ...] = _DEFAULT_CORS_METHODS
    headers: tuple[str, ...] = _DEFAULT_CORS_ALLOW_HEADERS
    max_age: int = 600

    @property
    def wildcard(self) -> bool:
        """Report whether the deployment explicitly opted into anonymous ``*``."""
        return "*" in self.origins

    def allows(self, origin: str) -> bool:
        """Report whether *origin* may receive cross-origin responses."""
        return bool(origin) and (self.wildcard or origin in self.origins)


def load_cors_policy(environ: dict[str, str] | None = None) -> CORSPolicy:
    """Build the :class:`CORSPolicy` from the process environment.

    Reads ``CORS_ORIGINS`` as a comma-separated list; an unset or empty value
    yields an empty allowlist, which emits no CORS headers at all.
    ``CORS_ALLOW_HEADERS`` optionally replaces the request-header allowlist.
    """
    env = environ if environ is not None else dict(os.environ)
    origins = _split_csv(env.get(CORS_ORIGINS_ENV_VAR, ""))
    headers = _split_csv(env.get(CORS_ALLOW_HEADERS_ENV_VAR, "")) or _DEFAULT_CORS_ALLOW_HEADERS
    return CORSPolicy(origins=origins, headers=headers)


def _split_csv(raw: str) -> tuple[str, ...]:
    """Split a comma-separated env value into a tuple, dropping blank entries."""
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def cors_headers(origin: str, policy: CORSPolicy, *, preflight: bool = False) -> dict[str, str]:
    """Compute the CORS response headers for *origin* under *policy*.

    Returns an empty mapping when no policy is configured or the origin is not
    allowlisted -- the browser then blocks the response, which is the intended
    outcome rather than a failure to handle.
    """
    if not policy.origins or not policy.allows(origin):
        return {}

    headers: dict[str, str] = {}
    if policy.wildcard:
        # Anonymous wildcard: credentials must NOT be advertised alongside it.
        headers["Access-Control-Allow-Origin"] = "*"
    else:
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Credentials"] = "true"

    if preflight:
        headers["Access-Control-Allow-Methods"] = ", ".join(policy.methods)
        headers["Access-Control-Allow-Headers"] = ", ".join(policy.headers)
        headers["Access-Control-Max-Age"] = str(policy.max_age)
    return headers


def _merge_vary_origin(existing: str) -> str:
    """Append ``Origin`` to an existing ``Vary`` header value without duplicating it."""
    parts = [part.strip() for part in existing.split(",") if part.strip()]
    if not any(part.lower() == "origin" for part in parts):
        parts.append("Origin")
    return ", ".join(parts)


class CORSPreflightMiddleware:
    """ASGI wrapper answering CORS preflights ahead of the authentication chain.

    A browser preflight carries no credentials by design, so letting it reach
    ``OIDCAuthMiddleware`` yields a 401 with no CORS headers and the real
    request is never sent. This answers the preflight directly and forwards
    everything else untouched.
    """

    def __init__(self, app: Any, policy: CORSPolicy) -> None:
        """Wrap *app*, answering preflight requests according to *policy*."""
        self._app = app
        self._policy = policy

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        """Serve CORS preflights; pass every other message to the wrapped app."""
        if scope.get("type") != "http" or scope.get("method") != "OPTIONS":
            await self._app(scope, receive, send)
            return

        headers = {
            key.decode("latin-1").lower(): value.decode("latin-1")
            for key, value in scope.get("headers", [])
        }
        if "access-control-request-method" not in headers:
            # Not a preflight -- a plain OPTIONS request belongs to the app.
            await self._app(scope, receive, send)
            return

        computed = cors_headers(headers.get("origin", ""), self._policy, preflight=True)
        raw_headers = [(b"vary", b"Origin")]
        raw_headers += [
            (key.lower().encode("latin-1"), value.encode("latin-1"))
            for key, value in computed.items()
        ]
        await send(
            {
                "type": "http.response.start",
                "status": 204 if computed else 403,
                "headers": raw_headers,
            }
        )
        await send({"type": "http.response.body", "body": b""})


#: Process-wide policy, resolved once at import.
_cors_policy: CORSPolicy = load_cors_policy()


# Quart app
app = Quart(__name__)

# Request body size cap (release-audit-2026-10-02, ops O6) -- previously
# unset, so a malicious or buggy client could stream an unbounded request
# body into memory before any handler ran. Default 10 MiB: LLM prompts
# (incl. multi-turn history and embedded context) are legitimately large,
# so the cap is well above a typical chat/messages payload while still
# bounding worst-case memory use per in-flight request.
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("PROXY_MAX_BODY_BYTES", str(10 * 1024 * 1024)))

# Register mem0-compatible API blueprint
app.register_blueprint(mem0_bp)

# Public paths excluded from OIDC middleware authentication
_PUBLIC_PATHS: set = {"/healthz", "/livez", "/readyz", "/metrics", "/docs"}


@app.errorhandler(RequestEntityTooLarge)
async def handle_request_entity_too_large(_error: RequestEntityTooLarge) -> tuple[Any, int]:
    """Return the proxy's standard error envelope for a body over MAX_CONTENT_LENGTH.

    Quart/Werkzeug raises this before any route handler runs once
    Content-Length exceeds `app.config["MAX_CONTENT_LENGTH"]`
    (release-audit-2026-10-02, ops O6) -- without this handler the client
    gets Werkzeug's default HTML error page instead of the OpenAI-/
    Anthropic-style `{"error": {...}}` JSON every other error path uses.
    """
    logger.warning("Request body exceeded PROXY_MAX_BODY_BYTES limit")
    return jsonify(
        {"error": {"message": "Request body too large", "type": "invalid_request_error"}}
    ), 413


# ---------------------------------------------------------------------------
# Lifecycle hooks
# ---------------------------------------------------------------------------


@app.before_serving
async def on_startup():
    """Initialize server components before accepting requests."""
    await proxy_server.startup()

    # Apply penguin-aaa ASGI middleware stack
    # AuditMiddleware wraps OIDCAuthMiddleware wraps the Quart ASGI app
    public_paths = _PUBLIC_PATHS | ({_TEST_AUTH_ROUTE} if _TEST_MODE else set())

    # Wire the module-level _api_key_verifier for wa- virtual keys and x-api-key headers.
    # It offloads blocking authenticate_api_key to thread pool and returns full claims dict.
    oidc_mw = OIDCAuthMiddleware(
        app.asgi_app,
        rp=proxy_server.oidc_rp,
        public_paths=public_paths,
        api_key_verifier=_api_key_verifier,
    )
    # Emitter(*sinks: AuditSink) -- `Emitter(sink="log")` is not (and has
    # never been) a valid call (no such kwarg; TypeError unconditionally).
    # StdoutSink matches the original "log" intent.
    audit_emitter = Emitter(StdoutSink())
    audit_mw = AuditMiddleware(oidc_mw, emitter=audit_emitter)
    app.asgi_app = audit_mw
    logger.info("penguin-aaa OIDC + Audit ASGI middleware applied")

    # §11.1/§11.5: /mcp and /mcp/admin get their own auth path (wa-/sk-/
    # Bearer, same underlying rbac/verify_token as get_current_user) ahead
    # of the OIDC/audit chain above -- see mcp_mount.py module docstring.
    # Neither path is in _PUBLIC_PATHS; unauthenticated/non-admin callers
    # never reach a FastMCP app, so no tool list is ever advertised to them.
    app.asgi_app = MCPMount(
        app.asgi_app,
        rbac=proxy_server.rbac,
        jwks_verifier=proxy_server.jwks_verifier,
        service_factory=McpServiceFactory.from_proxy_server(proxy_server),
    )
    logger.info("MCP /mcp and /mcp/admin mounted (flag-gated: waddleai.mcp_v2)")

    # Outermost: preflights must be answered before any auth layer 401s them.
    app.asgi_app = CORSPreflightMiddleware(app.asgi_app, _cors_policy)
    logger.info(
        "CORS policy applied",
        origins=list(_cors_policy.origins) or "none (cross-origin disabled)",
        credentials=not _cors_policy.wildcard and bool(_cors_policy.origins),
    )


if _TEST_MODE:

    @app.route(_TEST_AUTH_ROUTE, methods=["GET"])
    async def _contract_test_token():
        """Contract-test-only: hand the harness a real signed Bearer JWT and API key.

        Returns the seeded wa- API key and member token too. Never registered in
        production — the route definition itself is gated by the module-level
        _TEST_MODE flag.
        """
        return jsonify(
            {
                "token": proxy_server.contract_test_bearer_token,
                "api_key": proxy_server.contract_test_api_key,
                "member_token": proxy_server.contract_test_member_token,
            }
        )


@app.after_serving
async def on_shutdown():
    """Cleanup server components after stopping."""
    await proxy_server.shutdown()


# ---------------------------------------------------------------------------
# CORS — allowlist-driven after_request handler
# ---------------------------------------------------------------------------


@app.after_request
async def add_cors_headers(response: Response) -> Response:
    """Attach allowlisted CORS headers to an outgoing response.

    Emits nothing when no allowlist is configured or the request's ``Origin``
    is not on it, and never pairs a literal ``*`` with credentials.
    """
    if not _cors_policy.origins:
        return response

    response.headers["Vary"] = _merge_vary_origin(response.headers.get("Vary", ""))
    computed = cors_headers(
        request.headers.get("Origin", ""),
        _cors_policy,
        preflight=request.method == "OPTIONS",
    )
    for key, value in computed.items():
        response.headers[key] = value
    return response


# ---------------------------------------------------------------------------
# Request metrics middleware
# ---------------------------------------------------------------------------


@app.before_request
async def _enforce_max_body_size() -> None:
    """Reject an over-limit body before a route handler's own try/except can swallow it.

    Quart/Werkzeug's `MAX_CONTENT_LENGTH` enforcement is lazy -- it only
    raises `RequestEntityTooLarge` the first time the body is actually
    read. Several routes here (`chat_completions`, `claude_messages`) wrap
    that read in their own broad `except Exception`, which converts it
    into a generic 500 before it ever reaches `handle_request_entity_too_
    large` below. Checking the advertised Content-Length header here runs
    strictly before routing/dispatch, so the same exception is raised
    early enough to always hit the global handler instead (release-audit
    -2026-10-02, ops O6). A request without a Content-Length header (e.g.
    chunked transfer) isn't covered by this early check -- Quart's lazy
    enforcement during the body read is still the backstop for that case.
    """
    max_len = app.config.get("MAX_CONTENT_LENGTH")
    if max_len and request.content_length and request.content_length > max_len:
        abort(413, description="Request body too large")


@app.before_request
async def before_request_metrics():
    """Record request start time."""
    request._start_time = time.time()


@app.after_request
async def after_request_metrics(response: Response) -> Response:
    """Record request duration metric."""
    start_time = getattr(request, "_start_time", None)
    if start_time is not None:
        duration = time.time() - start_time
        # Matched route TEMPLATE (e.g. "/memories/<memory_id>"), never the
        # concrete request path -- request.path on a per-memory-id route
        # was unbounded-cardinality on the `endpoint` label (release-audit
        # -2026-10-02, ops O1-a). request.url_rule is None for a 404/405
        # (no route matched), bounded fallback "unmatched" in that case.
        endpoint = request.url_rule.rule if request.url_rule is not None else "unmatched"
        proxy_server.metrics.record_request(
            endpoint=endpoint,
            method=request.method,
            status_code=response.status_code,
            duration=duration,
        )
    return response


# ---------------------------------------------------------------------------
# Authentication helper
# ---------------------------------------------------------------------------


async def get_current_user():
    """Extract and validate user authentication from the current request.

    Authentication strategy:
      1. Fast path: middleware-populated claims dict at scope["state"]["claims"]
         → reconstruct UserContext without re-verification.
      2. Fallback: raw API key (wa-/sk-) in Authorization → authenticate_api_key
         (blocking, wrapped in asyncio.to_thread).
      3. Fallback: Bearer JWT → verify_token.
    """
    # --- path 1: claims populated by OIDCAuthMiddleware (fast path) ---
    # LocalOIDCRelyingParty.verify_token now returns full claims dict, or api_key_verifier
    # returns a full claims dict. Both are AuditMiddleware-safe (plain dict with "sub" key).
    state = request.scope.get("state") if hasattr(request, "scope") else None
    claims_d = state.get("claims") if isinstance(state, dict) else None
    if isinstance(claims_d, dict) and claims_d:
        try:
            return claims_dict_to_user_context(claims_d)
        except AuthenticationError as e:
            abort(401, description=str(e))

    # Read header once into locals (no Quart objects in to_thread closures)
    authorization = request.headers.get("Authorization")

    if not authorization:
        abort(401, description="Authorization header required")

    try:
        # --- paths 2 and 3: raw API key / Bearer JWT, via the async,
        #     cache-fronted verifier (authenticate_credential_async) --
        #     this coroutine runs on the Hypercorn event loop, so it must
        #     never block it (release-audit-2026-10-02 O7-a). The gRPC
        #     surface's own thread keeps using the sync
        #     authenticate_credential.
        return await authenticate_credential_async(authorization)
    except AuthenticationError as e:
        abort(401, description=str(e))
    except Exception as e:
        logger.error("Authentication failed", error=str(e))
        abort(401, description="Authentication failed")


def determine_target_model(
    request_model: str | None, user_context, x_preferred_model: str | None = None
) -> str | None:
    """Determine target model using a fallback hierarchy.

    1. Request model parameter (if provided)
    2. X-Preferred-Model header (if provided)
    3. API key default_model
    4. User default_model
    5. Organization default_model
    6. Routing LLM decision (delegated to router)
    7. System default

    Args:
        request_model: Model from request body
        user_context: Authenticated user context
        x_preferred_model: X-Preferred-Model header value

    Returns:
        Target model name, or None to let the routing LLM decide (Priority 6/7) --
        both call sites (`chat_completions`, `anthropic_messages`) already guard
        this with an `or <fallback>` and never assume a bare `str`.

    """
    # Priority 1: Request model parameter
    if request_model:
        logger.debug(f"Using request model: {request_model}")
        return request_model

    # Priority 2: X-Preferred-Model header
    if x_preferred_model:
        logger.debug(f"Using X-Preferred-Model header: {x_preferred_model}")
        return x_preferred_model

    # Priority 3: API key default_model
    if user_context.api_key_id:
        try:
            api_key = (
                proxy_server.db(proxy_server.db.api_keys.id == user_context.api_key_id)
                .select()
                .first()
            )

            if api_key and api_key.default_model:
                logger.debug(f"Using API key default model: {api_key.default_model}")
                return api_key.default_model
        except Exception as e:
            logger.warning(f"Failed to get API key default model: {e}")

    # Priority 4: User default_model
    try:
        user = proxy_server.db(proxy_server.db.users.id == user_context.user_id).select().first()

        if user and user.default_model:
            logger.debug(f"Using user default model: {user.default_model}")
            return user.default_model
    except Exception as e:
        logger.warning(f"Failed to get user default model: {e}")

    # Priority 5: Organization default_model
    try:
        org = (
            proxy_server.db(proxy_server.db.organizations.id == user_context.organization_id)
            .select()
            .first()
        )

        if org and org.default_model:
            logger.debug(f"Using organization default model: {org.default_model}")
            return org.default_model
    except Exception as e:
        logger.warning(f"Failed to get organization default model: {e}")

    # Priority 6: Routing LLM will decide (return None to let router decide)
    # Priority 7: System default (fallback in router)
    logger.debug("No model specified, will use routing LLM decision")
    return None


# ---------------------------------------------------------------------------
# Health check endpoints
# ---------------------------------------------------------------------------


@app.route("/healthz", methods=["GET"])
async def health_check():
    """Kubernetes-style health check."""
    return "healthy"


@app.route("/livez", methods=["GET"])
async def liveness_check():
    """Kubernetes liveness probe endpoint.

    Returns 200 while the process runs. No dependency checks.
    """
    return "alive"


@app.route("/readyz", methods=["GET"])
async def readiness_check():
    """Kubernetes readiness probe endpoint.

    Returns 200 when the proxy is ready to accept traffic, 503 otherwise.

    CRITICAL: Readiness must ONLY gate on the hard local dependency (database).
    Control-plane services (management_server) and system state (resources, llm_providers)
    are operational signals and must NOT trigger pod removal from Service rotation.
    A transient control-plane outage must not cause cascading data-plane outage.

    - If health_monitor is not yet initialized, returns 503 with initializing reason.
    - Otherwise runs all health checks and returns full summary as JSON body (observability).
    - HTTP code decision: gate on DATABASE check only:
      - database status "healthy" → 200 (proxy can serve)
      - database status not "healthy" → 503 (hard dep failure)
    - Unexpected errors also return 503 to fail safe.
    """
    if proxy_server.health_monitor is None:
        return jsonify({"ready": False, "reason": "initializing"}), 503

    try:
        summary = await proxy_server.health_monitor.check_all()

        # Gate readiness only on the database (hard local dependency).
        # Extract database check result and examine its status.
        db = (summary.get("results") or {}).get("database", {})
        ready = db.get("status") == "healthy"

        # Return full summary for observability, but HTTP code reflects only DB status
        return jsonify(summary), 200 if ready else 503
    except Exception as e:
        logger.error("readiness_check exception", error=str(e))
        return jsonify({"ready": False, "reason": str(e)}), 503


@app.route("/api/status", methods=["GET"])
async def detailed_status():
    """Detailed health status."""
    try:
        # Check database connectivity
        proxy_server.db(proxy_server.db.users.id > 0).count()

        # Check external dependencies
        dependencies = {
            "database": {"status": "healthy"},
            "management_server": {"status": "unknown"},
            "security_scanner": {
                "status": "healthy" if proxy_server.security_scanner.policy.enabled else "disabled"
            },
            "token_manager": {"status": "healthy"},
        }

        return jsonify(
            {
                "status": "healthy",
                "timestamp": datetime.utcnow().isoformat(),
                "version": "1.0.0",
                "dependencies": dependencies,
                "performance": {
                    "requests_per_minute": 0,
                    "avg_response_time": "0ms",
                    "error_rate": "0%",
                },
            }
        )
    except Exception as e:
        logger.error("Health check failed", error=str(e))
        return jsonify({"status": "unhealthy", "error": str(e)}), 503


@app.route("/metrics", methods=["GET"])
async def prometheus_metrics():
    """Prometheus metrics endpoint."""
    try:
        metrics_data = proxy_server.metrics.get_metrics()
        return Response(metrics_data, mimetype=CONTENT_TYPE_LATEST)
    except Exception as e:
        logger.error(f"Metrics endpoint failed: {e}")
        abort(500, description="Metrics unavailable")


# ---------------------------------------------------------------------------
# OpenAI Compatible API Endpoints
# ---------------------------------------------------------------------------


@app.route("/v1/chat/completions", methods=["POST"])
async def chat_completions():
    """OpenAI-compatible chat completions endpoint using the shared ProxyPipeline."""
    start_time = time.time()
    proxy_server.metrics.set_active_connections("requests_in_flight", 1)

    user_context = await get_current_user()
    x_preferred_model = request.headers.get("X-Preferred-Model")

    # Concurrency gate AFTER auth (a 401 must not consume a slot) and BEFORE the
    # try/finally that releases it, so every non-shed path releases exactly once.
    if not proxy_server.request_limiter.try_enter():
        return _overloaded_response("/v1/chat/completions", start_time)
    proxy_server.metrics.set_inflight_requests(proxy_server.request_limiter.active)

    try:
        # Parse and validate the request body. silent=True yields None (not a
        # raised BadRequest) on non-JSON input, so malformed bodies return a
        # 400 in the OpenAI error envelope rather than the handler's generic 500.
        body = await request.get_json(silent=True)
        validation_error = _validate_chat_completions_body(body)
        if validation_error is not None:
            envelope, status_code = validation_error
            return jsonify(envelope), status_code

        messages = body["messages"]
        request_model = body.get("model")
        stream = body.get("stream", False)

        # Determine target model using hierarchy
        model = (
            determine_target_model(
                request_model=request_model,
                user_context=user_context,
                x_preferred_model=x_preferred_model,
            )
            or "gpt-3.5-turbo"
        )  # Final fallback

        # Get session ID for memory (could be from headers or body).
        # X-WaddleAI-Session (§6A) takes priority -- it's the identity the
        # proxy memory layers (scratchpad/summarizer) key off; X-Session-ID
        # and body.session_id remain supported for the pre-existing
        # conversation-memory feature.
        session_id = (
            request.headers.get("X-WaddleAI-Session")
            or body.get("session_id")
            or request.headers.get("X-Session-ID")
        )

        # Get conversation context from memory and enhance messages
        conversation_context = await proxy_server.memory_manager.get_conversation_context(
            user_id=user_context.user_id,
            organization_id=user_context.organization_id,
            current_messages=messages,
            session_id=session_id,
        )
        enhanced_messages = await proxy_server.memory_manager.enhance_messages_with_context(
            messages=messages, context=conversation_context
        )

        # Build pipeline context
        ctx = PipelineContext(
            user=user_context,
            body=body,
            model=model,
            messages=enhanced_messages,
            stream=stream,
            response_format="openai",
            session_id=session_id,
            explicit_tool_type_hint=request.headers.get("X-WaddleAI-Tool-Type"),
            escalate_hint=request.headers.get("X-WaddleAI-Escalate"),
        )

        # Timed around the non-streaming ProxyPipeline.run() call below
        # (dominated by DispatchStage's single upstream provider call). The
        # true-SSE streaming path (ops O7-b) times its own upstream call
        # directly inside DispatchStage.stream_dispatch instead -- see
        # record_llm_latency's docstring.
        pipeline_start = time.time()

        async def _finalize(final_ctx: PipelineContext) -> dict[str, Any]:
            """Metrics/memory-storage/cache-write-back once ctx is fully resolved.

            Shared by the buffered-JSON path and the true-SSE-streaming
            completion path (ops O7-b) -- called exactly once, only after
            the full pipeline (through SecurityOutStage) has passed without
            ctx.blocked, same poisoning-defense ordering as before (spec
            §3.6). Returns the OpenAI-compatible response_dict so the
            non-streaming caller can jsonify it directly without rebuilding it.
            """
            response_text = final_ctx.response_text
            usage = final_ctx.usage or {}
            resolved_model = final_ctx.model or model
            provider = final_ctx.provider or "unknown"
            finish_reason = final_ctx.finish_reason or "stop"

            try:
                token_usage = proxy_server.token_manager.process_usage(
                    input_text="\n".join(
                        [msg.get("content", "") for msg in messages if msg.get("content")]
                    ),
                    output_text=response_text,
                    provider=provider,
                    model=resolved_model,
                    api_key_id=user_context.api_key_id or 0,
                    user_id=user_context.user_id,
                    organization_id=user_context.organization_id,
                    actual_input_tokens=usage.get("input_tokens", 0),
                    actual_output_tokens=usage.get("output_tokens", 0),
                    estimated=usage.get("estimated") is True,
                    local_deployment_kind=usage.get("local_deployment_kind"),
                    local_deployment_id=usage.get("local_deployment_id"),
                    generation_ms=usage.get("generation_ms"),
                    timing_source=usage.get("timing_source"),
                    timed_tokens=usage.get("timed_tokens"),
                    provider_type=final_ctx.provider_type,
                )
            except BaseException:
                # Usage processing failed or the client disconnected before reconcile:
                # refund the held reservation instead of leaking it, then propagate.
                await release_held_quota(final_ctx, proxy_server.quota_engine)
                raise

            await reconcile_quota(
                proxy_server.quota_engine,
                final_ctx,
                waddleai_tokens=token_usage.waddleai_tokens,
                provider=provider,
                model=resolved_model,
            )

            proxy_server.metrics.record_llm_request(
                provider=provider,
                model=resolved_model,
                status="success",
                token_usage={
                    "input_tokens": usage.get("input_tokens", 0),
                    "output_tokens": usage.get("output_tokens", 0),
                    "waddleai_tokens": token_usage.waddleai_tokens,
                    "organization": user_context.organization_id,
                    # Per-user `user` label dropped -- raw user_id is unbounded
                    # cardinality on a live per-completion counter
                    # (release-audit-2026-09-23, ops O1). `organization` stays
                    # (bounded by customer count); user attribution lives in the
                    # usage DB rows, not in a Prometheus label.
                },
            )

            # Store conversation in memory (asynchronously)
            asyncio.ensure_future(
                proxy_server.memory_manager.add_conversation_turn(
                    user_id=user_context.user_id,
                    organization_id=user_context.organization_id,
                    messages=messages,  # Original messages without enhancement
                    response=response_text,
                    session_id=session_id,
                    metadata={
                        "model": resolved_model,
                        "provider": provider,
                        "waddleai_tokens": token_usage.waddleai_tokens,
                        "llm_tokens_input": usage.get("input_tokens", 0),
                        "llm_tokens_output": usage.get("output_tokens", 0),
                    },
                )
            )

            # Build the OpenAI-compatible response
            response_dict: dict[str, Any] = {
                "id": f"chatcmpl-{int(time.time())}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": resolved_model,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": response_text},
                        "finish_reason": finish_reason,
                    }
                ],
                "usage": {
                    "prompt_tokens": usage.get("input_tokens", 0),
                    "completion_tokens": usage.get("output_tokens", 0),
                    "total_tokens": usage.get("input_tokens", 0) + usage.get("output_tokens", 0),
                    "waddleai_tokens": token_usage.waddleai_tokens,
                },
            }
            # Additive-only, and only when populated (spec §14.2): with the cache
            # flag off, no memory-layer activity, and no routing redirect, the
            # `waddleai` key must not appear at all -- not even as {} -- so
            # responses stay byte-identical to pre-cache/pre-memory/pre-routing
            # snapshots. Cache (§6.4), proxy-memory (§6A.5), and routing (§7.6)
            # accounting share the single additive `usage.waddleai` object -- see
            # _merge_waddleai_usage for how overlapping fields (tokens_saved)
            # combine; routed_from (None when RoutingStage didn't redirect the
            # model -- flag off, or no alias/escalation/capability-veto fired) is
            # disjoint from both, so it's merged in last.
            cache_meta = (
                _build_waddleai_cache_usage(final_ctx)
                if _cache_flag_enabled(str(user_context.user_id))
                else None
            )
            routing_meta = {"routed_from": final_ctx.routed_from} if final_ctx.routed_from else None
            waddleai_usage = _merge_waddleai_usage(
                _merge_waddleai_usage(cache_meta, _waddleai_usage_meta(final_ctx)), routing_meta
            )
            if waddleai_usage is not None:
                response_dict["usage"]["waddleai"] = waddleai_usage
            # regression: gh -- thinking model exhausts max_tokens before text:
            # explicit reason for the empty completion (real usage still metered).
            if usage.get("failure_reason"):
                response_dict["failure_reason"] = usage["failure_reason"]
                response_dict["choices"][0]["finish_reason"] = streaming.openai_finish_reason(
                    usage["failure_reason"], response_dict["choices"][0].get("finish_reason")
                )

            # Write-back only after SecurityOutStage has already passed (spec §3.6
            # poisoning defense) -- guaranteed by _finalize only ever being
            # called after a non-blocked pipeline completion.
            _maybe_write_back_cache(final_ctx, response_dict, usage)

            return response_dict

        # True SSE streaming (ops O7-b): `waddleai.disable-sse-streaming` is an
        # opt-out kill-switch -- unseen/OFF (default) takes this real-streaming
        # path; ON falls through to the legacy fully-buffered run() below, even
        # for stream:true, as a rollback lever.
        if stream and not _sse_streaming_disabled(str(user_context.user_id)):
            ctx = await proxy_server.pipeline.run_until(ctx, "dispatch")

            if ctx.blocked:
                status_code = ctx.status_code or 500
                error_msg = ctx.block_reason or "Request blocked"
                return jsonify({"error": {"message": error_msg, "type": "error"}}), status_code

            return Response(
                streaming.stream_openai_chat_completion(
                    ctx, proxy_server.pipeline, proxy_server.metrics, finalize=_finalize
                ),
                content_type="text/event-stream",
                headers=streaming.SSE_HEADERS,
            )

        # Run the pipeline (non-streaming, or streaming with the legacy
        # buffered-JSON kill-switch flag ON)
        ctx = await proxy_server.pipeline.run(ctx)
        pipeline_duration = time.time() - pipeline_start

        # If blocked, return error response
        if ctx.blocked:
            status_code = ctx.status_code or 500
            error_msg = ctx.block_reason or "Request blocked"
            if ctx.provider is not None:
                # DispatchStage set ctx.provider before the failure occurred
                # (release-audit-2026-10-02, ops O1-c) -- record the failed
                # upstream call's latency, not just the 2xx path.
                proxy_server.metrics.record_llm_latency(
                    provider=ctx.provider,
                    model=ctx.model or model,
                    status="error",
                    duration=pipeline_duration,
                )
            return jsonify({"error": {"message": error_msg, "type": "error"}}), status_code

        response_dict = await _finalize(ctx)
        # DispatchStage.stream_dispatch times/records its own upstream call
        # for the true-SSE path; this non-streaming path never goes through
        # it, so record_llm_latency here, same as before _finalize existed.
        proxy_server.metrics.record_llm_latency(
            provider=ctx.provider or "unknown",
            model=ctx.model or model,
            status="success",
            duration=pipeline_duration,
        )
        return jsonify(response_dict)

    except Exception as e:
        logger.error(
            "Chat completion failed",
            error=str(e),
            # Log the tokenized identity, never the raw username/email
            # (release-audit-2026-09-23, G4 PII minimization).
            user_id=getattr(user_context, "user_id", "unknown"),
            api_key_id=getattr(user_context, "api_key_id", None),
        )
        return jsonify({"error": {"message": "Internal server error", "type": "server_error"}}), 500
    finally:
        proxy_server.request_limiter.leave()
        proxy_server.metrics.set_inflight_requests(proxy_server.request_limiter.active)
        duration = time.time() - start_time
        proxy_server.metrics.record_request(
            endpoint="/v1/chat/completions", method="POST", status_code=200, duration=duration
        )


@app.route("/v1/models", methods=["GET"])
async def list_models():
    """List available models."""
    user_context = await get_current_user()  # Authentication check
    try:
        # Get actual available models from connection links visible to the caller's org
        # (a link owned by another org is never listed, AM3).
        models = await proxy_server.llm_manager.list_all_models(
            org_id=getattr(user_context, "organization_id", None)
        )

        # If no models available, return empty list
        if not models:
            models = []

        return jsonify({"object": "list", "data": models})
    except Exception as e:
        logger.error("Failed to list models", error=str(e))
        return jsonify({"error": {"message": "Failed to list models", "type": "server_error"}}), 500


@app.route("/api/routing/stats", methods=["GET"])
async def get_routing_stats():
    """Get LLM provider routing statistics."""
    await get_current_user()  # Authentication check
    try:
        stats = proxy_server.request_router.get_provider_stats()
        return jsonify(
            {
                "routing_strategy": proxy_server.request_router.default_strategy.value,
                "provider_stats": stats,
            }
        )
    except Exception as e:
        logger.error(f"Failed to get routing stats: {e}")
        return jsonify(
            {"error": {"message": "Failed to get routing stats", "type": "server_error"}}
        ), 500


@app.route("/api/routing/strategy", methods=["POST"])
async def set_routing_strategy():
    """Set routing strategy (Admin only)."""
    user_context = await get_current_user()
    try:
        # Check admin permission
        if not proxy_server.rbac.check_permission(user_context, Permission.SYSTEM_CONFIG):
            return jsonify(
                {"error": {"message": "Admin permission required", "type": "forbidden"}}
            ), 403

        body = await request.get_json()
        strategy_name = body.get("strategy")

        try:
            strategy = RoutingStrategy(strategy_name)
            proxy_server.request_router.set_routing_strategy(strategy)
            return jsonify({"status": "success", "strategy": strategy.value})
        except ValueError:
            return jsonify(
                {"error": {"message": f"Invalid strategy: {strategy_name}", "type": "bad_request"}}
            ), 400

    except Exception as e:
        logger.error(f"Failed to set routing strategy: {e}")
        return jsonify(
            {"error": {"message": "Failed to set routing strategy", "type": "server_error"}}
        ), 500


@app.route("/api/memory/stats", methods=["GET"])
async def get_memory_stats():
    """Get memory statistics for current user."""
    user_context = await get_current_user()
    try:
        stats = await proxy_server.memory_manager.get_memory_stats(
            user_id=user_context.user_id, organization_id=user_context.organization_id
        )
        return jsonify(_memory_stats_response(stats))
    except Exception as e:
        logger.error(f"Failed to get memory stats: {e}")
        return jsonify(
            {"error": {"message": "Failed to get memory stats", "type": "server_error"}}
        ), 500


@app.route("/api/memory/cleanup", methods=["DELETE"])
async def cleanup_old_memories():
    """Cleanup old memories (Admin only or own memories)."""
    user_context = await get_current_user()
    days = request.args.get("days", 90, type=int)

    try:
        # Admin can cleanup all memories, users can only cleanup their own
        if proxy_server.rbac.check_permission(user_context, Permission.SYSTEM_CONFIG):
            cleaned = await proxy_server.memory_manager.cleanup_old_memories(days)
            return jsonify({"cleaned_memories": cleaned, "scope": "system"})
        else:
            return jsonify(
                {"error": {"message": "Admin permission required", "type": "forbidden"}}
            ), 403

    except Exception as e:
        logger.error(f"Failed to cleanup memories: {e}")
        return jsonify(
            {"error": {"message": "Failed to cleanup memories", "type": "server_error"}}
        ), 500


@app.route("/api/usage", methods=["GET"])
async def get_usage():
    """Get current API key usage stats."""
    user_context = await get_current_user()
    try:
        stats = proxy_server.token_manager.get_usage_stats(
            api_key_id=user_context.api_key_id, days=30
        )
        return jsonify(_usage_stats_response(stats))
    except Exception as e:
        logger.error("Failed to get usage stats", error=str(e))
        return jsonify(
            {"error": {"message": "Failed to get usage stats", "type": "server_error"}}
        ), 500


@app.route("/api/quota", methods=["GET"])
async def get_quota():
    """Get remaining quota for API key."""
    user_context = await get_current_user()
    try:
        quota_ok, quota_info = proxy_server.token_manager.check_quota(user_context.api_key_id)
        return jsonify(_quota_response(quota_ok, quota_info))
    except Exception as e:
        logger.error("Failed to get quota info", error=str(e))
        return jsonify(
            {"error": {"message": "Failed to get quota info", "type": "server_error"}}
        ), 500


# ---------------------------------------------------------------------------
# Claude Messages API endpoint (Anthropic-compatible)
# ---------------------------------------------------------------------------


@app.route("/v1/messages", methods=["POST"])
async def claude_messages():
    """Anthropic Claude Messages API compatible endpoint using the shared ProxyPipeline.

    Preserves Anthropic fidelity:
    - content array format (multimodal: text, tool_use, tool_result, image, etc.)
    - system field as string OR array of objects
    - thinking blocks (extended thinking)
    - cache_control directives (untouched passthrough)
    """
    start_time = time.time()
    user_context = await get_current_user()

    # Concurrency gate AFTER auth, BEFORE the try/finally that releases it
    # (release-audit-2026-09-23, ops O10).
    if not proxy_server.request_limiter.try_enter():
        return _overloaded_response("/v1/messages", start_time)
    proxy_server.metrics.set_inflight_requests(proxy_server.request_limiter.active)

    try:
        # Parse and validate the request body — preserve Anthropic format
        # entirely. silent=True yields None (not a raised BadRequest) on
        # non-JSON input, so malformed bodies return a 400 in the Anthropic
        # error envelope rather than the handler's generic 500.
        body = await request.get_json(silent=True)
        validation_error = _validate_messages_body(body)
        if validation_error is not None:
            envelope, status_code = validation_error
            return jsonify(envelope), status_code

        model = body.get("model", "claude-3-sonnet-20240229")
        messages = body["messages"]  # Keep as-is (may have content arrays)
        stream = body.get("stream", False)
        # Preserve max_tokens, temperature, system, and other Anthropic params
        # in body for passthrough to connector

        # Determine target model
        x_preferred_model = request.headers.get("X-Preferred-Model")
        model = (
            determine_target_model(
                request_model=model, user_context=user_context, x_preferred_model=x_preferred_model
            )
            or model
        )

        # Get session ID for memory. X-WaddleAI-Session (§6A) takes priority
        # -- see the matching comment in chat_completions().
        session_id = (
            request.headers.get("X-WaddleAI-Session")
            or body.get("session_id")
            or request.headers.get("X-Session-ID")
        )

        # Get conversation context from memory and enhance messages
        # (For Anthropic format, content arrays are preserved as-is)
        conversation_context = await proxy_server.memory_manager.get_conversation_context(
            user_id=user_context.user_id,
            organization_id=user_context.organization_id,
            current_messages=messages,
            session_id=session_id,
        )
        enhanced_messages = await proxy_server.memory_manager.enhance_messages_with_context(
            messages=messages, context=conversation_context
        )

        # Build pipeline context with Anthropic messages as-is
        ctx = PipelineContext(
            user=user_context,
            body=body,
            model=model,
            messages=enhanced_messages,
            stream=stream,
            response_format="anthropic",
            session_id=session_id,
            explicit_tool_type_hint=request.headers.get("X-WaddleAI-Tool-Type"),
            escalate_hint=request.headers.get("X-WaddleAI-Escalate"),
        )

        # Timed the same way as chat_completions() -- see that handler's comment.
        pipeline_start = time.time()

        async def _finalize(final_ctx: PipelineContext) -> dict[str, Any]:
            """Metrics/memory-storage/cache-write-back once ctx is fully resolved.

            Shared by the buffered-JSON path and the true-SSE-streaming
            completion path (ops O7-b) -- see the matching helper in
            chat_completions() for the full rationale. Returns the Claude
            Messages API compatible response_dict so the non-streaming
            caller can jsonify it directly without rebuilding it.
            """
            response_text = final_ctx.response_text
            usage_info = final_ctx.usage or {}
            resolved_model = final_ctx.model or model
            provider = final_ctx.provider or "unknown"
            finish_reason = final_ctx.finish_reason or "end_turn"

            try:
                token_usage = proxy_server.token_manager.process_usage(
                    input_text=_extract_text_from_claude_messages(messages),
                    output_text=response_text,
                    provider=provider,
                    model=resolved_model,
                    api_key_id=user_context.api_key_id or 0,
                    user_id=user_context.user_id,
                    organization_id=user_context.organization_id,
                    actual_input_tokens=usage_info.get("input_tokens", 0),
                    actual_output_tokens=usage_info.get("output_tokens", 0),
                    estimated=usage_info.get("estimated") is True,
                    local_deployment_kind=usage_info.get("local_deployment_kind"),
                    local_deployment_id=usage_info.get("local_deployment_id"),
                    generation_ms=usage_info.get("generation_ms"),
                    timing_source=usage_info.get("timing_source"),
                    timed_tokens=usage_info.get("timed_tokens"),
                    provider_type=final_ctx.provider_type,
                )
            except BaseException:
                # Usage processing failed or the client disconnected before reconcile:
                # refund the held reservation instead of leaking it, then propagate.
                await release_held_quota(final_ctx, proxy_server.quota_engine)
                raise

            await reconcile_quota(
                proxy_server.quota_engine,
                final_ctx,
                waddleai_tokens=token_usage.waddleai_tokens,
                provider=provider,
                model=resolved_model,
            )

            proxy_server.metrics.record_llm_request(
                provider=provider,
                model=resolved_model,
                status="success",
                token_usage={
                    "input_tokens": usage_info.get("input_tokens", 0),
                    "output_tokens": usage_info.get("output_tokens", 0),
                    "waddleai_tokens": token_usage.waddleai_tokens,
                    "organization": user_context.organization_id,
                    # Per-user `user` label dropped -- raw user_id is unbounded
                    # cardinality on a live per-completion counter
                    # (release-audit-2026-09-23, ops O1). `organization` stays
                    # (bounded by customer count); user attribution lives in the
                    # usage DB rows, not in a Prometheus label.
                },
            )

            # Store conversation in memory (asynchronously)
            asyncio.ensure_future(
                proxy_server.memory_manager.add_conversation_turn(
                    user_id=user_context.user_id,
                    organization_id=user_context.organization_id,
                    messages=messages,  # Original Anthropic messages
                    response=response_text,
                    session_id=session_id,
                    metadata={
                        "model": resolved_model,
                        "provider": provider,
                        "waddleai_tokens": token_usage.waddleai_tokens,
                        "llm_tokens_input": usage_info.get("input_tokens", 0),
                        "llm_tokens_output": usage_info.get("output_tokens", 0),
                        "api_format": "claude_messages",
                    },
                )
            )

            # Build the Claude Messages API compatible response
            response_dict: dict[str, Any] = {
                "id": f"msg_{int(time.time() * 1000)}",
                "type": "message",
                "role": "assistant",
                "content": [{"type": "text", "text": response_text}],
                "model": resolved_model,
                "stop_reason": finish_reason,
                "stop_sequence": None,
                "usage": {
                    "input_tokens": usage_info.get("input_tokens", 0),
                    "output_tokens": usage_info.get("output_tokens", 0),
                },
            }
            # Additive-only, and only when populated -- see the matching comment
            # in chat_completions() above (cache, proxy-memory, and routing
            # accounting share the single additive usage.waddleai object).
            cache_meta = (
                _build_waddleai_cache_usage(final_ctx)
                if _cache_flag_enabled(str(user_context.user_id))
                else None
            )
            routing_meta = {"routed_from": final_ctx.routed_from} if final_ctx.routed_from else None
            waddleai_usage = _merge_waddleai_usage(
                _merge_waddleai_usage(cache_meta, _waddleai_usage_meta(final_ctx)), routing_meta
            )
            if waddleai_usage is not None:
                response_dict["usage"]["waddleai"] = waddleai_usage
            # regression: gh -- text-empty max_tokens exhaustion: explicit reason
            # (stop_reason stays Anthropic-native "max_tokens"; usage still metered).
            if usage_info.get("failure_reason"):
                response_dict["failure_reason"] = usage_info["failure_reason"]

            # Write-back only after SecurityOutStage has already passed (spec §3.6
            # poisoning defense) -- see _maybe_write_back_cache docstring.
            _maybe_write_back_cache(final_ctx, response_dict, usage_info)

            return response_dict

        # True SSE streaming (ops O7-b) -- see the matching comment in
        # chat_completions() for the kill-switch semantics.
        if stream and not _sse_streaming_disabled(str(user_context.user_id)):
            ctx = await proxy_server.pipeline.run_until(ctx, "dispatch")

            if ctx.blocked:
                status_code = ctx.status_code or 500
                error_msg = ctx.block_reason or "Request blocked"
                return jsonify(
                    {"error": {"type": "invalid_request_error", "message": error_msg}}
                ), status_code

            return Response(
                streaming.stream_anthropic_messages(
                    ctx, proxy_server.pipeline, proxy_server.metrics, finalize=_finalize
                ),
                content_type="text/event-stream",
                headers=streaming.SSE_HEADERS,
            )

        # Run the pipeline (now includes SecurityInStage and SecurityOutStage
        # which were previously skipped for /v1/messages) -- non-streaming,
        # or streaming with the legacy buffered-JSON kill-switch flag ON.
        ctx = await proxy_server.pipeline.run(ctx)
        pipeline_duration = time.time() - pipeline_start

        # If blocked, return Anthropic error format
        if ctx.blocked:
            status_code = ctx.status_code or 500
            error_msg = ctx.block_reason or "Request blocked"
            if ctx.provider is not None:
                proxy_server.metrics.record_llm_latency(
                    provider=ctx.provider,
                    model=ctx.model or model,
                    status="error",
                    duration=pipeline_duration,
                )
            return jsonify(
                {"error": {"type": "invalid_request_error", "message": error_msg}}
            ), status_code

        response_dict = await _finalize(ctx)
        # DispatchStage.stream_dispatch times/records its own upstream call
        # for the true-SSE path; this non-streaming path never goes through
        # it, so record_llm_latency here, same as before _finalize existed.
        proxy_server.metrics.record_llm_latency(
            provider=ctx.provider or "unknown",
            model=ctx.model or model,
            status="success",
            duration=pipeline_duration,
        )
        return jsonify(response_dict)

    except Exception as e:
        logger.error("Claude messages API failed", error=str(e))
        return jsonify({"error": {"message": "Internal server error", "type": "server_error"}}), 500
    finally:
        proxy_server.request_limiter.leave()
        proxy_server.metrics.set_inflight_requests(proxy_server.request_limiter.active)
        duration = time.time() - start_time
        proxy_server.metrics.record_request(
            endpoint="/v1/messages", method="POST", status_code=200, duration=duration
        )


def _extract_text_from_claude_messages(messages: list) -> str:
    """Extract plain text from Anthropic message format for security scanning.

    Handles both string content and content arrays (multimodal).
    """
    texts = []
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, list):
            # Extract text from content array items
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    texts.append(item.get("text", ""))
    return "\n".join(texts)


async def _redact_messages_for_upstream(messages: list, user_context: Any) -> list:
    """Redact message text through the input content filter before an upstream call.

    Returns a new messages list (string and multimodal content-array forms
    preserved) with each text segment replaced by its filtered/redacted version.
    ``ContentFilter.filter_input`` never raises -- it fails open/closed internally
    to a ``FilterResult`` -- so this helper never breaks the caller.
    """
    user_id = getattr(user_context, "user_id", None)
    org_id = getattr(user_context, "organization_id", None)
    cf = proxy_server.content_filter

    async def _redact(text: str) -> str:
        result = await cf.filter_input(text, user_id=user_id, org_id=org_id)
        return result.filtered_text

    redacted: list = []
    for msg in messages:
        if not isinstance(msg, dict):
            redacted.append(msg)
            continue
        content = msg.get("content", "")
        if isinstance(content, str):
            redacted.append({**msg, "content": await _redact(content)})
        elif isinstance(content, list):
            new_items: list = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    new_items.append({**item, "text": await _redact(item.get("text", ""))})
                else:
                    new_items.append(item)
            redacted.append({**msg, "content": new_items})
        else:
            redacted.append(msg)
    return redacted


@app.route("/v1/messages/count_tokens", methods=["POST"])
async def count_tokens():
    """Anthropic Messages API token counting endpoint.

    Returns the number of input tokens for a given request, using the
    connector's count_tokens method if available, or a simple estimation.
    """
    user_context = await get_current_user()  # Authenticate

    try:
        body = await request.get_json()
        messages = body.get("messages", [])
        model = body.get("model", "claude-3-sonnet-20240229")

        # Route the prompt through the SAME input PII redaction the dispatch
        # pipeline applies, BEFORE any provider count_tokens call can transmit
        # raw text to a commercial LLM (release-audit-2026-09-23, PII-egress:
        # count_tokens previously bypassed the security pipeline entirely and
        # some connectors' count_tokens make a real network call).
        redacted_messages = await _redact_messages_for_upstream(messages, user_context)

        # Extract text (already redacted) for the local fallback estimation.
        prompt_text = _extract_text_from_claude_messages(redacted_messages)

        # Try to use connector's count_tokens if available
        try:
            provider, target_model = proxy_server.request_router.select_provider(
                model, org_id=getattr(user_context, "organization_id", None)
            )
            connector = (
                proxy_server.llm_manager.connectors.get(provider)
                if hasattr(proxy_server.llm_manager, "connectors")
                else None
            )

            if connector and hasattr(connector, "count_tokens"):
                input_tokens = await connector.count_tokens(
                    messages=redacted_messages, model=target_model
                )
            else:
                # Fallback: simple estimation (~4 chars per token)
                input_tokens = max(len(prompt_text) // 4, 1)
        except Exception:
            # Fallback on any error
            input_tokens = max(len(prompt_text) // 4, 1)

        return jsonify({"input_tokens": input_tokens})

    except Exception as e:
        logger.error("Token counting failed", error=str(e))
        return jsonify(
            {"error": {"message": "Failed to count tokens", "type": "server_error"}}
        ), 500


if __name__ == "__main__":
    # Local-dev fallback entrypoint only -- the container's actual command is
    # `hypercorn apps.proxy_server.main:app --bind 0.0.0.0:8080` (proxy/Dockerfile),
    # which hardcodes the same all-interfaces bind for its containerized network
    # namespace. This block never runs under that CMD.
    app.run(
        host="0.0.0.0",  # nosec B104 # noqa: S104 -- containerized service, binds within pod network namespace only; matches Dockerfile CMD's hypercorn --bind
        port=int(os.getenv("HTTP_PORT", "8080")),
    )
