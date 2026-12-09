use crate::vault::NoteEntry;
use anyhow::{anyhow, Context, Result};
use chrono::{DateTime, Local, Utc};
use rusqlite::{params, Connection, OptionalExtension};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Project {
    pub id: i64,
    pub slug: String,
    pub name: String,
    pub status: String,
    pub pillar: Option<String>,
    pub summary: String,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Task {
    pub id: i64,
    pub title: String,
    pub status: String,
    pub priority: i64,
    pub project_id: Option<i64>,
    pub project_slug: Option<String>,
    pub pillar: Option<String>,
    pub time_budget_min: Option<i64>,
    pub due_date: Option<String>,
    pub notes: String,
    pub created_at: String,
    pub completed_at: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TimeLog {
    pub id: i64,
    pub task_id: Option<i64>,
    pub label: String,
    pub pillar: Option<String>,
    pub started_at: String,
    pub ended_at: Option<String>,
    pub duration_sec: Option<i64>,
    pub notes: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DailyCheckin {
    pub date: String,
    pub sleep_hours: Option<f64>,
    pub pillars: HashMap<String, bool>,
    pub reflection: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct NoteSearchHit {
    pub path: String,
    pub title: String,
    pub snippet: String,
    pub updated_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TodaySnapshot {
    pub date: String,
    pub active_timer: Option<TimeLog>,
    pub tasks: Vec<Task>,
    pub today_logs: Vec<TimeLog>,
    pub logged_minutes_by_pillar: HashMap<String, i64>,
    pub checkin: DailyCheckin,
}

#[derive(Debug, Default, Deserialize)]
pub struct NewTask {
    pub title: String,
    pub priority: Option<i64>,
    pub project_slug: Option<String>,
    pub pillar: Option<String>,
    pub time_budget_min: Option<i64>,
    pub due_date: Option<String>,
    pub notes: Option<String>,
    pub status: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
pub struct TaskPatch {
    pub title: Option<String>,
    pub status: Option<String>,
    pub priority: Option<i64>,
    pub project_slug: Option<String>,
    pub pillar: Option<String>,
    pub time_budget_min: Option<i64>,
    pub due_date: Option<String>,
    pub notes: Option<String>,
}

#[derive(Debug, Default, Deserialize)]
pub struct TaskFilter {
    pub status: Option<String>,
    pub pillar: Option<String>,
    pub project_slug: Option<String>,
    pub due_date: Option<String>,
}

#[derive(Clone)]
pub struct Database {
    conn: Arc<Mutex<Connection>>,
    #[allow(dead_code)]
    path: PathBuf,
}

impl Database {
    pub fn open(path: &Path) -> Result<Self> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let conn = Connection::open(path)
            .with_context(|| format!("Failed to open SQLite DB at {}", path.display()))?;
        conn.execute_batch(
            "PRAGMA journal_mode = WAL;
             PRAGMA foreign_keys = ON;
             PRAGMA busy_timeout = 5000;",
        )?;
        let db = Self {
            conn: Arc::new(Mutex::new(conn)),
            path: path.to_path_buf(),
        };
        db.migrate()?;
        Ok(db)
    }

    fn migrate(&self) -> Result<()> {
        let conn = self.conn.lock().unwrap();
        conn.execute_batch(
            "CREATE TABLE IF NOT EXISTS projects (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                slug        TEXT NOT NULL UNIQUE,
                name        TEXT NOT NULL,
                status      TEXT NOT NULL DEFAULT 'active',
                pillar      TEXT,
                summary     TEXT NOT NULL DEFAULT '',
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                title           TEXT NOT NULL,
                status          TEXT NOT NULL DEFAULT 'todo',
                priority        INTEGER NOT NULL DEFAULT 3,
                project_id      INTEGER REFERENCES projects(id) ON DELETE SET NULL,
                pillar          TEXT,
                time_budget_min INTEGER,
                due_date        TEXT,
                notes           TEXT NOT NULL DEFAULT '',
                created_at      TEXT NOT NULL,
                completed_at    TEXT
            );

            CREATE TABLE IF NOT EXISTS time_logs (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id      INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                label        TEXT NOT NULL,
                pillar       TEXT,
                started_at   TEXT NOT NULL,
                ended_at     TEXT,
                duration_sec INTEGER,
                notes        TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS daily_checkins (
                date         TEXT PRIMARY KEY,
                sleep_hours  REAL,
                pillars_json TEXT NOT NULL DEFAULT '{}',
                reflection   TEXT NOT NULL DEFAULT ''
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
                path UNINDEXED,
                title,
                body,
                updated_at UNINDEXED
            );",
        )?;
        Ok(())
    }

    pub fn upsert_project(
        &self,
        slug: &str,
        name: &str,
        status: Option<&str>,
        pillar: Option<&str>,
        summary: Option<&str>,
    ) -> Result<Project> {
        let now = Utc::now().to_rfc3339();
        let status = status.unwrap_or("active");
        let summary = summary.unwrap_or("");
        let conn = self.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO projects (slug, name, status, pillar, summary, created_at, updated_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?6)
             ON CONFLICT(slug) DO UPDATE SET
               name = excluded.name,
               status = excluded.status,
               pillar = COALESCE(excluded.pillar, projects.pillar),
               summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE projects.summary END,
               updated_at = excluded.updated_at",
            params![slug, name, status, pillar, summary, now],
        )?;
        let proj = conn.query_row(
            "SELECT id, slug, name, status, pillar, summary, created_at, updated_at
             FROM projects WHERE slug = ?1",
            params![slug],
            |r| {
                Ok(Project {
                    id: r.get(0)?,
                    slug: r.get(1)?,
                    name: r.get(2)?,
                    status: r.get(3)?,
                    pillar: r.get(4)?,
                    summary: r.get(5)?,
                    created_at: r.get(6)?,
                    updated_at: r.get(7)?,
                })
            },
        )?;
        Ok(proj)
    }

    pub fn list_projects(&self) -> Result<Vec<Project>> {
        let conn = self.conn.lock().unwrap();
        let mut stmt = conn.prepare(
            "SELECT id, slug, name, status, pillar, summary, created_at, updated_at
             FROM projects ORDER BY status ASC, updated_at DESC",
        )?;
        let rows = stmt
            .query_map([], |r| {
                Ok(Project {
                    id: r.get(0)?,
                    slug: r.get(1)?,
                    name: r.get(2)?,
                    status: r.get(3)?,
                    pillar: r.get(4)?,
                    summary: r.get(5)?,
                    created_at: r.get(6)?,
                    updated_at: r.get(7)?,
                })
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    fn project_id_by_slug(conn: &Connection, slug: &str) -> Result<Option<i64>> {
        let id = conn
            .query_row(
                "SELECT id FROM projects WHERE slug = ?1",
                params![slug],
                |r| r.get(0),
            )
            .optional()?;
        Ok(id)
    }

    pub fn add_task(&self, input: NewTask) -> Result<Task> {
        let now = Utc::now().to_rfc3339();
        let status = input.status.unwrap_or_else(|| "todo".to_string());
        let completed_at = if status == "done" {
            Some(now.clone())
        } else {
            None
        };
        let priority = input.priority.unwrap_or(3).clamp(1, 5);
        let notes = input.notes.unwrap_or_default();

        let conn = self.conn.lock().unwrap();
        let project_id = match input.project_slug.as_deref() {
            Some(s) if !s.trim().is_empty() => Self::project_id_by_slug(&conn, s.trim())?,
            _ => None,
        };

        conn.execute(
            "INSERT INTO tasks (title, status, priority, project_id, pillar, time_budget_min, due_date, notes, created_at, completed_at)
             VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
            params![
                input.title.trim(),
                status,
                priority,
                project_id,
                input.pillar,
                input.time_budget_min,
                input.due_date,
                notes,
                now,
                completed_at
            ],
        )?;
        let id = conn.last_insert_rowid();
        Self::get_task_locked(&conn, id)
    }

    fn get_task_locked(conn: &Connection, id: i64) -> Result<Task> {
        let task = conn
            .query_row(
                "SELECT t.id, t.title, t.status, t.priority, t.project_id, p.slug,
                        t.pillar, t.time_budget_min, t.due_date, t.notes, t.created_at, t.completed_at
                 FROM tasks t
                 LEFT JOIN projects p ON p.id = t.project_id
                 WHERE t.id = ?1",
                params![id],
                |r| {
                    Ok(Task {
                        id: r.get(0)?,
                        title: r.get(1)?,
                        status: r.get(2)?,
                        priority: r.get(3)?,
                        project_id: r.get(4)?,
                        project_slug: r.get(5)?,
                        pillar: r.get(6)?,
                        time_budget_min: r.get(7)?,
                        due_date: r.get(8)?,
                        notes: r.get(9)?,
                        created_at: r.get(10)?,
                        completed_at: r.get(11)?,
                    })
                },
            )
            .optional()?
            .ok_or_else(|| anyhow!("Task #{id} not found"))?;
        Ok(task)
    }

    pub fn list_tasks(&self, filter: TaskFilter) -> Result<Vec<Task>> {
        let conn = self.conn.lock().unwrap();
        let mut stmt = conn.prepare(
            "SELECT t.id, t.title, t.status, t.priority, t.project_id, p.slug,
                    t.pillar, t.time_budget_min, t.due_date, t.notes, t.created_at, t.completed_at
             FROM tasks t
             LEFT JOIN projects p ON p.id = t.project_id
             WHERE (?1 IS NULL OR t.status = ?1)
               AND (?2 IS NULL OR t.pillar = ?2)
               AND (?3 IS NULL OR p.slug = ?3)
               AND (?4 IS NULL OR t.due_date = ?4)
             ORDER BY
               CASE t.status WHEN 'doing' THEN 0 WHEN 'todo' THEN 1 WHEN 'done' THEN 2 ELSE 3 END,
               t.priority ASC,
               t.id ASC",
        )?;
        let rows = stmt
            .query_map(
                params![
                    filter.status,
                    filter.pillar,
                    filter.project_slug,
                    filter.due_date
                ],
                |r| {
                    Ok(Task {
                        id: r.get(0)?,
                        title: r.get(1)?,
                        status: r.get(2)?,
                        priority: r.get(3)?,
                        project_id: r.get(4)?,
                        project_slug: r.get(5)?,
                        pillar: r.get(6)?,
                        time_budget_min: r.get(7)?,
                        due_date: r.get(8)?,
                        notes: r.get(9)?,
                        created_at: r.get(10)?,
                        completed_at: r.get(11)?,
                    })
                },
            )?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(rows)
    }

    pub fn update_task(&self, id: i64, patch: TaskPatch) -> Result<Task> {
        let conn = self.conn.lock().unwrap();
        let existing = Self::get_task_locked(&conn, id)?;
        let title = patch.title.unwrap_or(existing.title);
        let status = patch.status.unwrap_or(existing.status.clone());
        let priority = patch.priority.unwrap_or(existing.priority).clamp(1, 5);
        let pillar = patch.pillar.or(existing.pillar);
        let time_budget_min = patch.time_budget_min.or(existing.time_budget_min);
        let due_date = patch.due_date.or(existing.due_date);
        let notes = patch.notes.unwrap_or(existing.notes);
        let project_id = match patch.project_slug.as_deref() {
            Some(s) if !s.trim().is_empty() => Self::project_id_by_slug(&conn, s.trim())?,
            _ => existing.project_id,
        };
        let completed_at = if status == "done" && existing.completed_at.is_none() {
            Some(Utc::now().to_rfc3339())
        } else if status != "done" {
            None
        } else {
            existing.completed_at
        };

        conn.execute(
            "UPDATE tasks
             SET title = ?1, status = ?2, priority = ?3, project_id = ?4,
                 pillar = ?5, time_budget_min = ?6, due_date = ?7, notes = ?8, completed_at = ?9
             WHERE id = ?10",
            params![
                title,
                status,
                priority,
                project_id,
                pillar,
                time_budget_min,
                due_date,
                notes,
                completed_at,
                id
            ],
        )?;
        Self::get_task_locked(&conn, id)
    }

    pub fn complete_task(&self, id: i64) -> Result<Task> {
        // Stop active timer if it belongs to this task
        {
            let conn = self.conn.lock().unwrap();
            let active_for_task: Option<(i64, String)> = conn
                .query_row(
                    "SELECT id, started_at FROM time_logs WHERE ended_at IS NULL AND task_id = ?1 LIMIT 1",
                    params![id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .optional()?;
            if let Some((log_id, started_at)) = active_for_task {
                let now = Utc::now();
                let dur = calc_duration_sec(&started_at, now);
                conn.execute(
                    "UPDATE time_logs SET ended_at = ?1, duration_sec = ?2 WHERE id = ?3",
                    params![now.to_rfc3339(), dur, log_id],
                )?;
            }
        }
        self.update_task(
            id,
            TaskPatch {
                status: Some("done".to_string()),
                ..Default::default()
            },
        )
    }

    pub fn start_timer(
        &self,
        task_id: Option<i64>,
        label: Option<String>,
        pillar: Option<String>,
        notes: Option<String>,
    ) -> Result<(Option<TimeLog>, TimeLog)> {
        let now = Utc::now();
        let now_str = now.to_rfc3339();
        let conn = self.conn.lock().unwrap();

        // Auto-stop any currently running timer so nothing gets left hanging
        let stopped = Self::stop_active_locked(&conn, now, None)?;

        let (resolved_label, resolved_pillar) = if let Some(tid) = task_id {
            let task = Self::get_task_locked(&conn, tid)?;
            if task.status == "todo" {
                conn.execute(
                    "UPDATE tasks SET status = 'doing' WHERE id = ?1",
                    params![tid],
                )?;
            }
            (
                label.unwrap_or(task.title),
                pillar.or(task.pillar),
            )
        } else {
            (
                label.unwrap_or_else(|| "Focus Session".to_string()),
                pillar,
            )
        };

        conn.execute(
            "INSERT INTO time_logs (task_id, label, pillar, started_at, ended_at, duration_sec, notes)
             VALUES (?1, ?2, ?3, ?4, NULL, NULL, ?5)",
            params![
                task_id,
                resolved_label,
                resolved_pillar,
                now_str,
                notes.unwrap_or_default()
            ],
        )?;
        let id = conn.last_insert_rowid();
        let started = Self::get_timelog_locked(&conn, id)?;
        Ok((stopped, started))
    }

    pub fn stop_timer(&self, notes: Option<String>) -> Result<Option<TimeLog>> {
        let now = Utc::now();
        let conn = self.conn.lock().unwrap();
        Self::stop_active_locked(&conn, now, notes)
    }

    fn stop_active_locked(
        conn: &Connection,
        now: DateTime<Utc>,
        extra_notes: Option<String>,
    ) -> Result<Option<TimeLog>> {
        let active: Option<(i64, String, String)> = conn
            .query_row(
                "SELECT id, started_at, notes FROM time_logs WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1",
                [],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;
        if let Some((id, started_at, existing_notes)) = active {
            let dur = calc_duration_sec(&started_at, now);
            let merged_notes = match extra_notes {
                Some(n) if !n.trim().is_empty() => {
                    if existing_notes.trim().is_empty() {
                        n
                    } else {
                        format!("{existing_notes}\n{n}")
                    }
                }
                _ => existing_notes,
            };
            conn.execute(
                "UPDATE time_logs SET ended_at = ?1, duration_sec = ?2, notes = ?3 WHERE id = ?4",
                params![now.to_rfc3339(), dur, merged_notes, id],
            )?;
            let updated = Self::get_timelog_locked(conn, id)?;
            Ok(Some(updated))
        } else {
            Ok(None)
        }
    }

    fn get_timelog_locked(conn: &Connection, id: i64) -> Result<TimeLog> {
        let log = conn.query_row(
            "SELECT id, task_id, label, pillar, started_at, ended_at, duration_sec, notes
             FROM time_logs WHERE id = ?1",
            params![id],
            |r| {
                Ok(TimeLog {
                    id: r.get(0)?,
                    task_id: r.get(1)?,
                    label: r.get(2)?,
                    pillar: r.get(3)?,
                    started_at: r.get(4)?,
                    ended_at: r.get(5)?,
                    duration_sec: r.get(6)?,
                    notes: r.get(7)?,
                })
            },
        )?;
        Ok(log)
    }

    pub fn log_daily_checkin(
        &self,
        date: Option<String>,
        sleep_hours: Option<f64>,
        pillars: Option<HashMap<String, bool>>,
        reflection: Option<String>,
    ) -> Result<DailyCheckin> {
        let date = date.unwrap_or_else(|| Local::now().format("%Y-%m-%d").to_string());
        let conn = self.conn.lock().unwrap();
        let existing = Self::get_checkin_locked(&conn, &date)?;

        let final_sleep = sleep_hours.or(existing.sleep_hours);
        let mut final_pillars = existing.pillars;
        if let Some(p) = pillars {
            for (k, v) in p {
                final_pillars.insert(k, v);
            }
        }
        let final_reflection = reflection.unwrap_or(existing.reflection);
        let pillars_json = serde_json::to_string(&final_pillars)?;

        conn.execute(
            "INSERT INTO daily_checkins (date, sleep_hours, pillars_json, reflection)
             VALUES (?1, ?2, ?3, ?4)
             ON CONFLICT(date) DO UPDATE SET
               sleep_hours = excluded.sleep_hours,
               pillars_json = excluded.pillars_json,
               reflection = excluded.reflection",
            params![date, final_sleep, pillars_json, final_reflection],
        )?;
        Self::get_checkin_locked(&conn, &date)
    }

    fn get_checkin_locked(conn: &Connection, date: &str) -> Result<DailyCheckin> {
        let row: Option<(Option<f64>, String, String)> = conn
            .query_row(
                "SELECT sleep_hours, pillars_json, reflection FROM daily_checkins WHERE date = ?1",
                params![date],
                |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
            )
            .optional()?;
        if let Some((sleep_hours, pillars_json, reflection)) = row {
            let pillars: HashMap<String, bool> =
                serde_json::from_str(&pillars_json).unwrap_or_default();
            Ok(DailyCheckin {
                date: date.to_string(),
                sleep_hours,
                pillars,
                reflection,
            })
        } else {
            Ok(DailyCheckin {
                date: date.to_string(),
                sleep_hours: None,
                pillars: HashMap::new(),
                reflection: String::new(),
            })
        }
    }

    pub fn get_today(&self) -> Result<TodaySnapshot> {
        let today = Local::now().format("%Y-%m-%d").to_string();
        let conn = self.conn.lock().unwrap();

        let active_timer = conn
            .query_row(
                "SELECT id, task_id, label, pillar, started_at, ended_at, duration_sec, notes
                 FROM time_logs WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1",
                [],
                |r| {
                    Ok(TimeLog {
                        id: r.get(0)?,
                        task_id: r.get(1)?,
                        label: r.get(2)?,
                        pillar: r.get(3)?,
                        started_at: r.get(4)?,
                        ended_at: r.get(5)?,
                        duration_sec: r.get(6)?,
                        notes: r.get(7)?,
                    })
                },
            )
            .optional()?;

        let mut task_stmt = conn.prepare(
            "SELECT t.id, t.title, t.status, t.priority, t.project_id, p.slug,
                    t.pillar, t.time_budget_min, t.due_date, t.notes, t.created_at, t.completed_at
             FROM tasks t
             LEFT JOIN projects p ON p.id = t.project_id
             WHERE t.status IN ('doing', 'todo') OR substr(COALESCE(t.completed_at, ''), 1, 10) = ?1
             ORDER BY
               CASE t.status WHEN 'doing' THEN 0 WHEN 'todo' THEN 1 ELSE 2 END,
               t.priority ASC,
               t.id ASC",
        )?;
        let tasks = task_stmt
            .query_map(params![today], |r| {
                Ok(Task {
                    id: r.get(0)?,
                    title: r.get(1)?,
                    status: r.get(2)?,
                    priority: r.get(3)?,
                    project_id: r.get(4)?,
                    project_slug: r.get(5)?,
                    pillar: r.get(6)?,
                    time_budget_min: r.get(7)?,
                    due_date: r.get(8)?,
                    notes: r.get(9)?,
                    created_at: r.get(10)?,
                    completed_at: r.get(11)?,
                })
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;

        let mut log_stmt = conn.prepare(
            "SELECT id, task_id, label, pillar, started_at, ended_at, duration_sec, notes
             FROM time_logs
             WHERE substr(started_at, 1, 10) = ?1 OR ended_at IS NULL
             ORDER BY started_at DESC",
        )?;
        let today_logs = log_stmt
            .query_map(params![today], |r| {
                Ok(TimeLog {
                    id: r.get(0)?,
                    task_id: r.get(1)?,
                    label: r.get(2)?,
                    pillar: r.get(3)?,
                    started_at: r.get(4)?,
                    ended_at: r.get(5)?,
                    duration_sec: r.get(6)?,
                    notes: r.get(7)?,
                })
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;

        let mut logged_minutes_by_pillar: HashMap<String, i64> = HashMap::new();
        for log in &today_logs {
            let secs = log.duration_sec.unwrap_or_else(|| {
                calc_duration_sec(&log.started_at, Utc::now())
            });
            let key = log
                .pillar
                .clone()
                .unwrap_or_else(|| "untagged".to_string());
            *logged_minutes_by_pillar.entry(key).or_insert(0) += secs / 60;
        }

        let checkin = Self::get_checkin_locked(&conn, &today)?;

        Ok(TodaySnapshot {
            date: today,
            active_timer,
            tasks,
            today_logs,
            logged_minutes_by_pillar,
            checkin,
        })
    }

    pub fn index_note(&self, note: &NoteEntry) -> Result<()> {
        let conn = self.conn.lock().unwrap();
        conn.execute("DELETE FROM notes_fts WHERE path = ?1", params![note.path])?;
        conn.execute(
            "INSERT INTO notes_fts (path, title, body, updated_at) VALUES (?1, ?2, ?3, ?4)",
            params![note.path, note.title, note.body, note.updated_at],
        )?;
        Ok(())
    }

    pub fn reindex_all(&self, notes: &[NoteEntry]) -> Result<usize> {
        let conn = self.conn.lock().unwrap();
        conn.execute("DELETE FROM notes_fts", [])?;
        for note in notes {
            conn.execute(
                "INSERT INTO notes_fts (path, title, body, updated_at) VALUES (?1, ?2, ?3, ?4)",
                params![note.path, note.title, note.body, note.updated_at],
            )?;
        }
        Ok(notes.len())
    }

    pub fn search_notes(&self, query: &str, limit: usize) -> Result<Vec<NoteSearchHit>> {
        let conn = self.conn.lock().unwrap();
        let trimmed = query.trim();
        if trimmed.is_empty() {
            let mut stmt = conn.prepare(
                "SELECT path, title, substr(body, 1, 180), updated_at
                 FROM notes_fts ORDER BY updated_at DESC LIMIT ?1",
            )?;
            let hits = stmt
                .query_map(params![limit as i64], |r| {
                    Ok(NoteSearchHit {
                        path: r.get(0)?,
                        title: r.get(1)?,
                        snippet: r.get(2)?,
                        updated_at: r.get(3)?,
                    })
                })?
                .collect::<std::result::Result<Vec<_>, _>>()?;
            return Ok(hits);
        }

        // Escape special FTS5 characters by quoting each whitespace token
        let fts_query = trimmed
            .split_whitespace()
            .map(|w| format!("\"{}\"*", w.replace('"', "")))
            .collect::<Vec<_>>()
            .join(" ");

        let mut stmt = conn.prepare(
            "SELECT path, title, snippet(notes_fts, 2, '[', ']', '...', 24), updated_at
             FROM notes_fts
             WHERE notes_fts MATCH ?1
             ORDER BY rank
             LIMIT ?2",
        )?;
        let hits = stmt
            .query_map(params![fts_query, limit as i64], |r| {
                Ok(NoteSearchHit {
                    path: r.get(0)?,
                    title: r.get(1)?,
                    snippet: r.get(2)?,
                    updated_at: r.get(3)?,
                })
            })?
            .collect::<std::result::Result<Vec<_>, _>>()?;
        Ok(hits)
    }

    pub fn task_count(&self) -> Result<i64> {
        let conn = self.conn.lock().unwrap();
        let count: i64 = conn.query_row("SELECT COUNT(*) FROM tasks", [], |r| r.get(0))?;
        Ok(count)
    }
}

fn calc_duration_sec(started_at: &str, ended_at: DateTime<Utc>) -> i64 {
    DateTime::parse_from_rfc3339(started_at)
        .map(|s| (ended_at - s.with_timezone(&Utc)).num_seconds().max(0))
        .unwrap_or(0)
}
