//! Executive Assistant (EA) memory engine:
//! exact cosine similarity, `>= 0.90` contradiction superseding, and RRF (`k = 60`)
//! hybrid semantic + full-text recall over broker-mediated `aa_memories`.

use crate::enums::{DomainCode, RecordStatus, ScopeCode};
use crate::pii::sanitize_text;
use crate::storage::{next_public_id, QueryFilter, ServiceHost};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use uuid::Uuid;

/// Reciprocal Rank Fusion smoothing constant matching AA server (`k = 60`).
pub const RRF_K: f64 = 60.0;

/// Cosine similarity threshold at or above which a differing memory on the same
/// `(scope_code, key)` supersedes the older active memory as `Deprecated`.
pub const CONTRADICTION_COSINE_THRESHOLD: f64 = 0.90;

/// Persisted memory record stored in `aa_memories` (strictly PII-free).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MemoryRecord {
    pub public_id: Uuid,
    pub tenant_public_id: Uuid,
    pub team_public_id: Option<Uuid>,
    pub scope_code: i16,
    pub domain_code: i16,
    pub status_code: i16,
    pub key: String,
    pub title: String,
    pub content: String,
    pub content_hash: String,
    pub embedding: Vec<f32>,
    pub recall_count: i32,
    pub session_count: i32,
    pub superseded_by_public_id: Option<Uuid>,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}

/// Input arguments for `aa:memory_save`.
#[derive(Debug, Clone, Deserialize)]
pub struct MemorySaveArgs {
    pub key: String,
    pub title: String,
    pub content: String,
    #[serde(default)]
    pub scope_code: Option<i16>,
    #[serde(default)]
    pub domain_code: Option<i16>,
    #[serde(default)]
    pub embedding: Option<Vec<f32>>,
}

/// Output DTO for `aa:memory_save` (`returns_pii: false`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct MemorySaveResult {
    pub public_id: Uuid,
    pub status_code: i16,
    pub deduplicated: bool,
    pub superseded_public_ids: Vec<Uuid>,
    pub content_hash: String,
}

/// Input arguments for `aa:memory_recall`.
#[derive(Debug, Clone, Deserialize)]
pub struct MemoryRecallArgs {
    pub query: String,
    #[serde(default)]
    pub query_embedding: Option<Vec<f32>>,
    #[serde(default)]
    pub scope_code: Option<i16>,
    #[serde(default)]
    pub domain_code: Option<i16>,
    #[serde(default = "default_recall_limit")]
    pub limit: u32,
}

const fn default_recall_limit() -> u32 {
    10
}

/// Ranked memory recall item (`returns_pii: false`).
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RecalledMemoryDto {
    pub public_id: Uuid,
    pub scope_code: i16,
    pub domain_code: i16,
    pub key: String,
    pub title: String,
    pub content: String,
    pub recall_count: i32,
    pub session_count: i32,
    pub cosine_score: f64,
    pub fts_score: f64,
    pub rrf_score: f64,
}

/// Input arguments for `aa:memory_forget`.
#[derive(Debug, Clone, Deserialize)]
pub struct MemoryForgetArgs {
    pub public_id: Uuid,
}

/// Computes exact cosine similarity (`[-1.0, 1.0]`) between two equal-length vectors.
/// Returns `0.0` for mismatched lengths or zero-norm vectors.
pub fn cosine_similarity(a: &[f32], b: &[f32]) -> f64 {
    if a.len() != b.len() || a.is_empty() {
        return 0.0;
    }
    let mut dot = 0.0_f64;
    let mut norm_a = 0.0_f64;
    let mut norm_b = 0.0_f64;
    for (&x, &y) in a.iter().zip(b.iter()) {
        let xf = f64::from(x);
        let yf = f64::from(y);
        dot += xf * yf;
        norm_a += xf * xf;
        norm_b += yf * yf;
    }
    let denom = norm_a.sqrt() * norm_b.sqrt();
    if denom <= f64::EPSILON {
        0.0
    } else {
        (dot / denom).clamp(-1.0, 1.0)
    }
}

/// Tokenizes text into normalized lowercase FTS terms (`len >= 2`, excluding boolean noise).
pub fn tokenize_fts(text: &str) -> Vec<String> {
    text.split(|c: char| !c.is_alphanumeric() && c != '_' && c != '-')
        .map(|s| s.trim().to_ascii_lowercase())
        .filter(|tok| tok.len() >= 2)
        .filter(|tok| !matches!(tok.as_str(), "and" | "or" | "not" | "near" | "the"))
        .collect()
}

/// Computes a normalized lexical FTS overlap score in `[0.0, 1.0]`.
pub fn fts_overlap_score(query_tokens: &[String], doc_text: &str) -> f64 {
    if query_tokens.is_empty() {
        return 0.0;
    }
    let doc_set: HashSet<String> = tokenize_fts(doc_text).into_iter().collect();
    if doc_set.is_empty() {
        return 0.0;
    }
    let unique_query: HashSet<&String> = query_tokens.iter().collect();
    let hits = unique_query
        .iter()
        .filter(|tok| doc_set.contains(tok.as_str()))
        .count();
    hits as f64 / unique_query.len() as f64
}

/// Computes SHA-256 hex digest of normalized memory content.
pub fn content_sha256(content: &str) -> String {
    let mut hasher = Sha256::new();
    hasher.update(content.trim().as_bytes());
    hex::encode(hasher.finalize())
}

/// Saves a memory into `aa_memories` with PII scrubbing, exact-hash dedup,
/// and cosine `>= 0.90` contradiction superseding on the same `(scope_code, key)`.
pub fn memory_save(host: &dyn ServiceHost, args: MemorySaveArgs) -> Result<Value, String> {
    let key = args.key.trim();
    if key.is_empty() {
        return Err("memory key must not be empty".to_string());
    }
    let title = sanitize_text(args.title.trim());
    let content = sanitize_text(args.content.trim());
    if content.is_empty() {
        return Err("memory content must not be empty".to_string());
    }

    let scope = ScopeCode::try_from(args.scope_code.unwrap_or(ScopeCode::Workspace.as_i16()))?;
    let domain = DomainCode::try_from(args.domain_code.unwrap_or(DomainCode::Ea.as_i16()))?;
    let caller = host.caller();
    let now_ms = host.now_unix_ms();
    let hash = content_sha256(&content);

    let embedding = match args.embedding {
        Some(v) if !v.is_empty() => v,
        _ => host.embed(&format!("{title} {content}"))?,
    };

    let existing_rows = host.query_rows(
        "aa_memories",
        &[
            QueryFilter {
                field: "scope_code".to_string(),
                op: "eq".to_string(),
                value_json: scope.as_i16().to_string(),
            },
            QueryFilter {
                field: "key".to_string(),
                op: "eq".to_string(),
                value_json: serde_json::to_string(key).map_err(|e| e.to_string())?,
            },
            QueryFilter {
                field: "status_code".to_string(),
                op: "eq".to_string(),
                value_json: RecordStatus::Active.as_i16().to_string(),
            },
        ],
        200,
    )?;

    let mut active_matches: Vec<MemoryRecord> = existing_rows
        .into_iter()
        .filter_map(|v| serde_json::from_value::<MemoryRecord>(v).ok())
        .collect();

    // Exact content deduplication: increment session_count and return existing UUID.
    if let Some(existing) = active_matches.iter_mut().find(|m| m.content_hash == hash) {
        existing.session_count = existing.session_count.saturating_add(1);
        existing.updated_at_ms = now_ms;
        let row_val = serde_json::to_value(&*existing).map_err(|e| e.to_string())?;
        host.upsert_row("aa_memories", &row_val)?;
        let out = MemorySaveResult {
            public_id: existing.public_id,
            status_code: existing.status_code,
            deduplicated: true,
            superseded_public_ids: Vec::new(),
            content_hash: hash,
        };
        return serde_json::to_value(out).map_err(|e| e.to_string());
    }

    let new_id = next_public_id(caller.tenant_public_id, "memory", now_ms);
    let mut superseded_ids = Vec::new();

    // Contradiction superseding: cosine >= 0.90 on same (scope_code, key) with differing content.
    for old in &mut active_matches {
        let sim = cosine_similarity(&embedding, &old.embedding);
        if sim >= CONTRADICTION_COSINE_THRESHOLD {
            old.status_code = RecordStatus::Deprecated.as_i16();
            old.superseded_by_public_id = Some(new_id);
            old.updated_at_ms = now_ms;
            let old_val = serde_json::to_value(&*old).map_err(|e| e.to_string())?;
            host.upsert_row("aa_memories", &old_val)?;
            superseded_ids.push(old.public_id);
        }
    }

    let record = MemoryRecord {
        public_id: new_id,
        tenant_public_id: caller.tenant_public_id,
        team_public_id: caller.team_public_id,
        scope_code: scope.as_i16(),
        domain_code: domain.as_i16(),
        status_code: RecordStatus::Active.as_i16(),
        key: key.to_string(),
        title,
        content,
        content_hash: hash.clone(),
        embedding,
        recall_count: 0,
        session_count: 1,
        superseded_by_public_id: None,
        created_at_ms: now_ms,
        updated_at_ms: now_ms,
    };

    let row_val = serde_json::to_value(&record).map_err(|e| e.to_string())?;
    host.upsert_row("aa_memories", &row_val)?;

    let out = MemorySaveResult {
        public_id: new_id,
        status_code: RecordStatus::Active.as_i16(),
        deduplicated: false,
        superseded_public_ids: superseded_ids,
        content_hash: hash,
    };
    serde_json::to_value(out).map_err(|e| e.to_string())
}

/// Hybrid exact-cosine + FTS RRF (`k = 60`) recall over active `aa_memories`.
pub fn memory_recall(host: &dyn ServiceHost, args: MemoryRecallArgs) -> Result<Value, String> {
    let query = args.query.trim();
    if query.is_empty() {
        return Err("recall query must not be empty".to_string());
    }
    let limit = args.limit.clamp(1, 50) as usize;

    let mut filters = vec![QueryFilter {
        field: "status_code".to_string(),
        op: "eq".to_string(),
        value_json: RecordStatus::Active.as_i16().to_string(),
    }];
    if let Some(sc) = args.scope_code {
        let valid = ScopeCode::try_from(sc)?;
        filters.push(QueryFilter {
            field: "scope_code".to_string(),
            op: "eq".to_string(),
            value_json: valid.as_i16().to_string(),
        });
    }
    if let Some(dc) = args.domain_code {
        let valid = DomainCode::try_from(dc)?;
        filters.push(QueryFilter {
            field: "domain_code".to_string(),
            op: "eq".to_string(),
            value_json: valid.as_i16().to_string(),
        });
    }

    let rows = host.query_rows("aa_memories", &filters, 500)?;
    let mut records: Vec<MemoryRecord> = rows
        .into_iter()
        .filter_map(|v| serde_json::from_value::<MemoryRecord>(v).ok())
        .collect();

    if records.is_empty() {
        return Ok(json!({ "items": [], "count": 0 }));
    }

    let query_vec = match args.query_embedding {
        Some(v) if !v.is_empty() => v,
        _ => host.embed(query)?,
    };
    let query_tokens = tokenize_fts(query);

    // Score vector cosine and FTS lexical overlap independently.
    let mut vec_scored: Vec<(usize, f64)> = records
        .iter()
        .enumerate()
        .map(|(idx, rec)| (idx, cosine_similarity(&query_vec, &rec.embedding)))
        .collect();
    vec_scored.sort_by(|a, b| b.1.total_cmp(&a.1));

    let mut fts_scored: Vec<(usize, f64)> = records
        .iter()
        .enumerate()
        .map(|(idx, rec)| {
            let haystack = format!("{} {} {}", rec.key, rec.title, rec.content);
            (idx, fts_overlap_score(&query_tokens, &haystack))
        })
        .collect();
    fts_scored.sort_by(|a, b| b.1.total_cmp(&a.1));

    let mut vec_ranks: HashMap<usize, (usize, f64)> = HashMap::new();
    for (rank_zero, (idx, score)) in vec_scored.into_iter().enumerate() {
        vec_ranks.insert(idx, (rank_zero + 1, score));
    }

    let mut fts_ranks: HashMap<usize, (usize, f64)> = HashMap::new();
    for (rank_zero, (idx, score)) in fts_scored.into_iter().enumerate() {
        fts_ranks.insert(idx, (rank_zero + 1, score));
    }

    let mut fused: Vec<(usize, f64, f64, f64)> = (0..records.len())
        .map(|idx| {
            let (v_rank, v_score) = vec_ranks.get(&idx).copied().unwrap_or((records.len(), 0.0));
            let (f_rank, f_score) = fts_ranks.get(&idx).copied().unwrap_or((records.len(), 0.0));
            let v_term = if v_score > 0.0 {
                1.0 / (RRF_K + v_rank as f64)
            } else {
                0.0
            };
            let f_term = if f_score > 0.0 {
                1.0 / (RRF_K + f_rank as f64)
            } else {
                0.0
            };
            (idx, v_score, f_score, v_term + f_term)
        })
        .filter(|(_, v_score, f_score, rrf)| *rrf > 0.0 || *v_score > 0.0 || *f_score > 0.0)
        .collect();

    fused.sort_by(|a, b| {
        b.3.total_cmp(&a.3)
            .then_with(|| records[b.0].updated_at_ms.cmp(&records[a.0].updated_at_ms))
    });
    fused.truncate(limit);

    let now_ms = host.now_unix_ms();
    let mut items = Vec::with_capacity(fused.len());
    for (idx, cos, fts, rrf) in fused {
        let rec = &mut records[idx];
        rec.recall_count = rec.recall_count.saturating_add(1);
        rec.updated_at_ms = now_ms;
        if let Ok(updated_val) = serde_json::to_value(&*rec) {
            let _ = host.upsert_row("aa_memories", &updated_val);
        }
        items.push(RecalledMemoryDto {
            public_id: rec.public_id,
            scope_code: rec.scope_code,
            domain_code: rec.domain_code,
            key: rec.key.clone(),
            title: sanitize_text(&rec.title),
            content: sanitize_text(&rec.content),
            recall_count: rec.recall_count,
            session_count: rec.session_count,
            cosine_score: cos,
            fts_score: fts,
            rrf_score: rrf,
        });
    }

    Ok(json!({
        "items": items,
        "count": items.len(),
    }))
}

/// Soft-deletes a memory in `aa_memories` by UUID `public_id`.
pub fn memory_forget(host: &dyn ServiceHost, args: MemoryForgetArgs) -> Result<Value, String> {
    let rows = host.query_rows(
        "aa_memories",
        &[QueryFilter {
            field: "public_id".to_string(),
            op: "eq".to_string(),
            value_json: serde_json::to_string(&args.public_id).map_err(|e| e.to_string())?,
        }],
        1,
    )?;

    let Some(first) = rows.into_iter().next() else {
        return Ok(json!({
            "public_id": args.public_id,
            "forgotten": false,
        }));
    };

    let mut rec: MemoryRecord =
        serde_json::from_value(first).map_err(|e| format!("corrupt memory row: {e}"))?;
    rec.status_code = RecordStatus::Deleted.as_i16();
    rec.updated_at_ms = host.now_unix_ms();
    let row_val = serde_json::to_value(&rec).map_err(|e| e.to_string())?;
    host.upsert_row("aa_memories", &row_val)?;

    Ok(json!({
        "public_id": args.public_id,
        "forgotten": true,
        "status_code": RecordStatus::Deleted.as_i16(),
    }))
}
