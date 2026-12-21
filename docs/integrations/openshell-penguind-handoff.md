# OpenShell Server & `penguind` Client Module Handoff

This document defines the contract between WaddleAI's bundled **OpenShell Server** (`ai-openshell/openshell` gateway) and the **OpenShell Client Module** (`clients/openshell-client`) wired into `penguind` (`crates/penguin-module-waddleai` in the `penguin` repository).

## 1. Server Cluster Integration (WaddleAI Helm Chart & Bundles)

OpenShell Gateway is bundled into `k8s/helm/waddleai/` behind `.Values.openshell.enabled` (default `false`) and PostHog feature flag `waddleai.openshell` (default OFF):

- **Templates**:
  - `openshell-configmap.yaml` — renders `/etc/openshell/gateway.toml` (non-secret runtime/policy config)
  - `openshell-deployment.yaml` — rootless, read-only rootfs, `RuntimeDefault` seccomp, `capabilities.drop: [ALL]`, OTel OTLP env vars, SPIFFE ID reservation
  - `openshell-service.yaml` — ClusterIP exposing `grpc` (`17670`) and `http` (`17671`)
  - `openshell-pdb.yaml` — optional PodDisruptionBudget
  - `openshell-network-policy.yaml` — `CiliumNetworkPolicy` (ingress from `waddleai-management`, `waddleai-proxy`, and gateway; egress to `kube-dns`, `waddleai-proxy`, `postgres`, and OTLP collector; mirror egress rule from `waddleai-management`)
  - `tetragon-exec-policy.yaml` — enforced `TracingPolicyNamespaced` binary allowlist for the `openshell` component
- **Service discovery**: When `openshell.enabled=true`, `management-deployment.yaml` injects `OPENSHELL_GATEWAY_URL=http://<release>-openshell:17670`.
- **Reserved SPIFFE ID**: `spiffe://penguintech.io/<env>/waddleai-openshell`

### Foundation v0.8 Bundle Flags

OpenShell server and app capabilities are packaged as separate Foundation v0.8 bundles, each gated behind its own default-OFF PostHog feature flag:

| Bundle | Feature Flag | Scope |
|---|---|---|
| `openshell-service` | `waddleai.service.openshell` | Bundled gateway service, policy linting, and server-side runtime controls |
| `openshell-app` | `waddleai.app.openshell` | WebUI/app-layer OpenShell configuration and operator surfaces |

Both flags default to OFF until enabled for the target organization.

## 2. Management API & WebUI Configuration

Admins configure the tenant's OpenShell server via the WaddleAI WebUI (`/openshell`, visible when `waddleai.openshell` is enabled):

| Endpoint | Method | Scope | Purpose |
|---|---|---|---|
| `/api/v1/openshell/flags` | `GET` | Authenticated | Returns `{"openshell": bool}` for UI gating |
| `/api/v1/openshell/config` | `GET` | `openshell:admin` | Read tenant OpenShell server & policy config (defaults mirror `admin/config/openshell/`) + rendered `gateway.toml` & `agent-policy.yaml` |
| `/api/v1/openshell/config` | `PUT` | `openshell:admin` | Deep-merge partial/full updates to any toggle or field (`compute`, `network`, `credentials`, `filesystem`, `display`, `landlock`, `safe_fetch`, `sandbox_runtime`, etc.) |
| `/api/v1/openshell/config/reset` | `POST` | `openshell:admin` | Reset tenant config to PenguinTech base defaults |
| `/api/v1/openshell/client-profile` | `GET` | Authenticated | Machine-readable bootstrap profile (`landlock`, `safe_fetch`, `sandbox_runtime`, rendered `gateway.toml`/`agent-policy.yaml`) for `penguind` |
| `/api/v1/openshell/policy/lint` | `POST` | Authenticated | Lint a submitted `policy_yaml` (or the active tenant policy when omitted) |
| `/api/v1/openshell/bundles` | `GET` | Authenticated | List available OpenShell Foundation bundles (`openshell-service`, `openshell-app`) |

### MCP & CLI Surfaces
- **MCP (`/mcp/admin`)**: `get_openshell_config`, `update_openshell_config`, `reset_openshell_config`
- **CLI (`waddleai`)**:
  - `waddleai openshell get [--gateway-toml|--policy-yaml]`
  - `waddleai openshell set [--json|--file|--enabled|--vcpus|--display-enabled|--display-backend|--wayland-display|--x11-display|--xdg-runtime-dir|...]`
  - `waddleai openshell reset`
  - `waddleai openshell profile`
  - `waddleai openshell lint [--file <policy.yaml>]`
  - `waddleai openshell bundles`
  - `waddleai openshell sandbox --claude|--codex|--agy|--opencode|--agent <name> [--image <path>] [--policy <path>] [--workdir <dir>] [--gateway <url>] [--keep] [--dry-run] [-- <agent args...>]`
  - `waddleai sandbox ...` (top-level alias for `waddleai openshell sandbox`)

### Display & Headless Keyring Behavior (Ubuntu 26.04 LTS Defaults)
- `display` defaults target **Ubuntu 26.04 LTS**: `backend: "wayland"`, `wayland_display: "wayland-0"`, `x11_display: ":0"`, `xdg_runtime_dir: "/run/user/1000"`, `enabled: false`, `disable_dbus_keyring_when_headless: true`.
- When `display.enabled` is `false` (or `backend == "headless"`) and `disable_dbus_keyring_when_headless` is `true`, launchers clear `DBUS_SESSION_BUS_ADDRESS` and start a private VM-local `dbus-run-session` with `gnome-keyring-daemon --start --components=secrets` backed by pre-seeded mode-`0700`/`0600` keyring files under `~/<dotdir>/xdg-data/keyrings/` so CLIs like `agy` do not crash invoking `gcr-prompter`.
- **Other OSes / distros** (macOS, Windows, X11-only Linux, or non-UID-1000 sessions) may need to adjust `display.*` socket/display settings via the WebUI, API, MCP, or CLI.

Tenant scope is derived strictly from the validated OIDC JWT (`organization_id`), never from query params or request bodies.

## 3. Rust Client Crate for `penguind`

The reusable Rust client crate lives at [`clients/openshell-client/`](../../clients/openshell-client/):

- **Crate name**: `waddleai-openshell-client`
- **Modules**:
  - `lib.rs` — `OpenShellClient` (`fetch_profile`, `update_config`, `reset_config`, `lint_policy`, `list_bundles`, `check_gateway_health`), `OpenShellClientProfile` (including `landlock`, `safe_fetch`, `sandbox_runtime`)
  - `keychain.rs` — replaces `openshell-keychain-env.sh` (`SecretProvider`, `HostSecretProvider`, `InMemorySecretProvider`, `parse_keys_env`, `read_keys_env_file`, `resolve_gateway_secrets`, `resolve_github_token`)
  - `sandbox.rs` — replaces `openshell-wrap-{claude,codex,agy,opencode}`, `os-{claude,codex,agy,opencode}` shell aliases, and `setup-orca.sh` overrides (`AgentKind`, `pinned_v0_1_12_assets`, `lookup_pinned_asset`, `detect_git_worktree`, `ensure_vm_keyring`, `ensure_agy_settings`, `resolve_rootfs_image`, `build_launch_plan`, `execute_launch_plan`, `materialize_profile_files`, `orca_agent_cmd_overrides`)
  - `penguind_cmd.rs` — pure-data command spec and parser (`PenguindFlagType`, `PenguindFlagSpec`, `PenguindCommandSpec`, `sandbox_command_spec`, `SandboxCommandAction`, `parse_sandbox_command`) mirroring `penguin_sdk` without introducing a `penguin-sdk` dependency

### Secret Resolution & Hygiene
`HostSecretProvider` resolves secrets in strict order and never logs values or places them on child argv:
1. Process environment variable (`std::env::var(account)`, non-empty)
2. OS keychain (`secret-tool lookup service <svc> account <acct>` on Linux, `security find-generic-password -s <svc> -a <acct> -w` on macOS)
3. Local `0600` fallback file (`keys_file` or `~/.config/openshell/keys.env`; files with `mode & 0o077 != 0` on Unix are refused with a warning)
4. `gh auth token` for `GITHUB_TOKEN` only when `allow_gh_cli_fallback` is enabled

When a GitHub token is resolved (`GH_TOKEN` preferred over `GITHUB_TOKEN`), `build_launch_plan` puts it strictly in `SandboxLaunchPlan::secret_env` and passes `--env-from GH_TOKEN` to `openshell`. `redacted_summary()` exposes only `secret_env_keys`.

### Bind Mount & Runtime Invariants
- Enforces **at most 3 bind mounts** (`MAX_BIND_MOUNTS = 3`):
  1. `workdir` -> `/workspace/project` (RW)
  2. `~/<dotdir>` (if present) -> `/sandbox/<dotdir>` (RW)
  3. Linked git worktree common dir -> `/workspace/.git-common` (RW, setting `GIT_DIR` and `GIT_WORK_TREE=/workspace/project`), **or** `~/.agents` (if present) -> `/sandbox/.agents` (R/O)
- Disables agent telemetry (`DO_NOT_TRACK=1`, `DISABLE_TELEMETRY=1`, `DISABLE_ERROR_REPORTING=1`, `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`) and scopes `XDG_{CONFIG,DATA,CACHE,STATE}_HOME` under `/sandbox/<dotdir>/xdg-*`.
- Pre-seeds `~/<dotdir>/xdg-data/keyrings/{default,login.keyring}` (`0700` dir, `0600` files) without overwriting existing files.
- Updates `~/.gemini/antigravity-cli/settings.json` only when it already exists: adds `"/workspace/project"` to `trustedWorkspaces`, sets `"colorScheme": "solarized dark"`, and sets `"enableTerminalSandbox": false`.
- Passes `--no-keep` by default unless `--keep` is specified.
- Pins OpenShell v0.1.12 release artifact checksums (all 9 SHA256 digests verified against upstream `ai-openshell/openshell` v0.1.12 checksum manifests) in `sandbox::pinned_v0_1_12_assets()`.

## 4. Wiring into `penguind` (`crates/penguin-module-waddleai`)

1. Add `waddleai-openshell-client` as a dependency in `crates/penguin-module-waddleai/Cargo.toml` (path or git dependency pinned to commit SHA).
2. Obtain the user's OIDC JWT from platform-secure storage (Keychain / Keystore / Secret Service / Windows Credential Manager) or a SPIFFE X.509-SVID — **never** write tokens to disk or `.env`.
3. Register `waddleai_openshell_client::penguind_cmd::sandbox_command_spec()` inside the module's `penguin_sdk::CommandSpec` tree (converting the pure-data `PenguindCommandSpec` structs into `penguin_sdk` types).
4. Route invocations through `parse_sandbox_command(path, flags, args)` and handle each `SandboxCommandAction`:
   - `Launch(opts)`: load cached/fresh profile (falling back gracefully when offline), call `ensure_vm_keyring` and (for `AgentKind::Agy`) `ensure_agy_settings`, construct `SandboxLaunchRequest`, build the plan with `HostSecretProvider::default()`, print `plan.redacted_summary()` for `--dry-run`, or execute via `execute_launch_plan(&plan)`.
   - `Sync { json }`: call `OpenShellClient::fetch_profile(&jwt)` and persist `gateway.toml` + `agent-policy.yaml` atomically via `materialize_profile_files(&profile, &config_dir)`.
   - `Status { json }`: inspect local materialized config paths and run `OpenShellClient::check_gateway_health(&health_url)`.
   - `OrcaOverrides { penguind_bin, json }`: emit `orca_agent_cmd_overrides(&penguind_bin)` as JSON for Orca integration.
5. Error handling on profile fetch:
   - `Err(OpenShellError::Disabled(403 | 404))`: disable the module cleanly without retrying.
   - `Err(OpenShellError::AuthFailed(401))`: trigger OIDC token refresh/re-auth; do not retry with the expired token.
   - `Err(OpenShellError::Transport(_))`: surface offline status to the user and fall back to the last-known cached profile if available.

### Command Reference & Legacy Replacement

| Legacy script / alias | `penguind` command |
|---|---|
| `openshell-wrap-claude` / `os-claude` | `penguind waddleai sandbox --claude` |
| `openshell-wrap-codex` / `os-codex` | `penguind waddleai sandbox --codex` |
| `openshell-wrap-agy` / `os-agy` | `penguind waddleai sandbox --agy` |
| `openshell-wrap-opencode` / `os-opencode` | `penguind waddleai sandbox --opencode` |
| `openshell-keychain-env.sh` | `waddleai_openshell_client::keychain` (`HostSecretProvider`, `resolve_gateway_secrets`) |
| `setup-orca.sh` overrides | `penguind waddleai sandbox orca-overrides --json` |
| Profile refresh / local config write | `penguind waddleai sandbox sync` |
| Local profile & gateway probe | `penguind waddleai sandbox status` |

### Orca `agentCmdOverrides` Migration

Run `penguind waddleai sandbox orca-overrides --json` and merge the output into Orca's `agentCmdOverrides`:

```json
{
  "claude": "penguind waddleai sandbox --claude",
  "codex": "penguind waddleai sandbox --codex",
  "antigravity": "penguind waddleai sandbox --agy",
  "opencode": "penguind waddleai sandbox --opencode"
}
```

Pass `--penguind-bin /path/to/penguind` if `penguind` is not on Orca's `PATH`.

## 5. Known Limitations

Tracked from `experiments/openshell/README.md`:

- **Nested user namespaces (`CLONE_NEWUSER` / `bwrap`, #6522)**: Tools relying on `bwrap` or nested user namespaces inside the sandbox guest may fail under strict sandbox/VM isolation.
- **`agy` Auto mode fallback**: Antigravity CLI's Auto mode may fall back when sandboxed terminal/keyring primitives are restricted; `ensure_agy_settings` sets `"enableTerminalSandbox": false` and trusts `"/workspace/project"`, while `dbus-run-session` + pre-seeded keyring files prevent `gcr-prompter` failures.
- **Claude Science (#5370)**: Known compatibility gap tracked upstream in `experiments/openshell/README.md`.
