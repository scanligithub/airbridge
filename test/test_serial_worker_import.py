"""Verify the Worker module can be imported without loading the Qt/UI layer."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import unittest
from pathlib import Path


class SerialWorkerImportIsolationTests(unittest.TestCase):
    def test_import_does_not_load_qt_or_airbridge_gui_facade(self):
        child_code = textwrap.dedent(
            """
            import sys
            import serial_worker

            assert "serial_worker" in sys.modules
            assert "PySide6" not in sys.modules
            assert not any(
                name == "PySide6" or name.startswith("PySide6.")
                for name in sys.modules
            )
            assert "airbridge_app" not in sys.modules
            assert "airbridge_ui" not in sys.modules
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


if __name__ == "__main__":
    unittest.main()
