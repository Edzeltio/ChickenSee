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
import wifi_manager  # noqa: E402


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
        wifi_manager.clear_pending_wifi_update()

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

    def test_windows_netsh_wifi_parser_flags_5ghz_and_wpa3(self):
        sample = """
SSID 1 : Farm_2.4G
    Network type            : Infrastructure
    Authentication          : WPA2-Personal
    Encryption              : CCMP
    BSSID 1                 : aa:bb:cc:dd:ee:01
         Signal             : 82%
         Band               : 2.4 GHz
         Channel            : 6

SSID 2 : Fast_5G_Only
    Network type            : Infrastructure
    Authentication          : WPA2-Personal
    Encryption              : CCMP
    BSSID 1                 : aa:bb:cc:dd:ee:02
         Signal             : 95%
         Band               : 5 GHz
         Channel            : 149

SSID 3 : Strict_WPA3
    Network type            : Infrastructure
    Authentication          : WPA3-Personal
    Encryption              : CCMP
    BSSID 1                 : aa:bb:cc:dd:ee:03
         Signal             : 70%
         Band               : 2.4 GHz
         Channel            : 11
"""
        nets = wifi_manager._parse_windows_netsh_output(sample)
        by_name = {n["ssid"]: n for n in nets}
        self.assertEqual(len(nets), 3)
        self.assertFalse(by_name["Farm_2.4G"]["is_5ghz_only"])
        self.assertFalse(by_name["Farm_2.4G"]["wpa3_only"])
        self.assertEqual(by_name["Farm_2.4G"]["ch"], 6)

        self.assertTrue(by_name["Fast_5G_Only"]["is_5ghz_only"])
        self.assertTrue(by_name["Strict_WPA3"]["wpa3_only"])
        # 2.4 GHz networks sort ahead of 5 GHz-only networks
        self.assertEqual(nets[-1]["ssid"], "Fast_5G_Only")

    def test_esp32_usb_serial_scan_and_provision_ignores_sensor_noise(self):
        class FakeSerial:
            def __init__(self, responses):
                self._lines = list(responses)
                self.written = []
                self.dtr = True
                self.rts = True
                self.opened_with = None

            def open(self):
                self.opened_with = (self.dtr, self.rts)

            def close(self):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

            def reset_input_buffer(self):
                pass

            def write(self, data):
                self.written.append(data)

            def flush(self):
                pass

            def readline(self):
                return self._lines.pop(0) if self._lines else b""

        fake_scan_ser = FakeSerial([
            b'{"node_id":"Pen2_Down_6","temperature":28.5}\n',
            b'WIFI_SCAN_RESULT:{"node_id":"Pen2_Down_6","networks":[{"ssid":"Coop24","rssi":-54,"ch":6,"auth":"WPA2","open":false}]}\n',
        ])
        with patch.object(wifi_manager, "_open_esp32_serial", return_value=fake_scan_ser):
            scan = wifi_manager.esp32_scan_wifi("COM6")
        self.assertTrue(scan["ok"])
        self.assertEqual(scan["node_id"], "Pen2_Down_6")
        self.assertEqual(scan["networks"][0]["ssid"], "Coop24")
        self.assertEqual(fake_scan_ser.written, [b"WIFI_SCAN\n"])

        fake_prov_ser = FakeSerial([
            b'WIFI_CONFIG_OK:{"node_id":"Pen2_Down_6","ssid":"Coop24","server_url":"http://192.168.1.50:8080/api/readings"}\n',
            b'....\n',
            b'WIFI_STATUS_RESULT:{"node_id":"Pen2_Down_6","ssid":"Coop24","connected":true,"ip":"192.168.1.77","rssi":-55,"ap_mode":false,"reason":0,"reason_text":"NONE"}\n',
        ])
        with patch.object(wifi_manager, "_open_esp32_serial", return_value=fake_prov_ser):
            prov = wifi_manager.esp32_provision_wifi(
                "COM6", "Coop24", "secret123", "http://192.168.1.50:8080/api/readings"
            )
        self.assertTrue(prov["ok"])
        self.assertTrue(prov["status"]["connected"])
        self.assertEqual(prov["status"]["ip"], "192.168.1.77")
        self.assertTrue(fake_prov_ser.written[0].startswith(b"WIFI_CONFIG:"))

    def test_wifi_api_info_online_ota_push_and_env_update(self):
        env_file = Path(self.temp.name) / ".env"
        env_file.write_text(
            "# Keep this comment\nWIFI_SSID=OldNet\nWIFI_PASSWORD=oldpass\nOPTIPLEX_IP=192.168.1.10\nESP32_HTTP_PORT=8080\n",
            encoding="utf-8",
        )
        fake_esp32_dir = Path(self.temp.name) / "esp32"
        (fake_esp32_dir / "Pen2_Down").mkdir(parents=True)
        (fake_esp32_dir / "Pen2_Down" / "Pen2_Down.ino").write_text("// stub", encoding="utf-8")

        res = wifi_manager.save_wifi_to_env(
            "New Farm WiFi",
            "pass#123",
            "http://192.168.1.99:8080/api/readings",
            env_path=env_file,
            esp32_dir=fake_esp32_dir,
        )
        self.assertTrue(res["env_updated"])
        self.assertEqual(res["headers_updated"], 1)
        env_text = env_file.read_text(encoding="utf-8")
        self.assertIn("# Keep this comment", env_text)
        self.assertIn('WIFI_SSID="New Farm WiFi"', env_text)
        self.assertIn("OPTIPLEX_IP=192.168.1.99", env_text)

        server = collector.create_http_server(host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            # Queue an online OTA Wi-Fi push via HTTP API
            req = Request(
                f"http://127.0.0.1:{port}/api/wifi/provision",
                data=json.dumps({
                    "ssid": "CoopWiFi",
                    "password": "top-secret-password",
                    "server_url": "http://192.168.1.99:8080/api/readings",
                    "push_online": True,
                }).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertEqual(body["pending_update"]["ssid"], "CoopWiFi")
                self.assertNotIn("password", body["pending_update"])

            # GET /api/wifi/info never leaks password
            with urlopen(f"http://127.0.0.1:{port}/api/wifi/info", timeout=3) as resp:
                info = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(info["ok"])
                self.assertEqual(info["pending_update"]["ssid"], "CoopWiFi")
                self.assertNotIn("password", info["pending_update"])

            # First POST /api/readings from Pen2_Down_6 receives wifi_update once
            reading_body = json.dumps({
                "node_id": "Pen2_Down_6",
                "temperature": 28.0,
                "humidity": 60.0,
                "mq135_raw": 50,
                "sound_db": 45.0,
                "warming": 0,
            }).encode("utf-8")
            r1 = Request(
                f"http://127.0.0.1:{port}/api/readings",
                data=reading_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(r1, timeout=3) as resp:
                d1 = json.loads(resp.read().decode("utf-8"))
                self.assertIn("wifi_update", d1)
                self.assertEqual(d1["wifi_update"]["ssid"], "CoopWiFi")
                self.assertEqual(d1["wifi_update"]["password"], "top-secret-password")

            # Second POST from same node does NOT re-receive wifi_update
            r2 = Request(
                f"http://127.0.0.1:{port}/api/readings",
                data=reading_body,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(r2, timeout=3) as resp:
                d2 = json.loads(resp.read().decode("utf-8"))
                self.assertNotIn("wifi_update", d2)

            # Dashboard includes the Wi-Fi Setup UI
            with urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
                html = resp.read().decode("utf-8")
                self.assertIn("ESP32 Wi-Fi Setup", html)
                self.assertIn("/api/wifi/scan", html)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
