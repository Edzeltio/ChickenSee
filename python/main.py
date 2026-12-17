"""
main.py — Entry point for the sensor logger.

Flow:
  1. Load .env and saved settings
  2. Apply settings to config + camera
  3. Start three daemon threads: collector, sync, camera
  4. Open settings on request while the threads keep running

Press Ctrl+C or close the preview window to stop cleanly.
"""

import argparse
import os
import signal
import sys
import threading
from pathlib import Path

# ── 1. Load .env before importing anything that reads env vars ────────────────
from dotenv import load_dotenv

_parser = argparse.ArgumentParser(description="Poultry sensor logger")
_parser.add_argument(
    "--simulate", action="store_true",
    help="generate sensor readings without an Arduino",
)
_parser.add_argument(
    "--no-ui", action="store_true",
    help="deprecated; saved settings are now always used at startup",
)
_args = _parser.parse_args()

_env_path = Path(__file__).parent.parent / ".env"
if _env_path.exists():
    load_dotenv(_env_path)
    print(f"[main] Loaded env from {_env_path}")
else:
    print(f"[main] No .env found at {_env_path} — using system environment variables.")

if _args.simulate:
    os.environ["SIMULATE"] = "1"

# ── 2. Load saved settings ────────────────────────────────────────────────────
import setup_ui   # noqa: E402
settings = setup_ui.load_settings()
print(
    "[main] Using settings.json "
    f"(sync={settings.get('sync_interval_s')}s, "
    f"segment={settings.get('segment_seconds')}s; overrides .env defaults) …"
)

# ── 3. Apply settings to config + camera ─────────────────────────────────────
import config    # noqa: E402
import database  # noqa: E402
import collector # noqa: E402
import sync      # noqa: E402
import camera    # noqa: E402
import v380_bridge  # noqa: E402

def _apply_all_settings(updated: dict) -> None:
    config.apply_settings(updated)
    camera.apply_settings(updated)
    sync.apply_settings(updated)


_apply_all_settings(settings)
collector.set_settings_callback(_apply_all_settings)


def main() -> None:
    stop_event = threading.Event()
    settings_requested = threading.Event()

    def _shutdown(sig, _frame):
        print(f"\n[main] Signal {sig} received — shutting down …")
        stop_event.set()

    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    database.init()
    bridge_proc = v380_bridge.start_if_configured()

    threads = [
        threading.Thread(target=collector.run, args=(stop_event,),
                         name="collector", daemon=True),
        threading.Thread(target=sync.run,      args=(stop_event,),
                         name="sync",      daemon=True),
        threading.Thread(target=camera.run,    args=(stop_event, settings_requested),
                         name="camera",    daemon=True),
    ]

    print(f"[main] Starting {len(threads)} threads …")
    for t in threads:
        t.start()

    try:
        while not stop_event.is_set():
            if settings_requested.wait(timeout=0.25):
                settings_requested.clear()
                print("[main] Opening settings (recording continues) …")
                updated = setup_ui.show(exit_on_close=False)
                if updated is not None:
                    _apply_all_settings(updated)
                    collector._reevaluate_live_statuses()
                    print("[main] Settings applied while recording continues.")

        print("[main] Waiting for threads to finish …")
        for t in threads:
            t.join(timeout=5)
    finally:
        v380_bridge.stop(bridge_proc)

    print("[main] Done.")
    sys.exit(0)


if __name__ == "__main__":
    main()
