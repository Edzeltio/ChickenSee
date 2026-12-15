"""
collector.py — Multi-node ESP32 HTTP receiver & legacy Arduino serial reader.

Pipeline:
  ESP32 HTTP POST / Arduino JSON frame
    → ADC conversions  (raw → ppm / dB)
    → alert evaluation (§3.3.7.x thresholds)
    → SQLite insert    (tagged with node_id)
    → live telemetry snapshots  (read by camera.py for overlay)
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import random
import threading
import time
from urllib.parse import parse_qs, urlsplit

import serial
import serial.tools.list_ports

import config
import database
import wifi_manager

# ── Live telemetry snapshots ──────────────────────────────────────────────────
# Updated by the HTTP/serial thread(s); read by camera.py and SSE dashboard.
_lock = threading.Lock()
_live_cond = threading.Condition(_lock)
_live_version: int = 0
_http_stop_event: threading.Event | None = None


def _empty_snapshot(node_id: str = "default") -> dict:
    return {
        "node_id"       : node_id,
        "temperature"   : None,
        "humidity"      : None,
        "ammonia_ppm"   : None,
        "ammonia_raw"   : None,
        "sound_db"      : None,
        "sound_raw"     : None,
        "temp_status"   : config.STATUS_NORMAL,
        "hum_status"    : config.STATUS_NORMAL,
        "ammonia_status": config.STATUS_NORMAL,
        "sound_status"  : config.STATUS_NORMAL,
        "recorded_at"   : None,
    }


_live: dict = _empty_snapshot("default")
_live_by_node: dict[str, dict] = {}
_last_seen_by_node: dict[str, float] = {}
_missing_counts: dict[str, dict[str, int]] = {}
_SENSOR_DISCONNECT_MISSES = 3
_SENSOR_FIELDS = (
    ("temperature", "temp_status", None),
    ("humidity", "hum_status", None),
    ("ammonia_ppm", "ammonia_status", "ammonia_raw"),
    ("sound_db", "sound_status", "sound_raw"),
)


def get_live() -> dict:
    """Return a snapshot of the most recent sensor reading (thread-safe)."""
    with _lock:
        return dict(_live)


def get_all_live(node_filter: list[str] | None = None) -> dict[str, dict]:
    """Return ordered per-node snapshots for the multi-node camera HUD.

    Includes all configured ESP32_NODE_IDS plus any extra reporting nodes.
    Each entry carries a boolean 'stale' flag when no recent reading arrived.
    """
    now_mono = time.monotonic()
    stale_after = config.ESP32_STALE_SECONDS
    with _lock:
        ordered_ids: list[str] = []
        seen: set[str] = set()
        for nid in config.ESP32_NODE_IDS:
            if nid not in seen:
                ordered_ids.append(nid)
                seen.add(nid)
        for nid in sorted(_live_by_node.keys()):
            if nid not in seen:
                ordered_ids.append(nid)
                seen.add(nid)

        if node_filter:
            allowed = set(node_filter)
            ordered_ids = [nid for nid in ordered_ids if nid in allowed]

        result: dict[str, dict] = {}
        for nid in ordered_ids:
            snap = dict(_live_by_node.get(nid) or _empty_snapshot(nid))
            last_seen = _last_seen_by_node.get(nid)
            snap["stale"] = (
                last_seen is None or (now_mono - last_seen) > stale_after
            )
            result[nid] = snap
        return result


def _merge_snapshot(target: dict, kwargs: dict) -> None:
    """Merge non-None values into target so transient sensor nulls keep last good value."""
    for key, value in kwargs.items():
        if value is not None:
            target[key] = value
        elif target.get(key) is None:
            target[key] = value


def _apply_sensor_disconnects(node_id: str, snap: dict, kwargs: dict) -> None:
    """Clear a cached sensor reading after consecutive missing readings."""
    counts = _missing_counts.setdefault(node_id, {})
    for val_key, status_key, raw_key in _SENSOR_FIELDS:
        if val_key not in kwargs:
            continue
        val = kwargs.get(val_key)
        raw = kwargs.get(raw_key) if raw_key else None
        connected = val is not None and (raw_key is None or raw is None or raw > 0)
        if connected:
            counts[val_key] = 0
        else:
            counts[val_key] = counts.get(val_key, 0) + 1
            if counts[val_key] >= _SENSOR_DISCONNECT_MISSES:
                snap[val_key] = None
                snap[status_key] = config.STATUS_NORMAL
                if raw_key:
                    snap[raw_key] = None


def _update_live(node_id: str = "default", **kwargs) -> None:
    """Merge kwargs into the global _live snapshot and per-node snapshot."""
    global _live_version
    now_mono = time.monotonic()
    with _live_cond:
        _merge_snapshot(_live, {"node_id": node_id, **kwargs})
        node_snap = _live_by_node.setdefault(node_id, _empty_snapshot(node_id))
        _merge_snapshot(node_snap, {"node_id": node_id, **kwargs})
        _apply_sensor_disconnects(node_id, node_snap, kwargs)
        _last_seen_by_node[node_id] = now_mono
        _live_version += 1
        _live_cond.notify_all()


def _seed_from_db() -> None:
    """
    On startup, load the most recent rows from SQLite into _live / _live_by_node
    so the camera overlay immediately shows the last known values.
    """
    try:
        rows_by_node = database.get_latest_by_node()
        if rows_by_node:
            with _lock:
                for nid, row in rows_by_node.items():
                    snap = _live_by_node.setdefault(nid, _empty_snapshot(nid))
                    for key in (
                        "temperature", "humidity", "ammonia_ppm", "ammonia_raw",
                        "sound_db", "sound_raw",
                        "temp_status", "hum_status", "ammonia_status",
                        "sound_status", "recorded_at",
                    ):
                        if row.get(key) is not None:
                            snap[key] = row[key]
        row = database.get_latest()
        if row:
            with _lock:
                for key in (
                    "node_id", "temperature", "humidity", "ammonia_ppm", "sound_db",
                    "temp_status", "hum_status", "ammonia_status",
                    "sound_status", "recorded_at",
                ):
                    if row.get(key) is not None:
                        _live[key] = row[key]
            print(f"[collector] Seeded overlay from DB ({len(rows_by_node)} node(s)).")
    except Exception as exc:
        print(f"[collector] Could not seed from DB: {exc}")


# ── Auto-detect Arduino port ──────────────────────────────────────────────────
# [CONFIG] Add your board's USB vendor ID here if auto-detect fails.
_ARDUINO_VIDS = {0x2341, 0x1A86, 0x0403}
ARDUINO_RETRY_INTERVAL_S = 5.0


def _find_port() -> str | None:
    for p in serial.tools.list_ports.comports():
        if p.vid in _ARDUINO_VIDS:
            return p.device
    return None


# ── Main loop ─────────────────────────────────────────────────────────────────
def run(stop_event: threading.Event) -> None:
    # Show last known readings on the overlay while connecting.
    _seed_from_db()

    if config.SIMULATE:
        nodes = config.ESP32_NODE_IDS or ["default"]
        print(
            f"[collector] Simulation mode enabled — generating readings for "
            f"{len(nodes)} node(s) every {config.SIMULATION_INTERVAL_S:g} s."
        )
        http_thread = threading.Thread(
            target=_http_loop, args=(stop_event,), name="collector-http", daemon=True
        )
        http_thread.start()
        try:
            _simulation_loop(stop_event)
        finally:
            http_thread.join(timeout=3)
        return

    mode = (config.COLLECTOR_MODE or "http").strip().lower()
    if mode == "http":
        _http_loop(stop_event)
    elif mode == "both":
        http_thread = threading.Thread(
            target=_http_loop, args=(stop_event,), name="collector-http", daemon=True
        )
        http_thread.start()
        _serial_loop(stop_event)
        http_thread.join(timeout=3)
    else:
        _serial_loop(stop_event)


def _serial_loop(stop_event: threading.Event) -> None:
    reported_missing = False
    while not stop_event.is_set():
        # Look up the port on every connection attempt when auto-detecting:
        # USB serial port names can change after an unplug/replug.
        port = config.SERIAL_PORT or _find_port()
        if not port:
            if not reported_missing:
                print(
                    "[collector] Arduino not found. Retrying auto-detection "
                    f"every {ARDUINO_RETRY_INTERVAL_S:g} s; connect the board "
                    "or set SERIAL_PORT."
                )
                reported_missing = True
            stop_event.wait(ARDUINO_RETRY_INTERVAL_S)
            continue

        reported_missing = False
        try:
            _read_loop(port, stop_event)
            if not stop_event.is_set():
                print("[collector] Serial reader stopped unexpectedly — reconnecting.")
        except serial.SerialException as exc:
            print(
                f"[collector] Serial error on {port}: {exc} — "
                f"retrying in {ARDUINO_RETRY_INTERVAL_S:g} s …"
            )
        except Exception as exc:
            print(
                f"[collector] Unexpected error on {port}: {exc} — "
                f"retrying in {ARDUINO_RETRY_INTERVAL_S:g} s …"
            )

        # Interruptible delay also prevents a rapid reconnect loop on persistent
        # errors and lets shutdown complete without waiting for the retry timer.
        if not stop_event.is_set():
            stop_event.wait(ARDUINO_RETRY_INTERVAL_S)


_DASHBOARD_PATH = Path(__file__).resolve().parent / "dashboard.html"
_settings_callback = None


def _reevaluate_live_statuses() -> None:
    """Re-evaluate cached node alert badges immediately after threshold updates."""
    global _live_version
    with _live_cond:
        for nid, snap in _live_by_node.items():
            snap["temp_status"] = config.eval_temp(snap.get("temperature"), nid)
            snap["hum_status"] = config.eval_humidity(snap.get("humidity"), nid)
            snap["ammonia_status"] = config.eval_ammonia(snap.get("ammonia_ppm"), nid)
            snap["sound_status"] = config.eval_sound(snap.get("sound_db"), nid)
        _live_version += 1
        _live_cond.notify_all()


def set_settings_callback(callback) -> None:
    """Register a callback invoked whenever settings are updated via HTTP."""
    global _settings_callback
    _settings_callback = callback


class _ESP32RequestHandler(BaseHTTPRequestHandler):
    """Handles dashboard UI (/), POST /api/readings, and GET /api/health."""

    def log_message(self, format: str, *args) -> None:
        # Suppress default per-request stderr spam; _process() logs readings.
        return

    def _send_json(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, status: int, html: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def handle(self) -> None:
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # Normal browser tab refresh / preconnect close on Windows.
            return

    def _stream_sse(self) -> None:
        """Stream real-time node updates to browser clients via Server-Sent Events."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        last_version = -1
        try:
            while True:
                if _http_stop_event is not None and _http_stop_event.is_set():
                    break
                payload = json.dumps({"status": "ok", "nodes": get_all_live()})
                msg = f"data: {payload}\n\n".encode("utf-8")
                self.wfile.write(msg)
                self.wfile.flush()

                with _live_cond:
                    last_version = _live_version
                    # Wake immediately on any new ESP32 reading, or every 1s
                    # to refresh stale/offline state cleanly.
                    _live_cond.wait_for(
                        lambda: _live_version != last_version
                        or (_http_stop_event is not None and _http_stop_event.is_set()),
                        timeout=1.0,
                    )
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return

    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/")
        query = parse_qs(parsed.query)
        if path in ("", "/dashboard"):
            if _DASHBOARD_PATH.exists():
                self._send_html(200, _DASHBOARD_PATH.read_bytes())
                return
            self._send_json(404, {"error": "dashboard.html not found"})
            return
        if path == "/api/events":
            self._stream_sse()
            return
        if path == "/api/settings":
            import setup_ui
            self._send_json(200, {
                "settings": setup_ui.load_settings(),
                "nodes": list(get_all_live().keys()),
                "options": {
                    "segment": setup_ui.SEGMENT_OPTIONS,
                    "sync": setup_ui.SYNC_OPTIONS,
                    "position": setup_ui.POSITION_OPTIONS,
                },
            })
            return
        if path == "/api/wifi/info":
            self._send_json(200, {
                "ok": True,
                "ports": wifi_manager.list_serial_ports(),
                "local_ip": wifi_manager.get_local_lan_ip(),
                "default_server_url": wifi_manager.get_default_server_url(),
                "current_env_ssid": wifi_manager.get_current_env_ssid(),
                "pending_update": wifi_manager.get_pending_wifi_update(),
                "nodes": list(get_all_live().keys()),
            })
            return
        if path == "/api/wifi/scan":
            source = (query.get("source", [""])[0] or "").strip().lower()
            port = (query.get("port", [""])[0] or "").strip()
            if source == "esp32" or (not source and port):
                res = wifi_manager.esp32_scan_wifi(port)
            else:
                res = wifi_manager.scan_pc_wifi()
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path == "/api/wifi/status":
            port = (query.get("port", [""])[0] or "").strip()
            res = wifi_manager.esp32_get_status(port)
            self._send_json(200 if res.get("ok") else 400, res)
            return
        if path in ("/api/health", "/health"):
            self._send_json(200, {"status": "ok", "nodes": get_all_live()})
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path.rstrip("/")
        if path == "/api/settings":
            self._handle_settings_post()
            return
        if path == "/api/wifi/provision":
            self._handle_wifi_provision_post()
            return
        if path == "/api/wifi/clear":
            self._handle_wifi_clear_post()
            return
        if path not in ("/api/readings", "/readings"):
            self._send_json(404, {"error": "not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"error": "invalid Content-Length"})
            return

        if length <= 0 or length > 65536:
            self._send_json(400, {"error": "invalid payload size"})
            return

        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": f"invalid JSON: {exc}"})
            return

        items = payload if isinstance(payload, list) else [payload]
        accepted = 0
        wifi_update = None
        for item in items:
            if isinstance(item, dict):
                _process(item)
                accepted += 1
                if wifi_update is None:
                    nid = str(item.get("node_id") or "").strip()
                    if nid:
                        wifi_update = wifi_manager.pop_wifi_update_for_node(nid)

        if accepted == 0:
            self._send_json(400, {"error": "expected JSON object or list of objects"})
            return
        resp_body: dict = {"ok": True, "accepted": accepted}
        if wifi_update is not None:
            resp_body["wifi_update"] = wifi_update
        self._send_json(200, resp_body)

    def _read_json_body(self) -> tuple[dict | None, str | None]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None, "Invalid Content-Length."
        if length <= 0 or length > 65536:
            return None, "Invalid payload size."
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, f"Invalid JSON: {exc}"
        if not isinstance(data, dict):
            return None, "Expected a JSON object."
        return data, None

    def _handle_wifi_provision_post(self) -> None:
        incoming, err = self._read_json_body()
        if err or incoming is None:
            self._send_json(400, {"ok": False, "error": err or "Invalid request."})
            return

        ssid = str(incoming.get("ssid") or "").strip()
        password = str(incoming.get("password") or "")
        server_url = str(incoming.get("server_url") or "").strip()
        port = str(incoming.get("port") or "").strip()
        save_env = bool(incoming.get("save_env", False))
        push_online = bool(incoming.get("push_online", False))
        target_nodes = incoming.get("target_nodes")
        if target_nodes is not None and not isinstance(target_nodes, list):
            target_nodes = None

        if not ssid:
            self._send_json(400, {"ok": False, "error": "Wi-Fi SSID is required."})
            return
        if not (port or push_online or save_env):
            self._send_json(
                400,
                {"ok": False, "error": "Select a COM port, Push to Online Nodes, or Save to .env."},
            )
            return

        result: dict = {"ok": True}
        if save_env:
            try:
                result["env"] = wifi_manager.save_wifi_to_env(ssid, password, server_url)
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Failed to update .env: {exc}"})
                return

        if push_online:
            result["online"] = wifi_manager.queue_online_wifi_update(
                ssid, password, server_url, target_nodes=target_nodes
            )

        if port:
            usb_res = wifi_manager.esp32_provision_wifi(port, ssid, password, server_url)
            result["usb"] = usb_res
            if not usb_res.get("ok"):
                result["ok"] = False
                result["error"] = usb_res.get("error", "USB provisioning failed.")
                self._send_json(400, result)
                return

        result["pending_update"] = wifi_manager.get_pending_wifi_update()
        self._send_json(200, result)

    def _handle_wifi_clear_post(self) -> None:
        incoming, err = self._read_json_body()
        if err or incoming is None:
            self._send_json(400, {"ok": False, "error": err or "Invalid request."})
            return

        port = str(incoming.get("port") or "").strip()
        clear_pending = bool(incoming.get("clear_pending", False))
        result: dict = {"ok": True}

        if clear_pending:
            wifi_manager.clear_pending_wifi_update()
            result["pending_cleared"] = True

        if port:
            usb_res = wifi_manager.esp32_clear_wifi(port)
            result["usb"] = usb_res
            if not usb_res.get("ok"):
                result["ok"] = False
                result["error"] = usb_res.get("error", "Failed to clear ESP32 Wi-Fi config.")
                self._send_json(400, result)
                return

        result["pending_update"] = wifi_manager.get_pending_wifi_update()
        self._send_json(200, result)

    def _handle_settings_post(self) -> None:
        import setup_ui

        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(400, {"ok": False, "errors": ["Invalid Content-Length."]})
            return
        if length <= 0 or length > 65536:
            self._send_json(400, {"ok": False, "errors": ["Invalid payload size."]})
            return

        raw = self.rfile.read(length)
        try:
            incoming = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(400, {"ok": False, "errors": [f"Invalid JSON: {exc}"]})
            return

        if not isinstance(incoming, dict):
            self._send_json(400, {"ok": False, "errors": ["Expected a JSON object."]})
            return

        candidate = {**setup_ui.load_settings(), **incoming}
        errors = setup_ui._validate_values(candidate)
        if errors:
            self._send_json(400, {"ok": False, "errors": errors})
            return

        setup_ui.save_settings(candidate)
        if _settings_callback is not None:
            _settings_callback(candidate)
        else:
            config.apply_settings(candidate)
        _reevaluate_live_statuses()
        print("[collector] Settings updated via web dashboard.")
        self._send_json(200, {"ok": True, "settings": candidate})


class _ESP32HTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that avoids unsafe SO_REUSEADDR semantics on Windows."""

    allow_reuse_address = not config.IS_WINDOWS


def create_http_server(
    host: str | None = None, port: int | None = None
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer for ESP32 POST ingestion."""
    bind_host = config.ESP32_HTTP_HOST if host is None else host
    bind_port = config.ESP32_HTTP_PORT if port is None else port
    return _ESP32HTTPServer((bind_host, bind_port), _ESP32RequestHandler)


def _http_loop(stop_event: threading.Event) -> None:
    global _http_stop_event
    _http_stop_event = stop_event
    try:
        server = create_http_server()
    except OSError as exc:
        _http_stop_event = None
        print(
            f"[collector] ERROR: Cannot bind HTTP server on "
            f"{config.ESP32_HTTP_HOST}:{config.ESP32_HTTP_PORT} ({exc}). "
            "Port may already be in use or blocked by another service. "
            "Update ESP32_HTTP_PORT in .env (then run sync_esp32.bat) or free the port."
        )
        return
    host, port = server.server_address[:2]
    print(
        f"[collector] ESP32 HTTP receiver listening on http://{host}:{port}/api/readings "
        f"(dashboard: http://localhost:{port}/)"
    )
    server_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="esp32-http-server",
        daemon=True,
    )
    server_thread.start()
    try:
        while not stop_event.is_set():
            stop_event.wait(0.25)
    finally:
        with _live_cond:
            _live_cond.notify_all()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=3)
        _http_stop_event = None
        print("[collector] ESP32 HTTP receiver stopped.")


def _simulation_loop(stop_event: threading.Event) -> None:
    """Generate realistic sensor payloads for all configured ESP32 nodes."""
    started = time.monotonic()
    nodes = config.ESP32_NODE_IDS or ["default"]
    while not stop_event.is_set():
        elapsed = time.monotonic() - started
        for idx, nid in enumerate(nodes):
            phase = idx * 0.9
            temperature = round(25.0 + 2.5 * math.sin(elapsed / 45.0 + phase) + random.uniform(-0.3, 0.3), 1)
            humidity = round(60.0 + 6.0 * math.sin(elapsed / 60.0 + phase) + random.uniform(-0.8, 0.8), 1)
            ammonia_raw = max(0, min(1023, int(90 + 30 * math.sin(elapsed / 35.0 + phase) + random.uniform(-6, 6))))
            sound_raw = max(0, min(1023, int(460 + 80 * math.sin(elapsed / 12.0 + phase) + random.uniform(-30, 30))))
            _process({
                "node_id": nid,
                "temperature": temperature,
                "humidity": humidity,
                "mq137_raw": ammonia_raw,
                "sound_rms": sound_raw,
                "warming": False,
            })
        stop_event.wait(config.SIMULATION_INTERVAL_S)


def _read_loop(port: str, stop_event: threading.Event) -> None:
    print(f"[collector] Opening {port} @ {config.SERIAL_BAUD} baud …")
    with serial.Serial(port, config.SERIAL_BAUD, timeout=10) as ser:
        print("[collector] Connected to Arduino.")
        while not stop_event.is_set():
            raw = ser.readline()
            if not raw:
                continue

            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("{"):
                print(f"[arduino]   {line}")
                continue

            try:
                payload = json.loads(line)
            except json.JSONDecodeError as exc:
                print(f"[collector] Bad JSON ({exc}): {line!r}")
                continue

            if "error" in payload:
                print(f"[arduino]   error: {payload['error']}")
                continue

            if "info" in payload:
                print(f"[arduino]   {payload['info']}")
                continue

            _process(payload)


def _process(payload: dict) -> None:
    from datetime import datetime, timezone

    node_id = str(payload.get("node_id") or "default").strip() or "default"
    temperature = payload.get("temperature")   # °C   or None (DHT22 null)
    humidity    = payload.get("humidity")      # %    or None (DHT22 null)
    ammonia_raw = payload.get("mq135_raw")     # ADC 0–1023 or None (MQ-135)
    if ammonia_raw is None:
        ammonia_raw = payload.get("mq137_raw") # legacy MQ-137 field name

    # Accept raw readings from the current sketch and calculated values from
    # older sketches.  Do not use `or` here: zero is a valid ADC reading.
    sound_raw = payload.get("sound_rms")
    if sound_raw is None:
        sound_raw = payload.get("sound_peak")

    warming = bool(payload.get("warming", 0))

    # During MQ-137 warm-up the reading is meaningless — treat as None so the
    # overlay shows the last known good value and no false alert is stored.
    ammonia_ppm = None if warming else (
        config.adc_to_ppm(ammonia_raw)
        if ammonia_raw is not None
        else payload.get("ammonia_ppm", payload.get("ammonia"))
    )
    sound_db = (
        config.adc_to_db(sound_raw)
        if sound_raw is not None
        else payload.get("sound_db", payload.get("sound"))
    )

    t_status = config.eval_temp(temperature, node_id)
    h_status = config.eval_humidity(humidity, node_id)
    a_status = config.eval_ammonia(ammonia_ppm, node_id)
    s_status = config.eval_sound(sound_db, node_id)

    recorded_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    # Skip storing / uploading if no real sensor reading was detected.
    # A bare/unconnected KY-038 reports sound_rms=0 (mapped to SOUND_DB_MIN),
    # so treat sound_raw==0 alone without DHT11 or MQ-135 as no sensor detected.
    dht_detected = temperature is not None or humidity is not None
    gas_detected = ammonia_ppm is not None
    sound_detected = sound_db is not None and (sound_raw is None or sound_raw > 0)
    if not (dht_detected or gas_detected or sound_detected):
        _update_live(
            node_id        = node_id,
            temperature    = None,
            humidity       = None,
            ammonia_ppm    = None,
            ammonia_raw    = ammonia_raw,
            sound_db       = None,
            sound_raw      = sound_raw,
            temp_status    = config.STATUS_NORMAL,
            hum_status     = config.STATUS_NORMAL,
            ammonia_status = config.STATUS_NORMAL,
            sound_status   = config.STATUS_NORMAL,
            recorded_at    = recorded_at,
        )
        print(
            f"[collector:{node_id}] {recorded_at[11:19]} "
            "No sensor detected — skipping DB insert and Supabase upload."
        )
        return

    # Persist to SQLite (at least one sensor reading was detected).
    row_id = database.insert_reading(
        temperature    = temperature,
        humidity       = humidity,
        ammonia_ppm    = ammonia_ppm,
        ammonia_raw    = ammonia_raw,
        sound_db       = sound_db,
        sound_raw      = sound_raw,
        temp_status    = t_status,
        hum_status     = h_status,
        ammonia_status = a_status,
        sound_status   = s_status,
        recorded_at    = recorded_at,
        node_id        = node_id,
    )

    # Merge into live snapshot — None values keep the last known good reading.
    _update_live(
        node_id        = node_id,
        temperature    = temperature,
        humidity       = humidity,
        ammonia_ppm    = ammonia_ppm,
        ammonia_raw    = ammonia_raw,
        sound_db       = sound_db,
        sound_raw      = sound_raw,
        temp_status    = t_status,
        hum_status     = h_status,
        ammonia_status = a_status,
        sound_status   = s_status,
        recorded_at    = recorded_at,
    )

    # Console log — show warming notice for ammonia when relevant.
    nh3_display = "warming up…" if (warming and ammonia_raw is not None) else ammonia_ppm
    print(
        f"[collector:{node_id}] #{row_id} {recorded_at[11:19]}"
        f"  temp={temperature}°C"
        f"  hum={humidity}%"
        f"  NH3={nh3_display} ppm"
        f"  snd={sound_db} dB"
        + (
            "  !! " + "  ".join(
                f"{lbl}:{config.STATUS_LABEL[st]}"
                for lbl, st in [
                    ("TEMP", t_status), ("HUM", h_status),
                    ("NH3", a_status),  ("SND", s_status),
                ]
                if st
            )
            if any([t_status, h_status, a_status, s_status]) else ""
        )
    )
