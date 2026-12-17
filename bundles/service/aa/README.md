# Agentic Assistant Service Bundle (`aa-service`)

Penguin Foundation D21 **`kind: service`** WASM bundle ("the how") targeting `svc-assistant` behind PostHog flag `waddleai.service.aa`.

## Architecture & Security Posture

- **WIT Contract**: [`wit/penguin-aa/v1/service.wit`](../../../wit/penguin-aa/v1/service.wit) (`penguin:aa-service@1.0.0`, world `aa-service`).
- **Broker-Mediated Storage (D42 / D55)**: Operates exclusively over declared typed tables (`aa_memories`, `aa_boards`, `aa_tasks`, `aa_handoffs`, `aa_rules`, `aa_lessons`, `aa_graph_nodes`, `aa_graph_edges`) with tenant RLS enforced by the broker.
- **Zero PII Outputs (D41 / D46)**: Every exported tool declares `returns_pii: false`, references entities strictly by UUID `public_id` and integer `SMALLINT` enums, and scrubs PII/secret patterns before persistence and return.
- **Declared LLM Egress**: Embedding and completion calls flow exclusively through `svc-gateway`.

## Exported Tools

| Tool | Scope | Purpose |
|---|---|---|
| `aa:memory_recall` | `aa:read` | Hybrid exact cosine + FTS RRF (`k = 60`) recall |
| `aa:memory_save` | `aa:write` | Save memory with exact-hash dedup and cosine `>= 0.90` contradiction superseding |
| `aa:memory_forget` | `aa:write` | Soft-delete memory by UUID `public_id` |
| `aa:board_list` | `aa:read` | List active Kanban boards |
| `aa:task_list` | `aa:read` | List Kanban tasks with 5-minute (`300_000 ms`) `Done` age-off |
| `aa:task_create` | `aa:write` | Create validated Kanban task |
| `aa:task_update` | `aa:write` | Update task fields and validate state transitions |
| `aa:handoff_create` | `aa:write` | Create structured agent handoff |
| `aa:handoff_claim` | `aa:write` | Claim open handoff (rejects double-claims) |
| `aa:graph_query` | `aa:read` | Query top-level DEV codebase graph nodes and edges |
| `aa:graph_scan` | `aa:write` | Incremental SHA-256 manifest hashing and graph upsert |
| `aa:rule_list` | `aa:read` | List active architectural and doc-watch rules |
| `aa:status` | `aa:read` | Bundle health and table counts |

## Build & Verification

```bash
cargo test
cargo clippy --all-targets -- -D warnings
../../build-aa-bundles.sh
```
