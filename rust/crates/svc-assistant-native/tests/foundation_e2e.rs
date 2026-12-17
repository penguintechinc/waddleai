//! End-to-end integration tests for the Penguin Foundation v0.8 3-container
//! `svc-assistant` dataplane (`native` <-> `broker` <-> `wasm-host`) over UDS-A/B/C,
//! Tonic gRPC, `grpc.health.v1`, JWT/SPIFFE auth, tenant isolation, and `wasmtime`.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use aa_protocol::pb::waddleai::assistant::v1::assistant_service_client::AssistantServiceClient;
use aa_protocol::pb::waddleai::assistant::v1::assistant_service_server::AssistantServiceServer;
use aa_protocol::pb::waddleai::assistant::v1::{HandleHookRequest, RequestContext};
use aa_protocol::uds::current_effective_uid;
use aa_protocol::{
    BundleClass, BundleId, FlagEvaluator, OnExtensionFailure, TenantId, FLAG_SERVICE_AA,
};
use jsonwebtoken::{encode, EncodingKey, Header};
use svc_assistant_broker::grants::{EmptyGrantSource, GrantRecord};
use svc_assistant_broker::{
    BrokerConfig, BrokerServer, BundleVerifier, GrantCache, InMemoryAssistantStore,
};
use svc_assistant_native::{
    AssistantGrpcService, AuthConfig, AuthInterceptor, JwtClaims, NativeMetrics,
    NativeServiceConfig, UdsBConfig, UdsBServer,
};
use svc_assistant_wasm_host::{WasmHostEngine, WasmHostServer};
use tokio::net::TcpListener;
use tokio_stream::wrappers::TcpListenerStream;
use tonic::metadata::MetadataValue;
use tonic::service::interceptor::InterceptedService;
use tonic::transport::Server;
use tonic::{Code, Request};
use tonic_health::pb::health_client::HealthClient;
use tonic_health::pb::HealthCheckRequest;

const TEST_SECRET: &[u8] = b"test-signing-secret-for-svc-assistant-e2e";
const TEST_ISSUER: &str = "https://auth.penguintech.io";
const TEST_AUDIENCE: &str = "svc-assistant";

fn mint_jwt(tenant_id: TenantId, scope: &str) -> String {
    let now = chrono::Utc::now().timestamp() as usize;
    let claims = JwtClaims {
        sub: "spiffe://penguintech.io/alpha/hub-api".to_string(),
        iss: TEST_ISSUER.to_string(),
        aud: TEST_AUDIENCE.to_string(),
        iat: now,
        exp: now + 3600,
        scope: scope.to_string(),
        tenant: tenant_id.to_string(),
        teams: vec![],
        roles: vec!["viewer".to_string()],
    };
    encode(
        &Header::default(),
        &claims,
        &EncodingKey::from_secret(TEST_SECRET),
    )
    .unwrap()
}

fn attach_auth<T>(mut req: Request<T>, jwt: &str, spiffe_id: Option<&str>) -> Request<T> {
    let bearer = MetadataValue::try_from(format!("Bearer {jwt}")).unwrap();
    req.metadata_mut().insert("authorization", bearer);
    if let Some(svid) = spiffe_id {
        req.metadata_mut()
            .insert("x-spiffe-id", MetadataValue::try_from(svid).unwrap());
    }
    req
}

#[tokio::test]
async fn full_three_container_uds_a_b_c_grpc_auth_and_tenant_isolation() {
    let dir = tempfile::tempdir().unwrap();
    let uds_a_s = dir.path().join("uds-a/class-s.sock");
    let uds_a_a = dir.path().join("uds-a/class-a.sock");
    let uds_b = dir.path().join("uds-b/native.sock");
    let uds_c = dir.path().join("uds-c/broker.sock");
    let uid = current_effective_uid();
    let call_secret = "uds-b-test-secret".to_string();

    // 1. Container 3 (wasm-host): real WAT module calling `native::product_info` over UDS-A -> broker -> UDS-B -> native!
    let wasm_engine = Arc::new(WasmHostEngine::new().unwrap());
    let wat = br#"(module
        (import "penguin_host" "host_call" (func $host_call (param i32 i32 i32 i32 i32 i32) (result i32)))
        (memory (export "memory") 1)
        (data (i32.const 0) "native")
        (data (i32.const 16) "product_info")
        (data (i32.const 32) "{}")
        (func (export "run") (result i32)
            (call $host_call
                (i32.const 0) (i32.const 6)
                (i32.const 16) (i32.const 12)
                (i32.const 32) (i32.const 2)
            )
        )
    )"#;
    let module_digest = wasm_engine.load_module(wat, None).unwrap();

    let uds_a_s_clone = uds_a_s.clone();
    let eng_clone = Arc::clone(&wasm_engine);
    let wasm_task = tokio::spawn(async move {
        let _ = WasmHostServer::serve_class_socket(
            uds_a_s_clone,
            BundleClass::Service,
            vec![uid],
            eng_clone,
        )
        .await;
    });

    // 2. Container 1 UDS-B server (native product capability callback).
    let uds_b_srv = Arc::new(UdsBServer::new(UdsBConfig {
        uds_b_socket: uds_b.clone(),
        allowed_broker_uids: vec![uid],
        native_call_context_secret: call_secret.clone(),
    }));
    let uds_b_task = tokio::spawn(async move {
        let _ = uds_b_srv.run().await;
    });

    // 3. Container 2 (broker): grant cache + PostHog flags + tenant-scoped store.
    let tenant_a = TenantId::new_v4();
    let tenant_b = TenantId::new_v4();
    let bundle_id = BundleId::new_v4();

    let grants = Arc::new(GrantCache::new(Arc::new(EmptyGrantSource)));
    grants.seed_grants(vec![GrantRecord {
        tenant_id: tenant_a,
        bundle_id,
        bundle_class: BundleClass::Service,
        module_digest_sha256: module_digest,
        scopes: vec!["assistant:read".to_string(), "assistant:write".to_string()],
        expires_at_unix_ms: chrono::Utc::now().timestamp_millis() + 60_000,
        revoked: false,
    }]);

    let flags = Arc::new(FlagEvaluator::new());
    flags.set_for_tenant(tenant_a, FLAG_SERVICE_AA, true);

    let verifier = Arc::new(BundleVerifier::new(HashMap::new(), Arc::clone(&flags)));
    let store = Arc::new(InMemoryAssistantStore::new());

    let broker = Arc::new(BrokerServer::new(
        BrokerConfig {
            uds_c_socket: uds_c.clone(),
            uds_a_class_s_socket: uds_a_s.clone(),
            uds_a_class_a_socket: uds_a_a,
            uds_b_native_socket: Some(uds_b.clone()),
            allowed_native_uids: vec![uid],
            allowed_wasm_class_s_uids: vec![uid],
            allowed_wasm_class_a_uids: vec![uid],
            native_call_context_secret: call_secret,
        },
        grants,
        verifier,
        store,
    ));
    let broker_task = tokio::spawn(async move {
        let _ = broker.run().await;
    });

    // 4. Container 1 (native) Tonic gRPC server + grpc.health.v1 on ephemeral TCP port.
    let metrics = Arc::new(NativeMetrics::new().unwrap());
    let (health_reporter, health_service) = tonic_health::server::health_reporter();
    health_reporter
        .set_serving::<AssistantServiceServer<AssistantGrpcService>>()
        .await;

    let svc = AssistantGrpcService::new(
        NativeServiceConfig {
            broker_uds_c_socket: uds_c.clone(),
            allowed_broker_uids: vec![uid],
            service_bundle_id: bundle_id,
            on_extension_failure: OnExtensionFailure::Closed,
        },
        Arc::clone(&metrics),
    );
    let interceptor = AuthInterceptor::new(AuthConfig::from_hs256_secret(
        TEST_SECRET,
        TEST_ISSUER,
        TEST_AUDIENCE,
        true, // enforce SPIFFE SVID header + JWT
    ));
    let intercepted = InterceptedService::new(AssistantServiceServer::new(svc), interceptor);

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let grpc_task = tokio::spawn(async move {
        let _ = Server::builder()
            .timeout(Duration::from_secs(10))
            .add_service(health_service)
            .add_service(intercepted)
            .serve_with_incoming(TcpListenerStream::new(listener))
            .await;
    });

    for _ in 0..30 {
        if uds_a_s.exists() && uds_b.exists() && uds_c.exists() {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }

    let endpoint = format!("http://{addr}");

    // Test 1: grpc.health.v1 reports SERVING independently.
    let health_channel = tonic::transport::Endpoint::from_shared(endpoint.clone())
        .unwrap()
        .connect()
        .await
        .unwrap();
    let mut health_client = HealthClient::new(health_channel);
    let health_resp = health_client
        .check(HealthCheckRequest {
            service: "waddleai.assistant.v1.AssistantService".to_string(),
        })
        .await
        .unwrap();
    assert_eq!(health_resp.into_inner().status, 1);

    let mut client = AssistantServiceClient::connect(endpoint).await.unwrap();

    // Test 2: Positive path — authorized grant executes end-to-end across
    // gRPC -> native -> UDS-C -> broker -> UDS-A -> wasm-host -> UDS-B -> native!
    let jwt_a = mint_jwt(tenant_a, "assistant:read");
    let req_ok = attach_auth(
        Request::new(HandleHookRequest {
            api_version: "v1".to_string(),
            context: Some(RequestContext {
                tenant_id: tenant_a.to_string(),
                ..Default::default()
            }),
            hook_event: "pre_tool_use".to_string(),
            ..Default::default()
        }),
        &jwt_a,
        Some("spiffe://penguintech.io/alpha/hub-api"),
    );
    let resp_ok = client.handle_hook(req_ok).await.unwrap().into_inner();
    assert!(resp_ok.allow);
    assert!(resp_ok.injected_context.contains("svc-assistant-native"));
    assert!(resp_ok.injected_context.contains(&tenant_a.to_string()));

    // Test 3: Tenant mismatch returns PermissionDenied (403).
    let req_mismatch = attach_auth(
        Request::new(HandleHookRequest {
            api_version: "v1".to_string(),
            context: Some(RequestContext {
                tenant_id: tenant_b.to_string(),
                ..Default::default()
            }),
            hook_event: "pre_tool_use".to_string(),
            ..Default::default()
        }),
        &jwt_a,
        Some("spiffe://penguintech.io/alpha/hub-api"),
    );
    let err_mismatch = client.handle_hook(req_mismatch).await.unwrap_err();
    assert_eq!(err_mismatch.code(), Code::PermissionDenied);

    // Test 4: Missing OIDC scope fails closed with PermissionDenied.
    let jwt_no_scope = mint_jwt(tenant_a, "other:read");
    let req_no_scope = attach_auth(
        Request::new(HandleHookRequest {
            api_version: "v1".to_string(),
            context: Some(RequestContext {
                tenant_id: tenant_a.to_string(),
                ..Default::default()
            }),
            hook_event: "pre_tool_use".to_string(),
            ..Default::default()
        }),
        &jwt_no_scope,
        Some("spiffe://penguintech.io/alpha/hub-api"),
    );
    let err_scope = client.handle_hook(req_no_scope).await.unwrap_err();
    assert_eq!(err_scope.code(), Code::PermissionDenied);

    // Test 5: Unsupported api_version rejected with InvalidArgument.
    let req_bad_ver = attach_auth(
        Request::new(HandleHookRequest {
            api_version: "v99".to_string(),
            context: Some(RequestContext {
                tenant_id: tenant_a.to_string(),
                ..Default::default()
            }),
            hook_event: "pre_tool_use".to_string(),
            ..Default::default()
        }),
        &jwt_a,
        Some("spiffe://penguintech.io/alpha/hub-api"),
    );
    let err_ver = client.handle_hook(req_bad_ver).await.unwrap_err();
    assert_eq!(err_ver.code(), Code::InvalidArgument);

    // Test 6: Prometheus metrics recorded counters and histograms.
    let rendered = metrics.render_text();
    assert!(rendered.contains("svc_assistant_rpc_requests_total"));
    assert!(rendered.contains("svc_assistant_rpc_duration_seconds"));
    assert!(rendered.contains("svc_assistant_broker_invoke_duration_seconds"));

    grpc_task.abort();
    broker_task.abort();
    uds_b_task.abort();
    wasm_task.abort();
}

#[tokio::test]
async fn fail_open_policy_keeps_native_serving_when_broker_unavailable() {
    let dir = tempfile::tempdir().unwrap();
    let missing_uds_c = dir.path().join("does-not-exist/broker.sock");
    let metrics = Arc::new(NativeMetrics::new().unwrap());
    let tenant = TenantId::new_v4();

    let svc = AssistantGrpcService::new(
        NativeServiceConfig {
            broker_uds_c_socket: missing_uds_c,
            allowed_broker_uids: vec![current_effective_uid()],
            service_bundle_id: BundleId::new_v4(),
            on_extension_failure: OnExtensionFailure::Open,
        },
        metrics,
    );
    let interceptor = AuthInterceptor::new(AuthConfig::from_hs256_secret(
        TEST_SECRET,
        TEST_ISSUER,
        TEST_AUDIENCE,
        false,
    ));
    let intercepted = InterceptedService::new(AssistantServiceServer::new(svc), interceptor);

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let grpc_task = tokio::spawn(async move {
        let _ = Server::builder()
            .add_service(intercepted)
            .serve_with_incoming(TcpListenerStream::new(listener))
            .await;
    });

    let mut client = AssistantServiceClient::connect(format!("http://{addr}"))
        .await
        .unwrap();
    let jwt = mint_jwt(tenant, "assistant:read");
    let req = attach_auth(
        Request::new(HandleHookRequest {
            api_version: "v1".to_string(),
            context: Some(RequestContext {
                tenant_id: tenant.to_string(),
                ..Default::default()
            }),
            hook_event: "pre_tool_use".to_string(),
            ..Default::default()
        }),
        &jwt,
        None,
    );

    let resp = client.handle_hook(req).await.unwrap().into_inner();
    assert!(resp.allow);
    assert!(!resp.warnings.is_empty());

    grpc_task.abort();
}
