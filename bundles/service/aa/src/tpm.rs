//! Technical Program Manager (TPM) Kanban boards, tasks (with 5-minute `done` age-off),
//! agent handoffs (create/claim), and architectural rules listing.

use crate::enums::{
    DomainCode, HandoffStatusCode, PriorityCode, RecordStatus, RuleSeverityCode, TaskStatusCode,
};
use crate::pii::sanitize_text;
use crate::storage::{next_public_id, QueryFilter, ServiceHost};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use uuid::Uuid;

/// Completed (`Done`) tasks older than 5 minutes (`300_000 ms`) age off active Kanban listings.
pub const DONE_AGE_OFF_MS: i64 = 5 * 60 * 1_000;

/// Board record stored in `aa_boards`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BoardRecord {
    pub public_id: Uuid,
    pub tenant_public_id: Uuid,
    pub team_public_id: Option<Uuid>,
    pub title: String,
    pub status_code: i16,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}

/// Task record stored in `aa_tasks`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TaskRecord {
    pub public_id: Uuid,
    pub tenant_public_id: Uuid,
    pub board_public_id: Option<Uuid>,
    pub title: String,
    pub description: String,
    pub status_code: i16,
    pub priority_code: i16,
    pub touched_paths: Vec<String>,
    pub completed_at_ms: Option<i64>,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}

/// Handoff record stored in `aa_handoffs`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct HandoffRecord {
    pub public_id: Uuid,
    pub tenant_public_id: Uuid,
    pub task_public_id: Option<Uuid>,
    pub created_by_public_id: Uuid,
    pub claimed_by_public_id: Option<Uuid>,
    pub status_code: i16,
    pub summary: String,
    pub next_steps: Vec<String>,
    pub created_at_ms: i64,
    pub updated_at_ms: i64,
}

/// Architectural / doc-watch rule stored in `aa_rules`.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RuleRecord {
    pub public_id: Uuid,
    pub tenant_public_id: Uuid,
    pub domain_code: i16,
    pub severity_code: i16,
    pub status_code: i16,
    pub title: String,
    pub pattern: String,
    pub watched_globs: Vec<String>,
    pub doc_targets: Vec<String>,
    pub blocking: bool,
}

/// Input arguments for `aa:board_list`.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct BoardListArgs {
    #[serde(default = "default_list_limit")]
    pub limit: u32,
}

/// Input arguments for `aa:task_list`.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct TaskListArgs {
    #[serde(default)]
    pub board_public_id: Option<Uuid>,
    #[serde(default)]
    pub status_code: Option<i16>,
    #[serde(default)]
    pub include_aged_done: bool,
    #[serde(default = "default_list_limit")]
    pub limit: u32,
}

/// Input arguments for `aa:task_create`.
#[derive(Debug, Clone, Deserialize)]
pub struct TaskCreateArgs {
    pub title: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub board_public_id: Option<Uuid>,
    #[serde(default)]
    pub status_code: Option<i16>,
    #[serde(default)]
    pub priority_code: Option<i16>,
    #[serde(default)]
    pub touched_paths: Vec<String>,
}

/// Input arguments for `aa:task_update`.
#[derive(Debug, Clone, Deserialize)]
pub struct TaskUpdateArgs {
    pub public_id: Uuid,
    #[serde(default)]
    pub title: Option<String>,
    #[serde(default)]
    pub description: Option<String>,
    #[serde(default)]
    pub status_code: Option<i16>,
    #[serde(default)]
    pub priority_code: Option<i16>,
    #[serde(default)]
    pub touched_paths: Option<Vec<String>>,
}

/// Input arguments for `aa:handoff_create`.
#[derive(Debug, Clone, Deserialize)]
pub struct HandoffCreateArgs {
    #[serde(default)]
    pub task_public_id: Option<Uuid>,
    pub summary: String,
    #[serde(default)]
    pub next_steps: Vec<String>,
}

/// Input arguments for `aa:handoff_claim`.
#[derive(Debug, Clone, Deserialize)]
pub struct HandoffClaimArgs {
    pub public_id: Uuid,
}

/// Input arguments for `aa:rule_list`.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct RuleListArgs {
    #[serde(default)]
    pub domain_code: Option<i16>,
    #[serde(default)]
    pub severity_code: Option<i16>,
    #[serde(default = "default_list_limit")]
    pub limit: u32,
}

const fn default_list_limit() -> u32 {
    50
}

/// Lists active Kanban boards in `aa_boards`.
pub fn board_list(host: &dyn ServiceHost, args: BoardListArgs) -> Result<Value, String> {
    let limit = args.limit.clamp(1, 200);
    let rows = host.query_rows(
        "aa_boards",
        &[QueryFilter {
            field: "status_code".to_string(),
            op: "eq".to_string(),
            value_json: RecordStatus::Active.as_i16().to_string(),
        }],
        limit,
    )?;
    let boards: Vec<BoardRecord> = rows
        .into_iter()
        .filter_map(|v| serde_json::from_value::<BoardRecord>(v).ok())
        .collect();
    Ok(json!({
        "boards": boards,
        "count": boards.len(),
    }))
}

/// Lists Kanban tasks with automatic 5-minute `Done` age-off (`DONE_AGE_OFF_MS`).
pub fn task_list(host: &dyn ServiceHost, args: TaskListArgs) -> Result<Value, String> {
    let limit = args.limit.clamp(1, 200) as usize;
    let mut filters = Vec::new();
    if let Some(board_id) = args.board_public_id {
        filters.push(QueryFilter {
            field: "board_public_id".to_string(),
            op: "eq".to_string(),
            value_json: serde_json::to_string(&board_id).map_err(|e| e.to_string())?,
        });
    }
    if let Some(status_raw) = args.status_code {
        let valid = TaskStatusCode::try_from(status_raw)?;
        filters.push(QueryFilter {
            field: "status_code".to_string(),
            op: "eq".to_string(),
            value_json: valid.as_i16().to_string(),
        });
    }

    let rows = host.query_rows("aa_tasks", &filters, 500)?;
    let now_ms = host.now_unix_ms();
    let mut aged_off_count: usize = 0;

    let mut tasks: Vec<TaskRecord> = rows
        .into_iter()
        .filter_map(|v| serde_json::from_value::<TaskRecord>(v).ok())
        .filter(|task| {
            if !args.include_aged_done && task.status_code == TaskStatusCode::Done.as_i16() {
                let done_ts = task.completed_at_ms.unwrap_or(task.updated_at_ms);
                if now_ms.saturating_sub(done_ts) > DONE_AGE_OFF_MS {
                    aged_off_count += 1;
                    return false;
                }
            }
            true
        })
        .collect();

    tasks.sort_by(|a, b| {
        b.priority_code
            .cmp(&a.priority_code)
            .then_with(|| b.updated_at_ms.cmp(&a.updated_at_ms))
    });
    tasks.truncate(limit);

    Ok(json!({
        "tasks": tasks,
        "count": tasks.len(),
        "aged_off_done_count": aged_off_count,
    }))
}

/// Creates a validated Kanban task in `aa_tasks`.
pub fn task_create(host: &dyn ServiceHost, args: TaskCreateArgs) -> Result<Value, String> {
    let title = sanitize_text(args.title.trim());
    if title.is_empty() {
        return Err("task title must not be empty".to_string());
    }
    let description = sanitize_text(args.description.trim());
    let status =
        TaskStatusCode::try_from(args.status_code.unwrap_or(TaskStatusCode::Todo.as_i16()))?;
    let priority =
        PriorityCode::try_from(args.priority_code.unwrap_or(PriorityCode::Medium.as_i16()))?;

    let caller = host.caller();
    let now_ms = host.now_unix_ms();
    let public_id = next_public_id(caller.tenant_public_id, "task", now_ms);

    let completed_at_ms = if status == TaskStatusCode::Done {
        Some(now_ms)
    } else {
        None
    };

    let record = TaskRecord {
        public_id,
        tenant_public_id: caller.tenant_public_id,
        board_public_id: args.board_public_id,
        title,
        description,
        status_code: status.as_i16(),
        priority_code: priority.as_i16(),
        touched_paths: args
            .touched_paths
            .into_iter()
            .map(|p| p.trim().to_string())
            .filter(|p| !p.is_empty())
            .collect(),
        completed_at_ms,
        created_at_ms: now_ms,
        updated_at_ms: now_ms,
    };

    let row_val = serde_json::to_value(&record).map_err(|e| e.to_string())?;
    host.upsert_row("aa_tasks", &row_val)?;
    Ok(row_val)
}

/// Updates an existing Kanban task with state-transition validation.
pub fn task_update(host: &dyn ServiceHost, args: TaskUpdateArgs) -> Result<Value, String> {
    let rows = host.query_rows(
        "aa_tasks",
        &[QueryFilter {
            field: "public_id".to_string(),
            op: "eq".to_string(),
            value_json: serde_json::to_string(&args.public_id).map_err(|e| e.to_string())?,
        }],
        1,
    )?;

    let first = rows
        .into_iter()
        .next()
        .ok_or_else(|| format!("task {} not found", args.public_id))?;
    let mut task: TaskRecord =
        serde_json::from_value(first).map_err(|e| format!("corrupt task row: {e}"))?;

    let current_status = TaskStatusCode::try_from(task.status_code)?;
    let now_ms = host.now_unix_ms();

    if let Some(new_status_raw) = args.status_code {
        let next_status = TaskStatusCode::try_from(new_status_raw)?;
        if current_status == TaskStatusCode::Cancelled
            && !matches!(
                next_status,
                TaskStatusCode::Backlog | TaskStatusCode::Todo | TaskStatusCode::Cancelled
            )
        {
            return Err(format!(
                "invalid task transition: cancelled -> {}",
                next_status.as_str()
            ));
        }
        task.status_code = next_status.as_i16();
        if next_status == TaskStatusCode::Done {
            task.completed_at_ms = Some(now_ms);
        } else {
            task.completed_at_ms = None;
        }
    }

    if let Some(priority_raw) = args.priority_code {
        let valid = PriorityCode::try_from(priority_raw)?;
        task.priority_code = valid.as_i16();
    }

    if let Some(title) = args.title {
        let clean = sanitize_text(title.trim());
        if clean.is_empty() {
            return Err("task title must not be empty".to_string());
        }
        task.title = clean;
    }

    if let Some(desc) = args.description {
        task.description = sanitize_text(desc.trim());
    }

    if let Some(paths) = args.touched_paths {
        task.touched_paths = paths
            .into_iter()
            .map(|p| p.trim().to_string())
            .filter(|p| !p.is_empty())
            .collect();
    }

    task.updated_at_ms = now_ms;
    let row_val = serde_json::to_value(&task).map_err(|e| e.to_string())?;
    host.upsert_row("aa_tasks", &row_val)?;
    Ok(row_val)
}

/// Creates a structured agent handoff in `aa_handoffs`.
pub fn handoff_create(host: &dyn ServiceHost, args: HandoffCreateArgs) -> Result<Value, String> {
    let summary = sanitize_text(args.summary.trim());
    if summary.is_empty() {
        return Err("handoff summary must not be empty".to_string());
    }
    let next_steps: Vec<String> = args
        .next_steps
        .into_iter()
        .map(|s| sanitize_text(s.trim()))
        .filter(|s| !s.is_empty())
        .collect();

    let caller = host.caller();
    let now_ms = host.now_unix_ms();
    let public_id = next_public_id(caller.tenant_public_id, "handoff", now_ms);

    let record = HandoffRecord {
        public_id,
        tenant_public_id: caller.tenant_public_id,
        task_public_id: args.task_public_id,
        created_by_public_id: caller.actor_public_id,
        claimed_by_public_id: None,
        status_code: HandoffStatusCode::Open.as_i16(),
        summary,
        next_steps,
        created_at_ms: now_ms,
        updated_at_ms: now_ms,
    };

    let row_val = serde_json::to_value(&record).map_err(|e| e.to_string())?;
    host.upsert_row("aa_handoffs", &row_val)?;
    Ok(row_val)
}

/// Claims an open handoff by UUID `public_id`. Rejects double-claiming.
pub fn handoff_claim(host: &dyn ServiceHost, args: HandoffClaimArgs) -> Result<Value, String> {
    let rows = host.query_rows(
        "aa_handoffs",
        &[QueryFilter {
            field: "public_id".to_string(),
            op: "eq".to_string(),
            value_json: serde_json::to_string(&args.public_id).map_err(|e| e.to_string())?,
        }],
        1,
    )?;

    let first = rows
        .into_iter()
        .next()
        .ok_or_else(|| format!("handoff {} not found", args.public_id))?;
    let mut handoff: HandoffRecord =
        serde_json::from_value(first).map_err(|e| format!("corrupt handoff row: {e}"))?;

    let current = HandoffStatusCode::try_from(handoff.status_code)?;
    if current != HandoffStatusCode::Open {
        return Err(format!(
            "handoff {} cannot be claimed from state {}",
            handoff.public_id,
            current.as_str()
        ));
    }

    let caller = host.caller();
    handoff.status_code = HandoffStatusCode::Claimed.as_i16();
    handoff.claimed_by_public_id = Some(caller.actor_public_id);
    handoff.updated_at_ms = host.now_unix_ms();

    let row_val = serde_json::to_value(&handoff).map_err(|e| e.to_string())?;
    host.upsert_row("aa_handoffs", &row_val)?;
    Ok(row_val)
}

/// Lists active architectural and doc-watch rules from `aa_rules`.
pub fn rule_list(host: &dyn ServiceHost, args: RuleListArgs) -> Result<Value, String> {
    let limit = args.limit.clamp(1, 200);
    let mut filters = vec![QueryFilter {
        field: "status_code".to_string(),
        op: "eq".to_string(),
        value_json: RecordStatus::Active.as_i16().to_string(),
    }];
    if let Some(dc) = args.domain_code {
        let valid = DomainCode::try_from(dc)?;
        filters.push(QueryFilter {
            field: "domain_code".to_string(),
            op: "eq".to_string(),
            value_json: valid.as_i16().to_string(),
        });
    }
    if let Some(sc) = args.severity_code {
        let valid = RuleSeverityCode::try_from(sc)?;
        filters.push(QueryFilter {
            field: "severity_code".to_string(),
            op: "eq".to_string(),
            value_json: valid.as_i16().to_string(),
        });
    }

    let rows = host.query_rows("aa_rules", &filters, limit)?;
    let rules: Vec<RuleRecord> = rows
        .into_iter()
        .filter_map(|v| serde_json::from_value::<RuleRecord>(v).ok())
        .collect();

    Ok(json!({
        "rules": rules,
        "count": rules.len(),
    }))
}
