# AI Sandbox Stage 1 (WaddleAI control plane) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let WaddleAI manage AI sandbox policies, enrolled machines, status and audit through its API, MCP server, web UI and CLI.

**Architecture:** Pure policy validation and merging live in `shared/ai_sandbox/`, used by both the management API and the proxy's MCP server. Management exposes admin routes (user scopes) and agent routes (machine credential only) under `/api/v1/ai-sandbox`. Machines always call in; WaddleAI never connects out.

**Tech Stack:** Python 3.13, Quart, quart-schema, penguin-dal, SQLAlchemy + Alembic, FastMCP, React 18 + Vite, Rust (clap), pytest, vitest.

**Spec:** `docs/superpowers/specs/2026-12-24-ai-sandbox-design.md`

## Global Constraints

- Base branch `release/v0.5.X`. Work stays on `PenguinzTech/feature/gvisor`.
- The user authorised local commits per task and periodic pushes of this branch (2026-12-24). Do not open a PR without being asked.
- Feature flag `waddleai.ai_sandbox`, default OFF.
- No import from, table shared with, or dependency on hooks code (`hooks.py`, `hook_rules.py`, `shared/security/hooks_*`).
- Lower scopes only tighten: global -> org -> team.
- Policies hold secret *names*, never values. Secret values never reach WaddleAI.
- Database access at runtime goes through penguin-dal inside `asyncio.to_thread`; MCP adapters follow `DbHubAdminService`.
- Migration `035_ai_sandbox`, `down_revision = "034_llamacpp_rotation_lease"`. If another 035 lands first, renumber.
- Every file under 25,000 characters. `make lint` clean. Coverage stays at or above 90% with branches.
- Machine responses use the `{status, data, meta}` envelope.

## Review Focus

1. **Two policies with no program in common.** An empty `binaries` list means *any* program in gshell, so the merged endpoint must be dropped, never emitted with `[]`. (Task 1)
2. **Feature flag off, or an outage, while machines are enrolled.** Agent routes return 503, never 401/410, so machines keep their last policy and are not treated as revoked. (Task 5)
3. **Rotation response lost in transit.** The old credential works until the new one is first used, so the machine is not locked out. (Task 4)
4. **Audit batch uploaded twice after a timeout.** Events are stored once. (Task 5)
5. **Another tenant's machine or team ID.** The answer is 404, identical to a missing ID. (Tasks 3, 4)

## File Structure

| File | Responsibility |
|---|---|
| `shared/ai_sandbox/__init__.py` | Public exports |
| `shared/ai_sandbox/document.py` | Policy document types and validation |
| `shared/ai_sandbox/merge.py` | Tighten-only merge, wire rendering, ETag |
| `shared/ai_sandbox/credentials.py` | Token generation, parsing, hashing |
| `services/management/app/models_ai_sandbox.py` | Tables (keeps the 1,500+ line models file from growing) |
| `services/management/app/api/v1/_ai_sandbox_common.py` | Blueprint, flag gate, org/team access checks |
| `services/management/app/api/v1/ai_sandbox_policies.py` | Policy routes |
| `services/management/app/api/v1/ai_sandbox_machines.py` | Enrollment tokens, machines, sandboxes, audit search |
| `services/management/app/api/v1/ai_sandbox_agent.py` | Machine-facing routes and `require_machine` |
| `shared/mcp/ai_sandbox_adapter.py` | MCP database adapter |
| `services/webui/src/pages/AiSandbox.jsx`, `.css` | Admin page |
| `clients/waddleai-cli/src/ai_sandbox.rs` | CLI commands |

---

### Task 1: Policy document and tighten-only merge

**Files:**
- Create: `shared/ai_sandbox/__init__.py`, `shared/ai_sandbox/document.py`, `shared/ai_sandbox/merge.py`
- Test: `tests/unit/ai_sandbox/test_document.py`, `tests/unit/ai_sandbox/test_merge.py`

**Interfaces (Produces):**

```python
class PolicyError(ValueError): path: str   # dotted path, e.g. "network.endpoints[0].port"

@dataclass(slots=True, frozen=True)
class Endpoint: host: str; port: int; binaries: tuple[str, ...]; allow_private: bool

@dataclass(slots=True, frozen=True)
class SandboxPolicy:                       # None = "not set at this scope, inherit"
    endpoints: tuple[Endpoint, ...] | None
    read_only: tuple[str, ...] | None
    read_write: tuple[str, ...] | None
    deny: tuple[str, ...]                  # always additive, default ()
    env_pass_through: tuple[str, ...] | None
    credentials: tuple[str, ...] | None    # secret names
    mcp_servers: tuple[str, ...] | None    # server names
    cpus: int | None; mem_mib: int | None; pids_max: int | None; nofile: int | None

def parse_policy(document: object) -> SandboxPolicy        # raises PolicyError
def merge_policies(layers: Sequence[SandboxPolicy]) -> SandboxPolicy   # most general first
def effective_document(policy: SandboxPolicy) -> dict[str, Any]
def policy_etag(document: Mapping[str, Any]) -> str        # sha256 hex of canonical JSON
```

Stored document shape (`version` must be 1; every other key optional):

```json
{"version": 1,
 "network": {"endpoints": [{"host": "*.github.com", "port": 443, "binaries": ["/usr/bin/git"], "allow_private": false}]},
 "filesystem": {"read_only": ["/usr"], "read_write": ["/tmp"], "deny": ["~/.ssh"]},
 "env": {"pass_through": ["TERM"]},
 "credentials": ["anthropic"], "mcp_servers": ["safe-fetch"],
 "resources": {"cpus": 4, "mem_mib": 4096, "pids_max": 1024, "nofile": 65536}}
```

Merge rules:
- A field set by no layer renders as empty (`[]`), so nothing is allowed. Unset resources render as gshell's defaults: 4, 4096, 1024, 65536.
- Lists intersect across the layers that set them. `deny` is a union. Resources take the minimum.
- Endpoints intersect pairwise: same port, and hosts equal or one covered by the other's `*.` pattern; keep the narrower host. `*.x.com` does not cover `x.com`. `allow_private` is true only if both are.
- Endpoint programs: an empty list means any program, so empty ∩ list = list. If both lists are non-empty with nothing in common, drop the endpoint.
- Filesystem lists intersect by path containment, keeping the deeper path. A parent `read_only` also covers a child's `read_only` only; it never permits `read_write`.
- The gVisor safety switches (`enforce_tls_sni`, `enforce_binary_identity`, `guest_landlock`, `protect_git_hooks`) are not configurable. `effective_document` always emits all four as `true`.

- [ ] **Step 1: Write failing tests**

```python
def ep(host, *bins, port=443, private=False):
    return {"host": host, "port": port, "binaries": list(bins), "allow_private": private}

def merged(*docs):
    return effective_document(merge_policies([parse_policy({"version": 1, **d}) for d in docs]))

def net(*eps): return {"network": {"endpoints": list(eps)}}

def test_disjoint_binaries_drop_endpoint_not_widen():
    out = merged(net(ep("a.com", "/usr/bin/git")), net(ep("a.com", "/usr/bin/curl")))
    assert out["network"]["endpoints"] == []

def test_empty_binaries_means_any_so_child_list_wins():
    out = merged(net(ep("a.com")), net(ep("a.com", "/usr/bin/git")))
    assert out["network"]["endpoints"][0]["binaries"] == ["/usr/bin/git"]

def test_child_cannot_add_host():
    assert merged(net(ep("a.com")), net(ep("evil.com")))["network"]["endpoints"] == []

def test_broader_child_is_narrowed_to_parent():
    out = merged(net(ep("api.a.com")), net(ep("*.a.com")))
    assert [e["host"] for e in out["network"]["endpoints"]] == ["api.a.com"]

def test_wildcard_does_not_cover_apex():
    assert merged(net(ep("*.a.com")), net(ep("a.com")))["network"]["endpoints"] == []

def test_allow_private_needs_both():
    out = merged(net(ep("a.com", private=False)), net(ep("a.com", private=True)))
    assert out["network"]["endpoints"][0]["allow_private"] is False

def test_no_layers_allows_nothing():
    out = merged()
    assert out["network"]["endpoints"] == [] and out["credentials"] == []

def test_unset_inherits_but_empty_list_blocks():
    assert merged({"credentials": ["x"]}, {})["credentials"] == ["x"]
    assert merged({"credentials": ["x"]}, {"credentials": []})["credentials"] == []

def test_deny_unions_and_resources_take_minimum():
    out = merged({"filesystem": {"deny": ["/a"]}, "resources": {"cpus": 4}},
                 {"filesystem": {"deny": ["/b"]}, "resources": {"cpus": 8}})
    assert out["filesystem"]["deny"] == ["/a", "/b"] and out["resources"]["cpus"] == 4

def test_child_path_must_be_inside_parent():
    out = merged({"filesystem": {"read_write": ["/work"]}},
                 {"filesystem": {"read_write": ["/work/app", "/workshop", "/etc"]}})
    assert out["filesystem"]["read_write"] == ["/work/app"]

@pytest.mark.parametrize("doc,path", [
    ({"version": 2}, "version"),
    ({"version": 1, "gvisor": {}}, "gvisor"),
    ({"version": 1, "network": {"endpoints": [ep("a.com", port=0)]}}, "network.endpoints[0].port"),
    ({"version": 1, "network": {"endpoints": [ep("*")]}}, "network.endpoints[0].host"),
    ({"version": 1, "network": {"endpoints": [ep("a.*.com")]}}, "network.endpoints[0].host"),
    ({"version": 1, "filesystem": {"read_only": ["/a/../etc"]}}, "filesystem.read_only[0]"),
    ({"version": 1, "resources": {"cpus": True}}, "resources.cpus"),
    ({"version": 1, "credentials": ["sk-ant-secret value"]}, "credentials[0]"),
])
def test_invalid_documents_name_the_bad_field(doc, path):
    with pytest.raises(PolicyError) as err:
        parse_policy(doc)
    assert err.value.path == path
```

Also assert `policy_etag` is unchanged by key order, and that merging `[a, b, c]` equals merging `[merge([a, b]), c]`.

- [ ] **Step 2: Run** `pytest tests/unit/ai_sandbox -v --no-cov`. Expected: import error.
- [ ] **Step 3: Implement.** Names match `^[a-z0-9][a-z0-9_-]{0,62}$`. Paths must be absolute or start with `~/`, with no `..` segment. Hosts are lowercased and a trailing dot removed. A document over 256 KiB as JSON is rejected with path `""`. Output lists are sorted and de-duplicated.
- [ ] **Step 4: Run** the same command. Expected: all pass.
- [ ] **Step 5: Commit** `feat(ai-sandbox): add policy document and tighten-only merge`

---

### Task 2: Tables, scopes and flag

**Files:**
- Create: `services/management/app/models_ai_sandbox.py`, `services/management/alembic/versions/035_ai_sandbox.py`
- Modify: `services/management/app/models_sqlalchemy.py` (import the new module so `init_schema()` sees it), `shared/auth/permissions.py`, `shared/auth/rbac.py`, `rust/crates/auth/src/scopes_generated.rs` (generated)
- Test: `tests/unit/management/test_migration_035_ai_sandbox.py`, `tests/unit/management/test_scope_authz.py`

**Interfaces (Produces):**

| Table | Columns beyond `id` |
|---|---|
| `ai_sandbox_policies` | `scope_type` (`global`/`org`/`team`), `scope_key` unique (`global`, `org:7`, `team:3`), `organization_id` null, `team_id` null, `document` JSON, `revision` int, `updated_by`, `created_at`, `updated_at` |
| `ai_sandbox_policy_revisions` | `policy_id`, `revision`, `document`, `deleted` bool, `changed_by`, `created_at`; unique (`policy_id`, `revision`) |
| `ai_sandbox_enrollment_tokens` | `organization_id`, `team_id` null, `token_hash` unique, `label`, `created_by`, `expires_at`, `used_at` null, `revoked_at` null, `created_at` |
| `ai_sandbox_machines` | `public_id` UUID unique, `organization_id`, `team_id` null, `name`, `platform`, `module_version`, `credential_hash`, `pending_credential_hash` null, `credential_expires_at`, `applied_etag` null, `last_error` null, `last_seen_at` null, `revoked_at` null, `created_at` |
| `ai_sandbox_instances` | `machine_id`, `sandbox_id`, `agent`, `state` (`running`/`stopped`), `started_at`, `stop_requested_at` null, `stop_requested_by` null, `updated_at`; unique (`machine_id`, `sandbox_id`) |
| `ai_sandbox_audit_events` | `machine_id`, `organization_id`, `event_id`, `occurred_at`, `sandbox_id`, `host`, `port`, `binary_path`, `allowed`, `matched_rule`, `reason`, `received_at`; unique (`machine_id`, `event_id`); index (`organization_id`, `occurred_at`) |

`policy_revisions.policy_id` has no foreign key, so history outlives a deleted policy. Workspace paths and user names are deliberately not stored.

Permissions:

| Name | Value | Roles |
|---|---|---|
| `AI_SANDBOX_READ` | `ai_sandbox:read` | admin, resource_manager |
| `AI_SANDBOX_POLICY_WRITE` | `ai_sandbox_policy:write` | admin, resource_manager |
| `AI_SANDBOX_MACHINE_WRITE` | `ai_sandbox_machine:write` | admin, resource_manager |
| `AI_SANDBOX_ADMIN` | `ai_sandbox:admin` | admin only: global policy and cross-org access |

- [ ] **Step 1: Write failing tests.** Follow `test_migration_034_llamacpp_rotation_lease.py`: upgrade creates all six tables, downgrade removes them, and upgrading twice does nothing. Add the first three scopes to `_B_TIER_SCOPES` and `AI_SANDBOX_ADMIN` to `_MIGRATED_SCOPES`.
- [ ] **Step 2: Run** `pytest tests/unit/management/test_migration_035_ai_sandbox.py tests/unit/management/test_scope_authz.py -v --no-cov`. Expected: FAIL.
- [ ] **Step 3: Implement** tables, migration and permissions, then run `python rust/scripts/gen-rbac-scopes.py`.
- [ ] **Step 4: Run** the tests again plus `python rust/scripts/gen-rbac-scopes.py --check`. Expected: pass, exit 0.
- [ ] **Step 5: Commit** `feat(ai-sandbox): add schema and permission scopes`

---

### Task 3: Policy API

**Files:**
- Create: `services/management/app/api/v1/_ai_sandbox_common.py`, `services/management/app/api/v1/ai_sandbox_policies.py`
- Modify: `services/management/app/__init__.py` (`register_blueprints`), `tests/unit/management/test_scope_authz.py` (audited route count)
- Test: `tests/unit/management/test_ai_sandbox_policies_api.py`

**Interfaces:**
- Consumes: Task 1 functions, Task 2 tables and permissions.
- Produces:

```python
AI_SANDBOX_FLAG = "waddleai.ai_sandbox"
ai_sandbox_bp: Blueprint                         # url_prefix "/api/v1/ai-sandbox"
def require_ai_sandbox_enabled(f)                # admin routes: flag off -> 404
def is_platform_admin() -> bool                  # holds AI_SANDBOX_ADMIN
def org_filter() -> int | None                   # caller's org; None only for platform admin
def load_layers(database: DB, org_id: int, team_id: int | None) -> list[SandboxPolicy]  # sync
```

| Route | Scope | Notes |
|---|---|---|
| `GET /policies` | READ | Own org plus the global policy; platform admin sees all |
| `PUT /policies` | POLICY_WRITE | Body `{scope_type, organization_id?, team_id?, document, expected_revision?}`; 201 created, 200 updated |
| `DELETE /policies/<int:id>` | POLICY_WRITE | Writes a revision with `deleted=true` |
| `GET /policies/<int:id>/revisions` | READ | Newest first, paginated |
| `GET /policies/effective?organization_id=&team_id=` | READ | `{document, etag}` after merging |

Rules: `global` writes and deletes require `AI_SANDBOX_ADMIN` (403 otherwise). A non-admin's `organization_id` is always taken from the token. An org or team the caller cannot access returns 404. A mismatched `expected_revision` returns 409. `PolicyError` returns 400 with `{"error": message, "field": path}`.

- [ ] **Step 1: Write failing tests** named: `test_requires_auth` (401), `test_user_without_scope_refused` (403), `test_flag_off_returns_404`, `test_resource_manager_cannot_write_global` (403), `test_resource_manager_org_id_comes_from_token` (body says org 99, row saved with the token's org), `test_other_tenant_team_is_404`, `test_missing_and_foreign_policy_responses_are_identical`, `test_stale_revision_is_409`, `test_update_appends_revision`, `test_delete_keeps_history`, `test_invalid_document_names_field` (400, `field == "version"`), `test_effective_merges_global_org_team`.
- [ ] **Step 2: Run** `pytest tests/unit/management/test_ai_sandbox_policies_api.py -v --no-cov`. Expected: FAIL.
- [ ] **Step 3: Implement.** Policy row and revision row are written in one transaction, and the update is conditional on the current revision.
- [ ] **Step 4: Run** the same command plus `test_scope_authz.py`. Expected: pass.
- [ ] **Step 5: Commit** `feat(ai-sandbox): add policy API`

---

### Task 4: Enrollment and machine credentials

**Files:**
- Create: `shared/ai_sandbox/credentials.py`, `services/management/app/api/v1/ai_sandbox_machines.py`, `services/management/app/api/v1/ai_sandbox_agent.py`
- Modify: `services/management/app/__init__.py`, `tests/unit/management/test_scope_authz.py`
- Test: `tests/unit/ai_sandbox/test_credentials.py`, `tests/unit/management/test_ai_sandbox_machines_api.py`, `tests/unit/management/test_ai_sandbox_agent_auth.py`

**Interfaces (Produces):**

```python
def new_enrollment_token() -> tuple[str, str]                 # ("wase_<secret>", sha256 hex)
def new_machine_credential(public_id: str) -> tuple[str, str] # ("wasm_<public_id>.<secret>", sha256 hex)
def parse_machine_credential(raw: str) -> tuple[str, str] | None   # (public_id, hash of raw)
def require_machine(f)                                        # sets g.machine; never sets g.user
```

Secrets are `secrets.token_urlsafe(32)`. Hashes are compared with `hmac.compare_digest`. SHA-256 is enough because the secrets are 256-bit random values, not passwords.

| Route | Auth | Notes |
|---|---|---|
| `POST /enrollment-tokens` | MACHINE_WRITE | Body `{label, team_id?, expires_in_hours}` (1 to 168, default 24). Token shown once |
| `GET /enrollment-tokens`, `DELETE /enrollment-tokens/<int:id>` | MACHINE_WRITE | Never returns the token or its hash |
| `GET /machines` | READ | Filters `team_id`, `status` (`active`/`stale`/`revoked`; stale = not seen for 15 minutes) |
| `POST /machines/<uuid>/revoke` | MACHINE_WRITE | Idempotent |
| `POST /agent/enroll` | Bearer enrollment token | Body `{name, platform, module_version}`. Returns `{machine_id, credential, expires_at}` |
| `POST /agent/credential/rotate` | machine | Returns a new credential; old one stays valid until the new one is first used |

`require_machine` answers: missing, malformed, unknown or expired credential 401; revoked machine 410; flag off 503 with `{"error": "feature_disabled"}`. Credentials last 90 days.

- [ ] **Step 1: Write failing tests** named: `test_enrollment_token_is_single_use` (second use 401), `test_concurrent_enroll_creates_one_machine`, `test_expired_or_revoked_token_is_401`, `test_lists_never_contain_secrets`, `test_old_credential_works_until_new_one_used`, `test_rotating_twice_replaces_the_pending_credential`, `test_revoked_machine_is_410`, `test_foreign_machine_revoke_is_404`, `test_flag_off_is_503_not_401`, `test_machine_credential_rejected_by_user_routes` (parametrised over `/api/v1/users`, `/api/v1/ai-sandbox/policies`, `/api/v1/ai-sandbox/machines`: 401), `test_user_jwt_rejected_by_agent_routes` (401), `test_credential_never_logged` (caplog).
- [ ] **Step 2: Run** the three test files with `--no-cov`. Expected: FAIL.
- [ ] **Step 3: Implement.** Claim an enrollment token with a conditional update (`used_at IS NULL AND revoked_at IS NULL AND expires_at > now`) and continue only if exactly one row changed. The new machine inherits the token's org and team.
- [ ] **Step 4: Run** again. Expected: pass.
- [ ] **Step 5: Commit** `feat(ai-sandbox): add machine enrollment and credentials`

---

### Task 5: Sync, status, audit and stop requests

**Files:**
- Modify: `services/management/app/api/v1/ai_sandbox_agent.py`, `services/management/app/api/v1/ai_sandbox_machines.py`, `services/management/app/audit.py`
- Test: `tests/unit/management/test_ai_sandbox_agent_sync.py`, `tests/unit/management/test_ai_sandbox_sandboxes_api.py`, `tests/integration/test_ai_sandbox_acceptance.py`

**Interfaces:**
- Consumes: `require_machine`, `load_layers`, `merge_policies`, `effective_document`, `policy_etag`.
- Produces (the contract stage 2 builds against):

| Route | Contract |
|---|---|
| `GET /agent/sync` | 200 `{policy, etag, poll_interval_s: 300, max_stale_s: 604800, stop_sandbox_ids}`. 304 when `If-None-Match` equals the response ETag |
| `POST /agent/status` | `{applied_etag, last_error?, sandboxes: [{sandbox_id, agent, state, started_at}]}`; max 200 sandboxes. The list is complete: rows not listed become `stopped` |
| `POST /agent/audit` | `{events: [{event_id, occurred_at, sandbox_id, host, port, binary_path?, allowed, matched_rule?, reason}], dropped}`; max 500 events. Returns `{accepted, duplicates}` |
| `GET /sandboxes` | READ. Filters `machine_id`, `state` |
| `POST /machines/<uuid>/sandboxes/<sandbox_id>/stop` | MACHINE_WRITE. 202; shown as pending until status reports `stopped` |
| `GET /audit` | READ. Filters `machine_id`, `allowed`, `since`, `until` |

The response ETag covers the policy **and** the pending stop list, so a stop request is never hidden behind a 304. `applied_etag` refers to the policy's own `etag` field.

- [ ] **Step 1: Write failing tests** named: `test_sync_returns_merged_policy`, `test_sync_304_when_unchanged`, `test_pending_stop_defeats_304`, `test_sync_flag_off_is_503`, `test_sync_database_error_is_5xx_not_401`, `test_status_marks_missing_sandboxes_stopped`, `test_status_only_touches_own_machine`, `test_audit_batch_retry_is_deduplicated` (same batch twice: second returns `accepted == 0`), `test_same_event_id_from_two_machines_both_stored`, `test_audit_over_500_is_413`, `test_audit_event_time_is_bounded` (more than 24 hours ahead: 400), `test_stop_foreign_machine_is_404`, `test_audit_search_is_org_scoped`, `test_agent_polling_writes_no_admin_audit_rows`, `test_enroll_still_writes_admin_audit_row`.
- [ ] **Step 2: Run** both unit files with `--no-cov`. Expected: FAIL.
- [ ] **Step 3: Implement.** In `audit.py`, skip `/api/v1/ai-sandbox/agent/` except `/enroll`; otherwise each poll adds an `audit_log` row. Each audit upload also deletes that machine's events older than `AI_SANDBOX_AUDIT_RETENTION_DAYS` (default 30). Log `dropped` as a warning and count it in the metric `waddleai_ai_sandbox_audit_dropped_total`.
- [ ] **Step 4: Write the integration test** against Postgres: create global, org and team policies, enroll, sync, report status, upload audit, request a stop, see it in the next sync, report it stopped, revoke, then get 410.
- [ ] **Step 5: Run** `pytest tests/unit/management -k ai_sandbox -v --no-cov` and `pytest tests/integration/test_ai_sandbox_acceptance.py -v`. Expected: pass, no skips.
- [ ] **Step 6: Commit** `feat(ai-sandbox): add machine sync, status and audit`

---

Tasks 6 to 9 (MCP, web UI, CLI, OpenAPI and docs) continue in `2026-12-24-ai-sandbox-stage1b-surfaces.md`.

## Not in this plan

- The penguind module, native module installation, the user component and the `gshell` port (stages 2 and 3, planned separately).
- Rejecting local overlays and enforcing the policy on the machine (stage 3). Stage 1 delivers policy; nothing enforces it yet.
- An independent security review of enrollment and machine authentication, recommended before the flag is turned on anywhere.
