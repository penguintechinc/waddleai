# WaddleAI Records of Processing (GDPR Art. 30)

> **DRAFT — for DPO and counsel review. Not a compliance attestation.**
> Activities are derived from code. Fields marked `TODO` are unknown and must be filled by the controller. Retention and legal basis are not invented here.
>
> Sources: `services/management/app/models_sqlalchemy.py`, `services/management/app/dsar.py` (data-holding manifest), `shared/utils/llm_connectors.py`, `shared/utils/feature_flags.py`, `shared/licensing/`, `proxy/apps/proxy_server/main.py`.

## Controller and processor details

| Field | Value |
|---|---|
| Controller name and contact | TODO |
| Joint controller arrangements | TODO |
| Representative (Art. 27), if required | TODO |
| DPO contact | TODO |

## Processing activities

Each row is one activity. Retention is `TODO` for every row until the business approves periods.

### A. Account and identity management

| Item | Detail |
|---|---|
| Purpose | Create, authenticate and administer user and service accounts |
| Data subjects | Administrators, staff, service accounts |
| Personal data | username, email, password hash, role, organization, enabled flag, timestamps, login IP, login count (`users`); team membership (`team_members`) |
| Recipients | Internal only. TODO: confirm whether an external identity provider (OIDC) is used in the deployment described |
| International transfer | TODO |
| Retention | TODO |
| Security measures | Hashed passwords, role-based access, audit trail (`audit_log`) |
| DSAR support | Export and anonymizing erasure in `services/management/app/dsar.py` |

### B. API access and credentials

| Item | Detail |
|---|---|
| Purpose | Issue and validate API keys and virtual keys; authenticate proxy requests |
| Data subjects | API users, service accounts |
| Personal data | Key records linked to user (`api_keys`, `virtual_keys`); keys stored hashed |
| Recipients | Internal; Valkey cache for auth lookups (self-hosted) |
| Retention | TODO |

### C. Request proxying to AI providers

| Item | Detail |
|---|---|
| Purpose | Forward prompts to the configured model and return the response |
| Data subjects | API users; any third party whose data appears in a prompt |
| Personal data | Prompt and response content (not stored by default, except where memory, summaries or security samples apply); user and key identifiers |
| Recipients | The model provider configured per deployment (see `SUB_PROCESSORS.md`) |
| International transfer | Depends on provider and region chosen by the operator. TODO |
| Retention | Provider-side retention is governed by the provider's terms. TODO for WaddleAI-side |

### D. Usage metering, quotas and cost

| Item | Detail |
|---|---|
| Purpose | Enforce token quotas and rate limits; compute cost and chargeback |
| Data subjects | API users |
| Personal data | `token_usage`, `usage_logs`, `quota_usage_ledger`, `quota_user_reservation`, `quota_override` (user and key references, token counts, cost) |
| Retention | TODO |

### E. Content filtering and security events

| Item | Detail |
|---|---|
| Purpose | Detect and block PII, PCI, prompt injection and policy violations; record security decisions |
| Data subjects | API users |
| Personal data | IP address and `prompt_sample` in `security_logs`; filter decisions and sampled excerpts in `content_filter_audit_log`; bypass grants (`security_bypass_grants`) |
| Automated decision-making | Yes: blocking is automated. Tier 3 NER is gated by a licence entitlement and a feature flag. TODO: Art. 22 assessment |
| Recipients | Internal. Tier 4 LLM auditor runs locally (ShieldGemma via Ollama) by default |
| Retention | TODO |

### F. Conversation memory and summaries

| Item | Detail |
|---|---|
| Purpose | Provide session and long-term memory when enabled by the operator |
| Data subjects | API users |
| Personal data | Message content and generated summaries (`memory_embeddings`, `conversation_summaries`, `session_scratchpad`); embeddings (`embedding_cache`, `local_vector_points`) |
| Recipients | Internal. Vector store in PostgreSQL with pgvector (self-hosted) |
| Retention | `expires_at` mechanism exists on memory and summary rows. TODO: approved period |
| Opt-in | Operator-enabled via memory configuration. TODO: confirm whether end users are told |

### G. Knowledge retrieval and code indexing

| Item | Detail |
|---|---|
| Purpose | Index operator-supplied documents and repositories for retrieval |
| Data subjects | Anyone whose personal data appears in indexed content; repository contributors (commit metadata where indexed) |
| Personal data | Repository source URLs and credentials reference (`code_repos`), indexed text (`code_chunks`, `rag_documents`), crawled docs (`docs_sources`, `docs_cache_pages`) |
| Recipients | Internal. Repository hosts accessed with operator credentials |
| Retention | TODO |

### H. Provider credential management

| Item | Detail |
|---|---|
| Purpose | Store and rotate provider API keys used for outbound requests |
| Data subjects | Operators and administrators (where account metadata identifies a person) |
| Personal data | Provider API key and account metadata (`provider_credentials`, `connection_links`) |
| Security measures | Encryption at rest. TODO: confirm method and key custody |
| Retention | TODO |

### I. Feature flags and product analytics

| Item | Detail |
|---|---|
| Purpose | Evaluate operator-controlled feature flags |
| Data subjects | Users whose `distinct_id` is sent to the flag service |
| Personal data | `distinct_id` value. TODO: confirm exact identifier and whether it is pseudonymous |
| Recipients | Default flag host is `https://license.penguintech.io` (`shared/utils/feature_flags.py`), a PenguinTech-operated endpoint; overridable via `POSTHOG_HOST`. See `SUB_PROCESSORS.md` |
| Retention | TODO |

### J. Licensing and usage reporting

| Item | Detail |
|---|---|
| Purpose | Validate licence entitlement and report usage statistics |
| Data subjects | Operator organization (licence holder) |
| Personal data | License key; usage statistics. TODO: confirm whether any user-level data is included |
| Recipients | PenguinTech license server (`license.penguintech.io`) |
| Retention | TODO |

### K. Observability

| Item | Detail |
|---|---|
| Purpose | Metrics, traces and logs for operation and incident response |
| Data subjects | API users, administrators |
| Personal data | Logs and traces may carry identifiers. The codebase states that secrets must not go into span or log data; TODO: verify redaction for prompt content |
| Recipients | Operator-configured OpenTelemetry collector (`OTEL_EXPORTER_OTLP_ENDPOINT`), Prometheus |
| Retention | TODO |

### L. Data-subject requests

| Item | Detail |
|---|---|
| Purpose | Honor access and erasure requests |
| Personal data | Identity-table fields and request records |
| Open item | Erasure does not cover `mcp_user_links`, `ailb_usage_records` or organization-scope memory (see `PRIVACY_NOTICE.md` section 10) |

## Open questions for DPO and counsel

1. Controller and processor role for each deployment model (self-hosted vs. hosted).
2. Retention periods for activities A to K.
3. Lawful basis per activity.
4. Transfer mechanisms for each cloud provider.
5. DPIA required for activities C, E and F?
6. Whether erasure must also cover organization-scope memory and summaries, and the two stores with no user mapping.
7. Encryption method and key custody for `provider_credentials`.
8. Whether `distinct_id` is personal data under the operator's policy.
