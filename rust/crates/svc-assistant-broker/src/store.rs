//! Broker-mediated storage backend for AA's EA (memories/semantic+FTS), TPM (boards,
//! tasks with 5-minute `done` age-off, handoffs, rules, lessons), and DEV (code graph).
//!
//! Strict invariants enforced on every query:
//! - Tenant scoping: every operation requires `TenantId` and filters by `tenant_id`.
//! - Entity identity: numeric `i64` surrogate PK + `Uuid` `public_id` + `i16` integer enums.
//! - PII hygiene: memory content is sanitized before storage.

use std::collections::HashMap;
use std::sync::atomic::{AtomicI64, Ordering};
use std::sync::RwLock;

use aa_protocol::{
    HandoffStatus, MemoryKind, PiiSanitizer, PriorityCode, PublicId, ScopeCode, SeverityCode,
    TaskStatus, TenantId, WorkspaceId,
};
use async_trait::async_trait;
use chrono::Utc;
use serde::{Deserialize, Serialize};

/// Active Kanban board age-off window for `TaskStatus::Done` tasks (5 minutes = 300,000 ms).
pub const DONE_TASK_AGE_OFF_MS: i64 = 5 * 60 * 1000;

/// Storage error type.
#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum StoreError {
    /// Requested record was not found within the caller's tenant scope.
    #[error("entity not found: {0}")]
    NotFound(String),
    /// Invalid input supplied to storage operation.
    #[error("invalid storage input: {0}")]
    InvalidInput(String),
    /// Internal storage lock or backend error.
    #[error("storage backend error: {0}")]
    Backend(String),
}

/// EA memory record with numeric PK, UUID `public_id`, integer enums, and optional embedding.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct MemoryEntity {
    /// Database surrogate BIGINT primary key (internal only).
    pub id: i64,
    /// Cross-boundary UUID `public_id`.
    pub public_id: PublicId,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Workspace UUID.
    pub workspace_id: WorkspaceId,
    /// Memory classification (`MemoryKind` as `i16`).
    pub kind_code: i16,
    /// Visibility scope (`ScopeCode` as `i16`).
    pub scope_code: i16,
    /// Memory title (sanitized).
    pub title: String,
    /// Memory content (sanitized).
    pub content: String,
    /// Tags for filtering.
    pub tags: Vec<String>,
    /// Optional dense embedding for cosine semantic search.
    pub embedding: Option<Vec<f32>>,
    /// Creation timestamp (Unix ms).
    pub created_at_unix_ms: i64,
    /// Last update timestamp (Unix ms).
    pub updated_at_unix_ms: i64,
    /// Whether PII/secret sanitization modified the text.
    pub sanitized: bool,
}

/// TPM Kanban board record.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BoardEntity {
    /// Surrogate numeric PK.
    pub id: i64,
    /// Cross-boundary UUID `public_id`.
    pub public_id: PublicId,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Workspace UUID.
    pub workspace_id: WorkspaceId,
    /// Display name (mutable alias, never PK/FK).
    pub name: String,
    /// Creation timestamp (Unix ms).
    pub created_at_unix_ms: i64,
}

/// TPM Kanban task record with `done_at_unix_ms` supporting 5-minute active board age-off.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct TaskEntity {
    /// Surrogate numeric PK.
    pub id: i64,
    /// Cross-boundary UUID `public_id`.
    pub public_id: PublicId,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Workspace UUID.
    pub workspace_id: WorkspaceId,
    /// Optional owning board `public_id`.
    pub board_public_id: Option<PublicId>,
    /// Task title.
    pub title: String,
    /// Task description.
    pub description: String,
    /// Lifecycle status (`TaskStatus` as `i16`).
    pub status_code: i16,
    /// Priority (`PriorityCode` as `i16`).
    pub priority_code: i16,
    /// Tags.
    pub tags: Vec<String>,
    /// Timestamp when task transitioned to `TaskStatus::Done` (for 5-min age-off).
    pub done_at_unix_ms: Option<i64>,
    /// Creation timestamp (Unix ms).
    pub created_at_unix_ms: i64,
    /// Last update timestamp (Unix ms).
    pub updated_at_unix_ms: i64,
}

/// TPM cross-session handoff record.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct HandoffEntity {
    /// Surrogate numeric PK.
    pub id: i64,
    /// Cross-boundary UUID `public_id`.
    pub public_id: PublicId,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Workspace UUID.
    pub workspace_id: WorkspaceId,
    /// Lifecycle status (`HandoffStatus` as `i16`).
    pub status_code: i16,
    /// Handoff title.
    pub title: String,
    /// Handoff summary.
    pub summary: String,
    /// Next steps.
    pub next_steps: Vec<String>,
    /// Creation timestamp (Unix ms).
    pub created_at_unix_ms: i64,
    /// Expiration timestamp (Unix ms).
    pub expires_at_unix_ms: i64,
}

/// TPM/DEV architectural guardrail rule record.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct RuleEntity {
    /// Surrogate numeric PK.
    pub id: i64,
    /// Cross-boundary UUID `public_id`.
    pub public_id: PublicId,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Workspace UUID.
    pub workspace_id: WorkspaceId,
    /// Rule code label.
    pub code: String,
    /// Rule title.
    pub title: String,
    /// Rule description.
    pub description: String,
    /// Severity (`SeverityCode` as `i16`).
    pub severity_code: i16,
    /// Whether matches block hooks.
    pub blocking: bool,
    /// Last updated timestamp (Unix ms).
    pub updated_at_unix_ms: i64,
}

/// TPM distilled lesson record.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct LessonEntity {
    /// Surrogate numeric PK.
    pub id: i64,
    /// Cross-boundary UUID `public_id`.
    pub public_id: PublicId,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Workspace UUID.
    pub workspace_id: WorkspaceId,
    /// Lesson title.
    pub title: String,
    /// Lesson body.
    pub body: String,
    /// Creation timestamp (Unix ms).
    pub created_at_unix_ms: i64,
}

/// DEV code-graph node (file, module, class, or symbol).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CodeGraphNodeEntity {
    /// Surrogate numeric PK.
    pub id: i64,
    /// Cross-boundary UUID `public_id`.
    pub public_id: PublicId,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Workspace UUID.
    pub workspace_id: WorkspaceId,
    /// Node kind code (`1=file, 2=module, 3=struct/class, 4=function`).
    pub node_kind_code: i16,
    /// File path relative to workspace root.
    pub file_path: String,
    /// Symbol name.
    pub symbol_name: String,
}

/// DEV code-graph directed edge between two node `public_id`s.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CodeGraphEdgeEntity {
    /// Surrogate numeric PK.
    pub id: i64,
    /// Hard tenant isolation boundary.
    pub tenant_id: TenantId,
    /// Source node `public_id`.
    pub from_node_id: PublicId,
    /// Target node `public_id`.
    pub to_node_id: PublicId,
    /// Edge kind code (`1=imports, 2=calls, 3=implements, 4=owns`).
    pub edge_kind_code: i16,
}

/// Async storage interface implemented by both the SeaORM/Postgres `data_rw` adapter
/// and the deterministic [`InMemoryAssistantStore`].
#[allow(clippy::too_many_arguments)]
#[async_trait]
pub trait AssistantStore: Send + Sync {
    /// Inserts an EA memory record (sanitizing PII/secrets) scoped to `tenant_id`.
    async fn put_memory(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        kind: MemoryKind,
        scope: ScopeCode,
        title: String,
        content: String,
        tags: Vec<String>,
        embedding: Option<Vec<f32>>,
    ) -> Result<MemoryEntity, StoreError>;

    /// Searches EA memories within `tenant_id` using FTS token overlap and optional cosine similarity.
    async fn search_memories(
        &self,
        tenant_id: TenantId,
        query: &str,
        query_embedding: Option<&[f32]>,
        limit: usize,
    ) -> Result<Vec<MemoryEntity>, StoreError>;

    /// Creates a TPM Kanban board scoped to `tenant_id`.
    async fn create_board(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        name: String,
    ) -> Result<BoardEntity, StoreError>;

    /// Creates a TPM task scoped to `tenant_id`.
    async fn create_task(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        board_public_id: Option<PublicId>,
        title: String,
        description: String,
        priority: PriorityCode,
        tags: Vec<String>,
    ) -> Result<TaskEntity, StoreError>;

    /// Updates a task's status within `tenant_id`. Records `done_at_unix_ms` on `TaskStatus::Done`.
    async fn update_task_status(
        &self,
        tenant_id: TenantId,
        task_public_id: PublicId,
        status: TaskStatus,
        now_unix_ms: i64,
    ) -> Result<TaskEntity, StoreError>;

    /// Lists active TPM tasks within `tenant_id`, applying the 5-minute `done` age-off
    /// relative to `now_unix_ms` when `include_aged_done == false`.
    async fn list_tasks(
        &self,
        tenant_id: TenantId,
        now_unix_ms: i64,
        include_aged_done: bool,
    ) -> Result<Vec<TaskEntity>, StoreError>;

    /// Creates a TPM handoff record scoped to `tenant_id`.
    async fn create_handoff(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        title: String,
        summary: String,
        next_steps: Vec<String>,
        ttl_seconds: i64,
    ) -> Result<HandoffEntity, StoreError>;

    /// Lists open handoffs scoped to `tenant_id`.
    async fn list_handoffs(&self, tenant_id: TenantId) -> Result<Vec<HandoffEntity>, StoreError>;

    /// Upserts a guardrail rule scoped to `tenant_id`.
    async fn put_rule(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        code: String,
        title: String,
        description: String,
        severity: SeverityCode,
        blocking: bool,
    ) -> Result<RuleEntity, StoreError>;

    /// Lists rules scoped to `tenant_id`.
    async fn list_rules(&self, tenant_id: TenantId) -> Result<Vec<RuleEntity>, StoreError>;

    /// Stores a distilled lesson scoped to `tenant_id`.
    async fn put_lesson(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        title: String,
        body: String,
    ) -> Result<LessonEntity, StoreError>;

    /// Upserts a DEV code-graph node scoped to `tenant_id`.
    async fn put_code_node(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        node_kind_code: i16,
        file_path: String,
        symbol_name: String,
    ) -> Result<CodeGraphNodeEntity, StoreError>;

    /// Inserts a DEV code-graph edge scoped to `tenant_id`.
    async fn put_code_edge(
        &self,
        tenant_id: TenantId,
        from_node_id: PublicId,
        to_node_id: PublicId,
        edge_kind_code: i16,
    ) -> Result<CodeGraphEdgeEntity, StoreError>;

    /// Queries DEV code-graph nodes matching `symbol_substring` within `tenant_id`.
    async fn search_code_nodes(
        &self,
        tenant_id: TenantId,
        symbol_substring: &str,
        limit: usize,
    ) -> Result<Vec<CodeGraphNodeEntity>, StoreError>;
}

/// Deterministic in-memory implementation of [`AssistantStore`] with strict tenant filtering
/// and numeric PK + UUID `public_id` generation.
#[derive(Debug, Default)]
pub struct InMemoryAssistantStore {
    next_pk: AtomicI64,
    sanitizer: PiiSanitizer,
    memories: RwLock<Vec<MemoryEntity>>,
    boards: RwLock<Vec<BoardEntity>>,
    tasks: RwLock<HashMap<(TenantId, PublicId), TaskEntity>>,
    handoffs: RwLock<Vec<HandoffEntity>>,
    rules: RwLock<Vec<RuleEntity>>,
    lessons: RwLock<Vec<LessonEntity>>,
    code_nodes: RwLock<Vec<CodeGraphNodeEntity>>,
    code_edges: RwLock<Vec<CodeGraphEdgeEntity>>,
}

impl InMemoryAssistantStore {
    /// Creates an empty [`InMemoryAssistantStore`].
    pub fn new() -> Self {
        Self {
            next_pk: AtomicI64::new(1),
            sanitizer: PiiSanitizer::new(),
            ..Self::default()
        }
    }

    fn alloc_pk(&self) -> i64 {
        self.next_pk.fetch_add(1, Ordering::Relaxed)
    }
}

fn cosine_similarity(a: &[f32], b: &[f32]) -> f32 {
    if a.len() != b.len() || a.is_empty() {
        return 0.0;
    }
    let mut dot = 0.0_f32;
    let mut na = 0.0_f32;
    let mut nb = 0.0_f32;
    for (&x, &y) in a.iter().zip(b.iter()) {
        dot += x * y;
        na += x * x;
        nb += y * y;
    }
    let denom = na.sqrt() * nb.sqrt();
    if denom == 0.0 {
        0.0
    } else {
        dot / denom
    }
}

#[allow(clippy::too_many_arguments)]
#[async_trait]
impl AssistantStore for InMemoryAssistantStore {
    async fn put_memory(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        kind: MemoryKind,
        scope: ScopeCode,
        title: String,
        content: String,
        tags: Vec<String>,
        embedding: Option<Vec<f32>>,
    ) -> Result<MemoryEntity, StoreError> {
        let (clean_title, t_mod) = self.sanitizer.sanitize_text(&title);
        let (clean_content, c_mod) = self.sanitizer.sanitize_text(&content);
        let now = Utc::now().timestamp_millis();
        let entity = MemoryEntity {
            id: self.alloc_pk(),
            public_id: PublicId::new_v4(),
            tenant_id,
            workspace_id,
            kind_code: kind.as_i16(),
            scope_code: scope.as_i16(),
            title: clean_title,
            content: clean_content,
            tags,
            embedding,
            created_at_unix_ms: now,
            updated_at_unix_ms: now,
            sanitized: t_mod || c_mod,
        };
        self.memories
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .push(entity.clone());
        Ok(entity)
    }

    async fn search_memories(
        &self,
        tenant_id: TenantId,
        query: &str,
        query_embedding: Option<&[f32]>,
        limit: usize,
    ) -> Result<Vec<MemoryEntity>, StoreError> {
        let tokens: Vec<String> = query
            .split_whitespace()
            .map(|t| t.to_ascii_lowercase())
            .filter(|t| !t.is_empty())
            .collect();

        let guard = self
            .memories
            .read()
            .map_err(|e| StoreError::Backend(e.to_string()))?;

        let mut scored: Vec<(f32, MemoryEntity)> = guard
            .iter()
            .filter(|m| m.tenant_id == tenant_id)
            .filter_map(|m| {
                let haystack =
                    format!("{} {} {}", m.title, m.content, m.tags.join(" ")).to_ascii_lowercase();
                let fts_hits = if tokens.is_empty() {
                    1.0
                } else {
                    tokens
                        .iter()
                        .filter(|tok| haystack.contains(tok.as_str()))
                        .count() as f32
                };
                let sem_score = match (query_embedding, m.embedding.as_deref()) {
                    (Some(qe), Some(me)) => cosine_similarity(qe, me).max(0.0),
                    _ => 0.0,
                };
                let total = fts_hits + sem_score * 2.0;
                if total > 0.0 {
                    Some((total, m.clone()))
                } else {
                    None
                }
            })
            .collect();

        scored.sort_by(|a, b| b.0.total_cmp(&a.0));
        scored.truncate(limit.max(1));
        Ok(scored.into_iter().map(|(_, m)| m).collect())
    }

    async fn create_board(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        name: String,
    ) -> Result<BoardEntity, StoreError> {
        let entity = BoardEntity {
            id: self.alloc_pk(),
            public_id: PublicId::new_v4(),
            tenant_id,
            workspace_id,
            name,
            created_at_unix_ms: Utc::now().timestamp_millis(),
        };
        self.boards
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .push(entity.clone());
        Ok(entity)
    }

    async fn create_task(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        board_public_id: Option<PublicId>,
        title: String,
        description: String,
        priority: PriorityCode,
        tags: Vec<String>,
    ) -> Result<TaskEntity, StoreError> {
        let now = Utc::now().timestamp_millis();
        let entity = TaskEntity {
            id: self.alloc_pk(),
            public_id: PublicId::new_v4(),
            tenant_id,
            workspace_id,
            board_public_id,
            title,
            description,
            status_code: TaskStatus::Backlog.as_i16(),
            priority_code: priority.as_i16(),
            tags,
            done_at_unix_ms: None,
            created_at_unix_ms: now,
            updated_at_unix_ms: now,
        };
        self.tasks
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .insert((tenant_id, entity.public_id), entity.clone());
        Ok(entity)
    }

    async fn update_task_status(
        &self,
        tenant_id: TenantId,
        task_public_id: PublicId,
        status: TaskStatus,
        now_unix_ms: i64,
    ) -> Result<TaskEntity, StoreError> {
        let mut guard = self
            .tasks
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?;
        let task = guard
            .get_mut(&(tenant_id, task_public_id))
            .ok_or_else(|| StoreError::NotFound(format!("task {task_public_id}")))?;
        task.status_code = status.as_i16();
        task.updated_at_unix_ms = now_unix_ms;
        if status == TaskStatus::Done {
            task.done_at_unix_ms = Some(now_unix_ms);
        } else {
            task.done_at_unix_ms = None;
        }
        Ok(task.clone())
    }

    async fn list_tasks(
        &self,
        tenant_id: TenantId,
        now_unix_ms: i64,
        include_aged_done: bool,
    ) -> Result<Vec<TaskEntity>, StoreError> {
        let guard = self
            .tasks
            .read()
            .map_err(|e| StoreError::Backend(e.to_string()))?;
        let tasks = guard
            .values()
            .filter(|t| t.tenant_id == tenant_id)
            .filter(|t| {
                if include_aged_done {
                    return true;
                }
                if t.status_code == TaskStatus::Done.as_i16() {
                    if let Some(done_at) = t.done_at_unix_ms {
                        return now_unix_ms.saturating_sub(done_at) < DONE_TASK_AGE_OFF_MS;
                    }
                }
                true
            })
            .cloned()
            .collect();
        Ok(tasks)
    }

    async fn create_handoff(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        title: String,
        summary: String,
        next_steps: Vec<String>,
        ttl_seconds: i64,
    ) -> Result<HandoffEntity, StoreError> {
        let now = Utc::now().timestamp_millis();
        let ttl_ms = ttl_seconds.max(60) * 1000;
        let entity = HandoffEntity {
            id: self.alloc_pk(),
            public_id: PublicId::new_v4(),
            tenant_id,
            workspace_id,
            status_code: HandoffStatus::Open.as_i16(),
            title,
            summary,
            next_steps,
            created_at_unix_ms: now,
            expires_at_unix_ms: now + ttl_ms,
        };
        self.handoffs
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .push(entity.clone());
        Ok(entity)
    }

    async fn list_handoffs(&self, tenant_id: TenantId) -> Result<Vec<HandoffEntity>, StoreError> {
        let guard = self
            .handoffs
            .read()
            .map_err(|e| StoreError::Backend(e.to_string()))?;
        Ok(guard
            .iter()
            .filter(|h| h.tenant_id == tenant_id)
            .cloned()
            .collect())
    }

    async fn put_rule(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        code: String,
        title: String,
        description: String,
        severity: SeverityCode,
        blocking: bool,
    ) -> Result<RuleEntity, StoreError> {
        let entity = RuleEntity {
            id: self.alloc_pk(),
            public_id: PublicId::new_v4(),
            tenant_id,
            workspace_id,
            code,
            title,
            description,
            severity_code: severity.as_i16(),
            blocking,
            updated_at_unix_ms: Utc::now().timestamp_millis(),
        };
        self.rules
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .push(entity.clone());
        Ok(entity)
    }

    async fn list_rules(&self, tenant_id: TenantId) -> Result<Vec<RuleEntity>, StoreError> {
        let guard = self
            .rules
            .read()
            .map_err(|e| StoreError::Backend(e.to_string()))?;
        Ok(guard
            .iter()
            .filter(|r| r.tenant_id == tenant_id)
            .cloned()
            .collect())
    }

    async fn put_lesson(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        title: String,
        body: String,
    ) -> Result<LessonEntity, StoreError> {
        let entity = LessonEntity {
            id: self.alloc_pk(),
            public_id: PublicId::new_v4(),
            tenant_id,
            workspace_id,
            title,
            body,
            created_at_unix_ms: Utc::now().timestamp_millis(),
        };
        self.lessons
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .push(entity.clone());
        Ok(entity)
    }

    async fn put_code_node(
        &self,
        tenant_id: TenantId,
        workspace_id: WorkspaceId,
        node_kind_code: i16,
        file_path: String,
        symbol_name: String,
    ) -> Result<CodeGraphNodeEntity, StoreError> {
        let entity = CodeGraphNodeEntity {
            id: self.alloc_pk(),
            public_id: PublicId::new_v4(),
            tenant_id,
            workspace_id,
            node_kind_code,
            file_path,
            symbol_name,
        };
        self.code_nodes
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .push(entity.clone());
        Ok(entity)
    }

    async fn put_code_edge(
        &self,
        tenant_id: TenantId,
        from_node_id: PublicId,
        to_node_id: PublicId,
        edge_kind_code: i16,
    ) -> Result<CodeGraphEdgeEntity, StoreError> {
        let entity = CodeGraphEdgeEntity {
            id: self.alloc_pk(),
            tenant_id,
            from_node_id,
            to_node_id,
            edge_kind_code,
        };
        self.code_edges
            .write()
            .map_err(|e| StoreError::Backend(e.to_string()))?
            .push(entity.clone());
        Ok(entity)
    }

    async fn search_code_nodes(
        &self,
        tenant_id: TenantId,
        symbol_substring: &str,
        limit: usize,
    ) -> Result<Vec<CodeGraphNodeEntity>, StoreError> {
        let needle = symbol_substring.to_ascii_lowercase();
        let guard = self
            .code_nodes
            .read()
            .map_err(|e| StoreError::Backend(e.to_string()))?;
        let mut matches: Vec<CodeGraphNodeEntity> = guard
            .iter()
            .filter(|n| n.tenant_id == tenant_id)
            .filter(|n| {
                needle.is_empty()
                    || n.symbol_name.to_ascii_lowercase().contains(&needle)
                    || n.file_path.to_ascii_lowercase().contains(&needle)
            })
            .cloned()
            .collect();
        matches.truncate(limit.max(1));
        Ok(matches)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn enforces_tenant_isolation_and_5min_done_task_age_off() {
        let store = InMemoryAssistantStore::new();
        let tenant_a = TenantId::new_v4();
        let tenant_b = TenantId::new_v4();
        let ws = WorkspaceId::new_v4();

        let mem = store
            .put_memory(
                tenant_a,
                ws,
                MemoryKind::Decision,
                ScopeCode::Team,
                "Auth".to_string(),
                "Contact dev@example.com with sk-proj-1234567890abcdef".to_string(),
                vec!["security".to_string()],
                Some(vec![1.0, 0.0]),
            )
            .await
            .unwrap();
        assert!(mem.sanitized);
        assert!(!mem.content.contains("dev@example.com"));

        // Tenant B cannot see Tenant A's memories.
        let b_res = store
            .search_memories(tenant_b, "Auth", Some(&[1.0, 0.0]), 10)
            .await
            .unwrap();
        assert!(b_res.is_empty());

        let a_res = store
            .search_memories(tenant_a, "Auth", Some(&[1.0, 0.0]), 10)
            .await
            .unwrap();
        assert_eq!(a_res.len(), 1);

        // 5-minute done task age-off.
        let task = store
            .create_task(
                tenant_a,
                ws,
                None,
                "Ship Foundation".to_string(),
                "3-container pod".to_string(),
                PriorityCode::High,
                vec![],
            )
            .await
            .unwrap();
        let t0 = 1_700_000_000_000_i64;
        store
            .update_task_status(tenant_a, task.public_id, TaskStatus::Done, t0)
            .await
            .unwrap();

        // Tenant B cannot mutate Tenant A's task.
        assert!(store
            .update_task_status(tenant_b, task.public_id, TaskStatus::Backlog, t0)
            .await
            .is_err());

        // Within 5 min: still visible on active board.
        let active_4m = store
            .list_tasks(tenant_a, t0 + 4 * 60 * 1000, false)
            .await
            .unwrap();
        assert_eq!(active_4m.len(), 1);

        // At/after 5 min: aged off active board, still visible when include_aged_done=true.
        let active_5m = store
            .list_tasks(tenant_a, t0 + DONE_TASK_AGE_OFF_MS, false)
            .await
            .unwrap();
        assert!(active_5m.is_empty());

        let all_5m = store
            .list_tasks(tenant_a, t0 + DONE_TASK_AGE_OFF_MS, true)
            .await
            .unwrap();
        assert_eq!(all_5m.len(), 1);

        // Moving task back out of Done clears done_at_unix_ms and keeps it active.
        let reopened = store
            .update_task_status(
                tenant_a,
                task.public_id,
                TaskStatus::InProgress,
                t0 + DONE_TASK_AGE_OFF_MS,
            )
            .await
            .unwrap();
        assert!(reopened.done_at_unix_ms.is_none());
        let active_reopened = store
            .list_tasks(tenant_a, t0 + 2 * DONE_TASK_AGE_OFF_MS, false)
            .await
            .unwrap();
        assert_eq!(active_reopened.len(), 1);
    }

    #[tokio::test]
    async fn covers_boards_handoffs_rules_lessons_code_graph_and_search_edge_cases() {
        assert_eq!(cosine_similarity(&[], &[]), 0.0);
        assert_eq!(cosine_similarity(&[1.0], &[1.0, 2.0]), 0.0);
        assert_eq!(cosine_similarity(&[0.0, 0.0], &[1.0, 0.0]), 0.0);
        assert!((cosine_similarity(&[1.0, 0.0], &[1.0, 0.0]) - 1.0).abs() < 1e-6);

        let store = InMemoryAssistantStore::new();
        let tenant_a = TenantId::new_v4();
        let tenant_b = TenantId::new_v4();
        let ws = WorkspaceId::new_v4();

        // Memory search with empty query, non-matching tokens, and multiple scored results.
        store
            .put_memory(
                tenant_a,
                ws,
                MemoryKind::Fact,
                ScopeCode::Workspace,
                "Rust broker".to_string(),
                "Handles UDS frames".to_string(),
                vec!["rust".to_string()],
                Some(vec![1.0, 0.0]),
            )
            .await
            .unwrap();
        store
            .put_memory(
                tenant_a,
                ws,
                MemoryKind::Lesson,
                ScopeCode::Tenant,
                "WASM sandbox".to_string(),
                "Fuel limited".to_string(),
                vec!["wasm".to_string()],
                None,
            )
            .await
            .unwrap();

        let all_mems = store.search_memories(tenant_a, "", None, 10).await.unwrap();
        assert_eq!(all_mems.len(), 2);

        let no_match = store
            .search_memories(tenant_a, "nonexistent_xyz", None, 10)
            .await
            .unwrap();
        assert!(no_match.is_empty());

        let sem_ranked = store
            .search_memories(tenant_a, "broker", Some(&[1.0, 0.0]), 1)
            .await
            .unwrap();
        assert_eq!(sem_ranked.len(), 1);
        assert_eq!(sem_ranked[0].title, "Rust broker");

        // Board CRUD.
        let board = store
            .create_board(tenant_a, ws, "Main Board".to_string())
            .await
            .unwrap();
        assert_eq!(board.name, "Main Board");
        assert_eq!(board.tenant_id, tenant_a);

        // Handoffs with TTL clamp (< 60s clamped to 60s) and tenant isolation.
        let handoff = store
            .create_handoff(
                tenant_a,
                ws,
                "Shift Handoff".to_string(),
                "Summary".to_string(),
                vec!["Verify coverage".to_string()],
                10,
            )
            .await
            .unwrap();
        assert!(handoff.expires_at_unix_ms - handoff.created_at_unix_ms >= 60_000);
        assert_eq!(store.list_handoffs(tenant_a).await.unwrap().len(), 1);
        assert!(store.list_handoffs(tenant_b).await.unwrap().is_empty());

        // Rules and tenant isolation.
        let rule = store
            .put_rule(
                tenant_a,
                ws,
                "NO-UNSAFE".to_string(),
                "Forbid unsafe".to_string(),
                "All crates forbid unsafe code".to_string(),
                SeverityCode::Critical,
                true,
            )
            .await
            .unwrap();
        assert_eq!(rule.code, "NO-UNSAFE");
        assert_eq!(store.list_rules(tenant_a).await.unwrap().len(), 1);
        assert!(store.list_rules(tenant_b).await.unwrap().is_empty());

        // Lessons.
        let lesson = store
            .put_lesson(
                tenant_a,
                ws,
                "Use generation counters".to_string(),
                "Prevents TOCTOU on lazy cache loads".to_string(),
            )
            .await
            .unwrap();
        assert_eq!(lesson.title, "Use generation counters");

        // Code graph nodes, edges, and search.
        let n1 = store
            .put_code_node(
                tenant_a,
                ws,
                3,
                "crates/svc-assistant-broker/src/server.rs".to_string(),
                "BrokerServer".to_string(),
            )
            .await
            .unwrap();
        let n2 = store
            .put_code_node(
                tenant_a,
                ws,
                4,
                "crates/svc-assistant-broker/src/grants.rs".to_string(),
                "authorize".to_string(),
            )
            .await
            .unwrap();
        let edge = store
            .put_code_edge(tenant_a, n1.public_id, n2.public_id, 2)
            .await
            .unwrap();
        assert_eq!(edge.from_node_id, n1.public_id);
        assert_eq!(edge.to_node_id, n2.public_id);

        assert_eq!(
            store
                .search_code_nodes(tenant_a, "", 10)
                .await
                .unwrap()
                .len(),
            2
        );
        assert_eq!(
            store
                .search_code_nodes(tenant_a, "brokerserver", 10)
                .await
                .unwrap()
                .len(),
            1
        );
        assert_eq!(
            store
                .search_code_nodes(tenant_a, "grants.rs", 10)
                .await
                .unwrap()
                .len(),
            1
        );
        assert!(store
            .search_code_nodes(tenant_b, "BrokerServer", 10)
            .await
            .unwrap()
            .is_empty());
    }
}
