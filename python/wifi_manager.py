"""
wifi_manager.py — Wi-Fi scanning, USB Serial ESP32 provisioning, and online OTA
Wi-Fi push queue for the localhost dashboard.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import re
import socket
import subprocess
import threading
import time
from urllib.parse import urlparse

import serial
import serial.tools.list_ports

import config
import sync_esp32_env

# Common USB-UART bridge VIDs used on ESP32 DevKits:
#   0x10C4 Silicon Labs CP210x, 0x1A86 QinHeng CH340/CH9102,
#   0x0403 FTDI, 0x303A Espressif native USB-JTAG/CDC
_ESP32_VIDS = {0x10C4, 0x1A86, 0x0403, 0x303A}

_serial_lock = threading.Lock()
_pending_lock = threading.Lock()
_pending_wifi_update: dict | None = None


def list_serial_ports() -> list[dict]:
    """Return available serial ports with ESP32 USB-UART hints."""
    ports: list[dict] = []
    for p in sorted(serial.tools.list_ports.comports(), key=lambda x: x.device):
        desc = (p.description or "").strip()
        hwid = (p.hwid or "").strip()
        vid = getattr(p, "vid", None)
        is_esp32 = (
            vid in _ESP32_VIDS
            or any(
                tag in desc.lower()
                for tag in ("cp210", "ch340", "ch910", "usb serial", "uart", "esp32", "ftdi")
            )
        )
        ports.append({
            "device": p.device,
            "description": desc or p.device,
            "hwid": hwid,
            "is_esp32": is_esp32,
        })
    return ports


def get_local_lan_ip() -> str:
    """Detect this PC's primary LAN IPv4 address (no packets transmitted)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass

    env_path = config.SENSOR_DIR / ".env"
    if env_path.exists():
        try:
            env = sync_esp32_env.parse_env_file(env_path)
            ip = env.get("OPTIPLEX_IP", "").strip()
            if ip:
                return ip
        except Exception:
            pass

    if config.ESP32_HTTP_HOST and config.ESP32_HTTP_HOST not in ("0.0.0.0", "127.0.0.1", "localhost"):
        return config.ESP32_HTTP_HOST
    return "127.0.0.1"


def get_default_server_url() -> str:
    """Build the default ESP32 POST URL pointing at this machine."""
    return f"http://{get_local_lan_ip()}:{config.ESP32_HTTP_PORT}/api/readings"


def get_current_env_ssid(env_path: Path | None = None) -> str:
    """Read current WIFI_SSID from .env (never returns the password)."""
    target = env_path or (config.SENSOR_DIR / ".env")
    if not target.exists():
        return ""
    try:
        env = sync_esp32_env.parse_env_file(target)
        ssid = env.get("WIFI_SSID", "").strip()
        if ssid == "YOUR_2.4GHZ_WIFI_NAME":
            return ""
        return ssid
    except Exception:
        return ""


def _parse_windows_netsh_output(text: str) -> list[dict]:
    """Parse `netsh wlan show networks mode=bssid` into deduplicated network records."""
    by_ssid: dict[str, dict] = {}
    current_ssid: str | None = None
    current_auth: str = "UNKNOWN"
    current_bssid_signal: int | None = None
    current_bssid_channel: int | None = None
    current_bssid_band: str = ""

    def _flush_bssid() -> None:
        nonlocal current_bssid_signal, current_bssid_channel, current_bssid_band
        if not current_ssid:
            current_bssid_signal = None
            current_bssid_channel = None
            current_bssid_band = ""
            return
        entry = by_ssid.setdefault(
            current_ssid,
            {
                "ssid": current_ssid,
                "auth": current_auth,
                "signal_pct": -1,
                "rssi": -100,
                "ch": 0,
                "has_24ghz": False,
                "has_5ghz": False,
            },
        )
        sig = current_bssid_signal if current_bssid_signal is not None else 0
        ch = current_bssid_channel or 0
        band_lower = current_bssid_band.lower()
        is_24 = ("2.4" in band_lower) or (1 <= ch <= 14)
        is_5 = ("5 " in band_lower or "5ghz" in band_lower or "6 " in band_lower) or (ch > 14)
        if is_24:
            entry["has_24ghz"] = True
        if is_5:
            entry["has_5ghz"] = True

        # Prefer strongest 2.4 GHz BSSID channel when both bands share an SSID.
        if sig > entry["signal_pct"] or (is_24 and entry["ch"] > 14):
            if sig > entry["signal_pct"]:
                entry["signal_pct"] = sig
                entry["rssi"] = int(round(sig / 2.0 - 100.0))
            if ch and (is_24 or entry["ch"] == 0):
                entry["ch"] = ch

        current_bssid_signal = None
        current_bssid_channel = None
        current_bssid_band = ""

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        m_ssid = re.match(r"^SSID\s+\d+\s*:\s*(.*)$", line, re.IGNORECASE)
        if m_ssid:
            _flush_bssid()
            ssid = m_ssid.group(1).strip()
            current_ssid = ssid if ssid else None
            current_auth = "UNKNOWN"
            continue

        if current_ssid is None:
            continue

        if re.match(r"^BSSID\s+\d+\s*:", line, re.IGNORECASE):
            _flush_bssid()
            continue

        if ":" not in line:
            continue
        key, val = [part.strip() for part in line.split(":", 1)]
        key_l = key.lower()

        if key_l == "authentication":
            current_auth = val
            if current_ssid in by_ssid:
                by_ssid[current_ssid]["auth"] = val
        elif key_l == "signal":
            m_pct = re.search(r"(\d+)\s*%", val)
            if m_pct:
                current_bssid_signal = int(m_pct.group(1))
        elif key_l == "channel":
            m_ch = re.search(r"(\d+)", val)
            if m_ch:
                current_bssid_channel = int(m_ch.group(1))
        elif key_l == "band":
            current_bssid_band = val

    _flush_bssid()

    networks: list[dict] = []
    for entry in by_ssid.values():
        auth_raw = entry["auth"]
        auth_l = auth_raw.lower()
        is_open = "open" in auth_l
        wpa3_only = ("wpa3" in auth_l) and ("wpa2" not in auth_l)
        is_5ghz_only = entry["has_5ghz"] and not entry["has_24ghz"]
        networks.append({
            "ssid": entry["ssid"],
            "rssi": entry["rssi"],
            "signal_pct": max(0, entry["signal_pct"]),
            "ch": entry["ch"],
            "auth": auth_raw,
            "open": is_open,
            "is_5ghz_only": is_5ghz_only,
            "wpa3_only": wpa3_only,
        })

    networks.sort(key=lambda n: (n["is_5ghz_only"], -n["rssi"], n["ssid"].lower()))
    return networks


def _parse_nmcli_output(text: str) -> list[dict]:
    """Parse `nmcli -t -f SSID,SIGNAL,CHAN,SECURITY dev wifi list` output on Linux."""
    by_ssid: dict[str, dict] = {}
    for raw_line in text.splitlines():
        if not raw_line.strip():
            continue
        # nmcli escapes colons inside SSIDs as '\:'
        parts = re.split(r"(?<!\\):", raw_line)
        if len(parts) < 4:
            continue
        ssid = parts[0].replace(r"\:", ":").strip()
        if not ssid:
            continue
        try:
            sig = int(parts[1])
        except ValueError:
            sig = 0
        try:
            ch = int(parts[2])
        except ValueError:
            ch = 0
        auth = ":".join(parts[3:]).strip() or "OPEN"
        rssi = int(round(sig / 2.0 - 100.0))

        entry = by_ssid.setdefault(
            ssid,
            {
                "ssid": ssid,
                "rssi": rssi,
                "signal_pct": sig,
                "ch": ch,
                "auth": auth,
                "has_24ghz": False,
                "has_5ghz": False,
            },
        )
        if 1 <= ch <= 14:
            entry["has_24ghz"] = True
        elif ch > 14:
            entry["has_5ghz"] = True
        if sig > entry["signal_pct"]:
            entry["signal_pct"] = sig
            entry["rssi"] = rssi
            entry["auth"] = auth
        if 1 <= ch <= 14 and (entry["ch"] == 0 or entry["ch"] > 14):
            entry["ch"] = ch

    networks: list[dict] = []
    for entry in by_ssid.values():
        auth_l = entry["auth"].lower()
        networks.append({
            "ssid": entry["ssid"],
            "rssi": entry["rssi"],
            "signal_pct": entry["signal_pct"],
            "ch": entry["ch"],
            "auth": entry["auth"],
            "open": auth_l in ("", "open", "--"),
            "is_5ghz_only": entry["has_5ghz"] and not entry["has_24ghz"],
            "wpa3_only": ("wpa3" in auth_l or "sae" in auth_l) and ("wpa2" not in auth_l),
        })
    networks.sort(key=lambda n: (n["is_5ghz_only"], -n["rssi"], n["ssid"].lower()))
    return networks


def scan_pc_wifi() -> dict:
    """Scan nearby Wi-Fi networks using this PC's Wi-Fi adapter."""
    system = platform.system()
    creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        if system == "Windows":
            proc = subprocess.run(
                ["netsh", "wlan", "show", "networks", "mode=bssid"],
                capture_output=True,
                text=True,
                timeout=10,
                creationflags=creationflags,
            )
            out = (proc.stdout or "") + "\n" + (proc.stderr or "")
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout or "").strip() or "PC Wi-Fi scan unavailable."
                return {
                    "ok": False,
                    "source": "pc",
                    "networks": [],
                    "error": f"{msg} (If this PC uses Ethernet only, plug an ESP32 into USB and use 'Scan via ESP32'.)",
                }
            return {
                "ok": True,
                "source": "pc",
                "networks": _parse_windows_netsh_output(out),
            }
        else:
            proc = subprocess.run(
                ["nmcli", "-t", "-f", "SSID,SIGNAL,CHAN,SECURITY", "dev", "wifi", "list"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout or "").strip() or "nmcli scan failed."
                return {"ok": False, "source": "pc", "networks": [], "error": msg}
            return {
                "ok": True,
                "source": "pc",
                "networks": _parse_nmcli_output(proc.stdout or ""),
            }
    except FileNotFoundError:
        return {
            "ok": False,
            "source": "pc",
            "networks": [],
            "error": "No system Wi-Fi scanner found. Plug in an ESP32 via USB and click 'Scan via ESP32'.",
        }
    except Exception as exc:
        return {"ok": False, "source": "pc", "networks": [], "error": str(exc)}


def _open_esp32_serial(port: str, timeout_s: float = 0.4) -> serial.Serial:
    """Open an ESP32 serial port without toggling DTR/RTS (avoids board reset)."""
    ser = serial.Serial()
    ser.port = port
    ser.baudrate = config.SERIAL_BAUD
    ser.timeout = timeout_s
    ser.dtr = False
    ser.rts = False
    ser.open()
    return ser


def _friendly_serial_error(port: str, exc: Exception) -> str:
    msg = str(exc)
    if "access is denied" in msg.lower() or "permission" in msg.lower():
        return (
            f"Port {port} is busy (Access Denied). Close Arduino IDE Serial Monitor "
            "or any other app using that port, then try again."
        )
    return f"Serial error on {port}: {msg}"


def _read_prefixed_json(
    ser: serial.Serial, prefixes: tuple[str, ...], deadline: float
) -> tuple[str | None, dict | None]:
    """Read lines until one starts with any prefix in `prefixes`, returning (prefix, parsed_dict)."""
    while time.monotonic() < deadline:
        raw = ser.readline()
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace").strip()
        for prefix in prefixes:
            if line.startswith(prefix):
                body = line[len(prefix):].strip()
                try:
                    return prefix, json.loads(body)
                except json.JSONDecodeError:
                    return prefix, {"raw": body}
    return None, None


def esp32_get_status(port: str, timeout_s: float = 4.0) -> dict:
    """Query WIFI_STATUS from a USB-connected ESP32."""
    if not port:
        return {"ok": False, "error": "Select a COM port first."}
    with _serial_lock:
        try:
            with _open_esp32_serial(port) as ser:
                ser.reset_input_buffer()
                ser.write(b"WIFI_STATUS\n")
                ser.flush()
                prefix, data = _read_prefixed_json(
                    ser, ("WIFI_STATUS_RESULT:",), time.monotonic() + timeout_s
                )
        except Exception as exc:
            return {"ok": False, "error": _friendly_serial_error(port, exc)}

    if prefix is None or data is None:
        return {
            "ok": False,
            "error": (
                f"No Wi-Fi status response on {port}. Make sure the updated ChickenSee "
                "ESP32 sketch is uploaded to the board."
            ),
        }
    return {"ok": True, "port": port, "status": data}


def esp32_scan_wifi(port: str, timeout_s: float = 12.0) -> dict:
    """Ask a USB-connected ESP32 to scan nearby 2.4 GHz Wi-Fi networks."""
    if not port:
        return {"ok": False, "source": "esp32", "networks": [], "error": "Select a COM port first."}
    with _serial_lock:
        try:
            with _open_esp32_serial(port) as ser:
                ser.reset_input_buffer()
                ser.write(b"WIFI_SCAN\n")
                ser.flush()
                prefix, data = _read_prefixed_json(
                    ser, ("WIFI_SCAN_RESULT:",), time.monotonic() + timeout_s
                )
        except Exception as exc:
            return {
                "ok": False,
                "source": "esp32",
                "networks": [],
                "error": _friendly_serial_error(port, exc),
            }

    if prefix is None or data is None:
        return {
            "ok": False,
            "source": "esp32",
            "networks": [],
            "error": (
                f"No Wi-Fi scan response on {port}. Make sure the updated ChickenSee "
                "ESP32 sketch is uploaded to the board."
            ),
        }

    raw_nets = data.get("networks") if isinstance(data, dict) else []
    networks = []
    for n in raw_nets or []:
        if not isinstance(n, dict) or not n.get("ssid"):
            continue
        rssi = int(n.get("rssi", -100))
        sig_pct = max(0, min(100, int((rssi + 100) * 2)))
        auth = str(n.get("auth", "UNKNOWN"))
        networks.append({
            "ssid": str(n["ssid"]),
            "rssi": rssi,
            "signal_pct": sig_pct,
            "ch": int(n.get("ch", 0)),
            "auth": auth,
            "open": bool(n.get("open", auth == "OPEN")),
            "is_5ghz_only": False,
            "wpa3_only": auth == "WPA3",
        })
    return {
        "ok": True,
        "source": "esp32",
        "port": port,
        "node_id": data.get("node_id", "") if isinstance(data, dict) else "",
        "networks": networks,
    }


def esp32_provision_wifi(
    port: str, ssid: str, password: str, server_url: str = ""
) -> dict:
    """Send Wi-Fi credentials + server URL to a USB-connected ESP32 and wait for result."""
    clean_ssid = (ssid or "").strip()
    clean_url = (server_url or "").strip()
    if not port:
        return {"ok": False, "error": "Select a COM port first."}
    if not clean_ssid:
        return {"ok": False, "error": "Wi-Fi SSID cannot be empty."}

    cmd_payload = json.dumps(
        {"ssid": clean_ssid, "password": password or "", "server_url": clean_url},
        separators=(",", ":"),
    )
    cmd_line = f"WIFI_CONFIG:{cmd_payload}\n".encode("utf-8")

    with _serial_lock:
        try:
            with _open_esp32_serial(port) as ser:
                ser.reset_input_buffer()
                ser.write(cmd_line)
                ser.flush()
                prefix, ack = _read_prefixed_json(
                    ser,
                    ("WIFI_CONFIG_OK:", "WIFI_CONFIG_ERR:"),
                    time.monotonic() + 6.0,
                )
                if prefix is None:
                    return {
                        "ok": False,
                        "error": (
                            f"Board on {port} did not acknowledge WIFI_CONFIG. "
                            "Upload the updated ESP32 sketch first."
                        ),
                    }
                if prefix == "WIFI_CONFIG_ERR:":
                    err_msg = (ack or {}).get("error", "ESP32 rejected Wi-Fi config.")
                    return {"ok": False, "error": err_msg}

                # Wait for ESP32 to finish startWiFi(true) (up to 15s) and report status.
                _, status = _read_prefixed_json(
                    ser, ("WIFI_STATUS_RESULT:",), time.monotonic() + 20.0
                )
        except Exception as exc:
            return {"ok": False, "error": _friendly_serial_error(port, exc)}

    return {
        "ok": True,
        "port": port,
        "saved": ack,
        "status": status,
    }


def esp32_clear_wifi(port: str) -> dict:
    """Clear NVS-saved Wi-Fi credentials on a USB-connected ESP32."""
    if not port:
        return {"ok": False, "error": "Select a COM port first."}
    with _serial_lock:
        try:
            with _open_esp32_serial(port) as ser:
                ser.reset_input_buffer()
                ser.write(b"WIFI_CLEAR\n")
                ser.flush()
                prefix, ack = _read_prefixed_json(
                    ser, ("WIFI_CLEAR_OK:",), time.monotonic() + 6.0
                )
                if prefix is None:
                    return {
                        "ok": False,
                        "error": f"No response to WIFI_CLEAR on {port}.",
                    }
                _, status = _read_prefixed_json(
                    ser, ("WIFI_STATUS_RESULT:",), time.monotonic() + 20.0
                )
        except Exception as exc:
            return {"ok": False, "error": _friendly_serial_error(port, exc)}

    return {"ok": True, "port": port, "cleared": ack, "status": status}


def _format_env_value(val: str) -> str:
    """Quote .env values only if they contain spaces, quotes, or '#'."""
    if any(ch in val for ch in (" ", "\t", "#", '"', "'")):
        escaped = val.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return val


def save_wifi_to_env(
    ssid: str,
    password: str,
    server_url: str = "",
    env_path: Path | None = None,
    esp32_dir: Path | None = None,
) -> dict:
    """Update WIFI_SSID / WIFI_PASSWORD / OPTIPLEX_IP in .env and regenerate esp32_secrets.h."""
    target_env = env_path or (config.SENSOR_DIR / ".env")
    target_esp32 = esp32_dir or (config.SENSOR_DIR / "esp32")

    updates = {
        "WIFI_SSID": ssid.strip(),
        "WIFI_PASSWORD": password,
    }
    if server_url.strip():
        parsed = urlparse(server_url.strip())
        if parsed.hostname:
            updates["OPTIPLEX_IP"] = parsed.hostname
        if parsed.port:
            updates["ESP32_HTTP_PORT"] = str(parsed.port)

    lines: list[str] = (
        target_env.read_text(encoding="utf-8").splitlines()
        if target_env.exists()
        else []
    )
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={_format_env_value(remaining.pop(key))}")
                continue
        new_lines.append(line)

    for key, val in remaining.items():
        new_lines.append(f"{key}={_format_env_value(val)}")

    target_env.write_text("\n".join(new_lines) + "\n", encoding="utf-8")

    headers_written: list[str] = []
    if target_esp32.exists():
        written = sync_esp32_env.sync_esp32_headers(target_env, target_esp32)
        headers_written = [str(p) for p in written]

    return {"env_updated": True, "headers_updated": len(headers_written)}


def queue_online_wifi_update(
    ssid: str,
    password: str,
    server_url: str = "",
    target_nodes: list[str] | None = None,
) -> dict:
    """Queue a Wi-Fi credential push delivered to online ESP32s on their next POST."""
    global _pending_wifi_update
    clean_ssid = (ssid or "").strip()
    clean_url = (server_url or "").strip()
    if not clean_ssid:
        raise ValueError("Wi-Fi SSID cannot be empty.")

    targets = [str(n).strip() for n in target_nodes if str(n).strip()] if target_nodes else None
    with _pending_lock:
        _pending_wifi_update = {
            "ssid": clean_ssid,
            "password": password or "",
            "server_url": clean_url,
            "target_nodes": targets,
            "delivered_to": [],
            "queued_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        return _sanitize_pending(_pending_wifi_update)


def _sanitize_pending(entry: dict | None) -> dict | None:
    if not entry:
        return None
    return {
        "ssid": entry["ssid"],
        "server_url": entry["server_url"],
        "target_nodes": list(entry["target_nodes"]) if entry["target_nodes"] else None,
        "delivered_to": list(entry["delivered_to"]),
        "queued_at": entry["queued_at"],
    }


def get_pending_wifi_update() -> dict | None:
    """Return sanitized metadata for the active online OTA Wi-Fi push (no password)."""
    with _pending_lock:
        return _sanitize_pending(_pending_wifi_update)


def clear_pending_wifi_update() -> None:
    """Cancel any queued online OTA Wi-Fi push."""
    global _pending_wifi_update
    with _pending_lock:
        _pending_wifi_update = None


def pop_wifi_update_for_node(node_id: str) -> dict | None:
    """Return pending Wi-Fi update payload once for `node_id`, or None."""
    if not node_id:
        return None
    with _pending_lock:
        if _pending_wifi_update is None:
            return None
        targets = _pending_wifi_update["target_nodes"]
        if targets is not None and node_id not in targets:
            return None
        if node_id in _pending_wifi_update["delivered_to"]:
            return None
        _pending_wifi_update["delivered_to"].append(node_id)
        return {
            "ssid": _pending_wifi_update["ssid"],
            "password": _pending_wifi_update["password"],
            "server_url": _pending_wifi_update["server_url"],
        }
