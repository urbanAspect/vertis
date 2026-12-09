use crate::db::{Database, NewTask, TaskFilter, TaskPatch};
use crate::vault::Vault;
use anyhow::Result;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::collections::HashMap;
use tokio::io::{self, AsyncBufReadExt, AsyncWriteExt, BufReader};

#[derive(Debug, Deserialize)]
pub struct JsonRpcRequest {
    #[allow(dead_code)]
    pub jsonrpc: Option<String>,
    pub id: Option<Value>,
    pub method: String,
    #[serde(default)]
    pub params: Value,
}

#[derive(Debug, Serialize)]
pub struct JsonRpcResponse {
    pub jsonrpc: &'static str,
    pub id: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<JsonRpcError>,
}

#[derive(Debug, Serialize)]
pub struct JsonRpcError {
    pub code: i64,
    pub message: String,
}

impl JsonRpcResponse {
    fn ok(id: Value, result: Value) -> Self {
        Self {
            jsonrpc: "2.0",
            id,
            result: Some(result),
            error: None,
        }
    }

    fn err(id: Value, code: i64, message: impl Into<String>) -> Self {
        Self {
            jsonrpc: "2.0",
            id,
            result: None,
            error: Some(JsonRpcError {
                code,
                message: message.into(),
            }),
        }
    }
}

pub fn handle_request(db: &Database, vault: &Vault, req: JsonRpcRequest) -> Option<JsonRpcResponse> {
    // Notifications have no `id` and expect no JSON-RPC response
    let id = req.id?;

    match req.method.as_str() {
        "initialize" => Some(JsonRpcResponse::ok(
            id,
            json!({
                "protocolVersion": "2025-03-26",
                "capabilities": {
                    "tools": {}
                },
                "serverInfo": {
                    "name": "vertis",
                    "version": env!("CARGO_PKG_VERSION")
                }
            }),
        )),
        "ping" => Some(JsonRpcResponse::ok(id, json!({}))),
        "tools/list" => Some(JsonRpcResponse::ok(id, json!({ "tools": tool_definitions() }))),
        "tools/call" => {
            let name = req
                .params
                .get("name")
                .and_then(|v| v.as_str())
                .unwrap_or("");
            let args = req
                .params
                .get("arguments")
                .cloned()
                .unwrap_or_else(|| json!({}));

            match dispatch_tool(db, vault, name, args) {
                Ok(val) => {
                    let text = serde_json::to_string_pretty(&val)
                        .unwrap_or_else(|_| val.to_string());
                    Some(JsonRpcResponse::ok(
                        id,
                        json!({
                            "content": [{ "type": "text", "text": text }]
                        }),
                    ))
                }
                Err(e) => Some(JsonRpcResponse::ok(
                    id,
                    json!({
                        "isError": true,
                        "content": [{ "type": "text", "text": format!("Error: {e}") }]
                    }),
                )),
            }
        }
        other => Some(JsonRpcResponse::err(
            id,
            -32601,
            format!("Method not found: {other}"),
        )),
    }
}

pub async fn run_stdio(db: Database, vault: Vault) -> Result<()> {
    let stdin = io::stdin();
    let mut stdout = io::stdout();
    let mut reader = BufReader::new(stdin).lines();

    while let Some(line) = reader.next_line().await? {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let resp = match serde_json::from_str::<JsonRpcRequest>(trimmed) {
            Ok(req) => handle_request(&db, &vault, req),
            Err(e) => Some(JsonRpcResponse::err(
                Value::Null,
                -32700,
                format!("Parse error: {e}"),
            )),
        };
        if let Some(r) = resp {
            let mut out = serde_json::to_string(&r)?;
            out.push('\n');
            stdout.write_all(out.as_bytes()).await?;
            stdout.flush().await?;
        }
    }
    Ok(())
}

fn dispatch_tool(db: &Database, vault: &Vault, name: &str, args: Value) -> Result<Value> {
    match name {
        "get_today" => Ok(serde_json::to_value(db.get_today()?)?),
        "list_tasks" => {
            let filter: TaskFilter = serde_json::from_value(args).unwrap_or_default();
            Ok(serde_json::to_value(db.list_tasks(filter)?)?)
        }
        "add_task" => {
            let input: NewTask = serde_json::from_value(args)?;
            Ok(serde_json::to_value(db.add_task(input)?)?)
        }
        "update_task" => {
            let id = args
                .get("id")
                .and_then(|v| v.as_i64())
                .ok_or_else(|| anyhow::anyhow!("Missing integer 'id'"))?;
            let patch: TaskPatch = serde_json::from_value(args)?;
            Ok(serde_json::to_value(db.update_task(id, patch)?)?)
        }
        "complete_task" => {
            let id = args
                .get("id")
                .and_then(|v| v.as_i64())
                .ok_or_else(|| anyhow::anyhow!("Missing integer 'id'"))?;
            Ok(serde_json::to_value(db.complete_task(id)?)?)
        }
        "start_timer" => {
            let task_id = args.get("task_id").and_then(|v| v.as_i64());
            let label = args.get("label").and_then(|v| v.as_str()).map(String::from);
            let pillar = args.get("pillar").and_then(|v| v.as_str()).map(String::from);
            let notes = args.get("notes").and_then(|v| v.as_str()).map(String::from);
            let (stopped, started) = db.start_timer(task_id, label, pillar, notes)?;
            Ok(json!({ "stopped_previous": stopped, "started": started }))
        }
        "stop_timer" => {
            let notes = args.get("notes").and_then(|v| v.as_str()).map(String::from);
            let stopped = db.stop_timer(notes)?;
            Ok(json!({ "stopped": stopped }))
        }
        "log_daily_checkin" => {
            let date = args.get("date").and_then(|v| v.as_str()).map(String::from);
            let sleep_hours = args.get("sleep_hours").and_then(|v| v.as_f64());
            let pillars: Option<HashMap<String, bool>> = args
                .get("pillars")
                .cloned()
                .and_then(|v| serde_json::from_value(v).ok());
            let reflection = args
                .get("reflection")
                .and_then(|v| v.as_str())
                .map(String::from);
            Ok(serde_json::to_value(
                db.log_daily_checkin(date, sleep_hours, pillars, reflection)?,
            )?)
        }
        "list_projects" => Ok(serde_json::to_value(db.list_projects()?)?),
        "upsert_project" => {
            let slug = args
                .get("slug")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow::anyhow!("Missing 'slug'"))?;
            let proj_name = args
                .get("name")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow::anyhow!("Missing 'name'"))?;
            let status = args.get("status").and_then(|v| v.as_str());
            let pillar = args.get("pillar").and_then(|v| v.as_str());
            let summary = args.get("summary").and_then(|v| v.as_str());
            Ok(serde_json::to_value(
                db.upsert_project(slug, proj_name, status, pillar, summary)?,
            )?)
        }
        "search_knowledge" => {
            let query = args.get("query").and_then(|v| v.as_str()).unwrap_or("");
            let limit = args
                .get("limit")
                .and_then(|v| v.as_u64())
                .unwrap_or(10) as usize;
            Ok(serde_json::to_value(db.search_notes(query, limit)?)?)
        }
        "read_note" => {
            let path = args
                .get("path")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow::anyhow!("Missing 'path'"))?;
            Ok(serde_json::to_value(vault.read_note(path)?)?)
        }
        "write_note" => {
            let path = args
                .get("path")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow::anyhow!("Missing 'path'"))?;
            let content = args
                .get("content")
                .and_then(|v| v.as_str())
                .ok_or_else(|| anyhow::anyhow!("Missing 'content'"))?;
            let entry = vault.write_note(path, content)?;
            db.index_note(&entry)?;
            Ok(serde_json::to_value(entry)?)
        }
        other => anyhow::bail!("Unknown tool: {other}"),
    }
}

fn tool_definitions() -> Value {
    json!([
        {
            "name": "get_today",
            "description": "Get today's full snapshot: open priority tasks, active running timer, today's logged time by pillar, and today's sleep/pillar check-in.",
            "inputSchema": { "type": "object", "properties": {} }
        },
        {
            "name": "list_tasks",
            "description": "List tasks filtered by status (todo|doing|done|dropped), pillar (money|body|soul|knowledge|network|admin), project_slug, or due_date (YYYY-MM-DD).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "status": { "type": "string" },
                    "pillar": { "type": "string" },
                    "project_slug": { "type": "string" },
                    "due_date": { "type": "string" }
                }
            }
        },
        {
            "name": "add_task",
            "description": "Add a new task with optional priority (1=highest..5=lowest), pillar, project_slug, time_budget_min (time-box in minutes), due_date, and notes.",
            "inputSchema": {
                "type": "object",
                "required": ["title"],
                "properties": {
                    "title": { "type": "string" },
                    "priority": { "type": "integer", "minimum": 1, "maximum": 5 },
                    "pillar": { "type": "string", "enum": ["money", "body", "soul", "knowledge", "network", "admin"] },
                    "project_slug": { "type": "string" },
                    "time_budget_min": { "type": "integer" },
                    "due_date": { "type": "string" },
                    "notes": { "type": "string" }
                }
            }
        },
        {
            "name": "update_task",
            "description": "Update an existing task's title, status, priority, pillar, project_slug, time_budget_min, due_date, or notes.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": { "type": "integer" },
                    "title": { "type": "string" },
                    "status": { "type": "string", "enum": ["todo", "doing", "done", "dropped"] },
                    "priority": { "type": "integer", "minimum": 1, "maximum": 5 },
                    "pillar": { "type": "string" },
                    "project_slug": { "type": "string" },
                    "time_budget_min": { "type": "integer" },
                    "due_date": { "type": "string" },
                    "notes": { "type": "string" }
                }
            }
        },
        {
            "name": "complete_task",
            "description": "Mark a task as done and automatically stop its active timer if running.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": { "id": { "type": "integer" } }
            }
        },
        {
            "name": "start_timer",
            "description": "Start a live time-log timer for a task_id or freeform label + pillar. Automatically stops any currently running timer.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "task_id": { "type": "integer" },
                    "label": { "type": "string" },
                    "pillar": { "type": "string" },
                    "notes": { "type": "string" }
                }
            }
        },
        {
            "name": "stop_timer",
            "description": "Stop the currently running timer and record elapsed duration.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "notes": { "type": "string" }
                }
            }
        },
        {
            "name": "log_daily_checkin",
            "description": "Log sleep_hours, daily pillar completions (money, body, soul, knowledge, network), and reflection for a date (defaults to today).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "date": { "type": "string" },
                    "sleep_hours": { "type": "number" },
                    "pillars": { "type": "object", "additionalProperties": { "type": "boolean" } },
                    "reflection": { "type": "string" }
                }
            }
        },
        {
            "name": "list_projects",
            "description": "List all projects in Zora.",
            "inputSchema": { "type": "object", "properties": {} }
        },
        {
            "name": "upsert_project",
            "description": "Create or update a project by slug.",
            "inputSchema": {
                "type": "object",
                "required": ["slug", "name"],
                "properties": {
                    "slug": { "type": "string" },
                    "name": { "type": "string" },
                    "status": { "type": "string", "enum": ["active", "paused", "done", "idea"] },
                    "pillar": { "type": "string" },
                    "summary": { "type": "string" }
                }
            }
        },
        {
            "name": "search_knowledge",
            "description": "Full-text FTS5 search across all Markdown notes in Zora's vault. Pass an empty query to list recent notes.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": { "type": "string" },
                    "limit": { "type": "integer" }
                }
            }
        },
        {
            "name": "read_note",
            "description": "Read a Markdown note from Zora's vault by relative path (e.g., 'projects/solar-lead-gen.md').",
            "inputSchema": {
                "type": "object",
                "required": ["path"],
                "properties": { "path": { "type": "string" } }
            }
        },
        {
            "name": "write_note",
            "description": "Create or overwrite a Markdown note in Zora's vault and immediately update the FTS5 search index.",
            "inputSchema": {
                "type": "object",
                "required": ["path", "content"],
                "properties": {
                    "path": { "type": "string" },
                    "content": { "type": "string" }
                }
            }
        }
    ])
}
