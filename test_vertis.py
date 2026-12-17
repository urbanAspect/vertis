import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path

import gcal_sync
import ticktick
import transit
import vertis
import weather
import zora_brain
import zora_telegram


class VertisTests(unittest.TestCase):
    def setUp(self):
        self._prev_gcal_env = os.environ.get("ZORA_DISABLE_LIVE_GCAL")
        os.environ["ZORA_DISABLE_LIVE_GCAL"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = vertis.Database(self.root / "data" / "verus.db")
        self.vault = vertis.Vault(self.root / "vault")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()
        if self._prev_gcal_env is None:
            os.environ.pop("ZORA_DISABLE_LIVE_GCAL", None)
        else:
            os.environ["ZORA_DISABLE_LIVE_GCAL"] = self._prev_gcal_env

    def test_tasks_timers_and_checkin(self):
        proj = self.db.upsert_project("p1", "Project One", "active", "money", "Summary")
        self.assertEqual(proj["slug"], "p1")

        t1 = self.db.add_task(
            {
                "title": "Ship MVP",
                "priority": 1,
                "project_slug": "p1",
                "pillar": "money",
                "time_budget_min": 45,
            }
        )
        self.assertEqual(t1["status"], "todo")
        self.assertEqual(t1["project_slug"], "p1")

        r1 = self.db.start_timer(task_id=t1["id"])
        self.assertIsNone(r1["stopped_previous"])
        self.assertIsNone(r1["started"]["ended_at"])

        r2 = self.db.start_timer(label="Quick admin", pillar="admin")
        self.assertIsNotNone(r2["stopped_previous"])
        self.assertIsNotNone(r2["stopped_previous"]["ended_at"])
        self.assertEqual(r2["started"]["label"], "Quick admin")

        stop = self.db.stop_timer("Done")
        self.assertIsNotNone(stop["stopped"])

        done = self.db.complete_task(t1["id"])
        self.assertEqual(done["status"], "done")

        checkin = self.db.log_daily_checkin("2026-12-07", 7.5, {"money": True}, "Good day")
        self.assertEqual(checkin["sleep_hours"], 7.5)
        self.assertTrue(checkin["pillars"]["money"])

    def test_adaptive_stretches_and_sore_swaps(self):
        stretch = self.db.get_morning_stretch()
        self.assertEqual(len(stretch["exercises"]), 4)

        # Report sore legs and low rating -> must suggest fresh leg/hip replacements
        leg_ex = self.db.get_morning_stretch(sore_area="legs", limit=1)["exercises"][0]
        rated = self.db.rate_exercise(leg_ex["id"], 1, sore_area="legs", notes="hurts")
        self.assertEqual(rated["sore_area"], "legs")
        self.assertGreaterEqual(len(rated["suggested_swaps"]), 1)
        self.assertTrue(all(s["id"] != leg_ex["id"] for s in rated["suggested_swaps"]))

    def test_experiments_accountability_and_plan_day(self):
        exp = self.db.log_experiment("workout_slot", "afternoon", 5, "Felt strong")
        self.assertEqual(exp["summary"][0]["variant"], "afternoon")

        t = self.db.add_task({"title": "Sprint spec", "priority": 1, "pillar": "admin", "time_budget_min": 30})
        self.db.add_task({"title": "Systems reading", "priority": 2, "pillar": "knowledge", "time_budget_min": 40})
        started = self.db.start_timer(task_id=t["id"])["started"]
        # Simulate 50-minute actual duration on a 30-minute box
        with self.db._lock:
            self.db.conn.execute(
                "UPDATE time_logs SET ended_at = ?, duration_sec = ? WHERE id = ?",
                ("2026-12-09T14:00:00+00:00", 3000, started["id"]),
            )
            self.db.conn.commit()

        rep = self.db.get_accountability_report()
        self.assertEqual(rep["unexplained_overruns"], 1)
        self.assertIn("Sprint spec", rep["zora_callout"])

        self.db.log_overrun_reason(started["id"], "Got pulled into formatting")
        rep2 = self.db.get_accountability_report()
        self.assertEqual(rep2["unexplained_overruns"], 0)

        plan = self.db.plan_day(
            weather={"temp_c": 3.0, "rain_prob": 10, "wind_kmh": 5, "sunset_hhmm": "16:10"},
            now_hhmm="13:00",
        )
        cals = {b["calendar"] for b in plan["blocks"]}
        self.assertIn("Personal", cals)
        self.assertIn("Delo", cals)
        run_blocks = [b for b in plan["blocks"] if b["kind"] == "workout"]
        self.assertEqual(len(run_blocks), 1)
        self.assertIn("Run", run_blocks[0]["title"])
        self.assertLessEqual(run_blocks[0]["end"], "16:10")

    def test_rolling_calendar_reschedule_and_busy_avoidance(self):
        t1 = self.db.add_task({"title": "Task Alpha", "priority": 1, "pillar": "money", "time_budget_min": 45})
        t2 = self.db.add_task({"title": "Task Beta", "priority": 2, "pillar": "admin", "time_budget_min": 30})

        store = {
            "primary": [
                {"id": "ext-1", "summary": "Dentist", "start": {"dateTime": "2026-12-09T14:00:00+01:00"}, "end": {"dateTime": "2026-12-09T15:00:00+01:00"}},
            ]
        }
        seq = {"n": 0}

        def fake_runner(args):
            if args[:2] == ["readonly", "events"]:
                cal_id = args[args.index("--cal") + 1]
                return json.dumps(store.get(cal_id, []))
            if args[:2] == ["mutate", "create"]:
                seq["n"] += 1
                eid = f"zora_ev_{seq['n']}"
                cal_id = args[args.index("--cal") + 1]
                store.setdefault(cal_id, []).append({
                    "id": eid,
                    "summary": args[args.index("--summary") + 1],
                    "description": args[args.index("--description") + 1],
                    "start": {"dateTime": args[args.index("--start") + 1]},
                    "end": {"dateTime": args[args.index("--end") + 1]},
                })
                return f"Created: ok (ID: {eid})"
            if args[:2] == ["mutate", "delete"]:
                eid = args[2]
                cal_id = args[args.index("--cal") + 1]
                store[cal_id] = [e for e in store.get(cal_id, []) if e["id"] != eid]
                return "Deleted"
            if args[:2] == ["mutate", "update"]:
                eid = args[2]
                cal_id = args[args.index("--cal") + 1]
                for e in store.get(cal_id, []):
                    if e["id"] == eid:
                        e["start"] = {"dateTime": args[args.index("--start") + 1]}
                        e["end"] = {"dateTime": args[args.index("--end") + 1]}
                return "Updated"
            return "Ok"

        wx = {"temp_c": 4.0, "rain_prob": 10, "wind_kmh": 5, "sunset_hhmm": "16:10"}
        res1 = gcal_sync.reschedule_and_sync(
            self.db, weather=wx, now_hhmm="13:00", sync_gcal=True, runner=fake_runner, gcal_available=True
        )
        self.assertGreaterEqual(res1["sync_actions"]["created"], 3)
        for b in res1["plan"]["blocks"]:
            self.assertFalse(b["start"] < "15:00" and b["end"] > "14:00", f"Overlapped busy slot: {b}")

        # Complete Task Alpha early -> rescheduling must DELETE its event and pull Task Beta earlier
        self.db.complete_task(t1["id"])
        res2 = gcal_sync.reschedule_and_sync(
            self.db, weather=wx, now_hhmm="13:15", sync_gcal=True, runner=fake_runner, gcal_available=True
        )
        self.assertGreaterEqual(res2["sync_actions"]["deleted"], 1)
        beta_block = next(b for b in res2["plan"]["blocks"] if b.get("task_id") == t2["id"])
        self.assertEqual(beta_block["start"], "13:15")

    def test_live_calendar_orphan_deduplication(self):
        prev_delo = os.environ.get("VERTIS_CAL_DELO")
        os.environ["VERTIS_CAL_DELO"] = "delo-cal"
        t1 = self.db.add_task({"title": "Clean Task", "priority": 1, "pillar": "money", "time_budget_min": 45})
        deleted_ids = []

        def fake_runner(args):
            if args[:2] == ["readonly", "events"]:
                if "delo-cal" in args[3]:
                    return json.dumps([
                        {"id": "stray_old_1", "summary": "Stale Zora Block", "description": "Scheduled dynamically by Zora (Vertis/Verus)", "start": {"dateTime": "2026-12-09T14:00:00+01:00"}, "end": {"dateTime": "2026-12-09T15:00:00+01:00"}},
                        {"id": "dup_1", "summary": "Clean Task (#1)", "description": "Scheduled by Zora", "start": {"dateTime": "2026-12-09T13:00:00+01:00"}, "end": {"dateTime": "2026-12-09T13:45:00+01:00"}},
                        {"id": "dup_2", "summary": "Clean Task (#1)", "description": "Scheduled by Zora", "start": {"dateTime": "2026-12-09T14:00:00+01:00"}, "end": {"dateTime": "2026-12-09T14:45:00+01:00"}},
                    ])
                return "[]"
            if args[:2] == ["mutate", "delete"]:
                deleted_ids.append(args[2])
                return "Deleted"
            if args[:2] == ["mutate", "create"]:
                return "Created: ok (ID: new_ev_1)"
            return "Updated"

        res = gcal_sync.reschedule_and_sync(
            self.db,
            weather={"temp_c": 3.0, "rain_prob": 10, "wind_kmh": 5, "sunset_hhmm": "16:10"},
            now_hhmm="14:15",
            sync_gcal=True,
            runner=fake_runner,
            gcal_available=True,
        )
        if prev_delo is None:
            os.environ.pop("VERTIS_CAL_DELO", None)
        else:
            os.environ["VERTIS_CAL_DELO"] = prev_delo
        self.assertIn("stray_old_1", deleted_ids)
        self.assertIn("dup_2", deleted_ids)
        self.assertNotIn("dup_1", deleted_ids)
        self.assertGreaterEqual(res["sync_actions"]["deleted"], 2)

    def test_zora_ai_brain_voice_and_connected_schedule(self):
        self.vault.write_note("agents/zora.md", "# Zora\nDonna persona")
        t = self.db.add_task({"title": "Sprint research + proposal", "priority": 1, "pillar": "money"})

        seen_payloads = []

        def fake_llm(api_key, model, payload):
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                return {
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [
                                    {
                                        "functionCall": {
                                            "name": "apply_schedule",
                                            "args": {
                                                "blocks": [
                                                    {
                                                        "start": "14:00",
                                                        "end": "14:45",
                                                        "title": "5-6 km Run + Elbow Rehab",
                                                        "calendar": "Personal",
                                                        "kind": "workout",
                                                    },
                                                    {
                                                        "start": "15:00",
                                                        "end": "17:00",
                                                        "title": "Sprint Deep Work Block (Research + Proposal)",
                                                        "calendar": "Delo",
                                                        "kind": "work",
                                                        "task_id": t["id"],
                                                    },
                                                ]
                                            },
                                        }
                                    }
                                ],
                            }
                        }
                    ]
                }
            return {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [{"text": "Locked your run before sunset, followed by one clean Sprint deep-work block."}],
                        }
                    }
                ]
            }

        reply, hist = zora_brain.ask_zora(
            self.db,
            self.vault,
            audio_bytes=b"OggS-fake-voice",
            audio_mime="audio/ogg",
            weather_summary="2.6C dry sunset 16:10",
            api_key="test-key",
            llm_caller=fake_llm,
        )
        self.assertIn("Sprint deep-work", reply)
        self.assertEqual(len(seen_payloads), 2)
        # Ensure audio inline_data was included on turn 1, and stripped from saved history
        first_user_parts = seen_payloads[0]["contents"][0]["parts"]
        self.assertTrue(any("inline_data" in p for p in first_user_parts))
        self.assertTrue(all("inline_data" not in p for turn in hist for p in turn.get("parts", [])))
        blocks = self.db.get_calendar_blocks()
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[1]["calendar_name"], "Delo")

    def test_vault_safety_and_fts_search(self):
        with self.assertRaises(ValueError):
            self.vault.resolve_safe("../secret.md")
        with self.assertRaises(ValueError):
            self.vault.resolve_safe("projects/../../evil.md")

        note = self.vault.write_note(
            "knowledge/hls4ml.md", "# HLS for ML\nQuantization and FPGA latency notes."
        )
        self.db.index_note(note)

        hits = self.db.search_notes("FPGA latency", 5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], "knowledge/hls4ml.md")

    def test_mcp_roundtrip(self):
        init = vertis.handle_mcp(
            self.db,
            self.vault,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        self.assertEqual(init["result"]["serverInfo"]["name"], "vertis")

        tools = vertis.handle_mcp(
            self.db,
            self.vault,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        self.assertGreaterEqual(len(tools["result"]["tools"]), 19)

        add = vertis.handle_mcp(
            self.db,
            self.vault,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "add_task",
                    "arguments": {
                        "title": "Test MCP task",
                        "priority": 1,
                        "pillar": "knowledge",
                    },
                },
            },
        )
        self.assertNotIn("error", add)

        stretch = vertis.handle_mcp(
            self.db,
            self.vault,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "get_morning_stretch", "arguments": {"sore_area": "legs"}},
            },
        )
        self.assertNotIn("error", stretch)
        self.assertIn("exercises", stretch["result"]["content"][0]["text"])

        notif = vertis.handle_mcp(
            self.db,
            self.vault,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        self.assertIsNone(notif)

    def test_transit_lookup_and_calibrated_feri_walk(self):
        (self.root / "data").mkdir(parents=True, exist_ok=True)
        (self.root / "data" / "places.json").write_text(
            json.dumps(
                {
                    "places": {
                        "home": {
                            "name": "Example Home Origin",
                            "lat": 46.4675879,
                            "lon": 15.6650829,
                            "kind": "address",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        # 2026-12-09 07:45 CET = 1796798700000 ms, 07:55 = 1796799300000 ms, 08:19 = 1796800740000 ms
        fake_plan = {
            "plans": [
                {
                    "start_time": 1796797860000,  # 07:31 CET
                    "end_time": 1796800740000,    # 08:19 CET (48 min planner total; last leg 24m walk)
                    "legs": [
                        {
                            "mode": "WALK",
                            "distance": 1070.0,
                            "start_time": 1796797860000,
                            "end_time": 1796798700000,  # 14m
                            "from_point": {"name": "Origin"},
                            "to_point": {"name": "Orehova vas", "gtfs_id": "IJPP:1122901"},
                        },
                        {
                            "mode": "RAIL",
                            "distance": 9800.0,
                            "start_time": 1796798700000,
                            "end_time": 1796799300000,  # 10m
                            "from_point": {"name": "Orehova vas", "gtfs_id": "IJPP:1122901"},
                            "to_point": {"name": "Maribor", "gtfs_id": "IJPP:1122913"},
                            "trip": {
                                "short_name": "LPV 2982",
                                "headsign": "Pragersko - Maribor",
                                "agency_name": "SŽ - Potniški promet, d.o.o.",
                            },
                            "realtime": True,
                            "realtime_status": "UPDATED",
                        },
                        {
                            "mode": "WALK",
                            "distance": 1735.0,
                            "start_time": 1796799300000,
                            "end_time": 1796800740000,  # 24m in OTP -> calibrated 20m for user
                            "from_point": {"name": "Maribor", "gtfs_id": "IJPP:1122913"},
                            "to_point": {"name": "Destination"},
                        },
                    ],
                }
            ]
        }
        seen_urls = []

        def fake_fetch(url):
            seen_urls.append(url)
            if url.endswith("/stops/"):
                return [
                    {
                        "name": "Pragersko",
                        "type": "RAIL",
                        "gtfs_id": "IJPP:1122899",
                        "lat": 46.3954,
                        "lon": 15.6621,
                    }
                ]
            return fake_plan

        res = transit.lookup_transit(
            from_place="home",
            to_place="feri",
            date="2026-12-09",
            time_str="07:30",
            cache_dir=self.root / "data",
            fetcher=fake_fetch,
        )
        self.assertEqual(res["count"], 1)
        self.assertIn("15.6650829,46.4675879/15.640427,46.559391", seen_urls[0])
        it = res["itineraries"][0]
        self.assertEqual(it["depart"], "07:31")
        self.assertEqual(it["calibrated_arrive"], "08:15")
        self.assertEqual(it["calibrated_duration_min"], 44)
        self.assertTrue(it["realtime"])
        self.assertEqual(it["legs"][2]["calibrated_walk_min"], 20)

        # Also test MCP dispatch for lookup_transit cleanly without network
        orig_http = transit._http_get_json
        transit._http_get_json = fake_fetch
        try:
            mcp_res = vertis.handle_mcp(
                self.db,
                self.vault,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "lookup_transit",
                        "arguments": {"from_place": "home", "to_place": "feri", "date": "2026-12-09", "time": "07:30"},
                    },
                },
            )
            self.assertNotIn("error", mcp_res)
            parsed = json.loads(mcp_res["result"]["content"][0]["text"])
            self.assertEqual(parsed["itineraries"][0]["legs"][1]["line"], "LPV 2982")
        finally:
            transit._http_get_json = orig_http

    def test_gcal_exe_fallback_lookup(self):
        orig_env = os.environ.pop("ZORA_DISABLE_LIVE_GCAL", None)
        orig_which = gcal_sync.shutil.which
        orig_home = gcal_sync.Path.home
        try:
            fake_bin = self.root / ".local" / "bin" / "gcalendar"
            fake_bin.parent.mkdir(parents=True, exist_ok=True)
            fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            gcal_sync.shutil.which = lambda _name: None
            gcal_sync.Path.home = classmethod(lambda _cls: self.root)
            resolved = gcal_sync._find_gcal_exe()
            self.assertEqual(resolved, str(fake_bin))
        finally:
            gcal_sync.shutil.which = orig_which
            gcal_sync.Path.home = orig_home
            if orig_env is not None:
                os.environ["ZORA_DISABLE_LIVE_GCAL"] = orig_env

    def test_weather_fusion_catches_drizzle_and_respects_override(self):
        recent_utc = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)).isoformat()
        stale_utc = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).isoformat()

        def build_fetcher(metar_time: str, metar_wx: str, icon_code: int = 51):
            def fake_fetch(url: str) -> str:
                if "aviationweather.gov" in url:
                    return json.dumps(
                        [
                            {
                                "icaoId": "LJMB",
                                "reportTime": metar_time,
                                "temp": 3,
                                "dewp": 0,
                                "wspd": 2,
                                "wxString": metar_wx,
                                "rawOb": f"METAR LJMB {metar_wx} 03/00",
                                "rawTaf": "TAF LJMB 19005KT CAVOK",
                            }
                        ]
                    )
                if "observationAms_MARIBOR_SLIVNICA_latest.xml" in url:
                    return (
                        "<data><metData>"
                        "<domain_longTitle>Letalisce Maribor</domain_longTitle>"
                        "<nn_icon-wwsyn_icon>overcast</nn_icon-wwsyn_icon>"
                        "<t>3.0</t><td_var_unit>C</td_var_unit><td>0.2</td>"
                        "<t_5_cm>2.1</t_5_cm><rh>82</rh><ff_val_kmh>4</ff_val_kmh>"
                        "<tp_1h_acc>0</tp_1h_acc><tp_12h_acc>0.05</tp_12h_acc>"
                        "<sunset>09.12.2026 16:10 CET</sunset>"
                        "</metData></data>"
                    )
                if "v1/dwd-icon" in url:
                    return json.dumps(
                        {
                            "current": {
                                "temperature_2m": 2.6,
                                "precipitation": 0.0,
                                "rain": 0.0,
                                "weather_code": icon_code,
                                "relative_humidity_2m": 88,
                                "dew_point_2m": 0.8,
                                "cloud_cover": 100,
                                "wind_speed_10m": 5.0,
                            },
                            "minutely_15": {"time": [], "precipitation": [], "weather_code": []},
                        }
                    )
                if "v1/forecast" in url:
                    return json.dumps(
                        {
                            "current": {"temperature_2m": 2.5, "precipitation": 0.0, "weather_code": 3, "wind_speed_10m": 5.0},
                            "hourly": {"time": [], "precipitation_probability": []},
                            "daily": {
                                "temperature_2m_min": [0.0],
                                "temperature_2m_max": [4.0],
                                "precipitation_probability_max": [15],
                                "wind_speed_10m_max": [8.0],
                                "sunrise": ["2026-12-09T07:32"],
                                "sunset": ["2026-12-09T16:10"],
                            },
                        }
                    )
                if "api.met.no" in url:
                    return json.dumps(
                        {
                            "properties": {
                                "timeseries": [
                                    {
                                        "time": recent_utc,
                                        "data": {
                                            "instant": {"details": {"air_temperature": 2.6, "relative_humidity": 82, "wind_speed": 1.5}},
                                            "next_1_hours": {"summary": {"symbol_code": "cloudy"}, "details": {"precipitation_amount": 0.0}},
                                            "next_6_hours": {"summary": {"symbol_code": "cloudy"}, "details": {"precipitation_amount": 0.0}},
                                        },
                                    }
                                ]
                            }
                        }
                    )
                raise RuntimeError(f"Unexpected URL {url}")

            return fake_fetch

        # Case 1: ARSO 1h gauge = 0 and Open-Meteo blend = 15% cloudy, but LJMB METAR -RA + ICON-D2 WMO 51 catch drizzle
        wx_wet = weather.get_local_weather(
            place="home",
            db=self.db,
            force_refresh=True,
            fetcher=build_fetcher(recent_utc, "-RA"),
        )
        self.assertTrue(wx_wet["is_wet"])
        self.assertTrue(wx_wet["ground_wet"])
        self.assertFalse(wx_wet["outdoor_run_ok"])
        self.assertEqual(wx_wet["precipitation_state"], "wet_active")

        # plan_day must avoid scheduling outdoor run when is_wet=True even if rain_prob is low
        plan_wet = self.db.plan_day(weather=wx_wet, now_hhmm="13:00")
        titles_wet = [b["title"] for b in plan_wet["blocks"]]
        self.assertTrue(any("Indoor Strength" in t for t in titles_wet))
        self.assertFalse(any("Recovery Run" in t for t in titles_wet))

        # Case 2: Stale >90min METAR -RA with clear ICON-D2 & clear YR does not falsely trigger active rain
        wx_stale = weather.get_local_weather(
            place="home",
            db=self.db,
            force_refresh=True,
            fetcher=build_fetcher(stale_utc, "-RA", icon_code=3),
        )
        self.assertFalse(wx_stale["is_wet"])
        self.assertTrue(wx_stale["sources"]["metar"]["stale"])

        # Case 3: Urban overrides weather via report_weather MCP tool -> immediately switches plan & get_weather
        mcp_rep = vertis.handle_mcp(
            self.db,
            self.vault,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "report_weather",
                    "arguments": {"condition": "Fine drizzle", "is_wet": True, "ground_wet": True, "duration_minutes": 60},
                },
            },
        )
        self.assertNotIn("error", mcp_rep)

        orig_http = weather._http_get_text
        weather._http_get_text = build_fetcher(stale_utc, "", icon_code=3)
        try:
            mcp_get = vertis.handle_mcp(
                self.db,
                self.vault,
                {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "get_weather", "arguments": {"place": "home"}}},
            )
            self.assertNotIn("error", mcp_get)
            parsed = json.loads(mcp_get["result"]["content"][0]["text"])
            self.assertTrue(parsed["is_wet"])
            self.assertIn("reported by Urban", parsed["condition"])
        finally:
            weather._http_get_text = orig_http

    def test_zora_brain_fails_over_on_timeout(self):
        attempts = []

        def flaky_llm(api_key, model, payload):
            attempts.append(model)
            if len(attempts) == 1:
                raise TimeoutError("The read operation timed out")
            return {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": "Recovered on fallback."}]}}
                ]
            }

        reply, _ = zora_brain.ask_zora(
            self.db,
            self.vault,
            user_text="schedule please",
            api_key="test-key",
            model="gemini-3.5-flash",
            llm_caller=flaky_llm,
        )
        self.assertEqual(reply, "Recovered on fallback.")
        self.assertEqual(attempts, ["gemini-3.5-flash", "gemini-3.5-flash-lite"])

    def test_zora_brain_cascades_404_and_503_to_working_model(self):
        import io
        import urllib.error

        seen = []

        def flaky_http(api_key, model, payload):
            seen.append(model)
            if len(seen) == 1:
                raise urllib.error.HTTPError("http://x", 404, "Not Found", {}, io.BytesIO(b"not found"))
            if len(seen) == 2:
                raise urllib.error.HTTPError("http://x", 503, "Unavailable", {}, io.BytesIO(b"busy"))
            return {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": "Hydrogen handled it."}]}}
                ]
            }

        reply, _ = zora_brain.ask_zora(
            self.db,
            self.vault,
            user_text="hi",
            api_key="test-key",
            model="gemini-2.5-flash",
            llm_caller=flaky_http,
        )
        self.assertEqual(reply, "Hydrogen handled it.")
        self.assertEqual(seen, ["gemini-2.5-flash", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"])

    def test_pending_message_queue_and_telegram_recovery(self):
        import threading
        sent = []
        bot = zora_telegram.TelegramBot("dummy-token", "123456789", self.db, self.vault)
        bot.send = lambda cid, txt: sent.append((str(cid), txt))
        bot._start_typing = lambda _cid: threading.Event()

        orig_wx = zora_telegram.fetch_maribor_forecast
        orig_ask = zora_brain.ask_zora
        orig_env = os.environ.get("GEMINI_API_KEY")
        os.environ["GEMINI_API_KEY"] = "test-key"
        zora_telegram.fetch_maribor_forecast = lambda db=None, force_refresh=False: {
            "summary": "2.8C drizzling",
            "is_wet": True,
        }
        try:
            def fail_all(*_a, **_kw):
                raise RuntimeError("Gemini HTTP 503: UNAVAILABLE")

            zora_brain.ask_zora = fail_all
            bot._run_ai_turn("123456789", text="Give me my schedule")

            # Must send warm human hold message instead of raw Brain error
            self.assertEqual(len(sent), 1)
            self.assertNotIn("Brain error", sent[0][1])
            self.assertIn("Just a second", sent[0][1])

            # Force pending row due right now and simulate one failed retry then recovery
            with self.db._lock:
                self.db.conn.execute(
                    "UPDATE pending_messages SET next_retry_at = '2020-01-01T00:00:00+00:00'"
                )
                self.db.conn.commit()
            bot._process_pending_messages()
            due_after_fail = self.db.list_due_pending_messages()
            self.assertEqual(due_after_fail, [])  # pushed out by exponential backoff

            # Make due again and succeed cleanly
            with self.db._lock:
                self.db.conn.execute(
                    "UPDATE pending_messages SET next_retry_at = '2020-01-01T00:00:00+00:00'"
                )
                self.db.conn.commit()
            zora_brain.ask_zora = lambda *_a, **_kw: ("16:15-17:15 Priority Sprint (#1).", [])
            bot._process_pending_messages()
            self.assertEqual(sent[-1], ("123456789", "16:15-17:15 Priority Sprint (#1)."))
            rows = self.db.conn.execute("SELECT status, attempts FROM pending_messages").fetchall()
            self.assertEqual([(r["status"], r["attempts"]) for r in rows], [("done", 2)])
        finally:
            zora_telegram.fetch_maribor_forecast = orig_wx
            zora_brain.ask_zora = orig_ask
            if orig_env is None:
                os.environ.pop("GEMINI_API_KEY", None)
            else:
                os.environ["GEMINI_API_KEY"] = orig_env

    def test_local_timer_and_overrun_block_cap_plus_vault_tree(self):
        t = self.db.add_task({"title": "Overrun task", "priority": 1, "pillar": "admin", "time_budget_min": 45})
        started = self.db.start_timer(task_id=t["id"])["started"]
        # Backdate started_at by 90 minutes -> already over 45m budget
        past_dt = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=90)).isoformat()
        with self.db._lock:
            self.db.conn.execute("UPDATE time_logs SET started_at = ? WHERE id = ?", (past_dt, started["id"]))
            self.db.conn.commit()

        today = self.db.get_today()
        self.assertIsNotNone(today["active_timer"])
        self.assertIn("started_local_hhmm", today["active_timer"])
        self.assertGreaterEqual(today["active_timer"]["elapsed_min"], 89)
        self.assertIn("calendar_blocks", today)

        plan = self.db.plan_day(weather={"temp_c": 4.0, "rain_prob": 0, "sunset_hhmm": "16:10"}, now_hhmm="17:30")
        first = plan["blocks"][0]
        self.assertEqual(first["start"], "17:30")
        self.assertEqual(first["end"], "17:50")
        self.assertEqual(first["duration_min"], 20)
        self.assertIn("Overrun wrap-up", first["title"])

        self.vault.write_note("projects/demo.md", "# Demo Note\nStored inside Verus")
        notes = self.vault.scan_all()
        self.assertTrue(any(n["path"] == "projects/demo.md" for n in notes))

    def test_zora_brain_history_never_leaks_orphan_function_response(self):
        seen = []

        def fake_llm(_api_key, _model, payload):
            seen.append(payload["contents"])
            return {
                "candidates": [
                    {"content": {"role": "model", "parts": [{"text": "Updated cleanly."}]}}
                ]
            }

        corrupted_hist = [
            {
                "role": "user",
                "parts": [{"functionResponse": {"name": "apply_schedule", "response": {"result": {}}}}],
            },
            {"role": "model", "parts": [{"functionCall": {"name": "apply_schedule", "args": {}}}]},
            {"role": "user", "parts": [{"text": "earlier message"}]},
            {"role": "model", "parts": [{"text": "earlier reply"}]},
        ]
        reply, next_hist = zora_brain.ask_zora(
            self.db,
            self.vault,
            user_text="remove reading",
            history=corrupted_hist,
            api_key="test-key",
            llm_caller=fake_llm,
        )
        self.assertEqual(reply, "Updated cleanly.")
        sent_parts = [p for turn in seen[0] for p in turn.get("parts", [])]
        self.assertFalse(any("functionResponse" in p or "functionCall" in p for p in sent_parts))
        saved_parts = [p for turn in next_hist for p in turn.get("parts", [])]
        self.assertFalse(any("functionResponse" in p or "functionCall" in p for p in saved_parts))

    def test_ticktick_duration_parsing_and_verus_override(self):
        self.assertEqual(ticktick.parse_inline_duration("Write proposal [45m]"), 45)
        self.assertEqual(ticktick.parse_inline_duration("Deep build ~1.5h"), 90)
        self.assertEqual(ticktick.parse_inline_duration("Call mom", "dur:15m quick"), 15)
        self.assertEqual(ticktick.estimate_duration("Write proposal [45m]"), (45, "tag"))
        self.assertEqual(ticktick.estimate_duration("Email professor"), (15, "estimated"))
        self.assertEqual(ticktick.estimate_duration("Build dashboard"), (45, "estimated"))
        self.assertEqual(ticktick.estimate_duration("Ambiguous item", verus_override_min=70), (70, "verus_override"))

        saved = self.db.upsert_ticktick_meta("tt-1", estimated_min=55, pillar="money", triage_reason="Fits morning gap")
        self.assertEqual(saved["estimated_min"], 55)
        self.assertEqual(saved["triage_reason"], "Fits morning gap")
        all_meta = self.db.get_all_ticktick_meta()
        self.assertEqual(all_meta["tt-1"]["estimated_min"], 55)

    def test_ticktick_oauth_triage_buckets_reschedule_and_zora_context(self):
        data_dir = self.root / "data"
        ticktick.save_config(
            data_dir,
            {
                "client_id": "cid-123",
                "client_secret": "sec-456",
                "redirect_uri": "http://127.0.0.1:7331/ticktick/callback",
                "someday_list": "Once Upon a Time",
            },
        )
        auth_url = ticktick.build_authorize_url(data_dir)
        self.assertIn("https://ticktick.com/oauth/authorize?", auth_url)
        self.assertIn("client_id=cid-123", auth_url)

        saved_state = ticktick.load_config(data_dir)["oauth_state"]
        tok_status = ticktick.exchange_code(
            data_dir,
            code="auth-code-xyz",
            state=saved_state,
            http_req=lambda method, url, headers, body=None: {
                "access_token": "tt-access-token-test",
                "refresh_token": "tt-refresh-test",
                "expires_in": 3600,
            },
        )
        self.assertTrue(tok_status["connected"])

        posted_updates = []

        def fake_tt_http(method, url, headers, body=None):
            if method == "GET" and url.endswith("/project"):
                return [
                    {"id": "proj-work", "name": "Work", "closed": False},
                    {"id": "proj-someday", "name": "Once Upon a Time", "closed": False},
                ]
            if method == "GET" and url.endswith("/project/inbox/data"):
                return {
                    "tasks": [
                        {
                            "id": "t-inbox-1",
                            "projectId": "inbox123",
                            "title": "Email professor about lab",
                            "priority": 3,
                            "status": 0,
                        }
                    ]
                }
            if method == "GET" and url.endswith("/project/proj-work/data"):
                return {
                    "tasks": [
                        {
                            "id": "t-overdue-run",
                            "projectId": "proj-work",
                            "title": "Outdoor 5km run [40m]",
                            "dueDate": "2026-12-16T00:00:00+0100",
                            "priority": 5,
                            "status": 0,
                        },
                        {
                            "id": "t-today-1",
                            "projectId": "proj-work",
                            "title": "Finish client invoice",
                            "dueDate": "2026-12-17T00:00:00+0100",
                            "priority": 5,
                            "status": 0,
                        },
                        {
                            "id": "t-done-skip",
                            "projectId": "proj-work",
                            "title": "Already finished",
                            "dueDate": "2026-12-17T00:00:00+0100",
                            "priority": 1,
                            "status": 2,
                        },
                    ]
                }
            if method == "GET" and url.endswith("/project/proj-someday/data"):
                return {
                    "tasks": [
                        {
                            "id": "t-someday-1",
                            "projectId": "proj-someday",
                            "title": "Build infinity canvas prototype ~2h",
                            "priority": 1,
                            "status": 0,
                        }
                    ]
                }
            if method == "GET" and url.endswith("/project/proj-work/task/t-overdue-run"):
                return {
                    "id": "t-overdue-run",
                    "projectId": "proj-work",
                    "title": "Outdoor 5km run [40m]",
                    "content": "Easy pace",
                    "priority": 5,
                    "timeZone": "Europe/Ljubljana",
                }
            if method == "POST" and url.endswith("/task/t-overdue-run"):
                payload = json.loads(body.decode("utf-8"))
                posted_updates.append(payload)
                return payload
            raise AssertionError(f"Unexpected TickTick call: {method} {url}")

        ov = ticktick.get_triage_overview(
            data_dir=data_dir,
            db=self.db,
            today_str="2026-12-17",
            http_req=fake_tt_http,
        )
        self.assertTrue(ov["connected"])
        self.assertEqual([t["id"] for t in ov["overdue"]], ["t-overdue-run"])
        self.assertEqual(ov["overdue"][0]["days_overdue"], 1)
        self.assertEqual(ov["overdue"][0]["duration_min"], 40)
        self.assertTrue(ov["overdue"][0]["outdoor_hint"])
        self.assertEqual([t["id"] for t in ov["today"]], ["t-today-1"])
        self.assertEqual([t["id"] for t in ov["inbox"]], ["t-inbox-1"])
        self.assertEqual([t["id"] for t in ov["once_upon_a_time"]], ["t-someday-1"])
        self.assertTrue(ov["once_upon_a_time"][0]["only_when_completely_free"])
        self.assertEqual(ov["once_upon_a_time"][0]["duration_min"], 120)

        # Reschedule overdue outdoor task to tomorrow due to rain + verify Verus meta persistence
        moved = ticktick.reschedule_task(
            data_dir=data_dir,
            task_id="t-overdue-run",
            project_id="proj-work",
            new_date="2026-12-18",
            reason="Wet/drizzling today and sunset passed; moved to tomorrow dry window",
            estimated_min=45,
            db=self.db,
            http_req=fake_tt_http,
        )
        self.assertEqual(moved["moved_to"], "2026-12-18")
        self.assertEqual(len(posted_updates), 1)
        self.assertTrue(posted_updates[0]["dueDate"].startswith("2026-12-18T00:00:00"))
        self.assertEqual(
            self.db.get_all_ticktick_meta()["t-overdue-run"]["triage_reason"],
            "Wet/drizzling today and sunset passed; moved to tomorrow dry window",
        )

        # Verify MCP dispatch & Zora system context injection
        orig_http = ticktick._default_http
        ticktick._default_http = fake_tt_http
        try:
            mcp_dur = vertis.handle_mcp(
                self.db,
                self.vault,
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "ticktick_set_duration",
                        "arguments": {"task_id": "t-today-1", "estimated_min": 35},
                    },
                },
            )
            self.assertNotIn("error", mcp_dur)
            ctx = zora_brain.build_system_context(self.db, self.vault, weather_summary="3°C drizzle")
            self.assertIn("TickTick LIVE Task Storage (PRIMARY)", ctx)
            self.assertIn("Finish client invoice", ctx)
            self.assertIn("once_upon_a_time_BORED_ONLY", ctx)
        finally:
            ticktick._default_http = orig_http


if __name__ == "__main__":
    unittest.main()
