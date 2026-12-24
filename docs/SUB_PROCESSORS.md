# WaddleAI Sub-processor List

> **DRAFT — for DPO and counsel review. Not for publication.**
> A sub-processor is a third party that processes personal data on the controller's behalf. Whether a provider is a sub-processor depends on the deployment: it is a third party only if the operator sends data to it. Self-hosted components are listed separately because they are not third parties.
>
> Sources: `shared/utils/llm_connectors.py` (connector classes), `shared/utils/feature_flags.py` (flag host default), `shared/licensing/` (license server URL), OTLP endpoint env var `OTEL_EXPORTER_OTLP_ENDPOINT` (25 references across the codebase). Location, DPA status and transfer mechanisms are `TODO` for every entry.

## A. Model providers (operator-configured, third party when used)

Data sent: prompts, responses, user and key identifiers needed for routing. Active only when the operator adds a provider credential.

| Provider | Connector class | Data sent | Location / transfer | DPA | Notes |
|---|---|---|---|---|---|
| OpenAI | `OpenAIConnector` | prompts, responses | TODO | TODO | Also covers OpenAI-compatible endpoints |
| xAI | `XAIConnector` | prompts, responses | TODO | TODO | Subclass of the OpenAI connector |
| Anthropic | `AnthropicConnector` | prompts, responses | TODO | TODO | |
| Google (Gemini) | `GeminiConnector` | prompts, responses | TODO | TODO | |
| AWS (Bedrock) | `BedrockConnector` | prompts, responses | TODO | TODO | Region chosen by the operator |

## B. Feature flags and licensing (PenguinTech-operated by default)

| Service | Default endpoint | Data sent | Location / transfer | DPA | Notes |
|---|---|---|---|---|---|
| PenguinTech license server | `https://license.penguintech.io` (`LICENSE_SERVER_URL`) | license key, usage statistics (keepalive) | TODO | TODO | Enforcement only in release mode (`RELEASE_MODE`) |
| Feature-flag service | `https://license.penguintech.io` by default (`POSTHOG_HOST`, `shared/utils/feature_flags.py`) | `distinct_id` for flag evaluation | TODO | TODO | Confirm whether this default endpoint forwards to a third-party flag vendor. Operators can point `POSTHOG_HOST` elsewhere |

## C. Operator-configured telemetry (third party only if the operator sends to one)

| Service | Configuration | Data sent | Notes |
|---|---|---|---|
| OpenTelemetry collector | `OTEL_EXPORTER_OTLP_ENDPOINT` | traces, metrics, logs | No default third-party endpoint in code. TODO: confirm whether logs can include prompt content |

## D. Self-hosted components (not third parties when run by the operator)

These run inside the operator's infrastructure. They are listed so that counsel can see the full data path.

| Component | Role | Holds personal data |
|---|---|---|
| PostgreSQL with pgvector | primary database and vector store | yes (see RECORDS_OF_PROCESSING.md) |
| Valkey | cache and auth lookup | yes, transient (keys and session data) |
| Qdrant | vector store (optional) | yes, if memory or RAG uses it |
| Ollama | local model and guard classifier (ShieldGemma) | prompts processed locally |
| llama.cpp, vLLM, Ray | self-hosted inference | prompts processed locally |
| Neo4j | graph store for CodeRAG (per planned platform) | TODO: confirm whether deployed in the release described |

## E. Not in use / not confirmed

- **Sentry:** no code reference found in `shared/`, `proxy/` or `services/`. Excluded until confirmed.
- **auth.penguintech.io:** appears in documentation, not in the code paths searched. TODO: confirm whether it is an identity provider in any deployment.
- **Email delivery (SMTP):** SMTP references exist in code. TODO: confirm provider and whether personal data is sent.

## Open questions for DPO and counsel

1. Which model providers are enabled in the hosted offering, and their DPA and transfer status.
2. Whether the default flag and license host at `license.penguintech.io` receives `distinct_id` values, and whether that counts as a transfer.
3. Whether SMTP is used for any notification containing personal data.
4. Whether any sub-processor is engaged for support or logging.
