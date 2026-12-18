"""ProxyPipeline stage classes with ordered execution and OpenTelemetry instrumentation.

Standard Execution Order (§3.2, cheapest-first):
  auth → token_budget → security_in → cache → dispatch → security_out → meter

Each stage is independently testable, flag-aware, and emits structured span data.

CacheStage (spec §6) sits between security_in and dispatch: on a hit it
populates ctx.response_text/usage/finish_reason from the cache and sets
ctx.cache_hit, which DispatchStage checks first and short-circuits on (no
provider call). On a miss it stashes a ctx.cache_write_back closure; the
route handler in proxy_server/main.py invokes it only after the full
pipeline (including SecurityOutStage) completes without ctx.blocked --
never here and never in MeterStage -- so a blocked/filtered-out response is
never written to any cache layer (poisoning defense, spec §3.6).

Landed:
  - RoutingStage (§7, flag waddleai.smart_routing): between security_in and
    dispatch, after any CacheStage slot. Passes ctx.model through as
    RoutingInput.requested_model, then resolves stage-0 model aliasing ->
    tool type -> model assignment -> capability veto -> policy fallback
    chain -> escalation -> sensitivity -> budget pressure via
    shared.routing.RoutingEngine, setting
    ctx.model/ctx.fallback_chain/ctx.routed_from. DispatchStage still owns
    concrete-endpoint selection (§7.5) and now also consumes
    ctx.fallback_chain for chaos failover. Optional constructor args
    `placement`/`backends_provider` (spec §10.4, shared.fleet.placement)
    annotate local offers against live fleet endpoint state before
    RoutingEngine sees them; omitted (the default), behavior is unchanged.
  - KnowledgeInjectStage (§9.5/§9.6, flag waddleai.knowledge_inject, see
    proxy/apps/proxy_server/pipeline/knowledge_stage.py): between
    SummarizationStage and DedupStage (see memory_stages.py's module
    docstring for the full placement rationale) -- auto-injects ranked
    retrieved context for non-MCP clients before the cache key is derived.
  - True SSE streaming (ops O7-b, flag waddleai.disable-sse-streaming --
    unseen/OFF = real streaming, ON = legacy buffered-JSON fallback): for a
    streaming dispatch *miss*, the route handler in main.py no longer calls
    `DispatchStage.__call__` (which still fully buffers, for the flag-ON
    legacy path and all non-streaming requests). Instead it calls
    `ProxyPipeline.run_until(ctx, "dispatch")`, then drives
    `DispatchStage.stream_dispatch(ctx)` directly via
    `proxy_server/streaming.py` to forward each upstream chunk to the client
    as it arrives, and finally calls `ProxyPipeline.run_after(ctx, "dispatch")`
    once the upstream stream is fully drained so security_out/meter still run
    on the now-complete `ctx.response_text`/`ctx.usage` -- same stage order,
    just dispatch driven out-of-band. A streaming cache *hit* needs no split:
    CacheStage already has the full response in hand, so `run_until` +
    `run_after(ctx, "dispatch")` (which includes `DispatchStage.__call__`'s
    cheap `ctx.cache_hit` no-op) runs the whole pipeline before replaying
    `ctx.stream_iter` (shared.cache.replay) as SSE.

Removed:
  - No more empty placeholder stages; insertion points are documented above.
"""

import asyncio
import inspect
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from shared.cache.response_cache import RESPONSE_CACHE_FLAG, ResponseCache
from shared.observability.tracing import get_tracer
from shared.quota.credits import estimate_io_tokens
from shared.routing.aliases import explicit_tool_type
from shared.routing.capability import ModelOffer
from shared.routing.engine import RoutingEngine, RoutingInput
from shared.routing.heuristics import HeuristicRule, RequestSignals
from shared.routing.providers import (
    LOCAL_PROVIDERS,
    foreign_only_models,
    visible_model_configs,
)
from shared.security.content_filter import ContentFilter
from shared.security.prompt_security import PromptSecurityScanner
from shared.utils.llm_connectors import (
    LLMConnector,
    ProviderClientError,
    ProviderError,
    ProviderRateLimitError,
    ProviderServerError,
    ProviderTimeoutError,
    StreamChunk,
    connector_visible_to,
    local_deployment_of,
)
from shared.utils.metering import MeteringBuffer, MeteringEvent
from shared.utils.metrics import get_proxy_metrics
from shared.utils.request_router import LLMRequestRouter
from shared.utils.token_limiter import TokenLimiter

logger = logging.getLogger(__name__)

# gh-216: MeterStage (and TokenBudgetStage) gate on ctx.user.vkey_id, which
# UserContext never carries -- so both were permanently no-op "dead gates"
# (a silent, undocumented disable). Per the #216 decision, MeterStage is now
# explicitly gated OFF behind this flag (default OFF, non-security -> fails to
# OFF on a flag-store outage) rather than silently no-op'd, so the disable is
# visible in stage_log ("skipped:meter") and reversible from PostHog. The
# underlying vkey_id wiring fix is deliberately deferred (still #216);
# TokenBudgetStage shares the same root cause and is left as-is for now.
METERING_FLAG = "waddleai.metering"


async def _resolve_flag(
    features: Any, flag_key: str, distinct_id: str | None, *, default: bool = False
) -> bool:
    """Resolve a feature flag off the event loop (release-audit-2026-09-23, ops O7).

    Production ``features`` is
    :class:`proxy.apps.proxy_server.feature_flag_cache.FeatureFlagsHelper`, whose
    async ``resolve`` caches last-known values and fails CLOSED for security
    flags on a flag-store outage. Test / other ``features`` stubs expose only a
    synchronous ``is_feature_enabled`` -- that call is still moved off the loop
    via a worker thread rather than blocking the request coroutine. A ``None``
    ``features`` resolves to ``default``.
    """
    if features is None:
        return default
    resolve = getattr(features, "resolve", None)
    if resolve is not None and inspect.iscoroutinefunction(resolve):
        return bool(await resolve(flag_key, distinct_id, default=default))
    # distinct_id as a keyword mirrors the pre-existing call convention that
    # sync ``features`` stubs (``def is_feature_enabled(flag, **kw)``) expect.
    return bool(
        await asyncio.to_thread(features.is_feature_enabled, flag_key, distinct_id=distinct_id)
    )


async def settle_shielded(coro: Awaitable[Any]) -> Any:
    """Run a money-path settlement to COMPLETION even if the awaiting task is cancelled.

    The settlement runs as its own task behind ``asyncio.shield``; every cancellation that lands
    while it runs (including repeated ones) is deferred and re-raised only once it has finished,
    so a client disconnect can never abandon a charge or refund half-done.
    """
    task = asyncio.ensure_future(coro)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            if task.cancelled():
                raise
            cancelled = exc
    if cancelled is not None:
        if not task.cancelled():
            task.exception()  # mark retrieved; the cancellation takes precedence
        raise cancelled
    return task.result()


@dataclass(slots=True)
class PipelineContext:
    """Request context threaded through pipeline stages."""

    user: Any
    body: dict
    model: str | None = None
    messages: list = field(default_factory=list)
    prompt_text: str = ""
    response_text: str = ""
    usage: dict | None = None
    blocked: bool = False
    block_reason: str | None = None
    status_code: int = 200
    stream: bool = False
    stage_log: list[str] = field(default_factory=list)
    # Set by the dispatch stage; feeds the gen_ai.* span attributes (§15.3) and
    # lets routing report the actually-served model rather than the requested one.
    provider: str | None = None
    # Connector type (openai/anthropic/...) of the chosen link; ``provider`` is the link NAME.
    # Lets billing fall back to type-keyed conversion rates (gh-337).
    provider_type: str | None = None
    requested_model: str | None = None
    # Connector name chosen by a prefer-local rule (RouteDecision.destination); DispatchStage
    # passes it to select_provider, which honours it only from the org-visible routable set.
    destination: str | None = None
    finish_reason: str | None = None
    # Stashed by TokenBudgetStage for MeterStage to reconcile
    reservation_id: str | None = None
    # --- Pooled quota (elastic quota spec §6, D7) ---
    # Set by QuotaStage on admit; _finalize reconciles then clears both. `quota_release` is an
    # async closure ProxyPipeline awaits when a later stage blocks/raises so the reserved
    # credits are refunded immediately (a TTL on the record alone would not refund counters).
    quota_reservation: Any | None = None
    quota_release: Callable[[], Awaitable[None]] | None = None
    # --- CacheStage (spec §6) ---
    # Which client-facing wire format this request/response uses -- part of
    # the cache key (see shared.cache.response_cache module docstring) so an
    # OpenAI- and Anthropic-shaped request for "the same" underlying call
    # never share a cache entry. Set by the route handler in main.py.
    response_format: str = "openai"
    cache_hit: bool = False
    # exact|semantic|miss -- upstream cache status is reported separately (see main.py).
    cache_status: str = "miss"
    tokens_saved: int = 0
    cache_write_back: Callable[[dict, dict], Awaitable[None]] | None = None
    # Set by CacheStage.annotate_miss() from shared.cache.affinity; consumed
    # by DispatchStage's router.select_provider(preferred_backend=...).
    preferred_backend: str | None = None
    # Synthetic SSE replay iterator (shared.cache.replay) on a streaming
    # cache hit. Populating a live chunked HTTP response from this remains a
    # main.py-level gap shared with the (also not yet implemented) streaming
    # miss path -- see shared.cache.response_cache module docstring.
    stream_iter: Any | None = None
    # §6A memory layers (proxy/apps/proxy_server/pipeline/memory_stages.py):
    # X-WaddleAI-Session header, plumbed in by the endpoint handler; conversation/
    # scratchpad identity is keyed off this, never off unauthenticated request state.
    session_id: str | None = None
    # Additive-only accounting surfaced as the `usage.waddleai` response object
    # (§6A.5): {summarized, tokens_elided, tokens_saved, scratchpad_substitutions}.
    usage_meta: dict[str, Any] = field(default_factory=dict)
    # --- RoutingStage (spec §7) ---
    # Set by SecurityInStage when input PII/sensitive content was detected
    # (redacted or not); consumed by RoutingStage's sensitivity clamp (§7.3).
    pii_detected: bool = False
    # Set by RoutingStage (§7): the policy-sorted qualified candidate chain,
    # excluding the chosen ctx.model, consumed by DispatchStage for failover.
    fallback_chain: list[str] = field(default_factory=list)
    # Set by RoutingStage when an alias/escalation/capability-veto redirect
    # occurred; surfaced to the client as usage.waddleai.routed_from (§7.6).
    routed_from: dict | None = None
    # Read by RoutingStage stage-0 cascade (§7.2): the X-WaddleAI-Tool-Type
    # header value, threaded through by the caller (main.py) at ctx
    # construction time rather than read from quart.request inside the
    # stage, so RoutingStage stays unit-testable without a request context.
    explicit_tool_type_hint: str | None = None
    # Read by RoutingStage escalation trigger 4 (§7.3): X-WaddleAI-Escalate
    # or an "auto:high"/"auto:low" model suffix, same threading rationale.
    escalate_hint: str | None = None
    # Security v2 (§8) bookkeeping -- only ever populated when
    # waddleai.security_v2 is enabled; None under v1 (flag-off byte-identical).
    security_degraded: bool = False
    upstream_mapping_id: str | None = None


class Stage(ABC):
    """Base class for pipeline stages."""

    def __init__(self, name: str, flag: str | None = None) -> None:
        """Initialize a stage.

        Args:
            name: Stage name (e.g., 'auth', 'dispatch')
            flag: Optional feature flag to gate this stage (None = always run)

        """
        self.name = name
        self.flag = flag

    @abstractmethod
    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Execute stage logic.

        Args:
            ctx: Pipeline context

        Returns:
            Updated context (or blocked context if gated)

        """
        raise NotImplementedError


class ProxyPipeline:
    """Orchestrates stage execution with short-circuit and tracing."""

    def __init__(self, stages: list[Stage], features: Any) -> None:
        """Initialize pipeline.

        Args:
            stages: List of Stage instances in execution order
            features: Feature flag helper with is_feature_enabled(flag_key, distinct_id=...) method

        """
        self.stages = stages
        self.features = features
        self.tracer = get_tracer("waddleai-proxy-pipeline")

    async def run(self, ctx: PipelineContext) -> PipelineContext:
        """Execute all stages in order, short-circuiting if ctx.blocked is set.

        Stage-log is updated with:
        - 'ran:{stage_name}' if stage executed
        - 'skipped:{stage_name}' if flag was disabled
        - 'short-circuit:{stage_name}' if previous stage blocked

        Args:
            ctx: Pipeline context

        Returns:
            Final context after all stages (or short-circuit point)

        """
        with self.tracer.start_as_current_span("pipeline"):
            for stage in self.stages:
                ctx = await self._run_stage(ctx, stage)
        return ctx

    async def run_until(self, ctx: PipelineContext, stage_name: str) -> PipelineContext:
        """Run stages strictly before ``stage_name`` (exclusive) -- otherwise matches :meth:`run`.

        Used by the true-SSE streaming path (``proxy_server.streaming``) to
        pause the pipeline immediately before ``"dispatch"`` -- auth,
        token_budget, security_in, cache, and routing all still run exactly
        as :meth:`run` would, but the caller then drives
        ``DispatchStage.stream_dispatch`` directly instead of letting
        ``DispatchStage.__call__`` buffer the whole upstream response.
        """
        with self.tracer.start_as_current_span("pipeline_head"):
            for stage in self.stages:
                if stage.name == stage_name:
                    break
                ctx = await self._run_stage(ctx, stage)
        return ctx

    async def run_after(self, ctx: PipelineContext, stage_name: str) -> PipelineContext:
        """Run every stage strictly after ``stage_name`` (exclusive), same semantics as :meth:`run`.

        Complements :meth:`run_until`: once a true-SSE stream has finished
        (or a streaming cache hit, which never calls
        ``DispatchStage.stream_dispatch`` at all), the caller resumes the
        pipeline from the stage right after ``stage_name`` so security_out
        (PII/sensitive-content filtering) and meter (billing) still run on
        the now-fully-accumulated ``ctx.response_text``/``ctx.usage`` --
        honoring the same cheapest-first stage order as a non-streaming
        request, just with the dispatch step itself driven out-of-band.
        """
        found = False
        if ctx.blocked:
            # Streaming blocks/errors set ctx.blocked outside _run_stage; refund before the
            # short-circuit loop so the reservation is not left to the sweeper.
            await self._release_quota(ctx)
        with self.tracer.start_as_current_span("pipeline_tail"):
            for stage in self.stages:
                if not found:
                    if stage.name == stage_name:
                        found = True
                    continue
                ctx = await self._run_stage(ctx, stage)
        return ctx

    async def _run_stage(self, ctx: PipelineContext, stage: Stage) -> PipelineContext:
        """Run one stage: flag-gating, short-circuit, tracing.

        Shared by :meth:`run`, :meth:`run_until`, and :meth:`run_after`.
        """
        # Check if stage is flag-gated
        if stage.flag is not None:
            # Extract distinct_id from user if available
            distinct_id = None
            if hasattr(ctx.user, "id"):
                distinct_id = str(ctx.user.id)

            is_enabled = await _resolve_flag(
                self.features,
                stage.flag,
                distinct_id,
            )
            if not is_enabled:
                ctx.stage_log.append(f"skipped:{stage.name}")
                return ctx

        # Short-circuit if previous stage blocked
        if ctx.blocked:
            await self._release_quota(ctx)
            ctx.stage_log.append(f"short-circuit:{stage.name}")
            return ctx

        # Execute stage with tracing
        with self.tracer.start_as_current_span(stage.name) as span:
            try:
                ctx = await stage(ctx)
                ctx.stage_log.append(f"ran:{stage.name}")
                if stage.name == "dispatch":
                    self._set_genai_attributes(span, ctx)
            except Exception as e:
                logger.error(f"Stage {stage.name} failed: {e}", exc_info=True)
                span.set_attribute("error", True)
                span.set_attribute("error.message", str(e))
                await self._release_quota(ctx)
                # Don't block the pipeline on stage errors; let them propagate
                raise

        if ctx.blocked:
            await self._release_quota(ctx)
        return ctx

    @staticmethod
    async def _release_quota(ctx: PipelineContext) -> None:
        """Refund a held quota reservation once; a failing refund is logged, never raised."""
        release = ctx.quota_release
        if release is None:
            return
        ctx.quota_release = None
        ctx.quota_reservation = None
        try:
            await settle_shielded(release())
        except Exception as exc:  # noqa: BLE001 -- never fail the response over a failed settlement
            logger.error("quota release failed: %s: %s", type(exc).__name__, exc)

    @staticmethod
    def _set_genai_attributes(span: Any, ctx: PipelineContext) -> None:
        """Attach GenAI semantic-convention attributes to the dispatch span.

        Only model identifiers and token counts — never prompt or completion
        content, credentials, or PII (spec §15.3). Emitted names follow the
        OpenTelemetry GenAI conventions, which are still Development status
        upstream, so treat them as subject to change.
        """
        provider = getattr(ctx, "provider", None)
        if provider:
            span.set_attribute("gen_ai.system", provider)

        requested_model = getattr(ctx, "requested_model", None) or ctx.model
        if requested_model:
            span.set_attribute("gen_ai.request.model", requested_model)
        if ctx.model:
            span.set_attribute("gen_ai.response.model", ctx.model)

        usage = ctx.usage or {}
        if usage.get("input_tokens") is not None:
            span.set_attribute("gen_ai.usage.input_tokens", int(usage["input_tokens"]))
        if usage.get("output_tokens") is not None:
            span.set_attribute("gen_ai.usage.output_tokens", int(usage["output_tokens"]))

        finish_reason = getattr(ctx, "finish_reason", None)
        if finish_reason:
            span.set_attribute("gen_ai.response.finish_reason", finish_reason)


class AuthStage(Stage):
    """Authenticate user and validate tenant/organization context."""

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Validate that ctx.user is present with valid organization/tenant.

        Middleware already authenticated the user; this stage ensures a valid
        organizational context exists for multi-tenant isolation.
        """
        # User must be present
        if ctx.user is None:
            ctx.blocked = True
            ctx.status_code = 401
            ctx.block_reason = "unauthenticated"
            logger.warning("Auth failed: user is None")
            return ctx

        # User must have an organization/tenant ID
        # Support both tenant_id (generic) and organization_id (WaddleAI UserContext)
        tenant_id = getattr(ctx.user, "tenant_id", None) or getattr(
            ctx.user, "organization_id", None
        )
        if not tenant_id:
            ctx.blocked = True
            ctx.status_code = 403
            ctx.block_reason = "missing_organization"
            user_id = getattr(ctx.user, "id", None) or getattr(ctx.user, "user_id", "?")
            logger.warning(f"Auth failed: user {user_id} has no tenant_id/organization_id")
            return ctx

        user_id = getattr(ctx.user, "id", None) or getattr(ctx.user, "user_id", "?")
        logger.debug(f"Auth: user={user_id} tenant={tenant_id}")
        return ctx


class TokenBudgetStage(Stage):
    """Check TPM and monthly token/USD budgets."""

    def __init__(
        self, name: str, token_limiter: TokenLimiter, features: Any, flag: str | None = None
    ) -> None:
        """Initialize TokenBudgetStage.

        Args:
            name: Stage name
            token_limiter: TokenLimiter instance for budget enforcement
            features: Feature flag helper
            flag: Optional feature flag to gate this stage

        """
        super().__init__(name, flag)
        self.token_limiter = token_limiter
        self.features = features

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Reserve tokens from budget via TokenLimiter.

        Estimates input tokens, calls reserve, and stashes reservation_id
        for MeterStage to reconcile with actual usage. Sets ctx.blocked if
        budget exceeded (tpm, monthly tokens, or monthly usd).
        """
        if not ctx.user or not hasattr(ctx.user, "vkey_id"):
            logger.debug("TokenBudgetStage: skipping (no vkey_id)")
            return ctx

        vkey_id = ctx.user.vkey_id
        estimated_input, estimated_output = estimate_io_tokens(ctx.messages)
        total_estimated = estimated_input + estimated_output

        # Get limits for this key (mock scenario; in production fetch from DB/config)
        limits = getattr(ctx.user, "limits", None)
        if not limits:
            logger.debug("TokenBudgetStage: no limits configured for vkey %s", vkey_id)
            return ctx

        # Reserve tokens atomically
        decision = await self.token_limiter.reserve(
            vkey_id=vkey_id,
            estimated_tokens=total_estimated,
            estimated_usd=0.0,  # USD estimate would come from model pricing
            limits=limits,
        )

        if not decision.allowed:
            ctx.blocked = True
            ctx.status_code = 429
            ctx.block_reason = decision.reason
            logger.warning(
                "TokenBudgetStage: quota exceeded for vkey %s: %s", vkey_id, decision.reason
            )
            return ctx

        # Stash reservation ID for reconciliation in MeterStage
        ctx.reservation_id = decision.reservation_id
        logger.debug(
            "TokenBudgetStage: reserved %d tokens for vkey %s (resv=%s)",
            total_estimated,
            vkey_id,
            decision.reservation_id,
        )
        return ctx


class SecurityInStage(Stage):
    """Scan input prompts for injection/jailbreak threats and PII/PCI."""

    def __init__(
        self,
        name: str,
        scanner: PromptSecurityScanner,
        content_filter: ContentFilter,
        flag: str | None = None,
        policy_resolver: Any = None,
        policy_engine: Any = None,
        intent_classifier: Any = None,
        bypass_resolver: Any = None,
        features: Any = None,
    ) -> None:
        """Initialize SecurityInStage.

        Args:
            name: Stage name
            scanner: PromptSecurityScanner instance
            content_filter: ContentFilter instance
            flag: Optional feature flag to gate this stage
            policy_resolver: Optional §8.1 PolicyResolver (security_v2 only)
            policy_engine: Optional §8.2 SecurityPolicyEngine (security_v2 only)
            intent_classifier: Optional §8.3 IntentClassifier (security_v2 only)
            bypass_resolver: Optional §8.6 BypassResolver (security_v2 only)
            features: Feature flag helper; when policy_engine is also set,
                gates the security_v2 code path internally (this stage
                always runs -- flag-off falls through to v1 below unchanged)

        """
        super().__init__(name, flag)
        self.scanner = scanner
        self.content_filter = content_filter
        self.policy_resolver = policy_resolver
        self.policy_engine = policy_engine
        self.intent_classifier = intent_classifier
        self.bypass_resolver = bypass_resolver
        self.features = features

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Scan messages for threats and PII, in order of fail-fast.

        1. PromptSecurityScanner: checks for injection/jailbreak/data-extraction attacks
           (BLOCKS immediately on detection — fail fast)
        2. ContentFilter.filter_input: redacts PII/PCI from messages
           (updated messages are written back to ctx.messages)

        Returns blocked context if threat detected, otherwise filtered context.

        When `waddleai.security_v2` is enabled AND this stage was built with
        the v2 collaborators (policy_engine etc.), delegates to
        `_call_v2()` instead -- flag-off (the default) always takes this
        v1 path unchanged, byte-identical to pre-security-v2 behavior.
        """
        if not ctx.messages:
            return ctx

        if self.policy_engine is not None and self.features is not None:
            org_id = getattr(ctx.user, "tenant_id", None) or getattr(
                ctx.user, "organization_id", None
            )
            if await _resolve_flag(self.features, "waddleai.security_v2", str(org_id)):
                return await self._call_v2(ctx, org_id)

        # STEP 1: Prompt security scan (fail fast on injection attacks)
        # Support both id (generic) and user_id (WaddleAI UserContext)
        user_id = getattr(ctx.user, "id", None) or getattr(ctx.user, "user_id", None)
        api_key_id = getattr(ctx.user, "api_key_id", None)
        ip_address = None  # Would come from request context

        threats, _ = self.scanner.scan_messages(
            ctx.messages,
            user_id=user_id,
            api_key_id=api_key_id,
            ip_address=ip_address,
        )

        if self.scanner.should_block(threats):
            ctx.blocked = True
            ctx.status_code = 400
            ctx.block_reason = "prompt_injection_detected"
            logger.warning("SecurityInStage: prompt injection blocked for user %s", user_id)
            return ctx

        # STEP 2: Content filter for PII/PCI redaction (only if no injection detected)
        # Process each message and update with filtered version
        # Support both tenant_id (generic) and organization_id (WaddleAI UserContext)
        org_id = getattr(ctx.user, "tenant_id", None) or getattr(ctx.user, "organization_id", None)
        filtered_messages = []
        pii_detected = False
        for msg in ctx.messages:
            content = msg.get("content", "")
            filter_result = await self.content_filter.filter_input(
                text=content,
                user_id=user_id,
                org_id=org_id,
                ip=ip_address,
            )

            if not filter_result.allowed:
                ctx.blocked = True
                ctx.status_code = 400
                ctx.block_reason = "pii_detected"
                logger.warning("SecurityInStage: PII detected in message for user %s", user_id)
                return ctx

            # Any violation (even a redacted, allowed one) flags the request
            # for RoutingStage's sensitivity clamp (§7.3) -- distinct from
            # ctx.blocked, which only fires on a hard block above.
            if filter_result.violations:
                pii_detected = True

            # Update message with filtered (redacted) content
            filtered_messages.append({**msg, "content": filter_result.filtered_text})

        ctx.messages = filtered_messages
        ctx.pii_detected = pii_detected
        logger.debug("SecurityInStage: scanned %d messages for user %s", len(ctx.messages), user_id)
        return ctx

    async def _call_v2(self, ctx: PipelineContext, org_id: Any) -> PipelineContext:
        """Security v2 (§8) input path: resolve -> bypass -> engine + intent classifier.

        Bypass `skip` mode short-circuits enforcement entirely (tiers don't
        run); `shadow` still runs the full evaluation below but never blocks
        or redacts, matching §8.6.
        """
        from shared.security.intent_classifier import IntentResult

        user_id = getattr(ctx.user, "id", None) or getattr(ctx.user, "user_id", None)
        model = ctx.model
        bypass = None
        if self.bypass_resolver is not None:
            bypass = await self.bypass_resolver.resolve(ctx.user)

        filtered_messages = []
        for msg in ctx.messages:
            content = msg.get("content", "")
            resolved = await self.policy_resolver.resolve(
                org_id, model, tool_name=None, direction="input"
            )

            if bypass is not None and bypass.active and bypass.mode == "skip":
                ctx.security_degraded = False
                filtered_messages.append(msg)
                continue

            verdict = await self.policy_engine.evaluate(content, "input", resolved, ctx.user)
            intent_result = IntentResult(action="allow")
            if self.intent_classifier is not None and resolved.intent_classifier_enabled:
                intent_result = await self.intent_classifier.classify(
                    ctx.messages, "", resolved, ctx.user
                )

            shadowed = bypass is not None and bypass.active and bypass.mode == "shadow"
            final_action = verdict.action
            if intent_result.action == "block":
                final_action = "block"
            elif intent_result.action == "flag" and final_action == "allow":
                final_action = "flag"

            if verdict.degraded or intent_result.degraded:
                ctx.security_degraded = True

            if final_action == "block" and not shadowed:
                ctx.blocked = True
                ctx.status_code = 400
                ctx.block_reason = "security_v2_blocked"
                logger.warning(
                    "SecurityInStage(v2): blocked for user %s (degraded=%s)",
                    user_id,
                    ctx.security_degraded,
                )
                return ctx

            new_content = verdict.filtered_text if not shadowed else content
            filtered_messages.append({**msg, "content": new_content})

        ctx.messages = filtered_messages
        logger.debug(
            "SecurityInStage(v2): scanned %d messages for user %s", len(ctx.messages), user_id
        )
        return ctx


# §8.7 destination classification for DispatchStage's upstream-filter gate:
# providers that leave the deployment ("commercial") vs. ones that never do.
_COMMERCIAL_PROVIDERS = frozenset({"openai", "anthropic", "google", "azure", "bedrock", "gemini"})


class CacheStage(Stage):
    """Response cache lookup (spec §6) -- stage 4, after security_in, before dispatch.

    Flag-gated on ``waddleai.response_cache`` (default OFF via
    ``ProxyPipeline.run``'s flag handling -- when off, this stage's
    ``__call__`` never runs and it makes zero Valkey/Postgres calls).
    """

    def __init__(
        self, name: str, response_cache: ResponseCache, flag: str | None = RESPONSE_CACHE_FLAG
    ) -> None:
        """Initialize CacheStage.

        Args:
            name: Stage name
            response_cache: ResponseCache facade (exact/semantic/upstream orchestration)
            flag: Feature flag gating this stage; defaults to RESPONSE_CACHE_FLAG

        """
        super().__init__(name, flag)
        self.response_cache = response_cache

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Look up the cache and populate ctx from a hit, short-circuiting dispatch.

        On a miss, stashes a write-back closure for the route handler to
        invoke after SecurityOutStage passes.
        """
        metrics = get_proxy_metrics()
        result = await self.response_cache.lookup(ctx)

        if result.status in ("exact", "semantic") and result.cached is not None:
            metrics.record_cache_lookup(layer=result.status, result="hit")
            cached = result.cached
            text, finish_reason = _extract_cached_text(cached.response, ctx.response_format)
            ctx.response_text = text
            ctx.finish_reason = finish_reason
            ctx.usage = cached.response.get("usage") or {}
            ctx.provider = "cache"
            ctx.cache_hit = True
            ctx.cache_status = result.status
            ctx.tokens_saved = _cached_total_tokens(cached.response.get("usage") or {})
            metrics.record_cache_tokens_saved(layer=result.status, tokens=ctx.tokens_saved)
            if ctx.stream:
                from shared.cache.replay import replay_anthropic_sse, replay_openai_sse

                ctx.stream_iter = (
                    replay_anthropic_sse(cached)
                    if ctx.response_format == "anthropic"
                    else replay_openai_sse(cached)
                )
            logger.debug(
                "CacheStage: %s hit for user org=%s model=%s",
                result.status,
                getattr(ctx.user, "organization_id", None) or getattr(ctx.user, "tenant_id", None),
                ctx.model,
            )
            return ctx

        metrics.record_cache_lookup(layer="exact", result="miss")
        ctx.cache_status = "miss"
        ctx.cache_write_back = result.write_back
        await self.response_cache.annotate_miss(ctx)
        return ctx


def _extract_cached_text(response: dict, response_format: str) -> tuple:
    """Extract (text, finish_reason) from a cached full response body by wire format."""
    if response_format == "anthropic":
        content = response.get("content") or [{}]
        text = content[0].get("text", "") if content else ""
        return text, response.get("stop_reason")

    choice = (response.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    return message.get("content", ""), choice.get("finish_reason")


def _cached_total_tokens(usage: dict) -> int:
    """Best-effort total token count from either wire format's usage block."""
    if "total_tokens" in usage:
        return int(usage.get("total_tokens") or 0)
    return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)


class RoutingStage(Stage):
    """Stage 5: unified smart routing (spec §7).

    Resolves tool type (explicit/heuristic/classifier cascade), the model
    assignment, capability veto, org policy fallback chain, escalation,
    sensitivity clamp, and budget pressure via RoutingEngine, then sets
    ctx.model/ctx.fallback_chain/ctx.routed_from for DispatchStage. Flag-gated
    (waddleai.smart_routing) -- when off, this stage is skipped entirely by
    ProxyPipeline.run() and ctx.model is left exactly as determine_target_model
    set it (§14.2 flag-off byte-identical proof).
    """

    def __init__(
        self,
        name: str,
        engine: RoutingEngine,
        db: Any,
        rules: list[HeuristicRule] | None = None,
        flag: str | None = None,
        placement: Any = None,
        backends_provider: Callable[[int], Awaitable[list[Any]]] | None = None,
    ) -> None:
        """Initialize RoutingStage.

        Args:
            name: Stage name
            engine: RoutingEngine facade composing the full §7 decision
            db: penguin-dal DB instance exposing model_configs (candidate offers)
            rules: Org routing_rules_v2 rows for the stage-1 heuristic cascade
            flag: Optional feature flag to gate this stage
            placement: Optional ``shared.fleet.placement.PlacementEngine``
                (spec §10.4). When given together with ``backends_provider``,
                local offers are annotated against live fleet endpoint state
                before RoutingEngine sees them (see
                ``shared.routing.offers`` module docstring). Omitted
                (the default), behavior is byte-identical to before fleet
                placement existed.
            backends_provider: Async ``org_id -> list[InferenceFleetBackend]``
                resolver (e.g. ``shared.fleet.registry.build_backends_for_org``
                bound to this service's db), consulted only when
                ``placement`` is also given.

        """
        super().__init__(name, flag)
        self.engine = engine
        self.db = db
        self.rules = rules or []
        self.placement = placement
        self.backends_provider = backends_provider

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Run the RoutingEngine and apply its decision to ctx.

        Never blocks the request on routing ambiguity -- RoutingEngine
        always returns a usable model, falling back to ctx.model unchanged
        if something goes wrong loading candidate offers.
        """
        org_id_raw = getattr(ctx.user, "tenant_id", None) or getattr(
            ctx.user, "organization_id", None
        )
        try:
            org_id = int(org_id_raw) if org_id_raw is not None else 0
        except (TypeError, ValueError):
            org_id = 0

        explicit = explicit_tool_type(header_value=ctx.explicit_tool_type_hint, model=ctx.model)
        signals = RequestSignals(model=ctx.model or "")

        try:
            offers = await self._load_offers(org_id)
        except Exception as exc:  # pragma: no cover - defensive, DB I/O failure
            logger.warning(
                "RoutingStage: failed to load candidate offers, leaving ctx.model unchanged: %s",
                exc,
            )
            return ctx

        request_id = getattr(ctx.user, "request_id", None) or f"{id(ctx):x}"
        routing_input = RoutingInput(
            org_id=org_id,
            request_id=str(request_id),
            body=ctx.body,
            explicit_tool_type=explicit,
            requested_model=ctx.model,
            signals=signals,
            rules=[*self.rules, *await self._load_prefer_local_rules(org_id)],
            offers=offers,
            pii_detected=ctx.pii_detected,
            explicit_escalate_hint=ctx.escalate_hint,
        )

        try:
            decision = await self.engine.decide(routing_input)
        except Exception as exc:  # pragma: no cover - defensive, routing must never break dispatch
            logger.error(
                "RoutingStage: decide() failed, leaving ctx.model unchanged: %s", exc, exc_info=True
            )
            return ctx

        ctx.model = decision.model
        ctx.fallback_chain = decision.fallback_chain
        ctx.routed_from = decision.routed_from
        ctx.destination = decision.destination
        return ctx

    async def _load_prefer_local_rules(self, org_id: int) -> list[HeuristicRule]:
        """The org's enabled prefer-local rules (``action.route``) from ``routing_rules_v2``.

        Only route-action rows are loaded: plain tool-type heuristic rules were never fed to
        the engine here and stay that way. A load failure is logged and yields no rules (the
        request routes as if no prefer-local rule existed); it never breaks dispatch.
        """
        db = self.db
        if not org_id or not hasattr(db, "routing_rules_v2"):
            return []

        def _select() -> list[Any]:
            table = db.routing_rules_v2
            return list(
                db((table.enabled == True) & (table.organization_id == org_id)).select()  # noqa: E712
            )

        try:
            rows = await asyncio.to_thread(_select)
        except Exception as exc:  # noqa: BLE001 -- rule loading must never break routing
            logger.warning("RoutingStage: prefer-local rule load failed: %s", exc)
            return []
        rules: list[HeuristicRule] = []
        for row in rows:
            action = getattr(row, "action", None)
            match = getattr(row, "match", None)
            if isinstance(action, dict) and "route" in action and isinstance(match, dict):
                rules.append(
                    HeuristicRule(
                        priority=int(getattr(row, "priority", 100)),
                        match=match,
                        action=action,
                        name=str(getattr(row, "name", "")),
                    )
                )
        return rules

    async def _load_offers(self, org_id: int | None = None) -> list[ModelOffer]:
        """Build the candidate ModelOffer universe from model_configs (penguin-dal).

        Interim capability source until migration 008 (model_registry) lands
        -- location is inferred from preferred_providers, cost from the mean
        of the per-provider cost_per_token map.

        ``org_id`` is optional (defaults to ``None``, preserving the
        zero-arg call signature every pre-fleet caller/test uses) and is
        only consulted when both ``self.placement`` and
        ``self.backends_provider`` are set -- see ``__init__``. When wired,
        local offers are annotated against live fleet endpoint state (spec
        §10.4) before being returned; a failure to do so is logged and the
        un-annotated offers are returned rather than breaking routing.
        """
        rows = await asyncio.to_thread(
            lambda: self.db(self.db.model_configs.enabled == True).select()  # noqa: E712
        )
        hidden = await foreign_only_models(self.db, org_id) if org_id is not None else set()
        offers: list[ModelOffer] = []
        for row in visible_model_configs(list(rows), org_id):
            if row.model_name in hidden:
                continue
            providers = row.preferred_providers or []
            is_local = any(p in LOCAL_PROVIDERS for p in providers)
            location = "local" if is_local else "commercial"
            costs = list((row.cost_per_token or {}).values())
            avg_cost = sum(costs) / len(costs) if costs else 0.0
            capabilities = row.capabilities or []
            offers.append(
                ModelOffer(
                    model_name=row.model_name,
                    context_window=row.context_length or 4096,
                    cost_per_token=avg_cost,
                    location=location,
                    supports_tools=True,
                    supports_vision="vision" in capabilities,
                )
            )

        if self.placement is not None and self.backends_provider is not None and org_id is not None:
            try:
                backends = await self.backends_provider(org_id)
                offers = await self.placement.annotate_offers(offers, backends)
            except Exception as exc:  # pragma: no cover - defensive, fleet I/O failure
                logger.warning(
                    "RoutingStage: fleet placement annotation failed, offers unannotated: %s", exc
                )

        return offers


class DispatchStage(Stage):
    """Call upstream LLM provider and capture response."""

    def __init__(
        self,
        name: str,
        router: LLMRequestRouter,
        connectors: dict[str, LLMConnector],
        flag: str | None = None,
        upstream_filter: Any = None,
        policy_resolver: Any = None,
        features: Any = None,
        local_rate_guard: Callable[[int | None, int | None], bool] | None = None,
    ) -> None:
        """Initialize DispatchStage.

        Args:
            name: Stage name
            router: LLMRequestRouter for provider selection
            connectors: Dict mapping provider name to LLMConnector instance
            flag: Optional feature flag to gate this stage
            local_rate_guard: ``(kind, deployment_id) -> bool``; False refuses a local
                deployment that has no virtual rate (fail closed, AM27)
            upstream_filter: Optional §8.7 UpstreamFilter (security_v2 only)
            policy_resolver: Optional §8.1 PolicyResolver (security_v2 only)
            features: Feature flag helper; when upstream_filter is also
                set, gates the security_v2 pre-dispatch redaction/
                pseudonymize step internally (flag-off = v1 dispatch
                unchanged, no upstream transform, no Valkey map)

        """
        super().__init__(name, flag)
        self.router = router
        self.connectors = connectors
        self.upstream_filter = upstream_filter
        self.policy_resolver = policy_resolver
        self.features = features
        self.local_rate_guard = local_rate_guard

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Route to provider and dispatch request, fully buffering a streamed response.

        1. Select provider via router
        2. Call connector (streaming or non-streaming based on ctx.stream)
        3. Accumulate response and usage
        4. Map provider errors to HTTP status codes
        5. Populate ctx.response_text, ctx.usage, ctx.provider, ctx.model, ctx.finish_reason

        Non-retryable errors (4xx) and retries-exhausted errors (502/503) set ctx.blocked.

        Skipped entirely on a cache hit (ctx.cache_hit, set by CacheStage) --
        ctx.response_text/usage/finish_reason/provider are already populated
        from the cache, so no provider call happens.

        This is the **legacy, fully-buffered** path for ``ctx.stream`` -- it
        still accumulates the whole upstream response before returning, same
        as before true SSE streaming existed. It remains the only path for
        non-streaming requests, and is also what the
        ``waddleai.disable-sse-streaming`` kill-switch falls back to for
        ``stream: true`` requests (route handler in main.py). Real-time SSE
        callers use :meth:`stream_dispatch` instead, which shares
        :meth:`_prepare_dispatch` and :meth:`_record_dispatch_error` with this
        method so both paths select providers and map errors identically.
        """
        if ctx.cache_hit:
            return ctx

        if not ctx.messages:
            ctx.blocked = True
            ctx.status_code = 400
            ctx.block_reason = "no_messages"
            return ctx

        prepared = await self._prepare_dispatch(ctx)
        if prepared is None:
            return ctx
        provider, target_model, connector = prepared

        try:
            if ctx.stream:
                # Streaming: accumulate chunks
                ctx.response_text = ""
                usage: dict[str, Any] | None = None
                # NOTE: shared.utils.llm_connectors.LLMConnector intentionally
                # declares stream_chat_completion as a plain (non-async)
                # abstractmethod because every concrete connector implements it as
                # an async-generator function; calling it returns the AsyncIterator
                # directly (see that class's docstring). mypy's override checker
                # doesn't special-case this, so it reports the abstract
                # declaration's static type as a Coroutine here. No `await`
                # belongs on this call -- adding one would break at runtime
                # (async generators aren't awaitable).
                async for chunk in connector.stream_chat_completion(  # type: ignore[attr-defined]
                    ctx.messages, model=target_model, **self._dispatch_kwargs(ctx)
                ):
                    ctx.response_text += chunk.delta
                    if chunk.done and chunk.usage:
                        usage = chunk.usage
                if usage:
                    ctx.usage = usage
                    ctx.finish_reason = usage.get("finish_reason", "stop")
            else:
                # Non-streaming: single call
                response_text, usage_info = await connector.chat_completion(
                    ctx.messages, model=target_model, **self._dispatch_kwargs(ctx)
                )
                ctx.response_text = response_text
                ctx.usage = usage_info
                ctx.finish_reason = usage_info.get("finish_reason", "stop")

            await self._depseudonymize(ctx)

            logger.debug(
                "DispatchStage: dispatched to %s/%s (tokens: in=%s, out=%s)",
                provider,
                target_model,
                ctx.usage.get("input_tokens") if ctx.usage else "?",
                ctx.usage.get("output_tokens") if ctx.usage else "?",
            )

        except Exception as e:
            self._record_dispatch_error(ctx, provider, e)

        return ctx

    async def stream_dispatch(self, ctx: PipelineContext) -> AsyncGenerator[StreamChunk]:
        """Yield upstream ``StreamChunk``s as they arrive, for true SSE streaming.

        Mirrors :meth:`__call__`'s streaming branch -- same provider
        selection (:meth:`_prepare_dispatch`) and the same error-to-HTTP-
        status mapping (:meth:`_record_dispatch_error`) -- but yields each
        chunk to the caller (``proxy_server.streaming``) immediately instead
        of silently accumulating it, so the client sees text as the upstream
        provider produces it. ``ctx.response_text``/``ctx.usage``/
        ``ctx.finish_reason``/``ctx.provider``/``ctx.model`` are filled in
        place as chunks arrive, so by the time this generator is exhausted
        ``ctx`` is in the exact same state :meth:`__call__` would have left
        it in -- the caller then runs the remaining pipeline stages
        (security_out, meter) via ``ProxyPipeline.run_after(ctx, "dispatch")``.

        On a dispatch error (including mid-stream, e.g. the upstream
        connection drops partway through), sets ``ctx.blocked`` exactly like
        ``__call__`` and stops yielding -- it does NOT raise, so the
        caller's ``async for`` ends cleanly and must check ``ctx.blocked``
        afterward to decide whether to emit a terminal SSE error event.

        A client disconnect (the caller's consumer closing this generator)
        propagates as ``GeneratorExit``/``CancelledError`` through the
        ``async for`` below and out through ``connector.stream_chat_completion``,
        which is expected to cancel its own upstream HTTP call on close --
        this method does not catch those (``except Exception`` never matches
        ``BaseException`` subclasses), so cancellation is never swallowed.

        Timed and recorded to the same ``record_llm_latency`` histogram the
        non-streaming ``__call__`` path records around ``ProxyPipeline.run()``
        (release-audit-2026-10-02, ops O1-c) -- here the measurement spans
        only the live upstream call itself (from the first byte requested to
        the last chunk or the failure), both success and error, so streaming
        and non-streaming latencies stay directly comparable in one histogram.
        """
        if ctx.cache_hit:
            return

        if not ctx.messages:
            ctx.blocked = True
            ctx.status_code = 400
            ctx.block_reason = "no_messages"
            return

        prepared = await self._prepare_dispatch(ctx)
        if prepared is None:
            return
        provider, target_model, connector = prepared

        ctx.response_text = ""
        usage: dict[str, Any] | None = None
        start = time.time()
        try:
            async for chunk in connector.stream_chat_completion(  # type: ignore[attr-defined]
                ctx.messages, model=target_model, **self._dispatch_kwargs(ctx)
            ):
                ctx.response_text += chunk.delta
                if chunk.done and chunk.usage:
                    usage = chunk.usage
                yield chunk
            if usage:
                ctx.usage = usage
                ctx.finish_reason = usage.get("finish_reason", "stop")
            await self._depseudonymize(ctx)
            get_proxy_metrics().record_llm_latency(
                provider=provider,
                model=target_model,
                status="success",
                duration=time.time() - start,
            )
        except Exception as e:
            self._record_dispatch_error(ctx, provider, e)
            get_proxy_metrics().record_llm_latency(
                provider=provider, model=target_model, status="error", duration=time.time() - start
            )

    @staticmethod
    def _dispatch_kwargs(ctx: PipelineContext) -> dict[str, Any]:
        """Forward the caller's ``max_tokens`` to the connector when supplied.

        Omitted/invalid values are left out so each connector keeps its own
        default (previously every request silently got the 1000 default).
        """
        max_tokens = ctx.body.get("max_tokens") if isinstance(ctx.body, dict) else None
        if isinstance(max_tokens, int) and not isinstance(max_tokens, bool) and max_tokens > 0:
            return {"max_tokens": max_tokens}
        return {}

    async def _prepare_dispatch(self, ctx: PipelineContext) -> tuple[str, str, LLMConnector] | None:
        """Select a provider/model/connector and apply security_v2 upstream filtering.

        Shared by :meth:`__call__` and :meth:`stream_dispatch` so both the
        buffered and true-streaming paths select providers, map
        selection failures, and apply §8.7 upstream filtering identically.
        Sets ``ctx.blocked`` (and returns ``None``) on any selection
        failure; on success sets ``ctx.provider``/``ctx.requested_model``/
        ``ctx.model`` and returns ``(provider, target_model, connector)``.
        """
        # Select provider and target model via the router's public seam, which
        # applies availability filtering (and therefore the circuit breaker,
        # including its half-open probe). Reaching into the private helpers
        # here would let a caller bypass breaker semantics. preferred_backend
        # (spec §6.3 session affinity, set by CacheStage.annotate_miss) is a
        # hint only -- select_provider ignores it for unhealthy/non-Ollama
        # providers, see that method's docstring.
        #
        # ctx.fallback_chain (§7: populated only when RoutingStage ran, i.e.
        # empty when the flag is off) is consulted whenever the primary model
        # has no available provider -- whether select_provider() returned
        # falsy or raised -- this is the chaos-failover path, not a general
        # retry loop; DispatchStage still calls the router exactly once per
        # candidate model.
        request_org_id = getattr(ctx.user, "organization_id", None)
        try:
            model = ctx.model or "gpt-4"
            try:
                extra: dict[str, Any] = {"destination": ctx.destination} if ctx.destination else {}
                selection = self.router.select_provider(
                    model, preferred_backend=ctx.preferred_backend, org_id=request_org_id, **extra
                )
            except Exception as e:
                # A primary-selection failure still leaves the chaos-failover
                # path available -- don't let it short-circuit ctx.fallback_chain.
                logger.warning(
                    "DispatchStage: provider selection for %s failed (%s), trying fallback_chain",
                    model,
                    e,
                )
                selection = None
            if not selection:
                for fallback_model in ctx.fallback_chain:
                    selection = self.router.select_provider(fallback_model, org_id=request_org_id)
                    if selection:
                        model = fallback_model
                        break
            if not selection:
                logger.error("DispatchStage: no available providers for model %s", model)
                ctx.blocked = True
                ctx.status_code = 503
                ctx.block_reason = "no_available_providers"
                return None
            provider, target_model = selection
        except Exception as e:
            logger.error("DispatchStage: provider selection failed: %s", e)
            ctx.blocked = True
            ctx.status_code = 500
            ctx.block_reason = "routing_error"
            return None

        connector = self.connectors.get(provider)
        # Defence in depth (AM3): even a selected name never resolves to another org's link.
        if connector is not None and not connector_visible_to(connector, request_org_id):
            logger.error("DispatchStage: connector %s is not visible to this org", provider)
            connector = None
        if not connector:
            logger.error("DispatchStage: no connector for provider %s", provider)
            ctx.blocked = True
            ctx.status_code = 500
            ctx.block_reason = "no_connector"
            return None

        # AM27: a local deployment with no virtual rate is refused BEFORE any tokens are spent
        # (never billed at the default rate), and counted.
        local = local_deployment_of(connector)
        if local is not None and self.local_rate_guard is not None:
            has_rate = await asyncio.to_thread(self.local_rate_guard, local[0], local[1])
            if not has_rate:
                logger.error("DispatchStage: local deployment %s has no virtual rate", local)
                ctx.blocked = True
                ctx.status_code = 503
                ctx.block_reason = "local_rate_missing"
                return None

        ctx.provider = provider
        # Every billed request passes through here (cache hits never reach dispatch and are
        # never charged by QuotaStage; settle_aborted only charges when ctx.provider is set,
        # which happens on this line). ``provider_type`` is declared on LLMConnector, so read
        # it directly -- no silent getattr default.
        ctx.provider_type = connector.provider_type
        if ctx.provider_type is None:
            logger.warning(
                "DispatchStage: connector %s has no provider_type; billing falls back to the "
                "heuristic conversion rate (no type-keyed default applies)",
                provider,
            )
        ctx.requested_model = ctx.model
        ctx.model = target_model

        if self.upstream_filter is not None and self.features is not None:
            org_id = getattr(ctx.user, "tenant_id", None) or getattr(
                ctx.user, "organization_id", None
            )
            if await _resolve_flag(self.features, "waddleai.security_v2", str(org_id)):
                await self._apply_upstream_filter(ctx, org_id, provider, target_model)

        return provider, target_model, connector

    async def _depseudonymize(self, ctx: PipelineContext) -> None:
        """§8.7: de-pseudonymize ``ctx.response_text`` before it reaches the client.

        Shared by :meth:`__call__` and :meth:`stream_dispatch` -- no-ops
        unless :meth:`_prepare_dispatch` set ``ctx.upstream_mapping_id``
        (security_v2 only). Drops the Valkey map immediately after: it must
        not outlive this request.
        """
        if ctx.upstream_mapping_id and self.upstream_filter is not None:
            ctx.response_text = await self.upstream_filter.depseudonymize(
                ctx.response_text, ctx.upstream_mapping_id
            )
            await self.upstream_filter.cleanup(ctx.upstream_mapping_id)
            ctx.upstream_mapping_id = None

    @staticmethod
    def _record_dispatch_error(ctx: PipelineContext, provider: str, e: Exception) -> None:
        """Map a dispatch-time exception to ``ctx.blocked``/``status_code``/``block_reason``.

        Shared by :meth:`__call__` and :meth:`stream_dispatch` so a buffered
        call and a true-streaming call map the exact same exception types to
        the exact same HTTP status/block_reason.
        """
        if isinstance(e, ProviderClientError):
            # 4xx: not retryable, pass through
            ctx.blocked = True
            ctx.status_code = e.status_code or 400
            ctx.block_reason = f"provider_error_{e.status_code}"
            logger.warning("DispatchStage: provider client error from %s: %s", provider, e)

        elif isinstance(e, (ProviderTimeoutError, ProviderRateLimitError, ProviderServerError)):
            # Retryable errors: already retried by connector, exhausted attempts.
            # Map to appropriate HTTP error.
            if isinstance(e, ProviderRateLimitError):
                ctx.status_code = 429
            elif isinstance(e, ProviderTimeoutError):
                ctx.status_code = 504
            else:
                # Server error (5xx)
                ctx.status_code = 502  # Bad Gateway (provider unreachable)

            ctx.blocked = True
            ctx.block_reason = f"provider_error_{e.status_code}"
            logger.warning(
                "DispatchStage: provider error from %s (retries exhausted): %s", provider, e
            )

        elif isinstance(e, ProviderError):
            # Generic provider error
            ctx.blocked = True
            ctx.status_code = e.status_code or 500
            ctx.block_reason = "provider_error"
            logger.warning("DispatchStage: provider error from %s: %s", provider, e)

        else:
            # Unexpected error
            logger.error("DispatchStage: unexpected error: %s", e, exc_info=True)
            ctx.blocked = True
            ctx.status_code = 500
            ctx.block_reason = "dispatch_error"

    async def _apply_upstream_filter(
        self, ctx: PipelineContext, org_id: Any, provider: str, target_model: str
    ) -> None:
        """§8.7: redact/pseudonymize ctx.messages in place before the connector call.

        Destination-aware via the resolved policy's `applies_to`
        (commercial|all); `provider` is classified against
        `_COMMERCIAL_PROVIDERS` to determine `destination_kind`.
        """
        destination_kind = "commercial" if provider in _COMMERCIAL_PROVIDERS else "local"
        resolved = await self.policy_resolver.resolve(
            org_id, target_model, tool_name=None, direction="input"
        )
        filtered_messages = []
        for msg in ctx.messages:
            result = await self.upstream_filter.apply(
                msg.get("content", ""), resolved, destination_kind, ctx.user
            )
            filtered_messages.append({**msg, "content": result.text})
            if result.mapping_id:
                ctx.upstream_mapping_id = result.mapping_id
        ctx.messages = filtered_messages


class SecurityOutStage(Stage):
    """Filter response output for PII/sensitive data."""

    def __init__(
        self,
        name: str,
        content_filter: ContentFilter,
        flag: str | None = None,
        output_guardrails: Any = None,
        policy_resolver: Any = None,
        features: Any = None,
    ) -> None:
        """Initialize SecurityOutStage.

        Args:
            name: Stage name
            content_filter: ContentFilter instance
            flag: Optional feature flag to gate this stage
            output_guardrails: Optional §8.4 OutputGuardrails (security_v2 only)
            policy_resolver: Optional §8.1 PolicyResolver (security_v2 only)
            features: Feature flag helper; when output_guardrails is also
                set, gates the security_v2 code path internally (this stage
                always runs -- flag-off falls through to v1 below unchanged)

        """
        super().__init__(name, flag)
        self.content_filter = content_filter
        self.output_guardrails = output_guardrails
        self.policy_resolver = policy_resolver
        self.features = features

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Filter LLM response for PII/PCI before returning to user.

        Redacts sensitive data from ctx.response_text. If filter denies the
        response (e.g., contains API keys), sets ctx.blocked.

        When `waddleai.security_v2` is enabled AND this stage was built
        with the v2 collaborators (output_guardrails etc.), delegates to
        `_call_v2()` -- flag-off (the default) always takes the v1 path
        below unchanged.
        """
        if not ctx.response_text:
            return ctx

        if self.output_guardrails is not None and self.features is not None:
            org_id = getattr(ctx.user, "tenant_id", None) or getattr(
                ctx.user, "organization_id", None
            )
            if await _resolve_flag(self.features, "waddleai.security_v2", str(org_id)):
                return await self._call_v2(ctx, org_id)

        # Support both id (generic) and user_id (WaddleAI UserContext)
        user_id = getattr(ctx.user, "id", None) or getattr(ctx.user, "user_id", None)
        # Support both tenant_id (generic) and organization_id (WaddleAI UserContext)
        org_id = getattr(ctx.user, "tenant_id", None) or getattr(ctx.user, "organization_id", None)
        ip_address = None  # Would come from request context

        try:
            filter_result = await self.content_filter.filter_output(
                text=ctx.response_text,
                user_id=user_id,
                org_id=org_id,
                ip=ip_address,
            )
        except (TypeError, AttributeError) as e:
            # Programming error at the call boundary (wrong kwargs, wrong
            # attribute) -- NOT a transient failure. ContentFilter._filter()
            # already fails open internally for genuine runtime/IO errors
            # (network, DB, LLM auditor unreachable), so anything reaching
            # here is a code defect that would otherwise silently disable
            # output PII filtering for every response (see bug: a stale
            # `ip=` kwarg made every call raise TypeError, and this branch
            # used to swallow it identically to a filter timeout). Fail
            # CLOSED and log loudly so this class of bug can never again
            # be indistinguishable from an ordinary fail-open path.
            logger.error(
                "SecurityOutStage: filter_output call is broken (%s: %s) for user %s -- "
                "this is a code defect, not a transient failure; blocking response.",
                type(e).__name__,
                e,
                user_id,
                exc_info=True,
            )
            ctx.blocked = True
            ctx.status_code = 500
            ctx.block_reason = "output_filter_defect"
            return ctx
        except Exception as e:
            logger.error(
                "SecurityOutStage: filter error for user %s: %s", user_id, e, exc_info=True
            )
            # Fail open: don't block the response on genuine runtime/IO
            # errors reaching this far (ContentFilter._filter() already
            # fail-opens internally for the expected transient cases).
            return ctx

        if not filter_result.allowed:
            ctx.blocked = True
            ctx.status_code = 400
            ctx.block_reason = "response_blocked_pii"
            logger.warning("SecurityOutStage: response blocked due to PII for user %s", user_id)
            return ctx

        # Update response with redacted version
        ctx.response_text = filter_result.filtered_text
        logger.debug(
            "SecurityOutStage: filtered output for user %s (violations=%d)",
            user_id,
            len(filter_result.violations),
        )

        return ctx

    async def _call_v2(self, ctx: PipelineContext, org_id: Any) -> PipelineContext:
        """Security v2 (§8.4) output path: resolve -> OutputGuardrails.scan_output.

        Non-streaming only (ctx.response_text is already fully accumulated
        by DispatchStage by the time this stage runs); streaming responses
        use `OutputGuardrails.scan_stream()` directly at the dispatch
        boundary, not through this stage.
        """
        user_id = getattr(ctx.user, "id", None) or getattr(ctx.user, "user_id", None)
        resolved = await self.policy_resolver.resolve(
            org_id, ctx.model, tool_name=None, direction="output"
        )

        try:
            verdict = await self.output_guardrails.scan_output(
                ctx.response_text, resolved, ctx.user
            )
        except (TypeError, AttributeError) as e:
            # Same fail-CLOSED-on-defect rule as the v1 path above: a
            # programming error at this call boundary must never be
            # indistinguishable from an ordinary fail-open transient error.
            logger.error(
                "SecurityOutStage(v2): scan_output call is broken (%s: %s) for user %s -- "
                "blocking response.",
                type(e).__name__,
                e,
                user_id,
                exc_info=True,
            )
            ctx.blocked = True
            ctx.status_code = 500
            ctx.block_reason = "output_filter_defect"
            return ctx

        if verdict.degraded:
            ctx.security_degraded = True

        if verdict.action == "block":
            ctx.blocked = True
            ctx.status_code = 400
            ctx.block_reason = "security_v2_output_blocked"
            logger.warning("SecurityOutStage(v2): response blocked for user %s", user_id)
            return ctx

        ctx.response_text = verdict.filtered_text
        logger.debug(
            "SecurityOutStage(v2): filtered output for user %s (redactions=%d)",
            user_id,
            verdict.redactions,
        )
        return ctx


class MeterStage(Stage):
    """Record token usage to metering buffer and reconcile budget reservation.

    gh-216: gated OFF behind ``METERING_FLAG`` (``waddleai.metering``, default
    OFF) by the pipeline builder. Until the vkey_id wiring is fixed the body
    below still no-ops on the missing ``ctx.user.vkey_id``; the flag makes that
    disable explicit and documented rather than a silent dead gate.
    """

    def __init__(
        self,
        name: str,
        metering_buffer: MeteringBuffer,
        token_limiter: TokenLimiter,
        flag: str | None = None,
    ) -> None:
        """Initialize MeterStage.

        Args:
            name: Stage name
            metering_buffer: MeteringBuffer instance for batching writes
            token_limiter: TokenLimiter for reconciliation
            flag: Optional feature flag to gate this stage

        """
        super().__init__(name, flag)
        self.metering_buffer = metering_buffer
        self.token_limiter = token_limiter

    async def __call__(self, ctx: PipelineContext) -> PipelineContext:
        """Record actual token usage and reconcile budget reservation.

        This stage runs EVEN IF ctx.blocked is True (e.g., if provider returned
        an error after we sent tokens). Metering must be accurate for billing
        and quota enforcement, regardless of request outcome.

        1. If usage exists and provider was called: record to metering buffer
        2. If reservation was made: reconcile with actual usage
        """
        vkey_id = getattr(ctx.user, "vkey_id", None) if ctx.user else None
        if not vkey_id:
            logger.debug("MeterStage: no vkey_id, skipping")
            return ctx

        # Record usage if provider call occurred (or was served from cache --
        # ctx.provider == "cache" on a hit, spec §6.4 cache_status/tokens_saved).
        if ctx.usage and ctx.provider and ctx.model:
            event = MeteringEvent(
                virtual_key_id=vkey_id,
                model=ctx.model,
                provider=ctx.provider,
                usage=ctx.usage,
                timestamp=datetime.utcnow(),
                estimated=False,  # Actual usage from provider
                cache_status=ctx.cache_status,
                tokens_saved=ctx.tokens_saved,
            )
            self.metering_buffer.record(event)
            logger.debug(
                "MeterStage: recorded usage for vkey=%s model=%s tokens_in=%s tokens_out=%s",
                vkey_id,
                ctx.model,
                ctx.usage.get("input_tokens", "?"),
                ctx.usage.get("output_tokens", "?"),
            )

        # Reconcile budget reservation with actual usage if one was made
        if ctx.reservation_id and ctx.usage:
            input_tokens = ctx.usage.get("input_tokens", 0)
            output_tokens = ctx.usage.get("output_tokens", 0)
            total_tokens = input_tokens + output_tokens
            await self.token_limiter.reconcile(
                reservation_id=ctx.reservation_id,
                actual_tokens=total_tokens,
                actual_usd=0.0,  # USD cost would come from model pricing
            )
            logger.debug(
                "MeterStage: reconciled reservation %s with %d input + %d output tokens",
                ctx.reservation_id,
                input_tokens,
                output_tokens,
            )

        return ctx
