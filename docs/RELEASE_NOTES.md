# WaddleAI Release Notes

## v0.5.X — In progress (not yet tagged)

Source: `git log --first-parent v0.2.0..HEAD` and the merged PRs listed below. Items already described under "Unreleased" are not repeated here.

### Added — Management API v1 parity across WebUI, CLI and MCP (#406)

- The Hub WebUI, `waddleai-cli` and hub-MCP now cover Management API v1. Stub tool and page paths are replaced with real service adapters.
- New WebUI management pages: users, orgs/teams, quotas, security, knowledge, and cache/manifests.
- `waddleai-cli` gains full Management API v1 coverage for routing, hooks, quotas and keys. Its wiremock suite enforces a 90% coverage gate.
- hub-MCP bandit findings are annotated as false positives where the SQL fragments are static and parameterized (B608).

### Fixed — Kubernetes and Helm security baseline (#404, gh-302)

- Default-deny CiliumNetworkPolicy corrected. Chart images are pinned to explicit tags.
- Pod Security Admission and Tetragon hardening applied to the chart. Ray probes added.
- The Helm test duration check now uses a linear parser instead of a regex, which resolves a CodeQL ReDoS finding.

### Fixed — v0.5.X app blockers, stubs and telemetry (#402)

- Resolves the v0.5.X no-stubs findings, the telemetry gate, and output validation. Closes #33, #334, #347 and #350.
- `openapi/v1.yaml` regenerated. Memory-store tests updated for fail-loud behavior.

### Added — AA Foundation v0.8 `svc-assistant` dataplane and WASM bundles (#418)

- Merges the AA Foundation v0.8 `svc-assistant` dataplane, the `svc-assistant-wasm-host` crate, and the `wit/penguin-aa/v1` WIT interfaces.
- Adds `aa-protocol` tests and vendored `protoc` for CI runners that have no system protoc.
- Rollout gating and default state: TODO — confirm with the owning engineer before publishing.

### Fixed — quota conversion-rate keying (#420, gh-337)

- Conversion-rate lookup now resolves in order: link, then type, then heuristic (hybrid keying), forward-ported to the v0.5 line.

### Security — dependency and CI remediation (within #402, #404, #406)

- `cargo audit`/`cargo deny` and npm audit high-severity advisories resolved. Yanked and vulnerable Rust and Python dependencies updated. `orjson` replaced with stdlib `json` (PYSEC-2026-4403..4406).
- The proxy's `hub` CI image and vLLM-Ray apt packages are pinned.

---

## Unreleased

### Added — llama.cpp multi-node serving over RPC (vLLM-on-Ray fleet plan F)

`POST /api/v1/llamacpp/deployments` accepts `topology: 2`: a pinned `llama-server` head plus one
`rpc-server` pod per remaining GPU, planned from the org's GPU inventory, priced (distinct-node TCO),
metered and routed like other local deployments. Requires Cilium mutual auth and the GPU Fleet flags
(default off). Migration `032_llamacpp_rpc_head`. The llama.cpp deployment list is now scoped to the
caller's organization (it previously listed every org's rows) and supports `topology`/`status`
filters. See `administration/llamacpp-rpc.md`.

### Added — GPU Fleet UI, CLI and admin guide (vLLM on Ray, Plan D)

Flag-gated (`waddleai.fleet_v2` and `waddleai.fleet-vllm-ray`, default off) admin UI at `/gpu-fleet`:
overview with savings, deployments table with timeline, six-step deploy wizard with live fit check
and TCO pricing, backend settings (cluster keys, token rotation, cost inputs), and virtual pricing
on the Ollama form. CLI: `waddleai fleet vllm ...` and `waddleai fleet secrets ...` (exit 2 for
externally managed keys). `make seed-mock-data` seeds demo GPUs and deployments. See
`operations/gpu-fleet-vllm-ray.md`.

### Added — Elastic pooled token quota (design: `docs/superpowers/specs/2026-10-14-elastic-pooled-quota-design.md`)

Tenants get a credit pool split across teams and users: per-user guaranteed reservations, an
auto-leased team shared buffer, optional hard override caps and an anchored 30-day cycle, enforced
in the proxy with reserve-before / reconcile-after (HTTP 429 when exhausted). Migration
`026_pooled_quota` adds five tables and `UNIQUE(provider, model)` on `token_conversion_rates`
(closes #297; duplicates collapse to the oldest row and one canonical seed replaces three).
Behind `waddleai.pooled_quota` (default off). Fixed in passing: `TokenLimiter` leaked counters on a
denied request and reconciled against the wrong clock window; `usage_tracker` never matched
`enabled` conversion rates; conversion-rate edits now reach the proxy within a minute without a
restart. See `administration/pooled-quota.md`.

### Added — Teams subsystem (design: `docs/superpowers/specs/2026-10-13-teams-subsystem-design.md`)

Teams are a first-class scope tier between organization and user. Migration `024_teams` adds
`teams`, `team_members` (one team per user per organization), `api_keys.team_id` and
`virtual_keys.api_key_id`, and seats every existing user in a per-org **Default** team. New
team roles (Owner/Admin/Member/Viewer) expand to `team:*` scopes; `UserContext` and the proxy
auth cache carry `team_id`/`team_role` (JWT `ext.team_id`/`ext.team_role`); the team API lives at
`/api/v1/teams`. Kill switch: `waddleai.disable-teams`. New organizations get a Default team and new
users join it automatically; creating a key for a user in no team is a 409. See
`administration/teams.md` in the docs site. Team membership is covered by DSAR export/erasure.

### Fixed — management keys now authenticate at the proxy (gh-303)

`POST /api/v1/keys` minted `wa-{secret}` into `virtual_keys` only, a credential the proxy can
never authenticate. It now mints `wa-{key_id}-{secret}` into `api_keys` (with `team_id`) and
`virtual_keys`, linked; revoke, disable and rotate reach the proxy credential and its auth cache.
Also fixed: the proxy's auth cache answered from its process-local copy after Valkey had been
invalidated, so a revoked key or changed membership stayed live for up to the cache TTL.
Keys created before this change keep the legacy format and still do not authenticate at the proxy.

### Security — penguincode `make test-security` un-masked and made to pass legitimately — 2026-10-10

`services/penguincode/Makefile`'s `test-security` had every scanner piped through
`|| true` (its own gate, separate from the root `make test-security` — bandit there
already excludes `services/penguincode`). Un-masking it surfaced 3 HIGH / 14 MEDIUM
bandit findings (`--severity-level medium`) plus a `pip-audit` resolution error on
`quart==0.23.1`.

- **3 findings fixed by deleting dead code**: `app.py`, `client.py`, `server/app.py`
  were stray scratch files — never imported by `penguincode_cli`, never `COPY`'d by
  `Dockerfile.server`, already called out as known non-package debt in
  `scripts/lint_gate.py`'s own docstring. One of them (`server/app.py`) ran a Flask
  dev server with `debug=True` bound to `0.0.0.0` (B201 HIGH — real Werkzeug-debugger
  RCE exposure) plus an unrelated no-timeout `requests.get` (B113) in `client.py`.
- **2 HIGH fixed for real** (B324, `penguincode_cli/docs_rag/fetcher.py`): MD5 used
  for a cache key and a change-detection fingerprint, never a security boundary —
  `hashlib.md5(..., usedforsecurity=False)`.
- **11 MEDIUM justified `# nosec B608`** (false positive — `bandit`'s hardcoded-SQL
  heuristic flags any f-string touching a SQL keyword; every one of these interpolates
  only a fixed module-level column-list constant or a `Literal`-typed table name, never
  caller input, with every actual value bound via psycopg's `%(name)s`/sqlite's `?`
  placeholders): `indexing/store.py` (2), `lessons/store.py` (2), `sessions/store.py`
  (1), `stores/vector.py` (3), `server/models/config_store.py` (3 — also tightened
  `table: str` to a new `_ConfigTable` Literal so mypy rejects a future non-literal
  call site, keeping the false-positive true by construction).
- **1 MEDIUM justified `# nosec B104`** (`penguincode_cli/main.py`'s `--host` default):
  container listen address inside its own pod network namespace, matches the existing
  convention in `proxy`/`services/management`.
- **pip-audit resolution error, not a CVE**: `bandit`/`pip-audit` installed globally on
  this dev box were shebang-pinned to a `python3.12` interpreter even though a 3.13 one
  was also present; pip-audit's own dependency-resolution venv silently excluded every
  PyPI release requiring `>=3.13` (including the already-pinned, genuinely-published
  `quart==0.23.1`), which surfaces as a "could not find a version" error that reads
  like a bad pin. Fixed by adding a `security-venv` Makefile target that pins
  `bandit`/`pip-audit` into a local `uv venv -p 3.13` scoped to this package, so the
  gate is reproducible regardless of what else is on `PATH`.
- **One real CVE found once pip-audit could actually resolve the lockfile**:
  `werkzeug` 3.1.8→3.1.9 (CVE-2026-102598, transitive via `flask-security-too`/`quart`)
  — pinned directly in `requirements.in` and regenerated with
  `uv pip compile --generate-hashes`.
- `test-security` itself rewritten (no `|| true` anywhere): tool-missing and
  zero-requirements-examined both count as FAILURE, not a silent skip; added
  `services/penguincode/.gitleaks.toml` (test-fixture allowlist only, mirrors the
  root config's philosophy) so gitleaks can run against first-party source without the
  9 pre-existing credential-shaped test fixtures (redaction/scrubbing/auth tests that
  must contain fake-secret strings to exercise what they test) failing the gate.
  `.ruff-baseline.txt`/`.mypy-baseline.txt` regenerated after these fixes (counts
  unchanged, 148/625 — the fixes only shifted pre-existing finding line numbers, see
  PR for the verification diff) since the ratchet gate matches `file:line` text.

### Security — dependency CVE remediation — 2026-10-10

`make test-security` pip-audit/npm audit found 8 vulnerable Python packages across the
root/proxy/management lockfiles and 4 vulnerable npm packages in `services/webui`
(root and `tests/e2e` were already clean). All fixed by bumping to the first
non-vulnerable release and regenerating hash-pinned lockfiles — no code changes
required; `jwt.decode`/`PyJWKClient` and `werkzeug.exceptions.RequestEntityTooLarge`
call sites verified unaffected (213 + 148 targeted unit tests green).

- **Python**: `pyjwt` 2.13.0→2.15.1 (PYSEC-2026-4140..4183), `multidict` 6.7.1→6.9.1
  (CVE-2026-104874), `urllib3` 2.7.0→2.8.0 (PYSEC-2026-4175..4177), `tornado`
  6.5.8→6.5.10 (GHSA-3hv7/c2m8/chx6), `werkzeug` 3.1.8→3.1.9, `gitpython` 3.1.59→3.2.0,
  `oauthlib` 3.3.1→4.0.0, `pypdf` 6.16.1→6.20.0 — across `requirements.{in,txt}`,
  `proxy/requirements.{in,txt}`, `services/management/requirements.{in,txt}`,
  `docs/requirements.txt`, `docs/docs-site/requirements.txt`.
- **npm**: `services/webui` — `axios` 1.18.0→1.20.0 (direct dep, 12 advisories
  including SSRF/ReDoS/prototype-pollution), `brace-expansion`, `js-yaml`,
  `source-map-js` (transitive, via `npm audit fix`).
- **Known gap, not fixed here (out of this change's assigned scope)**:
  `vscode-extension/waddleai-copilot/package-lock.json` carries 33 vulnerabilities
  (1 critical: handlebars; 11 high: undici, qs, axios, brace-expansion, fast-uri,
  braces) — needs a dedicated pass since several fixes there require major/breaking
  bumps (`@vscode/vsce` 4.0.0, `ts-jest` 27.x).

### Security — remaining npm CVE follow-up (vscode extensions + penguincode node libs) — 2026-10-10

Closes the `vscode-extension/waddleai-copilot` gap noted above plus two
`services/penguincode` Node packages not previously audited. `npm audit
--audit-level=high` is 0/0 in all touched directories; `services/webui`
untouched (already fixed above). Compile/tests verified green per package
(`npm run compile` + `npx jest --coverage`: 40/40 passed, 100% stmt/100%
branch-adjacent coverage unaffected; webpack compile for the penguincode
vsix extension unaffected since `@vscode/vsce` is a packaging-only
devDependency, not in its compile/test path).

- **`vscode-extension/waddleai-copilot`**: 33→1 vuln (1 critical, 11 high, 21
  moderate → 0 critical/high, 20 moderate package nodes / 1 distinct
  advisory). `axios` 1.19.0→1.20.0 (non-breaking, direct dep). `@vscode/vsce`
  3.9.2→**4.0.0** (breaking major, packaging-only devDependency — requires
  Node ≥22; no CI pins an older Node for this project) — clears the
  braces/fast-glob/globby/micromatch/secretlint chain. `npm audit fix`
  (non-force) separately bumped handlebars 4.7.9→4.7.10 in-range, clearing
  the one critical advisory.
- **`services/penguincode/shared/node_libs`**: `npm audit fix` (non-breaking)
  cleared `brace-expansion` and `source-map-js` (2 high) → 0 vulnerabilities.
- **`services/penguincode/vsix-extension`**: `@vscode/vsce` `^3.7.1`→**4.0.0**
  (breaking major, pinned exact, packaging-only devDependency) clears the
  same undici/braces/secretlint chain (13 vulns: 11 high/2 moderate) →
  0 vulnerabilities. `npm run compile` (webpack) verified unaffected.
- **Documented exception — `sprintf-js` (GHSA-hp3w-g68c-fv3c, moderate, all
  20 remaining package nodes in `waddleai-copilot` trace to this one
  advisory)**: no upstream patch exists (`first_patched_version: null`).
  Reached only via `ts-jest` → `@jest/transform` → `babel-plugin-istanbul` →
  `@istanbuljs/load-nyc-config`'s pinned `js-yaml@^3.13.1` → `argparse@1.0.10`
  → `sprintf-js`; that chain uses `js-yaml` as a library only (`safeLoad`),
  never the CLI's `argparse`/`sprintf-js` arg-formatting code path, so the
  vulnerable code is unreachable in this usage. Forcing an override to
  `js-yaml@4.x` was evaluated and rejected: 4.x removed `safeLoad`/`safeDump`
  and would break `@istanbuljs/load-nyc-config`'s coverage-config loading at
  runtime — a worse outcome than an unreachable, unpatched dev-only advisory.
- **Not touched (outside assigned scope)**: `services/penguincode/shared/react_libs`
  has no `package-lock.json` (pre-existing `^`-range pinning gap, not npm-CVE
  related, not reached by `scripts/dependency-security-scan.sh`'s
  `-maxdepth 3` package.json search) — flagged for a separate pinning pass,
  not fixed here.

### Operational readiness remediation — 2026-10-04

Sixteen fixes from an operational-readiness audit (gh-261–gh-276), merged to
`release/v0.2.X`. Every new mechanism is safe-by-default (opt-out kill-switch,
unseen/OFF = mechanism on) or opt-in (default OFF) — no action required to
adopt the defaults; see each bullet for exceptions.

#### Scale & resilience

- **Proxy API-key auth moved off the event loop** (gh-268): the DB lookup,
  bcrypt verify, and `last_used` write now run on a dedicated executor, fronted
  by a Valkey-backed cache keyed on `key_id` (`PROXY_AUTH_CACHE_TTL_SECONDS`,
  default 60s). New revoke endpoint `DELETE /api/v1/proxy-keys/{key_id}`
  invalidates the cache entry immediately. Kill-switch:
  `waddleai.disable-auth-cache`.
- **True SSE streaming** for `stream: true` on `/v1/chat/completions` and
  `/v1/messages` (gh-270) — previously buffered and sent as one blob. A
  load-shed `429` now always carries `Retry-After`. Kill-switch:
  `waddleai.disable-sse-streaming` (reverts to the old buffered behavior).
- **Bounded Valkey pool, request body cap, and per-worker concurrency limit**
  on the proxy (gh-267): `PROXY_VALKEY_MAX_CONNECTIONS`, `PROXY_MAX_BODY_BYTES`
  (10 MiB default), `PROXY_MAX_CONCURRENT_PER_WORKER` (100 default, falls back
  to the legacy `MAX_CONCURRENT_REQUESTS` if already set).
- **Hypercorn worker count is now runtime-configurable** (`HYPERCORN_WORKERS`,
  `k8s/helm/waddleai` `management.workers`/`proxy.workers`) instead of
  hardcoded per-Dockerfile (gh-264).
- **penguincode `Index`/`IndexCode` are now asynchronous** (gh-269): both
  return `job_id` + `state=QUEUED` immediately; poll `IndexStatus(job_id)` or
  list via `ListIndexJobs`. **Action required on upgrade:** apply penguincode
  migration `0008_index_jobs.sql` (Helm migration Job, same pattern as
  `0007_chat_sessions.sql` below) before deploying this change. Kill-switch:
  `penguincode.disable-index-queue` (reverts to the old synchronous, inline
  behavior).
- **Fix: `index_jobs` scope columns were mistyped `uuid`** — WaddleAI's real
  `tenant`/`org`/`sub` JWT claims are opaque strings (in production, the
  *stringified integer* `organizations.id`), never UUIDs, so every real
  `Index`/`IndexCode` call failed with
  `psycopg.errors.InvalidTextRepresentation`. **Action required on
  upgrade:** apply migration `0009_index_jobs_scope_text.sql` (idempotent;
  safe whether or not `0008` has already run). Caught by a full-suite run,
  not by any per-PR CI gate for gh-269 — see that PR's test file for why.
  The same `uuid`-typed-scope-column pattern predates `0008` across
  `docs_vectors`/`graph_nodes`/`pending_lessons`/`chat_sessions`
  (migrations `0002`/`0004`-`0007`) and is tracked as a separate follow-up,
  out of scope here.
- **penguincode chat sessions persisted to Postgres** (gh-262), surviving pod
  restarts — previously in-process only. **Action required on upgrade:**
  apply migration `0007_chat_sessions.sql`. Kill-switch:
  `penguincode.disable-shared-sessions`.
- **penguincode shares one bounded DB connection pool** plus graph
  depth/vector/node clamps and a server-side `statement_timeout` (gh-263),
  instead of opening a fresh connection per call. Kill-switch:
  `penguincode.disable-db-pool`.
- **penguincode gRPC server hardening** (gh-265): bounded thread pool,
  in-flight RPC concurrency limit, and message-size limits, so the server
  sheds load with `RESOURCE_EXHAUSTED` instead of accepting without limit.
  Kill-switches: `waddleai.disable-grpc-concurrency-limits`,
  `waddleai.disable-grpc-message-limits`.
- **Opt-in Ollama-embedding bulkhead** (gh-276): point embedding traffic
  (doc/code indexing, GraphRAG, mem0) at a second dedicated Ollama deployment
  via `OLLAMA_EMBEDDING_URL` (proxy) / `PENGUINCODE_EMBEDDING_OLLAMA_URL`
  (penguincode), separating it from the chat-serving instance. Unset (default)
  — unchanged single-Ollama behavior. Pair with the new `ollamaEmbeddings.*`
  Helm values.
- **Response-cache stampede protection** (gh-271).

#### Observability

- **penguincode gained a Prometheus `/metrics` route** (gh-272) alongside its
  existing OTLP push, matching the management/proxy convention. Kill-switch:
  `penguincode.disable-prometheus-metrics`.
- **W3C trace-context propagation across gRPC service boundaries** (gh-274).
- **New Grafana dashboards, PrometheusRule alerts, and SLO definitions**
  (gh-261) for management, proxy, and the penguincode server — all behind
  `monitoring.enabled` (default OFF; ON in beta/gamma/production). See
  `docs/operations/MONITORING.md` and `docs/operations/SLOS.md`. Two alert
  pairs reference metrics that don't exist for every service they're written
  against and will never fire until a follow-up adds that instrumentation —
  documented as known dangling references in both docs, not silently shipped
  as if resolved.
- **Helm probes/PDB/grace-period hardening** (gh-264): distinct
  liveness/readiness probes, a `startupProbe` on every Deployment, per-service
  `terminationGracePeriodSeconds`/`preStop` sleep, and a `PodDisruptionBudget`
  once a service's effective replica count exceeds 1 — plus a new HPA for the
  penguincode server.
- **New CLI client observability** (gh-273/gh-275): connectivity-status
  indicator, clearer error messages when the gRPC server or auth service is
  unreachable.

#### Graceful degradation

- **Feature-flag and license-check evaluation now degrades to last-known
  value on an outage** instead of a hardcoded default or hard denial (gh-266):
  `FEATURE_FLAG_TTL_SECONDS`, `LICENSE_MAX_STALE_SECONDS` (7 days). Env
  override `WADDLEAI_FLAG_<NAME>` bypasses the cache and PostHog entirely.
  Kill-switches: `WADDLEAI_FLAG_DISABLE_FLAG_DEGRADATION_CACHE`,
  `WADDLEAI_FLAG_DISABLE_LICENSE_STALE_CACHE`.
- **Management request-body cap and DB/Valkey pool bounds** (gh-266/gh-267):
  `MANAGEMENT_MAX_BODY_BYTES` (2 MiB default), `MANAGEMENT_VALKEY_MAX_CONNECTIONS`,
  `DB_MAX_RETRIES`/`DB_RETRY_DELAY`/`DB_RETRY_MAX_DELAY` (exponential backoff +
  full jitter on DB init).

#### Clients

- **penguincode CLI resilience** (gh-275): automatic retry with backoff on
  gRPC calls, a local offline read cache (`/docs search` degrades to a stale
  result instead of failing outright), and a silent, non-blocking startup
  update check. Kill-switches: `penguincode.disable-client-retry`,
  `penguincode.disable-offline-cache`, `penguincode.disable-update-check`.

#### Config hygiene

- **Ollama endpoint env vars collapsed to one canonical pair** (config-hygiene
  ops-audit 2026-10-09): "where is Ollama" was spelled five different ways
  across the repo (`OLLAMA_URL`, `OLLAMA_API_URL`, `OLLAMA_HOST`,
  `OLLAMA_BASE_URL`, `OLLAMA_EMBEDDING_URL`,
  `PENGUINCODE_EMBEDDING_OLLAMA_URL`), several defaulting to `localhost`, so
  setting one name could still silently land on localhost via another code
  path. `WADDLEAI_OLLAMA_URL` (chat/completions) and
  `WADDLEAI_OLLAMA_EMBEDDING_URL` (embedding bulkhead) are now canonical,
  resolved through a single shared helper
  (`shared/utils/ollama_endpoint.py`, with a tested PenguinCode-side twin)
  that logs the resolved URL once at INFO. **No breaking change:** every
  legacy name keeps working at lower precedence, with a one-time
  DEPRECATION warning naming the canonical replacement. See
  `docs/deployment/CONFIGURATION.md`/`docs/penguincode/CONFIGURATION.md`
  "Ollama endpoints" for the full precedence table.

See `docs/deployment/CONFIGURATION.md` for the full env var/flag index, and
`docs/api/openai-compatible.md` for the updated streaming contract.

### Models

- **Gemma 4 minimum raised from `e2b` to `e4b`.** Testing on 2026-09-07 found `gemma4:e2b` too weak for stage-2 routing classification -- it does not determine tool type and complexity reliably enough to route on. `e4b` is now the supported minimum for routing and the other quick/light internal roles (summarization, docs-fetch); **`gemma4:e4b` is the shipped default for every role** — it is the supported minimum and runs on modest hardware. **`gemma4:12b` is the documented recommendation, not a default**, for more complex operations (coding especially); opt in with `WADDLEAI_LOCAL_CHAT_MODEL`.
- **Migration 019** retags existing `model_registry` and `model_assignments` rows from `gemma4:e2b` to `gemma4:e4b` and raises that registry row's `min_vram` from 2 GB to 4 GB. Only rows still on the withdrawn tag are touched -- an operator who already moved an assignment to `12b`/`26b`/`31b` keeps their choice. Migrations 008 and 010 are left as the historical seeds they are.
- The Routing LLM Model selector in the WebUI no longer offers `e2b`. A deployment still pinned to it keeps seeing its stored value as a disabled legacy option, so the selector never silently misreports which model is live.
- Valid Gemma 4 tags remain `e2b`/`e4b`/`12b`/`26b`/`31b`. The `e` prefix marks the MatFormer effective-size variants only, so the 12B tag is `12b`, never `e12b`, and `gemma4:2b` does not exist.

### Security

- **Ollama image (`images/ollama/Dockerfile`): patched CVE-2026-103111** (gh-191) by bumping the `debian:trixie-slim` runtime-base digest (ships `libpcre2-8-0 10.46-1~deb13u3`, fixing the pcre2 HIGH finding that was failing the push-only Trivy gate on both `hardened` and `debug`) and re-pinning the `debug` target's `bash` build number (`5.2.37-2+b9` → `+b10`, which drifted off trixie/main at the new digest). `.trivyignore` re-triaged per its two-week review policy: 12 entries removed (Debian/Go findings now fixed — `libssl3t64`, `libsqlite3-0`, and 9 others), 3 new no-fix Go-stdlib findings added, the remaining 48 entries re-verified and dated `2026-10-24`. Gate re-confirmed clean (0 HIGH/CRITICAL with `--ignorefile`) on both targets.
- **Content-filter LLM auditor degradation is now observable and
  configurable, not silent.** A dead/timed-out/non-200 auditor used to be
  indistinguishable from a genuine ALLOW verdict in both logs and metrics
  (`shared/security/content_filter.py`'s `_invoke_llm_auditor` caught the
  failure internally and returned a bare tuple whose explanation every
  caller discarded). `_invoke_llm_auditor` now returns a structured
  `AuditorResult(should_block, reason, degraded, error_class)`; a degraded
  call increments `waddleai_content_filter_fail_total{mode=...}`, sets
  `FilterResult.degraded` (-> the gh-207 `content_filter_audit_log.degraded`
  column), and logs a rate-limited WARN. New `SECURITY_AUDITOR_FAIL_MODE`
  (`open` default, preserves today's availability trade-off; `closed` blocks
  instead) and a new `waddleai_security_auditor_duration_seconds` histogram
  (labeled `outcome=allow|block|degraded`). Kill-switch:
  `waddleai.disable-auditor-fail-mode-policy` (OFF by default; ON reverts to
  the pre-fix silent behavior). New alerts `ProxyContentFilterAuditorFailOpen`
  / `ProxyContentFilterAuditorFailClosed` — see
  `docs/operations/MONITORING.md`. `SecurityPolicyEngine.evaluate`
  (`shared/security/policy_engine.py`) had the identical discarded-result bug
  one layer up and is fixed the same way.
- **Dropped the chromadb memory/RAG backend** (`ChromaDBMemoryStore` in `shared/utils/memory_integration.py`, `ChromaDBRAGStore` in `shared/utils/rag_integration.py`, and the `chromadb` dependency itself). PYSEC-2026-311 is a pre-authentication code injection vulnerability in chromadb's server component with no fixed release in any version >=1.0.0; it had been carried as an accepted `pip-audit` exception. pgvector (the default) and qdrant already cover the same ground, so the backend was removed instead of the exception being carried forward.
- `create_memory_manager(backend="chromadb")` and `create_rag_manager(backend="chromadb")` now fail fast with a `ValueError` naming `pgvector`/`mem0`/`qdrant` as replacements, instead of silently falling back to a different backend. `create_memory_manager(backend="mem0")` without `mem0ai` installed now raises `ImportError` rather than silently falling back to the removed ChromaDB store.
- **Migration:** if you were running with `backend="chromadb"`, switch to `backend="pgvector"` (default) or `backend="mem0"`. There is no automated migration tool -- re-index/re-populate memory and RAG documents from source data after switching backends.
- **penguincode `ChatService` tenancy gap closed.** Every `ChatService` RPC (`CreateSession`/`Chat`/`GetHistory`/`CloseSession`) used to run under penguincode's legacy HS256 client-server auth, with real multi-tenant isolation faked via a synthesized `_legacy` pseudo-tenant keyed on the HS256 token's `sub` -- unlike `KnowledgeService`/`LessonsService`, which already require a WaddleAI-issued RS256 JWT and derive a real tenant-bounded `ScopeContext`. `ChatService` now shares that same RS256/`ScopeContext` gate by default; a session remains visible to its own tenant and owning user only (`db/migrations/0007_chat_sessions.sql`'s existing scope columns, enforced in `sessions/store.py`). The penguincode CLI's chat calls now attach a WaddleAI bearer token (`WaddleAITokenProvider`), like `KnowledgeService`/`LessonsService` calls already do. **Kill-switch:** `penguincode.disable-chat-rs256-gate` (opt-out, unseen/OFF = the RS256 gate is active) reverts `ChatService` to the pre-fix legacy HS256 path as an emergency rollback for an operator mid-migration off the standalone client; enabling it logs a WARN once.

### CI/CD

- **CI now runs the dependency/secrets security scan it was supposed to.** `.github/workflows/docker-build.yml`'s `test` job only ever invoked bandit — gitleaks, pip-audit, and npm audit existed as working `make test-security` tooling that no workflow called. New `dependency-security` job runs the extracted `scripts/dependency-security-scan.sh` and gates `build-platform`/`build-ollama-image`/`release`/`cleanup`.
- **`services/penguincode/Makefile`'s `test-security` target is a real gate again.** Every scanner (bandit, pip-audit, gosec/govulncheck, npm audit, gitleaks) was piped through `|| true`, so none of them could fail the target. bandit also gains `--severity-level medium` to match the root Makefile's convention — unfiltered it was ~190 near-entirely-LOW findings, an unusable always-red gate.
- **`make smoke-test` now asserts real OTel emission**, not just file existence/syntax: `tests/smoke/test_telemetry_emission.py` drives management's real instrumentation through an in-memory sink and asserts/prints span, counter, histogram, and log-record counts (zero = FAIL), plus scans service source for hand-rolled `logging.basicConfig()`/bare `print()`. Caught and fixed one real instance in `services/management/app/__init__.py`.

## v0.2.0 — 2026-08-10

> Merged to `main` as a squash of the `release/v0.2.X` branch. Not tagged and not deployed.

### Consolidation — one control plane, one deployment tree

- Retired the legacy FastAPI management plane. The control plane is now a single **Quart** service at `services/management/`, served by hypercorn (`asgi:app`, port 8001). The old `management/` tree is gone.
- Data plane is **Quart** at `proxy/` (`apps.proxy_server.main:app`, port 8080), exposing both OpenAI-compatible (`/v1/chat/completions`) and Anthropic-compatible (`/v1/messages`) endpoints.
- Single `k8s/` tree; the Helm chart at `k8s/helm/waddleai` deploys the proxy alongside the rest of the platform.
- **Valkey** replaces Redis throughout.
- Authentication moved to `penguin-aaa` (OIDC/JWT); Flask-Security-Too is gone.
- Runtime database access goes through `penguin-dal`; SQLAlchemy + Alembic remain the schema and migration authority.

### AIProxy data plane — MarchProxy AILB absorbed

- MarchProxy's AI Load Balancer is retired. WaddleAI owns its own data plane again.
- Ordered **`ProxyPipeline`** (`proxy/apps/proxy_server/pipeline/stages.py`) runs auth → rate limit → security → memory → dispatch → metering, with `/v1/messages` and `/v1/chat/completions` sharing identical stages.
- Provider connectors for OpenAI, xAI, Anthropic, Google Gemini, Ollama, llama.cpp and AWS Bedrock, with SSE streaming across all of them.
- Typed provider error taxonomy (`ProviderTimeoutError`, `ProviderRateLimitError`, `ProviderServerError`, `ProviderClientError`) driving jittered retries and a per-(provider, model) circuit breaker with a single reserved half-open probe, so a recovering provider takes one trial request rather than the full concurrent load.
- Metering is in-process with a bounded retry buffer, so a failed usage write no longer silently drops billable tokens.

### Observability

- OpenTelemetry **`gen_ai.*`** span attributes emitted on the dispatch span — `gen_ai.system`, `gen_ai.request.model`, `gen_ai.response.model`, `gen_ai.usage.input_tokens` / `output_tokens`, `gen_ai.response.finish_reason` — asserted against exported spans in tests, with no secrets in span data.

### llama.cpp inference fleet

- Shared model cache backed by a PVC, with an init container that skips download when the model is already present.
- Helm DaemonSet, PVC and Service templates, digest-pinned.

### Memory

- Memory scopes for the mem0-compatible memory API over pgvector.

### Security

- Nine findings from a full security review remediated: unauthenticated gRPC access, management-plane authorization gaps (IDOR and privilege escalation), default credentials, secret handling, a llama.cpp injection path, and a redaction truncation leak.
- `ADMIN_INITIAL_PASSWORD` sourced from the environment; the master key is no longer logged.

### Build, CI and supply chain

- **CI now runs on pull requests targeting `release/**`.** Previously it only ran for `main`, so release-targeted PRs ran no tests and no builds at all — the auto-merge "fully green" gate was passing on branches that had never been built.
- bandit now scans `services/management` rather than a path deleted during consolidation (113 files rather than 63), and a HIGH-severity pass fails the build instead of being swallowed.
- **CodeQL** added for Python, JavaScript/TypeScript and Actions. The repository had never produced code scanning results for any pull request.
- Web UI lint and tests now run in CI, with coverage enforced at the 90% threshold (244 tests).
- Web UI image builds on Node 24 with `npm ci`, so lockfile pins are guaranteed to be what ships; `react-router-dom` pinned to 6.30.4, clearing an open advisory.
- Outstanding Dependabot updates applied across pip, npm and GitHub Actions; the Python base image is deliberately held on 3.13.
- Removed a Cloudflare Pages workflow that deployed a `website/` directory absent from the repository and had failed all 20 of its recorded runs.

## v0.1.0 — 2026-06-22

### AI Content Filtering (4-Tier Pipeline)
- Multi-stage content filtering pipeline: regex patterns → custom organization rules → NER (Named Entity Recognition) → LLM auditor
- Built-in PII/PCI detection: 23 predefined regex patterns (credit cards, SSNs, phone numbers, emails, API keys, etc.)
- Pattern toggles: Enable/disable built-in patterns per organization via management API
- NER entity detection: Presidio + spaCy with transformer fallback for PERSON, LOCATION, NRP, MEDICAL_LICENSE and 10+ entity types
- Entity type toggles: Organizations can selectively disable NER detection for specific entity types
- ShieldGemma 2B default auditor: Lightweight safety classification model (YES/NO policy format)
- Gemma4 2B routing LLM: Efficient model selection and content routing
- Management API: 12 routes for filter configuration, NER settings, auditor administration
- Database support: content_filter_config, content_filter_rules, content_filter_audit_log tables with Alembic migrations
- Comprehensive AI security documentation: OWASP LLM Top 10 coverage, NIST AI RMF alignment, indirect prompt injection mitigation, semantic cache poisoning prevention

### llama.cpp Provider (Local Edge Inference)
- LlamaCppConnector: Full integration with exact tokenization via /tokenize endpoint
- LlamaCppManager: Kubernetes DaemonSet lifecycle management and remote-connect mode
- Management API routes: llama.cpp lifecycle control, model deployment, health checks
- SQLAlchemy model: LlamaCppDeployment with comprehensive Alembic migration
- Configuration: LlamaCppConfig with LLAMACPP provider type and flexible settings
- K8s deployment: DaemonSet pattern for node-local GPU inference, eliminates external API calls for edge/air-gapped deployments
- Helm chart updates: llama.cpp deployment options with configurable GPU layers and model paths

### Ollama Integration
- Ollama provider support: Full integration in proxy and management servers
- Management API: Enhanced routes for Ollama configuration and lifecycle
- Helm chart: Production-ready Ollama deployment templates
- Multi-model support: Seamless routing to Ollama-hosted models

### Multi-Credential Provider Pools
- Multiple API credentials per LLM provider with automatic rotation
- Provider pool management: Add, update, delete credentials with priority ordering
- Failover support: Automatic credential rotation on rate limits or authentication failures
- Alembic migrations: Database schema for credential pool management
- gRPC support: Inter-service communication for credential distribution
- Security hardening: Encrypted credential storage, audit logging of all credential operations

### pgvector Memory Integration
- PostgreSQL pgvector extension support: Semantic vector storage and similarity search
- AILB (AI Load Balancer) memory injection: Automatic context injection from conversation memory
- Read/write splitting: Optimized memory queries with separate read replicas
- Conversation context: Persistent multi-turn conversation state across sessions
- Memory management API: Endpoints for memory configuration, clearing, and administration

### Authentication & Security Hardening
- JWT username in ext claims: Enhanced token transparency for audit logging
- Virtual API keys: FileKeyStore implementation for key management without database queries
- /auth/verify endpoint: Token validation and claims inspection
- Rootless container migration: All services run as non-root user in Kubernetes
- Security context hardening: runAsNonRoot, readOnlyRootFilesystem, capability dropping
- Service-to-service authentication: SPIFFE/SPIRE-compatible mTLS support

### Infrastructure & CI/CD
- Cilium Gateway API HTTPRoute: Modern ingress using Gateway API instead of deprecated Ingress
- GitHub Actions workflows: Comprehensive CI/CD with security scanning and multi-arch builds
- Security scanning integration: Trivy container scanning, CodeQL analysis, dependency audits
- Multi-architecture builds: Native support for amd64 and arm64 platforms
- Kubernetes manifests: Complete alpha/beta environment configuration with proper resource limits
- Image pinning: SHA256 digest pinning for all external base images
- Health checks: Native binary health checks (no curl/wget dependencies)

### Documentation
- MkDocs documentation site: Professional documentation with search and versioning
- API reference: Complete OpenAI-compatible API documentation with examples
- llama.cpp integration guide: Step-by-step setup and deployment instructions
- AI security recommendations: OWASP LLM Top 10 best practices, indirect prompt injection prevention, semantic cache poisoning mitigation strategies, Kubernetes hardening for ML workloads, NIST AI Risk Management Framework alignment
- Production checklist: Pre-deployment validation with AI-specific security audit section
- Integration guides: Setup for Claude, Cursor IDE, VS Code, Open WebUI, Ollama, memory systems
- Troubleshooting: Common issues, performance tuning, security troubleshooting sections
