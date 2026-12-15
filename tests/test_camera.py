"""Hardware-free tests for multi-camera config (Tapo + V380) and recording."""

import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

# Provide lightweight import stubs when opencv-python / numpy are not installed
# in the bare system Python (e.g. before start.bat creates venv/).
try:
    import cv2  # noqa: F401
    import numpy as np  # noqa: F401
    _HAS_REAL_CV2 = True
except ImportError:
    _HAS_REAL_CV2 = False

    class _FakeFrame:
        def __init__(self, height: int, width: int):
            self.shape = (height, width, 3)
            self.dtype = "uint8"

        def copy(self):
            return _FakeFrame(self.shape[0], self.shape[1])

    class _FakeVideoWriter:
        def __init__(self, path, _fourcc, _fps, _size):
            self.path = Path(path)
            self.frames = 0
            self.path.write_bytes(b"FAKE_MP4")

        def isOpened(self):
            return True

        def write(self, _frame):
            self.frames += 1

        def release(self):
            pass

    cv2_stub = types.ModuleType("cv2")
    cv2_stub.FONT_HERSHEY_SIMPLEX = 0
    cv2_stub.LINE_AA = 16
    cv2_stub.CAP_FFMPEG = 1900
    cv2_stub.CAP_PROP_BUFFERSIZE = 38
    cv2_stub.CAP_PROP_FRAME_WIDTH = 3
    cv2_stub.CAP_PROP_FRAME_HEIGHT = 4
    cv2_stub.WND_PROP_VISIBLE = 1
    cv2_stub.VideoWriter = _FakeVideoWriter
    cv2_stub.VideoWriter_fourcc = lambda *args: 0
    cv2_stub.putText = lambda *args, **kwargs: None
    cv2_stub.imshow = lambda *args, **kwargs: None
    cv2_stub.waitKey = lambda *args, **kwargs: -1
    cv2_stub.destroyAllWindows = lambda: None
    cv2_stub.getWindowProperty = lambda *args, **kwargs: 1

    np_stub = types.ModuleType("numpy")
    np_stub.ndarray = object
    np_stub.uint8 = "uint8"
    np_stub.zeros = lambda shape, dtype="uint8": _FakeFrame(shape[0], shape[1])
    np_stub.full = lambda shape, _fill, dtype="uint8": _FakeFrame(shape[0], shape[1])

    sys.modules["cv2"] = cv2_stub
    sys.modules["numpy"] = np_stub
    import numpy as np  # noqa: E402

# Ensure collector can be imported even without pyserial installed.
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

import camera  # noqa: E402
import config  # noqa: E402
from recording import Recording  # noqa: E402


class _FakeCapture:
    """Synthetic OpenCV VideoCapture yielding solid frames."""

    def __init__(self, width=160, height=120, color=(40, 80, 120)):
        self.width = width
        self.height = height
        self.color = color
        self.reads = 0
        self.released = False

    def isOpened(self):
        return True

    def get(self, _prop):
        return float(self.width)

    def read(self):
        self.reads += 1
        frame = np.full((self.height, self.width, 3), self.color, dtype=np.uint8)
        return True, frame

    def release(self):
        self.released = True


class MultiCameraConfigTests(unittest.TestCase):
    def test_v380_endpoints_default_to_empty_when_unconfigured(self):
        with (
            patch.object(config, "V380_ENABLED", None),
            patch.object(config, "V380_IP", ""),
            patch.object(config, "V380_RTSP_URL", ""),
        ):
            self.assertEqual(config.get_v380_endpoints(), [])
            cams = config.get_camera_configs()
            self.assertEqual([c["id"] for c in cams], ["tapo"])

    def test_v380_endpoints_from_ip_and_stream(self):
        with (
            patch.object(config, "V380_ENABLED", None),
            patch.object(config, "V380_IP", "192.168.1.55"),
            patch.object(config, "V380_USER", "admin"),
            patch.object(config, "V380_PASSWORD", "p@ss#1"),
            patch.object(config, "V380_PORT", 554),
            patch.object(config, "V380_STREAM", "main"),
            patch.object(config, "V380_RTSP_PATH", ""),
            patch.object(config, "V380_RTSP_URL", ""),
        ):
            endpoints = config.get_v380_endpoints()
            self.assertEqual(
                endpoints,
                [("local", "rtsp://admin:p%40ss%231@192.168.1.55:554/live/ch00_1")],
            )
            cams = config.get_camera_configs()
            self.assertEqual([c["id"] for c in cams], ["tapo", "v380"])
            self.assertIsNone(cams[1]["fallback_index"])

    def test_v380_custom_url_overrides_ip(self):
        with (
            patch.object(config, "V380_ENABLED", None),
            patch.object(config, "V380_IP", "192.168.1.55"),
            patch.object(
                config, "V380_RTSP_URL", "rtsp://user:pw@192.168.1.99:8554/custom"
            ),
        ):
            self.assertEqual(
                config.get_v380_endpoints(),
                [("rtsp", "rtsp://user:pw@192.168.1.99:8554/custom")],
            )


class MultiCameraRecordingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.save_patch = patch.object(config, "VIDEO_SAVE_PATH", self.temp.name)
        self.save_patch.start()

    def tearDown(self):
        self.save_patch.stop()
        self.temp.cleanup()

    def test_separate_camera_folders_write_paired_mp4_and_sqlite(self):
        frame = np.zeros((120, 160, 3), dtype=np.uint8)
        sample = {
            "recorded_at": "2026-12-14T00:00:00Z",
            "temperature": 26.5,
            "humidity": 60.0,
            "ammonia_ppm": 4.2,
            "ammonia_raw": 43,
            "sound_db": 55.0,
            "sound_raw": 300,
            "temp_status": 0,
            "hum_status": 0,
            "ammonia_status": 0,
            "sound_status": 0,
        }

        rec_tapo = Recording(160, 120, camera_id="tapo")
        rec_v380 = Recording(160, 120, camera_id="v380")
        try:
            rec_tapo.write(frame, sample)
            rec_v380.write(frame, sample)
            rec_v380.write(frame, sample)
        finally:
            rec_tapo.close("manual")
            rec_v380.close("manual")

        self.assertEqual(rec_tapo.folder.parent.name, "tapo")
        self.assertEqual(rec_v380.folder.parent.name, "v380")
        self.assertTrue((rec_tapo.folder / "video.mp4").exists())
        self.assertTrue((rec_v380.folder / "video.mp4").exists())

        conn = sqlite3.connect(rec_v380.folder / "sensors.sqlite")
        try:
            count = conn.execute("SELECT COUNT(*) FROM sensor_logs").fetchone()[0]
            reason = conn.execute("SELECT save_reason FROM recording").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 2)
        self.assertEqual(reason, "manual")

    def test_two_camera_workers_record_concurrently_without_preview(self):
        stop_event = threading.Event()
        fake_caps = {
            "rtsp://tapo": _FakeCapture(color=(10, 20, 30)),
            "rtsp://v380": _FakeCapture(color=(30, 20, 10)),
        }

        def fake_open_rtsp(url):
            return fake_caps.get(url)

        cameras = [
            {
                "id": "tapo",
                "name": "Tapo C530WS",
                "window_title": "Sensor Feed - Tapo C530WS",
                "endpoints": [("local", "rtsp://tapo")],
                "fallback_index": None,
            },
            {
                "id": "v380",
                "name": "V380",
                "window_title": "Sensor Feed - V380",
                "endpoints": [("local", "rtsp://v380")],
                "fallback_index": None,
            },
        ]

        def stop_soon():
            for _ in range(50):
                if all(c.reads >= 2 for c in fake_caps.values()):
                    break
                threading.Event().wait(0.05)
            stop_event.set()

        stopper = threading.Thread(target=stop_soon, daemon=True)
        stopper.start()

        with (
            patch.object(config, "SHOW_PREVIEW", False),
            patch.object(config, "VIDEO_FPS", 20.0),
            patch.object(config, "get_camera_configs", return_value=cameras),
            patch.object(camera, "_open_rtsp", side_effect=fake_open_rtsp),
            patch.object(camera, "_in_recording_window", return_value=True),
            patch.object(
                camera,
                "_draw_overlay",
                side_effect=lambda frame, _data, _elapsed=0, camera_name=None, nodes=None: frame,
            ),
        ):
            camera.run(stop_event)

        stopper.join(timeout=2)
        tapo_dirs = list((Path(self.temp.name) / "tapo").glob("rec_*"))
        v380_dirs = list((Path(self.temp.name) / "v380").glob("rec_*"))
        self.assertEqual(len(tapo_dirs), 1)
        self.assertEqual(len(v380_dirs), 1)
        self.assertTrue((tapo_dirs[0] / "video.mp4").exists())
        self.assertTrue((v380_dirs[0] / "video.mp4").exists())
        self.assertTrue(all(c.released for c in fake_caps.values()))

    def test_only_available_camera_runs_when_other_is_disconnected(self):
        stop_event = threading.Event()
        v380_cap = _FakeCapture(color=(30, 20, 10))

        def fake_open_rtsp(url):
            return v380_cap if url == "rtsp://v380" else None

        cameras = [
            {
                "id": "tapo",
                "name": "Tapo C530WS",
                "window_title": "Sensor Feed - Tapo C530WS",
                "endpoints": [("local", "rtsp://tapo")],
                "fallback_index": None,
            },
            {
                "id": "v380",
                "name": "V380",
                "window_title": "Sensor Feed - V380",
                "endpoints": [("local", "rtsp://v380")],
                "fallback_index": None,
            },
        ]

        def stop_soon():
            for _ in range(50):
                if v380_cap.reads >= 2:
                    break
                threading.Event().wait(0.05)
            stop_event.set()

        stopper = threading.Thread(target=stop_soon, daemon=True)
        stopper.start()

        with (
            patch.object(config, "SHOW_PREVIEW", False),
            patch.object(config, "VIDEO_FPS", 20.0),
            patch.object(config, "get_camera_configs", return_value=cameras),
            patch.object(camera, "_open_rtsp", side_effect=fake_open_rtsp),
            patch.object(camera, "_in_recording_window", return_value=True),
            patch.object(
                camera,
                "_draw_overlay",
                side_effect=lambda frame, _data, _elapsed=0, camera_name=None, nodes=None: frame,
            ),
        ):
            camera.run(stop_event)

        stopper.join(timeout=2)
        self.assertEqual(list((Path(self.temp.name) / "tapo").glob("rec_*")), [])
        v380_dirs = list((Path(self.temp.name) / "v380").glob("rec_*"))
        self.assertEqual(len(v380_dirs), 1)
        self.assertTrue((v380_dirs[0] / "video.mp4").exists())
        self.assertTrue(v380_cap.released)

    def test_no_cameras_available_exits_cleanly_without_stopping_monitoring(self):
        stop_event = threading.Event()
        cameras = [
            {
                "id": "tapo",
                "name": "Tapo C530WS",
                "window_title": "Sensor Feed - Tapo C530WS",
                "endpoints": [("local", "rtsp://tapo")],
                "fallback_index": 0,
            },
            {
                "id": "v380",
                "name": "V380",
                "window_title": "Sensor Feed - V380",
                "endpoints": [("local", "rtsp://v380")],
                "fallback_index": None,
            },
        ]

        with (
            patch.object(config, "SHOW_PREVIEW", False),
            patch.object(config, "get_camera_configs", return_value=cameras),
            patch.object(camera, "_open_rtsp", return_value=None),
            patch.object(camera, "_open_local_camera", return_value=None),
        ):
            camera.run(stop_event)

        self.assertFalse(stop_event.is_set())

    def test_is_rtsp_reachable_returns_false_on_socket_error(self):
        with patch("camera.socket.create_connection", side_effect=OSError("unreachable")):
            self.assertFalse(camera._is_rtsp_reachable("rtsp://192.168.1.100:554/stream1", timeout=0.1))


if __name__ == "__main__":
    unittest.main()
