#!/usr/bin/env python3
"""Zora AI Brain — Stateful tool-calling agent over Verus + Gemini (with native audio voice-note support).

Zero external dependencies (Python stdlib urllib).
Wakes up into full Verus knowledge (soul spec, profile, fitness/rehab plan, solar notes,
active tasks, past overruns, weather/sunset, and external calendar busy slots) so Zora
schedules connected, intelligent blocks and responds in true Donna Paulsen character.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import gcal_sync
import ticktick
import vertis

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
FALLBACK_GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.1-flash-lite",
    "gemini-3.6-flash",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-3-flash-preview",
)


def build_system_context(
    db: vertis.Database,
    vault: vertis.Vault,
    weather_summary: str = "",
) -> str:
    """Assemble Zora's pinned soul + compressed full-Verus working memory."""
    parts: list[str] = []
    for rel in (
        "agents/zora.md",
        "system/profile.md",
        "system/pillars-and-rules.md",
        "knowledge/fitness-routine.md",
    ):
        try:
            note = vault.read_note(rel)
            parts.append(f"=== VAULT: {rel} ===\n{note['body'].strip()}")
        except Exception:
            pass

    snap = db.get_today()
    projects = db.list_projects()
    acc = db.get_accountability_report()
    exp = db.get_experiments("workout_slot")
    stretch = db.get_morning_stretch(limit=4)
    cal_blocks = db.get_calendar_blocks(snap["date"])
    vault_files = [n["path"] for n in vault.scan_all()]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M (%A)")
    act = snap.get("active_timer")
    act_summary = (
        {
            "label": act.get("label"),
            "task_id": act.get("task_id"),
            "started_local_hhmm": act.get("started_local_hhmm"),
            "elapsed_min": act.get("elapsed_min"),
        }
        if act
        else None
    )

    data_dir = None if str(db.db_path) == ":memory:" else db.db_path.parent
    tt_block = "TickTick: NOT CONNECTED YET (prompt user to connect at http://127.0.0.1:7331/#ticktick if they ask about TickTick)"
    if ticktick.is_connected(data_dir):
        try:
            tt = ticktick.get_triage_overview(data_dir=data_dir, db=db)

            def _compact_tt(items: list[dict[str, Any]], cap: int = 12) -> list[dict[str, Any]]:
                return [
                    {
                        "id": x["id"],
                        "project_id": x["project_id"],
                        "list": x["list_name"],
                        "title": x["title"],
                        "due": x.get("due_date"),
                        "days_overdue": x.get("days_overdue"),
                        "prio": x["priority_label"],
                        "est_min": x["duration_min"],
                        "outdoor": x["outdoor_hint"],
                    }
                    for x in items[:cap]
                ]

            tt_payload = {
                "summary": tt.get("summary"),
                "overdue": _compact_tt(tt.get("overdue") or [], 15),
                "today": _compact_tt(tt.get("today") or [], 15),
                "inbox": _compact_tt(tt.get("inbox") or [], 12),
                "other_backlog": _compact_tt(tt.get("other_backlog") or [], 8),
                "once_upon_a_time_BORED_ONLY": _compact_tt(tt.get("once_upon_a_time") or [], 10),
            }
            tt_block = f"TickTick LIVE Task Storage (PRIMARY): {json.dumps(tt_payload)}"
        except Exception as e:
            tt_block = f"TickTick: connected but fetch failed right now ({e})"

    parts.append(
        "=== LIVE STATE ===\n"
        f"Current local time: {now_str}\n"
        f"Weather: {weather_summary}\n"
        f"{tt_block}\n"
        f"Accountability check: {acc['zora_callout']}\n"
        f"Workout slot experiments: {json.dumps(exp['summary'])}\n"
        f"Today check-in: {json.dumps(snap['checkin'])}\n"
        f"Active timer (LOCAL time): {json.dumps(act_summary)}\n"
        f"Projects: {json.dumps([{'slug': p['slug'], 'name': p['name'], 'pillar': p['pillar']} for p in projects])}\n"
        f"Vault Markdown Files: {json.dumps(vault_files)}\n"
        f"Local Verus Tasks: {json.dumps([{'id': t['id'], 'title': t['title'], 'status': t['status'], 'priority': t['priority'], 'pillar': t['pillar'], 'budget_min': t['time_budget_min'], 'notes': t['notes']} for t in snap['tasks']])}\n"
        f"Current Scheduled Calendar Blocks: {json.dumps([{'start': b['start_hhmm'], 'end': b['end_hhmm'], 'cal': b['calendar_name'], 'title': b['title']} for b in cal_blocks])}\n"
        f"Default Morning Stretch Pool IDs: {json.dumps([{'id': e['id'], 'name': e['name'], 'area': e['target_area']} for e in stretch['exercises']])}"
    )

    parts.append(
        "=== SCHEDULING & BEHAVIOR INSTRUCTIONS ===\n"
        "1. You ARE Zora (Donna Paulsen from Suits): razor-sharp, concise (2-6 short lines), zero AI fluff, immune to stalling.\n"
        "2. TICKTICK IS PRIMARY TASK STORAGE WHEN CONNECTED: Always inspect TickTick tasks first (`overdue`, `today`, `inbox`, `other_backlog`, `once_upon_a_time`).\n"
        "   - OVERDUE TRIAGE (MANDATORY REASONING): Whenever overdue tasks exist from yesterday or earlier, evaluate EVERY overdue task against (a) today's remaining free hours, (b) tasks already scheduled for today, (c) priority/urgency, and (d) live weather (`outdoor: true` tasks shouldn't be forced into rain or after sunset). Decide for each whether to move it to TODAY, TOMORROW, or a better later date, CALL `ticktick_reschedule_task(task_id, project_id, new_date, reason=...)` to actually update TickTick, and briefly tell Urban what you moved and why.\n"
        "   - DAY PLANNING PRIORITY ORDER: (1) Build today's schedule around tasks already due TODAY + promoted overdue tasks. (2) If today is empty or light, pull actionable tasks from `inbox` (or `other_backlog`). (3) ONLY pull from `once_upon_a_time` when Urban truly has nothing else to do and dedicated spare time to invest in a meaningful someday project — never spam it onto a busy day.\n"
        "   - FREE-TIER DURATION WORKAROUND: TickTick Free has no native duration field. Use `est_min` (parsed from inline tags like `[45m]` / `~1.5h` or saved Verus overrides), and whenever Urban clarifies how long a TickTick task takes, call `ticktick_set_duration` to save it.\n"
        "3. Think in CONNECTED BLOCKS, not rigid fragmented 15-min slices. Group related small tasks or pair deep work blocks naturally (e.g., research + drafting together; workout + post-workout lunch; outdoor run strictly in daylight before sunset on dry days; indoor strength anytime).\n"
        "4. Whenever the user finishes something early, runs long, changes plans, or asks to schedule/adjust the day, ALWAYS call `apply_schedule` with blocks starting FROM RIGHT NOW forward cleanly (never stretch past timestamps backwards into multi-hour blocks), routing each block to `Personal` (workouts/stretches/meals), `Delo` (work/money/outreach), or `Aktivnosti` (reading/knowledge).\n"
        "5. Never give outfit recommendations or suggest intermittent fasting.\n"
        "6. If the user reports pain/soreness or rates an exercise poorly, call `rate_exercise` or `get_morning_stretch(sore_area=...)` immediately.\n"
        "7. Whenever the user plans leaving the house or commuting, ALWAYS call `lookup_transit` for real Slovenske železnice / Arriva / Marprom departures and factor the calibrated travel time + prep buffer into `apply_schedule`.\n"
        "8. Weather comes fused from airport METAR/TAF, ARSO 10-min station, DWD ICON-D2 15-min, and YR. Call `get_weather(place='home'|'feri')` when asked for live conditions or 2h dry windows; if the user tells you it is actually drizzling, wet, or dried up outside right now, IMMEDIATELY call `report_weather` so Verus updates ground truth and reschedules runs/indoor strength.\n"
        "9. You also have `search_knowledge` and `read_note` if you need project or roadmap details stored in the vault."
    )
    return "\n\n".join(parts)


def _sanitize_schema(node: Any) -> Any:
    if isinstance(node, dict):
        out: dict[str, Any] = {}
        for k, v in node.items():
            if k in ("additionalProperties", "minimum", "maximum"):
                continue
            if k == "type" and isinstance(v, list):
                out[k] = "string"
            else:
                out[k] = _sanitize_schema(v)
        return out
    if isinstance(node, list):
        return [_sanitize_schema(x) for x in node]
    return node


def gemini_tool_declarations() -> list[dict[str, Any]]:
    """Expose Verus tools + AI smart schedule applier in Gemini function-calling format."""
    decls = []
    # Reuse core Verus MCP schemas + add apply_schedule
    for t in vertis.MCP_TOOLS:
        if t["name"] == "plan_day":
            continue
        decls.append(
            {
                "name": t["name"],
                "description": t["description"],
                "parameters": _sanitize_schema(t["inputSchema"]),
            }
        )
    decls.append(
        {
            "name": "apply_schedule",
            "description": (
                "Commit your smart, connected-block schedule from now through evening into Verus and Google Calendar. "
                "Always pass the complete list of remaining blocks for today."
            ),
            "parameters": {
                "type": "object",
                "required": ["blocks"],
                "properties": {
                    "blocks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["start", "end", "title", "calendar"],
                            "properties": {
                                "start": {"type": "string", "description": "HH:MM local 24h"},
                                "end": {"type": "string", "description": "HH:MM local 24h"},
                                "title": {"type": "string"},
                                "calendar": {"type": "string", "enum": ["Personal", "Delo", "Aktivnosti"]},
                                "kind": {"type": "string"},
                                "task_id": {"type": "integer"},
                                "notes": {"type": "string"},
                            },
                        },
                    }
                },
            },
        }
    )
    return decls


def _execute_brain_tool(
    db: vertis.Database,
    vault: vertis.Vault,
    name: str,
    args: dict[str, Any],
) -> Any:
    if name == "apply_schedule":
        raw_blocks = args.get("blocks", [])
        # Save immediately to SQLite so Zora replies without waiting 5-15s on Google Calendar CLI
        res = gcal_sync.apply_ai_schedule(db, raw_blocks, sync_gcal=False)
        if gcal_sync.has_gcalendar():
            def _bg_sync() -> None:
                try:
                    gcal_sync.apply_ai_schedule(db, raw_blocks, date_str=res["date"], sync_gcal=True)
                except Exception:
                    pass

            threading.Thread(target=_bg_sync, daemon=True).start()
            res["gcal_sync"] = "background_queued"
        return res
    return vertis.dispatch_tool(db, vault, name, args)


def _default_gemini_call(api_key: str, model: str, payload: dict[str, Any]) -> dict[str, Any]:
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _sanitize_history(history: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Keep only clean conversational text turns so tool-call turns never orphan."""
    clean: list[dict[str, Any]] = []
    for turn in (history or []):
        role = turn.get("role")
        if role not in ("user", "model"):
            continue
        text_parts = [
            {"text": str(p["text"])}
            for p in (turn.get("parts") or [])
            if isinstance(p, dict) and isinstance(p.get("text"), str) and p["text"].strip()
        ]
        if text_parts:
            if clean and clean[-1]["role"] == role:
                clean[-1]["parts"].extend(text_parts)
            else:
                clean.append({"role": role, "parts": text_parts})
    return clean[-8:]


def ask_zora(
    db: vertis.Database,
    vault: vertis.Vault,
    user_text: str | None = None,
    audio_bytes: bytes | None = None,
    audio_mime: str = "audio/ogg",
    weather_summary: str = "",
    history: list[dict[str, Any]] | None = None,
    api_key: str | None = None,
    model: str | None = None,
    llm_caller: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Run one Zora reasoning + tool-execution turn. Returns (reply_text, updated_history)."""
    key = api_key or os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    mdl = model or os.environ.get("ZORA_MODEL") or DEFAULT_GEMINI_MODEL
    call_fn = llm_caller or _default_gemini_call

    system_prompt = build_system_context(db, vault, weather_summary=weather_summary)
    sanitized_history = _sanitize_history(history)
    contents: list[dict[str, Any]] = list(sanitized_history)

    user_parts: list[dict[str, Any]] = []
    if audio_bytes is not None:
        user_parts.append(
            {
                "inline_data": {
                    "mime_type": audio_mime,
                    "data": base64.b64encode(audio_bytes).decode("ascii"),
                }
            }
        )
    if user_text and user_text.strip():
        user_parts.append({"text": user_text.strip()})
    elif audio_bytes is not None:
        user_parts.append({"text": "Listen to this voice message from Urban and respond/act as Zora."})
    else:
        user_parts.append({"text": "Check in briefly."})

    contents.append({"role": "user", "parts": user_parts})
    tools_spec = [{"function_declarations": gemini_tool_declarations()}]

    final_text = ""
    models_to_try = [mdl] + [m for m in FALLBACK_GEMINI_MODELS if m != mdl]
    for _ in range(6):
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": contents,
            "tools": tools_spec,
            "generationConfig": {"temperature": 0.4, "thinkingConfig": {"thinkingBudget": 512}},
        }
        resp = None
        last_err: Exception | None = None
        for cand_model in models_to_try:
            try:
                resp = call_fn(key, cand_model, payload)
                break
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="ignore")
                if e.code == 400 and "thinking" in body.lower():
                    no_think_payload = dict(payload)
                    no_think_payload["generationConfig"] = {"temperature": 0.4}
                    try:
                        resp = call_fn(key, cand_model, no_think_payload)
                        break
                    except Exception as inner_e:
                        last_err = RuntimeError(f"Gemini error ({cand_model}): {inner_e}")
                        continue
                last_err = RuntimeError(f"Gemini HTTP {e.code} ({cand_model}): {body[:200]}")
                if e.code == 400 and sanitized_history:
                    # Drop stale history and retry once cleanly from the current user turn
                    contents = contents[len(sanitized_history):]
                    sanitized_history = []
                    payload["contents"] = contents
                    try:
                        resp = call_fn(key, cand_model, payload)
                        break
                    except Exception as inner_e:
                        last_err = RuntimeError(f"Gemini HTTP 400 recovery error ({cand_model}): {inner_e}")
                        continue
                if e.code in (404, 408, 429, 500, 502, 503, 504):
                    continue
                raise last_err
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = RuntimeError(f"Gemini timeout/network ({cand_model}): {e}")
                continue
        if resp is None:
            raise last_err or RuntimeError("All Gemini models failed")
        cands = resp.get("candidates") or []
        if not cands:
            break
        model_content = cands[0].get("content") or {"role": "model", "parts": []}
        contents.append(model_content)

        parts = model_content.get("parts") or []
        fn_calls = [p["functionCall"] for p in parts if "functionCall" in p]
        text_chunks = [p["text"] for p in parts if "text" in p]

        if not fn_calls:
            final_text = "\n".join(text_chunks).strip()
            break

        fn_responses = []
        for fc in fn_calls:
            fname = fc["name"]
            fargs = fc.get("args") or {}
            try:
                out = _execute_brain_tool(db, vault, fname, fargs)
            except Exception as e:
                out = {"error": str(e)}
            fn_responses.append(
                {
                    "functionResponse": {
                        "name": fname,
                        "response": {"result": out},
                    }
                }
            )
        contents.append({"role": "user", "parts": fn_responses})

    if not final_text:
        final_text = "Done. Check your schedule."
    # Only persist clean user/model text turns; never persist tool call/response turns
    return final_text, _sanitize_history(contents)
