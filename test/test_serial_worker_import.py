"""Verify the Worker module can be imported without loading the Qt/UI layer."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path


class SerialWorkerImportIsolationTests(unittest.TestCase):
    def test_import_does_not_load_qt_or_gui_modules(self):
        child_code = textwrap.dedent(
            """
            import sys
            import serial_worker

            assert "serial_worker" in sys.modules
            assert not any(
                name == "PySide6" or name.startswith("PySide6.")
                for name in sys.modules
            )
            for module_name in ("airbridge_app", "airbridge_ui", "airbridge_gui"):
                assert module_name not in sys.modules, module_name
            """
        )
        result = subprocess.run(
            [sys.executable, "-c", child_code],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            msg=f"child stdout:\n{result.stdout}\nchild stderr:\n{result.stderr}",
        )


class SerialWorkerEDAVersionsDispatchTests(unittest.TestCase):
    def test_eda_versions_request_sends_fs_response(self):
        try:
            import serial  # noqa: F401
        except ImportError:
            import types

            serial_stub = types.ModuleType("serial")
            serial_stub.Serial = object
            sys.modules["serial"] = serial_stub

        from unittest.mock import patch

        from fs_engine import FSEngine
        from protocol import FrameType
        import serial_worker
        from serial_worker import SerialWorker

        class _Signal:
            def emit(self, *args, **kwargs):
                pass

        worker = SerialWorker.__new__(SerialWorker)
        worker.sig = type(
            "_Signals",
            (),
            {"sig_rx_log": _Signal()},
        )()
        sent_frames = []
        worker.send_frame = lambda frame_type, payload: sent_frames.append(
            (frame_type, payload)
        )

        expected_versions = {"17.2": {"version": "17.2"}}
        request = {"req_id": 1, "action": "eda_versions"}

        with patch.object(
            serial_worker.CadenceVersionManager,
            "discover_installations",
            return_value=expected_versions,
        ) as discover:
            worker._handle_fs_request_worker(request)

        discover.assert_called_once_with()
        self.assertEqual(len(sent_frames), 1)
        frame_type, payload = sent_frames[0]
        self.assertEqual(frame_type, FrameType.FS_RESPONSE)

        response = FSEngine.unpack_payload(payload)
        self.assertEqual(response["req_id"], 1)
        self.assertEqual(response["action"], "eda_versions")
        self.assertTrue(response["success"])
        self.assertEqual(response["versions"], expected_versions)


if __name__ == "__main__":
    unittest.main()
