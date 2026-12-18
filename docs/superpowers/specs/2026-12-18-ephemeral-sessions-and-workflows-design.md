# Ephemeral AI Sessions & Lightweight Agent Workflows — Design Spec

**Date:** 2026-12-18
**Status:** Draft for review
**Target branch:** `release/v0.5.X`
**Working branch:** `feature/ephemeral-sessions-workflows`
**Tracks:** `penguintechinc/waddleai#419` (`[Feature] Low/no-code agent and workflow deployment`)
**Owner:** `@PenguinzTech`

---

## 1. Context & Intent

WaddleAI acts as PenguinTech's secure AI gateway, inference fleet manager, and MCP control plane (`release/v0.5.X`). Users also need a fast, low/no-code way inside WaddleAI to try models or agents and assemble lightweight multi-step AI workflows without provisioning external tooling (`#419`).

This feature introduces two deliberately scoped capabilities under one unified surface:

1. **Ephemeral Chat (`chat`):** An OpenWebUI-style interactive prompt and chat experience backed by a short-lived, TTL-bounded backend session (Valkey message buffer + metadata row), routed through WaddleAI's own AIProxy (`/v1/chat/completions`), security pipeline, and optional MCP Gateway tools. No dedicated Kubernetes pod is spun up per chat session.
2. **AI Workflows (`workload`):** A lightweight workflow wizard and `@xyflow/react` (`12.3.5`) visual designer that generates, imports, and exports versioned `AgentWorkflow` YAML manifests (`waddleai.penguintech.io/v1alpha1`), optionally syncs them to a tenant-configured external Git repository (`<workload-slug>/manifest.yaml` + `<workload-slug>/scripts/*`), and executes each run inside an ephemeral, Cilium/Tetragon-hardened Kubernetes `Job`.

**Design Principle — Standalone First, Lightweight Overlap with Elder:**
Every PenguinTech product must work standalone out of the box, and whenever a capability overlaps another product's primary home, the secondary product keeps its implementation intentionally lightweight. **Elder** (`apps/api/modules/streams/models/streams.py` `StreamPlaybook` + `apps/worker/streams/` + `apps/runworker/`) is the primary home for full enterprise workflow orchestration (scheduled cron triggers, inbound webhook triggers, human approval gates, dynamic intake forms, multi-user editor locks, sub-workflows, and uploadable custom modules). WaddleAI owns the AI-native gateway, prompt/model selection, MCP tool bridging, and ephemeral execution — so WaddleAI ships a self-contained, lightweight 5-node AI DAG workflow so standalone deployments work end-to-end, provides **lossless export** to Elder's `StreamPlaybook`/`StreamNode`/`StreamEdge` format, and exposes easy-win APIs (`/api/v1/sessions/*`, `/api/v1/workflows/generate`, `/api/v1/workflows/validate`, `/api/v1/workflows/<public_id>/export?format=elder`, `/api/v1/workflows/<public_id>/runs`) that benefit both WaddleAI and Elder directly.

---

## 2. Goals, Non-Goals & WaddleAI ↔ Elder Boundary

### Goals
- OpenWebUI-style ephemeral chat UI (`/sessions`) with TTL expiry, explicit close/purge, SSE streaming via AIProxy, optional MCP server selection, and one-click **"Promote to Workflow"** seed generation.
- AI prompt wizard + ReactFlow (`@xyflow/react` `12.3.5`) canvas (`/workflows`) for designing 5-node AI DAGs, editing custom stage scripts, and importing/exporting `AgentWorkflow` YAML.
- Strict DAC `waddleai.penguintech.io/v1alpha1` extension (`shared/dac/workflow_manifest.py`) reusing `_NoAliasLoader`, `_check_limits`, and `_reject_secrets` from `shared/dac/manifest.py`.
- Optional per-tenant/team external Git repository sync with folder-per-workload layout (`<workload-slug>/manifest.yaml` + `scripts/`), encrypted credential references, optimistic SHA concurrency (`409` on drift), and secret hygiene checks.
- Ephemeral per-run Kubernetes `Job` execution (`KubernetesWorkloadRunnerDriver`) enforced by PSA `restricted`, read-only rootfs, `CiliumNetworkPolicy` (default-deny + proxy/MCP-only egress), and enforced Tetragon `TracingPolicyNamespaced` (`Sigkill` exec allowlist).
- Lossless export to Elder `StreamPlaybook` JSON/YAML payload.
- Expose `/api/v1/sessions/*` (temporary chat + SSE streaming) and `/api/v1/workflows/*` (AI generation, validation, Git sync, Elder export, sandboxed runs) as a stable, OpenAPI-contracted inter-service integration surface so **Elder** can directly consume or embed these capabilities when Elder incorporates ephemeral AI sessions and agent workflows.

### Non-Goals (Explicitly Deferred to Elder)
| Capability | WaddleAI (`release/v0.5.X`) | Elder (`release/v4.0.X+`) |
|---|---|---|
| Ephemeral interactive AI chat (`chat` mode) | **Yes** (TTL Valkey + AIProxy SSE) | Future consumer via WaddleAI `/api/v1/sessions` API |
| Visual DAG designer (`@xyflow/react` `12.3.5`) | **Yes** (5 lightweight AI node types) | **Yes** (full playbook studio) |
| YAML manifest import/export (`v1alpha1`) | **Yes** (canonical `AgentWorkflow`) | Target import format (follow-up issue) |
| Folder-per-workload Git repo sync + script stages | **Yes** (`<slug>/manifest.yaml` + `scripts/`) | Optional future sync |
| Ephemeral per-run K8s `Job` runner | **Yes** (single-shot DAG run) | `apps/runworker` multi-step engine |
| Cron schedules (`stream_schedules`) | **No** (manual/API run only) | **Yes** |
| Inbound webhook triggers (`stream_webhooks`) | **No** | **Yes** |
| Human approval gates (`stream_approval_gates`) | **No** | **Yes** |
| Dynamic forms (`stream_forms`) | **No** | **Yes** |
| Collaborative editor locks (`stream_editor_locks`) | **No** (optimistic version/SHA check) | **Yes** |
| Sub-workflows / loops / custom uploadable modules | **No** | **Yes** (`stream_custom_modules`) |
| Long-lived conversational memory promotion | Optional opt-in via §9 memory API | Cross-entity knowledge graph |

### Elder Export Mapping (`AgentWorkflow` → `StreamPlaybook`)
`shared/dac/elder_export.py` converts a validated `AgentWorkflow` manifest into an Elder-compatible payload matching `StreamPlaybook`, `StreamNode`, and `StreamEdge` (`apps/api/modules/streams/models/streams.py`):

| WaddleAI `AgentWorkflow` Field | Elder Target Model & Column | Mapping Rule |
|---|---|---|
| `metadata.name`, `metadata.description`, `metadata.tags` | `StreamPlaybook.{name, description, tags}` | Direct string/list copy; `trigger_type = "manual"`, `status = "draft"` |
| `spec.canvas` (`viewport`, `zoom`) | `StreamPlaybook.canvas_data` | Direct JSON object `{x, y, zoom}` |
| `spec.nodes[].id` | `StreamNode.node_id` | Stable UUID/string node identifier |
| `spec.nodes[].type` | `StreamNode.node_type`, `node_category` | `input` → `trigger_manual` (`trigger`); `llm` → `action_ai_prompt` (`action`); `mcp_tool` → `action_mcp_call` (`action`); `script` → `transform_script` (`transform`); `output` → `action_output` (`action`) |
| `spec.nodes[].label` | `StreamNode.label` | Display label |
| `spec.nodes[].position.{x, y}` | `StreamNode.{position_x, position_y}` | Rounded integer canvas coordinates |
| `spec.nodes[].config` (+ resolved `scriptRef` text if bundled) | `StreamNode.config`, `metadata_json` | Node parameters + `{waddleai_kind, apiVersion, workload_slug}` provenance |
| `spec.nodes[]` topological index | `StreamNode.execution_order` | Deterministic topological sort index (`0..N-1`) |
| `spec.edges[].id` | `StreamEdge.edge_id` | Edge UUID/string identifier |
| `spec.edges[].{source, target, sourceHandle, targetHandle}` | `StreamEdge.{source_node_id, target_node_id, source_handle, target_handle}` | Direct mapping |
| `spec.edges[].condition` | `StreamEdge.condition`, `label` | Structured `{field, op, value}` JSON object |

A dedicated follow-up issue in `penguintechinc/elder` will track both native import of `waddleai.penguintech.io/v1alpha1` `AgentWorkflow` bundles (including `action_ai_prompt` / `action_mcp_call` in `apps/runworker`) and direct consumption of WaddleAI's `/api/v1/sessions/*` and `/api/v1/workflows/*` APIs.

### Elder API Integration Surface (Future Native Incorporation)
Because **Elder** (`elderrms.app`) is the primary home for workflows while WaddleAI keeps its standalone workflow layer lightweight, WaddleAI's `/api/v1/sessions/*` and `/api/v1/workflows/*` endpoints double as "easy-win" inter-service APIs for both WaddleAI and Elder — letting Elder incorporate ephemeral AI sessions and AI-assisted workflow authoring/execution without duplicating AIProxy, model access policy, quota metering, MCP Gateway, or the sandboxed K8s runner:

- **Embedded Ephemeral Chat:** Elder can create/stream/purge temporary AI sessions via `/api/v1/sessions`, `/api/v1/sessions/<public_id>/messages` (SSE), and `/api/v1/sessions/<public_id>/promote`, letting Elder users run ephemeral chats while WaddleAI handles Valkey TTL buffering, model routing, and MCP tool invocation.
- **AI Workflow Authoring & Playbook Sync:** Elder can call `/api/v1/workflows/generate`, `/api/v1/workflows/validate`, and `/api/v1/workflows/<public_id>/export?format=elder` (or share the tenant's `<workload-slug>/manifest.yaml` + `scripts/` Git repository) to draft and import AI workflows directly into Elder's `StreamPlaybook` studio.
- **Delegated Sandboxed AI Execution:** Elder (`apps/runworker` or playbook AI steps) can trigger and poll sandboxed runs via `/api/v1/workflows/<public_id>/runs` while Elder continues to own schedules, inbound webhooks, human approval gates, forms, and cross-entity knowledge graphs.
- **Inter-Service Auth & Isolation (`security.md`):** Elder authenticates over SPIFFE/SPIRE mTLS (`spiffe://penguintech.io/<env>/elder` → `waddleai`) paired with a short-lived signed OIDC machine JWT (or delegated user JWT) carrying `tenant`, acting `team`, and explicit `session:*` / `workflow:*` scopes. All references cross the boundary as `public_id` UUIDs only (zero raw PII).

---

## 3. Locked Architecture Decisions (D1–D12)

| # | Decision | Detail |
|---|---|---|
| **D1** | **Feature Flags & License Tiers** | Four PostHog flags (all default **OFF**): `waddleai.ephemeral_sessions`, `waddleai.workflow_designer`, `waddleai.workflow_git_sync`, `waddleai.workflow_runner`. License checks resolve via `shared/licensing/python_client.py` (`get_tier()`, domain bypass via `shared/licensing/domain_bypass.py`). **Tier gating (scale/capability, never broken features):** `free` gets Ephemeral Chat + visual ReactFlow designer + YAML import/export within team limits; `professional`+ unlocks external Git repo sync and custom `script` stage execution; `enterprise` unlocks multi-team shared workload templates, higher concurrent run limits, and Elder export bundle signing. Unreachable license/flag server degrades to last-known cached value (never-seen defaults OFF). |
| **D2** | **Entity Identity & Typing** | Every DB table uses a `BIGINT` auto-increment primary key for internal FK joins and a `CHAR(36)`/`UUID` `public_id` (indexed unique) across all REST API paths, JSON responses, K8s labels/object names, Git metadata, logs, and OTel traces. All status, mode, node-type, and sync-state columns use integer enum codes (`SmallInteger` / `IntEnum`), never strings or booleans for multi-state values. |
| **D3** | **PII Tokenization** | Tables reference `users.id` (`BIGINT` FK) and expose `user_public_id` UUID only. Zero raw PII (names, emails, usernames) may enter YAML manifests (beyond `user_public_id` or `service_account` ref), K8s `Job`/`ConfigMap` metadata, Git commit author strings (use `WaddleAI Bot <bot@waddleai.invalid>` + actor `public_id` trailer), OTel spans/metrics, or application logs. |
| **D4** | **Tenant + Team Isolation & OIDC Scopes** | Permission checks use dedicated OIDC scopes in `shared/auth/permissions.py`, wired into `ROLE_PERMISSIONS` (`rbac.py`) and `TEAM_ROLE_PERMISSIONS` (`team_rbac.py`): `session:use`, `session:admin`, `workflow:read`, `workflow:write`, `workflow:run`, `workflow:git_admin`, `workflow:admin`. Tenant isolation middleware (`require_auth`) validates `organization_id` first (cross-tenant access = immediate `403`). Team-scoped workflows respect the caller's acting `team_id` / `team_role`. |
| **D5** | **DAC `v1alpha1` YAML Extension** | `shared/dac/workflow_manifest.py` extends `waddleai.penguintech.io/v1alpha1` (`shared/dac/manifest.py`) with `kind: AgentWorkflow`. Reuses `_NoAliasLoader` (blocks YAML anchors/aliases), `_check_limits` (`MAX_RAW_BYTES = 1 MiB`, `MAX_NODES = 50_000`, `MAX_DEPTH = 64`), and `_reject_secrets` (blocks inline tokens/keys/passwords). `parse_manifest()` in `shared/dac/manifest.py` remains strictly `kind: WaddleAIConfiguration`; `parse_workflow_manifest()` is added alongside a shared `parse_any_manifest()` dispatcher. |
| **D6** | **Lightweight 5-Node Vocabulary** | Exactly five node types: `input` (prompt/parameters), `llm` (model/alias, temperature, max_tokens, system_prompt, memory/RAG opt-in), `mcp_tool` (registered MCP endpoint + tool name + arg template), `script` (bounded stage executing a file under `<workload-slug>/scripts/`), `output` (response formatter/JSON schema). Edges support unconditional flow or simple declarative field comparisons (`eq`, `neq`, `contains`, `exists` on prior node JSON output) — **no `eval()` or arbitrary expressions**. Cycles are rejected at parse time (DAG invariant enforced via Kahn's topological sort). |
| **D7** | **Ephemeral Chat Runtime (`chat`)** | Temporary conversations live in Valkey under `waddleai:ephem:org:{org_id}:sess:{public_id}` with configurable TTL (default `3600s`, max `86400s`), paired with a lightweight `ephemeral_sessions` metadata row (status, model, TTL, token/turn counters — **never raw chat PII**). Turns stream via SSE from Management/Proxy using AIProxy's `/v1/chat/completions` pipeline and optional WaddleAI MCP Gateway tool invocation (`shared/mcp/gateway/`). Closing or expiring a session immediately `DEL`s the Valkey buffer and marks the session `purged`. No K8s pod is spawned for `chat`. |
| **D8** | **External Git Sync (Folder-Per-Workload)** | Tenants/teams register external Git repos in `workflow_git_repos` using an encrypted credential reference (`shared.security.credential_encryption` with `enc:` prefix, matching `ProviderCredential`). Repo layout is strictly `<workload-slug>/manifest.yaml` and `<workload-slug>/scripts/<script-name>`. Sync validates Git URLs (HTTPS/SSH only; `file://`, `ext::`, loopback, and RFC1918/link-local IPs blocked unless explicitly allowlisted in Helm/config), rejects symlinks and `..` path traversal, caps scripts (`<= 64 KiB` per file, `<= 20` scripts per workload), scans script bodies for secret patterns before commit/import, passes credentials via ephemeral `0600` `GIT_ASKPASS` / `GIT_SSH_COMMAND` files inside a `TemporaryDirectory` cleaned in `finally`, and enforces optimistic concurrency (`base_commit_sha` check → `409 Conflict` on remote drift; **never `--force`**). |
| **D9** | **Sandboxed K8s Workload Runner (`workload`)** | Modeled on `shared/mcp/kubernetes_driver.py`: `WorkloadRunnerDriver` protocol (`shared/workflows/runner.py`) + `KubernetesWorkloadRunnerDriver` (`shared/workflows/kubernetes_driver.py`). Each run provisions a read-only `ConfigMap` (containing `manifest.yaml` + validated `scripts/*`, owner-referenced to the `Job` for automatic GC) and a single-shot K8s `Job` (`backoffLimit: 0`, `activeDeadlineSeconds: 300` max `1800`, `ttlSecondsAfterFinished: 300`). Pod runs a digest-pinned rootless `waddleai-workload-runner` image under PSA `restricted` (`runAsNonRoot: true`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `automountServiceAccountToken: false`), writable `/tmp` `emptyDir` (`sizeLimit: 64Mi`, `noexec` where supported), `CiliumNetworkPolicy` (default-deny ingress/egress; DNS + WaddleAI AIProxy + MCP Gateway egress **only**), and enforced Tetragon `TracingPolicyNamespaced` (`mode: enforce` → `Sigkill` on any binary outside `/opt/venv/bin/python3`, `/bin/sh`). **Kata (`kata-clh`) is NOT used** — `security.md` rescinded Kata on `2026-11-16` (superseding the stale AM28/#390 note). If the runner driver or isolation namespace is not configured, execution **fails loud (`503`)** — never falling back to local unsandboxed `subprocess` execution. |
| **D10** | **Output Validation** | Every Management API endpoint uses `quart-schema` `@validate_response(...)` against explicit `dataclass` response DTOs (no raw SQLAlchemy rows or `**model.__dict__`). Regression tests assert exact serialized key sets. |
| **D11** | **Observability (OTel + Penguin Logging)** | All new Python modules use the standard `penguin` logging helper (never `print` or `logging.basicConfig`) and emit OTel traces, counters (`ephemeral_sessions_created_total`, `workflow_runs_total`, `workflow_git_sync_total`), gauges (`ephemeral_sessions_active`), and histograms (`ephemeral_session_turn_duration_seconds`, `workflow_run_duration_seconds`). Zero prompts, scripts, PII, or credentials enter telemetry. Exporter failure never fails a request. |
| **D12** | **WebUI (`@xyflow/react` `12.3.5`)** | `services/webui` installs exact pinned `@xyflow/react@12.3.5` (matching Elder) and `js-yaml@4.1.x` (safe schema only). Adds `/sessions` (OpenWebUI-style chat with model/persona/MCP picker, TTL countdown, SSE streaming, "Promote to Workflow") and `/workflows` (AI prompt generator wizard, `@xyflow/react` 5-node canvas, YAML import/export drawer, custom stage script editor, Git sync controls, run launcher & live step status, and Elder export download). |

---

## 4. YAML Manifest Schema (`AgentWorkflow`) & Git Repo Layout

### Manifest Schema (`waddleai.penguintech.io/v1alpha1`, `kind: AgentWorkflow`)
```yaml
apiVersion: waddleai.penguintech.io/v1alpha1
kind: AgentWorkflow
metadata:
  name: repo-triage-assistant
  slug: repo-triage-assistant
  description: Triage an issue summary, enrich via MCP, and run a custom formatter script
  version: 1
  tags:
    - triage
    - ephemeral
spec:
  mode: workload
  defaults:
    model: granite-4-small
    timeoutSeconds: 180
    maxRetries: 0
  canvas:
    viewport:
      x: 0
      y: 0
      zoom: 1.0
  nodes:
    - id: node-input-1
      type: input
      label: Issue Payload
      position:
        x: 80
        y: 160
      config:
        schema:
          title:
            type: string
            required: true
          body:
            type: string
            required: true
    - id: node-llm-1
      type: llm
      label: Classify Severity
      position:
        x: 340
        y: 160
      config:
        model: granite-4-small
        systemPrompt: Classify issue severity as low, medium, or high and extract component.
        temperature: 0.2
        maxTokens: 512
        useMemory: false
    - id: node-mcp-1
      type: mcp_tool
      label: Lookup Component Owner
      position:
        x: 620
        y: 80
      config:
        endpointName: elder-mcp
        toolName: lookup_component
        arguments:
          component: "{{node-llm-1.component}}"
    - id: node-script-1
      type: script
      label: Format Summary
      position:
        x: 620
        y: 260
      config:
        runtime: python3
        scriptRef: scripts/format_summary.py
        timeoutSeconds: 30
    - id: node-output-1
      type: output
      label: Final Report
      position:
        x: 900
        y: 160
      config:
        format: json
  edges:
    - id: edge-1
      source: node-input-1
      target: node-llm-1
    - id: edge-2
      source: node-llm-1
      target: node-mcp-1
      condition:
        field: severity
        op: eq
        value: high
    - id: edge-3
      source: node-llm-1
      target: node-script-1
    - id: edge-4
      source: node-mcp-1
      target: node-script-1
    - id: edge-5
      source: node-script-1
      target: node-output-1
```

### Schema Constraints
- `metadata.slug`: required, DNS-1123 lowercase `^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`.
- `spec.mode`: `"workload"` (only `workload` manifests run in K8s Jobs; `"chat"` templates may be exported as `mode: workload` when promoted).
- `spec.nodes`: `1..50` items. Exactly one `input` node and at least one `output` node required. Node `id`s match `^[a-zA-Z0-9_-]{1,64}$` and must be unique.
- `spec.nodes[type=script].config.runtime`: `"python3"` or `"sh"`. `scriptRef` must match `^scripts/[a-zA-Z0-9._-]+\.(py|sh)$` (no `..`, no leading `/`).
- `spec.edges`: Every `source` and `target` must reference a valid node `id`; graph must be a DAG (topological sort detects cycles -> `DacError`).
- `spec.nodes[type=mcp_tool].config`: references endpoint by name or `public_id` UUID — **never** inline URLs, headers, or credentials (`_reject_secrets` blocks any `token`, `secret`, `password`, `apikey`, `credential`, `auth`, `bearer`, `key` field).

### External Git Repository Layout (Folder-Per-Workload)
```text
<git-repo-root>/
├── README.md                          # optional, untouched by WaddleAI sync
├── repo-triage-assistant/
│   ├── manifest.yaml                  # validated AgentWorkflow YAML
│   └── scripts/
│       └── format_summary.py          # referenced via config.scriptRef: scripts/format_summary.py
└── release-notes-helper/
    ├── manifest.yaml
    └── scripts/
        └── normalize.sh
```

### Bidirectional YAML ↔ ReactFlow Conversion
- **YAML → ReactFlow (`workflowToReactFlow`):** Maps each `spec.nodes[]` entry to `{ id, type: node.type, position: node.position, data: { label: node.label, config: node.config } }`, and each `spec.edges[]` entry to `{ id, source, target, sourceHandle, targetHandle, data: { condition: edge.condition } }`. Applies `spec.canvas.viewport` directly to `<ReactFlow defaultViewport={...} />`.
- **ReactFlow → YAML (`reactFlowToWorkflow`):** Serializes nodes/edges/viewport deterministically (sorted by `id` or creation order, normalized integer `position.{x, y}`), preserving `config.scriptRef` and unknown-free canonical keys so round-tripping produces minimal Git diffs.

---

## 5. Data Model & Migration (`035_ephemeral_sessions_workflows`)

Alembic `revision = "035_ephemeral_sessions_workflows"`, `down_revision = "034_llamacpp_rotation_lease"`. All models live in `services/management/app/models_sqlalchemy.py` (with corresponding PyDAL definitions if proxy reads them; proxy only reads existing model/key/team tables, so runtime tables stay in Management).

### Integer Enum Codes (D2)
- `SessionStatus`: `1=active`, `2=expired`, `3=purged`, `4=promoted`
- `WorkflowMode`: `1=chat`, `2=workload`
- `GitSyncStatus`: `1=never_synced`, `2=synced`, `3=conflict`, `4=error`
- `WorkflowRunStatus`: `1=pending`, `2=running`, `3=succeeded`, `4=failed`, `5=cancelled`, `6=timed_out`

### Tables
1. **`ephemeral_sessions`**
   - `id` (`BigInteger`, PK, autoincrement), `public_id` (`String(36)`, unique, not null, UUIDv4)
   - `organization_id` (`Integer`, FK `organizations.id` ON DELETE CASCADE, not null)
   - `team_id` (`Integer`, FK `teams.id` ON DELETE SET NULL, nullable)
   - `user_id` (`Integer`, FK `users.id` ON DELETE CASCADE, not null)
   - `model` (`String(255)`, not null)
   - `mcp_endpoint_ids` (`JSON`, nullable — list of integer/UUID endpoint refs)
   - `status` (`SmallInteger`, not null, default `1`)
   - `turn_count` (`Integer`, not null, default `0`)
   - `token_count` (`BigInteger`, not null, default `0`)
   - `ttl_seconds` (`Integer`, not null, default `3600`)
   - `expires_at` (`DateTime`, not null)
   - `purged_at` (`DateTime`, nullable)
   - `created_at` (`DateTime`, not null)
   - Indexes: `(organization_id, user_id, status)`, `(expires_at)`

2. **`workflow_git_repos`**
   - `id` (`BigInteger`, PK), `public_id` (`String(36)`, unique, not null)
   - `organization_id` (`Integer`, FK `organizations.id` ON DELETE CASCADE, not null)
   - `team_id` (`Integer`, FK `teams.id` ON DELETE SET NULL, nullable)
   - `name` (`String(255)`, not null)
   - `repo_url` (`String(1024)`, not null)
   - `default_branch` (`String(128)`, not null, default `"main"`)
   - `base_path` (`String(255)`, not null, default `""`)
   - `auth_type` (`SmallInteger`, not null — `1=none`, `2=https_token`, `3=ssh_key`)
   - `encrypted_credential` (`Text`, nullable — Fernet `enc:` via `shared.security.credential_encryption`)
   - `last_sync_status` (`SmallInteger`, not null, default `1`)
   - `last_commit_sha` (`String(64)`, nullable)
   - `last_synced_at` (`DateTime`, nullable)
   - `last_error` (`String(512)`, nullable)
   - `created_by` (`Integer`, FK `users.id` ON DELETE SET NULL, nullable)
   - `created_at`, `updated_at` (`DateTime`, not null)
   - Unique: `(organization_id, name)`

3. **`workflow_definitions`**
   - `id` (`BigInteger`, PK), `public_id` (`String(36)`, unique, not null)
   - `organization_id` (`Integer`, FK `organizations.id` ON DELETE CASCADE, not null)
   - `team_id` (`Integer`, FK `teams.id` ON DELETE SET NULL, nullable)
   - `git_repo_id` (`BigInteger`, FK `workflow_git_repos.id` ON DELETE SET NULL, nullable)
   - `slug` (`String(63)`, not null)
   - `name` (`String(255)`, not null)
   - `description` (`Text`, nullable)
   - `mode` (`SmallInteger`, not null, default `2`)
   - `current_revision_id` (`BigInteger`, nullable)
   - `git_commit_sha` (`String(64)`, nullable)
   - `created_by` (`Integer`, FK `users.id` ON DELETE SET NULL, nullable)
   - `created_at`, `updated_at` (`DateTime`, not null)
   - Unique: `(organization_id, slug)`

4. **`workflow_revisions`**
   - `id` (`BigInteger`, PK), `public_id` (`String(36)`, unique, not null)
   - `workflow_id` (`BigInteger`, FK `workflow_definitions.id` ON DELETE CASCADE, not null)
   - `organization_id` (`Integer`, FK `organizations.id` ON DELETE CASCADE, not null)
   - `version` (`Integer`, not null)
   - `manifest_digest` (`String(64)`, not null)
   - `manifest_yaml` (`Text`, not null — secret-rejected & redacted before save)
   - `scripts_bundle` (`JSON`, nullable — `{relative_path: {sha256, content, runtime}}`)
   - `source_prompt` (`Text`, nullable — optional prompt that generated this revision)
   - `created_by` (`Integer`, FK `users.id` ON DELETE SET NULL, nullable)
   - `created_at` (`DateTime`, not null)
   - Unique: `(workflow_id, version)`

5. **`workflow_runs`**
   - `id` (`BigInteger`, PK), `public_id` (`String(36)`, unique, not null)
   - `workflow_id` (`BigInteger`, FK `workflow_definitions.id` ON DELETE CASCADE, not null)
   - `revision_id` (`BigInteger`, FK `workflow_revisions.id` ON DELETE RESTRICT, not null)
   - `organization_id` (`Integer`, FK `organizations.id` ON DELETE CASCADE, not null)
   - `team_id` (`Integer`, FK `teams.id` ON DELETE SET NULL, nullable)
   - `triggered_by` (`Integer`, FK `users.id` ON DELETE SET NULL, nullable)
   - `status` (`SmallInteger`, not null, default `1`)
   - `k8s_namespace` (`String(255)`, nullable)
   - `k8s_job_name` (`String(63)`, nullable)
   - `input_payload` (`JSON`, nullable)
   - `output_payload` (`JSON`, nullable)
   - `step_trace` (`JSON`, nullable — per-node status/timing, no secrets)
   - `error_message` (`String(1024)`, nullable)
   - `started_at`, `finished_at`, `created_at` (`DateTime`)
   - Indexes: `(organization_id, workflow_id, created_at)`, `(status)`

### DSAR Manifest Registration
Update `services/management/app/dsar.py::data_holding_manifest()` to declare `ephemeral_sessions`, `workflow_definitions`, `workflow_revisions`, and `workflow_runs` (`contains_pii: False`, `reference: <table.user_id/created_by/triggered_by> -> users.id`).

---

## 6. Management API Surface

All endpoints enforce `@require_auth`, tenant/team isolation, `@require_scope(...)`, feature flag + license tier checks, and `@validate_response(...)`.

| Method & Path | Scope | Flag / Tier | Purpose & Response DTO |
|---|---|---|---|
| `POST /api/v1/sessions` | `session:use` | `ephemeral_sessions` / Free+ | Create TTL-bounded ephemeral chat session; returns `{public_id, model, ttl_seconds, expires_at, status}` |
| `GET /api/v1/sessions` | `session:use` | `ephemeral_sessions` / Free+ | List caller's active sessions (or org-wide with `session:admin`) |
| `GET /api/v1/sessions/<public_id>` | `session:use` | `ephemeral_sessions` / Free+ | Get session metadata + buffered message count (returns `410` if purged/expired) |
| `POST /api/v1/sessions/<public_id>/messages` | `session:use` | `ephemeral_sessions` / Free+ | Send user message; streams SSE delta/tool events from AIProxy + MCP Gateway; updates Valkey TTL |
| `POST /api/v1/sessions/<public_id>/promote` | `workflow:write` | `workflow_designer` / Free+ | Convert session prompt/model/MCP selection into a draft `AgentWorkflow` YAML manifest |
| `DELETE /api/v1/sessions/<public_id>` | `session:use` | `ephemeral_sessions` / Free+ | Immediately purge Valkey buffer and mark session `purged` |
| `POST /api/v1/workflows/generate` | `workflow:write` | `workflow_designer` / Free+ | AI wizard: prompt + selected personas/skills/MCPs → validated `AgentWorkflow` YAML + ReactFlow JSON |
| `POST /api/v1/workflows/validate` | `workflow:read` | `workflow_designer` / Free+ | Validate raw YAML (`AgentWorkflow`) without persisting; returns normalized ReactFlow graph or structured `DacError`s |
| `GET /api/v1/workflows` | `workflow:read` | `workflow_designer` / Free+ | Paginated org/team workflow list |
| `POST /api/v1/workflows` | `workflow:write` | `workflow_designer` / Free+ | Create workflow + revision 1 (validated YAML + scripts bundle) |
| `GET /api/v1/workflows/<public_id>` | `workflow:read` | `workflow_designer` / Free+ | Get workflow metadata, latest YAML, scripts, and ReactFlow graph |
| `PUT /api/v1/workflows/<public_id>` | `workflow:write` | `workflow_designer` / Free+ | Save new immutable revision (`version + 1`); validates scripts & YAML |
| `DELETE /api/v1/workflows/<public_id>` | `workflow:write` | `workflow_designer` / Free+ | Delete workflow definition (blocks if active runs exist unless forced cancel) |
| `GET /api/v1/workflows/<public_id>/export` | `workflow:read` | `workflow_designer` / Free+ | `?format=yaml` (canonical `AgentWorkflow`) or `?format=elder` (`StreamPlaybook` JSON/YAML) |
| `POST /api/v1/workflows/git-repos` | `workflow:git_admin` | `workflow_git_sync` / Pro+ | Register external Git repo + encrypted credential |
| `GET /api/v1/workflows/git-repos` | `workflow:read` | `workflow_git_sync` / Pro+ | List org Git repos (never returns credentials; masked status only) |
| `DELETE /api/v1/workflows/git-repos/<public_id>` | `workflow:git_admin` | `workflow_git_sync` / Pro+ | Delete Git repo registration |
| `POST /api/v1/workflows/git-repos/<public_id>/pull` | `workflow:write` | `workflow_git_sync` / Pro+ | Pull `<workload-slug>/` folders, validate YAML/scripts, upsert revisions |
| `POST /api/v1/workflows/<public_id>/git-push` | `workflow:write` | `workflow_git_sync` / Pro+ | Push `<slug>/manifest.yaml` + `<slug>/scripts/*`; returns `409 Conflict` on remote SHA drift |
| `POST /api/v1/workflows/<public_id>/runs` | `workflow:run` | `workflow_runner` / Pro+ | Launch sandboxed K8s `Job` run; returns `503` fail-loud if runner/isolation unconfigured |
| `GET /api/v1/workflows/<public_id>/runs` | `workflow:read` | `workflow_runner` / Pro+ | List workflow runs |
| `GET /api/v1/workflows/<public_id>/runs/<run_id>` | `workflow:read` | `workflow_runner` / Pro+ | Poll run status, per-step trace, and output payload |
| `POST /api/v1/workflows/<public_id>/runs/<run_id>/cancel` | `workflow:run` | `workflow_runner` / Pro+ | Cancel active K8s `Job` and mark run `cancelled` |

### Inter-Service Consumption by Elder
To support future native integration from **Elder** without breaking changes:
- **UUID Addressing:** Every resource uses its immutable `public_id` UUID in URLs and DTOs (never internal numeric PKs).
- **OpenAPI DTO Contracts:** All non-streaming endpoints emit `quart-schema`-validated DTOs published in `openapi/` so Elder's Python/TypeScript clients can generate typed bindings directly.
- **Tenant & Team Passthrough:** Calls from Elder authenticate with OIDC machine/delegated JWTs (plus SPIFFE mTLS where deployed) and preserve `organization_id`, acting `team_id`, and `session:*` / `workflow:*` scope enforcement.
- **Proxy-Safe SSE Framing:** `POST /api/v1/sessions/<public_id>/messages` emits standard `text/event-stream` events (`delta`, `tool_call`, `tool_result`, `done`, `error`) suitable for direct backend/UI proxying inside Elder.

---

## 7. Security, Isolation & Threat Mitigations

| Threat | Mitigation |
|---|---|
| **Inline secrets in YAML or scripts** | `_reject_secrets()` blocks secret-shaped YAML keys/env pairs; Git push/import runs regex secret scanner across `scripts/*`; `redact_secrets()` defense-in-depth; credentials in `workflow_git_repos` encrypted at rest with Fernet (`enc:`). |
| **Git credential leakage** | Decrypted only inside `workflow_git_sync.py` when executing Git subprocesses; written to `0600` temp file for `GIT_ASKPASS` / `GIT_SSH_COMMAND` inside `tempfile.TemporaryDirectory` cleaned in `finally`; never logged or passed as CLI flags. |
| **SSRF via Git repo URL** | Allow `https://` and `ssh://` (`git@...`) only; reject `file://`, `ext::`, `git://`, `http://` (unless explicit dev flag), and resolved loopback/RFC1918/link-local IPs unless explicitly allowlisted by operator config. |
| **Path traversal / symlink escape in Git repos** | Strict slug regex (`^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$`); reject symlinks (`os.path.islink`), `..` segments, absolute paths, and files outside `<slug>/manifest.yaml` or `<slug>/scripts/*`; cap `<= 64 KiB` per script and `<= 20` scripts per workload. |
| **Container escape / arbitrary binary execution in `workload` runs** | PSA `restricted`, `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `automountServiceAccountToken: false`, plus enforced Tetragon `TracingPolicyNamespaced` (`Sigkill` outside `/opt/venv/bin/python3`, `/bin/sh`). **No Kata (`kata-clh`)** (rescinded `2026-11-16`). |
| **Lateral movement / DNS exfiltration from `workload` pods** | Dedicated `CiliumNetworkPolicy` on `waddleai-workload-runner` pods: default-deny all ingress and egress; egress permitted **only** to `kube-dns` (with `rules.dns` FQDN matching) and WaddleAI internal `aiproxy` + `mcp-gateway` service ports. |
| **Unsandboxed fallback** | If `KubernetesWorkloadRunnerDriver` or isolation namespace/policies are absent, `POST /runs` fails loud with `503 Service Unavailable`. Never executes user scripts inside the Management pod. |
| **Cross-tenant / IDOR access** | Every query filters by authenticated `g.user["organization_id"]` and acting `team_id`; APIs expose random UUID `public_id`s only. |
| **Valkey / AIProxy / K8s / License outages** | Ephemeral chat returns `503` cleanly if Valkey is down (never silently stores unencrypted plaintext in DB); license client falls back to stale cache up to `LICENSE_MAX_STALE_SECONDS` (`shared/licensing/python_client.py`); dead OTel exporter is swallowed without failing requests. |

---

## 8. Helm Chart, Runner Image & CI Notes

### Runner Image (`images/workload-runner/Dockerfile`)
- Multi-stage, digest-pinned minimal Python 3.13 rootless image (`USER 65532:65532` non-root).
- Contains only `/opt/venv/bin/python3` (with `httpx`, `pyyaml` — zero Kubernetes client, zero DB drivers, zero cloud SDKs) and `/workspace/entrypoint.py`.
- `entrypoint.py` reads mounted read-only `/etc/waddleai/manifest.yaml` + `/etc/waddleai/scripts/*`, executes the DAG topologically, calls WaddleAI AIProxy & MCP Gateway using a short-lived run-scoped machine JWT (passed via projected secret/env, masked in logs), and writes structured result JSON to termination log / stdout for Management collection.

### Helm Templates (`k8s/helm/waddleai/templates/`)
- `workload-runner-namespace.yaml`: optional isolated runner namespace (or labels in `.Values.namespace`) with PSA `enforce: restricted`, `audit: restricted`, `warn: restricted`.
- `workload-runner-rbac.yaml`: least-privilege Role for Management SA scoped strictly to `batch/v1` `jobs` and `v1` `configmaps`/`pods/log` in the runner namespace; runner pods use a zero-permission ServiceAccount with `automountServiceAccountToken: false`.
- `workload-runner-cnp.yaml`: `CiliumNetworkPolicy` (guarded by `.Values.cilium.enabled` + `.Capabilities.APIVersions.Has "cilium.io/v2"`) enforcing default-deny ingress/egress and allowing egress solely to `kube-dns`, `aiproxy`, and `management`/`mcp-gateway`.
- `workload-runner-tetragon.yaml` (or entry under `values.yaml` `tetragon.exec.components.workloadRunner`): `TracingPolicyNamespaced` with `mode: enforce` (`Sigkill` on any binary outside `/opt/venv/bin/python3`, `/bin/sh`).
- `values.yaml`: adds `workloadRunner:` (`enabled: false` by default, `namespace`, `image` digest-pinned placeholder, `defaultTimeoutSeconds: 300`, `maxTimeoutSeconds: 1800`, `allowedGitHosts: []`, `allowPrivateGitCidrs: false`).

### CI Runner Routing (`devops.md`)
- All non-main PR test/lint/helm jobs run on self-hosted `runs-on: { group: dal2alpha }`.
- PR Docker build validation (`images/workload-runner/Dockerfile`, `push: false`, Trivy + Hadolint scan) runs on GitHub-hosted runners per `devops.md` CI Runner Routing exception (2) (Kata runners rescinded `2026-11-16`).

---

## 9. Acceptance Criteria & Verification Gates

Satisfies all criteria in `penguintechinc/waddleai#419` plus PenguinTech release gates:
1. OpenWebUI-style ephemeral chat (`chat` mode) creates TTL-bounded Valkey sessions, streams responses via AIProxy + optional MCP tools, purges on close/expiry, and promotes to workflow drafts.
2. ReactFlow (`@xyflow/react` `12.3.5`) designer + AI prompt wizard generates, validates, imports, and exports `waddleai.penguintech.io/v1alpha1` `AgentWorkflow` YAML and exports lossless Elder `StreamPlaybook` bundles.
3. External Git sync supports `<workload-slug>/manifest.yaml` + `scripts/*` pull/push with encrypted credentials, strict traversal/symlink/secret guards, and `409` conflict handling.
4. Sandboxed K8s `Job` runner enforces PSA `restricted`, read-only rootfs, `CiliumNetworkPolicy` proxy/MCP-only egress, and Tetragon `Sigkill` exec allowlist (zero Kata references; fails loud `503` if unconfigured).
5. **Quality gates:** `>= 90%` line/branch/function/statement coverage (Python `pytest` + WebUI `vitest`), `ruff`/`mypy`/`eslint`/`tsc` clean, OTel telemetry smoke assertions (`logs >= 1`, `metrics >= 1`, `histograms >= 1`, `spans >= 1`) + `penguin` logging conformance, no-stubs gate clean, Playwright E2E (`outputDir=/tmp/playwright-waddleai`, cleaned after run) + refreshed `docs/screenshots/`, and container/security scans (Trivy, Hadolint, Bandit, Gitleaks) passing.
