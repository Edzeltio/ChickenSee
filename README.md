# ChickenSee — Poultry Environment & Video Monitoring System

ChickenSee monitors **two poultry pens** in real time using **6 wireless ESP32 sensor nodes** and **2 IP cameras** (TP-Link Tapo C530WS + V380). It records synchronized MP4 video + per-frame SQLite telemetry for each pen, hosts a local web dashboard with live sensor cards and Wi-Fi provisioning, and syncs all readings to Supabase.

---

## How the System Works

```text
  Pen 1 (3× ESP32 DevKit)              Pen 2 (3× ESP32 DevKit)
  DHT11 • MQ-135 • KY-038              DHT11 • MQ-135 • KY-038
            │                                    │
            └────────── 2.4 GHz Wi-Fi ───────────┘
                       HTTP POST JSON
                             ▼
            ┌────────────────────────────────────┐
            │    OptiPlex / Windows or Linux PC   │
            │           (python/main.py)          │
            │                                     │
            │  • collector.py  → SQLite + Web UI  │
            │    (http://localhost:<PORT>/)       │
            │  • sync.py       → Supabase Cloud   │
            │  • v380_bridge   → Local RTSP 8554  │
            │  • camera.py     → 2 Live Windows   │
            └──────────┬──────────────┬───────────┘
                       ▼              ▼
           Sensor Feed - Tapo      Sensor Feed - V380
           (Pen 1 HUD only)        (Pen 2 HUD only, HD bottom lens)
           recordings/tapo/        recordings/v380/
```

### Core Components
1. **Wireless Sensor Nodes (`esp32/`)**: 6 ESP32 DevKit boards (`Pen1_UP_1`, `Pen1_Middle_2`, `Pen1_Down_3`, `Pen2_UP_4`, `Pen2_Middle_5`, `Pen2_Down_6`) read temperature, humidity, ammonia (NH3), and sound every **2 seconds** and send JSON over local Wi-Fi to the PC.
2. **Collector & Local Dashboard (`python/collector.py`, `python/dashboard.html`)**: Receives ESP32 readings, evaluates poultry welfare alerts, saves to local SQLite (`data/sensor_data.db`), and serves a live web dashboard at `http://localhost:<PORT>/` with:
   - Real-time Server-Sent Events (SSE) sensor cards for Pen 1 and Pen 2
   - Global & per-node alert thresholds, recording schedule, and overlay HUD settings
   - **Wi-Fi Setup** modal to scan available Wi-Fi networks and configure ESP32 boards over USB Serial or over-the-air (OTA) — no Arduino IDE re-upload required
3. **Dual Camera Recording & Separate Live Windows (`python/camera.py`, `python/recording.py`)**:
   - Opens **two separate resizable windows** positioned side-by-side: **`Sensor Feed - Tapo C530WS`** (Pen 1 HUD) and **`Sensor Feed - V380`** (Pen 2 HUD).
   - Saves paired `video.mp4` + frame-aligned `sensors.sqlite` clips into separate folders (`recordings/tapo/` and `recordings/v380/`).
   - Offline cameras display a live `OFFLINE — Retrying...` status panel (with live sensor HUD) and automatically switch to live video + recording as soon as they reconnect.
4. **V380 Local Bridge (`python/v380_bridge.py`)**: For newer encrypted / dual-lens V380 Pro cameras that only expose proprietary port `8800`, `start.bat` automatically starts `V380Decoder.exe` in the background, decrypts the native HD stream, crops to the **bottom lens only** (`1280×720`), and feeds it to `camera.py` over local RTSP (`rtsp://127.0.0.1:8554/live`).
5. **Cloud Sync (`python/sync.py`)**: Uploads unsynced rows from `data/sensor_data.db` to Supabase every 30 seconds (configurable). If the internet drops, rows stay queued in SQLite and automatically catch up when connectivity returns.

---

## Project Files

```text
ChickenSee/
├── esp32/
│   ├── Pen1_Up/Pen1_Up.ino           # Pen1_UP_1     (MQ135 -> GPIO 34)
│   ├── Pen1_Middle/Pen1_Middle.ino   # Pen1_Middle_2 (MQ135 -> GPIO 33)
│   ├── Pen1_Down/Pen1_Down.ino       # Pen1_Down_3   (MQ135 -> GPIO 34)
│   ├── Pen2_Up/Pen2_Up.ino           # Pen2_UP_4     (MQ135 -> GPIO 34)
│   ├── Pen2_Middle/Pen2_Middle.ino   # Pen2_Middle_5 (MQ135 -> GPIO 34)
│   └── Pen2_Down/Pen2_Down.ino       # Pen2_Down_6   (MQ135 -> GPIO 32)
├── python/
│   ├── main.py                       # Entry point (starts bridge, collector, sync, cameras)
│   ├── config.py                     # All settings, conversions, and alert thresholds
│   ├── collector.py                  # ESP32 HTTP receiver, SSE stream, REST APIs
│   ├── wifi_manager.py               # Wi-Fi scanning, USB serial & OTA ESP32 provisioning
│   ├── dashboard.html                # Local web dashboard (telemetry, Settings, Wi-Fi Setup)
│   ├── camera.py                     # Multi-camera OpenCV preview, HUD overlay & recording
│   ├── v380_bridge.py                # Auto-launcher/cleanup for V380Decoder.exe
│   ├── recording.py                  # Per-camera paired MP4 + SQLite writer
│   ├── database.py                   # Central SQLite store-and-forward database
│   ├── sync.py                       # Periodic Supabase uploader
│   ├── setup_ui.py                   # Settings validation & persistence (settings.json)
│   └── sync_esp32_env.py             # Generates esp32_secrets.h from .env
├── tests/                            # Automated unit tests
├── V380-camera-setup/ceshi.ini       # Legacy SD-card RTSP toggle (older V380 models only)
├── .env.example                      # Configuration template (copy to .env)
├── requirements.txt                  # Python dependencies
├── start.bat                         # Windows 1-click launcher
├── start.sh                          # Linux launcher
├── start_v380_bridge.bat             # Optional standalone V380 bridge launcher
└── sync_esp32.bat                    # Optional: sync .env Wi-Fi/IP to esp32_secrets.h
```

---

## Step-by-Step Setup Guide

### Step 1 — Prerequisites
- **Python 3.10+** — Download from [python.org](https://www.python.org) and check **"Add Python to PATH"** during install.
- **Arduino IDE** (for one-time ESP32 flashing) with:
  - **Board Manager**: `esp32` by Espressif Systems → select **ESP32 Dev Module**
  - **Library Manager**: `DHT sensor library` by Adafruit and `Adafruit Unified Sensor`
  - *(No extra Wi-Fi/portal libraries needed — the sketches use built-in `Preferences`, `WebServer`, and `DNSServer`.)*
- **Optional (only for encrypted V380 Pro port-8800 cameras)**: [FFmpeg](https://www.gyan.dev/ffmpeg/builds/) on PATH and [.NET 10 SDK](https://dotnet.microsoft.com/) to compile `V380Decoder.exe`.

---

### Step 2 — Create and Configure `.env`
Copy the template file and edit it with your settings:

```cmd
copy .env.example .env
notepad .env
```

Key values to set in `.env`:
1. **Wi-Fi & Local Server**:
   - `WIFI_SSID` / `WIFI_PASSWORD`: your **2.4 GHz WPA2** Wi-Fi network
   - `OPTIPLEX_IP`: your PC's static LAN IP (e.g., `192.168.1.250`)
   - `ESP32_HTTP_HOST=0.0.0.0` *(keeps both `localhost` and LAN ESP32 connections working)*
   - `ESP32_HTTP_PORT=8081` *(use `8080`, or `8081` if another Windows service already uses `8080`)*
2. **Per-Camera Sensor Split** (pre-configured by default):
   ```env
   TAPO_HUD_NODES=Pen1_UP_1,Pen1_Middle_2,Pen1_Down_3
   V380_HUD_NODES=Pen2_UP_4,Pen2_Middle_5,Pen2_Down_6
   ```
3. **Cameras** (Tapo + V380 — see Step 4 below)
4. **Supabase** (`SUPABASE_URL`, `SUPABASE_KEY` — see Step 5 below)

> **Never commit `.env` or `esp32_secrets.h`** — both are listed in `.gitignore`.

---

### Step 3 — Wire & Flash the 6 ESP32 Nodes (One-Time Upload)

#### ESP32 DevKit Wiring (ADC1 Pins Only — Wi-Fi Safe)
| Sensor | Power | Signal Pin | Notes |
|---|---|---|---|
| **DHT11** (Temp/Humidity) | `3V3` & `GND` | `GPIO 4` | Bare 4-pin sensor needs a 10 kΩ pull-up resistor to `3V3` |
| **MQ-135** (Ammonia NH3) | `5V` & `GND` | `AOUT` → `GPIO 34` *(see note)* | **Must use a 10 kΩ / 20 kΩ voltage divider** so pin voltage stays ≤ 3.3 V |
| **KY-038** (Sound) | `3V3` & `GND` | `AO` → `GPIO 35` | Use analog `AO` (not `DO`); tune blue potentiometer to mid-scale |

*Per-board `MQ135_PIN` defaults in the sketches: `GPIO 34` (`Pen1_Up`, `Pen1_Down`, `Pen2_Up`, `Pen2_Middle`), `GPIO 33` (`Pen1_Middle`), `GPIO 32` (`Pen2_Down`).*

#### One-Time Upload in Arduino IDE
1. *(Optional)* Run `sync_esp32.bat` once to generate `esp32_secrets.h` defaults from `.env`.
2. Open each board's `.ino` sketch under `esp32/`, select **ESP32 Dev Module** and its COM port, and click **Upload**.
3. **Allow ESP32 traffic through Windows Firewall** (run once in PowerShell as Administrator, matching your `ESP32_HTTP_PORT`):
   ```powershell
   New-NetFirewallRule -DisplayName "ChickenSee ESP32 HTTP" -Direction Inbound -Protocol TCP -LocalPort 8081 -Action Allow
   ```

#### Changing Wi-Fi Later (No Re-Upload Needed!)
Each ESP32 saves its Wi-Fi SSID, password, and server URL in **NVS flash (`Preferences`)**. You can update Wi-Fi anytime in 3 ways:
1. **From `http://localhost:<PORT>/` → Wi-Fi Setup (USB Serial)**: Plug an ESP32 into USB (close Arduino IDE Serial Monitor first), open **Wi-Fi Setup**, scan nearby networks (via ESP32 or PC Wi-Fi), click a 2.4 GHz network, enter the password, and click **Send to USB ESP32**.
2. **Online OTA Push**: Click **Push to Online Nodes** in **Wi-Fi Setup** to switch already-connected ESP32 boards wirelessly on their next reading.
3. **Built-in Captive Portal (Already Mounted Boards)**: If an ESP32 stays disconnected from Wi-Fi for **30 seconds**, it automatically creates a temporary hotspot named **`ChickenSee-<NODE_ID>`** (e.g., `ChickenSee-Pen2_Down_6`). Connect with your phone, open **`http://192.168.4.1`**, pick a 2.4 GHz network, and click **Save & Connect**.

---

### Step 4 — Camera Setup

#### Camera 1: TP-Link Tapo C530WS (Pen 1)
1. Pair the Tapo camera to your Wi-Fi in the **Tapo app**.
2. Open **Settings (⚙) → Advanced Settings → Camera Account / RTSP**, enable RTSP, and create a camera username & password.
3. Note the camera's local IP under **Device Info** and add it to `.env`:
   ```env
   TAPO_IP=192.168.1.100
   TAPO_USER=admin
   TAPO_PASSWORD=your-tapo-rtsp-password
   TAPO_STREAM=main
   TAPO_FALLBACK_CAMERA_INDEX=0   # optional: local USB/webcam fallback (set -1 to disable)
   ```

#### Camera 2: V380 IP Camera (Pen 2)
First pair the V380 camera to your **2.4 GHz Wi-Fi** in the **V380 / V380 Pro app**, set a **device password**, and note its local IP.

- **Option A — Newer Encrypted / Dual-Lens V380 Pro (Port `8800` Only — Recommended)**
  Newer V380 Pro models keep RTSP port `554` closed and only stream over proprietary port `8800`. ChickenSee integrates with `camera-v380decoder` to decrypt and crop the stream automatically:
  1. Build `V380Decoder.exe` into `tools/v380decoder-bin/V380Decoder.exe` (requires .NET 10 SDK + FFmpeg on PATH).
  2. Discover your camera's Device ID and IP on the LAN:
     ```powershell
     tools\v380decoder-bin\V380Decoder.exe --discover
     ```
  3. Set these values in `.env`:
     ```env
     V380_IP=192.168.1.101
     V380_USER=your-v380-device-user
     V380_PASSWORD=your-v380-device-password
     V380_RTSP_URL=rtsp://127.0.0.1:8554/live
     V380_DEVICE_ID=123456789
     V380_BRIDGE_QUALITY=hd        # native 2K HD source (or "sd" for lower CPU)
     V380_VIEW=bottom              # "bottom" (bottom lens only), "top", or "full"
     V380_BRIDGE_MAX_WIDTH=1280    # sharp 1280x720 HD output
     V380_BRIDGE_RTSP_PORT=8554
     V380_BRIDGE_HTTP_PORT=8088    # optional V380 PTZ/control Web UI
     V380_ENABLED=true
     ```
  4. When you run `start.bat`, `python/v380_bridge.py` automatically launches `V380Decoder.exe` in the background and shuts it down cleanly when you exit. *(You can also run `start_v380_bridge.bat` standalone to debug or open the PTZ web UI at `http://127.0.0.1:8088`.)*

- **Option B — Older V380 Models with Native RTSP (Port `554`)**
  If your older V380 model supports `V380-camera-setup/ceshi.ini` on a FAT32 microSD card and opens port `554`, leave `V380_DEVICE_ID` and `V380_RTSP_URL` blank and only set `V380_IP`, `V380_USER`, `V380_PASSWORD`, `V380_STREAM=main`, and `V380_VIEW=bottom` (or `full`).

- **Option C — USB Webcam as Camera 2**
  Leave `V380_IP` / `V380_RTSP_URL` blank and set `V380_FALLBACK_CAMERA_INDEX=1`.

---

### Step 5 — Supabase Cloud Sync Table (Run Once)
In your Supabase project → **SQL Editor**, create the `sensor_logs` table:

```sql
CREATE TABLE IF NOT EXISTS sensor_logs (
  id              BIGINT       PRIMARY KEY,
  node_id         TEXT         NOT NULL DEFAULT 'default',
  recorded_at     TIMESTAMPTZ  NOT NULL,

  -- DHT11
  temperature     REAL,            -- °C  (null if sensor disconnected)
  humidity        REAL,            -- %

  -- MQ-135
  ammonia_ppm     REAL,            -- ppm (Rs/R0 converted)
  ammonia_raw     INTEGER,         -- raw ADC 0–1023

  -- KY-038
  sound_db        REAL,            -- dB
  sound_raw       INTEGER,         -- raw ADC 0–1023 (legacy)

  -- Alert flags: 0=OK, 1=WARN, 2=CRIT
  temp_status     SMALLINT NOT NULL DEFAULT 0,
  hum_status      SMALLINT NOT NULL DEFAULT 0,
  ammonia_status  SMALLINT NOT NULL DEFAULT 0,
  sound_status    SMALLINT NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sensor_logs_recorded_at ON sensor_logs (recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_sensor_logs_node_id     ON sensor_logs (node_id, recorded_at DESC);
CREATE INDEX IF NOT EXISTS idx_sensor_logs_ammonia     ON sensor_logs (ammonia_status) WHERE ammonia_status > 0;
CREATE INDEX IF NOT EXISTS idx_sensor_logs_sound       ON sensor_logs (sound_status)   WHERE sound_status   > 0;
```

Then copy your project's URL and API key into `SUPABASE_URL` and `SUPABASE_KEY` in `.env`.

---

### Step 6 — Run ChickenSee

**Windows**: Double-click **`start.bat`**
- On first run, `start.bat` creates `venv/` and installs all dependencies from `requirements.txt`.
- Automatically starts:
  1. The V380 RTSP bridge (if `V380_DEVICE_ID` is configured)
  2. The ESP32 HTTP collector & web dashboard at **`http://localhost:<ESP32_HTTP_PORT>/`**
  3. The Supabase cloud sync worker
  4. Two separate live preview windows: **`Sensor Feed - Tapo C530WS`** (Pen 1) and **`Sensor Feed - V380`** (Pen 2)

**Linux mini PC**:
```bash
chmod +x start.sh
./start.sh
```

#### Preview Window Keyboard Controls
With either camera window focused:
- **`M`** — Save the current video + SQLite segment immediately on all cameras and start a fresh segment
- **`S`** — Open Settings (recording and syncing continue in the background)
- **`Q`** or **`Esc`** (or closing a window / `Ctrl+C`) — Finalize all recordings cleanly and exit

---

## Paired Video & Sensor Recordings

Each camera writes independent recordings into its own subfolder under `recordings/`:

```text
recordings/
├── tapo/
│   └── rec_2026-12-17_20-57-12_123456/
│       ├── video.mp4
│       └── sensors.sqlite
└── v380/
    └── rec_2026-12-17_20-57-12_654321/
        ├── video.mp4
        └── sensors.sqlite
```

- **Separate HUD Strip**: Sensor readings are rendered in a black strip **below** the camera image so the video pixels are never covered.
- **`sensors.sqlite`** inside each clip folder stores:
  - `sensor_logs`: per-frame latest summary aligned to `frame_index` and `video_time` (`MM:SS`)
  - `node_readings`: per-frame readings for each node shown on that camera (Pen 1 for Tapo, Pen 2 for V380)
  - `recording`: clip metadata (FPS, dimensions, timestamps, frame count, and save reason: `manual`, `automatic`, `schedule_end`, `feed_lost`, or `shutdown`)
- If a camera disconnects mid-clip, the current clip is finalized immediately and reconnection starts a new clip so there are no hidden time gaps.

---

## Alert Thresholds (§3.3.7.x Poultry Welfare Defaults)

Thresholds can be edited live (globally or per ESP32 node) via **Settings** in `http://localhost:<PORT>/`:

| Sensor | Normal (`OK`) | Warning (`WARN`) | Critical (`CRIT`) |
|---|---|---|---|
| **Temperature** | < 30 °C *(ideal 18–29 °C)* | ≥ 30 °C | — |
| **Humidity** | 40–75 % *(ideal 50–70 %)* | 35–39 % or 76–80 % | < 35 % or > 80 % |
| **Ammonia (NH3)** | < 10 ppm | 10–24.9 ppm | ≥ 25 ppm |
| **Sound** | ≤ 75 dB | > 75 dB | — |

---

## Configuration Reference (`.env`)

| Variable | Default | Description |
|---|---|---|
| `ESP32_HTTP_HOST` | `0.0.0.0` | Bind address (`0.0.0.0` allows both `localhost` and LAN ESP32s) |
| `ESP32_HTTP_PORT` | `8080` | Web dashboard & ESP32 HTTP port (use `8081` if `8080` is occupied) |
| `ESP32_NODES` | `Pen1_UP_1,...,Pen2_Down_6` | Expected ESP32 node IDs |
| `TAPO_HUD_NODES` | `Pen1_UP_1,Pen1_Middle_2,Pen1_Down_3` | Nodes shown & logged on Tapo camera |
| `V380_HUD_NODES` | `Pen2_UP_4,Pen2_Middle_5,Pen2_Down_6` | Nodes shown & logged on V380 camera |
| `TAPO_IP` / `TAPO_USER` / `TAPO_PASSWORD` | — | Tapo C530WS RTSP address and credentials |
| `TAPO_FALLBACK_CAMERA_INDEX` | `0` | Local USB/webcam index if Tapo is unreachable (`-1` to disable) |
| `V380_IP` / `V380_USER` / `V380_PASSWORD` | — | V380 IP camera address and device credentials |
| `V380_DEVICE_ID` | *(blank)* | V380 Device ID to auto-start `V380Decoder.exe` bridge |
| `V380_RTSP_URL` | *(blank)* | Direct/bridge RTSP URL (e.g., `rtsp://127.0.0.1:8554/live`) |
| `V380_VIEW` | `full` (`bottom` recommended) | Dual-lens crop: `bottom`, `top`, or `full` |
| `V380_BRIDGE_QUALITY` | `hd` | V380 bridge stream quality: `hd` (`2304×2592`) or `sd` (`640×720`) |
| `V380_BRIDGE_MAX_WIDTH` | `1280` | Output width from V380 bridge (`1280` = 720p HD for bottom lens) |
| `SHOW_PREVIEW` | `true` (Win) / `false` (Linux) | Open desktop OpenCV preview windows |
| `MQ135_RL_KOHM` / `MQ135_R0_KOHM` | `10.0` / `15.8` | MQ-135 Rs/R0 clean-air calibration (`R0 = Rs_clean_air / 3.6`) |
| `SIMULATE` | `false` | Set `true` to generate test data for all 6 nodes without hardware |

---

## Troubleshooting

- **`WinError 10048: Cannot bind HTTP server on 0.0.0.0:8080`**: Another Windows service (such as NI `ApplicationWebServer`) is already using port `8080`. Set `ESP32_HTTP_PORT=8081` in `.env`, restart `start.bat`, and open `http://localhost:8081/`.
- **`Access to port COMx is denied`** in Wi-Fi Setup: Close the **Arduino IDE Serial Monitor** (or any terminal using that COM port) and try again.
- **ESP32 logs `AUTH_EXPIRE` or `NO_AP_FOUND`**: ESP32 only supports **2.4 GHz WPA2** (not 5 GHz or WPA3-only). Also ensure the MQ-135 heater isn't browning out a weak USB cable/port during Wi-Fi transmit.
- **V380 says "Scan QR code to connect" every reboot**: Delete `ceshi.ini` from the microSD card (newer V380 firmware treats `ceshi.ini` as a factory test reset) and use the `V380Decoder` bridge in Step 4 instead.
- **Run Automated Tests**:
  ```cmd
  venv\Scripts\python.exe -m unittest discover -s tests -v
  ```

---

## Optional: Auto-Start on Linux Mini PC (`systemd`)

```ini
# /etc/systemd/system/chickensee.service
[Unit]
Description=ChickenSee Poultry Monitoring System
After=network-online.target

[Service]
ExecStart=/home/youruser/ChickenSee/venv/bin/python /home/youruser/ChickenSee/python/main.py
WorkingDirectory=/home/youruser/ChickenSee
Restart=always
RestartSec=5
User=youruser
EnvironmentFile=/home/youruser/ChickenSee/.env

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now chickensee
sudo journalctl -fu chickensee
```
