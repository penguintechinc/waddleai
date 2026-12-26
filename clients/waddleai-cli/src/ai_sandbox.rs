//! `waddleai ai-sandbox ...` -- sandbox policies, enrollment tokens, machines, sandboxes and audit.
//!
//! A thin client over `/api/v1/ai-sandbox`. The server decides tenancy and validation; this module
//! only shapes the request. An enrollment token is printed to stdout once and never to stderr, and
//! no error or note carries it.

use std::io::Read;

use clap::{Args, Subcommand, ValueEnum};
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
        #[command(flatten)]
        paging: Paging,
    },
}

/// Page and page size for a list command. Omitted values leave the server default in place.
#[derive(Debug, Default, Clone, Copy, Args)]
pub struct Paging {
    /// Page to fetch, starting at 1. Omit for the first page.
    #[arg(long, value_parser = clap::value_parser!(i64).range(1..))]
    pub page: Option<i64>,
    /// Rows per page, from 1 to 1000. Omit for the server default (100).
    #[arg(long, value_parser = clap::value_parser!(i64).range(1..=1000))]
    pub limit: Option<i64>,
}

impl Paging {
    fn query(self) -> Vec<(&'static str, String)> {
        let mut q = Vec::new();
        if let Some(p) = self.page {
            q.push(("page", p.to_string()));
        }
        if let Some(l) = self.limit {
            q.push(("limit", l.to_string()));
        }
        q
    }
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
    List {
        #[command(flatten)]
        paging: Paging,
    },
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
    History {
        id: i64,
        #[command(flatten)]
        paging: Paging,
    },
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
    List {
        #[command(flatten)]
        paging: Paging,
    },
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
        /// Label for the token, so you can recognise it later in `token list`.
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
    List {
        #[command(flatten)]
        paging: Paging,
    },
    /// Revoke an enrollment token.
    Revoke { id: i64 },
}

#[derive(Debug, Subcommand)]
pub enum SandboxCommand {
    /// List sandboxes.
    List {
        #[command(flatten)]
        paging: Paging,
    },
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

/// Encodes an ID taken from the command line for use as one path segment. An empty ID, or a
/// dot segment, would change the route, so it is refused before any request is sent.
fn path_id(raw: &str, what: &str) -> Result<String> {
    if raw.is_empty() || raw == "." || raw == ".." {
        return Err(CliError::InvalidInput(format!(
            "{what} must be an ID, not empty, \".\" or \"..\""
        )));
    }
    Ok(encode_segment(raw))
}

/// Parses a policy document read from `file`, or from `stdin` when `file` is "-". Parse errors
/// never echo the document's content.
fn read_source(file: &str, stdin: &mut dyn Read) -> Result<Value> {
    let raw = if file == "-" {
        let mut buf = String::new();
        stdin.read_to_string(&mut buf)?;
        buf
    } else {
        std::fs::read_to_string(file)
            .map_err(|e| CliError::InvalidInput(format!("cannot read policy file {file}: {e}")))?
    };
    serde_json::from_str(&raw)
        .map_err(|e| CliError::InvalidInput(format!("policy document is not valid JSON: {e}")))
}

fn read_document(file: &str) -> Result<Value> {
    read_source(file, &mut std::io::stdin())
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
            MachineCommand::List { paging } => json_out(
                &api.get_json_query(&format!("{BASE}/machines"), &paging.query())
                    .await?,
            ),
            MachineCommand::Revoke { id } => {
                let path = format!("{BASE}/machines/{}/revoke", path_id(&id, "machine ID")?);
                json_out(&api.post_json_empty(&path).await?)
            }
        },
        AiSandboxCommand::Token { action } => token(api, action).await,
        AiSandboxCommand::Sandbox { action } => match action {
            SandboxCommand::List { paging } => json_out(
                &api.get_json_query(&format!("{BASE}/sandboxes"), &paging.query())
                    .await?,
            ),
            SandboxCommand::Stop {
                machine_id,
                sandbox_id,
            } => {
                let path = format!(
                    "{BASE}/machines/{}/sandboxes/{}/stop",
                    path_id(&machine_id, "machine ID")?,
                    path_id(&sandbox_id, "sandbox ID")?
                );
                json_out(&api.post_json_empty(&path).await?)
            }
        },
        AiSandboxCommand::Audit {
            machine,
            allowed,
            since,
            until,
            paging,
        } => {
            let mut q = paging.query();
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
        PolicyCommand::List { paging } => json_out(
            &api.get_json_query(&format!("{BASE}/policies"), &paging.query())
                .await?,
        ),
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
        PolicyCommand::History { id, paging } => json_out(
            &api.get_json_query(&format!("{BASE}/policies/{id}/revisions"), &paging.query())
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
        TokenCommand::List { paging } => json_out(
            &api.get_json_query(&format!("{BASE}/enrollment-tokens"), &paging.query())
                .await?,
        ),
        TokenCommand::Revoke { id } => json_out(
            &api.delete_json(&format!("{BASE}/enrollment-tokens/{id}"))
                .await?,
        ),
    }
}

#[cfg(test)]
#[path = "ai_sandbox_tests.rs"]
mod tests;
