"""TickTick Open API v1 client, OAuth2 manager, and smart overdue/day triage engine.

Zero external dependencies (Python stdlib urllib + concurrent.futures).
Stores OAuth credentials & tokens strictly in gitignored `data/ticktick_token.json`
(or `.env` variables) and pairs TickTick Free Tier tasks with local duration estimates
and triage reasoning persisted in Verus SQLite (`ticktick_meta`).
"""

from __future__ import annotations

import base64
import concurrent.futures
import datetime as dt
import json
import os
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

import transit

API_BASE = "https://api.ticktick.com/open/v1"
OAUTH_AUTHORIZE_URL = "https://ticktick.com/oauth/authorize"
OAUTH_TOKEN_URL = "https://ticktick.com/oauth/token"
OAUTH_SCOPES = "tasks:read tasks:write"
USER_AGENT = "VertisZora/1.0 (+https://github.com/urbanAspect/vertis)"

PRIORITY_LABELS = {0: "none", 1: "low", 3: "medium", 5: "high"}
VERTIS_TO_TICKTICK_PRIORITY = {1: 5, 2: 3, 3: 1, 4: 0, 5: 0}

OUTDOOR_KEYWORDS = (
    "run",
    "jog",
    "walk",
    "bike",
    "cycle",
    "outside",
    "outdoor",
    "garden",
    "mow",
    "wash car",
    "car",
    "grocery",
    "groceries",
    "shop",
    "store",
    "post office",
    "bank",
    "maribor",
    "feri",
    "commute",
    "train",
    "bus",
    "tek",
    "zunaj",
    "trgovin",
    "avto",
)

QUICK_COMM_KEYWORDS = (
    "call",
    "text",
    "email",
    "mail",
    "reply",
    "send",
    "pay",
    "book",
    "contact",
    "check",
    "ping",
    "message",
    "poklic",
    "odpis",
    "poslji",
)

LIGHT_ADMIN_KEYWORDS = (
    "review",
    "clean",
    "order",
    "buy",
    "tidy",
    "setup",
    "backup",
    "update",
    "wrap",
    "gift",
    "card",
    "pick",
    "vacuum",
    "pregled",
    "posprav",
)

DEEP_WORK_KEYWORDS = (
    "write",
    "build",
    "research",
    "study",
    "read",
    "design",
    "implement",
    "document",
    "plan",
    "proposal",
    "thesis",
    "praxis",
    "code",
    "debug",
    "video",
    "workout",
    "strength",
    "run",
    "training",
    "razisk",
    "napis",
    "preber",
)


def _token_file(data_dir: Path | None) -> Path:
    base = Path(data_dir) if data_dir else (Path(__file__).resolve().parent / "data")
    return base / "ticktick_token.json"


def load_config(data_dir: Path | None = None) -> dict[str, Any]:
    """Load TickTick config/tokens from gitignored data/ticktick_token.json + env overrides."""
    cfg: dict[str, Any] = {
        "client_id": "",
        "client_secret": "",
        "access_token": "",
        "refresh_token": "",
        "redirect_uri": "http://127.0.0.1:7331/ticktick/callback",
        "someday_list": "once upon a time",
    }
    tf = _token_file(data_dir)
    if tf.exists():
        try:
            stored = json.loads(tf.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                cfg.update(stored)
        except Exception:
            pass
    for key, env_key in (
        ("client_id", "TICKTICK_CLIENT_ID"),
        ("client_secret", "TICKTICK_CLIENT_SECRET"),
        ("access_token", "TICKTICK_ACCESS_TOKEN"),
        ("refresh_token", "TICKTICK_REFRESH_TOKEN"),
        ("redirect_uri", "TICKTICK_REDIRECT_URI"),
        ("someday_list", "TICKTICK_SOMEDAY_LIST"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            cfg[key] = val
    return cfg


def save_config(data_dir: Path | None, patch: dict[str, Any]) -> dict[str, Any]:
    tf = _token_file(data_dir)
    cur = load_config(data_dir)
    for k, v in patch.items():
        if v is not None:
            cur[k] = v
    tf.parent.mkdir(parents=True, exist_ok=True)
    tf.write_text(json.dumps(cur, indent=2, ensure_ascii=False), encoding="utf-8")
    return cur


def status_summary(data_dir: Path | None = None) -> dict[str, Any]:
    cfg = load_config(data_dir)
    return {
        "connected": bool(cfg.get("access_token")),
        "has_oauth_client": bool(cfg.get("client_id") and cfg.get("client_secret")),
        "redirect_uri": cfg.get("redirect_uri") or "http://127.0.0.1:7331/ticktick/callback",
        "someday_list": cfg.get("someday_list") or "once upon a time",
        "expires_at": cfg.get("expires_at"),
        "developer_portal": "https://developer.ticktick.com/manage",
    }


def is_connected(data_dir: Path | None = None) -> bool:
    return bool(load_config(data_dir).get("access_token"))


def build_authorize_url(
    data_dir: Path | None = None,
    redirect_uri: str | None = None,
) -> str:
    cfg = load_config(data_dir)
    cid = (cfg.get("client_id") or "").strip()
    if not cid:
        raise ValueError(
            "Missing TICKTICK_CLIENT_ID. Register an app at https://developer.ticktick.com/manage and save Client ID + Client Secret first."
        )
    redir = (redirect_uri or cfg.get("redirect_uri") or "http://127.0.0.1:7331/ticktick/callback").strip()
    state = secrets.token_urlsafe(16)
    save_config(data_dir, {"oauth_state": state, "redirect_uri": redir})
    qs = urllib.parse.urlencode(
        {
            "client_id": cid,
            "scope": OAUTH_SCOPES,
            "state": state,
            "redirect_uri": redir,
            "response_type": "code",
        }
    )
    return f"{OAUTH_AUTHORIZE_URL}?{qs}"


def _default_http(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes | None = None,
    timeout: int = 12,
) -> Any:
    req_headers = {"User-Agent": USER_AGENT, **headers}
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            if not raw:
                return {}
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"TickTick HTTP {e.code} ({method} {url}): {detail}") from e


def exchange_code(
    data_dir: Path | None,
    code: str,
    state: str | None = None,
    redirect_uri: str | None = None,
    http_req: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    cfg = load_config(data_dir)
    cid = (cfg.get("client_id") or "").strip()
    secret = (cfg.get("client_secret") or "").strip()
    if not cid or not secret:
        raise ValueError("Missing TickTick client_id or client_secret")
    expected_state = cfg.get("oauth_state")
    if expected_state and state and state != expected_state:
        raise ValueError("OAuth state mismatch — please restart TickTick connect")
    redir = (redirect_uri or cfg.get("redirect_uri") or "http://127.0.0.1:7331/ticktick/callback").strip()

    basic = base64.b64encode(f"{cid}:{secret}".encode("utf-8")).decode("ascii")
    form = urllib.parse.urlencode(
        {
            "code": code.strip(),
            "grant_type": "authorization_code",
            "scope": OAUTH_SCOPES,
            "redirect_uri": redir,
            "client_id": cid,
            "client_secret": secret,
        }
    ).encode("utf-8")
    req_fn = http_req or _default_http
    tok = req_fn(
        "POST",
        OAUTH_TOKEN_URL,
        {
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        form,
    )
    access = tok.get("access_token")
    if not access:
        raise RuntimeError(f"TickTick token exchange did not return access_token: {tok}")
    expires_in = int(tok.get("expires_in") or 0)
    expires_at = (
        (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=expires_in)).isoformat()
        if expires_in > 0
        else None
    )
    save_config(
        data_dir,
        {
            "access_token": access,
            "refresh_token": tok.get("refresh_token") or cfg.get("refresh_token") or "",
            "expires_at": expires_at,
            "oauth_state": "",
        },
    )
    return status_summary(data_dir)


def _api_call(
    data_dir: Path | None,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    http_req: Callable[..., Any] | None = None,
) -> Any:
    cfg = load_config(data_dir)
    token = (cfg.get("access_token") or "").strip()
    if not token:
        raise RuntimeError(
            "TickTick is not connected yet. Open http://127.0.0.1:7331/ (TickTick tab) to log in."
        )
    req_fn = http_req or _default_http
    url = f"{API_BASE}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    body: bytes | None = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    return req_fn(method, url, headers, body)


def parse_inline_duration(title: str, content: str = "") -> int | None:
    """Extract optional inline duration tags like [45m], (30m), ~1.5h, or dur:60m."""
    hay = f"{title} {content}"
    m_hr = re.search(r"(?:\[|\(|~|dur:\s*)(\d+(?:\.\d+)?)\s*h(?:r|rs|our|ours)?(?:\]|\)|\b)", hay, re.I)
    if m_hr:
        return max(5, min(480, int(round(float(m_hr.group(1)) * 60))))
    m_min = re.search(r"(?:\[|\(|~|dur:\s*)(\d{1,3})\s*(?:m|min|mins)(?:\]|\)|\b)", hay, re.I)
    if m_min:
        return max(5, min(480, int(m_min.group(1))))
    return None


def estimate_duration(
    title: str,
    content: str = "",
    verus_override_min: int | None = None,
) -> tuple[int, str]:
    inline = parse_inline_duration(title, content)
    if inline is not None:
        return inline, "tag"
    if verus_override_min is not None and int(verus_override_min) > 0:
        return int(verus_override_min), "verus_override"
    low = transit.normalize_text(f"{title} {content}")
    if any(k in low for k in QUICK_COMM_KEYWORDS):
        return 15, "estimated"
    if any(k in low for k in DEEP_WORK_KEYWORDS):
        return 45, "estimated"
    if any(k in low for k in LIGHT_ADMIN_KEYWORDS):
        return 25, "estimated"
    return 30, "estimated"


def _parse_local_date(iso_str: str | None) -> str | None:
    if not iso_str:
        return None
    s = str(iso_str).strip()
    if not s:
        return None
    tz = transit.slovenia_tz()
    try:
        # Handle TickTick offsets like +0000 or .000+0000
        cleaned = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s).replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(cleaned)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(tz)
        return parsed.strftime("%Y-%m-%d")
    except Exception:
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return s[:10]
        return None


def format_ticktick_date(date_str: str, time_hhmm: str | None = None) -> tuple[str, bool]:
    """Format YYYY-MM-DD (and optional HH:MM) to TickTick's yyyy-MM-dd'T'HH:mm:ss+HHMM string."""
    tz = transit.slovenia_tz()
    d = dt.date.fromisoformat(date_str.strip()[:10])
    if time_hhmm and ":" in time_hhmm:
        hh, mm = [int(x) for x in time_hhmm.strip().split(":")[:2]]
        local_dt = dt.datetime(d.year, d.month, d.day, hh, mm, 0, tzinfo=tz)
        is_all_day = False
    else:
        local_dt = dt.datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
        is_all_day = True
    offset = local_dt.strftime("%z") or "+0100"
    return local_dt.strftime(f"%Y-%m-%dT%H:%M:%S{offset}"), is_all_day


def _is_outdoor_hint(title: str, content: str) -> bool:
    low = transit.normalize_text(f"{title} {content}")
    return any(k in low for k in OUTDOOR_KEYWORDS)


def _is_someday_list(list_name: str, configured_someday: str) -> bool:
    norm = transit.normalize_text(list_name)
    target = transit.normalize_text(configured_someday or "once upon a time")
    return bool(
        (target and target in norm)
        or "once upon a time" in norm
        or norm in ("someday", "someday/maybe", "maybe", "nekoc", "enkrat")
    )


def get_triage_overview(
    data_dir: Path | None = None,
    db: Any | None = None,
    today_str: str | None = None,
    http_req: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Fetch all active TickTick lists & tasks and group into overdue, today, inbox, once_upon_a_time, upcoming."""
    cfg = load_config(data_dir)
    if not cfg.get("access_token"):
        return {
            "connected": False,
            "error": "TickTick not connected yet. Open http://127.0.0.1:7331/ (TickTick tab) to authorize.",
            "overdue": [],
            "today": [],
            "upcoming": [],
            "inbox": [],
            "once_upon_a_time": [],
            "other_backlog": [],
            "projects": [],
        }

    tz = transit.slovenia_tz()
    today = today_str or dt.datetime.now(tz=tz).strftime("%Y-%m-%d")
    today_date = dt.date.fromisoformat(today)
    someday_cfg = cfg.get("someday_list") or "once upon a time"

    projects_raw = _api_call(data_dir, "GET", "/project", http_req=http_req)
    projects = [p for p in (projects_raw or []) if isinstance(p, dict) and not p.get("closed")]
    proj_names = {p["id"]: p.get("name") or "Untitled" for p in projects if p.get("id")}

    def _fetch_proj_data(pid: str) -> tuple[str, list[dict[str, Any]]]:
        try:
            d = _api_call(data_dir, "GET", f"/project/{pid}/data", http_req=http_req)
            if isinstance(d, dict):
                return pid, list(d.get("tasks") or [])
        except Exception:
            pass
        return pid, []

    targets = ["inbox"] + [p["id"] for p in projects if p.get("id") and p["id"] != "inbox"]
    if http_req is None and len(targets) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
            fetched = list(pool.map(_fetch_proj_data, targets))
    else:
        fetched = [_fetch_proj_data(pid) for pid in targets]

    meta_map = db.get_all_ticktick_meta() if (db is not None and hasattr(db, "get_all_ticktick_meta")) else {}

    seen_ids: set[str] = set()
    overdue: list[dict[str, Any]] = []
    due_today: list[dict[str, Any]] = []
    upcoming: list[dict[str, Any]] = []
    inbox: list[dict[str, Any]] = []
    once_upon_a_time: list[dict[str, Any]] = []
    other_backlog: list[dict[str, Any]] = []

    for req_pid, task_list in fetched:
        for raw in task_list:
            tid = str(raw.get("id") or "")
            if not tid or tid in seen_ids:
                continue
            if int(raw.get("status") or 0) == 2:  # 2 == completed in TickTick
                continue
            seen_ids.add(tid)

            pid = str(raw.get("projectId") or req_pid)
            is_inbox = req_pid == "inbox" or pid.startswith("inbox")
            lname = "Inbox" if is_inbox else proj_names.get(pid, "Other")
            title = str(raw.get("title") or "").strip()
            content = str(raw.get("content") or raw.get("desc") or "").strip()
            prio = int(raw.get("priority") or 0)
            due_raw = raw.get("dueDate") or raw.get("startDate")
            due_d = _parse_local_date(due_raw)

            meta = meta_map.get(tid) or {}
            dur_min, dur_src = estimate_duration(title, content, verus_override_min=meta.get("estimated_min"))

            entry: dict[str, Any] = {
                "id": tid,
                "project_id": pid,
                "list_name": lname,
                "title": title,
                "content": content,
                "priority": prio,
                "priority_label": PRIORITY_LABELS.get(prio, "none"),
                "due_date": due_d,
                "due_raw": due_raw,
                "is_all_day": bool(raw.get("isAllDay", True)),
                "duration_min": dur_min,
                "duration_source": dur_src,
                "outdoor_hint": _is_outdoor_hint(title, content),
                "triage_reason": meta.get("triage_reason") or "",
            }

            if due_d:
                delta_days = (dt.date.fromisoformat(due_d) - today_date).days
                if delta_days < 0:
                    entry["days_overdue"] = abs(delta_days)
                    overdue.append(entry)
                elif delta_days == 0:
                    due_today.append(entry)
                elif delta_days <= 14:
                    entry["days_until"] = delta_days
                    upcoming.append(entry)
            else:
                if _is_someday_list(lname, someday_cfg):
                    entry["only_when_completely_free"] = True
                    once_upon_a_time.append(entry)
                elif is_inbox:
                    inbox.append(entry)
                else:
                    other_backlog.append(entry)

    overdue.sort(key=lambda x: (-x["priority"], x["due_date"] or ""))
    due_today.sort(key=lambda x: (-x["priority"], x["title"].lower()))
    upcoming.sort(key=lambda x: (x["due_date"] or "", -x["priority"]))
    inbox.sort(key=lambda x: (-x["priority"], x["title"].lower()))
    once_upon_a_time.sort(key=lambda x: (-x["priority"], x["title"].lower()))
    other_backlog.sort(key=lambda x: (-x["priority"], x["list_name"].lower()))

    if due_today:
        fallback_pool = "today"
    elif inbox:
        fallback_pool = "inbox"
    elif other_backlog:
        fallback_pool = "other_backlog"
    elif once_upon_a_time:
        fallback_pool = "once_upon_a_time"
    else:
        fallback_pool = "none"

    return {
        "connected": True,
        "date": today,
        "projects": [{"id": p["id"], "name": p.get("name", "")} for p in projects if p.get("id")],
        "overdue": overdue,
        "today": due_today,
        "upcoming": upcoming,
        "inbox": inbox,
        "once_upon_a_time": once_upon_a_time,
        "other_backlog": other_backlog,
        "summary": {
            "overdue_count": len(overdue),
            "overdue_est_min": sum(t["duration_min"] for t in overdue),
            "today_count": len(due_today),
            "today_est_min": sum(t["duration_min"] for t in due_today),
            "inbox_count": len(inbox),
            "once_upon_a_time_count": len(once_upon_a_time),
            "suggested_pool_if_free": fallback_pool,
        },
    }


def create_task(
    data_dir: Path | None,
    title: str,
    project_id: str | None = None,
    content: str = "",
    due_date: str | None = None,
    time_hhmm: str | None = None,
    priority: int = 0,
    estimated_min: int | None = None,
    db: Any | None = None,
    http_req: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": title.strip(),
        "content": content or "",
        "priority": int(priority) if int(priority) in (0, 1, 3, 5) else VERTIS_TO_TICKTICK_PRIORITY.get(int(priority), 0),
        "timeZone": "Europe/Ljubljana",
    }
    if project_id:
        body["projectId"] = project_id
    if due_date:
        formatted, all_day = format_ticktick_date(due_date, time_hhmm)
        body["startDate"] = formatted
        body["dueDate"] = formatted
        body["isAllDay"] = all_day
    created = _api_call(data_dir, "POST", "/task", payload=body, http_req=http_req)
    tid = str(created.get("id") or "")
    if tid and estimated_min and db is not None and hasattr(db, "upsert_ticktick_meta"):
        db.upsert_ticktick_meta(tid, estimated_min=int(estimated_min))
    return created


def reschedule_task(
    data_dir: Path | None,
    task_id: str,
    project_id: str,
    new_date: str,
    time_hhmm: str | None = None,
    title: str | None = None,
    content: str | None = None,
    priority: int | None = None,
    reason: str = "",
    estimated_min: int | None = None,
    db: Any | None = None,
    http_req: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Move a TickTick task to a new date (e.g. overdue -> today or tomorrow) and log reasoning."""
    existing: dict[str, Any] = {}
    try:
        existing = _api_call(data_dir, "GET", f"/project/{project_id}/task/{task_id}", http_req=http_req) or {}
    except Exception:
        pass

    formatted, all_day = format_ticktick_date(new_date, time_hhmm)
    payload: dict[str, Any] = {
        "id": task_id,
        "projectId": project_id,
        "title": (title or existing.get("title") or "Task").strip(),
        "content": content if content is not None else (existing.get("content") or ""),
        "priority": int(priority) if priority is not None else int(existing.get("priority") or 0),
        "startDate": formatted,
        "dueDate": formatted,
        "isAllDay": all_day,
        "timeZone": existing.get("timeZone") or "Europe/Ljubljana",
    }
    updated = _api_call(data_dir, "POST", f"/task/{task_id}", payload=payload, http_req=http_req)
    if db is not None and hasattr(db, "upsert_ticktick_meta"):
        db.upsert_ticktick_meta(
            task_id,
            estimated_min=int(estimated_min) if estimated_min else None,
            triage_reason=reason,
        )
    return {
        "task_id": task_id,
        "project_id": project_id,
        "title": payload["title"],
        "moved_to": new_date,
        "time_hhmm": time_hhmm,
        "reason": reason,
        "ticktick_response": updated,
    }


def complete_task(
    data_dir: Path | None,
    task_id: str,
    project_id: str,
    http_req: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    _api_call(data_dir, "POST", f"/project/{project_id}/task/{task_id}/complete", http_req=http_req)
    return {"completed": True, "task_id": task_id, "project_id": project_id}


def delete_task(
    data_dir: Path | None,
    task_id: str,
    project_id: str,
    http_req: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    _api_call(data_dir, "DELETE", f"/project/{project_id}/task/{task_id}", http_req=http_req)
    return {"deleted": True, "task_id": task_id, "project_id": project_id}
