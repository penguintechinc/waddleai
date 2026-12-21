# OpenShell Service Bundle (`openshell-service`)

Penguin Foundation D21 **`kind: service`** WASM bundle ("the how") targeting `svc-openshell` behind PostHog flag `waddleai.service.openshell`.

## Architecture & Security Posture

- **WIT Contract**: [`wit/penguin-openshell/v1/service.wit`](../../../wit/penguin-openshell/v1/service.wit) (`penguin:openshell-service@1.0.0`, world `openshell-service`).
- **Broker-Mediated Storage (D42 / D55)**: Operates exclusively over declared typed tables (`openshell_configs`, `openshell_sandboxes`, `openshell_policy_revisions`, `openshell_egress_audits`) with tenant RLS enforced by the broker.
- **Zero PII / Zero Raw Secrets (D41 / D46)**: Every exported tool declares `returns_pii: false`, references entities strictly by UUID `public_id` and integer `SMALLINT` enums, rejects raw secret keys inside `credentials.keys`, and records only SHA-256 digests of inspected URLs in egress audit rows.
- **Policy Schema Parity**: Renders OpenShell `gateway.toml` (Schema v2) and OpenShell `agent-policy.yaml` (Policy Schema v1, integer `version: 1`, no root `name:`, `/dev/ptmx` + `/dev/pts`, Landlock `best_effort`, partitioned `network_policies` with explicit `endpoints:` and `binaries:`).

## Declared Tables

- `openshell_configs`: Per-tenant merged configuration JSON, integer driver/Landlock codes, and active policy SHA-256 digest.
- `openshell_sandboxes`: Active and historical sandbox registrations with UUID `public_id`, integer status/agent/driver codes, and bind-mount count (`<= 3`).
- `openshell_policy_revisions`: Immutable rendered `gateway.toml` + `agent-policy.yaml` revision log with SHA-256 digests.
- `openshell_egress_audits`: Zero-PII safe-fetch audit log (host, URL SHA-256, verdict code, finding categories, zero-width characters removed).

## Exported Tools

| Tool | Scope | Purpose |
|---|---|---|
| `openshell:config_get` | `openshell:read` | Read resolved tenant OpenShell config (base defaults merged with overrides) |
| `openshell:config_update` | `openshell:admin` | Deep-merge, validate, lint policy, persist config, and store revision digest |
| `openshell:config_reset` | `openshell:admin` | Reset tenant config to PenguinTech base defaults and record revision |
| `openshell:policy_render` | `openshell:read` | Render `gateway.toml` (Schema v2) and `agent-policy.yaml` (v1) with SHA-256 digests |
| `openshell:policy_lint` | `openshell:read` | Lint Policy Schema v1 YAML (rejects root `name:`, non-int `version`, missing `/dev/ptmx` or `/dev/pts`, empty `binaries:`) |
| `openshell:client_profile` | `openshell:read` | Build non-secret `OpenShellClientProfile`-compatible bootstrap payload for `penguind` |
| `openshell:sandbox_register` | `openshell:write` | Register sandbox enforcing `max_sandboxes_per_tenant` and `max_bind_mounts <= 3` |
| `openshell:sandbox_list` | `openshell:read` | List sandboxes filtered by status/agent integer codes |
| `openshell:sandbox_terminate` | `openshell:write` | Transition a tenant sandbox to `terminated` |
| `openshell:safe_fetch_check` | `openshell:read` | Block SSRF/private/metadata IPs, strip zero-width Unicode, redact prompt injection, and log audit row |
| `openshell:status` | `openshell:read` | Bundle health, table counts, and zero-PII metadata |

## Build & Verification

The prebuilt `.wasm` artifact is intentionally left uncommitted/unbuilt in sandboxes without Rust 1.98+ and `wasm32-wasip2`. CI workflow `openshell-bundles.yml` compiles, validates via `wasm-tools validate --features all`, and verifies digests. To build locally with Rust 1.98+ and stamp real SHA-256 digests into `bundle.yaml` and `svc-openshell/manifest.yaml`:

```bash
cargo test
cargo clippy --all-targets -- -D warnings
../../build-openshell-bundles.sh --update-manifests
```
