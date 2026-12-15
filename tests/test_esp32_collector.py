"""Tests for wireless ESP32 HTTP ingestion, multi-node SQLite, and sync."""

import json
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

if "serial" not in sys.modules:
    serial_module = types.ModuleType("serial")
    serial_module.SerialException = type("SerialException", (Exception,), {})
    serial_tools = types.ModuleType("serial.tools")
    serial_ports = types.ModuleType("serial.tools.list_ports")
    serial_ports.comports = lambda: []
    serial_tools.list_ports = serial_ports
    serial_module.tools = serial_tools
    sys.modules["serial"] = serial_module
    sys.modules["serial.tools"] = serial_tools
    sys.modules["serial.tools.list_ports"] = serial_ports

import collector  # noqa: E402
import config  # noqa: E402
import database  # noqa: E402
import sync  # noqa: E402


class ESP32CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp.name) / "esp32_test.db"
        self.path_patch = patch.object(config, "DB_PATH", str(self.db_path))
        self.path_patch.start()
        database._conn = None
        database.init()
        collector._live_by_node.clear()
        collector._last_seen_by_node.clear()
        collector._missing_counts.clear()

    def tearDown(self):
        if database._conn is not None:
            database._conn.close()
            database._conn = None
        self.path_patch.stop()
        self.temp.cleanup()

    def test_http_receiver_ingests_six_esp32_nodes_and_exposes_health(self):
        server = collector.create_http_server(host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            node_ids = [
                "Pen1_UP_1", "Pen1_Middle_2", "Pen1_Down_3",
                "Pen2_UP_4", "Pen2_Middle_5", "Pen2_Down_6",
            ]
            for idx, nid in enumerate(node_ids):
                body = json.dumps({
                    "node_id": nid,
                    "temperature": 25.0 + idx,
                    "humidity": 60.0,
                    "mq135_raw": 50 + idx * 10,
                    "sound_rms": 300,
                    "warming": 0,
                }).encode("utf-8")
                req = Request(
                    f"http://127.0.0.1:{port}/api/readings",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])

            with urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                html = resp.read().decode("utf-8")
                self.assertIn("ChickenSee Sensor Monitor", html)

            with urlopen(f"http://127.0.0.1:{port}/api/health", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                for idx, nid in enumerate(node_ids):
                    self.assertIn(nid, health["nodes"])
                    self.assertFalse(health["nodes"][nid]["stale"])
                    self.assertEqual(health["nodes"][nid]["temperature"], 25.0 + idx)

            # Verify real-time SSE stream emits an immediate JSON event frame.
            with urlopen(f"http://127.0.0.1:{port}/api/events", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                first_line = resp.readline().decode("utf-8").strip()
                self.assertTrue(first_line.startswith("data: "))
                event_data = json.loads(first_line[6:])
                self.assertIn("Pen1_UP_1", event_data["nodes"])

            unsynced = database.get_unsynced()
            self.assertEqual(len(unsynced), 6)
            self.assertEqual([r["node_id"] for r in unsynced], node_ids)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_sync_includes_node_id_in_supabase_payload(self):
        database.insert_reading(
            27.5, 62.0, 4.5, 46, 58.0, 360, 0, 0, 0, 0, node_id="Pen2_Down"
        )
        fake_client = Mock()
        with patch.object(sync, "_client", fake_client):
            self.assertEqual(sync._sync_once(), 1)
        payload = fake_client.table.return_value.upsert.call_args[0][0]
        self.assertEqual(payload[0]["node_id"], "Pen2_Down")

    def test_legacy_sqlite_table_is_auto_migrated_with_node_id(self):
        database._conn.close()
        database._conn = None
        legacy_db = Path(self.temp.name) / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        try:
            conn.execute("""
                CREATE TABLE sensor_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at TEXT NOT NULL,
                    temperature REAL, humidity REAL,
                    ammonia_ppm REAL, ammonia_raw INTEGER,
                    sound_db REAL, sound_raw INTEGER,
                    temp_status INTEGER NOT NULL DEFAULT 0,
                    hum_status INTEGER NOT NULL DEFAULT 0,
                    ammonia_status INTEGER NOT NULL DEFAULT 0,
                    sound_status INTEGER NOT NULL DEFAULT 0,
                    synced INTEGER NOT NULL DEFAULT 0
                )
            """)
            conn.commit()
        finally:
            conn.close()

        with patch.object(config, "DB_PATH", str(legacy_db)):
            database._conn = None
            database.init()
            row_id = database.insert_reading(
                26.0, 55.0, 3.0, 31, 50.0, 200, 0, 0, 0, 0, node_id="Pen1_Middle"
            )
            latest = database.get_latest_by_node()
            self.assertIn("Pen1_Middle", latest)
            self.assertEqual(row_id, 1)

    def test_sync_esp32_env_generates_headers_for_all_six_nodes(self):
        import sync_esp32_env

        env_file = Path(self.temp.name) / ".env"
        env_file.write_text(
            'WIFI_SSID="Farm_2.4G"\n'
            'WIFI_PASSWORD="my\\"pass"\n'
            'OPTIPLEX_IP=192.168.1.50\n'
            'ESP32_HTTP_PORT=8080\n',
            encoding="utf-8",
        )
        fake_esp32_dir = Path(self.temp.name) / "esp32"
        for name in ("Pen1_Up", "Pen1_Middle", "Pen1_Down", "Pen2_Up", "Pen2_Middle", "Pen2_Down"):
            folder = fake_esp32_dir / name
            folder.mkdir(parents=True)
            (folder / f"{name}.ino").write_text("// stub", encoding="utf-8")

        written = sync_esp32_env.sync_esp32_headers(env_file, fake_esp32_dir)
        self.assertEqual(len(written), 6)
        content = (fake_esp32_dir / "Pen1_Up" / "esp32_secrets.h").read_text(encoding="utf-8")
        self.assertIn('WIFI_SSID     = "Farm_2.4G";', content)
        self.assertIn('SERVER_URL    = "http://192.168.1.50:8080/api/readings";', content)

    def test_no_sensor_detected_is_not_uploaded_to_supabase(self):
        # 1. Collector ignores all-null payloads AND bare ESP32s with sound_rms=0.
        collector._process({
            "node_id": "Pen1_UP_1",
            "temperature": None,
            "humidity": None,
            "mq135_raw": None,
            "sound_rms": None,
            "warming": 1,
        })
        collector._process({
            "node_id": "Pen1_UP_1",
            "temperature": None,
            "humidity": None,
            "mq135_raw": 0,
            "sound_rms": 0,
            "warming": 1,
        })
        self.assertEqual(database.get_unsynced(), [])

        # 2. Even if empty or sound_raw=0-only rows exist in SQLite, sync skips them.
        database.insert_reading(
            None, None, None, None, None, None, 0, 0, 0, 0, node_id="Pen1_UP_1"
        )
        database.insert_reading(
            None, None, None, 0, 40.0, 0, 0, 0, 0, 0, node_id="Pen1_UP_1"
        )
        fake_client = Mock()
        with patch.object(sync, "_client", fake_client):
            self.assertEqual(sync._sync_once(), 0)
        fake_client.table.assert_not_called()
        self.assertEqual(database.get_unsynced(), [])

    def test_simulate_mode_starts_http_dashboard_server(self):
        stop_event = threading.Event()
        http_started = threading.Event()

        def fake_http_loop(evt):
            http_started.set()
            evt.wait(2)

        def fake_sim_loop(evt):
            http_started.wait(timeout=2)
            evt.set()

        with (
            patch.object(config, "SIMULATE", True),
            patch.object(collector, "_seed_from_db"),
            patch.object(collector, "_http_loop", side_effect=fake_http_loop),
            patch.object(collector, "_simulation_loop", side_effect=fake_sim_loop),
        ):
            collector.run(stop_event)

        self.assertTrue(http_started.is_set())

    def test_settings_api_get_and_post_validates_and_saves(self):
        import setup_ui

        temp_settings = Path(self.temp.name) / "settings.json"
        applied = []
        collector.set_settings_callback(applied.append)
        server = collector.create_http_server(host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            with patch.object(setup_ui, "SETTINGS_PATH", temp_settings):
                with urlopen(f"http://127.0.0.1:{port}/api/settings", timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertIn("temp_warn_high", body["settings"])
                    self.assertIn("segment", body["options"])

                req = Request(
                    f"http://127.0.0.1:{port}/api/settings",
                    data=json.dumps({"temp_warn_high": 33.5, "sync_interval_s": 15}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                    res = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(res["ok"])
                    self.assertEqual(res["settings"]["temp_warn_high"], 33.5)

                saved = json.loads(temp_settings.read_text(encoding="utf-8"))
                self.assertEqual(saved["temp_warn_high"], 33.5)
                self.assertEqual(saved["sync_interval_s"], 15)
                self.assertEqual(len(applied), 1)
                self.assertEqual(applied[0]["temp_warn_high"], 33.5)

                # Save individual node thresholds and verify independent alert evaluation.
                per_node_req = Request(
                    f"http://127.0.0.1:{port}/api/settings",
                    data=json.dumps({
                        "node_thresholds": {
                            "Pen1_Up": {"temp_warn_high": 35.0},
                            "Pen1_Down": {"temp_warn_high": 28.0},
                        }
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(per_node_req, timeout=3) as resp:
                    self.assertEqual(resp.status, 200)
                config.apply_settings(setup_ui.load_settings())
                self.assertEqual(config.eval_temp(30.0, "Pen1_Up"), config.STATUS_NORMAL)
                self.assertEqual(config.eval_temp(30.0, "Pen1_Down"), config.STATUS_WARNING)
        finally:
            config.NODE_THRESHOLDS = {}
            collector.set_settings_callback(None)
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_mq135_raw_to_ppm_rs_r0_conversion(self):
        self.assertIsNone(config.adc_to_ppm(None))
        self.assertEqual(config.adc_to_ppm(0), 0.0)
        clean_air = config.adc_to_ppm(153)
        moderate = config.adc_to_ppm(250)
        high = config.adc_to_ppm(350)
        self.assertLess(clean_air, 6.0)
        self.assertGreater(moderate, clean_air)
        self.assertGreater(high, moderate)
        self.assertEqual(config.adc_to_ppm(1023), round(config.MQ137_MAX_PPM, 2))

    def test_http_loop_handles_port_bind_permission_error(self):
        stop_event = threading.Event()
        with patch.object(
            collector,
            "create_http_server",
            side_effect=PermissionError(10013, "Access denied"),
        ):
            collector._http_loop(stop_event)
        self.assertIsNone(collector._http_stop_event)

    def test_disconnected_sensor_clears_after_consecutive_missing_readings(self):
        collector._process({
            "node_id": "Pen1_Down_3",
            "temperature": 28.5,
            "humidity": 60.0,
            "mq135_raw": 120,
            "sound_rms": 300,
            "warming": 0,
        })
        snap = collector.get_all_live()["Pen1_Down_3"]
        self.assertEqual(snap["temperature"], 28.5)
        self.assertEqual(snap["humidity"], 60.0)

        # Single transient miss keeps the last good reading; 3 consecutive misses clear it.
        for expected_temp in (28.5, 28.5, None):
            collector._process({
                "node_id": "Pen1_Down_3",
                "temperature": None,
                "humidity": None,
                "mq135_raw": 120,
                "sound_rms": 300,
                "warming": 0,
            })
            snap = collector.get_all_live()["Pen1_Down_3"]
            self.assertEqual(snap["temperature"], expected_temp)
        self.assertIsNone(snap["humidity"])
        self.assertFalse(snap["stale"])

    def test_sound_db_payload_without_sound_rms_is_ingested(self):
        collector._process({
            "node_id": "Pen2_Middle_5",
            "temperature": 32.0,
            "humidity": 70.0,
            "mq135_raw": 100,
            "sound_db": 45.6,
            "warming": 1,
        })
        snap = collector.get_all_live()["Pen2_Middle_5"]
        self.assertEqual(snap["sound_db"], 45.6)
        self.assertIsNone(snap["sound_raw"])
        unsynced = database.get_unsynced()
        self.assertEqual(len(unsynced), 1)
        self.assertEqual(unsynced[0]["sound_db"], 45.6)


if __name__ == "__main__":
    unittest.main()
