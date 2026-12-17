# Agentic Assistant App Bundle (`aa-app`)

Penguin Foundation D21 **`kind: app`** WASM bundle ("the what, why, and when") targeting `svc-assistant` behind PostHog flag `waddleai.app.aa`.

## Architecture & Isolation

- **WIT Contract**: [`wit/penguin-aa/v1/app.wit`](../../../wit/penguin-aa/v1/app.wit) (`penguin:aa-app@1.0.0`, world `aa-app`).
- **Least Privilege (D21 / D41 / D46 / D55)**: Imports **only** `penguin:core` and `penguin:tool` (`tool.call:aa:*`). Zero raw database access, zero network egress, zero host filesystem access, zero PII, and zero declared DDL/tables.
- **Fresh Store Per Invocation (D39)**: Stateless workflow orchestration that composes `aa-service` tools.

## Exported Workflow Hooks

| Hook | WIT Export | Tools Invoked |
|---|---|---|
| `hook.handle` | `workflow#hook-handle` | `aa:memory_recall`, `aa:task_list`, `aa:rule_list`, `aa:graph_scan`, `aa:task_*`, `aa:handoff_create`, `aa:memory_save` |
| `sidecar.infer_task_status` | `workflow#sidecar-infer-task-status` | `aa:task_update`, `aa:task_create` |
| `distill.run` | `workflow#distill-run` | `aa:memory_recall`, `aa:memory_save` |
| `subagent.crash_recovery` | `workflow#subagent-crash-recovery` | `aa:task_update`, `aa:handoff_create`, `aa:memory_save` |
| `doc_watch.evaluate` | `workflow#doc-watch-evaluate` | `aa:rule_list` |

## Build & Verification

```bash
cargo test
cargo clippy --all-targets -- -D warnings
../../build-aa-bundles.sh
```
