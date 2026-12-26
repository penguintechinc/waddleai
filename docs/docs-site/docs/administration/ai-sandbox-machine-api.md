# AI Sandbox machine API

These are the bodies the `penguin-ai-sandbox` module sends and receives. They are taken from the
WaddleAI routes. The administration guide is [AI Sandbox](ai-sandbox.md).

## Conventions

- Success responses use the envelope `{"status": "success", "data": ..., "meta": {...}}`.
  `meta.timestamp` is the server's UTC time in ISO 8601. On enroll and rotate it ends in `Z`. On sync,
  status and audit it has no `Z` and no offset; read it as UTC.
- Instants in responses (`expires_at`, `activate_by`) are ISO 8601 in UTC
  ending in `Z`, for example `2026-03-25T10:00:00.123456Z`. The fraction has up to six digits and is
  omitted when it is zero.
- Instants in requests (`occurred_at`, `started_at`) must carry an offset, either `Z` or `±hh:mm`. A
  time without an offset is refused. A time more than 24 hours ahead of the server is refused.
- The enrollment and rotation responses carry a credential and send `Cache-Control: no-store`.
- A refused field returns `400` with `{"error": "Invalid request field", "field": "<name>"}`. The
  submitted value is never echoed. A refusal rejects the whole request, not only the bad item.
- Every request sends `Authorization: Bearer <token or credential>`. A request body is one JSON object;
  anything else is `400` with `field` `body`. Unknown keys are ignored. Required strings are trimmed
  before their length is checked.
- A machine request body may be at most 2 MiB by default. A larger one is `413` with
  `{"error": "Request body too large", "max_bytes": <limit>}`.

## Enroll

`POST /api/v1/ai-sandbox/agent/enroll`, authenticated with the enrollment token as a bearer token.

- Request: `name`, `platform` and `module_version`. Each is a non-empty string of at most 255
  characters with no unsafe characters (control characters, and invisible or bidirectional
  formatting characters). Zero-width joiners and non-joiners are allowed, so names in Persian, Indic
  and Sinhala scripts are accepted. A value made only of joiners is refused, since it would display
  blank.
- Response `201`: `data` holds `machine_id`, `credential` (shown once) and `expires_at`, which is
  90 days after the enrollment. The enrollment token is spent.
- A token that cannot be used (unknown, used, expired or revoked) gets `401` even when the body is
  also bad. See the status table below.

## Rotate

`POST /api/v1/ai-sandbox/agent/credential/rotate`, authenticated with the current credential.

- Response `200`: `data` holds `credential` (the new pending credential), `expires_at` and
  `activate_by`.
- `activate_by` is the current credential's expiry, in UTC with `Z`. After it, the pending
  credential is refused, because the current credential has expired.
- `expires_at` is provisional. It is 90 days after the rotate call. The real expiry is the new
  credential's first use plus 90 days. No response reports it until a later rotate returns it as
  `activate_by`.
- The old credential keeps working until the new one is first used. Then it stops at once.
- If the response is lost, rotate again with the old credential. It is still current.
- If an enroll response is lost, the token is spent. An administrator must issue a new token.
- There is no request body. Rotate before the current credential expires.
- Each rotate replaces the pending credential, so only the most recent one works. Do not run two
  rotations at once.
- Store the new credential durably before using it. Its first authenticated request activates it,
  even if that request is then answered `400`. If a request with it fails with another error, keep
  both credentials; if the old one then gets `401`, use the new one.

## Sync

`GET /api/v1/ai-sandbox/agent/sync`, authenticated with the credential. Send the HTTP `ETag` header value in
`If-None-Match`. An unchanged response is `304`.

- Response `200`: `data` holds `policy` (the full effective document, below), `etag` (a hash of the
  policy only), `poll_interval_s` (300), `max_stale_s` (604800) and `stop_sandbox_ids` (sorted).
- The HTTP `ETag` hashes the policy `etag` together with the sorted stop list, so a pending stop
  changes the header even when the policy has not changed.
- Error `500` with `{"error": "stored_policy_invalid"}` when a stored layer no longer parses.
- After applying a policy, report `data.etag` as `applied_etag`, not the HTTP `ETag`.
- Poll every `poll_interval_s`. A `200` or `304` is a successful contact. After `max_stale_s` without
  one, refuse new sandboxes and leave running ones. Never run without the policy.
- Stop each sandbox named in `stop_sandbox_ids`, then report it as `stopped`, or leave it out, in the
  next status report. It stays listed until then. On `304` the list is unchanged, so keep any stop not
  yet done.

### The policy document

`data.policy` is the output of the server's `effective_document` for the machine's organisation and
team. The values below come from running that function on the sample input shown after it. The
input is a valid policy, written in the form the administrator edits. The output is not valid input
to a policy write.

Sample input:

<!-- drift-guard: input -->
```json
{
  "version": 1,
  "network": {"endpoints": [
    {"host": "api.github.com", "port": 443, "binaries": ["/usr/bin/git"], "allow_private": false},
    {"host": "*.example.com", "port": 443, "allow_private": false}
  ]},
  "filesystem": {"read_only": ["/opt/tools"], "read_write": ["/home/agent/work"],
                 "deny": ["/home/agent/.ssh"]},
  "env": {"pass_through": ["PATH", "LANG"]},
  "credentials": ["github-readonly"],
  "mcp_servers": ["docs-search"],
  "resources": {"cpus": 2, "mem_mib": 2048}
}
```

Effective document (`data.policy`):

<!-- drift-guard: effective_document -->
```json
{
  "version": 1,
  "network": {
    "endpoints": [
      {"host": "*.example.com", "port": 443, "binaries": [], "allow_private": false},
      {"host": "api.github.com", "port": 443, "binaries": ["/usr/bin/git"], "allow_private": false}
    ]
  },
  "filesystem": {
    "read_only": ["/opt/tools"],
    "read_write": ["/home/agent/work"],
    "deny": ["/home/agent/.ssh"],
    "protect_git_hooks": true
  },
  "env": {"pass_through": ["LANG", "PATH"]},
  "credentials": ["github-readonly"],
  "mcp_servers": ["docs-search"],
  "resources": {"cpus": 2, "mem_mib": 2048, "pids_max": 1024, "nofile": 65536},
  "gvisor": {"enforce_tls_sni": true, "enforce_binary_identity": true, "guest_landlock": true}
}
```

What each key means:

- `version`: always `1`.
- `network.endpoints`: the allowed outbound connections. Each has a `host`, a `port`, `binaries`
  and `allow_private`. The order is set out under endpoint rules below.
- `host`: an exact name, or `*.domain`. `*.example.com` matches `a.example.com` and
  `b.c.example.com`. It does not match `example.com` itself. List `example.com` separately if it is
  needed.
- `binaries`: absolute paths of the programs allowed to use the endpoint. An empty list means any
  program may use it.
- `allow_private`: whether the endpoint may resolve to a private address. Keep it `false` unless the
  endpoint is an internal service that must be reached.
- `filesystem.read_only`, `read_write`, `deny`: each path is absolute (`/...`) or under the home
  directory (`~/...`). `deny` always wins. Between `read_only` and `read_write`, the deepest matching
  path wins. For the same path, `read_only` wins. An empty `read_only` or `read_write` allows nothing,
  and an empty `deny` denies nothing extra.
- Empty `endpoints`, `pass_through`, `credentials` and `mcp_servers` lists allow nothing. `binaries`
  is the exception: an empty list means any program.
- `filesystem.protect_git_hooks`: always `true` in the output. The policy input cannot set it.
- `env.pass_through`: the environment variables passed through to the sandbox.
- `credentials`: the names of the credentials the machine may use. These are names, not secrets.
  Secret values are not in the policy.
- `mcp_servers`: the names of the MCP servers allowed. Each is a plain name string.
- `resources`: `cpus`, `mem_mib`, `pids_max` and `nofile`. Unset values render as the gshell
  defaults shown above.
- `gvisor`: the safety switches, always `true`. The policy input cannot set them.

## Status

`POST /api/v1/ai-sandbox/agent/status`. The body is a complete snapshot.

- Request: `applied_etag`, `last_error` and `sandboxes`.
  - `applied_etag` may be omitted or `null`, or it may be 64 lowercase hexadecimal characters. Omitting
    it stores `null`, which means the machine has applied no known policy.
  - `last_error` may be omitted or `null`, or it may be text. Omitting it stores `null`.
  - `sandboxes` is a list of objects with `sandbox_id`, `agent`, `state` (`running` or `stopped`)
    and `started_at`. All four keys are required in each item. `sandbox_id` matches
    `[a-z0-9][a-z0-9._-]{0,127}`. `agent` is 1 to 255 characters.
- Refused, and the whole report is rejected: a non-string `applied_etag` or `last_error`; a bad
  `applied_etag`, `state` or `sandbox_id`; a `started_at` without an offset or more than 24 hours
  ahead; a repeated `sandbox_id`; an `agent` that is empty, over-long or has unsafe characters; a
  `sandboxes` value that is not a list, or an item that is not an object. The `400` names the first
  bad field.
- Cleaned, and the report is accepted: `last_error` has each unsafe character replaced with `?`, and
  is cut to 500 characters. Unsafe characters are control characters and invisible or bidirectional
  formatting characters. The zero-width joiner and non-joiner are not unsafe.
- A report with more than 200 sandboxes is refused with `413` (see the status table). A status report
  is never split.
- A running sandbox that the report leaves out is marked stopped.
- Response `200`: `data` holds `recorded`, the number of sandboxes stored.

## Audit

`POST /api/v1/ai-sandbox/agent/audit`.

- Request: `events` (a list) and `dropped`. `dropped` is an integer from 0 to 2147483647. It counts
  the events discarded since the last upload that returned `200`; reset it after a `200`.
- `sandbox_id` has the same format as in Status.
- Each event is an object with `event_id`, `occurred_at`, `sandbox_id`, `host`, `port`, `allowed`
  and `reason`. `host` and `reason` may be `null`. `binary_path` and `matched_rule` may be omitted or
  `null`.
- Refused, and the whole upload is rejected: a non-list `events`; a non-object event; `event_id` that
  is not a canonical lowercase UUID; `occurred_at` without an offset or more than 24 hours ahead; a bad
  `sandbox_id`; `port` outside 1 to 65535; `allowed` that is not a boolean; a missing key; and a
  non-string `host`, `binary_path`, `matched_rule` or `reason`.
- Cleaned, and the event is kept: `host` (up to 253 characters), `binary_path` (up to 1024),
  `matched_rule` (up to 255) and `reason` (up to 500). Unsafe characters become `?`. Longer text is
  cut, and the last character is an ellipsis. Text that is empty after cleaning is stored as `null`.
- An upload with more than 500 events is refused with `413` (see the status table). Keep each upload
  within the body limit as well as within 500 events.
- Response `200`: `data` holds `accepted` and `duplicates`. An event ID already stored is a duplicate,
  so resending it is safe.

## Status codes and what the module does

The module decides what to do with each answer. These are the module's rules.

| Status and body | Meaning | Module action |
|---|---|---|
| `400` `Invalid request field` with `field` | The named field is wrong, or the body is not a JSON object (then `field` is `body`). The whole request was refused. | Do not resend the same body. Fix the field, or report the bug. |
| `401` `Invalid enrollment token` | The enrollment token is unknown, used, expired or revoked. | Do not retry that token. An administrator must issue a new one. |
| `401` `Invalid machine credential` | The credential is unknown, superseded or expired. | If a newer credential from a rotation is stored, use it. Otherwise re-enroll the machine. |
| `409` `Team is no longer available for enrollment` | The token's team no longer exists in its organisation. | Permanent. Do not retry. An administrator must issue a new token without that team. |
| `409` `Request conflicts with stored state; retry` | A transient database conflict. | Retry later. |
| `410` `Machine revoked` | The machine has been revoked. | Stop running sandboxes and refuse new ones until an administrator re-enrolls or unenrolls the machine. |
| `413` `Request body too large`, with `max_bytes` | The body is over the byte limit. | Split audit uploads. A status report is never split. |
| `413` `Too many events in one upload` | The audit upload has more than 500 events. | Split the upload. |
| `413` `Too many sandboxes in one report` | The status report has more than 200 sandboxes. | Never split a status report. |
| `429` `Too many failed enrollment attempts` with `Retry-After` | Too many failed enrollment attempts from this client. | Wait for the `Retry-After` interval. |
| `500` `Machine store error` | The server could not complete a database operation. | Keep the last good policy. Retry with back-off. |
| `500` `stored_policy_invalid` | A stored policy layer no longer parses. | Keep the last good policy. |
| `503` `Machine store unavailable` | The database is temporarily unavailable. | Keep the last good policy, retry with back-off, and keep the offline limit counting. |
| `503` `feature_disabled` | The AI sandbox feature is off on the server. | Keep the last good policy and retry later. |

- A `409` is retried only when it says `retry`. The team message is permanent.
- The offline limit (`max_stale_s`) keeps counting through every `500` and `503`.

## Endpoint and path rules

- WaddleAI lists every entry with `allow_private: false` before every entry with `allow_private: true`.
  Keep the entries in the order sent.
- An entry matches a connection when its `host` matches, its `port` is equal, and the program is in
  `binaries` or `binaries` is empty. A connection that no entry matches is refused. A connection to a
  private address is allowed only if every matching entry has `allow_private: true`. With the order
  above, the first matching entry gives the same answer.
- "Private" means every address that is not globally routable. A connection to one is refused unless
  the rule above allows it:
  - IPv4: 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16 (includes cloud metadata),
    172.16.0.0/12, 192.0.0.0/24, 192.0.2.0/24, 192.88.99.0/24, 192.168.0.0/16, 198.18.0.0/15,
    198.51.100.0/24, 203.0.113.0/24, and 224.0.0.0 and above (multicast and reserved).
  - IPv6: `::`, `::1`, fc00::/7, fe80::/10, fec0::/10, ff00::/8, 100::/64, 2001::/23, 2001:db8::/32,
    2002::/16, 3fff::/20, 64:ff9b:1::/48, and any IPv4-mapped or IPv4-compatible address whose IPv4
    part is in the list above. 64:ff9b::/96 is private when its IPv4 part is in the list above.
  Check the address that the host name resolves to and connect to that same address, so that a later
  DNS answer cannot change the result.
- A scope that sets only `read_only` does not stop a lower scope from adding `read_write` below or
  beside it. To set a read-only ceiling, also set `read_write` (`[]` is valid).
- `/` does not cover `~/...` paths.
