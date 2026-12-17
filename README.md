# Vertis — Local-First Personal AI Runtime & Verus Memory Core

**Vertis** is a lightweight, zero-dependency Python 3 + optional Rust runtime backing **Verus** (SQLite WAL + FTS5 + local Markdown vault) and **Zora** (a Telegram voice/text accountability partner and dynamic calendar conductor powered by Gemini).

Built to run continuously on minimal hardware (e.g. a repurposed Ubuntu laptop or Raspberry Pi) with clean REST, Web UI, and Model Context Protocol (**MCP**) interfaces.

---

## Architecture

```mermaid
flowchart LR
    TG[Telegram Voice & Text] --> ZT[zora_telegram.py]
    ZT --> ZB[zora_brain.py]
    ZB --> GM[Gemini Cascade + SQLite Retry Queue]
    ZB --> VS[vertis.py / Verus Core]
    MCP[MCP HTTP & Stdio Clients] --> VS
    VS --> DB[(SQLite WAL + FTS5)]
    VS --> MD[Markdown Vault]
    VS --> GC[gcal_sync.py]
    VS --> TT[ticktick.py]
    VS --> WX[weather.py]
    VS --> TR[transit.py]
```

### Core Components
* **[vertis.py](vertis.py) & `src/*.rs`** — Central personal OS runtime serving an HTTP dashboard, REST API (`/api/...`), Streamable HTTP MCP (`/mcp`), and Stdio MCP. Stores tasks, projects, active timers, overrun accountability logs, daily pillar/sleep check-ins, exercise ratings, scheduling experiments, calendar blocks, and pending retry messages in SQLite + FTS5-indexed Markdown notes.
* **[zora_brain.py](zora_brain.py)** — Stateful tool-calling agent over `27` Verus/life tools with native `.ogg` voice note input (`inline_data`), connected-block calendar orchestration (`apply_schedule` with non-blocking background Google Calendar sync), TickTick overdue triage, and an automatic multi-model Gemini cascade (`timeout=15s`, retrying across `404 / 408 / 429 / 5xx / TimeoutError`).
* **[ticktick.py](ticktick.py)** — TickTick Open API v1 client + OAuth2 callback handler (`http://127.0.0.1:7331/#ticktick`). Fetches Inbox, active projects, and a configurable someday list (`Once Upon a Time`), groups tasks into `overdue`, `today`, `inbox`, `upcoming`, and `once_upon_a_time`, supports free-tier duration estimates (inline `[45m]` / `~1.5h` tags + Verus `ticktick_meta` overrides), and lets Zora reschedule overdue tasks with logged reasoning.
* **[zora_telegram.py](zora_telegram.py)** — Non-blocking Telegram bot with live `"typing..."` heartbeats, persistent background message queue (`pending_messages`) so transient AI outages never drop messages, time-box overflow alerts, and offline fast slash commands (`/today`, `/plan`, `/weather`, `/stretch`, `/hurt`, `/rate`, `/go`, `/stop`, `/done`, `/check`, `/sleep`).
* **[gcal_sync.py](gcal_sync.py)** — Parallelized Google Calendar reconciler (`ThreadPoolExecutor`) that keeps external non-Zora meetings untouched as busy slots, deduplicates/removes stale Zora-managed blocks, and updates/creates blocks across multiple calendars.
* **[weather.py](weather.py)** — 5-source hyper-local micro-weather engine combining Aviation **METAR/TAF**, **ARSO** 10-minute automated stations (`5 cm` ground temp + `12 h` trace rain delta), **DWD ICON-D2** 2.2 km (`15 min` windows), **Open-Meteo**, **YR / MET Norway**, and live user ground-truth overrides (`report_weather`).
* **[transit.py](transit.py)** — Live Slovenian public transit planner (Slovenske zeleznice rail, Arriva intercity buses, Marprom city buses via IJPP / brezavta.si GTFS-RT) with stop caching, Nominatim geocoding, and calibrated walking times.

---

## Quick Start

### 1. Configure Secrets & Local Overrides (Gitignored)
```bash
cp .env.example .env
mkdir -p data vault
cp -r vault.example/* vault/
```
Fill `.env` with your `GEMINI_API_KEY` and optional `TELEGRAM_BOT_TOKEN`.

Optional local config files in `data/` (never committed):
* `data/calendars.json`:
  ```json
  {
    "personal": "your-personal-calendar-id@group.calendar.google.com",
    "delo": "your-work-calendar-id@group.calendar.google.com",
    "aktivnosti": "your-activity-calendar-id@group.calendar.google.com",
    "exams": "primary"
  }
  ```
* `data/places.json`: custom `"home"` coordinates, local stop aliases, and walking speed calibration for `transit.py` and `weather.py`.

### 2. Initialize & Run Vertis
```bash
# Optional: populate demo tasks & notes
python3 vertis.py seed

# Start HTTP dashboard + REST API + MCP on port 7331
python3 vertis.py serve --bind 127.0.0.1:7331

# Start Zora Telegram bot (requires TELEGRAM_BOT_TOKEN)
python3 zora_telegram.py
```

For headless Linux `systemd` deployment, see [deploy/README.md](deploy/README.md) and [deploy/install.sh](deploy/install.sh).

---

## Verification

Run the zero-dependency Python test suite (uses isolated temp databases, mocked network/LLM callers, and `ZORA_DISABLE_LIVE_GCAL=1`):

```bash
python3 -m unittest -v test_vertis.py
```

*(Optional Rust binary build & tests via `cargo test` if compiling `src/`.)*
