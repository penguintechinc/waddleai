//! Unit tests for `ai_sandbox`. Kept in a sibling file so `ai_sandbox.rs` stays under the size cap.

use super::*;
use clap::Parser;
use serde_json::json;
use wiremock::matchers::{body_json, method, path, query_param};
use wiremock::{Mock, MockServer, ResponseTemplate};

#[derive(Parser)]
struct Wrap {
    #[command(subcommand)]
    cmd: AiSandboxCommand,
}

/// Parses `ai-sandbox` arguments exactly as the binary would.
fn parse(args: &[&str]) -> std::result::Result<AiSandboxCommand, clap::Error> {
    let mut full = vec!["waddleai"];
    full.extend_from_slice(args);
    Wrap::try_parse_from(full).map(|w| w.cmd)
}

fn client(server: &MockServer) -> ApiClient {
    ApiClient::new(server.uri(), Some("at-test".into())).expect("client")
}

fn ok(body: Value) -> ResponseTemplate {
    ResponseTemplate::new(200).set_body_json(body)
}

async fn reply(server: &MockServer, m: &str, p: &str, body: Value) {
    Mock::given(method(m))
        .and(path(p))
        .respond_with(ok(body))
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
    let cmd = parse(&["policy", "list"]).expect("parses");
    let out = execute(&client(&server), cmd).await.expect("list");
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
        .respond_with(ok(json!({"data": {}})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&[
        "policy",
        "set",
        "--scope",
        "org",
        "--org",
        "3",
        "--file",
        file.as_str(),
        "--expected-revision",
        "2",
    ])
    .expect("parses");
    execute(&client(&server), cmd).await.expect("set");
    let _ = std::fs::remove_file(file);
}

#[tokio::test]
async fn policy_set_team_scope_sends_organization_and_team() {
    let server = MockServer::start().await;
    let file = temp_file("team", r#"{"version":1}"#);
    Mock::given(method("PUT"))
        .and(path("/api/v1/ai-sandbox/policies"))
        .and(body_json(json!({
            "scope_type": "team",
            "document": {"version": 1},
            "organization_id": 3,
            "team_id": 9,
            "expected_revision": 4
        })))
        .respond_with(ok(json!({"data": {}})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&[
        "policy",
        "set",
        "--scope",
        "team",
        "--org",
        "3",
        "--team",
        "9",
        "--file",
        file.as_str(),
        "--expected-revision",
        "4",
    ])
    .expect("parses");
    execute(&client(&server), cmd).await.expect("team set");
    let _ = std::fs::remove_file(file);
}

#[tokio::test]
async fn policy_create_omits_expected_revision() {
    let server = MockServer::start().await;
    let file = temp_file("create", "{}");
    // body_json compares the whole body, so a present key (even null) would fail the match.
    Mock::given(method("PUT"))
        .and(path("/api/v1/ai-sandbox/policies"))
        .and(body_json(json!({"scope_type": "global", "document": {}})))
        .respond_with(ok(json!({"data": {}})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&[
        "policy",
        "set",
        "--scope",
        "global",
        "--file",
        file.as_str(),
    ])
    .expect("parses");
    execute(&client(&server), cmd).await.expect("create");
    let _ = std::fs::remove_file(file);
}

#[tokio::test]
async fn policy_set_names_the_file_it_cannot_read() {
    let server = MockServer::start().await;
    let missing = std::env::temp_dir()
        .join("waddleai-ai-sandbox-no-such-document.json")
        .to_string_lossy()
        .into_owned();
    let cmd = parse(&[
        "policy",
        "set",
        "--scope",
        "global",
        "--file",
        missing.as_str(),
    ])
    .expect("parses");
    let err = execute(&client(&server), cmd)
        .await
        .expect_err("missing file");
    match err {
        CliError::InvalidInput(msg) => assert!(msg.contains(&missing), "{msg}"),
        other => panic!("expected InvalidInput, got {other:?}"),
    }
}

#[test]
fn read_source_reads_standard_input_for_dash() {
    let mut input: &[u8] = br#"{"version":1}"#;
    let doc = read_source("-", &mut input).expect("stdin document");
    assert_eq!(doc, json!({"version": 1}));
}

#[test]
fn read_source_does_not_echo_invalid_json_content() {
    let mut input: &[u8] = b"{not json secret-value";
    let err = read_source("-", &mut input).expect_err("bad JSON");
    let text = err.to_string();
    assert!(!text.contains("secret-value"), "{text}");
}

#[tokio::test]
async fn policy_delete_sends_expected_revision_as_a_query_parameter() {
    let server = MockServer::start().await;
    Mock::given(method("DELETE"))
        .and(path("/api/v1/ai-sandbox/policies/7"))
        .and(query_param("expected_revision", "4"))
        .respond_with(ok(json!({"data": {"id": 7}})))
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
    let cmd = parse(&["policy", "history", "7"]).expect("parses");
    execute(&client(&server), cmd).await.expect("history");
}

#[tokio::test]
async fn policy_effective_sends_org_and_team() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/ai-sandbox/policies/effective"))
        .and(query_param("organization_id", "3"))
        .and(query_param("team_id", "9"))
        .respond_with(ok(json!({"data": {}})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&["policy", "effective", "--org", "3", "--team", "9"]).expect("parses");
    execute(&client(&server), cmd).await.expect("effective");
}

#[tokio::test]
async fn policy_routes_send_page_and_limit() {
    let server = MockServer::start().await;
    for route in [
        "/api/v1/ai-sandbox/policies",
        "/api/v1/ai-sandbox/policies/7/revisions",
    ] {
        Mock::given(method("GET"))
            .and(path(route))
            .and(query_param("page", "2"))
            .and(query_param("limit", "50"))
            .respond_with(ok(json!({"data": []})))
            .expect(1)
            .mount(&server)
            .await;
    }
    let list = parse(&["policy", "list", "--page", "2", "--limit", "50"]).expect("parses");
    execute(&client(&server), list).await.expect("list");
    let history =
        parse(&["policy", "history", "7", "--page", "2", "--limit", "50"]).expect("parses");
    execute(&client(&server), history).await.expect("history");
}

#[tokio::test]
async fn machine_list_sends_page_and_limit() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/ai-sandbox/machines"))
        .and(query_param("page", "2"))
        .and(query_param("limit", "50"))
        .respond_with(ok(json!({"data": []})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&["machine", "list", "--page", "2", "--limit", "50"]).expect("parses");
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
    let cmd = parse(&["machine", "revoke", MACHINE]).expect("parses");
    execute(&client(&server), cmd)
        .await
        .expect("machine revoke");
}

#[tokio::test]
async fn ids_that_are_empty_or_dot_segments_are_refused_before_sending() {
    let server = MockServer::start().await;
    for bad in ["", ".", ".."] {
        let revoke = parse(&["machine", "revoke", bad]).expect("parses");
        assert!(
            matches!(
                execute(&client(&server), revoke).await,
                Err(CliError::InvalidInput(_))
            ),
            "machine revoke {bad:?}"
        );
        let stop_machine = parse(&["sandbox", "stop", bad, "sb-1"]).expect("parses");
        assert!(
            matches!(
                execute(&client(&server), stop_machine).await,
                Err(CliError::InvalidInput(_))
            ),
            "sandbox stop machine {bad:?}"
        );
        let stop_sandbox = parse(&["sandbox", "stop", MACHINE, bad]).expect("parses");
        assert!(
            matches!(
                execute(&client(&server), stop_sandbox).await,
                Err(CliError::InvalidInput(_))
            ),
            "sandbox stop sandbox {bad:?}"
        );
    }
    assert!(server
        .received_requests()
        .await
        .unwrap_or_default()
        .is_empty());
}

#[tokio::test]
async fn token_list_sends_page_and_limit() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/ai-sandbox/enrollment-tokens"))
        .and(query_param("page", "2"))
        .and(query_param("limit", "50"))
        .respond_with(ok(json!({"data": []})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&["token", "list", "--page", "2", "--limit", "50"]).expect("parses");
    execute(&client(&server), cmd).await.expect("token list");
}

#[tokio::test]
async fn token_create_posts_the_body_and_returns_the_token_alone() {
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
async fn sandbox_list_sends_page_and_limit() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/ai-sandbox/sandboxes"))
        .and(query_param("page", "2"))
        .and(query_param("limit", "50"))
        .respond_with(ok(json!({"data": []})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&["sandbox", "list", "--page", "2", "--limit", "50"]).expect("parses");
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
    let cmd = parse(&["sandbox", "stop", MACHINE, "sb-1"]).expect("parses");
    execute(&client(&server), cmd).await.expect("sandbox stop");
}

#[tokio::test]
async fn audit_sends_the_filters_and_page_and_limit() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .and(path("/api/v1/ai-sandbox/audit"))
        .and(query_param("machine_id", MACHINE))
        .and(query_param("allowed", "false"))
        .and(query_param("since", "2026-12-01T00:00:00Z"))
        .and(query_param("until", "2026-12-26T00:00:00Z"))
        .and(query_param("page", "2"))
        .and(query_param("limit", "50"))
        .respond_with(ok(json!({"data": []})))
        .expect(1)
        .mount(&server)
        .await;
    let cmd = parse(&[
        "audit",
        "--machine",
        MACHINE,
        "--allowed",
        "false",
        "--since",
        "2026-12-01T00:00:00Z",
        "--until",
        "2026-12-26T00:00:00Z",
        "--page",
        "2",
        "--limit",
        "50",
    ])
    .expect("parses");
    execute(&client(&server), cmd).await.expect("audit");
}

#[tokio::test]
async fn list_routes_send_no_page_or_limit_by_default() {
    let server = MockServer::start().await;
    Mock::given(method("GET"))
        .respond_with(ok(json!({"data": []})))
        .mount(&server)
        .await;
    for args in [
        vec!["policy", "list"],
        vec!["policy", "history", "7"],
        vec!["machine", "list"],
        vec!["token", "list"],
        vec!["sandbox", "list"],
        vec!["audit"],
    ] {
        let cmd = parse(&args).expect("parses");
        execute(&client(&server), cmd).await.expect("list");
    }
    let requests = server.received_requests().await.expect("recording is on");
    assert_eq!(requests.len(), 6);
    for req in requests {
        let keys: Vec<String> = req.url.query_pairs().map(|(k, _)| k.into_owned()).collect();
        assert!(
            !keys.iter().any(|k| k == "page" || k == "limit"),
            "{} sent {keys:?}",
            req.url
        );
    }
}

#[test]
fn limit_must_be_between_1_and_1000() {
    assert!(parse(&["machine", "list", "--limit", "0"]).is_err());
    assert!(parse(&["machine", "list", "--limit", "1001"]).is_err());
    assert!(parse(&["machine", "list", "--limit", "1"]).is_ok());
    assert!(parse(&["machine", "list", "--limit", "1000"]).is_ok());
}

#[test]
fn page_must_be_at_least_1() {
    assert!(parse(&["token", "list", "--page", "0"]).is_err());
    assert!(parse(&["token", "list", "--page", "1"]).is_ok());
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
    let cmd = parse(&[
        "policy",
        "set",
        "--scope",
        "global",
        "--file",
        file.as_str(),
    ])
    .expect("parses");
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
