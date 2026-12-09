"""Hyper-local micro-weather fusion for Orehova vas & Maribor.

Fuses five real-time sources so light drizzle / mist / wet pavement is caught immediately
instead of trusting coarse forecast apps that lag on sub-0.1 mm precipitation:
  1. Aviation METAR/TAF at LJMB (Letalisce Edvarda Rusjana Maribor, ~1.5 km from home)
  2. ARSO 10-min automated surface sensors (MARIBOR_SLIVNICA + MARIBOR_VRBAN-PLA)
  3. DWD ICON-D2 2.2 km regional model (WMO present weather_code + 15-min nowcast)
  4. Open-Meteo daily/hourly consensus (sunrise, sunset, min/max, rain probabilities)
  5. YR / MET Norway Locationforecast 2.0
Plus optional user ground-truth overrides persisted in Verus (`weather_overrides`).
"""

from __future__ import annotations

import concurrent.futures
import datetime as dt
import json
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable

import transit

USER_AGENT = "VertisZora/1.0 (+https://github.com/urbanAspect/vertis)"

LOCATIONS: dict[str, dict[str, Any]] = {
    "home": {
        "name": "Maribor Airport (LJMB)",
        "lat": 46.4799,
        "lon": 15.6861,
        "arso_station": "MARIBOR_SLIVNICA",
        "icao": "LJMB",
    },
    "maribor": {
        "name": "Maribor / UM FERI",
        "lat": 46.5594,
        "lon": 15.6404,
        "arso_station": "MARIBOR_VRBAN-PLA",
        "icao": "LJMB",
    },
}

PRECIP_METAR_TOKENS = (
    "DZ",
    "RA",
    "SN",
    "SG",
    "GR",
    "GS",
    "PL",
    "IC",
    "UP",
    "TS",
    "SH",
)
HAZE_METAR_TOKENS = ("BR", "FG", "HZ")

WMO_DESC: dict[int, tuple[str, bool]] = {
    0: ("Clear sky", False),
    1: ("Mainly clear", False),
    2: ("Partly cloudy", False),
    3: ("Overcast", False),
    45: ("Fog", False),
    48: ("Depositing rime fog", False),
    51: ("Light drizzle", True),
    53: ("Moderate drizzle", True),
    55: ("Dense drizzle", True),
    56: ("Light freezing drizzle", True),
    57: ("Dense freezing drizzle", True),
    61: ("Slight rain", True),
    63: ("Moderate rain", True),
    65: ("Heavy rain", True),
    66: ("Light freezing rain", True),
    67: ("Heavy freezing rain", True),
    71: ("Slight snow", True),
    73: ("Moderate snow", True),
    75: ("Heavy snow", True),
    77: ("Snow grains", True),
    80: ("Slight rain showers", True),
    81: ("Moderate rain showers", True),
    82: ("Violent rain showers", True),
    85: ("Slight snow showers", True),
    86: ("Heavy snow showers", True),
    95: ("Thunderstorm", True),
    96: ("Thunderstorm with hail", True),
    99: ("Heavy thunderstorm with hail", True),
}


def _http_get_text(url: str, timeout: int = 6) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _resolve_loc(place: str | None, cache_dir: Path | None = None) -> dict[str, Any]:
    norm = transit.normalize_text(place or "home")
    if norm in ("maribor", "feri", "um feri", "center", "maribor center", "vrbanski plato"):
        return dict(LOCATIONS["maribor"])
    base = dict(LOCATIONS["home"])
    user_places = (transit.load_user_places_cfg(cache_dir).get("places") or {}).get("home") or {}
    if user_places.get("lat") and user_places.get("lon"):
        base["lat"] = float(user_places["lat"])
        base["lon"] = float(user_places["lon"])
        if user_places.get("name"):
            base["name"] = str(user_places["name"])
        if user_places.get("arso_station"):
            base["arso_station"] = str(user_places["arso_station"])
        if user_places.get("icao"):
            base["icao"] = str(user_places["icao"])
    return base


def _safe_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _parse_metar_tokens(wx_string: str | None) -> dict[str, Any]:
    raw = (wx_string or "").strip().upper()
    parts = raw.split() if raw else []
    precip_codes: list[str] = []
    fog_codes: list[str] = []
    for tok in parts:
        clean = tok.lstrip("+-").replace("VC", "")
        if any(t in clean for t in PRECIP_METAR_TOKENS):
            precip_codes.append(tok)
        elif any(t in clean for t in HAZE_METAR_TOKENS):
            fog_codes.append(tok)
    return {
        "wx_string": raw,
        "precip_codes": precip_codes,
        "fog_codes": fog_codes,
        "has_precip": bool(precip_codes),
        "has_mist_or_fog": bool(fog_codes),
    }


def _metar_precip_label(codes: list[str]) -> str:
    joined = " ".join(codes)
    if "TS" in joined:
        return "Thunderstorm"
    if "SN" in joined or "RASN" in joined:
        return "Light snow / sleet" if "-SN" in joined else "Snow / sleet"
    if "-DZ" in joined:
        return "Light drizzle"
    if "DZ" in joined:
        return "Drizzle"
    if "-RA" in joined:
        return "Light rain / drizzle"
    if "+RA" in joined:
        return "Heavy rain"
    if "RA" in joined or "SH" in joined:
        return "Rain"
    return f"Precipitation ({joined})"


def _taf_precip_signal(raw_taf: str | None) -> bool:
    txt = (raw_taf or "").upper()
    for tok in (" -DZ", " DZ", " +DZ", " -RA", " RA", " +RA", " SHRA", " RASN", " -SN", " SN", " TS"):
        if tok in txt:
            return True
    return False


def _fetch_metar(icao: str, fetcher: Callable[[str], str]) -> dict[str, Any] | None:
    url = f"https://aviationweather.gov/api/data/metar?ids={icao}&format=json&taf=true"
    data = json.loads(fetcher(url))
    if not isinstance(data, list) or not data:
        return None
    row = data[0]
    parsed = _parse_metar_tokens(row.get("wxString"))
    wspd_kt = _safe_float(row.get("wspd"))
    raw_taf = row.get("rawTaf") or ""
    rep_str = str(row.get("reportTime") or "")
    stale = False
    if rep_str:
        try:
            rep_dt = dt.datetime.fromisoformat(rep_str.replace("Z", "+00:00"))
            age_min = (dt.datetime.now(dt.timezone.utc) - rep_dt).total_seconds() / 60.0
            stale = age_min > 90.0
        except Exception:
            pass
    return {
        "source": f"METAR {icao}",
        "report_time": rep_str,
        "stale": stale,
        "raw": row.get("rawOb"),
        "raw_taf": raw_taf,
        "temp_c": _safe_float(row.get("temp")),
        "dewpoint_c": _safe_float(row.get("dewp")),
        "wind_kmh": round(wspd_kt * 1.852, 1) if wspd_kt is not None else None,
        "cover": row.get("cover"),
        "visibility": row.get("visib"),
        "has_precip": parsed["has_precip"] and not stale,
        "has_mist_or_fog": parsed["has_mist_or_fog"] and not stale,
        "wx_string": parsed["wx_string"],
        "precip_codes": parsed["precip_codes"],
        "taf_precip": _taf_precip_signal(raw_taf),
    }


def _fetch_arso_ams(station_id: str, fetcher: Callable[[str], str]) -> dict[str, Any] | None:
    url = f"https://meteo.arso.gov.si/uploads/probase/www/observ/surface/text/sl/observationAms_{station_id}_latest.xml"
    xml_text = fetcher(url)
    root = ET.fromstring(xml_text)
    met = root.find(".//metData")
    if met is None:
        return None
    tags = {child.tag: (child.text or "").strip() for child in met}
    return {
        "source": f"ARSO AMS {station_id}",
        "station_name": tags.get("domain_longTitle") or tags.get("domain_title") or station_id,
        "valid": tags.get("valid") or tags.get("tsValid_issued"),
        "sunset": tags.get("sunset"),
        "icon": tags.get("nn_icon-wwsyn_icon") or tags.get("nn_icon") or "",
        "temp_c": _safe_float(tags.get("t")),
        "dewpoint_c": _safe_float(tags.get("td")),
        "ground_temp_5cm_c": _safe_float(tags.get("t_5_cm")),
        "rh_pct": _safe_float(tags.get("rh")),
        "wind_kmh": _safe_float(tags.get("ff_val_kmh")),
        "gust_kmh": _safe_float(tags.get("ffmax_val_kmh")),
        "rain_1h_mm": _safe_float(tags.get("tp_1h_acc")),
        "rain_12h_mm": _safe_float(tags.get("tp_12h_acc")),
        "solar_wm2": _safe_float(tags.get("gSunRad")),
    }


def _fetch_icon_d2(lat: float, lon: float, fetcher: Callable[[str], str]) -> dict[str, Any] | None:
    url = (
        f"https://api.open-meteo.com/v1/dwd-icon?latitude={lat}&longitude={lon}"
        f"&current=temperature_2m,precipitation,rain,showers,weather_code,relative_humidity_2m,dew_point_2m,cloud_cover,wind_speed_10m"
        f"&minutely_15=precipitation,rain,weather_code&forecast_days=2&timezone=Europe%2FBerlin"
    )
    data = json.loads(fetcher(url))
    cur = data.get("current") or {}
    wcode = int(cur["weather_code"]) if cur.get("weather_code") is not None else 3
    wmo_label, wmo_wet = WMO_DESC.get(wcode, (f"WMO {wcode}", wcode >= 50))

    tz = transit.slovenia_tz()
    now_local = dt.datetime.now(tz=tz).replace(tzinfo=None)
    cutoff_end = now_local + dt.timedelta(hours=2)
    m15 = data.get("minutely_15") or {}
    m_times = m15.get("time") or []
    m_prec = m15.get("precipitation") or []
    m_codes = m15.get("weather_code") or []

    next_2h_slots: list[dict[str, Any]] = []
    for idx, t_str in enumerate(m_times):
        try:
            slot_dt = dt.datetime.fromisoformat(t_str)
        except Exception:
            continue
        if (now_local - dt.timedelta(minutes=15)) <= slot_dt <= cutoff_end:
            p_val = float(m_prec[idx] or 0.0) if idx < len(m_prec) else 0.0
            c_val = int(m_codes[idx] or 0) if idx < len(m_codes) and m_codes[idx] is not None else 0
            _, slot_wet = WMO_DESC.get(c_val, ("", c_val >= 50))
            next_2h_slots.append(
                {
                    "time": t_str.split("T")[1][:5] if "T" in t_str else t_str,
                    "precip_mm": round(p_val, 2),
                    "weather_code": c_val,
                    "wet": p_val > 0 or slot_wet,
                }
            )

    return {
        "source": "DWD ICON-D2 (2.2km)",
        "time": cur.get("time"),
        "temp_c": _safe_float(cur.get("temperature_2m")),
        "dewpoint_c": _safe_float(cur.get("dew_point_2m")),
        "rh_pct": _safe_float(cur.get("relative_humidity_2m")),
        "cloud_pct": _safe_float(cur.get("cloud_cover")),
        "wind_kmh": _safe_float(cur.get("wind_speed_10m")),
        "precip_mm": _safe_float(cur.get("precipitation")) or 0.0,
        "rain_mm": _safe_float(cur.get("rain")) or 0.0,
        "weather_code": wcode,
        "weather_label": wmo_label,
        "is_wet": wmo_wet or ((_safe_float(cur.get("precipitation")) or 0.0) > 0),
        "next_2h_slots": next_2h_slots,
    }


def _fetch_open_meteo_blend(lat: float, lon: float, fetcher: Callable[[str], str]) -> dict[str, Any] | None:
    url = (
        f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}"
        f"&current=temperature_2m,precipitation,weather_code,wind_speed_10m"
        f"&hourly=precipitation_probability,precipitation,weather_code"
        f"&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max,sunrise,sunset"
        f"&timezone=Europe%2FBerlin&forecast_days=1"
    )
    data = json.loads(fetcher(url))
    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    hourly = data.get("hourly") or {}

    tz = transit.slovenia_tz()
    now_local = dt.datetime.now(tz=tz)
    cur_hour_prefix = now_local.strftime("%Y-%m-%dT%H:")
    h_times = hourly.get("time") or []
    h_probs = hourly.get("precipitation_probability") or []
    cur_hour_prob = None
    for i, ts in enumerate(h_times):
        if str(ts).startswith(cur_hour_prefix) and i < len(h_probs):
            cur_hour_prob = _safe_float(h_probs[i])
            break

    sunset_iso = (daily.get("sunset") or ["2026-12-09T16:10"])[0]
    sunrise_iso = (daily.get("sunrise") or ["2026-12-09T07:30"])[0]
    wcode = int(cur["weather_code"]) if cur.get("weather_code") is not None else 3
    wmo_label, wmo_wet = WMO_DESC.get(wcode, (f"WMO {wcode}", wcode >= 50))
    return {
        "source": "Open-Meteo blend",
        "temp_c": _safe_float(cur.get("temperature_2m")),
        "wind_kmh": _safe_float(cur.get("wind_speed_10m")),
        "precip_mm": _safe_float(cur.get("precipitation")) or 0.0,
        "weather_code": wcode,
        "weather_label": wmo_label,
        "is_wet": wmo_wet,
        "temp_min_c": _safe_float((daily.get("temperature_2m_min") or [None])[0]),
        "temp_max_c": _safe_float((daily.get("temperature_2m_max") or [None])[0]),
        "rain_prob_hour": cur_hour_prob,
        "rain_prob_max": _safe_float((daily.get("precipitation_probability_max") or [0])[0]) or 0.0,
        "wind_max_kmh": _safe_float((daily.get("wind_speed_10m_max") or [0])[0]) or 0.0,
        "sunrise_hhmm": sunrise_iso.split("T")[1][:5] if "T" in str(sunrise_iso) else "07:30",
        "sunset_hhmm": sunset_iso.split("T")[1][:5] if "T" in str(sunset_iso) else "16:10",
    }


def _fetch_yr_metno(lat: float, lon: float, fetcher: Callable[[str], str]) -> dict[str, Any] | None:
    url = f"https://api.met.no/weatherapi/locationforecast/2.0/compact?lat={lat:.4f}&lon={lon:.4f}"
    data = json.loads(fetcher(url))
    series = ((data.get("properties") or {}).get("timeseries")) or []
    if not series:
        return None
    now_utc = dt.datetime.now(dt.timezone.utc)
    chosen = series[0]
    for item in series[:6]:
        try:
            ts = dt.datetime.fromisoformat(str(item["time"]).replace("Z", "+00:00"))
        except Exception:
            continue
        if ts <= now_utc + dt.timedelta(minutes=30):
            chosen = item
    inst = ((chosen.get("data") or {}).get("instant") or {}).get("details") or {}
    next1 = (chosen.get("data") or {}).get("next_1_hours") or {}
    next6 = (chosen.get("data") or {}).get("next_6_hours") or {}
    sym1 = ((next1.get("summary") or {}).get("symbol_code")) or ""
    p1 = _safe_float(((next1.get("details") or {}).get("precipitation_amount"))) or 0.0
    p6 = _safe_float(((next6.get("details") or {}).get("precipitation_amount"))) or 0.0
    wet_sym = any(k in sym1.lower() for k in ("rain", "drizzle", "sleet", "snow", "shower"))
    w_ms = _safe_float(inst.get("wind_speed"))
    return {
        "source": "YR / MET Norway",
        "time": chosen.get("time"),
        "temp_c": _safe_float(inst.get("air_temperature")),
        "rh_pct": _safe_float(inst.get("relative_humidity")),
        "wind_kmh": round(w_ms * 3.6, 1) if w_ms is not None else None,
        "next_1h_symbol": sym1,
        "next_1h_precip_mm": p1,
        "next_6h_precip_mm": p6,
        "is_wet": wet_sym or p1 >= 0.1,
    }


def _track_arso_trace_delta(
    station_id: str,
    rain_12h_mm: float | None,
    cache_dir: Path | None,
) -> bool:
    if cache_dir is None or rain_12h_mm is None:
        return False
    state_file = cache_dir / "weather_state.json"
    now_ts = time.time()
    try:
        state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    except Exception:
        state = {}

    prev = state.get(station_id) or {}
    increased = False
    if prev:
        prev_val = _safe_float(prev.get("rain_12h_mm"))
        prev_ts = float(prev.get("ts") or 0)
        if prev_val is not None and (now_ts - prev_ts) <= 5400 and rain_12h_mm > prev_val + 0.005:
            increased = True
            state[station_id] = {"rain_12h_mm": rain_12h_mm, "ts": now_ts, "last_increase_ts": now_ts}
        elif prev.get("last_increase_ts") and (now_ts - float(prev["last_increase_ts"])) <= 2700 and rain_12h_mm >= prev_val:
            # Trace increment happened within the last 45 minutes and total did not reset yet.
            increased = True
            state[station_id] = {
                "rain_12h_mm": rain_12h_mm,
                "ts": now_ts,
                "last_increase_ts": prev["last_increase_ts"],
            }
        else:
            state[station_id] = {"rain_12h_mm": rain_12h_mm, "ts": now_ts}
    else:
        state[station_id] = {"rain_12h_mm": rain_12h_mm, "ts": now_ts}

    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(state), encoding="utf-8")
    except Exception:
        pass
    return increased


def fuse_weather(
    location: dict[str, Any],
    metar: dict[str, Any] | None,
    arso: dict[str, Any] | None,
    icon: dict[str, Any] | None,
    blend: dict[str, Any] | None,
    yr: dict[str, Any] | None,
    override: dict[str, Any] | None = None,
    arso_trace_increased: bool = False,
) -> dict[str, Any]:
    """Combine live physical stations, 2.2km NWP, and user override into exact actionable weather."""
    temp_c = (
        (arso or {}).get("temp_c")
        if (arso or {}).get("temp_c") is not None
        else (metar or {}).get("temp_c")
        if (metar or {}).get("temp_c") is not None
        else (icon or {}).get("temp_c")
        if (icon or {}).get("temp_c") is not None
        else (blend or {}).get("temp_c")
    )
    dewpoint_c = (
        (arso or {}).get("dewpoint_c")
        if (arso or {}).get("dewpoint_c") is not None
        else (metar or {}).get("dewpoint_c")
        if (metar or {}).get("dewpoint_c") is not None
        else (icon or {}).get("dewpoint_c")
    )
    rh_pct = (
        (arso or {}).get("rh_pct")
        if (arso or {}).get("rh_pct") is not None
        else (icon or {}).get("rh_pct")
        if (icon or {}).get("rh_pct") is not None
        else (yr or {}).get("rh_pct")
    )
    wind_kmh = (
        (arso or {}).get("wind_kmh")
        if (arso or {}).get("wind_kmh") is not None
        else (metar or {}).get("wind_kmh")
        if (metar or {}).get("wind_kmh") is not None
        else (icon or {}).get("wind_kmh")
        if (icon or {}).get("wind_kmh") is not None
        else (blend or {}).get("wind_kmh")
        or 0.0
    )
    ground_5cm = (arso or {}).get("ground_temp_5cm_c")
    temp_min_c = (blend or {}).get("temp_min_c", temp_c)
    temp_max_c = (blend or {}).get("temp_max_c", temp_c)
    rain_prob = int(
        round(
            max(
                (blend or {}).get("rain_prob_hour") or 0.0,
                (blend or {}).get("rain_prob_max") or 0.0,
            )
        )
    )

    sunset_hhmm = (blend or {}).get("sunset_hhmm") or "16:10"
    if (arso or {}).get("sunset") and " " in str((arso or {}).get("sunset")):
        parts = str(arso["sunset"]).split()
        if len(parts) >= 2 and ":" in parts[1]:
            sunset_hhmm = parts[1][:5]
    sunrise_hhmm = (blend or {}).get("sunrise_hhmm") or "07:30"

    signals: list[str] = []
    metar_wet = bool(metar and metar.get("has_precip"))
    taf_wet = bool(metar and metar.get("taf_precip"))
    arso_1h = float((arso or {}).get("rain_1h_mm") or 0.0)
    arso_12h = float((arso or {}).get("rain_12h_mm") or 0.0)
    arso_wet = arso_1h > 0.0 or arso_trace_increased
    icon_wet = bool(icon and icon.get("is_wet"))
    yr_wet = bool(yr and yr.get("is_wet"))

    if metar_wet:
        signals.append(f"LJMB METAR {metar.get('wx_string')}")
    elif taf_wet:
        signals.append("LJMB TAF precip risk")
    if arso_1h > 0:
        signals.append(f"ARSO 1h gauge {arso_1h:.1f}mm")
    elif arso_trace_increased:
        signals.append(f"ARSO 12h trace increased ({arso_12h:.2f}mm)")
    elif arso_12h >= 0.05 and (rh_pct or 0) >= 80:
        signals.append(f"ARSO 12h trace {arso_12h:.2f}mm + {int(rh_pct or 0)}% RH")
    if icon_wet:
        signals.append(f"ICON-D2 WMO {icon.get('weather_code')} ({icon.get('weather_label')})")
    if yr_wet:
        signals.append(f"YR 1h {yr.get('next_1h_symbol')} ({yr.get('next_1h_precip_mm')}mm)")

    # Physical wet verdict:
    # - Active user ground-truth override always takes top priority if present.
    # - Otherwise physical METAR present-weather (-RA/-DZ) or ARSO sensor > 0mm triggers immediately,
    #   or high-res ICON-D2 WMO wet + corroboration from YR / TAF / humid trace.
    corroborated_nwp_wet = icon_wet and (
        yr_wet or taf_wet or (rh_pct or 0) >= 85 or arso_12h >= 0.05 or rain_prob >= 45
    )
    yr_clear_precip = bool(yr and float(yr.get("next_1h_precip_mm") or 0.0) >= 0.2)

    is_wet = metar_wet or arso_wet or corroborated_nwp_wet or yr_clear_precip
    ground_wet = is_wet or (arso_12h >= 0.05 and (rh_pct or 0) >= 80 and (icon_wet or yr_wet or taf_wet))

    condition = "Overcast"
    if override:
        is_wet = bool(override.get("is_wet"))
        ground_wet = bool(override.get("ground_wet"))
        ov_cond = str(override.get("condition") or ("Drizzle" if is_wet else "Dry")).strip()
        signals.insert(0, f"User ground-truth ({ov_cond})")
        condition = f"{ov_cond} (reported by Urban)"
    elif metar_wet:
        condition = f"{_metar_precip_label(metar.get('precip_codes') or [])} (observed at Maribor Airport LJMB)"
    elif arso_1h > 0:
        condition = f"Rain ({arso_1h:.1f} mm/h at ARSO station)"
    elif arso_trace_increased or corroborated_nwp_wet or yr_clear_precip:
        label = (icon or {}).get("weather_label") or "Light rain / drizzle"
        condition = f"{label} (sensor + ICON-D2 consensus)"
    elif metar and metar.get("has_mist_or_fog"):
        condition = "Mist / fog (observed at Maribor Airport)"
    elif icon and icon.get("weather_label"):
        condition = str(icon["weather_label"])
    elif blend and blend.get("weather_label"):
        condition = str(blend["weather_label"])

    spread = (temp_c - dewpoint_c) if (temp_c is not None and dewpoint_c is not None) else None
    drizzle_risk = (
        not is_wet
        and (rh_pct or 0) >= 85
        and spread is not None
        and spread <= 2.2
        and (taf_wet or arso_12h > 0 or bool((icon or {}).get("cloud_pct", 0) >= 85))
    )
    frost_ice_risk = ground_5cm is not None and ground_5cm <= 0.5 and ground_wet

    next_2h_wet = [
        f"{s['time']}({s['precip_mm']}mm/WMO{s['weather_code']})"
        for s in ((icon or {}).get("next_2h_slots") or [])
        if s.get("wet")
    ]

    if override and not is_wet:
        state = "dry_override"
    elif is_wet:
        state = "wet_active"
    elif ground_wet or drizzle_risk:
        state = "wet_trace_or_damp"
    elif next_2h_wet or taf_wet or rain_prob >= 55:
        state = "precip_expected_soon"
    else:
        state = "dry"

    outdoor_run_ok = (not is_wet) and rain_prob < 55 and (wind_kmh or 0) < 35 and (temp_c is None or temp_c > -8)
    temp_txt = f"{temp_c:.1f}°C" if temp_c is not None else "?°C"
    ground_txt = f", ground {ground_5cm:.1f}°C" if ground_5cm is not None else ""
    wet_note = "; ".join(signals[:3]) if signals else f"rain prob {rain_prob}%"
    if override and is_wet:
        run_call = f"Wet/drizzle active per your report ({wet_note}) — swap outdoor run to indoor strength or delay until dry."
    elif is_wet:
        run_call = f"Wet / precipitating right now ({wet_note}) — avoid running outside now; use indoor strength or wait for a dry window."
    elif drizzle_risk or ground_wet:
        run_call = f"Ground likely damp / fine drizzle risk ({wet_note}) — good footing needed if running before sunset ({sunset_hhmm})."
    elif not outdoor_run_ok:
        run_call = f"Weather unfavorable (rain {rain_prob}%, wind {wind_kmh:.0f} km/h) — indoor strength recommended."
    else:
        run_call = f"Dry enough outside — run window open before sunset ({sunset_hhmm})."

    summary = (
        f"{location['name']}: {condition}, {temp_txt}"
        f"{ground_txt}, RH {int(round(rh_pct)) if rh_pct is not None else '?'}%, "
        f"wind {wind_kmh:.0f} km/h, sunset {sunset_hhmm}. {run_call}"
    )

    return {
        "location": location["name"],
        "fetched_at_utc": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "condition": condition,
        "precipitation_state": state,
        "is_wet": is_wet,
        "ground_wet": ground_wet,
        "drizzle_risk": drizzle_risk,
        "frost_ice_risk": frost_ice_risk,
        "outdoor_run_ok": outdoor_run_ok,
        "temp_c": temp_c,
        "dewpoint_c": dewpoint_c,
        "ground_temp_5cm_c": ground_5cm,
        "rh_pct": rh_pct,
        "temp_min_c": temp_min_c,
        "temp_max_c": temp_max_c,
        "wind_kmh": wind_kmh,
        "rain_prob": rain_prob,
        "sunrise_hhmm": sunrise_hhmm,
        "sunset_hhmm": sunset_hhmm,
        "signals": signals,
        "next_2h_wet_windows": next_2h_wet,
        "override_active": override,
        "sources": {
            "metar": metar,
            "arso_ams": arso,
            "icon_d2": icon,
            "open_meteo_blend": blend,
            "yr_metno": yr,
        },
        "summary": summary,
    }


def get_local_weather(
    place: str = "home",
    cache_dir: str | Path | None = None,
    db: Any | None = None,
    force_refresh: bool = False,
    fetcher: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Fetch & fuse live micro-weather for Orehova vas or Maribor/FERI (5-min cache)."""
    cache_path = Path(cache_dir) if cache_dir else None
    loc = _resolve_loc(place, cache_path)
    override = db.get_active_weather_override() if (db is not None and hasattr(db, "get_active_weather_override")) else None

    cache_file = (
        cache_path / f"weather_cache_{loc['arso_station'].lower()}.json"
        if cache_path and fetcher is None
        else None
    )
    if cache_file and not force_refresh and cache_file.exists():
        age = time.time() - cache_file.stat().st_mtime
        if age < 300:
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                cached_ov_id = (cached.get("override_active") or {}).get("id")
                cur_ov_id = (override or {}).get("id")
                if cached_ov_id == cur_ov_id:
                    return cached
                # Re-fuse cached raw sources cleanly with the new user override!
                raw_src = cached.get("sources") or {}
                return fuse_weather(
                    loc,
                    raw_src.get("metar"),
                    raw_src.get("arso_ams"),
                    raw_src.get("icon_d2"),
                    raw_src.get("open_meteo_blend"),
                    raw_src.get("yr_metno"),
                    override=override,
                )
            except Exception:
                pass

    http_fetch = fetcher or _http_get_text

    def safe_call(fn, *args):
        try:
            return fn(*args)
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        f_metar = pool.submit(safe_call, _fetch_metar, loc["icao"], http_fetch)
        f_arso = pool.submit(safe_call, _fetch_arso_ams, loc["arso_station"], http_fetch)
        f_icon = pool.submit(safe_call, _fetch_icon_d2, loc["lat"], loc["lon"], http_fetch)
        f_blend = pool.submit(safe_call, _fetch_open_meteo_blend, loc["lat"], loc["lon"], http_fetch)
        f_yr = pool.submit(safe_call, _fetch_yr_metno, loc["lat"], loc["lon"], http_fetch)

        metar = f_metar.result()
        arso = f_arso.result()
        icon = f_icon.result()
        blend = f_blend.result()
        yr = f_yr.result()

    trace_inc = _track_arso_trace_delta(
        loc["arso_station"],
        (arso or {}).get("rain_12h_mm"),
        cache_path if fetcher is None else None,
    )
    fused = fuse_weather(
        loc,
        metar,
        arso,
        icon,
        blend,
        yr,
        override=override,
        arso_trace_increased=trace_inc,
    )
    if cache_file:
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(fused, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass
    return fused
