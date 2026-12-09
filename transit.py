"""Slovenian public transit (Slovenske zeleznice, Arriva, Marprom) lookup via brezavta.si IJPP/GTFS."""

from __future__ import annotations

import datetime as dt
import json
import math
import time
import unicodedata
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore
    ZoneInfoNotFoundError = Exception  # type: ignore


BREZAVTA_BASE_URL = "https://api.beta.brezavta.si"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "VertisZora/1.0 (+https://github.com/urbanAspect/vertis)"

DEFAULT_WALK_SPEED_MPS = 1550.0 / (20.0 * 60.0)
MARIBOR_RAIL_TO_FERI_MINUTES = 20

PRESET_PLACES: dict[str, dict[str, Any]] = {
    "maribor rail": {
        "name": "Maribor (SZ rail)",
        "lat": 46.5622239,
        "lon": 15.658327,
        "gtfs_id": "IJPP:1122913",
        "kind": "RAIL",
    },
    "maribor zp": {
        "name": "Maribor (SZ rail)",
        "lat": 46.5622239,
        "lon": 15.658327,
        "gtfs_id": "IJPP:1122913",
        "kind": "RAIL",
    },
    "maribor ap": {
        "name": "Maribor AP (bus terminal)",
        "lat": 46.5595273,
        "lon": 15.6557885,
        "gtfs_id": "IJPP:1127365",
        "kind": "BUS",
    },
    "maribor": {
        "name": "Maribor (rail/bus hub)",
        "lat": 46.5608,
        "lon": 15.6570,
        "kind": "hub",
    },
    "feri": {
        "name": "UM FERI (Koroska cesta 46, Maribor)",
        "lat": 46.559391,
        "lon": 15.640427,
        "kind": "landmark",
        "alias": "feri",
    },
    "um feri": {
        "name": "UM FERI (Koroska cesta 46, Maribor)",
        "lat": 46.559391,
        "lon": 15.640427,
        "kind": "landmark",
        "alias": "feri",
    },
    "tretja gimnazija": {
        "name": "Tretja gimnazija (FERI bus stop)",
        "lat": 46.560691,
        "lon": 15.640481,
        "gtfs_id": "MARPROM:91",
        "kind": "BUS",
        "alias": "feri",
    },
    "ljubljana": {
        "name": "Ljubljana (rail/bus)",
        "lat": 46.058327,
        "lon": 14.510537,
        "kind": "hub",
    },
    "pragersko": {
        "name": "Pragersko (SZ rail)",
        "lat": 46.3954151,
        "lon": 15.6621627,
        "gtfs_id": "IJPP:1122899",
        "kind": "RAIL",
    },
}

_STOPS_MEMO: list[dict[str, Any]] | None = None


def load_user_places_cfg(cache_dir: Path | None = None) -> dict[str, Any]:
    """Load optional custom user addresses/presets from gitignored data/places.json."""
    cfg_path = (cache_dir / "places.json") if cache_dir else (Path(__file__).resolve().parent / "data" / "places.json")
    if cfg_path.exists():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _last_sunday(year: int, month: int) -> dt.date:
    if month == 12:
        last_day = dt.date(year, 12, 31)
    else:
        last_day = dt.date(year, month + 1, 1) - dt.timedelta(days=1)
    offset = (last_day.weekday() + 1) % 7  # Sunday == 6 -> offset 0
    return last_day - dt.timedelta(days=offset)


class _SloveniaFallbackTZ(dt.tzinfo):
    """Exact EU CET/CEST tzinfo when OS/tzdata lacks Europe/Ljubljana (e.g. stock Windows)."""

    def _is_dst(self, dtime: dt.datetime | None) -> bool:
        if dtime is None:
            return False
        naive = dtime.replace(tzinfo=None)
        start = dt.datetime.combine(_last_sunday(naive.year, 3), dt.time(2, 0))
        end = dt.datetime.combine(_last_sunday(naive.year, 10), dt.time(3, 0))
        return start <= naive < end

    def utcoffset(self, dtime: dt.datetime | None) -> dt.timedelta:
        return dt.timedelta(hours=2 if self._is_dst(dtime) else 1)

    def dst(self, dtime: dt.datetime | None) -> dt.timedelta:
        return dt.timedelta(hours=1 if self._is_dst(dtime) else 0)

    def tzname(self, dtime: dt.datetime | None) -> str:
        return "CEST" if self._is_dst(dtime) else "CET"


def slovenia_tz() -> dt.tzinfo:
    if ZoneInfo is not None:
        try:
            return ZoneInfo("Europe/Ljubljana")
        except ZoneInfoNotFoundError:
            pass
    return _SloveniaFallbackTZ()


def normalize_text(text: str) -> str:
    stripped = (
        unicodedata.normalize("NFKD", text.strip().lower())
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    cleaned = " ".join(
        stripped.replace("đ", "d").replace("č", "c").replace("š", "s").replace("ž", "z").split()
    )
    return cleaned


def _http_get_json(url: str, timeout: int = 15) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def normalize_modes(mode: str | None) -> str:
    raw = normalize_text(mode or "")
    if not raw or raw in ("all", "any", "transit", "transit,walk", "public", "javni"):
        return "TRANSIT,WALK"
    alias_map = {
        "sz": "RAIL,WALK",
        "train": "RAIL,WALK",
        "vlak": "RAIL,WALK",
        "rail": "RAIL,WALK",
        "rail_only": "RAIL",
        "arriva": "BUS,WALK",
        "bus": "BUS,WALK",
        "avtobus": "BUS,WALK",
        "bus_only": "BUS",
        "rail,bus": "RAIL,BUS",
        "rail,walk": "RAIL,WALK",
        "bus,walk": "BUS,WALK",
    }
    if raw in alias_map:
        return alias_map[raw]
    upper = ",".join(part.strip().upper() for part in (mode or "").split(",") if part.strip())
    return upper or "TRANSIT,WALK"


def _parse_lat_lon(query: str) -> dict[str, Any] | None:
    parts = [p.strip() for p in query.split(",")]
    if len(parts) != 2:
        return None
    try:
        a, b = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if 44.0 <= a <= 48.0 and 12.5 <= b <= 17.5:
        return {"name": query.strip(), "lat": a, "lon": b, "kind": "coords"}
    if 12.5 <= a <= 17.5 and 44.0 <= b <= 48.0:
        return {"name": query.strip(), "lat": b, "lon": a, "kind": "coords"}
    return None


def _load_stops(
    cache_dir: Path | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> list[dict[str, Any]]:
    global _STOPS_MEMO
    if fetcher is None and _STOPS_MEMO is not None:
        return _STOPS_MEMO

    cache_file = (cache_dir / "brezavta_stops.json") if cache_dir else None
    if cache_file and cache_file.exists():
        age_sec = time.time() - cache_file.stat().st_mtime
        if age_sec < 7 * 86400:
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(data, list) and data:
                    if fetcher is None:
                        _STOPS_MEMO = data
                    return data
            except Exception:
                pass

    if fetcher is None:
        fetcher = _http_get_json
    try:
        data = fetcher(f"{BREZAVTA_BASE_URL}/stops/")
    except Exception:
        return []
    if not isinstance(data, list):
        return []

    if cache_file:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    if _STOPS_MEMO is None:
        _STOPS_MEMO = data
    return data


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def resolve_place(
    query: str,
    mode_hint: str = "TRANSIT,WALK",
    cache_dir: Path | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Resolve preset aliases, lat/lon pairs, IJPP stops, or Slovenian addresses."""
    coords = _parse_lat_lon(query)
    if coords:
        return coords

    user_cfg = load_user_places_cfg(cache_dir)
    custom_places = user_cfg.get("places") or {}
    custom_aliases = user_cfg.get("aliases") or {}

    norm = normalize_text(query)
    if norm in custom_aliases:
        target = normalize_text(str(custom_aliases[norm]))
        if target in custom_places:
            return dict(custom_places[target])
        if target in PRESET_PLACES:
            return dict(PRESET_PLACES[target])
    if norm in custom_places:
        return dict(custom_places[norm])
    if norm in ("maribor vlak", "maribor zeljeznica", "maribor postaja", "glavna postaja maribor"):
        return dict(PRESET_PLACES["maribor rail"])
    if norm in ("maribor avtobusna", "maribor avtobusna postaja", "maribor bus"):
        return dict(PRESET_PLACES["maribor ap"])
    if norm in ("um feri", "feri maribor", "koroska cesta 46", "koroska 46"):
        return dict(PRESET_PLACES["feri"])
    if norm in PRESET_PLACES:
        return dict(PRESET_PLACES[norm])

    stops = _load_stops(cache_dir=cache_dir, fetcher=fetcher)
    prefer_rail = "RAIL" in mode_hint and "BUS" not in mode_hint
    prefer_bus = "BUS" in mode_hint and "RAIL" not in mode_hint

    best_stop: dict[str, Any] | None = None
    best_score = -1
    for stop in stops:
        sname = normalize_text(str(stop.get("name") or ""))
        if not sname:
            continue
        score = 0
        if sname == norm:
            score = 100
        elif sname.startswith(norm):
            score = 70
        elif norm in sname:
            score = 45
        else:
            continue
        stype = str(stop.get("type") or "")
        if prefer_rail and stype == "RAIL":
            score += 20
        elif prefer_bus and stype == "BUS":
            score += 20
        elif stype == "RAIL" and ("postaja" in norm or "rail" in norm or "vlak" in norm):
            score += 15
        if str(stop.get("gtfs_id") or "").startswith("IJPP:"):
            score += 5
        if score > best_score:
            best_score = score
            best_stop = stop

    if best_stop is not None:
        return {
            "name": best_stop.get("name") or query,
            "lat": float(best_stop["lat"]),
            "lon": float(best_stop["lon"]),
            "gtfs_id": best_stop.get("gtfs_id"),
            "kind": best_stop.get("type") or "STOP",
        }

    geo_fetch = fetcher or _http_get_json
    q_url = f"{NOMINATIM_URL}?format=jsonv2&countrycodes=si&limit=1&q={urllib.parse.quote(query)}"
    results = geo_fetch(q_url)
    if isinstance(results, list) and results:
        top = results[0]
        return {
            "name": top.get("display_name") or query,
            "lat": float(top["lat"]),
            "lon": float(top["lon"]),
            "kind": "nominatim",
        }
    raise ValueError(f"Could not resolve Slovenian place or transit stop: {query}")


def _format_epoch_ms(ms: int | float, tz: dt.tzinfo) -> str:
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=tz).strftime("%H:%M")


def _parse_itinerary(
    plan: dict[str, Any],
    origin: dict[str, Any],
    dest: dict[str, Any],
    tz: dt.tzinfo,
) -> dict[str, Any]:
    start_ms = int(plan["start_time"])
    end_ms = int(plan["end_time"])
    dep_dt = dt.datetime.fromtimestamp(start_ms / 1000.0, tz=tz)
    arr_dt = dt.datetime.fromtimestamp(end_ms / 1000.0, tz=tz)

    legs_out: list[dict[str, Any]] = []
    operators: list[str] = []
    transit_modes: list[str] = []
    total_walk_m = 0.0
    total_walk_min_planner = 0
    total_walk_min_calibrated = 0
    has_realtime = False

    for leg in plan.get("legs") or []:
        mode = str(leg.get("mode") or "")
        l_start = int(leg["start_time"])
        l_end = int(leg["end_time"])
        planner_min = max(1, round((l_end - l_start) / 60000.0))
        dist_m = round(float(leg.get("distance") or 0.0))
        fp = leg.get("from_point") or {}
        tp = leg.get("to_point") or {}
        trip = leg.get("trip") or {}
        rt = bool(leg.get("realtime"))
        if rt:
            has_realtime = True

        entry: dict[str, Any] = {
            "mode": mode,
            "from": fp.get("name") or origin["name"],
            "to": tp.get("name") or dest["name"],
            "depart": _format_epoch_ms(l_start, tz),
            "arrive": _format_epoch_ms(l_end, tz),
            "duration_min": planner_min,
            "distance_m": dist_m,
            "realtime": rt,
            "realtime_status": leg.get("realtime_status"),
        }
        if mode == "WALK":
            total_walk_m += dist_m
            total_walk_min_planner += planner_min
            is_rail_to_feri = (
                (fp.get("gtfs_id") in ("IJPP:1122913", "IJPP:1127365") or "maribor" in normalize_text(str(fp.get("name") or "")))
                and (dest.get("alias") == "feri" or "feri" in normalize_text(dest.get("name", "")))
                and dist_m >= 1000
            )
            cal_min = (
                MARIBOR_RAIL_TO_FERI_MINUTES
                if is_rail_to_feri
                else max(1, round(dist_m / DEFAULT_WALK_SPEED_MPS / 60.0))
            )
            entry["calibrated_walk_min"] = cal_min
            total_walk_min_calibrated += cal_min
        else:
            agency = trip.get("agency_name") or ""
            line = trip.get("short_name") or ""
            headsign = trip.get("headsign") or ""
            entry["line"] = line
            entry["agency"] = agency
            entry["headsign"] = headsign
            if agency and agency not in operators:
                operators.append(agency)
            if mode and mode not in transit_modes:
                transit_modes.append(mode)

        legs_out.append(entry)

    # Compute calibrated total duration adjusting for user walk speed vs planner walk time
    walk_delta_min = total_walk_min_calibrated - total_walk_min_planner
    planner_total_min = max(1, round((end_ms - start_ms) / 60000.0))
    calibrated_total_min = max(1, planner_total_min + walk_delta_min)
    cal_arr_dt = dep_dt + dt.timedelta(minutes=calibrated_total_min)

    summary_parts = []
    for l in legs_out:
        if l["mode"] == "WALK":
            if l["distance_m"] >= 120:
                summary_parts.append(f"Walk {l['distance_m']}m (~{l['calibrated_walk_min']}m)")
        else:
            tag = l["line"] or l["mode"]
            rt_tag = " [LIVE]" if l["realtime"] else ""
            summary_parts.append(
                f"{l['mode']} {tag} ({l['depart']} {l['from']} -> {l['arrive']} {l['to']}){rt_tag}"
            )

    return {
        "date": dep_dt.strftime("%Y-%m-%d"),
        "depart": dep_dt.strftime("%H:%M"),
        "arrive": arr_dt.strftime("%H:%M"),
        "calibrated_arrive": cal_arr_dt.strftime("%H:%M"),
        "planner_duration_min": planner_total_min,
        "calibrated_duration_min": calibrated_total_min,
        "walk_distance_m": round(total_walk_m),
        "calibrated_walk_min": total_walk_min_calibrated,
        "transfers": max(0, sum(1 for l in legs_out if l["mode"] != "WALK") - 1),
        "operators": operators,
        "modes": transit_modes,
        "realtime": has_realtime,
        "summary": " | ".join(summary_parts),
        "legs": legs_out,
    }


def lookup_transit(
    from_place: str = "home",
    to_place: str = "feri",
    date: str | None = None,
    time_str: str | None = None,
    mode: str = "TRANSIT,WALK",
    arrive_by: bool = False,
    num_itineraries: int = 5,
    walk_reluctance: int = 3,
    cache_dir: str | Path | None = None,
    fetcher: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """Query live SŽ / Arriva / Marprom connections via api.beta.brezavta.si."""
    tz = slovenia_tz()
    now_local = dt.datetime.now(tz=tz)
    target_date = date or now_local.strftime("%Y-%m-%d")
    target_time = time_str or now_local.strftime("%H:%M")
    modes_norm = normalize_modes(mode)
    cache_path = Path(cache_dir) if cache_dir else None

    origin = resolve_place(from_place, mode_hint=modes_norm, cache_dir=cache_path, fetcher=fetcher)
    dest = resolve_place(to_place, mode_hint=modes_norm, cache_dir=cache_path, fetcher=fetcher)

    req_type = "ARRIVE" if arrive_by else "DEPART"
    params = urllib.parse.urlencode(
        {
            "date": target_date,
            "time": target_time,
            "type": req_type,
            "num_itinearies": max(1, min(int(num_itineraries), 10)),
            "walk_reluctance": int(walk_reluctance),
        }
    )
    url = (
        f"{BREZAVTA_BASE_URL}/plan/{modes_norm}/"
        f"{origin['lon']},{origin['lat']}/{dest['lon']},{dest['lat']}?{params}"
    )

    api_fetch = fetcher or _http_get_json
    payload = api_fetch(url)
    plans = payload.get("plans") or [] if isinstance(payload, dict) else []
    itineraries = [_parse_itinerary(p, origin, dest, tz) for p in plans]

    notes: list[str] = []
    if dest.get("alias") == "feri" or "feri" in normalize_text(dest.get("name", "")):
        notes.append(
            f"User walk baseline applied: Maribor rail station -> UM FERI = {MARIBOR_RAIL_TO_FERI_MINUTES} min."
        )
    if origin.get("origin_note"):
        notes.append(str(origin["origin_note"]))

    return {
        "from": origin,
        "to": dest,
        "date": target_date,
        "time": target_time,
        "query_type": req_type,
        "modes": modes_norm,
        "count": len(itineraries),
        "itineraries": itineraries,
        "notes": notes,
        "source": "api.beta.brezavta.si (IJPP: SZ, Arriva, Marprom)",
    }
