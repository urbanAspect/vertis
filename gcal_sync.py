#!/usr/bin/env python3
"""Rolling Google Calendar Reconciler for Zora.

Recomputes the remaining day schedule whenever tasks finish early, run long,
or shift—then inspects live Google Calendar events, eliminates any stale or
overlapping Zora-managed events, updates/creates active blocks, and strictly
leaves non-Zora meetings and exams untouched.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import vertis

def calendars_to_check(data_dir: Path | None = None) -> list[str]:
    cals = vertis.load_calendar_ids(data_dir)
    ordered = ["primary", cals["personal"], cals["delo"], cals["aktivnosti"], cals["exams"]]
    seen: set[str] = set()
    return [c for c in ordered if c and not (c in seen or seen.add(c))]

ZORA_MARKERS = ("scheduled by zora", "scheduled dynamically by zora", "[zora-managed]")


def _find_gcal_exe() -> str | None:
    if os.environ.get("ZORA_DISABLE_LIVE_GCAL") == "1":
        return None
    found = shutil.which("gcalendar")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "gcalendar",
        Path("/usr/local/bin/gcalendar"),
        Path.home() / ".local" / "bin" / "gcalendar.exe",
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def has_gcalendar() -> bool:
    return _find_gcal_exe() is not None


def _run_gcal(args: list[str]) -> str:
    exe = _find_gcal_exe() or "gcalendar"
    proc = subprocess.run(
        [exe, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or proc.stdout.strip() or "gcalendar failed")
    return proc.stdout


def _extract_hhmm(iso_str: str) -> str | None:
    if not iso_str or "T" not in iso_str:
        return None
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%H:%M")
    except Exception:
        return None


def _is_zora_event(ev: dict[str, Any], db_owned_ids: set[str]) -> bool:
    if ev.get("id") in db_owned_ids:
        return True
    desc = str(ev.get("description") or "").lower()
    return any(m in desc for m in ZORA_MARKERS)


def scan_live_calendar(
    db: vertis.Database,
    date_str: str,
    runner: Callable[[list[str]], str] = _run_gcal,
    gcal_available: bool | None = None,
) -> tuple[list[tuple[str, str]], list[dict[str, Any]]]:
    """Return (external_busy_slots, all_live_zora_events) across user calendars."""
    if not (has_gcalendar() if gcal_available is None else gcal_available):
        return [], []

    db_owned_ids = {
        b["event_id"] for b in db.get_calendar_blocks(date_str) if b.get("event_id")
    }
    busy: list[tuple[str, str]] = []
    live_zora: list[dict[str, Any]] = []

    def _fetch_one(cal_id: str) -> tuple[str, list[dict[str, Any]]]:
        try:
            raw = runner(
                ["readonly", "events", "--cal", cal_id, "--date", date_str, "--max", "50", "--json"]
            )
            return cal_id, json.loads(raw or "[]")
        except Exception:
            return cal_id, []

    cal_list = calendars_to_check(None if str(db.db_path) == ":memory:" else db.db_path.parent)
    if runner is _run_gcal:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(cal_list)) as pool:
            cal_results = list(pool.map(_fetch_one, cal_list))
    else:
        cal_results = [_fetch_one(cid) for cid in cal_list]

    for cal_id, events in cal_results:
        for ev in events:
            s = _extract_hhmm((ev.get("start") or {}).get("dateTime", ""))
            e = _extract_hhmm((ev.get("end") or {}).get("dateTime", ""))
            if _is_zora_event(ev, db_owned_ids):
                live_zora.append(
                    {
                        "event_id": ev.get("id"),
                        "calendar_id": cal_id,
                        "title": str(ev.get("summary") or "").strip(),
                        "start_hhmm": s or "",
                        "end_hhmm": e or "",
                    }
                )
            elif s and e and s < e:
                busy.append((s, e))
    return busy, live_zora


def fetch_external_busy_slots(
    db: vertis.Database,
    date_str: str,
    runner: Callable[[list[str]], str] = _run_gcal,
    gcal_available: bool | None = None,
) -> list[tuple[str, str]]:
    busy, _ = scan_live_calendar(db, date_str, runner=runner, gcal_available=gcal_available)
    return busy


def _parse_created_id(out: str) -> str | None:
    m = re.search(r"\(ID:\s*([A-Za-z0-9_-]+)\)", out)
    return m.group(1) if m else None


def _sync_blocks(
    db: vertis.Database,
    date_str: str,
    blocks: list[dict[str, Any]],
    sync_gcal: bool = True,
    runner: Callable[[list[str]], str] | None = None,
    gcal_available: bool | None = None,
    live_zora_events: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, int], bool]:
    use_gcal = sync_gcal and (has_gcalendar() if gcal_available is None else gcal_available)
    exec_fn = runner or _run_gcal

    if use_gcal and live_zora_events is None:
        _, live_zora_events = scan_live_calendar(
            db, date_str, runner=exec_fn, gcal_available=use_gcal
        )

    # Build pool of reusable live Google Calendar events (or DB-tracked ones if offline)
    pool_source = live_zora_events if use_gcal else db.get_calendar_blocks(date_str)
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    all_existing_events: list[dict[str, Any]] = []
    for row in pool_source or []:
        eid = row.get("event_id")
        if not eid:
            continue
        all_existing_events.append(row)
        key = (row["calendar_id"], row["title"])
        # Keep only the first occurrence per (calendar_id, title) for reuse; any duplicates get deleted below
        if key not in by_key:
            by_key[key] = row

    actions = {"created": 0, "updated": 0, "deleted": 0, "kept": 0}
    matched_event_ids: set[str] = set()

    tz_offset = datetime.now().astimezone().strftime("%z")
    tz_iso = f"{tz_offset[:3]}:{tz_offset[3:]}" if len(tz_offset) == 5 else "+01:00"

    pending_jobs: list[tuple[str, dict[str, Any], list[str]]] = []

    for b in blocks:
        key = (b["calendar_id"], b["title"])
        prev = by_key.get(key)
        start_iso = f"{date_str}T{b['start']}:00{tz_iso}"
        end_iso = f"{date_str}T{b['end']}:00{tz_iso}"

        if prev and prev.get("event_id") and prev["event_id"] not in matched_event_ids:
            eid = prev["event_id"]
            matched_event_ids.add(eid)
            b["event_id"] = eid
            if prev.get("start_hhmm") == b["start"] and prev.get("end_hhmm") == b["end"]:
                actions["kept"] += 1
            else:
                if use_gcal:
                    pending_jobs.append(
                        (
                            "update",
                            b,
                            [
                                "mutate",
                                "update",
                                eid,
                                "--cal",
                                b["calendar_id"],
                                "--start",
                                start_iso,
                                "--end",
                                end_iso,
                            ],
                        )
                    )
                actions["updated"] += 1
        else:
            if use_gcal:
                pending_jobs.append(
                    (
                        "create",
                        b,
                        [
                            "mutate",
                            "create",
                            "--cal",
                            b["calendar_id"],
                            "--summary",
                            b["title"],
                            "--start",
                            start_iso,
                            "--end",
                            end_iso,
                            "--description",
                            b.get("notes") or "Scheduled dynamically by Zora (Vertis/Verus) [Zora-Managed]",
                        ],
                    )
                )
            actions["created"] += 1

    # Delete EVERY stale, orphaned, or duplicate Zora event not in matched_event_ids
    for row in all_existing_events:
        eid = row.get("event_id")
        if eid and eid not in matched_event_ids:
            if use_gcal:
                pending_jobs.append(
                    ("delete", row, ["mutate", "delete", eid, "--cal", row["calendar_id"]])
                )
            actions["deleted"] += 1

    def _run_job(job: tuple[str, dict[str, Any], list[str]]) -> None:
        kind, obj, cmd = job
        try:
            out = exec_fn(cmd)
            if kind == "create":
                obj["event_id"] = _parse_created_id(out)
        except Exception:
            pass

    if use_gcal and pending_jobs:
        if exec_fn is _run_gcal:
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                list(pool.map(_run_job, pending_jobs))
        else:
            for job in pending_jobs:
                _run_job(job)

    db.replace_calendar_blocks(date_str, blocks)
    return actions, use_gcal


def apply_ai_schedule(
    db: vertis.Database,
    raw_blocks: list[dict[str, Any]],
    date_str: str | None = None,
    sync_gcal: bool = True,
    runner: Callable[[list[str]], str] | None = None,
    gcal_available: bool | None = None,
) -> dict[str, Any]:
    """Normalize AI-chosen connected blocks to Personal/Delo/Aktivnosti and reconcile Google Calendar."""
    date_str = date_str or vertis.local_today_str()
    cal_ids = vertis.load_calendar_ids(None if str(db.db_path) == ":memory:" else db.db_path.parent)
    cal_map = {
        "personal": ("Personal", cal_ids["personal"]),
        "body": ("Personal", cal_ids["personal"]),
        "delo": ("Delo", cal_ids["delo"]),
        "work": ("Delo", cal_ids["delo"]),
        "aktivnosti": ("Aktivnosti", cal_ids["aktivnosti"]),
        "activity": ("Aktivnosti", cal_ids["aktivnosti"]),
        "ocenjevanja": ("Ocenjevanja znanja", cal_ids["exams"]),
    }
    normalized: list[dict[str, Any]] = []
    for b in raw_blocks:
        cal_key = str(b.get("calendar", "Delo")).strip().lower()
        cal_name, cal_id = cal_map.get(cal_key, cal_map["delo"])
        notes = str(b.get("notes") or "").strip()
        tag = "[Zora-Managed]"
        desc = f"{notes} {tag}".strip() if tag.lower() not in notes.lower() else notes
        normalized.append(
            {
                "start": str(b["start"]).strip()[:5],
                "end": str(b["end"]).strip()[:5],
                "title": str(b["title"]).strip(),
                "calendar": cal_name,
                "calendar_id": cal_id,
                "kind": str(b.get("kind") or "block"),
                "task_id": b.get("task_id"),
                "notes": desc,
            }
        )
    actions, use_gcal = _sync_blocks(
        db, date_str, normalized, sync_gcal=sync_gcal, runner=runner, gcal_available=gcal_available
    )
    return {
        "date": date_str,
        "blocks": normalized,
        "sync_actions": actions,
        "gcal_synced": use_gcal,
    }


def reschedule_and_sync(
    db: vertis.Database,
    weather: dict[str, Any] | None = None,
    now_hhmm: str | None = None,
    sync_gcal: bool = True,
    runner: Callable[[list[str]], str] | None = None,
    gcal_available: bool | None = None,
) -> dict[str, Any]:
    """Recompute the remaining day and strictly reconcile Zora's Google Calendar blocks."""
    date_str = vertis.local_today_str()
    use_gcal = sync_gcal and (has_gcalendar() if gcal_available is None else gcal_available)
    exec_fn = runner or _run_gcal

    busy_slots, live_zora = (
        scan_live_calendar(db, date_str, runner=exec_fn, gcal_available=use_gcal)
        if use_gcal
        else ([], None)
    )
    plan = db.plan_day(weather=weather, now_hhmm=now_hhmm, busy_slots=busy_slots)
    actions, use_gcal = _sync_blocks(
        db,
        date_str,
        plan["blocks"],
        sync_gcal=sync_gcal,
        runner=exec_fn,
        gcal_available=use_gcal,
        live_zora_events=live_zora,
    )
    return {
        "plan": plan,
        "sync_actions": actions,
        "gcal_synced": use_gcal,
    }
