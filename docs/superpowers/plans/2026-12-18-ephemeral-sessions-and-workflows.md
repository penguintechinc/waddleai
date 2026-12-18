# Ephemeral AI Sessions & Lightweight Agent Workflows — Phased Implementation Plan

**Date:** 2026-12-18
**Design Spec:** [2026-12-18-ephemeral-sessions-and-workflows-design.md](../specs/2026-12-18-ephemeral-sessions-and-workflows-design.md)
**Target branch:** `release/v0.5.X`
**Working branch / worktree:** `feature/ephemeral-sessions-workflows` at `.worktrees/ephemeral-sessions-workflows`
**Tracks:** `penguintechinc/waddleai#419`

---

## Goal

Deliver ephemeral OpenWebUI-style chat sessions (`chat` mode), AI-assisted + `@xyflow/react` workflow design with `AgentWorkflow` YAML import/export, folder-per-workload Git repo sync with custom stage scripts, Cilium/Tetragon-hardened K8s `Job` execution (`workload` mode), lossless export to Elder (`StreamPlaybook`), and a stable `/api/v1/sessions/*` + `/api/v1/workflows/*` inter-service API surface for future Elder incorporation, while keeping WaddleAI lightweight and compliant with all PenguinTech standing gates.

## Swarm Execution Topology (Post-Approval)

Once the user approves the design spec and this plan, execution fans out across `/swarm` workers with **zero file overlap** in Wave 1:

```text
Wave 0 (Coordinator / foundation worker, on feature/ephemeral-sessions-workflows)
  └─ Phase 1: DAC AgentWorkflow validator, Elder exporter, RBAC scopes, SQLAlchemy models, Alembic 035, DSAR
        │
        ▼ (Wave 1 branches from Phase 1 commit; isolated workspace: "share")
Wave 1 (4 parallel swarm workers — disjoint file sets)
  ├─ Worker 1 (chat-backend)         → Phase 2: ephemeral_sessions.py, api/v1/sessions.py, session tests
  ├─ Worker 2 (workflow-git-backend) → Phase 3: workflow_{service,generator,git_sync}.py, api/v1/workflows.py, git/workflow tests
  ├─ Worker 3 (runner-k8s-helm)      → Phase 4: shared/workflows/*, workflow_runner.py, images/workload-runner/*, Helm templates & tests
  └─ Worker 4 (webui-studio)         → Phase 5: services/webui/* (@xyflow/react 12.3.5, EphemeralChat, WorkflowDesigner, Vitest)
        │
        ▼ (Coordinator merges Wave 1 share workspaces; wires append-only api/v1/__init__.py)
Wave 2 (Coordinator + verification worker)
  └─ Phase 6: CLI/MCP parity, docs, Playwright E2E, docs/screenshots/, Elder issue handoff, make pre-commit + OTel gate
```

**Conflict-Prevention Rules:**
- **Never edit `services/management/app/api/v1/__init__.py` in Wave 1 workers.** Coordinator appends `sessions` and `workflows` at the end of the import block in Wave 2 (preserving append-only order).
- **Never touch `main` or `/workspace/project`** — all work stays in `.worktrees/ephemeral-sessions-workflows` and its `/swarm` share workspaces.
- **No `|| true` or masked failures** in any verification command.

---

## Shared Test Fixtures

Introduced in Phase 1 and reused across Phases 2–6:

| Fixture | Location | Purpose |
|---|---|---|
| `ephemeral_db_app` | `tests/unit/management/conftest.py` | Quart test app wired with in-memory/temp SQLite DB migrated via Alembic `035_ephemeral_sessions_workflows`, mock Valkey spy, and `mint_token` helper |
| `fake_valkey` | `tests/unit/management/conftest.py` | Async-compatible in-memory Valkey double supporting `setex`, `get`, `rpush`, `lrange`, `ttl`, `delete` |
| `sample_agent_workflow_yaml` | `tests/unit/dac/conftest.py` | Valid 5-node `waddleai.penguintech.io/v1alpha1` `AgentWorkflow` YAML + script bundle |
| `bare_git_remote` | `tests/unit/management/test_workflow_git_sync.py` | Local `git init --bare` temp repository + local HTTP/SSH-free mock transport override for offline Git sync tests |
| `fake_workload_runner_driver` | `tests/unit/workflows/test_runner_driver.py` | In-memory `WorkloadRunnerDriver` recording submitted `Job` / `ConfigMap` specs without requiring a cluster |

---

## Phased Tasks

### Phase 1: Core Schema, DAC `AgentWorkflow` Validator, Elder Exporter & RBAC

**Files to create:**
- `shared/dac/workflow_manifest.py` — `AgentWorkflow` parser/validator (`parse_workflow_manifest`, `workflow_to_reactflow`, `reactflow_to_workflow`, topological cycle check, 5-node schema validation, script path & runtime validation, `_reject_secrets` + `_NoAliasLoader` + `_check_limits` reuse from `shared/dac/manifest.py`).
- `shared/dac/elder_export.py` — `export_to_elder_playbook(manifest, scripts_bundle=None)` producing `StreamPlaybook` + `StreamNode` + `StreamEdge` JSON/YAML payload matching Elder `apps/api/modules/streams/models/streams.py`.
- `services/management/alembic/versions/035_ephemeral_sessions_workflows.py` — Idempotent Alembic migration (`down_revision = "034_llamacpp_rotation_lease"`) creating `ephemeral_sessions`, `workflow_git_repos`, `workflow_definitions`, `workflow_revisions`, and `workflow_runs`.
- `tests/unit/dac/test_workflow_manifest.py` & `tests/unit/dac/test_elder_export.py` & `tests/integration/test_migration_035.py`.

**Files to modify:**
- `shared/dac/manifest.py` — Add `parse_any_manifest()` dispatcher supporting `WaddleAIConfiguration` and `AgentWorkflow` without altering `parse_manifest()` behavior.
- `shared/auth/permissions.py` — Add `SESSION_USE = "session:use"`, `SESSION_ADMIN = "session:admin"`, `WORKFLOW_READ = "workflow:read"`, `WORKFLOW_WRITE = "workflow:write"`, `WORKFLOW_RUN = "workflow:run"`, `WORKFLOW_GIT_ADMIN = "workflow:git_admin"`, `WORKFLOW_ADMIN = "workflow:admin"`.
- `shared/auth/rbac.py` & `shared/auth/team_rbac.py` — Wire new scopes into `ROLE_PERMISSIONS` (`USER`/`REPORTER` get `session:use`, `workflow:read`; `RESOURCE_MANAGER` adds `workflow:write`, `workflow:run`; `ADMIN` gets all) and `TEAM_ROLE_PERMISSIONS`.
- `services/management/app/models_sqlalchemy.py` — Add `SessionStatus`, `WorkflowMode`, `GitSyncStatus`, `WorkflowRunStatus` `IntEnum`s and SQLAlchemy models (`EphemeralSession`, `WorkflowGitRepo`, `WorkflowDefinition`, `WorkflowRevision`, `WorkflowRun`) with `BIGINT` PK, `public_id` UUID, and tenant/team FKs.
- `services/management/app/dsar.py` — Add the four user-referencing tables (`contains_pii: False`) to `data_holding_manifest()`.
- `tests/unit/management/test_scope_authz.py` — Register the new scopes in the route-scope guard list.

**Verification:**
```bash
pytest tests/unit/dac/test_workflow_manifest.py tests/unit/dac/test_elder_export.py tests/integration/test_migration_035.py \
  --cov=shared/dac/workflow_manifest --cov=shared/dac/elder_export --cov-branch --cov-fail-under=90 -v
ruff check shared/dac/ shared/auth/ services/management/app/models_sqlalchemy.py services/management/app/dsar.py
mypy shared/dac/workflow_manifest.py shared/dac/elder_export.py
```

---

### Phase 2: Ephemeral Chat Sessions Service & Streaming API

**Files to create:**
- `services/management/app/services/ephemeral_sessions.py` — `EphemeralSessionService` managing DB metadata rows + Valkey TTL message buffer (`waddleai:ephem:org:{org_id}:sess:{public_id}`), AIProxy `/v1/chat/completions` SSE relay, optional MCP Gateway tool execution loop, explicit `purge()`, `promote_to_workflow()`, and OTel metrics/spans (`ephemeral_sessions_created_total`, `ephemeral_sessions_active`, `ephemeral_session_turn_duration_seconds`) + `penguin` logging.
- `services/management/app/api/v1/sessions.py` — Blueprint/routes on `api_v1_bp`:
  - `POST /api/v1/sessions` (`session:use`, `waddleai.ephemeral_sessions`)
  - `GET /api/v1/sessions` (`session:use`)
  - `GET /api/v1/sessions/<public_id>` (`session:use`)
  - `POST /api/v1/sessions/<public_id>/messages` (`session:use`, SSE stream)
  - `POST /api/v1/sessions/<public_id>/promote` (`workflow:write`, `waddleai.workflow_designer`)
  - `DELETE /api/v1/sessions/<public_id>` (`session:use`)
  All non-SSE endpoints decorated with `@validate_response(...)` dataclasses.
- `tests/unit/management/test_ephemeral_sessions.py` & `tests/unit/management/test_sessions_api.py` (including exact-field-set response-shape regression tests, cross-tenant `403`, Valkey outage `503`, flag-off `404`).

**Files to modify (Wave 2 Coordinator):**
- `services/management/app/api/v1/__init__.py` — Append `sessions` at end of import tuple.

**Verification:**
```bash
pytest tests/unit/management/test_ephemeral_sessions.py tests/unit/management/test_sessions_api.py \
  --cov=services/management/app/services/ephemeral_sessions --cov=services/management/app/api/v1/sessions \
  --cov-branch --cov-fail-under=90 -v
ruff check services/management/app/services/ephemeral_sessions.py services/management/app/api/v1/sessions.py
```

---

### Phase 3: Workflow CRUD, AI Prompt Generator & External Git Sync

**Files to create:**
- `services/management/app/services/workflow_service.py` — Tenant/team-scoped workflow CRUD, immutable `WorkflowRevision` versioning, script bundle validation (path traversal, symlinks, `<= 64 KiB`/file, `<= 20` scripts, secret pattern scan), and Elder export wrapper.
- `services/management/app/services/workflow_generator.py` — AI prompt wizard service calling WaddleAI AIProxy (constrained JSON/YAML schema prompt with available personas, skills, and MCP endpoints for the caller's org) and validating the generated output strictly through `parse_workflow_manifest()`. Fails loud with structured validation errors if generation is invalid.
- `services/management/app/services/workflow_git_sync.py` — External Git repo registration (Fernet `enc:` credentials via `shared.security.credential_encryption`), SSRF URL guard (blocks `file://`, `ext::`, private/loopback CIDRs unless explicitly allowlisted), `TemporaryDirectory` + `0600` `GIT_ASKPASS`/`GIT_SSH_COMMAND` helper cleaned in `finally`, folder-per-workload pull/push (`<slug>/manifest.yaml`, `<slug>/scripts/*`), optimistic `base_commit_sha` conflict check (`409 Conflict`), and OTel `workflow_git_sync_total`.
- `services/management/app/api/v1/workflows.py` — Routes for `/workflows/generate`, `/workflows/validate`, `/workflows` CRUD, `/workflows/<public_id>/export`, `/workflows/git-repos` CRUD + `/pull`, and `/workflows/<public_id>/git-push`, all with `@validate_response` DTOs and license tier checks (`get_tier()` for Pro+ Git sync).
- `tests/unit/management/test_workflow_service.py`, `tests/unit/management/test_workflow_generator.py`, `tests/unit/management/test_workflow_git_sync.py`, `tests/unit/management/test_workflows_api.py`.

**Files to modify (Wave 2 Coordinator):**
- `services/management/app/api/v1/__init__.py` — Append `workflows` at end of import tuple.

**Verification:**
```bash
pytest tests/unit/management/test_workflow_service.py tests/unit/management/test_workflow_generator.py \
  tests/unit/management/test_workflow_git_sync.py tests/unit/management/test_workflows_api.py \
  --cov=services/management/app/services/workflow_service \
  --cov=services/management/app/services/workflow_generator \
  --cov=services/management/app/services/workflow_git_sync \
  --cov=services/management/app/api/v1/workflows --cov-branch --cov-fail-under=90 -v
```

---

### Phase 4: Sandboxed K8s Workload Runner, Runner Image & Helm Baseline

**Files to create:**
- `shared/workflows/__init__.py` & `shared/workflows/runner.py` — `WorkloadRunSpec`, `WorkloadRunStatus`, `WorkloadRunnerDriver` Protocol, and fail-closed validation (no `kata-clh` runtimeClassName; PSA `restricted` assertions).
- `shared/workflows/kubernetes_driver.py` — `KubernetesWorkloadRunnerDriver` creating owner-referenced read-only `ConfigMap` (`manifest.yaml` + `scripts/*`) and single-shot K8s `Job` (`backoffLimit: 0`, `activeDeadlineSeconds`, `ttlSecondsAfterFinished: 300`, `runAsNonRoot: true`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, `capabilities.drop: ["ALL"]`, `seccompProfile: RuntimeDefault`, `automountServiceAccountToken: false`, `emptyDir` `/tmp` `64Mi`), plus polling & cancellation.
- `services/management/app/services/workflow_runner.py` — Orchestrates `POST /api/v1/workflows/<public_id>/runs`, `GET .../runs`, `GET .../runs/<run_id>`, `POST .../runs/<run_id>/cancel` (wired into `workflows.py` or separate `workflow_runs.py` blueprint), failing loud (`503`) if runner driver / isolation namespace is unconfigured. Emits `workflow_runs_total` + `workflow_run_duration_seconds` histogram.
- `images/workload-runner/Dockerfile` & `images/workload-runner/entrypoint.py` & `images/workload-runner/requirements.txt` — Digest-pinned multi-stage rootless Python 3.13 image (`USER 65532:65532`) executing the 5-node DAG topologically over WaddleAI AIProxy + MCP Gateway.
- `k8s/helm/waddleai/templates/workload-runner-namespace.yaml`, `workload-runner-rbac.yaml`, `workload-runner-cnp.yaml`, `workload-runner-tetragon.yaml`.
- `tests/unit/workflows/test_runner_driver.py`, `tests/unit/workflows/test_kubernetes_driver.py`, `tests/helm/test_workload_runner_render.py`.

**Files to modify:**
- `k8s/helm/waddleai/values.yaml` — Add `workloadRunner` block (`enabled: false`, `namespace`, `image` digest placeholder, timeouts, Git SSRF allowlist) and `tetragon.exec.components.workloadRunner` (`mode: enforce`, `allowedExecs: ["/opt/venv/bin/python3", "/bin/sh"]`).
- `.github/workflows/docker-build.yml` — Add `workload-runner` image build/Trivy/Hadolint validation job (PR builds on GitHub-hosted per `devops.md` exception 2; release builds on `dal2alpha`).

**Verification:**
```bash
pytest tests/unit/workflows/ tests/helm/test_workload_runner_render.py \
  --cov=shared/workflows --cov=services/management/app/services/workflow_runner --cov-branch --cov-fail-under=90 -v
helm lint k8s/helm/waddleai
helm template waddleai k8s/helm/waddleai --set workloadRunner.enabled=true --set tetragon.forceRender=true | grep -n "TracingPolicyNamespaced\|CiliumNetworkPolicy"
hadolint images/workload-runner/Dockerfile
```

---

### Phase 5: WebUI — Ephemeral Chat & `@xyflow/react` Workflow Designer

**Files to create:**
- `services/webui/src/api/sessions.js` — Typed API client + SSE stream consumer for `/api/v1/sessions/*`.
- `services/webui/src/api/workflows.js` — API client for `/api/v1/workflows/*`, Git sync, run polling, and Elder export download.
- `services/webui/src/components/workflows/workflowCodec.js` — Bidirectional `workflowToReactFlow` / `reactFlowToWorkflow` + safe YAML (`js-yaml` `JSON_SCHEMA`) import/export helpers.
- `services/webui/src/components/workflows/nodes/` — 5 custom `@xyflow/react` node components (`InputNode.jsx`, `LlmNode.jsx`, `McpToolNode.jsx`, `ScriptNode.jsx`, `OutputNode.jsx`).
- `services/webui/src/components/workflows/AiWizardModal.jsx`, `ScriptEditorDrawer.jsx`, `GitSyncModal.jsx`, `YamlDrawer.jsx`.
- `services/webui/src/pages/EphemeralChat.jsx` & `EphemeralChat.css` — OpenWebUI-style chat interface (`/sessions`) with model selector, MCP tool checkboxes, TTL countdown, purge button, and "Promote to Workflow" action.
- `services/webui/src/pages/WorkflowDesigner.jsx` & `WorkflowDesigner.css` — `@xyflow/react` `12.3.5` canvas (`/workflows`), node palette, inspector panel, YAML import/export, Elder export button, Git pull/push, and ephemeral run execution + live step trace viewer.
- `services/webui/src/test/EphemeralChat.test.jsx`, `services/webui/src/test/WorkflowDesigner.test.jsx`, `services/webui/src/test/workflowCodec.test.js`.

**Files to modify:**
- `services/webui/package.json` & `services/webui/package-lock.json` — Pin `@xyflow/react` (`12.3.5`) and `js-yaml` (`4.1.x`).
- `services/webui/src/App.jsx` & `services/webui/src/components/Header.jsx` — Register `/sessions` ("Ephemeral Chat") and `/workflows` ("Workflows") routes/nav links (flag-aware visibility).

**Verification:**
```bash
npm --prefix services/webui ci
npm --prefix services/webui run lint
npm --prefix services/webui run typecheck
npm --prefix services/webui test -- --coverage
npm --prefix services/webui run build
```

---

### Phase 6: CLI/MCP Parity, Docs, Elder Handoff & Final Pre-Commit Gate

**Files to create / modify:**
- `clients/waddleai-cli/` — Add `waddleai session` and `waddleai workflow` subcommands (`validate`, `export --format elder`, `run`).
- `shared/mcp/tools.py` — Expose flag-gated read/run MCP helpers (`list_workflows`, `run_workflow`) respecting tenant/team authz.
- `docs/docs-site/` & `docs/RELEASE_NOTES.md` & `docs/api/management-api.md` — Document Ephemeral Chat, `AgentWorkflow` YAML schema, Git folder layout, sandboxed runner setup, and the **Elder integration contract** (OIDC machine JWT / SPIFFE mTLS auth, required `session:*` / `workflow:*` scopes, SSE proxying, and OpenAPI schema for `/api/v1/sessions/*` and `/api/v1/workflows/*`).
- `tests/e2e/test_ephemeral_sessions_workflows.spec.ts` — Playwright E2E covering chat session + workflow designer + YAML import/export (`outputDir=/tmp/playwright-waddleai`, cleaned after run).
- `docs/screenshots/` — Freshly captured and visually reviewed screenshots for `/sessions` and `/workflows`.
- Follow-up GitHub issue in `penguintechinc/elder` for native `waddleai.penguintech.io/v1alpha1` `AgentWorkflow` import and direct consumption of WaddleAI's `/api/v1/sessions/*` and `/api/v1/workflows/*` APIs; comment/update `penguintechinc/waddleai#419`.

**Verification (Final Standing Gate):**
```bash
make pre-commit
```
Must pass with:
- Zero `|| true` or masked steps
- `>= 90%` coverage across Python & WebUI
- OTel telemetry smoke check printing explicit non-zero counts (`logs >= 1`, `metrics >= 1`, `histograms >= 1`, `spans >= 1`) + `penguin` logging conformance (`0` hand-rolled print/logging calls)
- Bandit, gitleaks, pip-audit, npm audit, Trivy, Hadolint, ruff, mypy, eslint all passing.

---

## Open Items / Assumptions to Confirm in Review

1. **Git sync egress in restricted clusters:** Tenant Git servers may be internal (`git.internal.corp`); `values.yaml` provides an explicit operator-configured `workloadRunner.allowedGitHosts` / `allowPrivateGitCidrs` opt-in while keeping SSRF blocking on by default. Confirm whether default-deny private IPs with explicit operator allowlist is the desired UX.
2. **Ephemeral Chat model defaults:** Confirm whether `/sessions` should restrict models strictly by existing `ModelAccessPolicy` rules (recommended — already enforced by AIProxy + Management lookup).
3. **Runner image registry/digest:** Phase 4 builds `images/workload-runner/Dockerfile`; `values.yaml` will ship with a placeholder digest until the first `release/v0.5.X` alpha build publishes to `ghcr.io/penguintechinc/waddleai/workload-runner`.
4. **Elder follow-up timing:** Confirm filing the `penguintechinc/elder` issue (covering both `AgentWorkflow` manifest import and direct consumption of WaddleAI's `/api/v1/sessions/*` + `/api/v1/workflows/*` APIs) in Phase 6 (non-blocking for WaddleAI `release/v0.5.X` merge).

---

## Verification Matrix

| Gate | Command / Tool | Pass Criterion |
|---|---|---|
| DAC & Elder Export Unit | `pytest tests/unit/dac/ --cov-branch --cov-fail-under=90` | 100% pass, `>= 90%` branch coverage |
| Alembic Migration 035 | `pytest tests/integration/test_migration_035.py` | Upgrade + downgrade + re-upgrade clean |
| Management API & Git Sync | `pytest tests/unit/management/test_*session* tests/unit/management/test_*workflow* --cov-fail-under=90` | All DTO exact-shape, `403`, `409`, `503` tests pass |
| Helm & Security Policies | `helm lint`, `helm template` + `pytest tests/helm/test_workload_runner_render.py` | PSA `restricted`, CNP egress-only, Tetragon `enforce`, zero Kata |
| Runner Image Scan | `hadolint` + `trivy image` | 0 High/Critical CVEs, 0 root user findings |
| WebUI & ReactFlow | `npm --prefix services/webui run lint && npm run typecheck && npm test -- --coverage` | 0 warnings, `>= 90%` coverage |
| E2E & Screenshots | Playwright (`outputDir=/tmp/playwright-waddleai`) + visual check | Pass + `/tmp/playwright-waddleai` cleaned |
| Full Pre-Commit + OTel | `make pre-commit` | Exit 0, OTel `logs>=1`, `metrics>=1`, `histograms>=1` printed |
