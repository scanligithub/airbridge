# airbridge_app.py
# -*- coding: utf-8 -*-
"""Backward-compatible import facade and desktop GUI launcher.

The implementation lives in dedicated modules:
- serial_worker: transport/runtime worker
- http_api: local HTTP API server
- airbridge_ui: Qt desktop UI

Keep the established names exported here for existing scripts and integrations.
The GUI launcher remains here until the P1.5-04D extraction into airbridge_gui.py.
"""
import sys

from airbridge_ui import (
    AirBridgeMainWindow,
    BUILTIN_TEST_ALLEGRO_SKILL,
    BUILTIN_TEST_ORCAD_TCL,
    DARK_STYLE,
    RemoteFileDialog,
    SerialWorkerSignals,
)
from http_api import AntigravityIPCServer
from serial_worker import SerialWorker


def run_gui() -> int:
    """Start the existing AirBridge desktop UI."""
    from PySide6.QtWidgets import QApplication

    app = QApplication(sys.argv)
    window = AirBridgeMainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(run_gui())
