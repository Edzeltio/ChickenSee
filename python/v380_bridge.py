"""
v380_bridge.py — Optional auto-launcher for the local V380Decoder bridge.

When V380_DEVICE_ID is set in .env and tools/v380decoder-bin/V380Decoder.exe
exists, main.py starts the bridge automatically before camera.py connects to
V380_RTSP_URL (rtsp://127.0.0.1:8554/live) and stops it cleanly on exit.
"""

from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import time

import config


def _is_port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _bridge_exe_path() -> Path:
    custom = os.environ.get("V380_BRIDGE_EXE", "").strip()
    if custom:
        return Path(custom)
    return config.SENSOR_DIR / "tools" / "v380decoder-bin" / "V380Decoder.exe"


def start_if_configured() -> subprocess.Popen | None:
    """Start V380Decoder.exe in the background if configured and installed."""
    if config.V380_ENABLED is False:
        return None

    device_id = os.environ.get("V380_DEVICE_ID", "").strip()
    cam_ip = config.V380_IP.strip()
    if not device_id or not cam_ip:
        return None

    exe = _bridge_exe_path()
    if not exe.exists():
        print(
            f"[v380-bridge] V380_DEVICE_ID is set, but {exe} was not found — skipping auto-start."
        )
        return None

    rtsp_port = int(os.environ.get("V380_BRIDGE_RTSP_PORT", "8554"))
    http_port = int(os.environ.get("V380_BRIDGE_HTTP_PORT", "8088"))
    quality = os.environ.get("V380_BRIDGE_QUALITY", "hd").strip().lower()
    if quality not in ("sd", "hd"):
        quality = "hd"
    crop_mode = config.V380_VIEW if config.V380_VIEW in ("bottom", "top", "full") else "full"
    max_width = max(0, int(config.V380_BRIDGE_MAX_WIDTH))

    if _is_port_open("127.0.0.1", rtsp_port):
        print(
            f"[v380-bridge] Local RTSP port {rtsp_port} is already active — reusing existing bridge."
        )
        return None

    cmd = [
        str(exe),
        "--id", device_id,
        "--username", config.V380_USER or "admin",
        "--password", config.V380_PASSWORD or "",
        "--ip", cam_ip,
        "--port", "8800",
        "--source", "lan",
        "--output", "rtsp",
        "--quality", quality,
        "--crop", crop_mode,
        "--max-width", str(max_width),
        "--rtsp-port", str(rtsp_port),
        "--http-port", str(http_port),
        "--enable-api",
    ]
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )
    except OSError as exc:
        print(f"[v380-bridge] Failed to start {exe}: {exc}")
        return None

    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            print(f"[v380-bridge] V380Decoder exited early (code {proc.returncode}).")
            return None
        if _is_port_open("127.0.0.1", rtsp_port, timeout=0.3):
            break
        time.sleep(0.25)

    # Give FFmpeg transcoder ~1.5s to receive initial VPS/SPS/PPS before OpenCV connects.
    time.sleep(1.5)
    print(
        f"[v380-bridge] Running V380Decoder (ID={device_id}, IP={cam_ip}, "
        f"RTSP=rtsp://127.0.0.1:{rtsp_port}/live, WebUI=http://127.0.0.1:{http_port})"
    )
    return proc


def stop(proc: subprocess.Popen | None) -> None:
    """Terminate the V380Decoder child process cleanly."""
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
            print("[v380-bridge] Stopped V380Decoder.")
    except Exception as exc:
        print(f"[v380-bridge] Cleanup error: {exc}")
