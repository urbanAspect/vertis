#!/usr/bin/env python3
"""Zora Telegram Bridge — Donna-calibrated accountability, adaptive stretches, and schedule conductor.

Zero external dependencies (Python 3.13 stdlib). Runs identically on Windows and Linux hosts.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import gcal_sync
import ticktick
import vertis
import weather
import zora_brain

ROOT = Path(__file__).resolve().parent
ENV_PATH = ROOT / ".env"

# Letališče Edvarda Rusjana Maribor
MARIBOR_LAT = 46.4799
MARIBOR_LON = 15.6861

WORKOUT_BY_WEEKDAY = {
    0: "Upper A (Push/Pull): Banded deficit push-ups on bars 4x8-15 · Door-anchor rows (15+5kg) 4x12-15 · Pike push-ups 3x8-12 · Single-arm DB row 3x12-15 · Lateral raises + band pushdowns.",
    1: "Easy Run + Mobility: 5-6 km slow recovery run before sunset (swap indoor strength if raining) + 10 min hip/hamstring/calf stretch + right elbow rehab.",
    2: "Lower + Core A (or 5-6 km Easy Run while dry): Bulgarian split squats (11kg/hand, 3s down) 4x10-14 · Single-leg DB RDL 4x10-12 · Banded bench glute bridge 3x15 · Single-leg calf raises 3x15-20 · Pallof press + hollow hold.",
    3: "Active Recovery + Deep Stretch: 25-35 min walk or easy jog + 15 min full-body mobility + right elbow rehab.",
    4: "Upper B (Hypertrophy): Single-arm neutral DB bench + 5kg band 4x10-15 · Door-anchor lat pulldown 4x12-15 · DB flyes (3s down) 3x12-15 · Face pulls 3x15-20 · DB hammer curls + overhead band tricep ext.",
    5: "Quality Run: 45-70 min long easy or progressive tempo run in daylight + 10 min post-run stretch.",
    6: "Lower + Core B: Heel-elevated goblet squat (DB+15kg band) 4x12-15 · Reverse lunges 3x12 · Banded hamstring curls 3x15 · Push-up bar L-sit + weighted side planks.",
}


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def save_env_key(path: Path, key: str, value: str) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    updated = False
    new_lines = []
    for line in lines:
        if line.strip().startswith(f"{key}="):
            new_lines.append(f"{key}={value}")
            updated = True
        else:
            new_lines.append(line)
    if not updated:
        new_lines.append(f"{key}={value}")
    path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def fetch_maribor_forecast(db: vertis.Database | None = None, force_refresh: bool = False) -> dict[str, Any]:
    try:
        return weather.get_local_weather(
            place="home",
            cache_dir=ROOT / "data",
            db=db,
            force_refresh=force_refresh,
        )
    except Exception:
        return {
            "temp_c": None,
            "rain_prob": 0,
            "wind_kmh": 0,
            "is_wet": False,
            "ground_wet": False,
            "sunset_hhmm": "16:10",
            "summary": "Maribor Airport weather unreachable right now (default sunset ~16:10).",
        }


def fetch_maribor_weather(db: vertis.Database | None = None) -> str:
    return fetch_maribor_forecast(db=db)["summary"]


class TelegramBot:
    def __init__(self, token: str, chat_id: str | None, db: vertis.Database, vault: vertis.Vault):
        self.token = token
        self.chat_id = chat_id
        self.db = db
        self.vault = vault
        self.base = f"https://api.telegram.org/bot{token}"
        self._alerted_timers: set[int] = set()
        self._last_dawn_date: str | None = None
        self._last_night_date: str | None = None
        self._last_overrun_log_id: int | None = None
        self._history: list[dict[str, Any]] = []
        self._turn_lock = threading.Lock()
        self._poll_down = False

    def _start_typing(self, chat_id: str | int) -> threading.Event:
        stop_ev = threading.Event()

        def _beat() -> None:
            while not stop_ev.is_set():
                try:
                    req = urllib.request.Request(
                        f"{self.base}/sendChatAction",
                        data=json.dumps({"chat_id": chat_id, "action": "typing"}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    urllib.request.urlopen(req, timeout=5).close()
                except Exception:
                    pass
                stop_ev.wait(4.0)

        threading.Thread(target=_beat, daemon=True).start()
        return stop_ev

    def download_voice(self, file_id: str) -> bytes:
        info = self.api("getFile", {"file_id": file_id}, timeout=20)
        file_path = info["result"]["file_path"]
        file_url = f"https://api.telegram.org/file/bot{self.token}/{file_path}"
        with urllib.request.urlopen(file_url, timeout=25) as r:
            return r.read()

    def _run_ai_turn(self, chat_id: str, text: str | None = None, audio_bytes: bytes | None = None, audio_mime: str = "audio/ogg") -> None:
        env = load_env(ENV_PATH)
        key = os.environ.get("GEMINI_API_KEY") or env.get("GEMINI_API_KEY")
        if not key:
            if audio_bytes is not None:
                self.send(
                    chat_id,
                    "Got your voice note, but `GEMINI_API_KEY` isn't in `.env` yet. Add it to enable voice notes + AI smart scheduling—slash commands (`/today`, `/plan`, `/go`, `/done`, `/stretch`, `/hurt`) work right now.",
                )
            else:
                self.send(
                    chat_id,
                    "Fast-command mode (add `GEMINI_API_KEY` to `.env` for natural chat, voice notes & AI connected-block scheduling).\n"
                    "Commands: /morning · /plan · /today · /stretch · /hurt <area> · /rate <id> <1-5> · /go <id> · /stop · /done <id> · /check",
                )
            return
        t0 = time.time()
        stop_typing = self._start_typing(chat_id)
        try:
            wx = fetch_maribor_forecast(db=self.db)
            reply, new_hist = zora_brain.ask_zora(
                self.db,
                self.vault,
                user_text=text,
                audio_bytes=audio_bytes,
                audio_mime=audio_mime,
                weather_summary=wx["summary"],
                history=self._history,
                api_key=key,
                model=env.get("ZORA_MODEL") or None,
            )
            self._history = new_hist
            sys.stderr.write(f"[zora-tg] ai turn ok in {time.time()-t0:.2f}s (model={env.get('ZORA_MODEL') or zora_brain.DEFAULT_GEMINI_MODEL})\n")
            self.send(chat_id, reply)
        except Exception as e:
            sys.stderr.write(f"[zora-tg] ai turn err after {time.time()-t0:.2f}s (queued for auto-retry): {e}\n")
            audio_b64 = base64.b64encode(audio_bytes).decode("ascii") if audio_bytes is not None else None
            self.db.enqueue_pending_message(
                chat_id=chat_id,
                user_text=text,
                audio_b64=audio_b64,
                audio_mime=audio_mime,
                last_error=str(e),
                retry_delay_sec=15,
            )
            self.send(
                chat_id,
                "Just a second — AI models are temporarily congested. I caught your message and I'll reply as soon as a slot opens up.",
            )
        finally:
            stop_typing.set()

    def handle_message(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        cid = chat.get("id")
        if cid is None:
            return
        chat_id = str(cid)
        if self.chat_id is None:
            self.chat_id = chat_id
            save_env_key(ENV_PATH, "TELEGRAM_CHAT_ID", chat_id)
            sys.stderr.write(f"[zora-tg] Locked to chat_id={chat_id}\n")
        elif chat_id != str(self.chat_id):
            return

        voice = msg.get("voice") or msg.get("audio")
        text = msg.get("text") or msg.get("caption")
        if voice:
            sys.stderr.write(f"[zora-tg] voice msg from {chat_id}\n")
            try:
                audio = self.download_voice(voice["file_id"])
                mime = voice.get("mime_type") or "audio/ogg"
                self._run_ai_turn(chat_id, text=text, audio_bytes=audio, audio_mime=mime)
            except Exception as e:
                sys.stderr.write(f"[zora-tg] voice err: {e}\n")
                self.send(chat_id, f"Couldn't fetch voice note: {e}")
            return

        if text:
            sys.stderr.write(f"[zora-tg] msg from {chat_id}: {text.strip()[:80]!r}\n")
            self.handle_text(chat_id, text)

    def _handle_message_safe(self, msg: dict[str, Any]) -> None:
        with self._turn_lock:
            try:
                self.handle_message(msg)
            except Exception as e:
                sys.stderr.write(f"[zora-tg] unhandled message err: {e}\n")

    def api(self, method: str, payload: dict[str, Any] | None = None, timeout: int = 35) -> dict[str, Any]:
        url = f"{self.base}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    url,
                    data=data,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception as e:
                last_err = e
                time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(f"Telegram API {method} failed after 3 attempts: {last_err}")

    def send(self, chat_id: str | int, text: str) -> None:
        try:
            self.api("sendMessage", {"chat_id": chat_id, "text": text})
        except Exception as e:
            sys.stderr.write(f"[zora-tg] send error: {e}\n")

    def format_stretch(self, sore_area: str | None = None) -> str:
        res = self.db.get_morning_stretch(sore_area=sore_area, limit=4)
        header = (
            f"Swapped stretches for {res['sore_area']} (~{res['total_minutes']} min):"
            if res["sore_area"]
            else f"Morning Wake-Up Stretch (~{res['total_minutes']} min):"
        )
        lines = [header]
        for ex in res["exercises"]:
            lines.append(f"  [#{ex['id']}] {ex['name']} ({ex['duration_min']}m) — {ex['instructions']}")
        lines.append("\nRate with `/rate <id> <1-5>` or tell me `/hurt legs` if something feels off.")
        return "\n".join(lines)

    def format_plan(self, resync: bool = True) -> str:
        wx = fetch_maribor_forecast(db=self.db)
        if resync:
            synced = gcal_sync.reschedule_and_sync(self.db, weather=wx)
            plan = synced["plan"]
            acts = synced["sync_actions"]
            sync_note = (
                f"Calendar updated (moved {acts['updated']}, added {acts['created']}, cleared {acts['deleted']})"
                if synced["gcal_synced"]
                else "Local Verus schedule updated"
            )
        else:
            plan = self.db.plan_day(weather=wx)
            sync_note = "Preview"

        lines = [
            f"Zora — Live Schedule ({plan['date']})",
            f"{wx['summary']}",
            sync_note,
            "",
        ]
        for b in plan["blocks"]:
            lines.append(f"{b['start']}–{b['end']}  [{b['calendar']}]  {b['title']}")
        lines.append("\nReply `/go <id>` to start, `/done <id>` when finished (auto-reflows your day).")
        return "\n".join(lines)

    def format_today(self, include_weather: bool = True) -> str:
        snap = self.db.get_today()
        lines = [f"Zora — {snap['date']}"]
        if include_weather:
            lines.append(fetch_maribor_weather(db=self.db))

        active = snap.get("active_timer")
        if active:
            sec = vertis.calc_duration_sec(active["started_at"], datetime.now(timezone.utc))
            lines.append(f"⏱ On the clock: {active['label']} ({sec // 60}m elapsed)")
        else:
            lines.append("⏱ Clock is idle. Pick #1 and move.")

        open_tasks = [t for t in snap["tasks"] if t["status"] != "done"]
        if ticktick.is_connected(ROOT / "data"):
            try:
                tt = ticktick.get_triage_overview(data_dir=ROOT / "data", db=self.db)
                sm = tt.get("summary") or {}
                lines.append(
                    f"\nTickTick: {sm.get('overdue_count', 0)} overdue · {sm.get('today_count', 0)} today · "
                    f"{sm.get('inbox_count', 0)} inbox · {sm.get('once_upon_a_time_count', 0)} Once Upon a Time"
                )
                for x in (tt.get("overdue") or [])[:4]:
                    lines.append(f"  [OVERDUE {x.get('due_date')}] {x['title']} (~{x['duration_min']}m)")
                for x in (tt.get("today") or [])[:5]:
                    lines.append(f"  [TODAY] {x['title']} (~{x['duration_min']}m)")
            except Exception:
                pass
        lines.append("\nLocal Priorities:")
        for t in open_tasks[:6]:
            box = f" [{t['time_budget_min']}m]" if t.get("time_budget_min") else ""
            pil = f" ({t['pillar']})" if t.get("pillar") else ""
            lines.append(f"  #{t['id']} P{t['priority']} {t['title']}{box}{pil}")

        pillars = snap["checkin"].get("pillars", {})
        hit = [k for k in ("money", "body", "soul", "knowledge", "network") if pillars.get(k)]
        sleep_h = snap["checkin"].get("sleep_hours")
        sleep_str = f"{sleep_h}h" if sleep_h is not None else "missing"
        lines.append(f"\nPillars: {', '.join(hit) if hit else 'none yet'} | Sleep: {sleep_str}")
        lines.append("Commands: /morning · /triage · /plan · /stretch · /hurt <area> · /rate <id> <1-5> · /go <id> · /stop [reason] · /done <id> · /check")
        return "\n".join(lines)

    def handle_text(self, chat_id: str, text: str) -> None:
        if self.chat_id is None:
            self.chat_id = chat_id
            save_env_key(ENV_PATH, "TELEGRAM_CHAT_ID", chat_id)
            sys.stderr.write(f"[zora-tg] Locked to chat_id={chat_id}\n")
        elif str(chat_id) != str(self.chat_id):
            return

        msg = text.strip()
        lower = msg.lower()

        if lower in ("/start", "/today", "today"):
            self.send(chat_id, self.format_today(include_weather=True))
            return

        if lower in ("/weather", "/w"):
            wx = fetch_maribor_forecast(db=self.db, force_refresh=True)
            sig = ", ".join(wx.get("signals") or []) or "none"
            slots = ", ".join(wx.get("next_2h_wet_windows") or []) or "none"
            self.send(
                chat_id,
                f"{wx['summary']}\n\nState: {wx.get('precipitation_state')} | Ground wet: {wx.get('ground_wet')} | Signals: {sig}\nNext 2h wet slots: {slots}",
            )
            return

        if lower in ("/triage", "/tt", "/ticktick"):
            if not ticktick.is_connected(ROOT / "data"):
                self.send(
                    chat_id,
                    "TickTick isn't connected yet. Open http://127.0.0.1:7331/#ticktick on your laptop to authorize it.",
                )
                return
            self._run_ai_turn(
                chat_id,
                text=(
                    "Run a full TickTick morning triage and day plan right now: "
                    "check every overdue task against today's workload and live weather, move each overdue task to today or a better later day in TickTick with a clear reason, "
                    "then plan my day around today's tasks (pulling from Inbox if light, and only touching Once Upon a Time if I'm genuinely empty) and call apply_schedule."
                ),
            )
            return

        if lower == "/morning":
            wk = WORKOUT_BY_WEEKDAY[datetime.now().weekday()]
            self.send(
                chat_id,
                f"Good morning. Stop checking feeds and look at the day.\n\n"
                f"{fetch_maribor_weather(db=self.db)}\n\n"
                f"{self.format_stretch()}\n\n"
                f"Today's Body Plan:\n{wk}",
            )
            if ticktick.is_connected(ROOT / "data"):
                self._run_ai_turn(
                    chat_id,
                    text=(
                        "Morning TickTick check: inspect overdue tasks from yesterday/earlier, reason through whether each fits today (checking remaining time, today's TickTick tasks, and live weather), "
                        "reschedule them in TickTick with clear reasons, and build today's connected-block schedule via apply_schedule. "
                        "If today is empty, pull from Inbox; only mention Once Upon a Time if I'm truly free."
                    ),
                )
            else:
                self.send(chat_id, "Run `/plan` when you want the time-blocked calendar sequence (or connect TickTick at http://127.0.0.1:7331/#ticktick).")
            return

        if lower in ("/plan", "/reschedule"):
            self.send(chat_id, self.format_plan(resync=True))
            return

        if lower == "/stretch":
            self.send(chat_id, self.format_stretch())
            return

        if lower.startswith("/hurt "):
            area = msg.split(None, 1)[1].strip()
            self.send(chat_id, self.format_stretch(sore_area=area))
            return

        if lower.startswith("/rate "):
            parts = msg.split()
            if len(parts) < 3:
                self.send(chat_id, "Format: `/rate <exercise_id> <1-5> [sore_area]`")
                return
            try:
                ex_ref = parts[1].lstrip("#")
                rating = int(parts[2])
                sore = parts[3] if len(parts) > 3 else None
                res = self.db.rate_exercise(ex_ref, rating, sore_area=sore)
                reply = f"Logged {rating}/5 for {res['rated']}."
                if res["suggested_swaps"]:
                    swaps = "\n".join(f"  [#{s['id']}] {s['name']} — {s['instructions']}" for s in res["suggested_swaps"])
                    reply += f"\nSwapping that out. Do these instead:\n{swaps}"
                else:
                    reply += " Good—keeping that in rotation."
                self.send(chat_id, reply)
            except Exception as e:
                self.send(chat_id, f"Couldn't rate: {e}")
            return

        if lower == "/workout":
            wk = WORKOUT_BY_WEEKDAY[datetime.now().weekday()]
            self.send(chat_id, f"Body Pillar today:\n{wk}\n\nDo it in daylight if running. No excuses.")
            return

        if lower.startswith("/exp "):
            parts = msg.split(None, 3)
            if len(parts) < 3:
                self.send(chat_id, "Format: `/exp <morning|afternoon|evening> <1-5> [notes]`")
                return
            try:
                variant = parts[1]
                rating = int(parts[2])
                notes = parts[3] if len(parts) > 3 else ""
                res = self.db.log_experiment("workout_slot", variant, rating, notes)
                best = res["summary"][0]
                self.send(
                    chat_id,
                    f"Experiment logged: {variant} = {rating}/5. Current leader: {best['variant']} ({best['avg_rating']} avg across {best['trials']} trials).",
                )
            except Exception as e:
                self.send(chat_id, f"Couldn't log experiment: {e}")
            return

        if lower == "/check":
            rep = self.db.get_accountability_report()
            self.send(chat_id, f"Zora Check:\n{rep['zora_callout']}")
            return

        if lower.startswith("/go ") or lower.startswith("/start_task "):
            arg = msg.split(None, 1)[1].strip().lstrip("#")
            try:
                tid = int(arg)
                res = self.db.start_timer(task_id=tid)
                started = res["started"]
                self.send(
                    chat_id,
                    f"Clock's running on #{tid}: {started['label']}. Reflowing the rest of your day...\n\n{self.format_plan(resync=True)}",
                )
            except Exception as e:
                self.send(chat_id, f"Couldn't start #{arg}: {e}")
            return

        if lower == "/stop" or lower.startswith("/stop "):
            notes = msg.split(None, 1)[1].strip() if " " in msg else None
            res = self.db.stop_timer(notes)
            stopped = res.get("stopped")
            if stopped:
                mins = max(1, (stopped.get("duration_sec") or 0) // 60)
                task_id = stopped.get("task_id")
                budget = None
                if task_id:
                    tasks = self.db.list_tasks()
                    match = next((t for t in tasks if t["id"] == task_id), None)
                    budget = match.get("time_budget_min") if match else None
                if budget and mins > budget and not notes:
                    self._last_overrun_log_id = stopped["id"]
                    self.send(
                        chat_id,
                        f"Stopped '{stopped['label']}' at {mins}m — you budgeted {budget}m. What dragged? Reply `/reason <why>`.\n\n{self.format_plan(resync=True)}",
                    )
                else:
                    if budget and mins > budget and notes:
                        self.db.log_overrun_reason(stopped["id"], notes)
                    self.send(chat_id, f"Stopped '{stopped['label']}' at {mins}m. Reflowed:\n\n{self.format_plan(resync=True)}")
            else:
                self.send(chat_id, "Nothing was running. Don't pretend you were on the clock.")
            return

        if lower.startswith("/reason "):
            reason = msg.split(None, 1)[1].strip()
            if self._last_overrun_log_id:
                self.db.log_overrun_reason(self._last_overrun_log_id, reason)
                self._last_overrun_log_id = None
                self.send(chat_id, "Logged. Next time cut scope before the box ends, not after.")
            else:
                self.send(chat_id, "No pending overrun to explain.")
            return

        if lower.startswith("/done "):
            arg = msg.split(None, 1)[1].strip().lstrip("#")
            try:
                tid = int(arg)
                t = self.db.complete_task(tid)
                self.send(chat_id, f"Done: #{tid} {t['title']}. Slot freed—moving the next block up.\n\n{self.format_plan(resync=True)}")
            except Exception as e:
                self.send(chat_id, f"Couldn't complete #{arg}: {e}")
            return

        if lower.startswith("/sleep "):
            try:
                hrs = float(msg.split(None, 1)[1].strip())
                self.db.log_daily_checkin(sleep_hours=hrs)
                if hrs >= 7.0:
                    self.send(chat_id, f"{hrs}h logged. You met your floor—no coasting today.")
                else:
                    self.send(chat_id, f"{hrs}h logged. Below 7h—don't touch low-value work tonight, lights out on time.")
            except Exception:
                self.send(chat_id, "Send like: `/sleep 7.5`")
            return

        if lower.startswith("/pillar "):
            p = msg.split(None, 1)[1].strip().lower()
            valid = {"money", "body", "soul", "knowledge", "network"}
            if p not in valid:
                self.send(chat_id, "Pick one: money, body, soul, knowledge, network")
                return
            self.db.log_daily_checkin(pillars={p: True})
            if p == "body":
                self.send(chat_id, f"BODY done. Clearing workout slot and pulling priorities forward.\n\n{self.format_plan(resync=True)}")
            else:
                self.send(chat_id, f"{p.upper()} marked done.")
            return

        if lower.startswith("/del ") or lower.startswith("/rm "):
            arg = msg.split(None, 1)[1].strip().lstrip("#")
            try:
                tid = int(arg)
                removed = self.db.delete_task(tid)
                self.send(chat_id, f"Removed #{tid}: {removed['title']}.\n\n{self.format_plan(resync=True)}")
            except Exception as e:
                self.send(chat_id, f"Couldn't delete #{arg}: {e}")
            return

        if lower.startswith("/add "):
            title = msg.split(None, 1)[1].strip()
            t = self.db.add_task({"title": title, "priority": 2})
            self.send(chat_id, f"Added #{t['id']}: {t['title']} (P2). Rescheduled:\n\n{self.format_plan(resync=True)}")
            return

        self._run_ai_turn(chat_id, text=msg)

    def _process_pending_messages(self) -> None:
        due = self.db.list_due_pending_messages()
        if not due:
            return
        env = load_env(ENV_PATH)
        key = os.environ.get("GEMINI_API_KEY") or env.get("GEMINI_API_KEY")
        if not key:
            return
        with self._turn_lock:
            for item in due:
                try:
                    wx = fetch_maribor_forecast(db=self.db)
                    audio = base64.b64decode(item["audio_b64"]) if item.get("audio_b64") else None
                    reply, new_hist = zora_brain.ask_zora(
                        self.db,
                        self.vault,
                        user_text=item.get("user_text"),
                        audio_bytes=audio,
                        audio_mime=item.get("audio_mime") or "audio/ogg",
                        weather_summary=wx["summary"],
                        history=self._history,
                        api_key=key,
                        model=env.get("ZORA_MODEL") or None,
                    )
                    self._history = new_hist
                    self.db.mark_pending_done(item["id"])
                    sys.stderr.write(f"[zora-tg] pending msg #{item['id']} recovered after {item['attempts']} attempts\n")
                    self.send(item["chat_id"], reply)
                except Exception as e:
                    upd = self.db.reschedule_pending_message(item["id"], str(e))
                    sys.stderr.write(f"[zora-tg] pending msg #{item['id']} retry failed (attempt {upd['attempts']}): {e}\n")
                    if upd["status"] == "failed":
                        self.send(
                            item["chat_id"],
                            "The AI models stayed unavailable for 30 minutes—ping me again when ready, or use `/today`, `/plan`, `/weather` right away.",
                        )

    def heartbeat_loop(self) -> None:
        tick = 0
        while True:
            try:
                self._process_pending_messages()
                if tick % 6 == 0 and self.chat_id:
                    now_local = datetime.now()
                    today_str = now_local.strftime("%Y-%m-%d")

                    # 1. Time-box overflow alert + live auto-reflow
                    snap = self.db.get_today()
                    active = snap.get("active_timer")
                    if active and active["id"] not in self._alerted_timers and active.get("task_id"):
                        task = next((t for t in snap["tasks"] if t["id"] == active["task_id"]), None)
                        budget = task.get("time_budget_min") if task else None
                        if budget:
                            elapsed_min = vertis.calc_duration_sec(active["started_at"], datetime.now(timezone.utc)) // 60
                            if elapsed_min >= budget:
                                self._alerted_timers.add(active["id"])
                                self._last_overrun_log_id = active["id"]
                                self.send(
                                    self.chat_id,
                                    f"⏱ Time's up ({budget}m) on '{active['label']}'. Wrap it now with `/stop <why>` — pushing downstream blocks forward.\n\n{self.format_plan(resync=True)}",
                                )

                    # 2. 08:00 Dawn Brief
                    if now_local.hour == 8 and self._last_dawn_date != today_str:
                        self._last_dawn_date = today_str
                        self.handle_text(self.chat_id, "/morning")

                    # 3. 22:30 Sleep Floor Call
                    if now_local.hour == 22 and now_local.minute >= 30 and self._last_night_date != today_str:
                        self._last_night_date = today_str
                        self.send(
                            self.chat_id,
                            "22:30. Screen off, log `/sleep` tomorrow morning, and stop pretending you'll finish one more thing tonight.",
                        )
            except Exception as e:
                sys.stderr.write(f"[zora-tg] heartbeat error: {e}\n")
            tick = (tick + 1) % 6
            time.sleep(10)

    def run(self) -> None:
        threading.Thread(target=self.heartbeat_loop, daemon=True).start()
        offset = 0
        sys.stderr.write("[zora-tg] Zora Telegram bot online and listening...\n")
        while True:
            try:
                res = self.api("getUpdates", {"offset": offset, "timeout": 25}, timeout=35)
                if self._poll_down:
                    self._poll_down = False
                    sys.stderr.write("[zora-tg] polling recovered\n")
                for upd in res.get("result", []):
                    offset = upd["update_id"] + 1
                    msg = upd.get("message") or {}
                    if msg:
                        threading.Thread(
                            target=self._handle_message_safe,
                            args=(msg,),
                            daemon=True,
                        ).start()
            except Exception as e:
                if not self._poll_down:
                    self._poll_down = True
                    sys.stderr.write(f"[zora-tg] poll error: {e}\n")
                time.sleep(5)


def main() -> None:
    env = load_env(ENV_PATH)
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or env.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.stderr.write(
            f"Missing TELEGRAM_BOT_TOKEN. Add TELEGRAM_BOT_TOKEN=<your_token> to {ENV_PATH}\n"
        )
        sys.exit(1)
    chat_id = os.environ.get("TELEGRAM_CHAT_ID") or env.get("TELEGRAM_CHAT_ID")
    db = vertis.Database(ROOT / "data" / "verus.db")
    vault = vertis.Vault(ROOT / "vault")
    bot = TelegramBot(token, chat_id, db, vault)
    bot.run()


if __name__ == "__main__":
    main()
