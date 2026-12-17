//! Developer (DEV) top-level codebase graph with incremental SHA-256 manifest hashing
//! over broker-mediated `aa_graph_nodes` and `aa_graph_edges`.

use crate::enums::{GraphEdgeKind, GraphNodeKind};
use crate::pii::sanitize_text;
use crate::storage::{QueryFilter, ServiceHost};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::BTreeSet;
use uuid::Uuid;

/// Persisted codebase graph node stored in `aa_graph_nodes`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GraphNodeRecord {
    pub public_id: Uuid,
    pub tenant_public_id: Uuid,
    pub repository: String,
    pub node_kind: i16,
    pub name: String,
    pub manifest_sha256: Option<String>,
    pub summary: String,
    pub updated_at_ms: i64,
}

/// Persisted directed codebase graph edge stored in `aa_graph_edges`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct GraphEdgeRecord {
    pub public_id: Uuid,
    pub tenant_public_id: Uuid,
    pub repository: String,
    pub from_public_id: Uuid,
    pub to_public_id: Uuid,
    pub edge_kind: i16,
    pub updated_at_ms: i64,
}

/// Manifest snapshot supplied to `aa:graph_scan`.
#[derive(Debug, Clone, Deserialize)]
pub struct ManifestInput {
    pub path: String,
    pub content: String,
}

/// Input arguments for `aa:graph_scan`.
#[derive(Debug, Clone, Deserialize)]
pub struct GraphScanArgs {
    pub repository: String,
    pub manifests: Vec<ManifestInput>,
    #[serde(default)]
    pub force: bool,
}

/// Input arguments for `aa:graph_query`.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct GraphQueryArgs {
    #[serde(default)]
    pub repository: Option<String>,
    #[serde(default)]
    pub node_kind: Option<i16>,
    #[serde(default)]
    pub query: Option<String>,
    #[serde(default = "default_graph_limit")]
    pub limit: u32,
}

const fn default_graph_limit() -> u32 {
    100
}

/// Returns `true` when `path` is a recognized dependency/workspace manifest.
pub fn is_manifest_path(path: &str) -> bool {
    let lower = path.trim().to_ascii_lowercase();
    lower.ends_with("cargo.toml")
        || lower.ends_with("package.json")
        || lower.ends_with("pyproject.toml")
        || lower.ends_with("go.mod")
        || lower.ends_with("pubspec.yaml")
}

/// Computes lowercase SHA-256 hex digest of a manifest payload.
pub fn manifest_sha256(content: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(content.as_bytes());
    hex::encode(hasher.finalize())
}

fn deterministic_node_id(tenant: Uuid, repo: &str, kind: GraphNodeKind, name: &str) -> Uuid {
    let seed = format!("{tenant}:node:{repo}:{}:{name}", kind.as_i16());
    Uuid::new_v5(&Uuid::NAMESPACE_OID, seed.as_bytes())
}

fn deterministic_edge_id(
    tenant: Uuid,
    repo: &str,
    from: Uuid,
    to: Uuid,
    kind: GraphEdgeKind,
) -> Uuid {
    let seed = format!("{tenant}:edge:{repo}:{from}:{to}:{}", kind.as_i16());
    Uuid::new_v5(&Uuid::NAMESPACE_OID, seed.as_bytes())
}

/// Incrementally hashes manifests with SHA-256, skips unchanged files via KV digest cache,
/// and upserts top-level repository/package/library nodes and edges.
pub fn graph_scan(host: &dyn ServiceHost, args: GraphScanArgs) -> Result<Value, String> {
    let repo = sanitize_text(args.repository.trim());
    if repo.is_empty() {
        return Err("repository name must not be empty".to_string());
    }

    let caller = host.caller();
    let now_ms = host.now_unix_ms();

    let mut manifests_checked: usize = 0;
    let mut manifests_changed: usize = 0;
    let mut nodes_upserted: usize = 0;
    let mut edges_upserted: usize = 0;
    let mut ecosystems: BTreeSet<String> = BTreeSet::new();

    let repo_node_id = deterministic_node_id(
        caller.tenant_public_id,
        &repo,
        GraphNodeKind::Repository,
        &repo,
    );
    let mut repo_node_written = false;

    for manifest in &args.manifests {
        let path = manifest.path.trim();
        if !is_manifest_path(path) {
            continue;
        }
        manifests_checked += 1;

        let digest = manifest_sha256(&manifest.content);
        let cache_key = format!("dev:manifest_sha:{repo}:{path}");
        let cached = host.kv_get(&cache_key)?;

        if !args.force && cached.as_deref() == Some(digest.as_str()) {
            continue;
        }
        manifests_changed += 1;

        if !repo_node_written {
            let repo_node = GraphNodeRecord {
                public_id: repo_node_id,
                tenant_public_id: caller.tenant_public_id,
                repository: repo.clone(),
                node_kind: GraphNodeKind::Repository.as_i16(),
                name: repo.clone(),
                manifest_sha256: None,
                summary: format!("Repository {repo}"),
                updated_at_ms: now_ms,
            };
            host.upsert_row(
                "aa_graph_nodes",
                &serde_json::to_value(&repo_node).map_err(|e| e.to_string())?,
            )?;
            nodes_upserted += 1;
            repo_node_written = true;
        }

        let (eco, unit_kind, deps) = parse_manifest_dependencies(path, &manifest.content);
        ecosystems.insert(eco.to_string());

        let unit_id = deterministic_node_id(caller.tenant_public_id, &repo, unit_kind, path);
        let unit_node = GraphNodeRecord {
            public_id: unit_id,
            tenant_public_id: caller.tenant_public_id,
            repository: repo.clone(),
            node_kind: unit_kind.as_i16(),
            name: path.to_string(),
            manifest_sha256: Some(digest.clone()),
            summary: format!("{eco} manifest {path}"),
            updated_at_ms: now_ms,
        };
        host.upsert_row(
            "aa_graph_nodes",
            &serde_json::to_value(&unit_node).map_err(|e| e.to_string())?,
        )?;
        nodes_upserted += 1;

        let contains_edge = GraphEdgeRecord {
            public_id: deterministic_edge_id(
                caller.tenant_public_id,
                &repo,
                repo_node_id,
                unit_id,
                GraphEdgeKind::Contains,
            ),
            tenant_public_id: caller.tenant_public_id,
            repository: repo.clone(),
            from_public_id: repo_node_id,
            to_public_id: unit_id,
            edge_kind: GraphEdgeKind::Contains.as_i16(),
            updated_at_ms: now_ms,
        };
        host.upsert_row(
            "aa_graph_edges",
            &serde_json::to_value(&contains_edge).map_err(|e| e.to_string())?,
        )?;
        edges_upserted += 1;

        for dep in deps.into_iter().take(40) {
            let lib_id =
                deterministic_node_id(caller.tenant_public_id, &repo, GraphNodeKind::Library, &dep);
            let lib_node = GraphNodeRecord {
                public_id: lib_id,
                tenant_public_id: caller.tenant_public_id,
                repository: repo.clone(),
                node_kind: GraphNodeKind::Library.as_i16(),
                name: dep.clone(),
                manifest_sha256: None,
                summary: format!("{eco} library {dep}"),
                updated_at_ms: now_ms,
            };
            host.upsert_row(
                "aa_graph_nodes",
                &serde_json::to_value(&lib_node).map_err(|e| e.to_string())?,
            )?;
            nodes_upserted += 1;

            let uses_edge = GraphEdgeRecord {
                public_id: deterministic_edge_id(
                    caller.tenant_public_id,
                    &repo,
                    unit_id,
                    lib_id,
                    GraphEdgeKind::UsesLibrary,
                ),
                tenant_public_id: caller.tenant_public_id,
                repository: repo.clone(),
                from_public_id: unit_id,
                to_public_id: lib_id,
                edge_kind: GraphEdgeKind::UsesLibrary.as_i16(),
                updated_at_ms: now_ms,
            };
            host.upsert_row(
                "aa_graph_edges",
                &serde_json::to_value(&uses_edge).map_err(|e| e.to_string())?,
            )?;
            edges_upserted += 1;
        }

        host.kv_set(&cache_key, &digest, None)?;
    }

    let skipped_unchanged = manifests_checked > 0 && manifests_changed == 0;
    Ok(json!({
        "repository": repo,
        "ecosystems": ecosystems.into_iter().collect::<Vec<_>>(),
        "manifests_checked": manifests_checked,
        "manifests_changed": manifests_changed,
        "nodes_upserted": nodes_upserted,
        "edges_upserted": edges_upserted,
        "skipped_unchanged": skipped_unchanged,
    }))
}

/// Queries `aa_graph_nodes` and `aa_graph_edges` with optional repository/kind/text filters.
pub fn graph_query(host: &dyn ServiceHost, args: GraphQueryArgs) -> Result<Value, String> {
    let limit = args.limit.clamp(1, 200);
    let mut node_filters = Vec::new();
    let mut edge_filters = Vec::new();

    if let Some(ref repo) = args.repository {
        let encoded = serde_json::to_string(repo.trim()).map_err(|e| e.to_string())?;
        node_filters.push(QueryFilter {
            field: "repository".to_string(),
            op: "eq".to_string(),
            value_json: encoded.clone(),
        });
        edge_filters.push(QueryFilter {
            field: "repository".to_string(),
            op: "eq".to_string(),
            value_json: encoded,
        });
    }
    if let Some(kind_raw) = args.node_kind {
        let valid = GraphNodeKind::try_from(kind_raw)?;
        node_filters.push(QueryFilter {
            field: "node_kind".to_string(),
            op: "eq".to_string(),
            value_json: valid.as_i16().to_string(),
        });
    }

    let raw_nodes = host.query_rows("aa_graph_nodes", &node_filters, limit)?;
    let query_lower = args.query.as_deref().map(|q| q.trim().to_ascii_lowercase());
    let nodes: Vec<GraphNodeRecord> = raw_nodes
        .into_iter()
        .filter_map(|v| serde_json::from_value::<GraphNodeRecord>(v).ok())
        .filter(|n| match &query_lower {
            Some(q) if !q.is_empty() => {
                n.name.to_ascii_lowercase().contains(q)
                    || n.summary.to_ascii_lowercase().contains(q)
            }
            _ => true,
        })
        .collect();

    let raw_edges = host.query_rows("aa_graph_edges", &edge_filters, limit)?;
    let edges: Vec<GraphEdgeRecord> = raw_edges
        .into_iter()
        .filter_map(|v| serde_json::from_value::<GraphEdgeRecord>(v).ok())
        .collect();

    Ok(json!({
        "nodes": nodes,
        "edges": edges,
        "node_count": nodes.len(),
        "edge_count": edges.len(),
    }))
}

fn parse_manifest_dependencies(
    path: &str,
    content: &str,
) -> (&'static str, GraphNodeKind, Vec<String>) {
    let lower = path.to_ascii_lowercase();
    if lower.ends_with("cargo.toml") {
        let mut in_deps = false;
        let mut deps = BTreeSet::new();
        for line in content.lines() {
            let trimmed = line.trim();
            if trimmed.starts_with('[') {
                in_deps = trimmed.contains("dependencies");
                continue;
            }
            if in_deps && !trimmed.is_empty() && !trimmed.starts_with('#') {
                if let Some((name, _)) = trimmed.split_once('=') {
                    let clean = name.trim().trim_matches('"');
                    if !clean.is_empty() {
                        deps.insert(clean.to_string());
                    }
                }
            }
        }
        return ("rust", GraphNodeKind::Crate, deps.into_iter().collect());
    }
    if lower.ends_with("package.json") {
        let mut deps = BTreeSet::new();
        if let Ok(parsed) = serde_json::from_str::<Value>(content) {
            for section in ["dependencies", "devDependencies"] {
                if let Some(obj) = parsed.get(section).and_then(Value::as_object) {
                    for key in obj.keys() {
                        deps.insert(key.clone());
                    }
                }
            }
        }
        return ("node", GraphNodeKind::Package, deps.into_iter().collect());
    }
    if lower.ends_with("pyproject.toml") {
        return ("python", GraphNodeKind::Package, Vec::new());
    }
    if lower.ends_with("go.mod") {
        return ("go", GraphNodeKind::Module, Vec::new());
    }
    ("dart", GraphNodeKind::Package, Vec::new())
}
