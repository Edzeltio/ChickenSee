"""
config.py — Single source of truth for all settings.
All [CONFIG] labels mark values you may need to change.
"""

import os
import platform
from pathlib import Path
from urllib.parse import quote

# Detect platform
IS_WINDOWS: bool = platform.system() == "Windows"

# Root sensor/ directory (one level up from python/)
SENSOR_DIR: Path = Path(__file__).parent.parent

def _env_bool(name: str, default: bool = False) -> bool:
    """Read a boolean environment variable without accepting ambiguous values."""
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


# ── Sensor Collector (Wireless ESP32 HTTP / Legacy USB Serial) ────────────────
# [CONFIG] How sensors connect to the OptiPlex:
#   "http"   — Wireless ESP32 nodes POST JSON over local Wi-Fi (recommended)
#   "serial" — Legacy single Arduino Uno over USB serial
#   "both"   — Accept wireless ESP32 HTTP posts AND USB serial at the same time
COLLECTOR_MODE: str = os.environ.get("COLLECTOR_MODE", "http").strip().lower()

# [CONFIG] HTTP listener for wireless ESP32 nodes on the local network.
ESP32_HTTP_HOST: str = os.environ.get("ESP32_HTTP_HOST", "192.168.254.119").strip()
ESP32_HTTP_PORT: int = int(os.environ.get("ESP32_HTTP_PORT", "8080"))

# [CONFIG] Expected ESP32 node IDs (2 pens x 3 ESP32 nodes by default).
# Override via ESP32_NODES in .env (comma-separated).
def _parse_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


ESP32_NODE_IDS: list[str] = _parse_csv(
    os.environ.get(
        "ESP32_NODES",
        "Pen1_UP_1,Pen1_Middle_2,Pen1_Down_3,Pen2_UP_4,Pen2_Middle_5,Pen2_Down_6",
    )
)

# [CONFIG] Seconds without a reading before a node is shown as OFFLINE on HUD.
ESP32_STALE_SECONDS: float = float(os.environ.get("ESP32_STALE_SECONDS", "15.0"))

# [CONFIG] Per-camera HUD node filters (comma-separated).
# Default: Pen 1 on Tapo C530WS, Pen 2 on V380.
# Set to blank (e.g. TAPO_HUD_NODES=) to display ALL nodes on that camera.
TAPO_HUD_NODES: list[str] = _parse_csv(
    os.environ.get("TAPO_HUD_NODES", "Pen1_UP_1,Pen1_Middle_2,Pen1_Down_3")
)
V380_HUD_NODES: list[str] = _parse_csv(
    os.environ.get("V380_HUD_NODES", "Pen2_UP_4,Pen2_Middle_5,Pen2_Down_6")
)

# ── Serial Port (legacy Arduino Uno) ──────────────────────────────────────────
# [CONFIG] USB port the Arduino Uno is connected to. Leave blank to auto-detect.
#   Windows      : "COM3", "COM4" … (check Arduino IDE → Tools → Port)
#   Linux mini PC: "/dev/ttyACM0"  or  "/dev/ttyUSB0"
SERIAL_PORT: str = os.environ.get("SERIAL_PORT", "").strip()

# [CONFIG] Must match BAUD_RATE in sensor_reader.ino
SERIAL_BAUD: int = 115200

# Run without an Arduino. This exercises the database, sync, and camera
# overlay while the mini PC is being commissioned.
SIMULATE: bool = _env_bool("SIMULATE", False)
SIMULATION_INTERVAL_S: float = float(
    os.environ.get("SIMULATION_INTERVAL_S", "2.0")
)

# ── Database ──────────────────────────────────────────────────────────────────
# [CONFIG] Path to the local SQLite file.
#   Windows example  : "C:/Users/YourName/Documents/sensor_data.db"
#   Linux mini PC    : "/home/youruser/sensor_data.db"
DB_PATH: str = os.environ.get(
    "DB_PATH",
    str(SENSOR_DIR / "data" / "sensor_data.db"),
)

# ── Supabase ──────────────────────────────────────────────────────────────────
SUPABASE_URL:   str = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY:   str = os.environ.get("SUPABASE_KEY", "")
SUPABASE_TABLE: str = "sensor_logs"

# [CONFIG] Rows per upsert call. Lower if you hit Supabase payload-size errors.
SYNC_BATCH_SIZE: int = 500

# [CONFIG] Seconds between Supabase sync attempts.
SYNC_INTERVAL_S: float = float(os.environ.get("SYNC_INTERVAL_S", "30.0"))

# ── Tapo C530WS IP Camera (RTSP over Wi-Fi or routed network) ─────────────────
# The mini PC can reach the camera locally, through a VPN, or through a
# firewall/NAT rule that forwards an external RTSP port to the camera.
#
# How to find / set credentials:
#   1. Open the Tapo app → select your C530WS → tap ⚙ Settings
#   2. Go to Advanced Settings → RTSP — enable it and set a username/password
#   3. Set TAPO_CONNECTION_MODE to local, remote, or auto in .env
#
# local: try only the camera's LAN address
# remote: try only TAPO_REMOTE_RTSP_URL or TAPO_REMOTE_HOST
# auto: try local first, then remote (recommended when the mini PC may move)
TAPO_CONNECTION_MODE: str = os.environ.get(
    "TAPO_CONNECTION_MODE", "auto"
).strip().lower()
TAPO_IP:       str = os.environ.get("TAPO_IP", "").strip()
TAPO_USER:     str = os.environ.get("TAPO_USER", "admin")
TAPO_PASSWORD: str = os.environ.get("TAPO_PASSWORD", "")

# [CONFIG] Stream quality.
#   "main" → high-quality stream (1080p / 2K)  — uses more bandwidth
#   "sub"  → lower-resolution stream (~360p)   — better for slow networks
TAPO_STREAM: str = os.environ.get("TAPO_STREAM", "main")

# You can provide a complete URL when a router/VPN uses a non-standard path or
# port. Otherwise the host/port settings below build the standard stream URL.
TAPO_LOCAL_RTSP_URL: str = os.environ.get("TAPO_LOCAL_RTSP_URL", "").strip()
TAPO_REMOTE_RTSP_URL: str = os.environ.get("TAPO_REMOTE_RTSP_URL", "").strip()
TAPO_REMOTE_HOST: str = os.environ.get("TAPO_REMOTE_HOST", "").strip()
TAPO_LOCAL_PORT: int = int(os.environ.get("TAPO_LOCAL_PORT", "554"))
TAPO_REMOTE_PORT: int = int(os.environ.get("TAPO_REMOTE_PORT", "554"))


def _build_generic_rtsp_url(
    host: str, port: int, user: str, password: str, stream_path: str
) -> str:
    """Build an RTSP URL while safely escaping credentials with special chars."""
    if not host:
        return ""
    clean_path = stream_path.lstrip("/")
    if user or password:
        u = quote(user, safe="")
        p = quote(password, safe="")
        auth = f"{u}:{p}@"
    else:
        auth = ""
    return f"rtsp://{auth}{host}:{port}/{clean_path}"


def _build_rtsp_url(host: str, port: int) -> str:
    """Build a Tapo RTSP URL while safely escaping credentials with special chars."""
    stream_path = "stream1" if TAPO_STREAM.lower() == "main" else "stream2"
    return _build_generic_rtsp_url(host, port, TAPO_USER, TAPO_PASSWORD, stream_path)


def get_tapo_endpoints() -> list[tuple[str, str]]:
    """Return ordered (label, URL) endpoints according to connection mode."""
    local_url = TAPO_LOCAL_RTSP_URL or _build_rtsp_url(TAPO_IP, TAPO_LOCAL_PORT)
    remote_url = TAPO_REMOTE_RTSP_URL or _build_rtsp_url(
        TAPO_REMOTE_HOST, TAPO_REMOTE_PORT
    )
    mode = (
        TAPO_CONNECTION_MODE
        if TAPO_CONNECTION_MODE in {"local", "remote", "auto"}
        else "auto"
    )
    candidates = []
    if mode in {"local", "auto"} and local_url:
        candidates.append(("local", local_url))
    if mode in {"remote", "auto"} and remote_url:
        candidates.append(("remote", remote_url))

    unique = []
    seen = set()
    for label, url in candidates:
        if url not in seen:
            unique.append((label, url))
            seen.add(url)
    return unique


# ── V380 IP Camera (second camera via RTSP) ───────────────────────────────────
# Common V380 RTSP paths:
#   main (HD): live/ch00_1
#   sub  (SD): live/ch00_0
# Set V380_RTSP_URL directly if your V380 model uses a different path/port.
V380_ENABLED: bool | None = (
    _env_bool("V380_ENABLED") if "V380_ENABLED" in os.environ else None
)
V380_IP: str = os.environ.get("V380_IP", "").strip()
V380_USER: str = os.environ.get("V380_USER", "admin")
V380_PASSWORD: str = os.environ.get("V380_PASSWORD", "")
V380_PORT: int = int(os.environ.get("V380_PORT", "554"))
V380_STREAM: str = os.environ.get("V380_STREAM", "main").strip().lower()
V380_RTSP_PATH: str = os.environ.get("V380_RTSP_PATH", "").strip()
V380_RTSP_URL: str = os.environ.get("V380_RTSP_URL", "").strip()
# Dual-lens V380 view selection: "full" (both lenses), "bottom" (bottom lens only), "top" (top lens only)
V380_VIEW: str = os.environ.get("V380_VIEW", "full").strip().lower()
V380_DEVICE_ID: str = os.environ.get("V380_DEVICE_ID", "").strip()
V380_BRIDGE_MAX_WIDTH: int = int(os.environ.get("V380_BRIDGE_MAX_WIDTH", "1280"))


def get_v380_endpoints() -> list[tuple[str, str]]:
    """Return ordered (label, URL) endpoints for the V380 IP camera."""
    if V380_ENABLED is False:
        return []
    if V380_RTSP_URL:
        return [("rtsp", V380_RTSP_URL)]
    if not V380_IP:
        return []
    path = V380_RTSP_PATH or (
        "live/ch00_1" if V380_STREAM == "main" else "live/ch00_0"
    )
    url = _build_generic_rtsp_url(
        V380_IP, V380_PORT, V380_USER, V380_PASSWORD, path
    )
    return [("local", url)] if url else []


def get_camera_configs() -> list[dict]:
    """Return active camera definitions for camera.py."""
    cameras = [
        {
            "id": "tapo",
            "name": "Tapo C530WS",
            "window_title": "Sensor Feed - Tapo C530WS",
            "endpoints": get_tapo_endpoints(),
            "fallback_index": TAPO_FALLBACK_CAMERA_INDEX,
            "hud_nodes": list(TAPO_HUD_NODES),
        }
    ]
    v380_endpoints = get_v380_endpoints()
    if v380_endpoints or (
        V380_ENABLED is not False and V380_FALLBACK_CAMERA_INDEX is not None
    ):
        # If the local V380Decoder bridge is configured, FFmpeg crops in-bridge
        # (so camera.py must not double-crop). Otherwise crop in camera.py.
        bridge_handles_crop = bool(V380_DEVICE_ID) and any(
            "127.0.0.1" in url or "localhost" in url for _, url in v380_endpoints
        )
        sw_crop = "full" if bridge_handles_crop else (
            V380_VIEW if V380_VIEW in ("bottom", "top") else "full"
        )
        cameras.append(
            {
                "id": "v380",
                "name": "V380",
                "window_title": "Sensor Feed - V380",
                "endpoints": v380_endpoints,
                "fallback_index": V380_FALLBACK_CAMERA_INDEX,
                "hud_nodes": list(V380_HUD_NODES),
                "crop": sw_crop,
            }
        )
    return cameras


# Backwards-compatible name used by older integrations.
TAPO_RTSP_URL: str = TAPO_LOCAL_RTSP_URL or _build_rtsp_url(
    TAPO_IP, TAPO_LOCAL_PORT
)

# [CONFIG] Seconds to wait when checking if an RTSP camera is reachable.
RTSP_PROBE_TIMEOUT_S: float = float(os.environ.get("RTSP_PROBE_TIMEOUT_S", "2.0"))

# [CONFIG] Seconds to wait between each RTSP connection attempt.
TAPO_RECONNECT_DELAY_S: float = 5.0

# [CONFIG] How many rounds to try Tapo endpoints before using a USB camera.
TAPO_MAX_CONNECT_TRIES: int = 5

# [CONFIG] Local camera index to fall back to when Tapo is unreachable.
#   0 = first USB/built-in camera, 1 = second, etc. Leave blank or -1 to disable.
_raw_fallback_index = os.environ.get("TAPO_FALLBACK_CAMERA_INDEX", "0").strip()
TAPO_FALLBACK_CAMERA_INDEX: int | None = (
    int(_raw_fallback_index)
    if _raw_fallback_index and int(_raw_fallback_index) >= 0
    else None
)

# [CONFIG] Optional local USB camera fallback index for Camera 2 (V380).
# Leave blank or -1 to disable local fallback for Camera 2.
_raw_v380_fallback_index = os.environ.get("V380_FALLBACK_CAMERA_INDEX", "").strip()
V380_FALLBACK_CAMERA_INDEX: int | None = (
    int(_raw_v380_fallback_index)
    if _raw_v380_fallback_index and int(_raw_v380_fallback_index) >= 0
    else None
)

# [CONFIG] Show a live preview window while recording.
# Set SHOW_PREVIEW=false for a mini PC running without a desktop session.
SHOW_PREVIEW: bool = _env_bool("SHOW_PREVIEW", IS_WINDOWS)

# [CONFIG] Folder where video segments are saved.
VIDEO_SAVE_PATH: str = str(SENSOR_DIR / "recordings")

# [CONFIG] Length of each video segment in seconds. 3600 = 1 hour.
VIDEO_SEGMENT_DURATION: int = int(os.environ.get("VIDEO_SEGMENT_DURATION", "3600"))

# [CONFIG] Alignment in the sensor strip appended below the camera image.
#   Options: "bottom-left", "bottom-right"
OVERLAY_POSITION: str = "bottom-left"

# [CONFIG] Camera capture resolution — must match your camera's native resolution.
VIDEO_WIDTH:  int = 1280
VIDEO_HEIGHT: int = 720

# [CONFIG] Frames per second.
VIDEO_FPS: float = float(os.environ.get("VIDEO_FPS", "20.0"))

# [CONFIG] OpenCV FourCC codec.
#   "mp4v" → .mp4  (works on Windows and Linux)
#   "XVID" → .avi  (alternative if mp4v has issues)
VIDEO_FOURCC: str = "mp4v"
VIDEO_EXT:    str = ".mp4"

# ── Sensor Conversion ─────────────────────────────────────────────────────────
# [CONFIG] MQ-135 Ammonia (NH3) conversion using the datasheet Rs/R0 curve:
#   Rs  = MQ135_RL_KOHM * ((1023 / raw) - 1)
#   ppm = MQ135_NH3_A * (Rs / MQ135_R0_KOHM) ** MQ135_NH3_B
# Calibrate MQ135_R0_KOHM in clean air: R0 = Rs_clean_air / 3.6
MQ135_RL_KOHM: float = float(os.environ.get("MQ135_RL_KOHM", "10.0"))
MQ135_R0_KOHM: float = float(os.environ.get("MQ135_R0_KOHM", "15.8"))
MQ135_NH3_A:   float = float(os.environ.get("MQ135_NH3_A", "102.2"))
MQ135_NH3_B:   float = float(os.environ.get("MQ135_NH3_B", "-2.473"))
MQ137_MAX_PPM: float = float(
    os.environ.get("MQ135_MAX_PPM", os.environ.get("MQ137_MAX_PPM", "300.0"))
)

# [CONFIG] KY-038 / LM386 ADC 0–1023 mapped to this dB range.
SOUND_DB_MIN: float = float(os.environ.get("SOUND_DB_MIN", "40.0"))
SOUND_DB_MAX: float = float(os.environ.get("SOUND_DB_MAX", "90.0"))

# ── Alert Thresholds (§3.3.7.x — poultry welfare guidelines) ─────────────────
# Source: Hendrix Genetics (2026), Poultry Hub (2026), Goel et al. (2021),
#         Wang et al. (2025)
# These are the boot-time defaults.  setup_ui.py lets the user override them
# at startup; apply_settings() writes the chosen values back here so all
# modules that import config see the updated values.

# Temperature (°C)
TEMP_RANGE_MIN: float = 18.0   # recommended minimum for laying hens
TEMP_RANGE_MAX: float = 29.0   # recommended maximum
TEMP_WARN_HIGH: float = 30.0   # ≥ 30 °C → heat stress

# Humidity (%)
HUMIDITY_RANGE_MIN: float = 50.0
HUMIDITY_RANGE_MAX: float = 70.0
HUMIDITY_WARN_LOW:  float = 40.0   # < 40 % → dust / respiratory irritation
HUMIDITY_WARN_HIGH: float = 75.0   # > 75 % → wet litter / heat dissipation issues
HUMIDITY_CRIT_LOW:  float = 35.0   # < 35 % → critical
HUMIDITY_CRIT_HIGH: float = 80.0   # > 80 % → critical

# Ammonia (ppm)
AMMONIA_SAFE_PPM: float = 10.0   # safe upper limit  (warn threshold)
AMMONIA_WARN_PPM: float = 25.0   # ≥ 25 ppm → harmful to respiratory health

# Sound (dB)
SOUND_WARN_DB: float = 75.0      # > 75 dB → potential flock distress

# Optional per-node threshold overrides: {node_id: {threshold_key: value}}
NODE_THRESHOLDS: dict[str, dict[str, float]] = {}

# ── Status codes ──────────────────────────────────────────────────────────────
STATUS_NORMAL   = 0
STATUS_WARNING  = 1
STATUS_CRITICAL = 2

STATUS_LABEL = {
    STATUS_NORMAL  : "OK",
    STATUS_WARNING : "WARN",
    STATUS_CRITICAL: "CRIT",
}

# ── ADC conversion helpers ────────────────────────────────────────────────────
_SOUND_RANGE = SOUND_DB_MAX - SOUND_DB_MIN


def adc_to_ppm(raw) -> float | None:
    """Convert MQ-135 raw ADC (0–1023) to Ammonia (NH3) PPM via Rs/R0 curve."""
    if raw is None:
        return None
    raw_val = float(raw)
    if raw_val <= 0.0:
        return 0.0
    if raw_val >= 1023.0:
        return round(MQ137_MAX_PPM, 2)
    rs_kohm = MQ135_RL_KOHM * ((1023.0 / raw_val) - 1.0)
    if rs_kohm <= 0.0 or MQ135_R0_KOHM <= 0.0:
        return round(MQ137_MAX_PPM, 2)
    ratio = rs_kohm / MQ135_R0_KOHM
    ppm = MQ135_NH3_A * (ratio ** MQ135_NH3_B)
    ppm = max(0.0, min(MQ137_MAX_PPM, ppm))
    return round(ppm, 2)


def adc_to_db(raw) -> float | None:
    """Convert LM386 raw ADC (0–1023) to dB."""
    if raw is None:
        return None
    return round(SOUND_DB_MIN + (raw / 1023.0) * _SOUND_RANGE, 1)


# ── Alert evaluation helpers ──────────────────────────────────────────────────

def _node_th(node_id: str | None, key: str, default: float) -> float:
    if node_id and node_id in NODE_THRESHOLDS:
        val = NODE_THRESHOLDS[node_id].get(key)
        if val is not None:
            return float(val)
    return default


def eval_temp(t, node_id: str | None = None) -> int:
    """
    NORMAL  : < temp_warn_high
    WARNING : ≥ temp_warn_high  (heat stress — §3.3.7.1)
    """
    if t is None:
        return STATUS_NORMAL
    warn_high = _node_th(node_id, "temp_warn_high", TEMP_WARN_HIGH)
    if t >= warn_high:
        return STATUS_WARNING
    return STATUS_NORMAL


def eval_humidity(h, node_id: str | None = None) -> int:
    """
    NORMAL   : hum_warn_low – hum_warn_high
    WARNING  : between warn and crit bounds
    CRITICAL : < hum_crit_low  or  > hum_crit_high
    """
    if h is None:
        return STATUS_NORMAL
    crit_low = _node_th(node_id, "hum_crit_low", HUMIDITY_CRIT_LOW)
    crit_high = _node_th(node_id, "hum_crit_high", HUMIDITY_CRIT_HIGH)
    warn_low = _node_th(node_id, "hum_warn_low", HUMIDITY_WARN_LOW)
    warn_high = _node_th(node_id, "hum_warn_high", HUMIDITY_WARN_HIGH)
    if h < crit_low or h > crit_high:
        return STATUS_CRITICAL
    if h < warn_low or h > warn_high:
        return STATUS_WARNING
    return STATUS_NORMAL


def eval_ammonia(ppm, node_id: str | None = None) -> int:
    """
    NORMAL   : < ammonia_warn_ppm
    WARNING  : ammonia_warn_ppm – ammonia_crit_ppm
    CRITICAL : ≥ ammonia_crit_ppm
    """
    if ppm is None:
        return STATUS_NORMAL
    crit_ppm = _node_th(node_id, "ammonia_crit_ppm", AMMONIA_WARN_PPM)
    warn_ppm = _node_th(node_id, "ammonia_warn_ppm", AMMONIA_SAFE_PPM)
    if ppm >= crit_ppm:
        return STATUS_CRITICAL
    if ppm >= warn_ppm:
        return STATUS_WARNING
    return STATUS_NORMAL


def eval_sound(db_val, node_id: str | None = None) -> int:
    """
    NORMAL  : ≤ sound_warn_db
    WARNING : > sound_warn_db
    """
    if db_val is None:
        return STATUS_NORMAL
    warn_db = _node_th(node_id, "sound_warn_db", SOUND_WARN_DB)
    if db_val > warn_db:
        return STATUS_WARNING
    return STATUS_NORMAL


# ── Runtime settings override ─────────────────────────────────────────────────

def apply_settings(s: dict) -> None:
    """
    Called by main.py after the setup UI returns or settings are saved via HTTP.
    Overwrites the module-level threshold variables so every module
    that imports config sees the user-chosen values.
    """
    global TEMP_WARN_HIGH
    global HUMIDITY_WARN_LOW, HUMIDITY_WARN_HIGH
    global HUMIDITY_CRIT_LOW, HUMIDITY_CRIT_HIGH
    global AMMONIA_SAFE_PPM, AMMONIA_WARN_PPM
    global SOUND_WARN_DB
    global SYNC_INTERVAL_S, VIDEO_SEGMENT_DURATION
    global NODE_THRESHOLDS

    TEMP_WARN_HIGH       = float(s.get("temp_warn_high",   TEMP_WARN_HIGH))
    HUMIDITY_WARN_LOW    = float(s.get("hum_warn_low",     HUMIDITY_WARN_LOW))
    HUMIDITY_WARN_HIGH   = float(s.get("hum_warn_high",    HUMIDITY_WARN_HIGH))
    HUMIDITY_CRIT_LOW    = float(s.get("hum_crit_low",     HUMIDITY_CRIT_LOW))
    HUMIDITY_CRIT_HIGH   = float(s.get("hum_crit_high",    HUMIDITY_CRIT_HIGH))
    AMMONIA_SAFE_PPM     = float(s.get("ammonia_warn_ppm", AMMONIA_SAFE_PPM))
    AMMONIA_WARN_PPM     = float(s.get("ammonia_crit_ppm", AMMONIA_WARN_PPM))
    SOUND_WARN_DB        = float(s.get("sound_warn_db",    SOUND_WARN_DB))
    SYNC_INTERVAL_S      = float(s.get("sync_interval_s",  SYNC_INTERVAL_S))
    VIDEO_SEGMENT_DURATION = int(s.get("segment_seconds",  VIDEO_SEGMENT_DURATION))

    raw_nodes = s.get("node_thresholds")
    if isinstance(raw_nodes, dict):
        NODE_THRESHOLDS = {
            str(nid): {k: float(v) for k, v in th.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
            for nid, th in raw_nodes.items()
            if isinstance(th, dict)
        }
    else:
        NODE_THRESHOLDS = {}

    print(
        f"[config] Thresholds applied — "
        f"Temp warn≥{TEMP_WARN_HIGH}°C | "
        f"Hum warn {HUMIDITY_WARN_LOW}–{HUMIDITY_WARN_HIGH}% "
        f"crit <{HUMIDITY_CRIT_LOW} >{HUMIDITY_CRIT_HIGH}% | "
        f"NH3 warn≥{AMMONIA_SAFE_PPM} crit≥{AMMONIA_WARN_PPM} ppm | "
        f"Sound warn>{SOUND_WARN_DB} dB"
        + (f" | {len(NODE_THRESHOLDS)} custom node(s)" if NODE_THRESHOLDS else "")
    )
