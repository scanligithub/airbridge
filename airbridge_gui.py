# airbridge_gui.py
# -*- coding: utf-8 -*-
"""Desktop GUI application launcher.

The Qt window implementation lives in airbridge_ui; this module owns only
application startup so non-GUI entry paths can keep it unloaded.
"""
from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication

from airbridge_ui import AirBridgeMainWindow


def run_gui() -> int:
    """Create and run the AirBridge desktop application."""
    app = QApplication(sys.argv)
    window = AirBridgeMainWindow()
    window.show()
    exit_code = app.exec()
    # Normal closeEvent accepts only after the shared coordinator reaches STOPPED.
    # If the event loop exits through an external application-quit path, reuse
    # that same coordinator as a final safety net instead of creating a second
    # shutdown implementation.
    if not window._shutdown_completed:
        result = window._shutdown_coordinator.shutdown()
        if not result.get("stopped"):
            return 1
        window._shutdown_completed = True
    return exit_code
