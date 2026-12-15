"""
camera.py — OpenCV camera recording with live sensor overlay.

Records continuous video to hourly MP4 segments.
Sensor values and alert status are burned into every frame.
"""

import socket
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

import cv2
import numpy as np

import config
import collector   # live telemetry snapshot
from recording import Recording, video_time

# ── Recording schedule ────────────────────────────────────────────────────────
# Populated by apply_settings() before run() is called.
_schedule: dict = {
    "rec_always":  True,
    "rec_start_h": 6,
    "rec_start_m": 0,
    "rec_end_h":   18,
    "rec_end_m":   0,
}

# ── Overlay visibility settings ───────────────────────────────────────────────
# Which sensors to burn into the video frame, and whether to show the HUD at all.
_overlay: dict = {
    "overlay_enabled":  True,
    "show_temp":        True,
    "show_humidity":    True,
    "show_ammonia":     True,
    "show_sound":       True,
    "overlay_position": "bottom-left",
}

# Sensor key → (display label, data keys, unit, decimals, eval function)
_SENSOR_META = [
    ("temp",     "Temp",    "temperature",  " °C",  1, "temp_status"),
    ("humidity", "Humidity", "humidity",     " %",   0, "hum_status"),
    ("ammonia",  "Ammonia", "ammonia_ppm",  " ppm", 1, "ammonia_status"),
    ("sound",    "Sound",   "sound_db",     " dB",  1, "sound_status"),
]


def apply_settings(s: dict) -> None:
    """Called by main.py after the setup UI closes."""
    for key in _schedule:
        if key in s:
            _schedule[key] = s[key]
    for key in _overlay:
        if key in s:
            _overlay[key] = s[key]
    # Segment duration is already applied to config by config.apply_settings().
    enabled_sensors = [
        name for name in ("temp", "humidity", "ammonia", "sound")
        if _overlay.get(f"show_{name}", True)
    ]
    print(
        f"[camera] Schedule — "
        + ("24/7" if _schedule["rec_always"] else
           f"{_schedule['rec_start_h']:02d}:{_schedule['rec_start_m']:02d}"
           f" → {_schedule['rec_end_h']:02d}:{_schedule['rec_end_m']:02d}")
        + f" | segment {config.VIDEO_SEGMENT_DURATION // 60} min"
    )
    print(
        f"[camera] Overlay — "
        + ("disabled" if not _overlay["overlay_enabled"]
           else f"position={_overlay['overlay_position']} "
                f"sensors=[{', '.join(enabled_sensors) or 'none'}]")
    )


def _in_recording_window() -> bool:
    """Return True if the current local time is inside the recording window."""
    if _schedule.get("rec_always", True):
        return True
    now   = datetime.now()
    start = now.replace(hour=_schedule["rec_start_h"],
                        minute=_schedule["rec_start_m"], second=0, microsecond=0)
    end   = now.replace(hour=_schedule["rec_end_h"],
                        minute=_schedule["rec_end_m"], second=0, microsecond=0)
    if start <= end:
        return start <= now <= end
    # Overnight window (e.g. 22:00 → 06:00)
    return now >= start or now <= end


# ── Overlay colour scheme ─────────────────────────────────────────────────────
# OpenCV uses (B, G, R) tuples
_COLOR = {
    "text"     : (255, 255, 255),   # white
    "ok"       : (100, 220, 100),   # green
    "warn"     : (0,   200, 255),   # amber
    "crit"     : (50,   50, 255),   # red
    "box_bg"   : (0,     0,   0),   # black
    "separator": (150, 150, 150),   # grey
}

_FONT      = cv2.FONT_HERSHEY_SIMPLEX
_LINE_TYPE = cv2.LINE_AA
_BOX_ALPHA = 0.55   # overlay box opacity

# Status → colour lookup
_STATUS_COLOR = {
    config.STATUS_NORMAL  : _COLOR["ok"],
    config.STATUS_WARNING : _COLOR["warn"],
    config.STATUS_CRITICAL: _COLOR["crit"],
}


# ── Overlay rendering ─────────────────────────────────────────────────────────
def _fmt(val, unit: str, decimals: int = 1) -> str:
    if val is None:
        return "N/A"
    return f"{round(float(val), decimals)}{unit}" if decimals else f"{int(val)}{unit}"


def _draw_overlay(
    frame: np.ndarray,
    data: dict,
    elapsed: float = 0,
    camera_name: str | None = None,
    nodes: dict[str, dict] | None = None,
) -> np.ndarray:
    """Append a sensor strip below the image; never draw over camera pixels."""

    # Nothing to do if the whole overlay is disabled
    if not _overlay.get("overlay_enabled", True):
        return frame

    # Multi-node compact table when multiple ESP32 nodes are configured/active
    if nodes and len(nodes) > 1:
        return _draw_multi_node_overlay(frame, nodes, elapsed, camera_name)

    now      = datetime.now()
    recorded = (data.get("recorded_at") or "—")[:19].replace("T", " ")

    # Build only the rows the user has enabled
    # _SENSOR_META: (key, label, data_field, unit, decimals, status_field)
    rows = []
    for sensor_key, label, data_field, unit, decimals, status_field in _SENSOR_META:
        if _overlay.get(f"show_{sensor_key}", True):
            rows.append((
                label,
                _fmt(data.get(data_field), unit, decimals),
                data.get(status_field, 0),
            ))

    # If every sensor was unchecked render only the clock + timestamp
    font_scale_hdr  = 0.55
    font_scale_row  = 0.52
    font_scale_time = 0.40
    thickness       = 1
    padding         = 10
    line_gap        = 6

    # ── Measure all lines to size the box ────────────────────────────────────
    cam_prefix = f"{camera_name} | " if camera_name else ""
    hdr_text  = f"  {cam_prefix}Video {video_time(elapsed)} | {now.strftime('%Y-%m-%d %H:%M:%S')}"
    time_text = f"  Last: {recorded}"

    sensor_texts  = [f"  {lbl:11s}: {val}  {config.STATUS_LABEL[st]}" for lbl, val, st in rows]
    all_texts     = [hdr_text] + sensor_texts + [time_text]
    all_scales    = [font_scale_hdr] + [font_scale_row] * len(rows) + [font_scale_time]

    # Fit narrow camera feeds without changing/cropping the original image.
    max_text_width = max(
        cv2.getTextSize(t, _FONT, s, thickness)[0][0]
        for t, s in zip(all_texts, all_scales)
    )
    fit = min(1.0, max(1, frame.shape[1] - padding * 2 - 24) / max_text_width)
    font_scale_hdr *= fit
    font_scale_row *= fit
    font_scale_time *= fit
    all_scales = [font_scale_hdr] + [font_scale_row] * len(rows) + [font_scale_time]
    sizes = [cv2.getTextSize(t, _FONT, s, thickness)[0] for t, s in zip(all_texts, all_scales)]
    box_w = max(w for w, _ in sizes) + padding * 2
    box_h = padding * 2 + sum(h for _, h in sizes) + line_gap * len(all_texts) + 4

    # ── Position — use runtime setting, fall back to config ──────────────────
    image_h, w_f = frame.shape[:2]
    footer_h = box_h + 24
    # MP4 codecs generally require even dimensions.
    footer_h += (image_h + footer_h) % 2
    frame = np.concatenate((frame, np.zeros((footer_h, w_f, 3), dtype=frame.dtype)))
    h_f = frame.shape[0]
    margin    = 12
    pos       = _overlay.get("overlay_position", config.OVERLAY_POSITION)

    bx = w_f - box_w - margin if pos.endswith("right") else margin
    by = image_h + margin

    # Clamp to frame edges
    bx = max(0, min(bx, w_f - box_w))
    by = max(0, min(by, h_f - box_h))

    # ── Semi-transparent background box ──────────────────────────────────────
    roi     = frame[by:by + box_h, bx:bx + box_w]
    overlay_bg = roi.copy()
    cv2.rectangle(overlay_bg, (0, 0), (box_w, box_h), _COLOR["box_bg"], -1)
    cv2.addWeighted(overlay_bg, _BOX_ALPHA, roi, 1 - _BOX_ALPHA, 0, roi)
    frame[by:by + box_h, bx:bx + box_w] = roi

    # ── Text lines ────────────────────────────────────────────────────────────
    cy = by + padding

    # Header — date/time
    (_, lh), _ = cv2.getTextSize(hdr_text, _FONT, font_scale_hdr, thickness)
    cy += lh
    cv2.putText(frame, hdr_text, (bx + padding, cy),
                _FONT, font_scale_hdr, _COLOR["text"], thickness, _LINE_TYPE)
    cy += line_gap

    if rows:
        # Separator
        cv2.line(frame, (bx + padding, cy), (bx + box_w - padding, cy),
                 _COLOR["separator"], 1, _LINE_TYPE)
        cy += line_gap + 2

        # Sensor rows — value in white, status badge in status colour
        for lbl, val, st in rows:
            row_text = f"  {lbl:11s}: {val}"
            st_text  = f"  {config.STATUS_LABEL[st]}"
            (_, lh), _ = cv2.getTextSize(row_text + st_text, _FONT, font_scale_row, thickness)
            cy += lh
            cv2.putText(frame, row_text, (bx + padding, cy),
                        _FONT, font_scale_row, _COLOR["text"], thickness, _LINE_TYPE)
            tw = cv2.getTextSize(row_text, _FONT, font_scale_row, thickness)[0][0]
            cv2.putText(frame, st_text, (bx + padding + tw, cy),
                        _FONT, font_scale_row, _STATUS_COLOR[st], thickness, _LINE_TYPE)
            cy += line_gap

    # Separator before timestamp
    cv2.line(frame, (bx + padding, cy), (bx + box_w - padding, cy),
             _COLOR["separator"], 1, _LINE_TYPE)
    cy += line_gap + 2

    # Last-reading timestamp
    (_, lh), _ = cv2.getTextSize(time_text, _FONT, font_scale_time, thickness)
    cy += lh
    cv2.putText(frame, time_text, (bx + padding, cy),
                _FONT, font_scale_time, _COLOR["separator"], thickness, _LINE_TYPE)

    return frame


def _draw_multi_node_overlay(
    frame: np.ndarray,
    nodes: dict[str, dict],
    elapsed: float = 0,
    camera_name: str | None = None,
) -> np.ndarray:
    """Render all ESP32 nodes in a compact color-coded table below the camera image."""
    now = datetime.now()
    online_count = sum(1 for snap in nodes.values() if not snap.get("stale", True))
    cam_prefix = f"{camera_name} | " if camera_name else ""
    hdr_text = (
        f"  {cam_prefix}Video {video_time(elapsed)} | "
        f"{now.strftime('%Y-%m-%d %H:%M:%S')} | "
        f"ESP32 Online: {online_count}/{len(nodes)}"
    )

    show_t = _overlay.get("show_temp", True)
    show_h = _overlay.get("show_humidity", True)
    show_a = _overlay.get("show_ammonia", True)
    show_s = _overlay.get("show_sound", True)

    row_entries: list[tuple[str, str, tuple[int, int, int]]] = []
    for nid, snap in nodes.items():
        stale = bool(snap.get("stale", False))
        parts = [f"  {nid:<13s}"]
        statuses: list[int] = []
        if show_t:
            parts.append(f"T:{_fmt(snap.get('temperature'), 'C', 1):>6s}")
            statuses.append(int(snap.get("temp_status", 0) or 0))
        if show_h:
            parts.append(f"H:{_fmt(snap.get('humidity'), '%', 0):>4s}")
            statuses.append(int(snap.get("hum_status", 0) or 0))
        if show_a:
            parts.append(f"NH3:{_fmt(snap.get('ammonia_ppm'), 'ppm', 1):>8s}")
            statuses.append(int(snap.get("ammonia_status", 0) or 0))
        if show_s:
            parts.append(f"S:{_fmt(snap.get('sound_db'), 'dB', 1):>7s}")
            statuses.append(int(snap.get("sound_status", 0) or 0))

        body = " | ".join(parts)
        if stale:
            badge = "  OFFLINE"
            badge_color = _COLOR["separator"]
        else:
            worst = max(statuses) if statuses else config.STATUS_NORMAL
            badge = f"  {config.STATUS_LABEL[worst]}"
            badge_color = _STATUS_COLOR[worst]
        row_entries.append((body, badge, badge_color))

    font_scale_hdr = 0.52
    font_scale_row = 0.46
    thickness = 1
    padding = 8
    line_gap = 5

    all_texts = [hdr_text] + [b + st for b, st, _ in row_entries]
    all_scales = [font_scale_hdr] + [font_scale_row] * len(row_entries)
    max_text_width = max(
        cv2.getTextSize(t, _FONT, s, thickness)[0][0]
        for t, s in zip(all_texts, all_scales)
    )
    fit = min(1.0, max(1, frame.shape[1] - padding * 2 - 24) / max(1, max_text_width))
    font_scale_hdr *= fit
    font_scale_row *= fit
    all_scales = [font_scale_hdr] + [font_scale_row] * len(row_entries)
    sizes = [cv2.getTextSize(t, _FONT, s, thickness)[0] for t, s in zip(all_texts, all_scales)]

    box_w = max(w for w, _ in sizes) + padding * 2
    box_h = padding * 2 + sum(h for _, h in sizes) + line_gap * len(all_texts) + 6

    image_h, w_f = frame.shape[:2]
    footer_h = box_h + 24
    footer_h += (image_h + footer_h) % 2
    frame = np.concatenate((frame, np.zeros((footer_h, w_f, 3), dtype=frame.dtype)))
    h_f = frame.shape[0]
    margin = 12
    pos = _overlay.get("overlay_position", config.OVERLAY_POSITION)
    bx = w_f - box_w - margin if pos.endswith("right") else margin
    by = image_h + margin
    bx = max(0, min(bx, w_f - box_w))
    by = max(0, min(by, h_f - box_h))

    cy = by + padding
    (_, lh), _ = cv2.getTextSize(hdr_text, _FONT, font_scale_hdr, thickness)
    cy += lh
    cv2.putText(frame, hdr_text, (bx + padding, cy),
                _FONT, font_scale_hdr, _COLOR["text"], thickness, _LINE_TYPE)
    cy += line_gap

    cv2.line(frame, (bx + padding, cy), (bx + box_w - padding, cy),
             _COLOR["separator"], 1, _LINE_TYPE)
    cy += line_gap + 2

    for body, badge, badge_color in row_entries:
        (_, lh), _ = cv2.getTextSize(body + badge, _FONT, font_scale_row, thickness)
        cy += lh
        text_color = _COLOR["separator"] if "OFFLINE" in badge else _COLOR["text"]
        cv2.putText(frame, body, (bx + padding, cy),
                    _FONT, font_scale_row, text_color, thickness, _LINE_TYPE)
        tw = cv2.getTextSize(body, _FONT, font_scale_row, thickness)[0][0]
        cv2.putText(frame, badge, (bx + padding + tw, cy),
                    _FONT, font_scale_row, badge_color, thickness, _LINE_TYPE)
        cy += line_gap

    return frame


# ── Camera open helpers ───────────────────────────────────────────────────────
def _is_rtsp_reachable(rtsp_url: str, timeout: float | None = None) -> bool:
    """Fast TCP check to avoid 30-second FFmpeg RTSP hangs when a camera is offline."""
    parsed = urlparse(rtsp_url)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or 554
    probe_timeout = config.RTSP_PROBE_TIMEOUT_S if timeout is None else timeout
    try:
        with socket.create_connection((host, port), timeout=probe_timeout):
            return True
    except OSError:
        return False


def _open_rtsp(rtsp_url: str) -> cv2.VideoCapture | None:
    """Open an RTSP stream via FFmpeg backend after verifying TCP reachability.

    CAP_PROP_BUFFERSIZE = 1 keeps the frame close to real-time by
    discarding buffered frames rather than playing them back late.
    Returns None if the stream cannot be reached or opened.
    """
    if not _is_rtsp_reachable(rtsp_url):
        return None
    cap = cv2.VideoCapture(rtsp_url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        return None
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    return cap


def _open_rtsp_with_retries(
    endpoints: list[tuple[str, str]],
    max_tries: int,
    cam_name: str = "Camera",
    stop_event: threading.Event | None = None,
) -> tuple[cv2.VideoCapture | None, str | None, int | None]:
    """Try configured RTSP endpoints in order for each retry round."""
    for attempt in range(1, max_tries + 1):
        if stop_event is not None and stop_event.is_set():
            return None, None, None
        for index, (label, rtsp_url) in enumerate(endpoints):
            print(
                f"[camera:{cam_name}] RTSP {label} connect attempt "
                f"{attempt}/{max_tries} …"
            )
            cap = _open_rtsp(rtsp_url)
            if cap is not None:
                return cap, rtsp_url, index
        if attempt < max_tries:
            if stop_event is not None:
                if stop_event.wait(config.TAPO_RECONNECT_DELAY_S):
                    return None, None, None
            else:
                time.sleep(config.TAPO_RECONNECT_DELAY_S)
    return None, None, None


def _open_local_camera(index: int) -> cv2.VideoCapture | None:
    """Open a locally attached camera (USB or built-in) by index."""
    cap = cv2.VideoCapture(index)
    if not cap.isOpened():
        return None
    cap.set(cv2.CAP_PROP_FRAME_WIDTH,  config.VIDEO_WIDTH)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, config.VIDEO_HEIGHT)
    return cap


def _probe_camera(
    cam_cfg: dict,
    stop_event: threading.Event,
) -> dict | None:
    """Check whether a configured camera (RTSP or local fallback) is available."""
    cam_id = cam_cfg["id"]
    cam_name = cam_cfg["name"]
    endpoints = cam_cfg["endpoints"]
    fallback_index = cam_cfg.get("fallback_index")
    prefix = f"[camera:{cam_id}]"

    if stop_event.is_set():
        return None

    if endpoints:
        print(f"{prefix} Checking {cam_name} ({len(endpoints)} endpoint(s)) …")
        for index, (label, rtsp_url) in enumerate(endpoints):
            if stop_event.is_set():
                return None
            cap = _open_rtsp(rtsp_url)
            if cap is not None:
                return {
                    "cam_cfg": cam_cfg,
                    "cap": cap,
                    "endpoint_index": index,
                    "using_rtsp": True,
                    "source_label": f"{cam_name} RTSP ({label})",
                }
        print(f"{prefix} {cam_name} RTSP unavailable.")

    if fallback_index is not None and not stop_event.is_set():
        print(f"{prefix} Checking local camera fallback (index {fallback_index}) …")
        cap = _open_local_camera(fallback_index)
        if cap is not None:
            return {
                "cam_cfg": cam_cfg,
                "cap": cap,
                "endpoint_index": None,
                "using_rtsp": False,
                "source_label": f"local camera [{fallback_index}]",
            }
        print(f"{prefix} Local camera fallback (index {fallback_index}) unavailable.")

    return None


# ── Per-camera worker ─────────────────────────────────────────────────────────
def _camera_worker(
    cam_cfg: dict,
    stop_event: threading.Event,
    manual_save_event: threading.Event,
    preview_frames: dict[str, np.ndarray | None],
    preview_lock: threading.Lock,
    initial_probe: dict | None = None,
) -> None:
    cam_id = cam_cfg["id"]
    cam_name = cam_cfg["name"]
    window_title = cam_cfg["window_title"]
    endpoints = cam_cfg["endpoints"]
    fallback_index = cam_cfg.get("fallback_index")
    prefix = f"[camera:{cam_id}]"

    cap: cv2.VideoCapture | None = None
    endpoint_index: int | None = None
    using_rtsp = False
    source_label = ""

    # ── Initial connection ────────────────────────────────────────────────────
    if initial_probe is not None:
        cap = initial_probe["cap"]
        endpoint_index = initial_probe["endpoint_index"]
        using_rtsp = initial_probe["using_rtsp"]
        source_label = initial_probe["source_label"]
    elif endpoints:
        print(
            f"{prefix} Connecting to {cam_name} "
            f"({len(endpoints)} endpoint(s)) …"
        )
        cap, _, endpoint_index = _open_rtsp_with_retries(
            endpoints,
            config.TAPO_MAX_CONNECT_TRIES,
            cam_name=cam_id,
            stop_event=stop_event,
        )
        if cap is not None:
            using_rtsp = True
        elif fallback_index is not None:
            print(
                f"{prefix} {cam_name} endpoints unreachable after "
                f"{config.TAPO_MAX_CONNECT_TRIES} rounds — falling back to local camera "
                f"(index {fallback_index})."
            )
        else:
            print(
                f"{prefix} {cam_name} unreachable after "
                f"{config.TAPO_MAX_CONNECT_TRIES} rounds — skipping."
            )
            return
    elif fallback_index is not None:
        print(
            f"{prefix} No RTSP endpoint configured for {cam_name} — using local camera "
            f"(index {fallback_index})."
        )
    else:
        print(f"{prefix} No RTSP endpoint configured for {cam_name}. Skipping.")
        return

    if cap is None and not using_rtsp and fallback_index is not None:
        cap = _open_local_camera(fallback_index)
        if cap is None:
            print(
                f"{prefix} Cannot open local camera "
                f"(index {fallback_index}). Recording skipped."
            )
            return

    if cap is not None:
        actual_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        actual_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        if not source_label:
            source_label = (
                f"{cam_name} RTSP ({endpoints[endpoint_index][0]})"
                if using_rtsp and endpoint_index is not None
                else f"local camera [{fallback_index}]"
            )
        print(f"{prefix} {source_label} — {actual_w}×{actual_h} @ {config.VIDEO_FPS} fps")

    _record_loop(
        cap=cap,
        cam_id=cam_id,
        cam_name=cam_name,
        window_title=window_title,
        stop_event=stop_event,
        manual_save_event=manual_save_event,
        endpoints=endpoints,
        using_rtsp=using_rtsp,
        fallback_index=fallback_index,
        preview_frames=preview_frames,
        preview_lock=preview_lock,
        hud_nodes=cam_cfg.get("hud_nodes") or None,
    )


def _record_loop(
    cap,
    cam_id: str,
    cam_name: str,
    window_title: str,
    stop_event: threading.Event,
    manual_save_event: threading.Event,
    endpoints: list[tuple[str, str]],
    using_rtsp: bool,
    fallback_index: int | None,
    preview_frames: dict[str, np.ndarray | None],
    preview_lock: threading.Lock,
    hud_nodes: list[str] | None = None,
) -> None:
    prefix = f"[camera:{cam_id}]"
    recording: Recording | None = None
    try:
        while not stop_event.is_set():
            loop_start = time.monotonic()
            ok, frame = cap.read() if cap is not None else (False, None)
            if not ok:
                # Do not append post-reconnect footage to a clip with a hidden gap.
                if recording:
                    recording.close("feed_lost")
                    recording = None
                if cap is not None:
                    cap.release()
                    cap = None
                print(f"{prefix} Feed lost — retrying …")
                if stop_event.wait(config.TAPO_RECONNECT_DELAY_S):
                    break
                if using_rtsp:
                    cap, _, _ = _open_rtsp_with_retries(
                        endpoints, 1, cam_name=cam_id, stop_event=stop_event
                    )
                elif fallback_index is not None:
                    cap = _open_local_camera(fallback_index)
                continue

            active = _in_recording_window()
            data = collector.get_live()
            nodes = collector.get_all_live(hud_nodes)
            elapsed = recording.elapsed if recording else 0
            raw_frame = frame
            frame = _draw_overlay(
                raw_frame, data, elapsed, camera_name=cam_name, nodes=nodes
            )
            size = (frame.shape[1], frame.shape[0])

            if manual_save_event.is_set():
                manual_save_event.clear()
                if recording:
                    recording.close("manual")
                    recording = None
                    frame = _draw_overlay(
                        raw_frame, data, 0, camera_name=cam_name, nodes=nodes
                    )
                else:
                    print(f"{prefix} Nothing to save — outside the recording schedule.")

            if recording:
                reason = None
                if not active:
                    reason = "schedule_end"
                elif size != recording.size:
                    reason = "settings_or_resolution_changed"
                elif time.monotonic() - recording.started >= config.VIDEO_SEGMENT_DURATION:
                    reason = "automatic"
                if reason:
                    recording.close(reason)
                    recording = None
                    # This frame belongs to the new clip, starting at 00:00.
                    # Redraw from original image, not from the existing footer.
                    frame = _draw_overlay(
                        raw_frame, data, 0, camera_name=cam_name, nodes=nodes
                    )

            if active:
                if recording is None:
                    recording = Recording(
                        frame.shape[1], frame.shape[0], camera_id=cam_id
                    )
                recording.write(frame, data, nodes=nodes)

            if config.SHOW_PREVIEW:
                display = frame.copy()
                msg = "M: save | S: settings | Q: save and quit"
                if not active:
                    msg = "REC PAUSED | S: settings | Q: quit"
                # Controls are preview-only, not burned into the saved MP4.
                cv2.putText(display, msg, (10, display.shape[0] - 4),
                            _FONT, 0.4, _COLOR["text"], 1, _LINE_TYPE)
                with preview_lock:
                    preview_frames[window_title] = display

            stop_event.wait(max(0, 1.0 / config.VIDEO_FPS - (time.monotonic() - loop_start)))
    except Exception as exc:
        print(f"{prefix} Recording failed: {exc}")
        stop_event.set()
        raise
    finally:
        try:
            if recording:
                recording.close("shutdown")
        finally:
            if cap is not None:
                cap.release()
        print(f"{prefix} Stopped.")


# ── Main coordinator (single GUI thread for OpenCV preview windows) ───────────
def run(
    stop_event: threading.Event,
    settings_requested: threading.Event | None = None,
) -> None:
    cameras = config.get_camera_configs()
    if not cameras:
        print("[camera] No cameras configured — continuing sensor monitoring without video.")
        return

    # Probe all configured cameras concurrently so startup only runs available ones.
    probe_results: list[dict | None] = [None] * len(cameras)
    probe_threads: list[threading.Thread] = []

    def _run_probe(idx: int, cfg: dict) -> None:
        probe_results[idx] = _probe_camera(cfg, stop_event)

    for idx, cam_cfg in enumerate(cameras):
        pt = threading.Thread(
            target=_run_probe,
            args=(idx, cam_cfg),
            name=f"camera-probe-{cam_cfg['id']}",
            daemon=True,
        )
        probe_threads.append(pt)
        pt.start()

    for pt in probe_threads:
        pt.join()

    available = [res for res in probe_results if res is not None]
    unavailable = [
        cameras[idx]["name"]
        for idx, res in enumerate(probe_results)
        if res is None
    ]

    if stop_event.is_set():
        for res in available:
            res["cap"].release()
        return

    if not available:
        names = ", ".join(unavailable) if unavailable else "none"
        print(
            f"[camera] No cameras available ({names} not connected) — "
            "continuing sensor monitoring without video."
        )
        return

    avail_summary = ", ".join(res["source_label"] for res in available)
    if unavailable:
        print(
            f"[camera] Available: {avail_summary} | "
            f"Not connected (skipped): {', '.join(unavailable)}"
        )
    else:
        print(f"[camera] Available: {avail_summary}")

    preview_lock = threading.Lock()
    preview_frames: dict[str, np.ndarray | None] = {
        res["cam_cfg"]["window_title"]: None for res in available
    }
    shown_windows: set[str] = set()
    manual_save_events: list[threading.Event] = []
    workers: list[threading.Thread] = []

    for res in available:
        cam_cfg = res["cam_cfg"]
        manual_evt = threading.Event()
        manual_save_events.append(manual_evt)
        t = threading.Thread(
            target=_camera_worker,
            args=(cam_cfg, stop_event, manual_evt, preview_frames, preview_lock, res),
            name=f"camera-{cam_cfg['id']}",
            daemon=True,
        )
        workers.append(t)
        t.start()

    if config.SHOW_PREVIEW:
        print(
            "[camera] Preview keys: M = save video + SQLite (all cameras), "
            "S = settings, Q/Esc = save and quit."
        )

    try:
        while not stop_event.is_set() and any(t.is_alive() for t in workers):
            if config.SHOW_PREVIEW:
                with preview_lock:
                    snapshots = {
                        title: frame
                        for title, frame in preview_frames.items()
                        if frame is not None
                    }

                for title, frame in snapshots.items():
                    cv2.imshow(title, frame)
                    shown_windows.add(title)

                if shown_windows:
                    key = cv2.waitKey(15) & 0xFF
                    if key in (ord("m"), ord("M")):
                        for evt in manual_save_events:
                            evt.set()
                    elif key in (ord("s"), ord("S")) and settings_requested is not None:
                        settings_requested.set()
                    elif key in (ord("q"), ord("Q"), 27):
                        stop_event.set()
                    else:
                        for title in list(shown_windows):
                            if cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
                                stop_event.set()
                                break
                else:
                    stop_event.wait(0.05)
            else:
                stop_event.wait(0.2)
    finally:
        for t in workers:
            t.join(timeout=5)
        if config.SHOW_PREVIEW and shown_windows:
            cv2.destroyAllWindows()
        print("[camera] All camera threads stopped.")
