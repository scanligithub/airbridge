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
    return app.exec()
