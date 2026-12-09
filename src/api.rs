use crate::db::{Database, NewTask, TaskFilter, TaskPatch};
use crate::mcp::{self, JsonRpcRequest};
use crate::vault::Vault;
use axum::{
    extract::{Path, Query, State},
    http::StatusCode,
    response::{Html, IntoResponse},
    routing::{get, patch, post},
    Json, Router,
};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::HashMap;
use tower_http::cors::CorsLayer;

#[derive(Clone)]
pub struct AppState {
    pub db: Database,
    pub vault: Vault,
}

const INDEX_HTML: &str = include_str!("web/index.html");

pub fn router(state: AppState) -> Router {
    Router::new()
        .route("/", get(index_page))
        .route("/api/today", get(get_today))
        .route("/api/tasks", get(list_tasks).post(add_task))
        .route("/api/tasks/:id", patch(update_task))
        .route("/api/tasks/:id/complete", post(complete_task))
        .route("/api/timer/start", post(start_timer))
        .route("/api/timer/stop", post(stop_timer))
        .route("/api/checkin", post(log_checkin))
        .route("/api/projects", get(list_projects).post(upsert_project))
        .route("/api/notes/search", get(search_notes))
        .route("/api/notes/*path", get(read_note).put(write_note))
        .route("/mcp", post(mcp_http))
        .layer(CorsLayer::permissive())
        .with_state(state)
}

async fn index_page() -> Html<&'static str> {
    Html(INDEX_HTML)
}

fn err_resp(e: anyhow::Error) -> (StatusCode, Json<Value>) {
    (StatusCode::BAD_REQUEST, Json(json!({ "error": e.to_string() })))
}

async fn get_today(State(s): State<AppState>) -> impl IntoResponse {
    match s.db.get_today() {
        Ok(data) => (StatusCode::OK, Json(json!(data))),
        Err(e) => err_resp(e),
    }
}

async fn list_tasks(
    State(s): State<AppState>,
    Query(filter): Query<TaskFilter>,
) -> impl IntoResponse {
    match s.db.list_tasks(filter) {
        Ok(tasks) => (StatusCode::OK, Json(json!(tasks))),
        Err(e) => err_resp(e),
    }
}

async fn add_task(State(s): State<AppState>, Json(input): Json<NewTask>) -> impl IntoResponse {
    match s.db.add_task(input) {
        Ok(task) => (StatusCode::CREATED, Json(json!(task))),
        Err(e) => err_resp(e),
    }
}

async fn update_task(
    State(s): State<AppState>,
    Path(id): Path<i64>,
    Json(patch): Json<TaskPatch>,
) -> impl IntoResponse {
    match s.db.update_task(id, patch) {
        Ok(task) => (StatusCode::OK, Json(json!(task))),
        Err(e) => err_resp(e),
    }
}

async fn complete_task(State(s): State<AppState>, Path(id): Path<i64>) -> impl IntoResponse {
    match s.db.complete_task(id) {
        Ok(task) => (StatusCode::OK, Json(json!(task))),
        Err(e) => err_resp(e),
    }
}

#[derive(Deserialize)]
struct StartTimerBody {
    task_id: Option<i64>,
    label: Option<String>,
    pillar: Option<String>,
    notes: Option<String>,
}

async fn start_timer(
    State(s): State<AppState>,
    Json(body): Json<StartTimerBody>,
) -> impl IntoResponse {
    match s
        .db
        .start_timer(body.task_id, body.label, body.pillar, body.notes)
    {
        Ok((stopped, started)) => (
            StatusCode::OK,
            Json(json!({ "stopped_previous": stopped, "started": started })),
        ),
        Err(e) => err_resp(e),
    }
}

#[derive(Deserialize, Default)]
struct StopTimerBody {
    notes: Option<String>,
}

async fn stop_timer(
    State(s): State<AppState>,
    body: Option<Json<StopTimerBody>>,
) -> impl IntoResponse {
    let notes = body.and_then(|b| b.0.notes);
    match s.db.stop_timer(notes) {
        Ok(stopped) => (StatusCode::OK, Json(json!({ "stopped": stopped }))),
        Err(e) => err_resp(e),
    }
}

#[derive(Deserialize)]
struct CheckinBody {
    date: Option<String>,
    sleep_hours: Option<f64>,
    pillars: Option<HashMap<String, bool>>,
    reflection: Option<String>,
}

async fn log_checkin(
    State(s): State<AppState>,
    Json(body): Json<CheckinBody>,
) -> impl IntoResponse {
    match s
        .db
        .log_daily_checkin(body.date, body.sleep_hours, body.pillars, body.reflection)
    {
        Ok(c) => (StatusCode::OK, Json(json!(c))),
        Err(e) => err_resp(e),
    }
}

async fn list_projects(State(s): State<AppState>) -> impl IntoResponse {
    match s.db.list_projects() {
        Ok(p) => (StatusCode::OK, Json(json!(p))),
        Err(e) => err_resp(e),
    }
}

#[derive(Deserialize)]
struct ProjectBody {
    slug: String,
    name: String,
    status: Option<String>,
    pillar: Option<String>,
    summary: Option<String>,
}

async fn upsert_project(
    State(s): State<AppState>,
    Json(b): Json<ProjectBody>,
) -> impl IntoResponse {
    match s.db.upsert_project(
        &b.slug,
        &b.name,
        b.status.as_deref(),
        b.pillar.as_deref(),
        b.summary.as_deref(),
    ) {
        Ok(p) => (StatusCode::OK, Json(json!(p))),
        Err(e) => err_resp(e),
    }
}

#[derive(Deserialize)]
struct SearchQuery {
    q: Option<String>,
    limit: Option<usize>,
}

async fn search_notes(
    State(s): State<AppState>,
    Query(sq): Query<SearchQuery>,
) -> impl IntoResponse {
    let q = sq.q.unwrap_or_default();
    let limit = sq.limit.unwrap_or(15);
    match s.db.search_notes(&q, limit) {
        Ok(hits) => (StatusCode::OK, Json(json!(hits))),
        Err(e) => err_resp(e),
    }
}

async fn read_note(State(s): State<AppState>, Path(path): Path<String>) -> impl IntoResponse {
    match s.vault.read_note(&path) {
        Ok(note) => (StatusCode::OK, Json(json!(note))),
        Err(e) => err_resp(e),
    }
}

#[derive(Deserialize)]
struct WriteNoteBody {
    content: String,
}

async fn write_note(
    State(s): State<AppState>,
    Path(path): Path<String>,
    Json(body): Json<WriteNoteBody>,
) -> impl IntoResponse {
    match s.vault.write_note(&path, &body.content) {
        Ok(note) => {
            if let Err(e) = s.db.index_note(&note) {
                return err_resp(e);
            }
            (StatusCode::OK, Json(json!(note)))
        }
        Err(e) => err_resp(e),
    }
}

async fn mcp_http(State(s): State<AppState>, Json(req): Json<JsonRpcRequest>) -> impl IntoResponse {
    match mcp::handle_request(&s.db, &s.vault, req) {
        Some(resp) => (StatusCode::OK, Json(json!(resp))),
        None => (StatusCode::ACCEPTED, Json(json!({}))),
    }
}
