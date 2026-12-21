# OpenShell App Bundle (`openshell-app`)

Penguin Foundation D21 **`kind: app`** WASM bundle ("the what, why, and when") targeting `svc-openshell` behind PostHog flag `waddleai.app.openshell`.

## Architecture & Isolation

- **WIT Contract**: [`wit/penguin-openshell/v1/app.wit`](../../../wit/penguin-openshell/v1/app.wit) (`penguin:openshell-app@1.0.0`, world `openshell-app`).
- **Least Privilege (D21 / D41 / D46 / D55)**: Imports **only** `penguin:core` and `penguin:tool` (`tool.call:openshell:*`). Zero raw database access, zero network egress, zero host filesystem access, zero PII, and zero declared DDL/tables.
- **Fresh Store Per Invocation (D39)**: Stateless workflow orchestration that composes `openshell-service` tools.

## Exported Workflow Hooks

| Hook | WIT Export | Tools Invoked |
|---|---|---|
| `sandbox.preflight` | `workflow#sandbox-preflight` | `openshell:config_get`, `openshell:sandbox_list` |
| `policy.reconcile` | `workflow#policy-reconcile` | `openshell:policy_lint`, `openshell:config_update` |
| `client.bootstrap_plan` | `workflow#client-bootstrap-plan` | `openshell:client_profile` |
| `egress.audit_evaluate` | `workflow#egress-audit-evaluate` | `openshell:config_get`, `openshell:safe_fetch_check` |

## Build & Verification

The prebuilt `.wasm` artifact is intentionally left unbuilt in sandboxes without Rust 1.98+ and `wasm32-wasip2`. CI workflow `openshell-bundles.yml` compiles, validates via `wasm-tools validate --features all`, and verifies digests. To build locally with Rust 1.98+ and stamp real SHA-256 digests:

```bash
cargo test
cargo clippy --all-targets -- -D warnings
../../build-openshell-bundles.sh --update-manifests
```
