# AI Sandbox Stage 1b (MCP, web UI, CLI, docs) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Expose the AI sandbox API from Tasks 1 to 5 through MCP, the web UI and the CLI.

Continues `2026-12-24-ai-sandbox-stage1-waddleai.md`. Its Global Constraints, Review Focus and File Structure apply here too. Tasks 1 to 5 must be done first.

---

### Task 6: MCP admin tools

**Files:**
- Create: `shared/mcp/ai_sandbox_adapter.py`
- Modify: `shared/mcp/tools.py` (protocol, `AdminTools` methods), `shared/mcp/server.py` (tool name sets), `proxy/apps/proxy_server/mcp_mount.py` (wiring)
- Test: `tests/unit/mcp/test_ai_sandbox_tools.py`, `tests/unit/mcp/test_server.py`

**Interfaces (Produces):** `AiSandboxAdminService` protocol, `DbAiSandboxAdminService(db)`, and these `/mcp/admin` tools:
- Read: `list_ai_sandbox_policies`, `get_ai_sandbox_effective_policy`, `list_ai_sandbox_machines`, `list_ai_sandboxes`, `search_ai_sandbox_audit`.
- Write: `manage_ai_sandbox_policy(action, scope_type, org_id, team_id, document, expected_revision)`, `revoke_ai_sandbox_machine(machine_id)`, `stop_ai_sandbox(machine_id, sandbox_id)`.

Enrollment tokens are deliberately not exposed: a secret must not enter a model's context.

- [ ] **Step 1: Write failing tests** named: `test_flag_off_disables_every_tool`, `test_write_tools_need_fresh_session`, `test_policy_write_uses_shared_validation` (unknown key raises `PolicyError`), `test_policy_write_appends_revision`, `test_no_tool_output_contains_hashes`, `test_not_on_user_server`.
- [ ] **Step 2: Run** `pytest tests/unit/mcp -v --no-cov`. Expected: the new tests FAIL.
- [ ] **Step 3: Implement** using `_DbHelperMixin` with bound parameters only.
- [ ] **Step 4: Run** again. Expected: pass.
- [ ] **Step 5: Commit** `feat(ai-sandbox): add MCP admin tools`

---

### Task 7: Web UI page

**Files:**
- Create: `services/webui/src/pages/AiSandbox.jsx`, `services/webui/src/pages/AiSandbox.css`, `services/webui/src/test/AiSandbox.test.jsx`
- Modify: `services/webui/src/api/adminApi.js`, `services/webui/src/App.jsx`, `services/webui/src/components/Header.jsx`

Route `/ai-sandbox`, nav label "AI Sandbox", placed after "Agent Hooks" as a separate entry. Tabs:
- **Policies:** list by scope, JSON document editor, revision history, and an effective-policy preview.
- **Machines:** name, platform, status, last seen, whether the current policy is applied, revoke, and "Create enrollment token" (shown once, with a copy button).
- **Sandboxes:** agent, machine, state, and Stop. After a stop request, show "Stopping at next check-in".
- **Audit:** denied connections by default, with filters.

- [ ] **Step 1: Write failing tests** named: `shows disabled notice when API returns 404`, `shows field error from a 400 next to the editor`, `reloads on 409 without discarding the draft`, `shows enrollment token once and clears it on close`, `shows pending stop`, `hides global policy edit without the ai_sandbox:admin scope`, `confirms before revoke`.
- [ ] **Step 2: Run** `cd services/webui && npx vitest run src/test/AiSandbox.test.jsx`. Expected: FAIL.
- [ ] **Step 3: Implement** following `SecurityPolicies.jsx`. If the session does not expose scopes to the page, use `user.role` for display only; the API stays the authority.
- [ ] **Step 4: Run** the test again, then `npm run lint` and `npm run build`. Expected: pass.
- [ ] **Step 5: Commit** `feat(ai-sandbox): add web UI page`

---

### Task 8: CLI

**Files:**
- Create: `clients/waddleai-cli/src/ai_sandbox.rs`
- Modify: `clients/waddleai-cli/src/cli.rs`, `src/lib.rs`, `src/main.rs`, `README.md`
- Test: in `ai_sandbox.rs`, mocked as in `security_policies.rs`

Commands under `waddleai ai-sandbox`:
- `policy list | set --scope <global|org|team> [--org ID] [--team ID] --file PATH [--expected-revision N] | delete ID | history ID | effective [--org ID] [--team ID]`
- `machine list | revoke ID`
- `token create --label L [--team ID] [--expires-in-hours N] | list | revoke ID`
- `sandbox list | stop MACHINE_ID SANDBOX_ID`
- `audit [--machine ID] [--allowed BOOL] [--since T] [--until T]`

- [ ] **Step 1: Write failing tests:** one per command asserting method, path and body, plus `set_reports_field_from_400` and `token_create_prints_token_once_to_stdout`.
- [ ] **Step 2: Run** `cargo test ai_sandbox` in `clients/waddleai-cli`, with the shared `CARGO_TARGET_DIR`. Expected: FAIL.
- [ ] **Step 3: Implement.** `--file -` reads standard input.
- [ ] **Step 4: Run** `cargo test`, `cargo clippy -- -D warnings`, `cargo fmt --check`. Expected: pass.
- [ ] **Step 5: Commit** `feat(cli): add ai-sandbox commands`

---

### Task 9: OpenAPI, independence check and docs

**Files:**
- Create: `docs/docs-site/docs/administration/ai-sandbox.md`, `tests/unit/ai_sandbox/test_independence.py`
- Modify: `openapi/v1.yaml` (generated), `docs/RELEASE_NOTES.md`, the docs-site nav, and the AM28 text in `docs/superpowers/plans/2026-11-05-vllm-ray-gpu-fleet-01b-amendments.md` and `docs/docs-site/docs/deployment/production-checklist.md`

- [ ] **Step 1: Write the independence tests.** `test_no_cross_imports`: parse every sandbox and hooks source file with `ast` and assert neither imports the other. `test_flags_are_independent`: with only `waddleai.ai_sandbox` on, sandbox policies return 200 and hook evaluation takes its flag-off path; then the reverse.
- [ ] **Step 2: Run** `pytest tests/unit/ai_sandbox/test_independence.py -v --no-cov`. Expected: pass. Temporarily add a hooks import, confirm the test fails, then remove it.
- [ ] **Step 3: Run** `make generate-openapi && make openapi-lint`. Expected: no errors, all `/ai-sandbox` routes present.
- [ ] **Step 4: Write the admin guide.** Cover scopes and merging, enrollment, stop delay, offline and revoked behaviour, and the limits from the spec: users can still run an agent unsandboxed, and machine reports are self-reported. State that machines need the `penguin-ai-sandbox` module, which is not released yet. Change AM28 to say Kata covers in-cluster pods and gVisor covers endpoint sandboxes.
- [ ] **Step 5: Run the full gate:** `make lint`, `make test-unit`, `make test-integration`, `make test-security`. Expected: all pass, coverage at or above 90%.
- [ ] **Step 6: Commit** `docs(ai-sandbox): add OpenAPI, admin guide and independence tests`
