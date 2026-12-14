"""Generate esp32_secrets.h in every ESP32 sketch folder from the root .env file.

Usage:
    py python/sync_esp32_env.py
"""

from pathlib import Path
import sys


ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"
ESP32_DIR = ROOT / "esp32"


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        values[key] = val
    return values


def _c_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')


def sync_esp32_headers(
    env_path: Path = ENV_PATH, esp32_dir: Path = ESP32_DIR
) -> list[Path]:
    if not env_path.exists():
        raise FileNotFoundError(
            f"{env_path} not found. Run 'copy .env.example .env' and fill in your Wi-Fi and OPTIPLEX_IP first."
        )

    env = parse_env_file(env_path)
    ssid = env.get("WIFI_SSID", "").strip()
    password = env.get("WIFI_PASSWORD", "")
    optiplex_ip = env.get("OPTIPLEX_IP", "").strip()
    port = env.get("ESP32_HTTP_PORT", "8080").strip() or "8080"

    if not ssid or ssid == "YOUR_2.4GHZ_WIFI_NAME":
        raise ValueError("Set WIFI_SSID in .env before running sync_esp32.")
    if not optiplex_ip:
        raise ValueError("Set OPTIPLEX_IP in .env before running sync_esp32.")

    server_url = f"http://{optiplex_ip}:{port}/api/readings"
    header_content = (
        "// Auto-generated from .env by python/sync_esp32_env.py — do not commit.\n"
        "#pragma once\n"
        f'static const char* WIFI_SSID     = "{_c_escape(ssid)}";\n'
        f'static const char* WIFI_PASSWORD = "{_c_escape(password)}";\n'
        f'static const char* SERVER_URL    = "{_c_escape(server_url)}";\n'
    )

    written: list[Path] = []
    for folder in sorted(esp32_dir.iterdir()):
        if folder.is_dir() and any(folder.glob("*.ino")):
            target = folder / "esp32_secrets.h"
            target.write_text(header_content, encoding="utf-8")
            written.append(target)

    return written


def main() -> int:
    try:
        written = sync_esp32_headers()
    except Exception as exc:
        print(f"[sync_esp32] ERROR: {exc}")
        return 1

    print(f"[sync_esp32] Updated {len(written)} ESP32 sketch folder(s) from .env:")
    for path in written:
        print(f"  - {path.relative_to(ROOT)}")
    print("[sync_esp32] Now open each .ino in Arduino IDE and click Upload.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
