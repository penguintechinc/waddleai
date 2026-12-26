//! `waddleai ai-sandbox ...` -- sandbox policies, enrollment tokens, machines, sandboxes and audit.
//!
//! A thin client over `/api/v1/ai-sandbox`. The server decides tenancy and validation; this module
//! only shapes the request. An enrollment token is printed to stdout once and never to stderr, and
//! no error or note carries it.

use std::io::Read;

use clap::{Subcommand, ValueEnum};
use serde_json::{json, Map, Value};

use crate::api_client::ApiClient;
use crate::error::{CliError, Result};
use crate::vllm::pretty;

const BASE: &str = "/api/v1/ai-sandbox";

/// `waddleai ai-sandbox` subcommands.
#[derive(Debug, Subcommand)]
pub enum AiSandboxCommand {
    /// Manage sandbox policies at global, organization and team scope.
    Policy {
        #[command(subcommand)]
        action: PolicyCommand,
    },
    /// List enrolled machines, or revoke one.
    Machine {
        #[command(subcommand)]
        action: MachineCommand,
    },
    /// Create, list or revoke enrollment tokens.
    Token {
        #[command(subcommand)]
        action: TokenCommand,
    },
    /// List sandboxes, or ask a machine to stop one.
    Sandbox {
        #[command(subcommand)]
        action: SandboxCommand,
    },
    /// Search sandbox audit events.
    Audit {
        /// Only events from this machine (UUID).
        #[arg(long)]
        machine: Option<String>,
        /// Only allowed (true) or denied (false) events.
        #[arg(long)]
        allowed: Option<bool>,
        /// Events at or after this time (ISO 8601).
        #[arg(long)]
        since: Option<String>,
        /// Events before this time (ISO 8601).
        #[arg(long)]
        until: Option<String>,
    },
}

#[derive(Debug, Clone, Copy, ValueEnum)]
pub enum PolicyScope {
    Global,
    Org,
    Team,
}

impl PolicyScope {
    fn as_str(self) -> &'static str {
        match self {
            PolicyScope::Global => "global",
            PolicyScope::Org => "org",
            PolicyScope::Team => "team",
        }
    }
}

#[derive(Debug, Subcommand)]
pub enum PolicyCommand {
    /// List the policies you may read.
    List,
    /// Create or update the policy at one scope from a JSON file ("-" reads stdin).
    Set {
        #[arg(long, value_enum)]
        scope: PolicyScope,
        /// Organization ID (required for org and team scope; admins must name it).
        #[arg(long)]
        org: Option<i64>,
        /// Team ID (team scope).
        #[arg(long)]
        team: Option<i64>,
        /// Path to the policy JSON document, or "-" for stdin.
        #[arg(long)]
        file: String,
        /// Revision you are replacing. Omit when creating a new policy.
        #[arg(long)]
        expected_revision: Option<i64>,
    },
    /// Delete a policy. The revision must match the stored one.
    Delete {
        id: i64,
        /// Revision you are deleting (required; a stale value is refused with 409).
        #[arg(long)]
        expected_revision: i64,
    },
    /// Show a policy's revision history, newest first.
    History { id: i64 },
    /// Show the merged policy for an organization, optionally narrowed to a team.
    Effective {
        /// Organization ID (required for administrators).
        #[arg(long)]
        org: Option<i64>,
        /// Team ID.
        #[arg(long)]
        team: Option<i64>,
    },
}

#[derive(Debug, Subcommand)]
pub enum MachineCommand {
    /// List machines.
    List,
    /// Revoke a machine. Its credentials stop working at once.
    Revoke {
        /// Machine ID (UUID).
        id: String,
    },
}

#[derive(Debug, Subcommand)]
pub enum TokenCommand {
    /// Create a single-use enrollment token. The token is printed once, to stdout.
    Create {
        #[arg(long)]
        label: String,
        /// Team the enrolled machine joins.
        #[arg(long)]
        team: Option<i64>,
        /// Hours until the token expires (1 to 168; server default applies if omitted).
        #[arg(long)]
        expires_in_hours: Option<i64>,
        /// Organization ID (required for administrators).
        #[arg(long)]
        org: Option<i64>,
    },
    /// List enrollment tokens. Tokens themselves are never shown again.
    List,
    /// Revoke an enrollment token.
    Revoke { id: i64 },
}

#[derive(Debug, Subcommand)]
pub enum SandboxCommand {
    /// List sandboxes.
    List,
    /// Ask a machine to stop one running sandbox. The machine acts at its next sync.
    Stop {
        /// Machine ID (UUID).
        machine_id: String,
        /// Sandbox ID.
        sandbox_id: String,
    },
}

/// What a command prints: `stdout` for the result, and an optional `note` for stderr.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Rendered {
    pub stdout: String,
    pub note: Option<String>,
}

fn json_out(val: &Value) -> Result<Rendered> {
    Ok(Rendered {
        stdout: pretty(val)?,
        note: None,
    })
}

/// Percent-encodes one path segment, so an ID is never read as a path separator.
fn encode_segment(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for b in raw.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            out.push(char::from(b));
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

/// Reads a policy document from a file, or from stdin when `file` is "-".
fn read_document(file: &str) -> Result<Value> {
    let raw = if file == "-" {
        let mut buf = String::new();
        std::io::stdin().read_to_string(&mut buf)?;
        buf
    } else {
        std::fs::read_to_string(file)?
    };
    serde_json::from_str(&raw)
        .map_err(|e| CliError::InvalidInput(format!("policy document is not valid JSON: {e}")))
}

pub async fn run(api: &ApiClient, action: AiSandboxCommand) -> Result<()> {
    let out = execute(api, action).await?;
    if !out.stdout.is_empty() {
        println!("{}", out.stdout);
    }
    if let Some(note) = out.note {
        eprintln!("{note}");
    }
    Ok(())
}

pub async fn execute(api: &ApiClient, action: AiSandboxCommand) -> Result<Rendered> {
    match action {
        AiSandboxCommand::Policy { action } => policy(api, action).await,
        AiSandboxCommand::Machine { action } => match action {
            MachineCommand::List => json_out(&api.get_json(&format!("{BASE}/machines")).await?),
            MachineCommand::Revoke { id } => {
                let path = format!("{BASE}/machines/{}/revoke", encode_segment(&id));
                json_out(&api.post_json_empty(&path).await?)
            }
        },
        AiSandboxCommand::Token { action } => token(api, action).await,
        AiSandboxCommand::Sandbox { action } => match action {
            SandboxCommand::List => json_out(&api.get_json(&format!("{BASE}/sandboxes")).await?),
            SandboxCommand::Stop {
                machine_id,
                sandbox_id,
            } => {
                let path = format!(
                    "{BASE}/machines/{}/sandboxes/{}/stop",
                    encode_segment(&machine_id),
                    encode_segment(&sandbox_id)
                );
                json_out(&api.post_json_empty(&path).await?)
            }
        },
        AiSandboxCommand::Audit {
            machine,
            allowed,
            since,
            until,
        } => {
            let mut q = Vec::new();
            if let Some(v) = machine {
                q.push(("machine_id", v));
            }
            if let Some(v) = allowed {
                q.push(("allowed", v.to_string()));
            }
            if let Some(v) = since {
                q.push(("since", v));
            }
            if let Some(v) = until {
                q.push(("until", v));
            }
            json_out(&api.get_json_query(&format!("{BASE}/audit"), &q).await?)
        }
    }
}

async fn policy(api: &ApiClient, action: PolicyCommand) -> Result<Rendered> {
    match action {
        PolicyCommand::List => json_out(&api.get_json(&format!("{BASE}/policies")).await?),
        PolicyCommand::Set {
            scope,
            org,
            team,
            file,
            expected_revision,
        } => {
            let mut body = Map::new();
            body.insert("scope_type".into(), json!(scope.as_str()));
            body.insert("document".into(), read_document(&file)?);
            if let Some(v) = org {
                body.insert("organization_id".into(), json!(v));
            }
            if let Some(v) = team {
                body.insert("team_id".into(), json!(v));
            }
            if let Some(v) = expected_revision {
                body.insert("expected_revision".into(), json!(v));
            }
            let val: Value = api
                .put_json(&format!("{BASE}/policies"), &Value::Object(body))
                .await?;
            json_out(&val)
        }
        PolicyCommand::Delete {
            id,
            expected_revision,
        } => {
            let path = format!("{BASE}/policies/{id}");
            let q = [("expected_revision", expected_revision.to_string())];
            json_out(&api.delete_json_query(&path, &q).await?)
        }
        PolicyCommand::History { id } => json_out(
            &api.get_json(&format!("{BASE}/policies/{id}/revisions"))
                .await?,
        ),
        PolicyCommand::Effective { org, team } => {
            let mut q = Vec::new();
            if let Some(v) = org {
                q.push(("organization_id", v.to_string()));
            }
            if let Some(v) = team {
                q.push(("team_id", v.to_string()));
            }
            json_out(
                &api.get_json_query(&format!("{BASE}/policies/effective"), &q)
                    .await?,
            )
        }
    }
}

async fn token(api: &ApiClient, action: TokenCommand) -> Result<Rendered> {
    match action {
        TokenCommand::Create {
            label,
            team,
            expires_in_hours,
            org,
        } => {
            let mut body = Map::new();
            body.insert("label".into(), json!(label));
            if let Some(v) = team {
                body.insert("team_id".into(), json!(v));
            }
            if let Some(v) = expires_in_hours {
                body.insert("expires_in_hours".into(), json!(v));
            }
            if let Some(v) = org {
                body.insert("organization_id".into(), json!(v));
            }
            let val: Value = api
                .post_json(&format!("{BASE}/enrollment-tokens"), &Value::Object(body))
                .await?;
            let data = val.get("data").unwrap_or(&val);
            let token = data
                .get("token")
                .and_then(Value::as_str)
                .ok_or_else(|| CliError::InvalidInput("server response has no token".into()))?;
            let id = data
                .get("id")
                .map_or_else(|| "?".to_string(), Value::to_string);
            let expires = data
                .get("expires_at")
                .and_then(Value::as_str)
                .unwrap_or("unknown");
            Ok(Rendered {
                stdout: token.to_string(),
                note: Some(format!(
                    "enrollment token {id} expires {expires}. It is shown once; store it now."
                )),
            })
        }
        TokenCommand::List => json_out(&api.get_json(&format!("{BASE}/enrollment-tokens")).await?),
        TokenCommand::Revoke { id } => json_out(
            &api.delete_json(&format!("{BASE}/enrollment-tokens/{id}"))
                .await?,
        ),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use wiremock::matchers::{body_json, method, path, query_param};
    use wiremock::{Mock, MockServer, ResponseTemplate};

    fn client(server: &MockServer) -> ApiClient {
        ApiClient::new(server.uri(), Some("at-test".into())).expect("client")
    }

    async fn reply(server: &MockServer, m: &str, p: &str, body: Value) {
        Mock::given(method(m))
            .and(path(p))
            .respond_with(ResponseTemplate::new(200).set_body_json(body))
            .expect(1)
            .mount(server)
            .await;
    }

    fn temp_file(name: &str, contents: &str) -> String {
        let file = std::env::temp_dir().join(format!(
            "waddleai-ai-sandbox-{name}-{}.json",
            std::process::id()
        ));
        std::fs::write(&file, contents).expect("write temp file");
        file.to_string_lossy().into_owned()
    }

    const MACHINE: &str = "8f14e45f-ceea-4b6e-9f5e-0c2a7d9e1b2c";

    #[tokio::test]
    async fn policy_list_gets_the_policies() {
        let server = MockServer::start().await;
        reply(
            &server,
            "GET",
            "/api/v1/ai-sandbox/policies",
            json!({"data": []}),
        )
        .await;
        let out = execute(
            &client(&server),
            AiSandboxCommand::Policy {
                action: PolicyCommand::List,
            },
        )
        .await
        .expect("list");
        assert!(out.stdout.contains("\"data\""));
    }

    #[tokio::test]
    async fn policy_set_puts_the_file_document_with_scope_and_expected_revision() {
        let server = MockServer::start().await;
        let file = temp_file("set", r#"{"version":1,"env":{"pass_through":[]}}"#);
        Mock::given(method("PUT"))
            .and(path("/api/v1/ai-sandbox/policies"))
            .and(body_json(json!({
                "scope_type": "org",
                "document": {"version": 1, "env": {"pass_through": []}},
                "organization_id": 3,
                "expected_revision": 2
            })))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"data": {}})))
            .expect(1)
            .mount(&server)
            .await;
        let cmd = AiSandboxCommand::Policy {
            action: PolicyCommand::Set {
                scope: PolicyScope::Org,
                org: Some(3),
                team: None,
                file: file.clone(),
                expected_revision: Some(2),
            },
        };
        execute(&client(&server), cmd).await.expect("set");
        let _ = std::fs::remove_file(file);
    }

    #[tokio::test]
    async fn policy_delete_sends_expected_revision_as_a_query_parameter() {
        let server = MockServer::start().await;
        Mock::given(method("DELETE"))
            .and(path("/api/v1/ai-sandbox/policies/7"))
            .and(query_param("expected_revision", "4"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"data": {"id": 7}})))
            .expect(1)
            .mount(&server)
            .await;
        let cmd = AiSandboxCommand::Policy {
            action: PolicyCommand::Delete {
                id: 7,
                expected_revision: 4,
            },
        };
        execute(&client(&server), cmd).await.expect("delete");
    }

    #[tokio::test]
    async fn policy_history_gets_the_revisions() {
        let server = MockServer::start().await;
        reply(
            &server,
            "GET",
            "/api/v1/ai-sandbox/policies/7/revisions",
            json!({"data": []}),
        )
        .await;
        let cmd = AiSandboxCommand::Policy {
            action: PolicyCommand::History { id: 7 },
        };
        execute(&client(&server), cmd).await.expect("history");
    }

    #[tokio::test]
    async fn policy_effective_sends_org_and_team() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/ai-sandbox/policies/effective"))
            .and(query_param("organization_id", "3"))
            .and(query_param("team_id", "9"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"data": {}})))
            .expect(1)
            .mount(&server)
            .await;
        let cmd = AiSandboxCommand::Policy {
            action: PolicyCommand::Effective {
                org: Some(3),
                team: Some(9),
            },
        };
        execute(&client(&server), cmd).await.expect("effective");
    }

    #[tokio::test]
    async fn machine_list_gets_the_machines() {
        let server = MockServer::start().await;
        reply(
            &server,
            "GET",
            "/api/v1/ai-sandbox/machines",
            json!({"data": []}),
        )
        .await;
        let cmd = AiSandboxCommand::Machine {
            action: MachineCommand::List,
        };
        execute(&client(&server), cmd).await.expect("machine list");
    }

    #[tokio::test]
    async fn machine_revoke_posts_to_the_revoke_route() {
        let server = MockServer::start().await;
        reply(
            &server,
            "POST",
            &format!("/api/v1/ai-sandbox/machines/{MACHINE}/revoke"),
            json!({"data": {"status": "revoked"}}),
        )
        .await;
        let cmd = AiSandboxCommand::Machine {
            action: MachineCommand::Revoke { id: MACHINE.into() },
        };
        execute(&client(&server), cmd)
            .await
            .expect("machine revoke");
    }

    #[tokio::test]
    async fn token_create_posts_the_body_and_prints_the_token_once_to_stdout() {
        let server = MockServer::start().await;
        Mock::given(method("POST"))
            .and(path("/api/v1/ai-sandbox/enrollment-tokens"))
            .and(body_json(json!({
                "label": "laptop",
                "expires_in_hours": 24,
                "organization_id": 3
            })))
            .respond_with(ResponseTemplate::new(201).set_body_json(json!({
                "status": "success",
                "data": {"id": 5, "expires_at": "2026-12-27T00:00:00", "token": "wase_SECRETVALUE"},
                "meta": {}
            })))
            .expect(1)
            .mount(&server)
            .await;
        let cmd = AiSandboxCommand::Token {
            action: TokenCommand::Create {
                label: "laptop".into(),
                team: None,
                expires_in_hours: Some(24),
                org: Some(3),
            },
        };
        let out = execute(&client(&server), cmd).await.expect("token create");
        assert_eq!(out.stdout, "wase_SECRETVALUE");
        assert_eq!(out.stdout.matches("wase_SECRETVALUE").count(), 1);
        let note = out.note.expect("a note on stderr");
        assert!(
            !note.contains("wase_"),
            "the note must never carry the token"
        );
        assert!(note.contains('5'));
    }

    #[tokio::test]
    async fn token_list_gets_the_tokens() {
        let server = MockServer::start().await;
        reply(
            &server,
            "GET",
            "/api/v1/ai-sandbox/enrollment-tokens",
            json!({"data": []}),
        )
        .await;
        let cmd = AiSandboxCommand::Token {
            action: TokenCommand::List,
        };
        execute(&client(&server), cmd).await.expect("token list");
    }

    #[tokio::test]
    async fn token_revoke_deletes_the_token() {
        let server = MockServer::start().await;
        reply(
            &server,
            "DELETE",
            "/api/v1/ai-sandbox/enrollment-tokens/5",
            json!({"data": {"id": 5, "status": "revoked"}}),
        )
        .await;
        let cmd = AiSandboxCommand::Token {
            action: TokenCommand::Revoke { id: 5 },
        };
        execute(&client(&server), cmd).await.expect("token revoke");
    }

    #[tokio::test]
    async fn sandbox_list_gets_the_sandboxes() {
        let server = MockServer::start().await;
        reply(
            &server,
            "GET",
            "/api/v1/ai-sandbox/sandboxes",
            json!({"data": []}),
        )
        .await;
        let cmd = AiSandboxCommand::Sandbox {
            action: SandboxCommand::List,
        };
        execute(&client(&server), cmd).await.expect("sandbox list");
    }

    #[tokio::test]
    async fn sandbox_stop_posts_to_the_stop_route() {
        let server = MockServer::start().await;
        reply(
            &server,
            "POST",
            &format!("/api/v1/ai-sandbox/machines/{MACHINE}/sandboxes/sb-1/stop"),
            json!({"data": {"status": "stop_requested"}}),
        )
        .await;
        let cmd = AiSandboxCommand::Sandbox {
            action: SandboxCommand::Stop {
                machine_id: MACHINE.into(),
                sandbox_id: "sb-1".into(),
            },
        };
        execute(&client(&server), cmd).await.expect("sandbox stop");
    }

    #[tokio::test]
    async fn audit_sends_the_filters_as_query_parameters() {
        let server = MockServer::start().await;
        Mock::given(method("GET"))
            .and(path("/api/v1/ai-sandbox/audit"))
            .and(query_param("machine_id", MACHINE))
            .and(query_param("allowed", "false"))
            .and(query_param("since", "2026-12-01T00:00:00Z"))
            .and(query_param("until", "2026-12-26T00:00:00Z"))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!({"data": []})))
            .expect(1)
            .mount(&server)
            .await;
        let cmd = AiSandboxCommand::Audit {
            machine: Some(MACHINE.into()),
            allowed: Some(false),
            since: Some("2026-12-01T00:00:00Z".into()),
            until: Some("2026-12-26T00:00:00Z".into()),
        };
        execute(&client(&server), cmd).await.expect("audit");
    }

    #[tokio::test]
    async fn set_reports_field_from_400() {
        let server = MockServer::start().await;
        Mock::given(method("PUT"))
            .and(path("/api/v1/ai-sandbox/policies"))
            .respond_with(ResponseTemplate::new(400).set_body_json(json!({
                "error": "Invalid policy document",
                "field": "network.endpoints[0].port"
            })))
            .mount(&server)
            .await;
        let file = temp_file("bad", "{}");
        let cmd = AiSandboxCommand::Policy {
            action: PolicyCommand::Set {
                scope: PolicyScope::Global,
                org: None,
                team: None,
                file: file.clone(),
                expected_revision: None,
            },
        };
        let err = execute(&client(&server), cmd)
            .await
            .expect_err("400 is an error");
        let _ = std::fs::remove_file(file);
        match err {
            CliError::Api { status, message } => {
                assert_eq!(status, 400);
                assert!(message.contains("Invalid policy document"), "{message}");
                assert!(message.contains("network.endpoints[0].port"), "{message}");
            }
            other => panic!("expected an API error, got {other:?}"),
        }
    }

    #[test]
    fn path_segments_are_percent_encoded() {
        assert_eq!(encode_segment("a b/c?d"), "a%20b%2Fc%3Fd");
        assert_eq!(encode_segment("sb-1._~"), "sb-1._~");
    }
}
