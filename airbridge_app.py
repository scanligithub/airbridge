# airbridge_app.py
# -*- coding: utf-8 -*-
"""Backward-compatible import facade for the AirBridge desktop application.

The implementation lives in dedicated modules:
- serial_worker: transport/runtime worker
- http_api: local HTTP API server
- airbridge_ui: Qt desktop UI
- airbridge_gui: Qt application launcher

Keep the established names exported here for existing scripts and integrations.
"""
import sys

from airbridge_gui import run_gui as _run_gui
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
    """Backward-compatible delegate to the dedicated GUI launcher."""
    return _run_gui()


if __name__ == "__main__":
    sys.exit(run_gui())
