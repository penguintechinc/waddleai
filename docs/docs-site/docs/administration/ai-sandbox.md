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
| `waddleai.ai_sandbox` | `/api/v1/ai-sandbox/*` administrator routes, and the machine routes under `/api/v1/ai-sandbox/agent/*` | Administrator routes return `404`. Machine routes return `503` with `{"error": "feature_disabled"}`. |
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
- Boolean "allow" switches are ANDed. Any scope that says no wins. An omitted `allow_private`
  in an endpoint means `false`, not unset.
- A field that is **unset** at a scope means that scope sets no limit for the field. It does not
  block anything. Unset is the identity value for the merge.

Network endpoint rules have one special case. An endpoint rule with an **empty `binaries`
list** matches any program. When one side of an endpoint merge has an empty `binaries` list, the
other side's list is used. When both sides name programs, only the programs in both lists remain.
If the intersection is empty, the endpoint is dropped.

The document has these top-level keys: `version`, `network`, `filesystem`, `env`, `credentials`,
`mcp_servers`, `resources`.

### What a machine receives when a field is unset

Sync responses, the effective policy route and the MCP effective view all return the merged
document in full form. A field that no scope sets is rendered as follows:

- Lists render empty, which allows nothing: network endpoints, `read_only`, `read_write`,
  environment `pass_through`, `credentials` and `mcp_servers`. An empty `deny` list denies
  nothing extra.
- Resources render as their defaults: 4 CPUs, 4096 MiB memory, 1024 processes and 65536 open files.
- The gVisor switches `enforce_tls_sni`, `enforce_binary_identity` and `guest_landlock` are always
  `true`, and `filesystem.protect_git_hooks` is always `true`. No scope can turn them off.

So with no policy saved at any scope, a machine receives an empty allow-list (no network
endpoints, no readable or writable paths) with the default resource limits and the gVisor
switches on. This is the form the module enforces.

### Limits enforced by the API

| Limit | Value |
|---|---|
| Document size | 256 KiB (`262144` bytes) |
| Policy write body | 300 KiB |
| Endpoints in `network` | 500 |
| Paths in each filesystem list (`read_only`, `read_write`, `deny`) | 500 |
| Length of one filesystem path | 4096 characters |
| Programs per endpoint | 200 |
| Resource defaults | 4 CPUs, 4096 MiB memory, 1024 PIDs, 65536 open files |
| Resource maxima | 1024 CPUs, 16777216 MiB memory, 4194304 PIDs, 1048576 open files |

### Reading the effective policy

`GET /api/v1/ai-sandbox/policies/effective` returns the merged document for one organization,
and optionally one team. Its query parameters are:

- `organization_id`: required for administrators, and ignored for other roles, whose organization
  comes from their own account. A missing value returns `400`. An unknown organization returns `404`.
- `team_id`: optional. A team outside the organization returns `404`.

The response contains `document`, `etag` and `unset_fields`. `unset_fields` lists the fields that
are unset at the global and organization scopes. It does not consider team policies.

## Policy routes and revisions

| Method and path | Purpose |
|---|---|
| `GET /api/v1/ai-sandbox/policies` | List current policies |
| `PUT /api/v1/ai-sandbox/policies` | Create or update the policy at one scope |
| `DELETE /api/v1/ai-sandbox/policies/{policy_id}` | Delete a policy |
| `GET /api/v1/ai-sandbox/policies/{policy_id}/revisions` | List a policy's revision history |
| `GET /api/v1/ai-sandbox/policies/effective` | Merged policy for an organization (and optionally a team) |

There is no `GET /api/v1/ai-sandbox/policies/{policy_id}` route. A request to it returns `405`.

Each scope has a revision number. A scope that never had a policy starts at revision 1. A scope
whose policy was deleted continues from its stored revision history, so a recreated policy does
not restart at 1.

- **Create** (`PUT` with no existing policy at that scope): returns `201`. Send `expected_revision`
  as absent, `null` or `0`. A positive `expected_revision` on a new policy returns `409`.
- **Update** (`PUT` on an existing policy): returns `200` only when `expected_revision` equals the
  current revision. A missing, `null` or `0` value returns `409`. A mismatch returns `409`. The new
  revision is the current revision plus one.
- **Delete** (`DELETE`): requires `expected_revision` as a query parameter, at least 1. A missing
  parameter returns `400`, and a mismatch returns `409`. Deleting writes a tombstone revision equal
  to `expected_revision + 1`. A missing or other-organization policy returns `404`.

Read the current revision from `GET /api/v1/ai-sandbox/policies` before a write, and handle `409`
by reloading and reviewing the change.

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
   The body has `label`, `expires_in_hours` (1 to 168, default 24) and an optional `team_id`.
   Administrators must also set `organization_id`. For other roles `organization_id` is ignored,
   and the token belongs to their own organization. The response is `201`, the token is shown
   once, and the response is marked `Cache-Control: no-store`.
2. The machine calls `POST /api/v1/ai-sandbox/agent/enroll` with `name`, `platform` and
   `module_version`, and presents the enrollment token. The machine takes the token's organization
   and team.
3. The machine then holds a credential with a 90-day lifetime. It rotates the credential with
   `POST /api/v1/ai-sandbox/agent/credential/rotate` before it expires.

Each enrollment token is single-use. `GET /api/v1/ai-sandbox/enrollment-tokens` is paginated and
lists used and revoked tokens too. An administrator's list covers all organizations. Other roles
see the tokens of their own organization.
`DELETE /api/v1/ai-sandbox/enrollment-tokens/{token_id}` revokes a token, whether or not it has
been used. It keeps the row, so the token still appears in the list, now with status `revoked`.

### Enrollment rate limit

Failed enrollment attempts are rate-limited per client IP address. The default is 10 failed
attempts per 60 seconds. The limit is set by `AI_SANDBOX_ENROLL_RATE_LIMIT_MAX_REQUESTS` and
`AI_SANDBOX_ENROLL_RATE_LIMIT_WINDOW_SECONDS`.

- A request with an invalid token returns `401` with `Invalid enrollment token`, and uses one
  token from the bucket.
- When the bucket is empty, the response is `429` with a `Retry-After` header.
- A valid token is never rate-limited.

## Sync, poll and stop

Each machine calls `GET /api/v1/ai-sandbox/agent/sync`. The response body includes:

- `policy`: the effective policy for the machine's organization and team, in full form.
- `etag`: a hash of the policy only. It changes whenever the effective policy changes, and it is
  the value the machine reports back as `applied_etag`.
- `poll_interval_s`: 300. The machine should poll at this interval.
- `max_stale_s`: 604800 (7 days). The machine module uses this value as its offline limit (see
  Offline machines below). WaddleAI advertises the value; the module enforces it.
- `stop_sandbox_ids`: running sandboxes on this machine that have a pending stop request.

The HTTP `ETag` header is different from the body `etag`. It hashes the policy `etag` together
with the sorted stop list. A machine sends that header value in `If-None-Match`. When nothing has
changed, the response is `304`. A pending stop request changes the header, so the response is
`200` even when the policy is unchanged.

Policy edits show on the next poll. Layers are read on every request and are not cached.

### Stopping a sandbox

`POST /api/v1/ai-sandbox/machines/{machine_id}/sandboxes/{sandbox_id}/stop` returns `202` with
`stop_requested`. It does not stop anything directly. It records `stop_requested_at` on a running
sandbox, and the machine acts on the request at its next sync. The sandbox list shows
`pending_stop` until the machine reports the sandbox as stopped. A stop request on a sandbox that
is not running returns `409`.

Expect a delay of up to one poll interval (300 seconds) plus the time the machine takes to act.

## Reports and caps

Machines send two kinds of report.

- **Status** (`POST /api/v1/ai-sandbox/agent/status`) is a **complete snapshot** of the machine's
  sandboxes. It replaces the machine's whole sandbox list. A sandbox that is running in WaddleAI
  but missing from the report is marked `stopped`, and any pending stop request on it is cleared.
  A status report must therefore list every sandbox that is still running. It may hold at most
  200 sandboxes. A larger report returns `413` with `Too many sandboxes in one report`.
- **Audit** (`POST /api/v1/ai-sandbox/agent/audit`) adds events. Only audit uploads may be split.
  Each upload holds at most 500 events. A larger upload returns `413` with
  `Too many events in one upload`. The machine resends any events it did not get accepted.

Audit event IDs are deduplicated, so resending an accepted event is safe.

Oversized requests return one of three shapes:

- Machine routes, including enrollment, return `413` with
  `{"error": "Request body too large", "max_bytes": <limit>}`.
- A policy write over 300 KiB returns `413` with `{"error": "Request body too large"}`. This write
  limit is below the application limit, and the response has no `max_bytes` field.
- Other bodies over the application limit (`MANAGEMENT_MAX_BODY_BYTES`, default 2 MiB) return
  `413` with `{"error": "Payload Too Large", "message": ...}`.

Audit events are pruned when the machine that wrote them uploads audit events again. At that point,
WaddleAI deletes that machine's events whose `received_at` is older than
`AI_SANDBOX_AUDIT_RETENTION_DAYS` days (default 30, maximum 3650). Events from a machine that never
uploads audit events again are not pruned.

## Machine states

| State | Meaning |
|---|---|
| `active` | The machine has reported recently. |
| `stale` | No report for 15 minutes. |
| `revoked` | An administrator revoked the machine. |

Listing machines accepts `status` and `team_id` filters. Listing sandboxes accepts `state` and
`machine_id` filters. Audit events accept `allowed`, `since`, `until` and `machine_id` filters.
All lists are paginated.

### Offline machines

A machine that cannot reach WaddleAI keeps the last good policy it received. This behaviour belongs
to the `penguin-ai-sandbox` module. It is not enforced by the WaddleAI API.

- Within `max_stale_s` (7 days, advertised by the sync response) the machine keeps enforcing the
  last good policy.
- After that limit, the machine refuses to start **new** sandboxes. Sandboxes that are already
  running continue.
- An enrolled machine never falls back to unmanaged mode, even when it is offline.

### Revoked machines

`POST /api/v1/ai-sandbox/machines/{machine_id}/revoke` sets `revoked_at`. The call is idempotent.
From that moment, every call the machine makes with its credential returns `410` with
`Machine revoked`. An expired credential returns `401`. The sandbox list keeps the last reported
state of each sandbox.

Revoking does **not** stamp stop requests on running sandboxes, and a revoked machine cannot fetch
one. The module behaviour is as follows (it depends on the unreleased module):

- At its next check-in, the module sees `410` and stops its running sandboxes.
- It refuses new sandboxes until an administrator re-enrolls the machine or unenrolls it.

Revoke machines **before** turning the `waddleai.ai_sandbox` flag off. While the flag is off, the
revoke route returns `404`, and deleting a team that still has live machines returns `409`. To revoke
while the flag is off, turn it on again first.

Disabling an organization does not stop its machines. They keep syncing, and an unused enrollment
token still enrolls. Revoke the organization's machines to stop them.

To confirm that a sandbox has stopped before revoking, do the following in order:

1. Request the stop.
2. Wait until the sandbox list shows the sandbox as `stopped`.
3. Revoke the machine.

## Machine API contract

These are the bodies the `penguin-ai-sandbox` module sends and receives. They are taken from the
WaddleAI routes. Success responses use the envelope `{"status": "success", "data": ..., "meta": {...}}`.
The enrollment and rotation responses carry the credential and send `Cache-Control: no-store`.

A refused field returns `400` with `{"error": "Invalid request field", "field": "<name>"}`. The
submitted value is never echoed.

### Enroll

`POST /api/v1/ai-sandbox/agent/enroll`, authenticated with the enrollment token as a bearer token.

- Request: `name`, `platform` and `module_version`. Each is a non-empty string of at most 255
  characters, with no control characters.
- Response `201`: `data` holds `machine_id`, `credential` (shown once) and `expires_at` (90 days later).

### Rotate

`POST /api/v1/ai-sandbox/agent/credential/rotate`, authenticated with the current credential.

- Response `200`: `data` holds `credential` (the new pending credential), `expires_at` and
  `activate_by`. `activate_by` is the current credential's expiry, the deadline for first use of the
  pending credential.
- The old credential keeps working until the new one is first used. Then it stops at once.
- If the response is lost, rotate again with the old credential. It is still current.
- If an enroll response is lost, the token is spent. An administrator must issue a new token.

### Sync

`GET /api/v1/ai-sandbox/agent/sync`, authenticated with the credential. Send the `ETag` value in
`If-None-Match`. An unchanged response is `304`.

- Response `200`: `data` holds `policy` (full form, see above), `etag` (policy hash only),
  `poll_interval_s` (300), `max_stale_s` (604800) and `stop_sandbox_ids` (sorted).
- Error `500` with `{"error": "stored_policy_invalid"}` when a stored layer no longer parses.

### Status

`POST /api/v1/ai-sandbox/agent/status`. The body is a complete snapshot.

- Request: `applied_etag` (`null` or 64 lowercase hexadecimal characters), `last_error` (`null` or
  text) and `sandboxes`, a list of objects with `sandbox_id`, `agent`, `state` (`running` or
  `stopped`) and `started_at`.
- Refused, and the whole report is rejected: a bad `applied_etag`, `state` or `sandbox_id`; a
  `started_at` without an offset or more than 24 hours ahead; a repeated `sandbox_id`; an empty or
  over-long `agent`. The `400` names the first bad field.
- Cleaned, and the report is accepted: `last_error` has each unsafe character replaced with `?`, and
  is cut to 500 characters. Unsafe characters are control characters and invisible or bidirectional
  formatting characters.
- More than 200 sandboxes returns `413` with `{"error": "Too many sandboxes in one report"}`.
- Response `200`: `data` holds `recorded`, the number of sandboxes stored.

### Audit

`POST /api/v1/ai-sandbox/agent/audit`.

- Request: `events` and `dropped`. `dropped` is an integer from 0 to 2147483647. The machine counts
  the events it discarded.
- Each event needs the keys `event_id`, `occurred_at`, `sandbox_id`, `host`, `port`, `allowed` and
  `reason`. `host` and `reason` may be `null`.
- Refused, and the whole upload is rejected: `event_id` that is not a canonical lowercase UUID;
  `occurred_at` without an offset or more than 24 hours ahead; a bad `sandbox_id`; `port` outside
  1 to 65535; `allowed` that is not a boolean; and a missing key.
- Cleaned, and the event is kept: `host` (up to 253 characters), `binary_path` (up to 1024), `matched_rule`
  (up to 255) and `reason` (up to 500). Unsafe characters become `?`. Longer text is cut, and the last
  character is an ellipsis. An empty value is stored as `null`.
- More than 500 events returns `413` with `{"error": "Too many events in one upload"}`.
- Response `200`: `data` holds `accepted` and `duplicates`. An event ID already stored is a duplicate,
  so resending it is safe.

### Machine behaviour per response

The module, not the WaddleAI API, decides what to do with each answer. These are the module's rules.

- `401`: re-enroll the machine.
- `410`: stop running sandboxes and refuse new ones.
- `503` (including `feature_disabled`) and `500` (`stored_policy_invalid`): keep the last good policy.
  The offline limit keeps counting.
- `409`: retry later.
- `413`: split audit uploads only. A status report is never split.
- `429`: wait for the `Retry-After` interval.

### Endpoint and path rules

- A connection may reach a private address only if every matching network entry allows it. WaddleAI
  sends entries with `allow_private` set to `false` first. Keep that order.
- Filesystem paths: `deny` always wins. Between `read_only` and `read_write`, the deepest matching
  path wins. For the same path, `read_only` wins.
- A scope that sets only `read_only` does not stop a lower scope from adding `read_write` below or
  beside it. To set a read-only ceiling, also set `read_write` (`[]` is valid).
- `/` does not cover `~/...` paths.

## Operator notes

- **Audit writes for MCP tools.** Only the sandbox MCP write tools record an audit row, and they do
  so in the same database transaction as the write. The database role used by the proxy needs
  `INSERT` on the `audit_log` table. If the insert fails, the write is rolled back.
- **Audit writes for HTTP routes.** Administrator writes, enrollment and credential rotation record
  an audit row after the request. Machine sync, status and audit uploads do not. If an audit row
  for an audited request cannot be written, the request still succeeds and a warning is logged, so
  that change is not recorded in the audit log.
- **SQLite and migration 021.** The `audit_log` table created by migration 021 declares its `id`
  column as `BIGINT` with no integer-primary-key autoincrement on SQLite. An insert that does not
  supply `id` fails with `NOT NULL constraint failed: audit_log.id`. On a SQLite database built by
  migration 021, an MCP sandbox write fails and rolls back. An HTTP write succeeds but loses its
  audit row. Use a database where the `audit_log` primary key autoincrements until this is fixed.
- **Machine module.** Endpoints need the `penguin-ai-sandbox` module. It is not yet released, so no
  endpoint can enforce a policy until it is.
- **Enforcement scope.** The sandbox confines agents started through it. It does not stop a user
  from running an agent outside it, and it does not verify the state a machine reports.
