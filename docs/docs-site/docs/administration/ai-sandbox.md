# AI Sandbox (administration)

The AI sandbox lets an administrator define a policy for coding agents that run on user
endpoints. WaddleAI stores the policy, merges it per machine, and records what machines
report back. The enforcement itself runs on the endpoint, in a gVisor sandbox, inside the
`penguin-ai-sandbox` module.

!!! warning "Current limits"
    - The `penguin-ai-sandbox` module that runs on endpoints is **not released yet**.
      Until it ships, machines cannot enroll, sync or enforce a policy, and nothing in this
      guide takes effect on a real endpoint.
    - Users can still run an agent without the sandbox. The sandbox only constrains agents
      started through it.
    - Machine reports (status and audit events) are **self-reported** by the endpoint. WaddleAI
      stores them as sent. It does not independently verify them.

## Feature flags

| Flag | Controls | When off |
|---|---|---|
| `waddleai.ai_sandbox` | All `/api/v1/ai-sandbox/*` routes | Routes return `404`. Agent routes return `503` with `feature_disabled`. |
| `waddleai.mcp_v2` | MCP tools (general) | MCP tools refuse to run. |

MCP sandbox tools need **both** `waddleai.mcp_v2` and `waddleai.ai_sandbox`. Enabling only
the sandbox flag does not enable the MCP sandbox tools.

The sandbox flag is independent of agent hooks (`waddleai.agent_hooks`). Turning one on does
not turn the other on, and the two features do not import each other.

## Permissions

| Permission | Who has it | Allows |
|---|---|---|
| `AI_SANDBOX_READ` | Admin, Resource Manager | Read policies, machines, sandboxes, audit events |
| `AI_SANDBOX_POLICY_WRITE` | Admin, Resource Manager | Create, update and delete organization and team policies |
| `AI_SANDBOX_MACHINE_WRITE` | Admin, Resource Manager | Create enrollment tokens, revoke machines, request sandbox stops |
| `AI_SANDBOX_ADMIN` | Admin only | Global policy, and actions across organizations |

## Policy scopes and merging

A policy is a JSON document stored at one of three scopes:

- `global`: applies to every machine. Admin only.
- `org`: applies to machines in one organization.
- `team`: applies to machines in one team.

Each machine receives one **effective** policy, built by merging the global, organization and
team documents in that order. Merging only tightens:

- Lists (for example allowed endpoints, allowed paths, allowed environment variables) are
  **intersected**. A scope can remove entries from what a broader scope allows, never add them.
- `deny` lists are **unioned**. Any scope can deny something.
- Resource limits take the **minimum** of the values set at each scope.
- Boolean "allow" switches are ANDed. Any scope that says no wins.
- A field that is **unset** at a scope means that scope sets no limit for the field. It does not
  block anything. Unset is the identity value for the merge.

Network endpoint rules have one special case. An endpoint rule with an **empty `binaries`
list** matches any program. When one side of an endpoint merge has an empty `binaries` list, the
other side's list is used. When both sides name programs, only the programs in both lists remain.
If the intersection is empty, the endpoint is dropped.

The document has these top-level keys: `version`, `network`, `filesystem`, `env`, `credentials`,
`mcp_servers`, `resources`.

Limits enforced by the API:

| Limit | Value |
|---|---|
| Document size | 256 KiB (`262144` bytes) |
| Endpoints in `network` | 500 |
| Programs per endpoint | 200 |
| Resource defaults | 4 CPUs, 4096 MiB memory, 1024 PIDs, 65536 open files |
| Resource maxima | 1024 CPUs, 16777216 MiB memory, 4194304 PIDs, 1048576 open files |

The `GET /api/v1/ai-sandbox/policies/effective` endpoint returns the merged policy for a
machine. Fields that are unset at every scope are returned empty there, which is the only place
unset fields are rendered as empty.

## Policy revisions

Each policy has a revision number, which starts at 1 when the policy is created.

- **Create** (`PUT` with no existing row): returns `201`. Send `expected_revision` as absent, `null`
  or `0`. A positive `expected_revision` on a new policy returns `409`.
- **Update** (`PUT` on an existing row): returns `200` only when `expected_revision` equals the
  current revision. A missing, `null` or `0` value returns `409`. A mismatch returns `409`. The new
  revision is the current revision plus one.
- **Delete** (`DELETE`): requires `expected_revision` as a query parameter, at least 1. A missing
  parameter returns `400`, and a mismatch returns `409`. Deleting writes a tombstone revision equal
  to `expected_revision + 1`. A missing or other-organization policy returns `404`.
- After a delete, a new policy at the same scope continues the revision history from the stored
  revisions. It does not restart at 1.

Always read the current revision (`GET /api/v1/ai-sandbox/policies/{policy_id}`) before a write,
and handle `409` by reloading and reviewing the change.

The policy write body is capped at 300 KiB. A larger body returns `413` with
`{"error": "Request body too large"}`.

## Identifiers and formats

- **Sandbox IDs** match `[a-z0-9][a-z0-9._-]{0,127}`: lowercase letters, digits, dot, underscore or
  hyphen, starting with a letter or digit, at most 128 characters. Other values are rejected.
- **Audit event IDs** must be a canonical lowercase UUID (`8-4-4-4-12` hexadecimal, lowercase). A
  value in another form is rejected.
- **`applied_etag`** in a status report is either `null` or 64 lowercase hexadecimal characters.
- **Enrollment tokens** start with `wase_` and are shown once, at creation.
- **Machine credentials** start with `wasm_`. They are issued at enrollment and rotated by the
  machine.

## Enrollment

1. An administrator creates an enrollment token with `POST /api/v1/ai-sandbox/enrollment-tokens`.
   The body has `label`, `expires_in_hours` (1 to 168, default 24), and `team_id` or
   `organization_id` (an administrator must set `organization_id`). The response is `201`, the
   token is shown once, and the response is marked `Cache-Control: no-store`.
2. The machine calls `POST /api/v1/ai-sandbox/agent/enroll` with `name`, `platform` and
   `module_version`, and presents the enrollment token.
3. The machine then holds a credential with a 90-day lifetime. It rotates the credential with
   `POST /api/v1/ai-sandbox/agent/credential/rotate` before it expires.

Each enrollment token is single-use. Unused tokens can be listed and deleted
(`DELETE /api/v1/ai-sandbox/enrollment-tokens/{token_id}`).

### Enrollment rate limit

Failed enrollment attempts are rate-limited per client IP address. The default is 10 failed
attempts per 60 seconds. The limit is set by `AI_SANDBOX_ENROLL_RATE_LIMIT_MAX_REQUESTS` and
`AI_SANDBOX_ENROLL_RATE_LIMIT_WINDOW_SECONDS`.

- A request with an invalid token returns `401` with `Invalid enrollment token`, and uses one
  token from the bucket.
- When the bucket is empty, the response is `429` with a `Retry-After` header.
- A valid token is never rate-limited.

## Sync, poll and stop

Each machine calls `GET /api/v1/ai-sandbox/agent/sync` and sends its current ETag in
`If-None-Match`. The response includes:

- `policy`: the effective policy for the machine's organization and team.
- `etag`: changes whenever the effective policy changes. An unchanged policy returns `304`.
- `poll_interval_s`: 300. The machine should poll at this interval.
- `max_stale_s`: 604800 (7 days). This is the longest time the machine should keep enforcing
  a policy it cannot refresh. **WaddleAI only advertises this value. The machine module enforces
  it.**
- `stop_sandbox_ids`: sandboxes the machine should stop.

Policy edits show on the next poll. Layers are read on every request and are not cached.

### Stopping a sandbox

`POST /api/v1/ai-sandbox/machines/{machine_id}/sandboxes/{sandbox_id}/stop` returns `202` with
`stop_requested`. It does not stop anything directly. It records `stop_requested_at` on a running
sandbox, and the machine acts on the request at its next sync. The sandbox list shows
`pending_stop` until the machine reports the sandbox as stopped. A stop request on a sandbox that
is not running returns `409`.

Expect a delay of up to one poll interval (300 seconds) plus the time the machine takes to act.

## Reports and caps

Machines send two kinds of report:

- **Status** (`POST /api/v1/ai-sandbox/agent/status`): at most 200 sandboxes per report. A larger
  report returns `413` with `Too many sandboxes in one report`.
- **Audit** (`POST /api/v1/ai-sandbox/agent/audit`): at most 500 events per upload. A larger upload
  returns `413` with `Too many events in one upload`.

The application-wide body cap applies to every request. It defaults to 2 MiB
(`MANAGEMENT_MAX_BODY_BYTES`). A body over that cap returns `413` with
`{"error": "Request body too large", "max_bytes": <limit>}`. Note that the policy write cap (300 KiB)
is a separate limit, and its `413` response does not include `max_bytes`.

A machine that exceeds a cap must split its report. Each split must stay within the cap, and the
machine must resend the events it did not get accepted.

Audit events are kept for `AI_SANDBOX_AUDIT_RETENTION_DAYS` days (default 30, maximum 3650).

## Machine states

| State | Meaning |
|---|---|
| `active` | The machine has reported recently. |
| `stale` | No report for 15 minutes. |
| `revoked` | An administrator revoked the machine. |

Listing machines accepts a `status` filter. Listing sandboxes accepts `state` and `machine_id`
filters. Audit events accept `allowed`, `since`, `until` and `machine_id` filters. All lists are
paginated.

### Offline machines

A machine that cannot reach WaddleAI keeps its last applied policy. It must stop enforcing that
policy after `max_stale_s` (7 days) without a successful sync. WaddleAI cannot enforce this on the
machine. Treat any endpoint that has been offline longer than that as not covered by the
sandbox.

### Revoked machines

`POST /api/v1/ai-sandbox/machines/{machine_id}/revoke` sets `revoked_at`. The call is idempotent.
From that moment, every call the machine makes with its credential returns `410` with
`Machine revoked`. An expired credential returns `401`.

Revoking a machine does **not** stamp stop requests on its running sandboxes. An administrator who
needs a running sandbox stopped must request the stop first, or rely on the machine module to act
on the revocation. This behaviour depends on the unreleased module.

## Operator notes

- **Audit writes for MCP tools.** The database role used by the proxy needs `INSERT` on the
  `audit_log` table. Without it, MCP write tools fail when they record an audit row.
- **SQLite and migration 021.** The `audit_log` table created by migration 021 declares its `id`
  column as `BIGINT` with no integer-primary-key autoincrement on SQLite. An insert that does not
  supply `id` fails with `NOT NULL constraint failed: audit_log.id`. The MCP audit writer does not
  supply `id`, so on a SQLite database built by migration 021 audit rows cannot be written. This
  applies to any deployment that uses SQLite for the audit table. Use a database where the
  `audit_log` primary key autoincrements, and treat this as a known defect until it is fixed.
- **Database support.** This feature has not been tested on PostgreSQL or MySQL. Do not assume
  the feature is validated on either database until that testing is done.
- **Machine module.** Endpoints need the `penguin-ai-sandbox` module. It is not yet released, so no
  endpoint can enforce a policy until it is.
- **Enforcement scope.** The sandbox confines agents started through it. It does not stop a user
  from running an agent outside it, and it does not verify the state a machine reports.
