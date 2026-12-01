from __future__ import annotations

import io
import subprocess
import sys
import textwrap
import unittest
from unittest.mock import patch
from pathlib import Path

from airbridge_entry import main


class AirBridgeEntryPointTests(unittest.TestCase):

    def test_frozen_import_smoke_mode_dispatches_without_opening_gui(self):
        with patch("airbridge_entry._run_frozen_import_smoke", return_value=0) as smoke:
            result = main(
                ["--airbridge-frozen-import-smoke"],
                gui_runner=lambda: self.fail("GUI runner must not be called"),
            )
        self.assertEqual(result, 0)
        smoke.assert_called_once_with()

    def test_frozen_import_smoke_mode_rejects_extra_arguments(self):
        with patch("airbridge_entry._run_frozen_import_smoke") as smoke:
            result = main(["--airbridge-frozen-import-smoke", "unexpected"])
        self.assertEqual(result, 2)
        smoke.assert_not_called()

    def test_stdio_mode_dispatches_without_starting_gui(self):
        calls: list[str] = []

        def run_stdio() -> int:
            calls.append("stdio")
            return 0

        def run_gui() -> int:
            calls.append("gui")
            return 99

        result = main(
            ["mcp", "stdio"],
            stdio_runner=run_stdio,
            gui_runner=run_gui,
        )

        self.assertEqual(result, 0)
        self.assertEqual(calls, ["stdio"])

    def test_stdio_default_runner_does_not_import_qt_or_gui_modules(self):
        # Run in a clean interpreter so the parent unittest process cannot
        # contaminate sys.modules with GUI imports.
        child_code = textwrap.dedent(
            """
            import sys
            import types

            calls = []

            stdio_io = types.ModuleType("stdio_io")
            def restore_windows_stdio():
                calls.append("restore_stdio")
                return True
            stdio_io.restore_windows_stdio = restore_windows_stdio
            sys.modules["stdio_io"] = stdio_io

            gateway_package = types.ModuleType("airbridge_mcp_gateway")
            gateway_package.__path__ = []
            gateway_server = types.ModuleType("airbridge_mcp_gateway.server")
            def gateway_main():
                calls.append("gateway_main")
                return 0
            gateway_server.main = gateway_main
            sys.modules["airbridge_mcp_gateway"] = gateway_package
            sys.modules["airbridge_mcp_gateway.server"] = gateway_server

            from airbridge_entry import main
            result = main(["mcp", "stdio"])

            assert result == 0, result
            assert calls == ["restore_stdio", "gateway_main"], calls

            forbidden = ("PySide6", "airbridge_app", "airbridge_ui", "airbridge_gui")
            loaded = [
                name for name in sys.modules
                if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden)
            ]
            assert not loaded, loaded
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

    def test_default_mode_preserves_existing_gui_startup(self):
        calls: list[str] = []

        def run_gui() -> int:
            calls.append("gui")
            return 7

        result = main([], gui_runner=run_gui)

        self.assertEqual(result, 7)
        self.assertEqual(calls, ["gui"])

    def test_unsupported_mcp_mode_fails_without_falling_back_to_gui(self):
        calls: list[str] = []
        error_output = io.StringIO()

        result = main(
            ["mcp", "http"],
            gui_runner=lambda: calls.append("gui") or 0,
            stderr=error_output,
        )

        self.assertEqual(result, 2)
        self.assertEqual(calls, [])
        self.assertIn("AirBridge.exe mcp stdio", error_output.getvalue())

    def test_stdio_mode_rejects_ambiguous_extra_arguments(self):
        calls: list[str] = []
        error_output = io.StringIO()

        result = main(
            ["mcp", "stdio", "--unexpected"],
            stdio_runner=lambda: calls.append("stdio") or 0,
            stderr=error_output,
        )

        self.assertEqual(result, 2)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
