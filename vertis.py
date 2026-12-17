#!/usr/bin/env python3
"""Vertis — Local-first Personal System Runtime powering Verus (central database) for Zora.

Architecture:
- Zora:   AI wrapper & administrator interface
- Vertis: System/runtime server (MCP + REST API + dashboard)
- Verus:  Central SQLite (WAL + FTS5) + Markdown vault (`data/verus.db` + `vault/`)

100% schema- and protocol-compatible with the Rust codebase in `src/`.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

VERSION = "0.1.0"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def local_today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def load_calendar_ids(data_dir: Path | None = None) -> dict[str, str]:
    """Resolve Google Calendar IDs from env vars or gitignored data/calendars.json."""
    cals = {
        "personal": "primary",
        "delo": "primary",
        "aktivnosti": "primary",
        "exams": "primary",
    }
    candidates = [data_dir / "calendars.json"] if data_dir else [Path(__file__).resolve().parent / "data" / "calendars.json"]
    for cfg in candidates:
        if cfg.exists():
            try:
                loaded = json.loads(cfg.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    for k in cals:
                        if loaded.get(k):
                            cals[k] = str(loaded[k]).strip()
                    break
            except Exception:
                pass
    env_map = {
        "personal": "VERTIS_CAL_PERSONAL",
        "delo": "VERTIS_CAL_DELO",
        "aktivnosti": "VERTIS_CAL_AKTIVNOSTI",
        "exams": "VERTIS_CAL_EXAMS",
    }
    for k, env_name in env_map.items():
        val = os.environ.get(env_name, "").strip()
        if val:
            cals[k] = val
    return cals


def calc_duration_sec(started_at: str, ended_dt: datetime) -> int:
    try:
        dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((ended_dt - dt).total_seconds()))
    except Exception:
        return 0


class Vault:
    def __init__(self, root: Path):
        self.root = root.resolve()
        for sub in ("projects", "knowledge", "system"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)

    def resolve_safe(self, rel_path: str) -> tuple[str, Path]:
        cleaned = rel_path.strip().lstrip("/\\")
        if not cleaned:
            raise ValueError("Note path cannot be empty")
        parts = [p for p in Path(cleaned).parts if p not in ("", ".")]
        if not parts or any(p == ".." or ":" in p for p in parts):
            raise ValueError(f"Invalid note path (path traversal rejected): {rel_path}")
        rel = "/".join(parts)
        if not rel.endswith(".md"):
            rel += ".md"
        full = (self.root / rel).resolve()
        if not str(full).startswith(str(self.root)):
            raise ValueError(f"Invalid note path (outside vault): {rel_path}")
        return rel, full

    @staticmethod
    def _extract_title(rel_path: str, body: str) -> str:
        for line in body.splitlines():
            s = line.strip()
            if s.startswith("# "):
                h = s[2:].strip()
                if h:
                    return h
        return Path(rel_path).stem

    @staticmethod
    def _mtime_iso(path: Path) -> str:
        try:
            ts = path.stat().st_mtime
            return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
        except OSError:
            return utc_now_iso()

    def read_note(self, rel_path: str) -> dict[str, Any]:
        rel, full = self.resolve_safe(rel_path)
        if not full.exists():
            raise FileNotFoundError(f"Note not found: {rel}")
        body = full.read_text(encoding="utf-8")
        return {
            "path": rel,
            "title": self._extract_title(rel, body),
            "body": body,
            "updated_at": self._mtime_iso(full),
        }

    def write_note(self, rel_path: str, content: str) -> dict[str, Any]:
        rel, full = self.resolve_safe(rel_path)
        full.parent.mkdir(parents=True, exist_ok=True)
        full.write_text(content, encoding="utf-8")
        return {
            "path": rel,
            "title": self._extract_title(rel, content),
            "body": content,
            "updated_at": utc_now_iso(),
        }

    def scan_all(self) -> list[dict[str, Any]]:
        notes: list[dict[str, Any]] = []
        for p in sorted(self.root.rglob("*.md")):
            if any(part.startswith(".") for part in p.relative_to(self.root).parts):
                continue
            rel = p.relative_to(self.root).as_posix()
            try:
                body = p.read_text(encoding="utf-8")
            except OSError:
                continue
            notes.append(
                {
                    "path": rel,
                    "title": self._extract_title(rel, body),
                    "body": body,
                    "updated_at": self._mtime_iso(p),
                }
            )
        return notes


class Database:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = db_path
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            """
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;
            PRAGMA busy_timeout = 5000;
            """
        )
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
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

                CREATE TABLE IF NOT EXISTS exercises (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    slug         TEXT NOT NULL UNIQUE,
                    name         TEXT NOT NULL,
                    category     TEXT NOT NULL, -- morning_stretch | rehab | strength | cardio
                    target_area  TEXT NOT NULL, -- full_body | legs | back | shoulders | elbow_wrist | hips
                    duration_min INTEGER NOT NULL DEFAULT 2,
                    instructions TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS exercise_feedback (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    exercise_id  INTEGER NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
                    rating       INTEGER NOT NULL, -- 1..5
                    sore_area    TEXT,
                    notes        TEXT NOT NULL DEFAULT '',
                    created_at   TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schedule_experiments (
                    id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    date            TEXT NOT NULL,
                    experiment_type TEXT NOT NULL, -- workout_slot | focus_block
                    variant         TEXT NOT NULL, -- morning | afternoon | evening
                    rating          INTEGER NOT NULL, -- 1..5
                    notes           TEXT NOT NULL DEFAULT '',
                    created_at      TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS calendar_blocks (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    date          TEXT NOT NULL,
                    event_id      TEXT,
                    calendar_name TEXT NOT NULL,
                    calendar_id   TEXT NOT NULL,
                    task_id       INTEGER REFERENCES tasks(id) ON DELETE SET NULL,
                    title         TEXT NOT NULL,
                    kind          TEXT NOT NULL,
                    start_hhmm    TEXT NOT NULL,
                    end_hhmm      TEXT NOT NULL,
                    synced        INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS weather_overrides (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    condition   TEXT NOT NULL,
                    is_wet      INTEGER NOT NULL DEFAULT 1,
                    ground_wet  INTEGER NOT NULL DEFAULT 1,
                    notes       TEXT NOT NULL DEFAULT '',
                    created_at  TEXT NOT NULL,
                    expires_at  TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pending_messages (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id       TEXT NOT NULL,
                    user_text     TEXT,
                    audio_b64     TEXT,
                    audio_mime    TEXT NOT NULL DEFAULT 'audio/ogg',
                    attempts      INTEGER NOT NULL DEFAULT 1,
                    next_retry_at TEXT NOT NULL,
                    last_error    TEXT NOT NULL DEFAULT '',
                    status        TEXT NOT NULL DEFAULT 'pending', -- pending | done | failed
                    created_at    TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS ticktick_meta (
                    task_id       TEXT PRIMARY KEY,
                    estimated_min INTEGER,
                    pillar        TEXT,
                    triage_reason TEXT NOT NULL DEFAULT '',
                    updated_at    TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(
                    path UNINDEXED,
                    title,
                    body,
                    updated_at UNINDEXED
                );
                """
            )
            # Safe additive column for overrun accountability on existing DBs
            cols = {
                r["name"]
                for r in self.conn.execute("PRAGMA table_info(time_logs)").fetchall()
            }
            if "overrun_reason" not in cols:
                self.conn.execute(
                    "ALTER TABLE time_logs ADD COLUMN overrun_reason TEXT NOT NULL DEFAULT ''"
                )
            self.conn.commit()
        self.seed_default_exercises()

    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def upsert_project(
        self,
        slug: str,
        name: str,
        status: str | None = None,
        pillar: str | None = None,
        summary: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        status = status or "active"
        summary = summary or ""
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO projects (slug, name, status, pillar, summary, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                  name = excluded.name,
                  status = excluded.status,
                  pillar = COALESCE(excluded.pillar, projects.pillar),
                  summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE projects.summary END,
                  updated_at = excluded.updated_at
                """,
                (slug, name, status, pillar, summary, now, now),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM projects WHERE slug = ?", (slug,)
            ).fetchone()
            return dict(row)

    def list_projects(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM projects ORDER BY status ASC, updated_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def _project_id(self, slug: str | None) -> int | None:
        if not slug or not slug.strip():
            return None
        row = self.conn.execute(
            "SELECT id FROM projects WHERE slug = ?", (slug.strip(),)
        ).fetchone()
        return int(row["id"]) if row else None

    def _get_task_locked(self, task_id: int) -> dict[str, Any]:
        row = self.conn.execute(
            """
            SELECT t.id, t.title, t.status, t.priority, t.project_id,
                   p.slug AS project_slug, t.pillar, t.time_budget_min,
                   t.due_date, t.notes, t.created_at, t.completed_at
            FROM tasks t
            LEFT JOIN projects p ON p.id = t.project_id
            WHERE t.id = ?
            """,
            (task_id,),
        ).fetchone()
        if not row:
            raise ValueError(f"Task #{task_id} not found")
        return dict(row)

    def add_task(self, data: dict[str, Any]) -> dict[str, Any]:
        title = str(data.get("title", "")).strip()
        if not title:
            raise ValueError("Task title cannot be empty")
        now = utc_now_iso()
        status = data.get("status") or "todo"
        completed_at = now if status == "done" else None
        priority = max(1, min(5, int(data.get("priority") or 3)))
        pillar = data.get("pillar") or None
        time_budget_min = data.get("time_budget_min")
        due_date = data.get("due_date") or None
        notes = data.get("notes") or ""

        with self._lock:
            project_id = self._project_id(data.get("project_slug"))
            cur = self.conn.execute(
                """
                INSERT INTO tasks (title, status, priority, project_id, pillar,
                                   time_budget_min, due_date, notes, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    title,
                    status,
                    priority,
                    project_id,
                    pillar,
                    time_budget_min,
                    due_date,
                    notes,
                    now,
                    completed_at,
                ),
            )
            self.conn.commit()
            return self._get_task_locked(int(cur.lastrowid))

    def list_tasks(self, flt: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        flt = flt or {}
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT t.id, t.title, t.status, t.priority, t.project_id,
                       p.slug AS project_slug, t.pillar, t.time_budget_min,
                       t.due_date, t.notes, t.created_at, t.completed_at
                FROM tasks t
                LEFT JOIN projects p ON p.id = t.project_id
                WHERE (? IS NULL OR t.status = ?)
                  AND (? IS NULL OR t.pillar = ?)
                  AND (? IS NULL OR p.slug = ?)
                  AND (? IS NULL OR t.due_date = ?)
                ORDER BY
                  CASE t.status WHEN 'doing' THEN 0 WHEN 'todo' THEN 1 WHEN 'done' THEN 2 ELSE 3 END,
                  t.priority ASC,
                  t.id ASC
                """,
                (
                    flt.get("status"),
                    flt.get("status"),
                    flt.get("pillar"),
                    flt.get("pillar"),
                    flt.get("project_slug"),
                    flt.get("project_slug"),
                    flt.get("due_date"),
                    flt.get("due_date"),
                ),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_task(self, task_id: int, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            existing = self._get_task_locked(task_id)
            title = patch.get("title") or existing["title"]
            status = patch.get("status") or existing["status"]
            priority = max(1, min(5, int(patch.get("priority") or existing["priority"])))
            pillar = patch["pillar"] if "pillar" in patch else existing["pillar"]
            time_budget_min = (
                patch["time_budget_min"]
                if "time_budget_min" in patch
                else existing["time_budget_min"]
            )
            due_date = patch["due_date"] if "due_date" in patch else existing["due_date"]
            notes = patch["notes"] if "notes" in patch and patch["notes"] is not None else existing["notes"]
            project_id = (
                self._project_id(patch["project_slug"])
                if patch.get("project_slug")
                else existing["project_id"]
            )
            if status == "done" and not existing["completed_at"]:
                completed_at = utc_now_iso()
            elif status != "done":
                completed_at = None
            else:
                completed_at = existing["completed_at"]

            self.conn.execute(
                """
                UPDATE tasks
                SET title = ?, status = ?, priority = ?, project_id = ?,
                    pillar = ?, time_budget_min = ?, due_date = ?, notes = ?, completed_at = ?
                WHERE id = ?
                """,
                (
                    title,
                    status,
                    priority,
                    project_id,
                    pillar,
                    time_budget_min,
                    due_date,
                    notes,
                    completed_at,
                    task_id,
                ),
            )
            self.conn.commit()
            return self._get_task_locked(task_id)

    def complete_task(self, task_id: int) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT id, started_at FROM time_logs WHERE ended_at IS NULL AND task_id = ? LIMIT 1",
                (task_id,),
            ).fetchone()
            if row:
                now = datetime.now(timezone.utc)
                dur = calc_duration_sec(row["started_at"], now)
                self.conn.execute(
                    "UPDATE time_logs SET ended_at = ?, duration_sec = ? WHERE id = ?",
                    (now.isoformat(), dur, row["id"]),
                )
                self.conn.commit()
        return self.update_task(task_id, {"status": "done"})

    def delete_task(self, task_id: int) -> dict[str, Any]:
        with self._lock:
            existing = self._get_task_locked(task_id)
            self.conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            self.conn.commit()
            return existing

    def _stop_active_locked(self, now: datetime, extra_notes: str | None = None) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM time_logs WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        dur = calc_duration_sec(row["started_at"], now)
        merged_notes = row["notes"] or ""
        if extra_notes and extra_notes.strip():
            merged_notes = f"{merged_notes}\n{extra_notes}".strip() if merged_notes else extra_notes.strip()
        self.conn.execute(
            "UPDATE time_logs SET ended_at = ?, duration_sec = ?, notes = ? WHERE id = ?",
            (now.isoformat(), dur, merged_notes, row["id"]),
        )
        updated = self.conn.execute(
            "SELECT * FROM time_logs WHERE id = ?", (row["id"],)
        ).fetchone()
        return dict(updated)

    def start_timer(
        self,
        task_id: int | None = None,
        label: str | None = None,
        pillar: str | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        with self._lock:
            stopped = self._stop_active_locked(now, None)
            if task_id is not None:
                task = self._get_task_locked(int(task_id))
                if task["status"] == "todo":
                    self.conn.execute(
                        "UPDATE tasks SET status = 'doing' WHERE id = ?", (task_id,)
                    )
                resolved_label = label or task["title"]
                resolved_pillar = pillar or task["pillar"]
            else:
                resolved_label = label or "Focus Session"
                resolved_pillar = pillar

            cur = self.conn.execute(
                """
                INSERT INTO time_logs (task_id, label, pillar, started_at, ended_at, duration_sec, notes)
                VALUES (?, ?, ?, ?, NULL, NULL, ?)
                """,
                (task_id, resolved_label, resolved_pillar, now.isoformat(), notes or ""),
            )
            self.conn.commit()
            started = dict(
                self.conn.execute(
                    "SELECT * FROM time_logs WHERE id = ?", (int(cur.lastrowid),)
                ).fetchone()
            )
            return {"stopped_previous": stopped, "started": started}

    def stop_timer(self, notes: str | None = None) -> dict[str, Any]:
        now = datetime.now(timezone.utc)
        with self._lock:
            stopped = self._stop_active_locked(now, notes)
            self.conn.commit()
            return {"stopped": stopped}

    def _get_checkin_locked(self, date_str: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT sleep_hours, pillars_json, reflection FROM daily_checkins WHERE date = ?",
            (date_str,),
        ).fetchone()
        if not row:
            return {
                "date": date_str,
                "sleep_hours": None,
                "pillars": {},
                "reflection": "",
            }
        try:
            pillars = json.loads(row["pillars_json"])
        except Exception:
            pillars = {}
        return {
            "date": date_str,
            "sleep_hours": row["sleep_hours"],
            "pillars": pillars,
            "reflection": row["reflection"],
        }

    def log_daily_checkin(
        self,
        date_str: str | None = None,
        sleep_hours: float | None = None,
        pillars: dict[str, bool] | None = None,
        reflection: str | None = None,
    ) -> dict[str, Any]:
        date_str = date_str or local_today_str()
        with self._lock:
            existing = self._get_checkin_locked(date_str)
            final_sleep = sleep_hours if sleep_hours is not None else existing["sleep_hours"]
            final_pillars = dict(existing["pillars"])
            if pillars:
                for k, v in pillars.items():
                    final_pillars[k] = bool(v)
            final_reflection = reflection if reflection is not None else existing["reflection"]
            self.conn.execute(
                """
                INSERT INTO daily_checkins (date, sleep_hours, pillars_json, reflection)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(date) DO UPDATE SET
                  sleep_hours = excluded.sleep_hours,
                  pillars_json = excluded.pillars_json,
                  reflection = excluded.reflection
                """,
                (date_str, final_sleep, json.dumps(final_pillars), final_reflection),
            )
            self.conn.commit()
            return self._get_checkin_locked(date_str)

    def get_today(self) -> dict[str, Any]:
        today = local_today_str()
        now = datetime.now(timezone.utc)

        def _local_hhmm(iso_s: str | None) -> str | None:
            if not iso_s:
                return None
            try:
                return datetime.fromisoformat(iso_s.replace("Z", "+00:00")).astimezone().strftime("%H:%M")
            except Exception:
                return None

        with self._lock:
            active_row = self.conn.execute(
                "SELECT * FROM time_logs WHERE ended_at IS NULL ORDER BY id DESC LIMIT 1"
            ).fetchone()
            active_timer = dict(active_row) if active_row else None
            if active_timer:
                active_timer["started_local_hhmm"] = _local_hhmm(active_timer.get("started_at"))
                active_timer["elapsed_min"] = calc_duration_sec(active_timer["started_at"], now) // 60

            task_rows = self.conn.execute(
                """
                SELECT t.id, t.title, t.status, t.priority, t.project_id,
                       p.slug AS project_slug, t.pillar, t.time_budget_min,
                       t.due_date, t.notes, t.created_at, t.completed_at
                FROM tasks t
                LEFT JOIN projects p ON p.id = t.project_id
                WHERE t.status IN ('doing', 'todo') OR substr(COALESCE(t.completed_at, ''), 1, 10) = ?
                ORDER BY
                  CASE t.status WHEN 'doing' THEN 0 WHEN 'todo' THEN 1 ELSE 2 END,
                  t.priority ASC,
                  t.id ASC
                """,
                (today,),
            ).fetchall()
            tasks = [dict(r) for r in task_rows]

            log_rows = self.conn.execute(
                """
                SELECT * FROM time_logs
                WHERE substr(started_at, 1, 10) = ? OR ended_at IS NULL
                ORDER BY started_at DESC
                """,
                (today,),
            ).fetchall()
            today_logs = []
            by_pillar: dict[str, int] = {}
            for r in log_rows:
                log = dict(r)
                secs = (
                    int(log["duration_sec"])
                    if log["duration_sec"] is not None
                    else calc_duration_sec(log["started_at"], now)
                )
                log["started_local_hhmm"] = _local_hhmm(log.get("started_at"))
                log["ended_local_hhmm"] = _local_hhmm(log.get("ended_at"))
                log["elapsed_min"] = secs // 60
                today_logs.append(log)
                key = log["pillar"] or "untagged"
                by_pillar[key] = by_pillar.get(key, 0) + (secs // 60)

            block_rows = self.conn.execute(
                "SELECT * FROM calendar_blocks WHERE date = ? ORDER BY start_hhmm ASC, id ASC",
                (today,),
            ).fetchall()
            pending_cnt = int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM pending_messages WHERE status = 'pending'"
                ).fetchone()[0]
            )

            checkin = self._get_checkin_locked(today)
            return {
                "date": today,
                "active_timer": active_timer,
                "tasks": tasks,
                "today_logs": today_logs,
                "logged_minutes_by_pillar": by_pillar,
                "calendar_blocks": [dict(r) for r in block_rows],
                "pending_messages_count": pending_cnt,
                "checkin": checkin,
            }

    def index_note(self, note: dict[str, Any]) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM notes_fts WHERE path = ?", (note["path"],))
            self.conn.execute(
                "INSERT INTO notes_fts (path, title, body, updated_at) VALUES (?, ?, ?, ?)",
                (note["path"], note["title"], note["body"], note["updated_at"]),
            )
            self.conn.commit()

    def reindex_all(self, notes: list[dict[str, Any]]) -> int:
        with self._lock:
            self.conn.execute("DELETE FROM notes_fts")
            for n in notes:
                self.conn.execute(
                    "INSERT INTO notes_fts (path, title, body, updated_at) VALUES (?, ?, ?, ?)",
                    (n["path"], n["title"], n["body"], n["updated_at"]),
                )
            self.conn.commit()
            return len(notes)

    def search_notes(self, query: str, limit: int = 15) -> list[dict[str, Any]]:
        trimmed = query.strip()
        with self._lock:
            if not trimmed:
                rows = self.conn.execute(
                    """
                    SELECT path, title, substr(body, 1, 180) AS snippet, updated_at
                    FROM notes_fts ORDER BY updated_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
                return [dict(r) for r in rows]

            fts_q = " ".join(
                f'"{w.replace(chr(34), "")}"*' for w in trimmed.split() if w.strip()
            )
            rows = self.conn.execute(
                """
                SELECT path, title, snippet(notes_fts, 2, '[', ']', '...', 24) AS snippet, updated_at
                FROM notes_fts
                WHERE notes_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (fts_q, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def task_count(self) -> int:
        with self._lock:
            row = self.conn.execute("SELECT COUNT(*) AS c FROM tasks").fetchone()
            return int(row["c"])

    def seed_default_exercises(self) -> None:
        catalog = [
            (
                "elbow-eccentric-lower",
                "Right Golfer's Elbow Eccentric Wrist Lower (≤2kg, 90°, left-hand return)",
                "rehab",
                "elbow_wrist",
                2,
                "Rest right forearm on bench/thigh at 90°, lower ≤2kg dumbbell slowly for 3–4s, assist lift back up with left hand. 2x12–15.",
            ),
            (
                "pinky-flexor-stretch",
                "Forearm Flexor & Pinky Tendon Wall/Desk Stretch",
                "morning_stretch",
                "elbow_wrist",
                1,
                "Extend arm palm-up or fingertips on edge of desk, gently peel pinky & ring finger back until mild stretch. Hold 2x30s.",
            ),
            (
                "worlds-greatest-stretch",
                "World's Greatest Stretch + Thoracic Twist",
                "morning_stretch",
                "full_body",
                2,
                "Deep lunge, drop elbow toward instep, then rotate chest toward sky. 4 slow reps per side.",
            ),
            (
                "cat-cow-reach",
                "Cat-Cow + Thread-the-Needle",
                "morning_stretch",
                "back",
                2,
                "6 slow cat-cows followed by 4 thoracic thread-the-needle rotations each side.",
            ),
            (
                "hip-90-90",
                "90/90 Seated Hip Switches",
                "morning_stretch",
                "hips",
                2,
                "Sit with both knees at 90°, tall spine, smoothly rotate knees side to side without forcing pain. 8 slow switches.",
            ),
            (
                "supine-hamstring-floss",
                "Supine Hamstring Nerve/Tendon Floss",
                "morning_stretch",
                "legs",
                2,
                "Lie on back, hold behind thigh at 90°, slowly extend and flex knee/ankle 10 reps per leg. Great when legs feel beat up.",
            ),
            (
                "calf-wall-stretch",
                "Bent-Knee & Straight-Knee Calf Wall Stretch",
                "morning_stretch",
                "legs",
                2,
                "30s straight-knee (gastroc) + 30s bent-knee (soleus) per leg against a wall.",
            ),
            (
                "couch-quad-hip-stretch",
                "Half-Kneeling Hip Flexor & Quad Opener",
                "morning_stretch",
                "legs",
                2,
                "Half-kneeling squeeze glute gently and lean forward 2x30s/side to undo desk sitting and running tightness.",
            ),
            (
                "band-pull-apart-dislocate",
                "Light Band Pull-Aparts & Shoulder Dislocates",
                "morning_stretch",
                "shoulders",
                2,
                "5kg band: 12 slow chest-level pull-aparts + 8 wide overhead pass-throughs.",
            ),
            (
                "child-pose-lat-reach",
                "Child's Pose Side Lat & Lower-Back Release",
                "morning_stretch",
                "back",
                2,
                "Walk hands right then left in child's pose, 30s deep breathing per side.",
            ),
        ]
        with self._lock:
            for slug, name, cat, area, dur, instr in catalog:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO exercises (slug, name, category, target_area, duration_min, instructions)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (slug, name, cat, area, dur, instr),
                )
            self.conn.commit()

    @staticmethod
    def _normalize_area(raw: str | None) -> str | None:
        if not raw:
            return None
        s = raw.strip().lower()
        mapping = {
            "leg": "legs",
            "legs": "legs",
            "hamstring": "legs",
            "hamstrings": "legs",
            "quad": "legs",
            "quads": "legs",
            "calf": "legs",
            "calves": "legs",
            "hip": "hips",
            "hips": "hips",
            "glute": "hips",
            "back": "back",
            "spine": "back",
            "lumbar": "back",
            "shoulder": "shoulders",
            "shoulders": "shoulders",
            "neck": "shoulders",
            "elbow": "elbow_wrist",
            "wrist": "elbow_wrist",
            "arm": "elbow_wrist",
            "pinky": "elbow_wrist",
            "forearm": "elbow_wrist",
            "elbow_wrist": "elbow_wrist",
            "full_body": "full_body",
        }
        return mapping.get(s, s)

    def get_morning_stretch(
        self, sore_area: str | None = None, limit: int = 4, exclude_ids: set[int] | None = None
    ) -> dict[str, Any]:
        area = self._normalize_area(sore_area)
        exclude_ids = exclude_ids or set()
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT e.*,
                       COALESCE(AVG(f.rating), 3.5) AS avg_rating,
                       (SELECT f2.rating FROM exercise_feedback f2
                        WHERE f2.exercise_id = e.id
                        ORDER BY f2.id DESC LIMIT 1) AS last_rating
                FROM exercises e
                LEFT JOIN exercise_feedback f ON f.exercise_id = e.id
                GROUP BY e.id
                """
            ).fetchall()

        items = [dict(r) for r in rows if r["id"] not in exclude_ids]
        # Avoid recently disliked moves (last_rating <= 2) unless pool is too small
        preferred = [x for x in items if x["last_rating"] is None or x["last_rating"] > 2]
        pool = preferred if len(preferred) >= limit else items

        def sort_key(x: dict[str, Any]) -> tuple[int, int, float, int]:
            area_match = 1 if (area and x["target_area"] == area) else 0
            # Secondary bonus for leg/hip overlap when legs are sore
            adj_match = 1 if (area == "legs" and x["target_area"] == "hips") else 0
            return (area_match, adj_match, float(x["avg_rating"]), -x["id"])

        pool.sort(key=sort_key, reverse=True)
        chosen: list[dict[str, Any]] = []
        used_ids: set[int] = set()

        if area:
            for x in pool:
                if x["target_area"] == area or (area == "legs" and x["target_area"] == "hips"):
                    chosen.append(x)
                    used_ids.add(x["id"])
                    if len(chosen) >= limit:
                        break
        else:
            # Default balanced wake-up: 1 elbow_wrist, 1 full_body, 1 legs/hips, 1 back/shoulders
            for want in ("full_body", "elbow_wrist", "legs", "back", "hips", "shoulders"):
                match = next((x for x in pool if x["target_area"] == want and x["id"] not in used_ids), None)
                if match:
                    chosen.append(match)
                    used_ids.add(match["id"])
                if len(chosen) >= limit:
                    break

        for x in pool:
            if len(chosen) >= limit:
                break
            if x["id"] not in used_ids:
                chosen.append(x)
                used_ids.add(x["id"])

        total_min = sum(int(x["duration_min"]) for x in chosen)
        return {
            "sore_area": area,
            "total_minutes": total_min,
            "exercises": chosen,
        }

    def rate_exercise(
        self,
        exercise_ref: int | str,
        rating: int,
        sore_area: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        rating = max(1, min(5, int(rating)))
        norm_sore = self._normalize_area(sore_area)
        now = utc_now_iso()
        with self._lock:
            if isinstance(exercise_ref, int) or str(exercise_ref).isdigit():
                row = self.conn.execute(
                    "SELECT * FROM exercises WHERE id = ?", (int(exercise_ref),)
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT * FROM exercises WHERE slug = ?", (str(exercise_ref).strip(),)
                ).fetchone()
            if not row:
                raise ValueError(f"Exercise '{exercise_ref}' not found")
            ex = dict(row)
            self.conn.execute(
                """
                INSERT INTO exercise_feedback (exercise_id, rating, sore_area, notes, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (ex["id"], rating, norm_sore, notes, now),
            )
            self.conn.commit()

        swaps: list[dict[str, Any]] = []
        if rating <= 2 or norm_sore:
            target = norm_sore or ex["target_area"]
            alt = self.get_morning_stretch(
                sore_area=target, limit=3, exclude_ids={ex["id"]}
            )
            swaps = alt["exercises"]
        return {
            "rated": ex["name"],
            "exercise_id": ex["id"],
            "rating": rating,
            "sore_area": norm_sore,
            "suggested_swaps": swaps,
        }

    def log_experiment(
        self,
        experiment_type: str,
        variant: str,
        rating: int,
        notes: str = "",
        date_str: str | None = None,
    ) -> dict[str, Any]:
        date_str = date_str or local_today_str()
        rating = max(1, min(5, int(rating)))
        now = utc_now_iso()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO schedule_experiments (date, experiment_type, variant, rating, notes, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (date_str, experiment_type.strip().lower(), variant.strip().lower(), rating, notes, now),
            )
            self.conn.commit()
        return self.get_experiments(experiment_type)

    def get_experiments(self, experiment_type: str | None = None) -> dict[str, Any]:
        with self._lock:
            if experiment_type:
                rows = self.conn.execute(
                    "SELECT * FROM schedule_experiments WHERE experiment_type = ? ORDER BY id DESC",
                    (experiment_type.strip().lower(),),
                ).fetchall()
                summary_rows = self.conn.execute(
                    """
                    SELECT variant, COUNT(*) AS trials, ROUND(AVG(rating), 2) AS avg_rating
                    FROM schedule_experiments
                    WHERE experiment_type = ?
                    GROUP BY variant ORDER BY avg_rating DESC, trials DESC
                    """,
                    (experiment_type.strip().lower(),),
                ).fetchall()
            else:
                rows = self.conn.execute(
                    "SELECT * FROM schedule_experiments ORDER BY id DESC LIMIT 30"
                ).fetchall()
                summary_rows = self.conn.execute(
                    """
                    SELECT experiment_type || ':' || variant AS variant,
                           COUNT(*) AS trials, ROUND(AVG(rating), 2) AS avg_rating
                    FROM schedule_experiments
                    GROUP BY experiment_type, variant ORDER BY avg_rating DESC
                    """
                ).fetchall()
        return {
            "summary": [dict(r) for r in summary_rows],
            "recent": [dict(r) for r in rows[:10]],
        }

    def log_weather_override(
        self,
        condition: str,
        is_wet: bool = True,
        ground_wet: bool | None = None,
        duration_minutes: int = 90,
        notes: str = "",
    ) -> dict[str, Any]:
        now_dt = datetime.now(timezone.utc)
        ttl_min = max(10, min(int(duration_minutes or 90), 720))
        exp_dt = now_dt + timedelta(minutes=ttl_min)
        g_wet = bool(is_wet if ground_wet is None else ground_wet)
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO weather_overrides (condition, is_wet, ground_wet, notes, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    condition.strip() or ("Drizzle" if is_wet else "Dry"),
                    1 if is_wet else 0,
                    1 if g_wet else 0,
                    notes,
                    now_dt.isoformat(),
                    exp_dt.isoformat(),
                ),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM weather_overrides WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return {
                "id": row["id"],
                "condition": row["condition"],
                "is_wet": bool(row["is_wet"]),
                "ground_wet": bool(row["ground_wet"]),
                "notes": row["notes"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
            }

    def get_active_weather_override(self) -> dict[str, Any] | None:
        now_iso = utc_now_iso()
        with self._lock:
            row = self.conn.execute(
                """
                SELECT * FROM weather_overrides
                WHERE expires_at > ?
                ORDER BY id DESC LIMIT 1
                """,
                (now_iso,),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row["id"],
                "condition": row["condition"],
                "is_wet": bool(row["is_wet"]),
                "ground_wet": bool(row["ground_wet"]),
                "notes": row["notes"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
            }

    def enqueue_pending_message(
        self,
        chat_id: str,
        user_text: str | None = None,
        audio_b64: str | None = None,
        audio_mime: str = "audio/ogg",
        last_error: str = "",
        retry_delay_sec: int = 15,
    ) -> dict[str, Any]:
        now_dt = datetime.now(timezone.utc)
        next_dt = now_dt + timedelta(seconds=max(0, int(retry_delay_sec)))
        with self._lock:
            cur = self.conn.execute(
                """
                INSERT INTO pending_messages
                  (chat_id, user_text, audio_b64, audio_mime, attempts, next_retry_at, last_error, status, created_at)
                VALUES (?, ?, ?, ?, 1, ?, ?, 'pending', ?)
                """,
                (
                    str(chat_id),
                    user_text,
                    audio_b64,
                    audio_mime,
                    next_dt.isoformat(),
                    str(last_error)[:400],
                    now_dt.isoformat(),
                ),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM pending_messages WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def list_due_pending_messages(self) -> list[dict[str, Any]]:
        now_iso = utc_now_iso()
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT * FROM pending_messages
                WHERE status = 'pending' AND next_retry_at <= ?
                ORDER BY id ASC
                """,
                (now_iso,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_pending_done(self, msg_id: int) -> None:
        with self._lock:
            self.conn.execute(
                "UPDATE pending_messages SET status = 'done' WHERE id = ?",
                (msg_id,),
            )
            self.conn.commit()

    def reschedule_pending_message(
        self,
        msg_id: int,
        last_error: str,
        max_attempts: int = 20,
    ) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM pending_messages WHERE id = ?", (msg_id,)
            ).fetchone()
            if not row:
                raise ValueError(f"Pending message #{msg_id} not found")
            next_attempt = int(row["attempts"]) + 1
            if next_attempt > max_attempts:
                self.conn.execute(
                    "UPDATE pending_messages SET status = 'failed', attempts = ?, last_error = ? WHERE id = ?",
                    (next_attempt, str(last_error)[:400], msg_id),
                )
            else:
                delay = min(120, 10 + next_attempt * 10)
                next_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat()
                self.conn.execute(
                    """
                    UPDATE pending_messages
                    SET attempts = ?, next_retry_at = ?, last_error = ?
                    WHERE id = ?
                    """,
                    (next_attempt, next_at, str(last_error)[:400], msg_id),
                )
            self.conn.commit()
            updated = self.conn.execute(
                "SELECT * FROM pending_messages WHERE id = ?", (msg_id,)
            ).fetchone()
            return dict(updated)

    def upsert_ticktick_meta(
        self,
        task_id: str,
        estimated_min: int | None = None,
        pillar: str | None = None,
        triage_reason: str | None = None,
    ) -> dict[str, Any]:
        tid = str(task_id).strip()
        if not tid:
            raise ValueError("task_id cannot be empty")
        now = utc_now_iso()
        with self._lock:
            existing = self.conn.execute(
                "SELECT * FROM ticktick_meta WHERE task_id = ?", (tid,)
            ).fetchone()
            ex = dict(existing) if existing else {}
            final_est = int(estimated_min) if estimated_min is not None else ex.get("estimated_min")
            final_pillar = pillar if pillar is not None else ex.get("pillar")
            final_reason = (
                triage_reason.strip()
                if triage_reason is not None and triage_reason.strip()
                else ex.get("triage_reason", "")
            )
            self.conn.execute(
                """
                INSERT INTO ticktick_meta (task_id, estimated_min, pillar, triage_reason, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                  estimated_min = excluded.estimated_min,
                  pillar = excluded.pillar,
                  triage_reason = excluded.triage_reason,
                  updated_at = excluded.updated_at
                """,
                (tid, final_est, final_pillar, final_reason, now),
            )
            self.conn.commit()
            row = self.conn.execute(
                "SELECT * FROM ticktick_meta WHERE task_id = ?", (tid,)
            ).fetchone()
            return dict(row)

    def get_all_ticktick_meta(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            rows = self.conn.execute("SELECT * FROM ticktick_meta").fetchall()
            return {str(r["task_id"]): dict(r) for r in rows}

    def log_overrun_reason(self, time_log_id: int, reason: str) -> dict[str, Any]:
        with self._lock:
            row = self.conn.execute(
                "SELECT * FROM time_logs WHERE id = ?", (time_log_id,)
            ).fetchone()
            if not row:
                raise ValueError(f"Time log #{time_log_id} not found")
            self.conn.execute(
                "UPDATE time_logs SET overrun_reason = ? WHERE id = ?",
                (reason.strip(), time_log_id),
            )
            self.conn.commit()
            updated = self.conn.execute(
                "SELECT * FROM time_logs WHERE id = ?", (time_log_id,)
            ).fetchone()
            return dict(updated)

    def get_accountability_report(self) -> dict[str, Any]:
        with self._lock:
            rows = self.conn.execute(
                """
                SELECT l.id AS log_id, l.task_id, l.label, l.started_at, l.ended_at,
                       l.duration_sec, l.overrun_reason, t.time_budget_min
                FROM time_logs l
                LEFT JOIN tasks t ON t.id = l.task_id
                WHERE l.ended_at IS NOT NULL
                ORDER BY l.id DESC LIMIT 30
                """
            ).fetchall()

        overruns = []
        ratios = []
        for r in rows:
            actual_min = round((r["duration_sec"] or 0) / 60.0, 1)
            budget = r["time_budget_min"]
            if budget and budget > 0:
                ratios.append(actual_min / float(budget))
                if actual_min > budget:
                    overruns.append(
                        {
                            "log_id": r["log_id"],
                            "task_id": r["task_id"],
                            "label": r["label"],
                            "budget_min": budget,
                            "actual_min": actual_min,
                            "overrun_min": round(actual_min - budget, 1),
                            "reason": r["overrun_reason"],
                        }
                    )

        avg_ratio = round(sum(ratios) / len(ratios), 2) if ratios else None
        unexplained = [o for o in overruns if not o["reason"]]
        if unexplained:
            o = unexplained[0]
            callout = (
                f"You budgeted {o['budget_min']}m for '{o['label']}' and took {o['actual_min']}m "
                f"(+{o['overrun_min']}m over). Tell me why it dragged so we tighten tomorrow."
            )
        elif overruns:
            callout = f"Your estimates run at {avg_ratio}x actual. Cut scope earlier inside the box."
        elif ratios:
            callout = f"Clean pacing ({avg_ratio}x of budget). Push for tighter turnarounds next week."
        else:
            callout = "Zero time-logs recorded yet. Start a timer on Priority #1—don't guess where the day went."

        return {
            "total_completed_logs": len(rows),
            "avg_actual_to_budget_ratio": avg_ratio,
            "overruns": overruns,
            "unexplained_overruns": len(unexplained),
            "zora_callout": callout,
        }

    def get_calendar_blocks(self, date_str: str | None = None) -> list[dict[str, Any]]:
        date_str = date_str or local_today_str()
        with self._lock:
            rows = self.conn.execute(
                "SELECT * FROM calendar_blocks WHERE date = ? ORDER BY start_hhmm ASC, id ASC",
                (date_str,),
            ).fetchall()
            return [dict(r) for r in rows]

    def replace_calendar_blocks(self, date_str: str, blocks: list[dict[str, Any]]) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM calendar_blocks WHERE date = ?", (date_str,))
            for b in blocks:
                self.conn.execute(
                    """
                    INSERT INTO calendar_blocks
                    (date, event_id, calendar_name, calendar_id, task_id, title, kind, start_hhmm, end_hhmm, synced)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        date_str,
                        b.get("event_id"),
                        b["calendar"],
                        b["calendar_id"],
                        b.get("task_id"),
                        b["title"],
                        b["kind"],
                        b["start"],
                        b["end"],
                        1 if b.get("event_id") else 0,
                    ),
                )
            self.conn.commit()

    def plan_day(
        self,
        weather: dict[str, Any] | None = None,
        now_hhmm: str | None = None,
        busy_slots: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        """Build a live, workout-anchored, busy-slot-aware multi-calendar schedule from Verus state."""
        weather = weather or {}
        temp_c = weather.get("temp_c")
        rain_prob = weather.get("rain_prob", 0) or 0
        wind_kmh = weather.get("wind_kmh", 0) or 0
        sunset_hhmm = weather.get("sunset_hhmm") or "16:10"

        def to_min(hhmm: str) -> int:
            h, m = hhmm.split(":")
            return int(h) * 60 + int(m)

        def to_hhmm(mins: int) -> str:
            mins = max(0, min(23 * 60 + 55, mins))
            return f"{mins // 60:02d}:{mins % 60:02d}"

        now_local = datetime.now()
        if now_hhmm:
            cur_min = to_min(now_hhmm)
        else:
            raw_m = now_local.hour * 60 + now_local.minute
            cur_min = ((raw_m + 4) // 5) * 5

        today = local_today_str()
        snap = self.get_today()
        active_timer = snap.get("active_timer")
        body_done_today = bool(snap["checkin"].get("pillars", {}).get("body"))

        sunset_min = to_min(sunset_hhmm)
        is_wet_now = bool(weather.get("is_wet"))
        dry_for_run = (not is_wet_now) and rain_prob < 55 and wind_kmh < 35
        busy_ranges = sorted(
            [(to_min(s), to_min(e)) for s, e in (busy_slots or []) if s < e]
        )

        def advance_past_busy(start_m: int, dur_m: int) -> int:
            cand = start_m
            for bs, be in busy_ranges:
                if cand < be and (cand + dur_m) > bs:
                    cand = be + 5
            return cand

        exp = self.get_experiments("workout_slot")
        best_slot = exp["summary"][0]["variant"] if exp["summary"] else "afternoon"

        doing = self.list_tasks({"status": "doing"})
        todo = self.list_tasks({"status": "todo"})
        ordered_tasks = doing + todo

        cal_ids = load_calendar_ids(None if str(self.db_path) == ":memory:" else self.db_path.parent)

        def cal_for(pillar: str | None) -> dict[str, str]:
            key = (pillar or "admin").lower()
            cal_map = {
                "body": ("Personal", cal_ids["personal"]),
                "money": ("Delo", cal_ids["delo"]),
                "admin": ("Delo", cal_ids["delo"]),
                "network": ("Delo", cal_ids["delo"]),
                "knowledge": ("Aktivnosti", cal_ids["aktivnosti"]),
                "soul": ("Aktivnosti", cal_ids["aktivnosti"]),
            }
            name, cid = cal_map.get(key, cal_map["admin"])
            return {"calendar": name, "calendar_id": cid}

        blocks: list[dict[str, Any]] = []
        cursor = max(cur_min, 7 * 60 + 30)
        personal_id = cal_ids["personal"]

        def add_block(
            title: str,
            mins: int,
            cal_name: str,
            cal_id: str,
            kind: str,
            task_id: int | None = None,
            pinned_start_min: int | None = None,
        ):
            nonlocal cursor
            s = pinned_start_min if pinned_start_min is not None else advance_past_busy(cursor, mins)
            e = s + mins
            blocks.append(
                {
                    "start": to_hhmm(s),
                    "end": to_hhmm(e),
                    "duration_min": mins,
                    "title": title,
                    "calendar": cal_name,
                    "calendar_id": cal_id,
                    "kind": kind,
                    "task_id": task_id,
                }
            )
            cursor = max(cursor, e + 10)

        # Pin currently active running timer first so downstream tasks auto-slide if overrunning
        active_task_id = active_timer.get("task_id") if active_timer else None
        if active_timer:
            try:
                st_dt = datetime.fromisoformat(active_timer["started_at"].replace("Z", "+00:00")).astimezone()
                start_m = max(cur_min - 180, st_dt.hour * 60 + st_dt.minute)
            except Exception:
                start_m = cur_min
            elapsed_m = calc_duration_sec(active_timer["started_at"], datetime.now(timezone.utc)) // 60
            active_task = next((t for t in ordered_tasks if t["id"] == active_task_id), None)
            budget = int((active_task or {}).get("time_budget_min") or 45)
            c = cal_for((active_task or {}).get("pillar") or active_timer.get("pillar"))
            label = f"{active_task['title']} (#{active_task['id']})" if active_task else active_timer["label"]
            if elapsed_m < budget and (start_m + budget) > cur_min:
                planned_end = start_m + budget
                dur = max(10, planned_end - start_m)
                add_block(label, dur, c["calendar"], c["calendar_id"], "work", active_task_id, pinned_start_min=start_m)
            else:
                add_block(f"{label} (Overrun wrap-up)", 20, c["calendar"], c["calendar_id"], "work", active_task_id, pinned_start_min=cur_min)
            if active_task_id:
                ordered_tasks = [t for t in ordered_tasks if t["id"] != active_task_id]

        # Morning wake-up stretch + breakfast if early
        if cursor < 10 * 60 and not active_timer:
            add_block("Morning Wake-Up Stretch + Right Elbow Rehab", 5, "Personal", personal_id, "stretch")
            add_block("Breakfast (Protein Anchor)", 25, "Personal", personal_id, "meal")

        daylight_left_min = sunset_min - cursor
        run_block_placed = False
        work_tasks = [t for t in ordered_tasks if (t.get("pillar") or "admin") in ("admin", "money", "network")]
        act_tasks = [t for t in ordered_tasks if (t.get("pillar") or "") in ("knowledge", "soul")]

        # Place Priority #1 work block before run only if enough daylight remains after it
        if work_tasks and not active_timer:
            t0 = work_tasks[0]
            dur0 = int(t0.get("time_budget_min") or 45)
            if body_done_today or not (dry_for_run and daylight_left_min <= dur0 + 60):
                work_tasks.pop(0)
                c = cal_for(t0.get("pillar"))
                add_block(f"{t0['title']} (#{t0['id']})", dur0, c["calendar"], c["calendar_id"], "work", t0["id"])

        # Workout slot (skip if body pillar already marked complete today)
        if not body_done_today:
            if dry_for_run and advance_past_busy(cursor, 45) + 45 <= sunset_min:
                if cursor < 12 * 60 + 15 and best_slot != "morning":
                    if work_tasks:
                        t1 = work_tasks.pop(0)
                        dur1 = int(t1.get("time_budget_min") or 45)
                        c = cal_for(t1.get("pillar"))
                        add_block(f"{t1['title']} (#{t1['id']})", dur1, c["calendar"], c["calendar_id"], "work", t1["id"])
                    if cursor < 13 * 60:
                        cursor = max(cursor, 12 * 60 + 30)
                        add_block("Lunch (Whole-Food + Protein Anchor)", 35, "Personal", personal_id, "meal")
                        cursor = max(cursor, 13 * 60 + 45)
                if advance_past_busy(cursor, 45) + 45 <= sunset_min:
                    add_block("5–6 km Slow Recovery Run + 10m Stretch & Elbow Rehab", 45, "Personal", personal_id, "workout")
                    run_block_placed = True

            if not run_block_placed:
                if cursor <= 14 * 60 + 30 and not any(b["kind"] == "meal" and "Lunch" in b["title"] for b in blocks):
                    add_block("Lunch (Whole-Food + Protein Anchor)", 35, "Personal", personal_id, "meal")
                add_block("Indoor Strength + Right Elbow Rehab & Stretch", 45, "Personal", personal_id, "workout")

        if run_block_placed and 12 * 60 <= cursor <= 16 * 60 and not any(b["kind"] == "meal" and "Lunch" in b["title"] for b in blocks):
            add_block("Late Lunch / Post-Run Protein Meal", 35, "Personal", personal_id, "meal")

        # Fill remaining afternoon/evening capacity with highest-priority work & reading
        for t in work_tasks[:3]:
            if cursor >= 18 * 60 + 45:
                break
            dur = int(t.get("time_budget_min") or 45)
            c = cal_for(t.get("pillar"))
            add_block(f"{t['title']} (#{t['id']})", dur, c["calendar"], c["calendar_id"], "work", t["id"])

        for t_act in act_tasks[:2]:
            if cursor >= 19 * 60 + 30:
                break
            dur_a = int(t_act.get("time_budget_min") or 40)
            c = cal_for(t_act.get("pillar"))
            add_block(f"{t_act['title']} (#{t_act['id']})", dur_a, c["calendar"], c["calendar_id"], "activity", t_act["id"])

        cursor = max(cursor, 19 * 60)
        if cursor <= 21 * 60:
            add_block("Supper + Tomorrow Prep", 30, "Personal", personal_id, "meal")

        return {
            "date": today,
            "now_hhmm": to_hhmm(cur_min),
            "weather_summary": {
                "temp_c": temp_c,
                "rain_prob": rain_prob,
                "wind_kmh": wind_kmh,
                "is_wet": is_wet_now,
                "ground_wet": bool(weather.get("ground_wet", is_wet_now)),
                "condition": weather.get("condition") or "",
                "sunset": sunset_hhmm,
                "outdoor_run_window": dry_for_run and run_block_placed,
            },
            "experiment_best_workout_slot": best_slot,
            "blocks": blocks,
        }


MCP_TOOLS = [
    {
        "name": "get_today",
        "description": "Get today's full snapshot: open priority tasks, active running timer, today's logged time by pillar, and today's sleep/pillar check-in.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_tasks",
        "description": "List tasks filtered by status (todo|doing|done|dropped), pillar (money|body|soul|knowledge|network|admin), project_slug, or due_date (YYYY-MM-DD).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string"},
                "pillar": {"type": "string"},
                "project_slug": {"type": "string"},
                "due_date": {"type": "string"},
            },
        },
    },
    {
        "name": "add_task",
        "description": "Add a new task with optional priority (1=highest..5=lowest), pillar, project_slug, time_budget_min (time-box in minutes), due_date, and notes.",
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {
                "title": {"type": "string"},
                "priority": {"type": "integer", "minimum": 1, "maximum": 5},
                "pillar": {"type": "string", "enum": ["money", "body", "soul", "knowledge", "network", "admin"]},
                "project_slug": {"type": "string"},
                "time_budget_min": {"type": "integer"},
                "due_date": {"type": "string"},
                "notes": {"type": "string"},
            },
        },
    },
    {
        "name": "update_task",
        "description": "Update an existing task's title, status, priority, pillar, project_slug, time_budget_min, due_date, or notes.",
        "inputSchema": {
            "type": "object",
            "required": ["id"],
            "properties": {
                "id": {"type": "integer"},
                "title": {"type": "string"},
                "status": {"type": "string", "enum": ["todo", "doing", "done", "dropped"]},
                "priority": {"type": "integer", "minimum": 1, "maximum": 5},
                "pillar": {"type": "string"},
                "project_slug": {"type": "string"},
                "time_budget_min": {"type": "integer"},
                "due_date": {"type": "string"},
                "notes": {"type": "string"},
            },
        },
    },
    {
        "name": "complete_task",
        "description": "Mark a task as done and automatically stop its active timer if running.",
        "inputSchema": {
            "type": "object",
            "required": ["id"],
            "properties": {"id": {"type": "integer"}},
        },
    },
    {
        "name": "start_timer",
        "description": "Start a live time-log timer for a task_id or freeform label + pillar. Automatically stops any currently running timer.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "label": {"type": "string"},
                "pillar": {"type": "string"},
                "notes": {"type": "string"},
            },
        },
    },
    {
        "name": "stop_timer",
        "description": "Stop the currently running timer and record elapsed duration.",
        "inputSchema": {
            "type": "object",
            "properties": {"notes": {"type": "string"}},
        },
    },
    {
        "name": "log_daily_checkin",
        "description": "Log sleep_hours, daily pillar completions (money, body, soul, knowledge, network), and reflection for a date (defaults to today).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string"},
                "sleep_hours": {"type": "number"},
                "pillars": {
                    "type": "object",
                    "properties": {
                        "money": {"type": "boolean"},
                        "body": {"type": "boolean"},
                        "soul": {"type": "boolean"},
                        "knowledge": {"type": "boolean"},
                        "network": {"type": "boolean"},
                    },
                },
                "reflection": {"type": "string"},
            },
        },
    },
    {
        "name": "list_projects",
        "description": "List all projects in Zora.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "upsert_project",
        "description": "Create or update a project by slug.",
        "inputSchema": {
            "type": "object",
            "required": ["slug", "name"],
            "properties": {
                "slug": {"type": "string"},
                "name": {"type": "string"},
                "status": {"type": "string", "enum": ["active", "paused", "done", "idea"]},
                "pillar": {"type": "string"},
                "summary": {"type": "string"},
            },
        },
    },
    {
        "name": "search_knowledge",
        "description": "Full-text FTS5 search across all Markdown notes in Zora's vault. Pass an empty query to list recent notes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "read_note",
        "description": "Read a Markdown note from Zora's vault by relative path (e.g., 'projects/solar-lead-gen.md').",
        "inputSchema": {
            "type": "object",
            "required": ["path"],
            "properties": {"path": {"type": "string"}},
        },
    },
    {
        "name": "write_note",
        "description": "Create or overwrite a Markdown note in Zora's vault and immediately update the FTS5 search index.",
        "inputSchema": {
            "type": "object",
            "required": ["path", "content"],
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
        },
    },
    {
        "name": "get_morning_stretch",
        "description": "Get an adaptive quick morning stretch sequence (3-5 min), tailored to sore areas and past ratings.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "sore_area": {"type": "string", "description": "Optional sore body area (legs, hips, back, shoulders, elbow, pinky)."},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "rate_exercise",
        "description": "Rate an exercise or stretch (1-5) and optionally report a sore area to immediately get adaptive swap suggestions.",
        "inputSchema": {
            "type": "object",
            "required": ["exercise_ref", "rating"],
            "properties": {
                "exercise_ref": {"type": "string", "description": "Exercise ID (e.g. '1') or slug"},
                "rating": {"type": "integer", "minimum": 1, "maximum": 5},
                "sore_area": {"type": "string"},
                "notes": {"type": "string"},
            },
        },
    },
    {
        "name": "log_experiment",
        "description": "Log a daily schedule experiment (e.g., workout_slot = morning|afternoon|evening) with a 1-5 score so Zora learns your optimal day.",
        "inputSchema": {
            "type": "object",
            "required": ["experiment_type", "variant", "rating"],
            "properties": {
                "experiment_type": {"type": "string"},
                "variant": {"type": "string"},
                "rating": {"type": "integer", "minimum": 1, "maximum": 5},
                "notes": {"type": "string"},
                "date": {"type": "string"},
            },
        },
    },
    {
        "name": "get_accountability_report",
        "description": "Compare predicted time budgets vs. actual logged minutes, list overruns, and get Zora's Donna-calibrated accountability check.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "log_overrun_reason",
        "description": "Record why a time-logged block exceeded its budget.",
        "inputSchema": {
            "type": "object",
            "required": ["time_log_id", "reason"],
            "properties": {
                "time_log_id": {"type": "integer"},
                "reason": {"type": "string"},
            },
        },
    },
    {
        "name": "plan_day",
        "description": "Generate a workout-anchored, daylight-aware multi-calendar schedule (Personal, Delo, Aktivnosti) from current tasks and weather.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "temp_c": {"type": "number"},
                "rain_prob": {"type": "integer"},
                "wind_kmh": {"type": "number"},
                "sunset_hhmm": {"type": "string"},
                "now_hhmm": {"type": "string"},
            },
        },
    },
    {
        "name": "lookup_transit",
        "description": "Look up live Slovenske zeleznice (train), Arriva, and Marprom bus connections in Slovenia (supports home, Orehova vas, Maribor rail/AP, FERI, or any stop/address).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_place": {"type": "string", "description": "Origin address, preset ('home', 'orehova vas', 'maribor rail', 'feri'), or stop name"},
                "to_place": {"type": "string", "description": "Destination address, preset ('feri', 'maribor rail', 'home'), or stop name"},
                "date": {"type": "string", "description": "YYYY-MM-DD (defaults to today in Slovenia)"},
                "time": {"type": "string", "description": "HH:MM 24h local time (defaults to now)"},
                "mode": {"type": "string", "description": "TRANSIT,WALK (default), RAIL,WALK (SZ train), BUS,WALK (Arriva/Marprom bus), RAIL, or BUS"},
                "arrive_by": {"type": "boolean", "description": "True to plan backwards from arrival time"},
                "num_itineraries": {"type": "integer", "description": "Number of connections to return (default 5)"},
            },
        },
    },
    {
        "name": "get_weather",
        "description": "Fetch fused hyper-local weather (LJMB airport METAR/TAF, ARSO 10-min station, DWD ICON-D2 15-min, YR/met.no, and active user overrides) to detect light drizzle and wet ground.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "place": {"type": "string", "description": "'home' / 'orehova vas' (default) or 'feri' / 'maribor'"},
                "force_refresh": {"type": "boolean", "description": "Bypass 5-minute cache"},
            },
        },
    },
    {
        "name": "report_weather",
        "description": "Record Urban's live ground-truth weather report (e.g., drizzling, wet pavement, stopped raining/dry) so Verus overrides lagging forecast apps immediately.",
        "inputSchema": {
            "type": "object",
            "required": ["condition", "is_wet"],
            "properties": {
                "condition": {"type": "string", "description": "e.g. 'Drizzle', 'Light rain', 'Dry / cleared up'"},
                "is_wet": {"type": "boolean"},
                "ground_wet": {"type": "boolean"},
                "duration_minutes": {"type": "integer", "description": "Override TTL in minutes (default 90)"},
                "notes": {"type": "string"},
            },
        },
    },
    {
        "name": "ticktick_overview",
        "description": "Fetch all active TickTick tasks grouped for day planning & overdue triage: overdue (from yesterday/earlier), today, upcoming, inbox, once_upon_a_time (someday/bored-only list), and other_backlog, with estimated durations and outdoor weather hints.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "ticktick_create_task",
        "description": "Create a new task in TickTick (with optional due_date YYYY-MM-DD, time_hhmm, priority 0/1/3/5, project_id, and estimated_min stored in Verus).",
        "inputSchema": {
            "type": "object",
            "required": ["title"],
            "properties": {
                "title": {"type": "string"},
                "project_id": {"type": "string"},
                "content": {"type": "string"},
                "due_date": {"type": "string", "description": "YYYY-MM-DD"},
                "time_hhmm": {"type": "string", "description": "Optional HH:MM local time"},
                "priority": {"type": "integer", "description": "TickTick priority: 0=none, 1=low, 3=medium, 5=high"},
                "estimated_min": {"type": "integer", "description": "Duration estimate in minutes stored in Verus"},
            },
        },
    },
    {
        "name": "ticktick_reschedule_task",
        "description": "Move an overdue or scheduled TickTick task to a reasoned new_date (YYYY-MM-DD, e.g. today, tomorrow, or a drier day) and log the triage reasoning + duration estimate in Verus.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "project_id", "new_date", "reason"],
            "properties": {
                "task_id": {"type": "string"},
                "project_id": {"type": "string"},
                "new_date": {"type": "string", "description": "Target YYYY-MM-DD"},
                "time_hhmm": {"type": "string", "description": "Optional HH:MM local time"},
                "reason": {"type": "string", "description": "Brief explanation of why this date makes sense (capacity, weather, priority)"},
                "estimated_min": {"type": "integer"},
            },
        },
    },
    {
        "name": "ticktick_complete_task",
        "description": "Mark a TickTick task completed.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "project_id"],
            "properties": {
                "task_id": {"type": "string"},
                "project_id": {"type": "string"},
            },
        },
    },
    {
        "name": "ticktick_set_duration",
        "description": "Save a custom duration estimate (in minutes), pillar, or triage note in Verus for a TickTick Free-tier task.",
        "inputSchema": {
            "type": "object",
            "required": ["task_id", "estimated_min"],
            "properties": {
                "task_id": {"type": "string"},
                "estimated_min": {"type": "integer"},
                "pillar": {"type": "string"},
                "triage_reason": {"type": "string"},
            },
        },
    },
]


def dispatch_tool(db: Database, vault: Vault, name: str, args: dict[str, Any]) -> Any:
    if name == "get_today":
        return db.get_today()
    if name == "list_tasks":
        return db.list_tasks(args)
    if name == "add_task":
        return db.add_task(args)
    if name == "update_task":
        return db.update_task(int(args["id"]), args)
    if name == "complete_task":
        return db.complete_task(int(args["id"]))
    if name == "start_timer":
        return db.start_timer(
            task_id=args.get("task_id"),
            label=args.get("label"),
            pillar=args.get("pillar"),
            notes=args.get("notes"),
        )
    if name == "stop_timer":
        return db.stop_timer(args.get("notes"))
    if name == "log_daily_checkin":
        return db.log_daily_checkin(
            date_str=args.get("date"),
            sleep_hours=args.get("sleep_hours"),
            pillars=args.get("pillars"),
            reflection=args.get("reflection"),
        )
    if name == "list_projects":
        return db.list_projects()
    if name == "upsert_project":
        return db.upsert_project(
            slug=args["slug"],
            name=args["name"],
            status=args.get("status"),
            pillar=args.get("pillar"),
            summary=args.get("summary"),
        )
    if name == "search_knowledge":
        return db.search_notes(args.get("query", ""), int(args.get("limit") or 10))
    if name == "read_note":
        return vault.read_note(args["path"])
    if name == "write_note":
        entry = vault.write_note(args["path"], args["content"])
        db.index_note(entry)
        return entry
    if name == "get_morning_stretch":
        return db.get_morning_stretch(
            sore_area=args.get("sore_area"),
            limit=int(args.get("limit") or 4),
        )
    if name == "rate_exercise":
        return db.rate_exercise(
            exercise_ref=args["exercise_ref"],
            rating=int(args["rating"]),
            sore_area=args.get("sore_area"),
            notes=args.get("notes", ""),
        )
    if name == "log_experiment":
        return db.log_experiment(
            experiment_type=args["experiment_type"],
            variant=args["variant"],
            rating=int(args["rating"]),
            notes=args.get("notes", ""),
            date_str=args.get("date"),
        )
    if name == "get_accountability_report":
        return db.get_accountability_report()
    if name == "log_overrun_reason":
        return db.log_overrun_reason(int(args["time_log_id"]), args["reason"])
    if name == "plan_day":
        try:
            import gcal_sync
            return gcal_sync.reschedule_and_sync(
                db,
                weather=args,
                now_hhmm=args.get("now_hhmm"),
                sync_gcal=bool(args.get("sync_gcal", True)),
            )
        except ImportError:
            return db.plan_day(weather=args, now_hhmm=args.get("now_hhmm"))
    if name == "lookup_transit":
        import transit
        cache_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
        return transit.lookup_transit(
            from_place=args.get("from_place") or "home",
            to_place=args.get("to_place") or "feri",
            date=args.get("date"),
            time_str=args.get("time"),
            mode=args.get("mode") or "TRANSIT,WALK",
            arrive_by=bool(args.get("arrive_by", False)),
            num_itineraries=int(args.get("num_itineraries") or 5),
            cache_dir=cache_dir,
        )
    if name == "get_weather":
        import weather
        cache_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
        return weather.get_local_weather(
            place=args.get("place") or "home",
            cache_dir=cache_dir,
            db=db,
            force_refresh=bool(args.get("force_refresh", False)),
        )
    if name == "report_weather":
        return db.log_weather_override(
            condition=args["condition"],
            is_wet=bool(args["is_wet"]),
            ground_wet=args.get("ground_wet"),
            duration_minutes=int(args.get("duration_minutes") or 90),
            notes=args.get("notes", ""),
        )
    if name == "ticktick_overview":
        import ticktick
        data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
        return ticktick.get_triage_overview(data_dir=data_dir, db=db)
    if name == "ticktick_create_task":
        import ticktick
        data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
        return ticktick.create_task(
            data_dir=data_dir,
            title=args["title"],
            project_id=args.get("project_id"),
            content=args.get("content", ""),
            due_date=args.get("due_date"),
            time_hhmm=args.get("time_hhmm"),
            priority=int(args.get("priority") or 0),
            estimated_min=args.get("estimated_min"),
            db=db,
        )
    if name == "ticktick_reschedule_task":
        import ticktick
        data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
        return ticktick.reschedule_task(
            data_dir=data_dir,
            task_id=args["task_id"],
            project_id=args["project_id"],
            new_date=args["new_date"],
            time_hhmm=args.get("time_hhmm"),
            reason=args.get("reason", ""),
            estimated_min=args.get("estimated_min"),
            db=db,
        )
    if name == "ticktick_complete_task":
        import ticktick
        data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
        return ticktick.complete_task(
            data_dir=data_dir,
            task_id=args["task_id"],
            project_id=args["project_id"],
        )
    if name == "ticktick_set_duration":
        return db.upsert_ticktick_meta(
            task_id=args["task_id"],
            estimated_min=int(args["estimated_min"]),
            pillar=args.get("pillar"),
            triage_reason=args.get("triage_reason"),
        )
    raise ValueError(f"Unknown tool: {name}")


def handle_mcp(db: Database, vault: Vault, req: dict[str, Any]) -> dict[str, Any] | None:
    if "id" not in req or req["id"] is None:
        return None
    req_id = req["id"]
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "vertis", "version": VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}
    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        try:
            result = dispatch_tool(db, vault, name, args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, indent=2)}]
                },
            }
        except Exception as e:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Error: {e}"}],
                },
            }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_stdio_mcp(db: Database, vault: Vault) -> None:
    for line in sys.stdin:
        trimmed = line.strip()
        if not trimmed:
            continue
        try:
            req = json.loads(trimmed)
            resp = handle_mcp(db, vault, req)
        except Exception as e:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {e}"},
            }
        if resp is not None:
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()


def make_handler(db: Database, vault: Vault, index_html: str):
    class VertisHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[vertis] {fmt % args}\n")

        def _send_json(self, code: int, payload: Any) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, PUT, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path == "/":
                    data = index_html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                if path == "/api/today":
                    return self._send_json(200, db.get_today())
                if path == "/api/stretch":
                    area = qs.get("sore_area", [None])[0]
                    limit = int(qs.get("limit", ["4"])[0])
                    return self._send_json(200, db.get_morning_stretch(sore_area=area, limit=limit))
                if path == "/api/plan":
                    wx_live = None
                    try:
                        import weather
                        cache_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                        wx_live = weather.get_local_weather(place="home", cache_dir=cache_dir, db=db)
                    except Exception:
                        pass
                    try:
                        import gcal_sync
                        return self._send_json(200, gcal_sync.reschedule_and_sync(db, weather=wx_live))
                    except ImportError:
                        return self._send_json(200, db.plan_day(weather=wx_live))
                if path == "/api/weather":
                    import weather
                    cache_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    place = qs.get("place", ["home"])[0]
                    force = qs.get("refresh", ["false"])[0].lower() in ("1", "true", "yes")
                    return self._send_json(
                        200,
                        weather.get_local_weather(place=place, cache_dir=cache_dir, db=db, force_refresh=force),
                    )
                if path == "/api/accountability":
                    return self._send_json(200, db.get_accountability_report())
                if path == "/api/transit":
                    import transit
                    cache_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    return self._send_json(
                        200,
                        transit.lookup_transit(
                            from_place=qs.get("from", ["home"])[0],
                            to_place=qs.get("to", ["feri"])[0],
                            date=qs.get("date", [None])[0],
                            time_str=qs.get("time", [None])[0],
                            mode=qs.get("mode", ["TRANSIT,WALK"])[0],
                            arrive_by=qs.get("arrive_by", ["false"])[0].lower() in ("1", "true", "yes"),
                            num_itineraries=int(qs.get("limit", ["5"])[0]),
                            cache_dir=cache_dir,
                        ),
                    )
                if path == "/api/experiments":
                    et = qs.get("type", [None])[0]
                    return self._send_json(200, db.get_experiments(et))
                if path == "/api/tasks":
                    flt = {k: v[0] for k, v in qs.items() if v}
                    return self._send_json(200, db.list_tasks(flt))
                if path == "/api/projects":
                    return self._send_json(200, db.list_projects())
                if path == "/api/notes":
                    notes = vault.scan_all()
                    return self._send_json(
                        200,
                        [
                            {
                                "path": n["path"],
                                "title": n["title"],
                                "updated_at": n["updated_at"],
                                "bytes": len(n["body"].encode("utf-8")),
                            }
                            for n in notes
                        ],
                    )
                if path == "/api/blocks":
                    return self._send_json(200, db.get_calendar_blocks(qs.get("date", [None])[0]))
                if path == "/api/ticktick/status":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    return self._send_json(200, ticktick.status_summary(data_dir))
                if path == "/api/ticktick/tasks":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    return self._send_json(200, ticktick.get_triage_overview(data_dir=data_dir, db=db))
                if path == "/ticktick/connect":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    host_hdr = self.headers.get("Host") or "127.0.0.1:7331"
                    redir = f"http://{host_hdr}/ticktick/callback"
                    auth_url = ticktick.build_authorize_url(data_dir=data_dir, redirect_uri=redir)
                    self.send_response(302)
                    self.send_header("Location", auth_url)
                    self.end_headers()
                    return
                if path == "/ticktick/callback":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    code = qs.get("code", [""])[0]
                    state_tok = qs.get("state", [None])[0]
                    err = qs.get("error", [""])[0]
                    if err or not code:
                        html = f"<html><body style='background:#0b0e14;color:#fca5a5;font-family:sans-serif;padding:40px;'><h2>TickTick Login Failed</h2><p>{err or 'Missing authorization code.'}</p><p><a href='/#ticktick' style='color:#fb923c;'>Return to Vertis</a></p></body></html>"
                    else:
                        host_hdr = self.headers.get("Host") or "127.0.0.1:7331"
                        redir = f"http://{host_hdr}/ticktick/callback"
                        ticktick.exchange_code(data_dir=data_dir, code=code, state=state_tok, redirect_uri=redir)
                        html = (
                            "<html><head><meta http-equiv='refresh' content='2;url=/#ticktick'></head>"
                            "<body style='background:#0b0e14;color:#86efac;font-family:sans-serif;padding:40px;'>"
                            "<h2>TickTick Connected to Vertis &amp; Zora!</h2>"
                            "<p>Your tasks, overdue triage, Inbox, and Once Upon a Time list are now live. Redirecting back to dashboard...</p>"
                            "<p><a href='/#ticktick' style='color:#fb923c;'>Open TickTick Dashboard now</a></p>"
                            "</body></html>"
                        )
                    payload_b = html.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(payload_b)))
                    self.end_headers()
                    self.wfile.write(payload_b)
                    return
                if path == "/api/notes/search":
                    q = qs.get("q", [""])[0]
                    limit = int(qs.get("limit", ["15"])[0])
                    return self._send_json(200, db.search_notes(q, limit))
                if path.startswith("/api/notes/"):
                    rel = unquote(path[len("/api/notes/"):])
                    return self._send_json(200, vault.read_note(rel))
                self._send_json(404, {"error": "Not found"})
            except Exception as e:
                self._send_json(400, {"error": str(e)})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                if path == "/api/tasks":
                    return self._send_json(201, db.add_task(body))
                if path.startswith("/api/tasks/") and path.endswith("/complete"):
                    tid = int(path.split("/")[3])
                    return self._send_json(200, db.complete_task(tid))
                if path == "/api/timer/start":
                    return self._send_json(
                        200,
                        db.start_timer(
                            task_id=body.get("task_id"),
                            label=body.get("label"),
                            pillar=body.get("pillar"),
                            notes=body.get("notes"),
                        ),
                    )
                if path == "/api/timer/stop":
                    return self._send_json(200, db.stop_timer(body.get("notes")))
                if path == "/api/stretch/rate":
                    return self._send_json(
                        200,
                        db.rate_exercise(
                            exercise_ref=body["exercise_ref"],
                            rating=int(body["rating"]),
                            sore_area=body.get("sore_area"),
                            notes=body.get("notes", ""),
                        ),
                    )
                if path == "/api/experiments":
                    return self._send_json(
                        200,
                        db.log_experiment(
                            experiment_type=body["experiment_type"],
                            variant=body["variant"],
                            rating=int(body["rating"]),
                            notes=body.get("notes", ""),
                            date_str=body.get("date"),
                        ),
                    )
                if path == "/api/checkin":
                    return self._send_json(
                        200,
                        db.log_daily_checkin(
                            date_str=body.get("date"),
                            sleep_hours=body.get("sleep_hours"),
                            pillars=body.get("pillars"),
                            reflection=body.get("reflection"),
                        ),
                    )
                if path == "/api/weather/report":
                    return self._send_json(
                        200,
                        db.log_weather_override(
                            condition=body["condition"],
                            is_wet=bool(body.get("is_wet", True)),
                            ground_wet=body.get("ground_wet"),
                            duration_minutes=int(body.get("duration_minutes") or 90),
                            notes=body.get("notes", ""),
                        ),
                    )
                if path == "/api/projects":
                    return self._send_json(
                        200,
                        db.upsert_project(
                            slug=body["slug"],
                            name=body["name"],
                            status=body.get("status"),
                            pillar=body.get("pillar"),
                            summary=body.get("summary"),
                        ),
                    )
                if path == "/api/ticktick/config":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    patch = {
                        k: body[k].strip()
                        for k in ("client_id", "client_secret", "access_token", "redirect_uri", "someday_list")
                        if isinstance(body.get(k), str) and body[k].strip()
                    }
                    ticktick.save_config(data_dir, patch)
                    return self._send_json(200, ticktick.status_summary(data_dir))
                if path == "/api/ticktick/tasks":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    return self._send_json(
                        201,
                        ticktick.create_task(
                            data_dir=data_dir,
                            title=body["title"],
                            project_id=body.get("project_id"),
                            content=body.get("content", ""),
                            due_date=body.get("due_date"),
                            time_hhmm=body.get("time_hhmm"),
                            priority=int(body.get("priority") or 0),
                            estimated_min=body.get("estimated_min"),
                            db=db,
                        ),
                    )
                if path == "/api/ticktick/reschedule":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    return self._send_json(
                        200,
                        ticktick.reschedule_task(
                            data_dir=data_dir,
                            task_id=body["task_id"],
                            project_id=body["project_id"],
                            new_date=body["new_date"],
                            time_hhmm=body.get("time_hhmm"),
                            reason=body.get("reason", ""),
                            estimated_min=body.get("estimated_min"),
                            db=db,
                        ),
                    )
                if path == "/api/ticktick/complete":
                    import ticktick
                    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
                    return self._send_json(
                        200,
                        ticktick.complete_task(
                            data_dir=data_dir,
                            task_id=body["task_id"],
                            project_id=body["project_id"],
                        ),
                    )
                if path == "/api/ticktick/duration":
                    return self._send_json(
                        200,
                        db.upsert_ticktick_meta(
                            task_id=body["task_id"],
                            estimated_min=int(body["estimated_min"]),
                            pillar=body.get("pillar"),
                            triage_reason=body.get("triage_reason"),
                        ),
                    )
                if path == "/mcp":
                    resp = handle_mcp(db, vault, body)
                    if resp is None:
                        return self._send_json(202, {})
                    return self._send_json(200, resp)
                self._send_json(404, {"error": "Not found"})
            except Exception as e:
                self._send_json(400, {"error": str(e)})

        def do_PATCH(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                if path.startswith("/api/tasks/"):
                    tid = int(path.split("/")[3])
                    return self._send_json(200, db.update_task(tid, body))
                self._send_json(404, {"error": "Not found"})
            except Exception as e:
                self._send_json(400, {"error": str(e)})

        def do_PUT(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                if path.startswith("/api/notes/"):
                    rel = unquote(path[len("/api/notes/"):])
                    entry = vault.write_note(rel, body["content"])
                    db.index_note(entry)
                    return self._send_json(200, entry)
                self._send_json(404, {"error": "Not found"})
            except Exception as e:
                self._send_json(400, {"error": str(e)})

    return VertisHandler


def seed_initial_data(db: Database, vault: Vault, force: bool = False) -> None:
    if not force and db.task_count() > 0:
        sys.stderr.write("Database already has tasks; skipping seed (use --force to re-seed).\n")
        return

    db.upsert_project(
        "vertis",
        "Vertis System & Verus Core",
        "active",
        "admin",
        "Zora (AI wrapper) + Vertis (local-first runtime/server) + Verus (central SQLite + Markdown database).",
    )
    db.upsert_project(
        "deep-work",
        "Core Engineering & Revenue",
        "active",
        "money",
        "High-leverage product build and client outreach.",
    )
    db.upsert_project(
        "research",
        "Systems & ML Research",
        "active",
        "knowledge",
        "Deep technical reading and architecture experiments.",
    )

    initial_tasks = [
        {
            "title": "Ship priority #1 milestone",
            "priority": 1,
            "project_slug": "deep-work",
            "pillar": "money",
            "time_budget_min": 60,
            "notes": "Break into focused time-boxed sprints and ship.",
        },
        {
            "title": "Daily full-body mobility + strength workout",
            "priority": 2,
            "pillar": "body",
            "time_budget_min": 45,
        },
        {
            "title": "Architecture deep reading",
            "priority": 2,
            "project_slug": "research",
            "pillar": "knowledge",
            "time_budget_min": 45,
        },
        {
            "title": "Weekly system maintenance & inbox zero",
            "priority": 3,
            "project_slug": "vertis",
            "pillar": "admin",
            "time_budget_min": 20,
        },
    ]
    for t in initial_tasks:
        db.add_task(t)

    n1 = vault.write_note(
        "system/pillars-and-rules.md",
        "# Five Daily Life Pillars & Rules\n\n## Five Daily Pillars\n1. **Money** — Do something every day that builds revenue or career leverage.\n2. **Body** — Daily physical training, mobility, and 7h+ sleep recovery.\n3. **Soul** — Creative/passion focus.\n4. **Knowledge** — Deliberate reading and technical thinking.\n5. **Network** — Intentional time with people who matter.\n",
    )
    n2 = vault.write_note(
        "knowledge/fitness-routine.md",
        "# Fitness Routine Notes\n\n- Pair daily mobility stretches with strength or outdoor runs in dry daylight windows.\n- Track soreness and rate exercises to adapt sets automatically.\n",
    )
    for n in (n1, n2):
        db.index_note(n)
    sys.stderr.write("Seeded Verus with demo projects, tasks, and vault notes.\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Vertis — Personal system runtime powering Verus for Zora")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run HTTP dashboard + REST API + Streamable HTTP MCP")
    p_serve.add_argument("--bind", default="127.0.0.1:7331")

    sub.add_parser("mcp", help="Run Stdio MCP server")
    sub.add_parser("reindex", help="Re-index Markdown vault into Verus SQLite FTS5")

    p_seed = sub.add_parser("seed", help="Seed initial projects, tasks, and vault notes into Verus")
    p_seed.add_argument("--force", action="store_true")

    args = parser.parse_args()
    root: Path = args.root.resolve()
    db = Database(root / "data" / "verus.db")
    vault = Vault(root / "vault")
    db.reindex_all(vault.scan_all())

    if args.cmd == "serve":
        host, port_s = args.bind.rsplit(":", 1)
        html_path = root / "src" / "web" / "index.html"
        index_html = html_path.read_text(encoding="utf-8")
        server = ThreadingHTTPServer((host, int(port_s)), make_handler(db, vault, index_html))
        sys.stderr.write(f"Vertis listening on http://{args.bind} (Verus DB ready | MCP: http://{args.bind}/mcp)\n")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    elif args.cmd == "mcp":
        run_stdio_mcp(db, vault)
    elif args.cmd == "reindex":
        count = db.reindex_all(vault.scan_all())
        sys.stderr.write(f"Indexed {count} markdown notes into SQLite FTS5.\n")
    elif args.cmd == "seed":
        seed_initial_data(db, vault, force=args.force)


if __name__ == "__main__":
    main()
