# airbridge_ui.py
# -*- coding: utf-8 -*-
"""Desktop UI implementation for AirBridge.

This module owns the Qt widgets and desktop window. Transport and HTTP server
implementations are imported from their dedicated modules; no UI lifecycle
behavior is moved into the AirBridge Core.
"""
import json
import ntpath
import os
import re
from pathlib import Path
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Dict, List

import serial
import serial.tools.list_ports
from PySide6.QtCore import QObject, QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from http_api import AntigravityIPCServer
from serial_worker import SerialWorker
from shutdown_coordinator import ShutdownCoordinator
from protocol import FrameType


BUILTIN_TEST_ORCAD_TCL = """puts "=============================================="
puts ">>> AirBridge OrCAD Capture Bootstrap Test <<<"
puts "System Time: [clock format [clock seconds] -format {%Y-%m-%d %H:%M:%S}]"
if {[info exists ::AIRBRIDGE_SPB_VER]} {
    puts "Active SPB Version : $::AIRBRIDGE_SPB_VER (Tcl $::tcl_version)"
}
puts "Current CDSROOT    : [expr {[info exists ::env(CDSROOT)] ? $::env(CDSROOT) : {N/A}}]"
puts "Current Working Dir: [pwd]"
puts "Capture Tcl bootstrap loaded successfully."
puts "The DSN design is supplied through capture.exe command-line arguments."
puts "OrCAD Capture Bootstrap Test: PASS"
puts "=============================================="
"""

BUILTIN_TEST_ALLEGRO_SKILL = """procedure(AirBridgeTestSkill()
    let(()
        printf("\\n==============================================\\n")
        printf(">>> Hello from AirBridge Allegro SKILL!   <<<\\n")
        printf("Allegro System Time : %s\\n" getCurrentTime())
        printf("Allegro Tool Version: %L\\n" axlVersion('version))
        printf("Current CDSROOT     : %s\\n" or(getShellEnvVar("CDSROOT") "N/A"))
        printf("Allegro PCB Designer SKILL Check: PASS (ALL CHECKS OK)\\n")
        printf("==============================================\\n")
    )
)
AirBridgeTestSkill()
"""


class _ShutdownSignals(QObject):
  finished = Signal(dict)


class SerialWorkerSignals(QObject):
  sig_connected = Signal(bool, str)
  sig_rx_log = Signal(str, str)
  sig_tx_activity = Signal()
  sig_rx_activity = Signal()
  sig_file_progress = Signal(int, int)
  sig_file_done = Signal(str)
  sig_file_aborted = Signal(str)
  sig_eda_log = Signal(str)
  sig_fs_response = Signal(dict)




class RemoteFileDialog(QDialog):
  """Browse files on the remote host through the existing RFS request path."""

  response_ready = Signal(int, dict)
  ROLE_PATH = int(Qt.ItemDataRole.UserRole)
  ROLE_IS_DIR = ROLE_PATH + 1

  def __init__(
      self,
      worker: "SerialWorker",
      parent: QWidget,
      title: str,
      allowed_extensions: List[str],
      initial_path: str = "",
  ):
    super().__init__(parent)
    self.worker = worker
    self.allowed_extensions = {
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in allowed_extensions
    }
    self.selected_path = ""
    self._request_token = 0
    self._closing = False
    self._initial_path = initial_path.strip()
    self._initial_load_pending = True

    self.setWindowTitle(title)
    self.resize(860, 600)
    self.setModal(True)

    layout = QVBoxLayout(self)

    path_row = QHBoxLayout()
    path_row.addWidget(QLabel("主机 B 路径:"))
    self.path_edit = QLineEdit(self._initial_path)
    self.path_edit.setPlaceholderText("输入主机 B 目录路径，或扫描盘符后浏览")
    self.btn_go = QPushButton("进入")
    self.btn_up = QPushButton("上一级")
    self.btn_drives = QPushButton("扫描盘符")
    path_row.addWidget(self.path_edit, stretch=1)
    path_row.addWidget(self.btn_go)
    path_row.addWidget(self.btn_up)
    path_row.addWidget(self.btn_drives)
    layout.addLayout(path_row)

    drive_row = QHBoxLayout()
    drive_row.addWidget(QLabel("远程盘符:"))
    self.drive_combo = QComboBox()
    self.drive_combo.addItem("选择盘符...", "")
    drive_row.addWidget(self.drive_combo)
    drive_row.addStretch()
    drive_row.addWidget(
        QLabel("文件类型: " + ", ".join(sorted(self.allowed_extensions)))
    )
    layout.addLayout(drive_row)

    self.tree = QTreeWidget()
    self.tree.setColumnCount(4)
    self.tree.setHeaderLabels(["名称", "类型", "大小 (Bytes)", "修改时间"])
    self.tree.header().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for col in (1, 2, 3):
      self.tree.header().setSectionResizeMode(
          col, QHeaderView.ResizeMode.ResizeToContents
      )
    self.tree.setSelectionBehavior(
        QAbstractItemView.SelectionBehavior.SelectRows
    )
    self.tree.setSelectionMode(
        QAbstractItemView.SelectionMode.SingleSelection
    )
    self.tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    layout.addWidget(self.tree, stretch=1)

    self.selected_label = QLineEdit()
    self.selected_label.setReadOnly(True)
    self.selected_label.setPlaceholderText("请选择一个匹配的远程文件")
    layout.addWidget(self.selected_label)

    self.status_label = QLabel("正在连接主机 B...")
    self.status_label.setWordWrap(True)
    layout.addWidget(self.status_label)

    self.button_box = QDialogButtonBox(
        QDialogButtonBox.StandardButton.Ok
        | QDialogButtonBox.StandardButton.Cancel
    )
    self.ok_button = self.button_box.button(
        QDialogButtonBox.StandardButton.Ok
    )
    self.ok_button.setEnabled(False)
    layout.addWidget(self.button_box)

    self.response_ready.connect(self._on_response)
    self.btn_go.clicked.connect(self._navigate)
    self.path_edit.returnPressed.connect(self._navigate)
    self.btn_up.clicked.connect(self._navigate_up)
    self.btn_drives.clicked.connect(self._request_drives)
    self.drive_combo.currentIndexChanged.connect(self._on_drive_changed)
    self.tree.currentItemChanged.connect(self._on_current_item_changed)
    self.tree.itemDoubleClicked.connect(self._on_item_double_clicked)
    self.button_box.accepted.connect(self._accept_selection)
    self.button_box.rejected.connect(self.reject)

    QTimer.singleShot(0, self._request_drives)

  def _request(self, request: dict, status: str):
    self._request_token += 1
    token = self._request_token
    self.status_label.setText(status)

    def run_request():
      try:
        response = self.worker.send_fs_request_sync(
            dict(request), timeout=20.0
        )
      except Exception as exc:
        response = {
            "success": False,
            "action": request.get("action", ""),
            "error": str(exc),
        }
      try:
        self.response_ready.emit(token, response)
      except RuntimeError:
        # The dialog may have been closed while the request was in flight.
        pass

    threading.Thread(target=run_request, daemon=True).start()

  def _request_drives(self):
    self._request({"action": "drives"}, "正在读取主机 B 的盘符...")

  def _navigate(self, path: str = ""):
    target = path or self.path_edit.text().strip()
    if not target:
      self.status_label.setText("请先输入远程路径，或扫描主机 B 的盘符。")
      return
    # Clear stale rows immediately so a failed directory request cannot leave
    # files from the previous directory selectable by mistake.
    self.path_edit.setText(target)
    self.tree.clear()
    self.selected_label.clear()
    self.ok_button.setEnabled(False)
    self._request(
        {"action": "ls", "path": target},
        f"正在读取远程目录: {target}",
    )

  def _navigate_up(self):
    current = self.path_edit.text().strip()
    drive, tail = ntpath.splitdrive(current)
    if drive and tail in ("", "\\", "/"):
      return
    parent = ntpath.dirname(current.rstrip("\\/"))
    if drive and parent.lower() == drive.lower():
      parent = drive + "\\"
    if parent and ntpath.normcase(parent) != ntpath.normcase(current):
      self._navigate(parent)

  def _on_drive_changed(self, index: int):
    if index < 0:
      return
    drive_root = self.drive_combo.itemData(index)
    if drive_root:
      self._navigate(str(drive_root))

  def _on_response(self, token: int, response: dict):
    if self._closing or token != self._request_token:
      return

    if not response.get("success", False):
      self.status_label.setText(
          f"远程浏览失败: {response.get('error', '主机 B 无响应')}"
      )
      return

    action = response.get("action", "")
    if action == "drives":
      drives = response.get("drives", [])
      self.drive_combo.blockSignals(True)
      self.drive_combo.clear()
      self.drive_combo.addItem("选择盘符...", "")
      selected_index = 0
      for drive_info in drives:
        drive = str(drive_info.get("drive", "")).strip()
        if not drive:
          continue
        root = drive if drive.endswith(("\\", "/")) else drive + "\\"
        free_gb = drive_info.get("free_gb", 0)
        self.drive_combo.addItem(
            f"{drive}  (可用 {free_gb} GB)", root
        )
        drive_part, _ = ntpath.splitdrive(self._initial_path)
        if drive_part and drive_part.lower() == drive.lower():
          selected_index = self.drive_combo.count() - 1
      if not self._initial_path and self.drive_combo.count() > 1:
        selected_index = 1
      self.drive_combo.setCurrentIndex(selected_index)
      self.drive_combo.blockSignals(False)

      if self._initial_load_pending:
        self._initial_load_pending = False
        if self._initial_path:
          self._navigate(self._initial_path)
        elif selected_index > 0:
          self._navigate(str(self.drive_combo.itemData(selected_index)))
        else:
          self.status_label.setText("主机 B 没有返回可用盘符。")
      else:
        self.status_label.setText(
            f"已发现 {len(drives)} 个远程盘符。"
        )
      return

    if action != "ls":
      self.status_label.setText(
          f"收到未处理的远程响应: {action or 'unknown'}"
      )
      return

    remote_dir = str(response.get("path", self.path_edit.text().strip()))
    self.path_edit.setText(remote_dir)
    self.tree.clear()
    self.selected_label.clear()
    self.ok_button.setEnabled(False)

    visible_count = 0
    for entry in response.get("items", []):
      name = str(entry.get("name", ""))
      is_dir = bool(entry.get("is_dir", False))
      extension = ntpath.splitext(name)[1].lower()
      if not is_dir and extension not in self.allowed_extensions:
        continue

      full_path = ntpath.join(remote_dir, name)
      item = QTreeWidgetItem([
          name,
          "文件夹" if is_dir else "文件",
          "-" if is_dir else str(entry.get("size", 0)),
          str(entry.get("mtime", "")),
      ])
      item.setData(0, self.ROLE_PATH, full_path)
      item.setData(0, self.ROLE_IS_DIR, is_dir)
      self.tree.addTopLevelItem(item)
      visible_count += 1

    self.status_label.setText(
        f"目录加载完成: {remote_dir}（显示 {visible_count} 项；"
        f"文件过滤: {', '.join(sorted(self.allowed_extensions))}）"
    )

  def _on_current_item_changed(self, current, _previous):
    self.ok_button.setEnabled(False)
    self.selected_label.clear()
    if current is None:
      return
    if current.data(0, self.ROLE_IS_DIR):
      return

    path = str(current.data(0, self.ROLE_PATH) or "")
    extension = ntpath.splitext(path)[1].lower()
    if extension in self.allowed_extensions:
      self.selected_label.setText(path)
      self.ok_button.setEnabled(True)

  def _on_item_double_clicked(self, item, _column):
    path = str(item.data(0, self.ROLE_PATH) or "")
    if item.data(0, self.ROLE_IS_DIR):
      self._navigate(path)
    else:
      self._accept_selection()

  def _accept_selection(self):
    current = self.tree.currentItem()
    if current is None or current.data(0, self.ROLE_IS_DIR):
      self.status_label.setText("请先选中一个匹配类型的文件。")
      return

    path = str(current.data(0, self.ROLE_PATH) or "")
    extension = ntpath.splitext(path)[1].lower()
    if extension not in self.allowed_extensions:
      self.status_label.setText(
          f"文件类型不匹配: {extension or '无扩展名'}"
      )
      return

    self.selected_path = path
    self._closing = True
    super().accept()

  def reject(self):
    self._closing = True
    super().reject()

  def closeEvent(self, event):
    self._closing = True
    super().closeEvent(event)


DARK_STYLE = """
QMainWindow, QWidget { background-color: #1E1E1E; color: #D4D4D4; font-family: 'Segoe UI', Consolas; }
QGroupBox { border: 1px solid #3E3E42; margin-top: 6px; padding: 10px; font-weight: bold; }
QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 5px; }
QPushButton { background-color: #0E639C; color: white; border: none; padding: 6px 14px; border-radius: 3px; font-weight: 500; }
QPushButton:hover { background-color: #1177BB; }
QPushButton:pressed { background-color: #094771; }
QPushButton:disabled { background-color: #333333; color: #666666; }
QComboBox, QLineEdit { background-color: #2D2D30; border: 1px solid #3E3E42; padding: 4px; color: white; }
QComboBox:disabled { background-color: #1E1E1E; color: #666666; }
QTextEdit { background-color: #252526; border: 1px solid #3E3E42; font-family: Consolas; font-size: 12px; }
QTabWidget::pane { border: 1px solid #3E3E42; background: #1E1E1E; }
QTabBar::tab { background: #2D2D30; padding: 8px 16px; border: 1px solid #3E3E42; margin-right: 2px; }
QTabBar::tab:selected { background: #0E639C; color: white; }
QProgressBar { border: 1px solid #3E3E42; text-align: center; background-color: #252526; height: 20px; }
QProgressBar::chunk { background-color: #388A34; }
QTableWidget { background-color: #252526; gridline-color: #3E3E42; border: 1px solid #3E3E42; color: #D4D4D4; }
QHeaderView::section { background-color: #2D2D30; color: white; padding: 4px; border: 1px solid #3E3E42; font-weight: bold; }
QSplitter::handle:vertical { background-color: #2D2D30; border-top: 1px solid #3E3E42; border-bottom: 1px solid #3E3E42; }
QSplitter::handle:vertical:hover { background-color: #0E639C; }
"""


class _AutoHeightStackedWidget(QStackedWidget):
  """QStackedWidget whose preferred height tracks only the active page."""

  def __init__(self, parent=None):
    super().__init__(parent)
    self.currentChanged.connect(self._sync_page_policies)

  def addWidget(self, widget: QWidget) -> int:
    idx = super().addWidget(widget)
    self._sync_page_policies(self.currentIndex())
    return idx

  def _sync_page_policies(self, current_index: int) -> None:
    for i in range(self.count()):
      page = self.widget(i)
      if page is None:
        continue
      policy = QSizePolicy.Policy.Preferred if i == current_index else QSizePolicy.Policy.Ignored
      page.setSizePolicy(QSizePolicy.Policy.Preferred, policy)
    self.updateGeometry()

  def sizeHint(self):
    current = self.currentWidget()
    return current.sizeHint() if current is not None else super().sizeHint()

  def minimumSizeHint(self):
    current = self.currentWidget()
    return current.minimumSizeHint() if current is not None else super().minimumSizeHint()


GATEWAY_AGENT_PRESETS = (
    ("Antigravity", "antigravity"),
    ("OpenCode", "opencode"),
    ("Claude Code", "claude-code"),
    ("Codex", "codex"),
    ("Cursor", "cursor"),
    ("Gemini CLI", "gemini-cli"),
    ("WorkBuddy", "workbuddy"),
    ("DSH", "dsh"),
)

_GATEWAY_READ_SCOPES = (
    "runtime.read",
    "eda.versions.read",
    "request.read",
    "fs.roots.read",
    "fs.workspace.open",
    "fs.read",
)

GATEWAY_SCOPE_PROFILES = (
    ("基础只读", "read_only", _GATEWAY_READ_SCOPES),
    (
        "Workspace 读写",
        "workspace_rw",
        _GATEWAY_READ_SCOPES + ("fs.write", "fs.move", "fs.delete"),
    ),
    (
        "Shell 执行",
        "shell_execute",
        _GATEWAY_READ_SCOPES + ("fs.write", "fs.move", "fs.delete", "shell.execute"),
    ),
    (
        "Shell + EDA 执行",
        "automation",
        _GATEWAY_READ_SCOPES + (
            "fs.write", "fs.move", "fs.delete", "shell.execute", "eda.execute"
        ),
    ),
)

_GATEWAY_AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


class AirBridgeMainWindow(QMainWindow):

  def __init__(self):
    super().__init__()
    self.setWindowTitle(
        "AirBridge - 物理网闸通用中继器 & EDA 自动化中枢 v2.3 (多版本 Cadence"
        " 自适应版)"
    )
    self.resize(1160, 820)
    self.setStyleSheet(DARK_STYLE)

    self.current_hint = "auto.tcl"
    self.current_remote_dir = "e:\\RK3588智能盒子"

    # Load the M2.5 support only when the GUI is instantiated. Some existing
    # protocol tests import this module without installing the optional MCP
    # package; the unified EXE bundles it, while source runs can use mcp_gateway/.
    try:
      from airbridge_mcp_gateway.gateway_policy import GatewayPolicyStore
      from airbridge_mcp_gateway.credential_store import default_credential_store
      from airbridge_mcp_gateway.client_adapters import AntigravityAdapter, OpenCodeAdapter
      from airbridge_mcp_gateway.client_discovery import (
          build_manual_stdio_snippets,
          detect_installed_clients,
      )
      from tools import airbridge_agent_admin
    except ModuleNotFoundError:
      gateway_package_dir = os.path.join(os.path.dirname(__file__), "mcp_gateway")
      if gateway_package_dir not in sys.path:
        sys.path.insert(0, gateway_package_dir)
      from airbridge_mcp_gateway.gateway_policy import GatewayPolicyStore
      from airbridge_mcp_gateway.credential_store import default_credential_store
      from airbridge_mcp_gateway.client_adapters import AntigravityAdapter, OpenCodeAdapter
      from airbridge_mcp_gateway.client_discovery import (
          build_manual_stdio_snippets,
          detect_installed_clients,
      )
      from tools import airbridge_agent_admin

    self._detect_installed_clients_fn = detect_installed_clients
    self._build_manual_stdio_snippets_fn = build_manual_stdio_snippets
    self._gateway_client_detections = {}
    self._gateway_known_registry_agents: set[str] = set()

    self.gateway_agent_admin = airbridge_agent_admin
    self.gateway_policy_store = GatewayPolicyStore.for_current_user()
    self._gateway_policy_agents: Dict[str, bool] = {}
    self._gateway_policy_invalid = False
    self._gateway_persisted_enabled = False
    self._gateway_persisted_agents: Dict[str, bool] = {}
    self._gateway_draft_enabled = False
    self._gateway_draft_agents: Dict[str, bool] = {}

    # Adapter edits are enabled only in the installed/frozen AirBridge.exe.
    # Source-run development sessions must never write "python.exe mcp stdio".
    self.gateway_adapter_executable = None
    if getattr(sys, "frozen", False):
      candidate = Path(sys.executable).resolve()
      if candidate.is_file() and candidate.name.lower() == "airbridge.exe":
        self.gateway_adapter_executable = candidate
    adapter_executable = self.gateway_adapter_executable or Path(sys.executable)
    self.gateway_antigravity_adapter = AntigravityAdapter(adapter_executable)
    self.gateway_opencode_adapter = OpenCodeAdapter(adapter_executable)
    self.gateway_antigravity_config_path = AntigravityAdapter.global_config()
    self.gateway_opencode_config_path = OpenCodeAdapter.global_config()
    self.gateway_adapter_actions_enabled = self.gateway_adapter_executable is not None
    try:
      self.gateway_credential_store = default_credential_store()
      self._gateway_credential_store_error = ""
    except Exception as exc:
      self.gateway_credential_store = None
      self._gateway_credential_store_error = str(exc)

    self._shutdown_started = False
    self._shutdown_completed = False
    self._shutdown_attempt_active = False
    self._shutdown_result = None
    self._shutdown_coordinator = None
    self._shutdown_thread = None
    self._shutdown_signals = _ShutdownSignals()
    self._shutdown_signals.finished.connect(self._on_shutdown_finished)

    self.signals = SerialWorkerSignals()
    self.worker = SerialWorker(self.signals)
    self.worker.start()

    self.ipc = AntigravityIPCServer(self.worker, port=8888)
    self.ipc.start()
    # The existing M2.4 registry remains the authority for server-side Agent
    # credentials; the GUI reuses it rather than creating another SQLite DB.
    self.gateway_security_store = getattr(self.ipc, "security_store", None)
    self._shutdown_coordinator = ShutdownCoordinator(
        ipc=self.ipc, worker=self.worker,
        broker=getattr(self.worker, "request_broker", None),
    )

    self.init_ui()
    self.bind_events()
    self.scan_ports()
    # Auto-connect to host B: prefer the USB/FTDI gateway and verify the link with a probe request
    QTimer.singleShot(100, self.auto_connect_serial)

  def closeEvent(self, event):
    if self._shutdown_completed:
      event.accept()
      return
    event.ignore()
    if self._shutdown_attempt_active:
      self.statusBar().showMessage("AirBridge 正在执行优雅停机，请稍候...")
      return
    self._start_shutdown_attempt()

  def _start_shutdown_attempt(self):
    if self._shutdown_attempt_active or self._shutdown_completed:
      return
    self._shutdown_started = True
    self._shutdown_attempt_active = True
    central = self.centralWidget()
    if central is not None:
      central.setEnabled(False)
    self.statusBar().showMessage("正在停止 HTTP、串口 Worker 与 Runtime Broker...")
    if self._shutdown_coordinator is None:
      self._shutdown_coordinator = ShutdownCoordinator(
          ipc=self.ipc, worker=self.worker,
          broker=getattr(self.worker, "request_broker", None),
      )
    def run_shutdown():
      try:
        result = self._shutdown_coordinator.shutdown()
      except Exception as exc:
        result = {
            "state": "SHUTDOWN_BLOCKED", "stopped": False,
            "phase": "coordinator", "components": {}, "alive_threads": [],
            "pending_request_ids": [], "resources": {},
            "error": f"{type(exc).__name__}: {exc}", "retryable": True,
        }
      self._shutdown_signals.finished.emit(result)
    self._shutdown_thread = threading.Thread(
        target=run_shutdown, name="AirBridgeShutdownCoordinator", daemon=True,
    )
    self._shutdown_thread.start()

  def _on_shutdown_finished(self, result: dict):
    self._shutdown_attempt_active = False
    self._shutdown_result = dict(result or {})
    if self._shutdown_result.get("stopped") is True:
      self._shutdown_completed = True
      self.statusBar().showMessage("AirBridge 已安全停止。")
      self.close()
      return
    phase = self._shutdown_result.get("phase", "unknown")
    error = self._shutdown_result.get("error") or "仍有资源未完成释放"
    retry = QMessageBox.question(
        self, "AirBridge 优雅停机受阻",
        f"停机阶段：{phase}\\n{error}\\n\\n资源保持安全状态。是否立即重试？",
        QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes,
    )
    if retry == QMessageBox.Yes:
      self._start_shutdown_attempt()

  def auto_connect_serial(self):
    if self._shutdown_started:
      return
    candidates = []
    for p in serial.tools.list_ports.comports():
      candidates.append((p.device, "VID:PID" in (p.hwid or "")))
    candidates.sort(key=lambda x: not x[1])
    baud = int(self.combo_baud.currentText())
    for dev, _is_usb in candidates:
      self.worker.connect_serial(dev, baud)
      if not self.worker.ser:
        continue
      res = self.worker.send_fs_request_sync({"action": "eda_versions"}, timeout=8.0)
      if res.get("success"):
        self.statusBar().showMessage(f"链路已自动连接: {dev}")
        return
      self.worker.disconnect_serial()
    if candidates:
      self.worker.connect_serial(candidates[0][0], baud)

  def init_ui(self):
    central = QWidget()
    self.setCentralWidget(central)
    main_layout = QVBoxLayout(central)

    # 1. 物理链路控制条
    top_group = QGroupBox("物理链路控制")
    top_layout = QHBoxLayout(top_group)
    top_layout.addWidget(QLabel("端口:"))
    self.combo_ports = QComboBox()
    self.combo_ports.setMinimumWidth(220)
    top_layout.addWidget(self.combo_ports)

    self.btn_refresh = QPushButton("🔄 扫描")
    top_layout.addWidget(self.btn_refresh)

    top_layout.addWidget(QLabel("波特率:"))
    self.combo_baud = QComboBox()
    self.combo_baud.addItems([
        "9600",
        "19200",
        "38400",
        "57600",
        "115200",
        "230400",
        "460800",
        "921600",
    ])
    self.combo_baud.setCurrentText("460800")
    top_layout.addWidget(self.combo_baud)

    self.btn_connect = QPushButton("🔌 打开串口")
    top_layout.addWidget(self.btn_connect)

    self.lbl_tx_led = QLabel("TX ○")
    self.lbl_rx_led = QLabel("RX ○")
    top_layout.addWidget(self.lbl_tx_led)
    top_layout.addWidget(self.lbl_rx_led)

    self.lbl_status = QLabel("链路: 未连接")
    self.lbl_status.setStyleSheet("color: #E51400; font-weight: bold;")
    top_layout.addWidget(self.lbl_status)
    top_layout.addStretch()
    main_layout.addWidget(top_group)

    # 2. 功能选项卡
    self.tabs = QTabWidget()

    # Tab 1: 远程文件系统 (RFS)
    rfs_tab = QWidget()
    rfs_layout = QVBoxLayout(rfs_tab)

    path_bar = QHBoxLayout()
    path_bar.addWidget(QLabel("远程路径:"))
    self.ipt_rfs_path = QLineEdit(self.current_remote_dir)
    self.btn_rfs_go = QPushButton("进入目录")
    self.btn_rfs_up = QPushButton("⬆ 上一级")
    self.btn_rfs_drives = QPushButton("💽 扫描盘符")
    self.btn_rfs_mkdir = QPushButton("📁 新建目录")
    self.btn_rfs_refresh = QPushButton("🔄 刷新")
    path_bar.addWidget(self.ipt_rfs_path)
    path_bar.addWidget(self.btn_rfs_go)
    path_bar.addWidget(self.btn_rfs_up)
    path_bar.addWidget(self.btn_rfs_drives)
    path_bar.addWidget(self.btn_rfs_mkdir)
    path_bar.addWidget(self.btn_rfs_refresh)
    rfs_layout.addLayout(path_bar)

    self.table_rfs = QTableWidget()
    self.table_rfs.setColumnCount(4)
    self.table_rfs.setHorizontalHeaderLabels(
        ["名称", "类型", "大小 (Bytes)", "修改时间"]
    )
    self.table_rfs.horizontalHeader().setSectionResizeMode(
        0, QHeaderView.Stretch
    )
    self.table_rfs.horizontalHeader().setSectionResizeMode(
        1, QHeaderView.ResizeToContents
    )
    self.table_rfs.horizontalHeader().setSectionResizeMode(
        2, QHeaderView.ResizeToContents
    )
    self.table_rfs.horizontalHeader().setSectionResizeMode(
        3, QHeaderView.ResizeToContents
    )
    self.table_rfs.setSelectionBehavior(QTableWidget.SelectRows)
    self.table_rfs.setEditTriggers(QTableWidget.NoEditTriggers)
    rfs_layout.addWidget(self.table_rfs)

    rfs_ops = QHBoxLayout()
    self.btn_rfs_download = QPushButton("⬇ 下载选中文件 (Pull)")
    self.btn_rfs_download.setStyleSheet(
        "background-color: #2E7D32; font-weight: bold;"
    )
    self.btn_rfs_upload = QPushButton("⬆ 上传文件到当前目录 (Push)")
    self.btn_rfs_upload.setStyleSheet(
        "background-color: #0E639C; font-weight: bold;"
    )
    self.btn_rfs_read = QPushButton("📄 快速查看内容")
    self.btn_rfs_del = QPushButton("🗑 删除选中目标")
    self.btn_rfs_del.setStyleSheet("background-color: #C62828;")

    rfs_ops.addWidget(self.btn_rfs_download)
    rfs_ops.addWidget(self.btn_rfs_upload)
    rfs_ops.addWidget(self.btn_rfs_read)
    rfs_ops.addWidget(self.btn_rfs_del)
    rfs_ops.addStretch()
    rfs_layout.addLayout(rfs_ops)

    self.tabs.addTab(rfs_tab, "🌐 远程文件系统 (RFS)")

    # Tab 2: 大文件双向快传
    file_tab = QWidget()
    file_layout = QVBoxLayout(file_tab)
    f_select_layout = QHBoxLayout()
    self.ipt_filepath = QLineEdit()
    self.ipt_filepath.setPlaceholderText(
        "请选择要传输的文件 (DSN、BRD、网表、PDF、压缩包)..."
    )
    self.btn_browse = QPushButton("浏览文件...")
    self.btn_send_file = QPushButton("🚀 开始发送文件")
    self.btn_send_file.setStyleSheet("background-color: #388A34;")

    self.btn_abort_file = QPushButton("⏹ 终止传输")
    self.btn_abort_file.setStyleSheet("background-color: #E51400;")
    self.btn_abort_file.setEnabled(False)

    f_select_layout.addWidget(self.ipt_filepath)
    f_select_layout.addWidget(self.btn_browse)
    f_select_layout.addWidget(self.btn_send_file)
    f_select_layout.addWidget(self.btn_abort_file)
    file_layout.addLayout(f_select_layout)

    file_layout.addWidget(QLabel("双端分片确认传输进度 (4KB 流水线弹性分片):"))
    self.progress_file = QProgressBar()
    self.progress_file.setValue(0)
    file_layout.addWidget(self.progress_file)

    btn_open_recv = QPushButton("📂 打开接收文件目录 (./received_files)")
    btn_open_recv.clicked.connect(
        lambda: os.startfile(self.worker.default_recv_dir)
        if sys.platform == "win32"
        else None
    )
    file_layout.addWidget(btn_open_recv)
    file_layout.addStretch()
    self.tabs.addTab(file_tab, "📁 大文件双向快传")

    # Tab 3: EDA 自动化
    eda_tab = QWidget()
    eda_layout = QVBoxLayout(eda_tab)
    eda_ctrl = QHBoxLayout()

    eda_ctrl.addWidget(QLabel("目标版本:"))
    self.combo_eda_ver = QComboBox()
    self.combo_eda_ver.addItem("自动匹配 (Auto)", "auto")
    for v in ["17.2", "17.4", "23.1", "22.1", "24.1", "16.6"]:
      self.combo_eda_ver.addItem(f"SPB {v}", v)
    eda_ctrl.addWidget(self.combo_eda_ver)

    self.btn_detect_eda_vers = QPushButton("🔍 探测对端版本")
    self.btn_detect_eda_vers.setStyleSheet("background-color: #007ACC;")
    eda_ctrl.addWidget(self.btn_detect_eda_vers)

    self.btn_test_orcad = QPushButton("📐 打开原理图")
    self.btn_test_orcad.setStyleSheet("background-color: #2E7D32;")

    self.btn_test_allegro = QPushButton("⚡ 打开PCB（Allegro）")
    self.btn_test_allegro.setStyleSheet("background-color: #6A1B9A;")

    self.btn_close_orcad = QPushButton("关闭原理图Capture")
    self.btn_close_orcad.setStyleSheet("background-color: #8B3A3A;")
    self.btn_close_allegro = QPushButton("关闭PCB（Allegro）")
    self.btn_close_allegro.setStyleSheet("background-color: #8B3A3A;")

    self.btn_load_eda = QPushButton("📂 加载本地脚本...")
    self.btn_exec_eda = QPushButton("▶ 立即执行 (F5)")
    self.btn_exec_eda.setStyleSheet("background-color: #0E639C;")
    self.btn_abort_eda = QPushButton("⏹ 强杀任务")
    self.btn_abort_eda.setStyleSheet("background-color: #C62828;")

    eda_actions = QHBoxLayout()
    eda_actions.addWidget(self.btn_test_orcad)
    eda_actions.addWidget(self.btn_test_allegro)
    eda_actions.addWidget(self.btn_close_orcad)
    eda_actions.addWidget(self.btn_close_allegro)
    eda_actions.addWidget(self.btn_load_eda)
    eda_actions.addWidget(self.btn_exec_eda)
    eda_actions.addWidget(self.btn_abort_eda)
    eda_actions.addStretch()

    self.txt_eda_editor = QTextEdit()
    self.txt_eda_editor.setPlaceholderText(
        "OrCAD Tcl / Allegro SKILL 代码编辑区..."
    )

    eda_layout.addLayout(eda_ctrl)
    eda_layout.addLayout(eda_actions)
    eda_layout.addWidget(self.txt_eda_editor)
    self.tabs.addTab(eda_tab, "★ EDA 自动化执行")

    # Tab 4: 即时消息
    chat_tab = QWidget()
    chat_layout = QVBoxLayout(chat_tab)
    self.txt_chat = QTextEdit()
    self.txt_chat.setReadOnly(True)
    c_input = QHBoxLayout()
    self.ipt_chat = QLineEdit()
    self.ipt_chat.setPlaceholderText("输入消息按回车...")
    self.btn_send_chat = QPushButton("发送")
    c_input.addWidget(self.ipt_chat)
    c_input.addWidget(self.btn_send_chat)
    chat_layout.addWidget(self.txt_chat)
    chat_layout.addLayout(c_input)
    self.tabs.addTab(chat_tab, "💬 双机即时消息")

    # Tab 5: unified local MCP Gateway management
    gateway_tab = QWidget()
    gateway_tab_shell_layout = QVBoxLayout(gateway_tab)
    gateway_tab_shell_layout.setContentsMargins(8, 8, 8, 8)
    gateway_tab_shell_layout.setSpacing(8)

    # Fixed global controls stay outside the scroll area.
    gateway_top_bar = QHBoxLayout()
    self.chk_gateway_enabled = QCheckBox("启用本机 MCP Gateway")
    self.chk_gateway_enabled.setStyleSheet("font-weight: bold;")
    gateway_top_bar.addWidget(self.chk_gateway_enabled)

    self.gateway_workspace_status_group = QGroupBox("Worker Workspace · 只读观测")
    workspace_status_layout = QVBoxLayout(self.gateway_workspace_status_group)
    workspace_status_layout.setContentsMargins(8, 4, 8, 4)
    self.lbl_gateway_workspace_status = QLabel("本机 Worker Workspace：检查中")
    self.lbl_gateway_workspace_status.setToolTip(
        "只显示活动状态与数量；不显示路径或 Agent 身份，也不提供手工放行、关闭或清理入口。"
    )
    workspace_status_layout.addWidget(self.lbl_gateway_workspace_status)
    gateway_top_bar.addWidget(self.gateway_workspace_status_group, stretch=1)

    self.lbl_gateway_unsaved_status = QLabel("已保存")
    self.lbl_gateway_unsaved_status.setMinimumWidth(150)
    gateway_top_bar.addWidget(self.lbl_gateway_unsaved_status)
    self.btn_gateway_refresh = QPushButton("刷新")
    self.btn_gateway_save = QPushButton("保存设置")
    self.btn_gateway_save.setStyleSheet("background-color: #0E639C; font-weight: bold;")
    gateway_top_bar.addWidget(self.btn_gateway_refresh)
    gateway_top_bar.addWidget(self.btn_gateway_save)
    gateway_tab_shell_layout.addLayout(gateway_top_bar)

    # The selected Agent is shared by all three management sections.
    gateway_agent_row = QHBoxLayout()
    gateway_agent_row.addWidget(QLabel("当前 Agent:"))
    self.cmb_gateway_agent = QComboBox()
    self.cmb_gateway_agent.setMinimumWidth(260)
    gateway_agent_row.addWidget(self.cmb_gateway_agent)
    self.chk_gateway_only_ready = QCheckBox("仅显示已安装/已配置")
    self.chk_gateway_only_ready.setToolTip(
        "勾选后隐藏未安装且未配置的预设；已配置策略或存在凭据的 Agent（含自定义）始终保留显示。"
    )
    gateway_agent_row.addWidget(self.chk_gateway_only_ready)
    self.ipt_gateway_custom_agent_id = QLineEdit()
    self.ipt_gateway_custom_agent_id.setPlaceholderText("输入自定义 Agent ID（2–64 位）")
    self.ipt_gateway_custom_agent_id.setMaximumWidth(250)
    self.ipt_gateway_custom_agent_id.setVisible(False)
    gateway_agent_row.addWidget(self.ipt_gateway_custom_agent_id)
    self.lbl_gateway_selected_agent_summary = QLabel("")
    gateway_agent_row.addWidget(self.lbl_gateway_selected_agent_summary, stretch=1)
    gateway_tab_shell_layout.addLayout(gateway_agent_row)
    self._rebuild_gateway_agent_combo()

    self.gateway_sections_splitter = QSplitter(Qt.Orientation.Vertical, gateway_tab)
    self.gateway_sections_splitter.setChildrenCollapsible(False)
    self.gateway_sections_splitter.setHandleWidth(6)

    def _wrap_gateway_group(group: QGroupBox, body: QWidget, *, min_height: int = 80) -> QScrollArea:
      group_layout = QVBoxLayout(group)
      group_layout.setContentsMargins(6, 6, 6, 6)
      pane = QScrollArea()
      pane.setWidgetResizable(True)
      pane.setFrameShape(QFrame.Shape.NoFrame)
      pane.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
      pane.setMinimumWidth(0)
      pane.setMinimumHeight(max(36, min_height - 28))
      pane.setWidget(body)
      group_layout.addWidget(pane)
      group.setMinimumWidth(0)
      group.setMinimumHeight(min_height)
      return pane

    gateway_tab.setMinimumWidth(0)
    gateway_tab_shell_layout.addWidget(self.gateway_sections_splitter, stretch=1)

    # 01 · One Agent's access policy and credential lifecycle.
    self.gateway_credential_group = QGroupBox("01 · Agent 接入与凭据")
    credential_body = QWidget()
    credential_layout = QVBoxLayout(credential_body)
    credential_layout.setContentsMargins(2, 2, 2, 2)
    credential_row = QHBoxLayout()
    self.chk_gateway_agent_enabled = QCheckBox("允许当前 Agent 接入 Gateway")
    credential_row.addWidget(self.chk_gateway_agent_enabled)
    self.lbl_gateway_agent_credential = QLabel("本机 Credential Manager：检查中；服务端活动 Token：检查中")
    self.lbl_gateway_agent_credential.setWordWrap(True)
    self.lbl_gateway_agent_credential.setMinimumWidth(0)
    credential_row.addWidget(self.lbl_gateway_agent_credential, stretch=1)
    credential_layout.addLayout(credential_row)

    credential_actions = QHBoxLayout()
    self.lbl_gateway_token_summary = QLabel("活动 Token：尚未读取")
    self.lbl_gateway_token_summary.setWordWrap(True)
    self.lbl_gateway_token_summary.setMinimumWidth(0)
    credential_actions.addWidget(self.lbl_gateway_token_summary, stretch=1)
    self.btn_gateway_provision = QPushButton("Provision（基础只读）")
    self.btn_gateway_revoke = QPushButton("Revoke 全部凭据")
    credential_actions.addWidget(self.btn_gateway_provision)
    credential_actions.addWidget(self.btn_gateway_revoke)
    credential_layout.addLayout(credential_actions)
    self.lbl_gateway_credential_note = QLabel(
        "Provision 创建当前 Agent 的 90 天凭据并写入 Windows Credential Manager；"
        "不会显示 Secret。Revoke 会先关闭该 Agent 的持久化策略，再撤销服务端凭据并清理本机条目。"
    )
    self.lbl_gateway_credential_note.setWordWrap(True)
    self.lbl_gateway_credential_note.setMinimumWidth(0)
    credential_layout.addWidget(self.lbl_gateway_credential_note)
    credential_layout.addStretch()
    credential_scroll = _wrap_gateway_group(self.gateway_credential_group, credential_body)
    self.gateway_scroll = credential_scroll
    self.gateway_sections_splitter.addWidget(self.gateway_credential_group)

    # 02 · Scope profiles update the selected existing token in place.
    self.gateway_authorization_group = QGroupBox("02 · Scope 权限管理")
    authorization_body = QWidget()
    authorization_layout = QVBoxLayout(authorization_body)
    authorization_layout.setContentsMargins(2, 2, 2, 2)
    token_row = QHBoxLayout()
    token_row.addWidget(QLabel("活动 Token:"))
    self.lbl_gateway_scope_token_single = QLabel("无活动 Token")
    self.lbl_gateway_scope_token_single.setWordWrap(True)
    self.lbl_gateway_scope_token_single.setMinimumWidth(0)
    self.lbl_gateway_scope_token_single.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    token_row.addWidget(self.lbl_gateway_scope_token_single, stretch=1)
    self.cmb_gateway_scope_token = QComboBox()
    self.cmb_gateway_scope_token.setMinimumContentsLength(20)
    self.cmb_gateway_scope_token.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    )
    self.cmb_gateway_scope_token.setVisible(False)
    token_row.addWidget(self.cmb_gateway_scope_token, stretch=1)
    self.btn_gateway_authorization_refresh = QPushButton("刷新 Token")
    token_row.addWidget(self.btn_gateway_authorization_refresh)
    authorization_layout.addLayout(token_row)

    profile_row = QHBoxLayout()
    profile_row.addWidget(QLabel("授权档位:"))
    self.cmb_gateway_scope_profile = QComboBox()
    self.cmb_gateway_scope_profile.addItem("选择目标档位…", "__current__")
    for display_name, profile_id, _scopes in GATEWAY_SCOPE_PROFILES:
      self.cmb_gateway_scope_profile.addItem(display_name, profile_id)
    profile_row.addWidget(self.cmb_gateway_scope_profile, stretch=1)
    self.btn_gateway_apply_scope_profile = QPushButton("应用授权")
    profile_row.addWidget(self.btn_gateway_apply_scope_profile)
    authorization_layout.addLayout(profile_row)

    self.lbl_gateway_current_scopes = QLabel("当前生效 Scopes：尚未读取")
    self.lbl_gateway_current_scopes.setWordWrap(True)
    self.lbl_gateway_current_scopes.setMinimumWidth(0)
    self.lbl_gateway_current_scopes.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    authorization_layout.addWidget(self.lbl_gateway_current_scopes)
    self.lbl_gateway_scope_preview = QLabel("权限差异：请选择活动 Token 和目标档位")
    self.lbl_gateway_scope_preview.setWordWrap(True)
    self.lbl_gateway_scope_preview.setMinimumWidth(0)
    self.lbl_gateway_scope_preview.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    authorization_layout.addWidget(self.lbl_gateway_scope_preview)
    self.lbl_gateway_authorization_status = QLabel("Token Scope 更新原地生效；无需重启 MCP STDIO。")
    self.lbl_gateway_authorization_status.setWordWrap(True)
    self.lbl_gateway_authorization_status.setMinimumWidth(0)
    authorization_layout.addWidget(self.lbl_gateway_authorization_status)
    authorization_note = QLabel(
        "基础只读包含 fs.workspace.open（允许 Workspace 会话打开/关闭），并非零生命周期操作。"
        "不授予 api.admin、通配符或 fs.delete_recursive；eda.execute 仍受 "
        "AIRBRIDGE_ENABLE_EDA_EXECUTE 服务端开关约束。下一次 HTTP 请求即时采用新 Scope。"
    )
    authorization_note.setWordWrap(True)
    authorization_note.setMinimumWidth(0)
    authorization_note.setStyleSheet("color: #A8A8A8;")
    authorization_layout.addWidget(authorization_note)
    authorization_layout.addStretch()
    self.gateway_authorization_scroll = _wrap_gateway_group(
        self.gateway_authorization_group, authorization_body
    )
    self.gateway_sections_splitter.addWidget(self.gateway_authorization_group)

    # 03 · Built-in adapters are available only for the two implemented clients.
    self.gateway_client_group = QGroupBox("03 · MCP 客户端接入")
    client_body = QWidget()
    client_layout = QVBoxLayout(client_body)
    client_layout.setContentsMargins(2, 2, 2, 2)
    self.gateway_client_stack = _AutoHeightStackedWidget()

    self.gateway_builtin_adapter_stack = _AutoHeightStackedWidget()
    antigravity_adapter_group = QGroupBox("Antigravity App / IDE · 内置 Adapter")
    antigravity_adapter_layout = QVBoxLayout(antigravity_adapter_group)
    self.lbl_gateway_antigravity_adapter_path = QLabel("")
    self.lbl_gateway_antigravity_adapter_path.setWordWrap(True)
    self.lbl_gateway_antigravity_adapter_path.setMinimumWidth(0)
    self.lbl_gateway_antigravity_adapter_status = QLabel("配置状态：检查中")
    self.lbl_gateway_antigravity_adapter_status.setWordWrap(True)
    self.lbl_gateway_antigravity_adapter_status.setMinimumWidth(0)
    self.btn_gateway_antigravity_install = QPushButton("安装 / 更新")
    self.btn_gateway_antigravity_remove = QPushButton("移除 Adapter")
    antigravity_adapter_buttons = QHBoxLayout()
    antigravity_adapter_buttons.addWidget(self.btn_gateway_antigravity_install)
    antigravity_adapter_buttons.addWidget(self.btn_gateway_antigravity_remove)
    antigravity_adapter_buttons.addStretch()
    antigravity_adapter_layout.addWidget(self.lbl_gateway_antigravity_adapter_path)
    antigravity_adapter_layout.addWidget(self.lbl_gateway_antigravity_adapter_status)
    antigravity_adapter_layout.addLayout(antigravity_adapter_buttons)
    antigravity_adapter_layout.addStretch()
    self.gateway_builtin_adapter_stack.addWidget(antigravity_adapter_group)

    opencode_adapter_group = QGroupBox("OpenCode Desktop / CLI · 内置 Adapter")
    opencode_adapter_layout = QVBoxLayout(opencode_adapter_group)
    self.lbl_gateway_opencode_adapter_path = QLabel("")
    self.lbl_gateway_opencode_adapter_path.setWordWrap(True)
    self.lbl_gateway_opencode_adapter_path.setMinimumWidth(0)
    self.lbl_gateway_opencode_adapter_status = QLabel("配置状态：检查中")
    self.lbl_gateway_opencode_adapter_status.setWordWrap(True)
    self.lbl_gateway_opencode_adapter_status.setMinimumWidth(0)
    self.btn_gateway_opencode_install = QPushButton("安装 / 更新")
    self.btn_gateway_opencode_remove = QPushButton("移除 Adapter")
    opencode_adapter_buttons = QHBoxLayout()
    opencode_adapter_buttons.addWidget(self.btn_gateway_opencode_install)
    opencode_adapter_buttons.addWidget(self.btn_gateway_opencode_remove)
    opencode_adapter_buttons.addStretch()
    opencode_adapter_layout.addWidget(self.lbl_gateway_opencode_adapter_path)
    opencode_adapter_layout.addWidget(self.lbl_gateway_opencode_adapter_status)
    opencode_adapter_layout.addLayout(opencode_adapter_buttons)
    opencode_adapter_layout.addStretch()
    self.gateway_builtin_adapter_stack.addWidget(opencode_adapter_group)
    self.gateway_client_stack.addWidget(self.gateway_builtin_adapter_stack)

    manual_client_panel = QWidget()
    manual_layout = QVBoxLayout(manual_client_panel)
    manual_layout.setContentsMargins(2, 2, 2, 2)
    self.lbl_gateway_manual_client_title = QLabel("通用 STDIO 接入")
    self.lbl_gateway_manual_client_title.setStyleSheet("font-weight: bold;")
    self.lbl_gateway_manual_client_instructions = QLabel("")
    self.lbl_gateway_manual_client_instructions.setWordWrap(True)
    self.lbl_gateway_manual_client_instructions.setMinimumWidth(0)
    self.lbl_gateway_manual_client_instructions.setSizePolicy(
        QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred
    )
    self.lbl_gateway_manual_client_instructions.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    manual_layout.addWidget(self.lbl_gateway_manual_client_title)
    manual_layout.addWidget(self.lbl_gateway_manual_client_instructions)
    manual_buttons = QHBoxLayout()
    self.btn_gateway_copy_json = QPushButton("复制 JSON 配置")
    self.btn_gateway_copy_toml = QPushButton("复制 TOML 配置")
    self.btn_gateway_copy_cli = QPushButton("复制 CLI 命令")
    self.btn_gateway_ai_prompt = QPushButton("AI 自配置提示词…")
    manual_buttons.addWidget(self.btn_gateway_copy_json)
    manual_buttons.addWidget(self.btn_gateway_copy_toml)
    manual_buttons.addWidget(self.btn_gateway_copy_cli)
    manual_buttons.addWidget(self.btn_gateway_ai_prompt)
    manual_buttons.addStretch()
    manual_layout.addLayout(manual_buttons)
    manual_layout.addStretch()
    self.gateway_client_stack.addWidget(manual_client_panel)

    if not self.gateway_adapter_actions_enabled:
      adapter_note = QLabel(
          "客户端配置写入仅在正式安装的 AirBridge.exe 中启用；源码运行模式只显示状态，不修改客户端配置。"
      )
      adapter_note.setWordWrap(True)
      adapter_note.setMinimumWidth(0)
      client_layout.addWidget(adapter_note)
    client_layout.addWidget(self.gateway_client_stack)
    client_layout.addStretch()
    self.gateway_client_scroll = _wrap_gateway_group(self.gateway_client_group, client_body)
    self._gateway_last_client_panel_agent_id: Optional[str] = None
    self.gateway_sections_splitter.addWidget(self.gateway_client_group)
    gateway_policy_note = QLabel(
        "Gateway 策略仅保存当前 Windows 用户的本机 MCP STDIO 接入状态；不创建网络监听器，也不影响 A/B 串口通信。"
    )
    gateway_policy_note.setWordWrap(True)
    gateway_policy_note.setMinimumWidth(0)
    gateway_tab_shell_layout.addWidget(gateway_policy_note)
    self.lbl_gateway_policy_status = QLabel("")
    self.lbl_gateway_policy_status.setWordWrap(True)
    self.lbl_gateway_policy_status.setMinimumWidth(0)
    gateway_tab_shell_layout.addWidget(self.lbl_gateway_policy_status)
    self.gateway_sections_splitter.setStretchFactor(0, 1)
    self.gateway_sections_splitter.setStretchFactor(1, 2)
    self.gateway_sections_splitter.setStretchFactor(2, 2)
    self.gateway_sections_splitter.setSizes([145, 220, 180])

    # Compatibility aliases for existing in-module callers/tests; these point
    # at the current selected-Agent controls, not separate hard-coded agents.
    self.chk_gateway_antigravity = self.chk_gateway_agent_enabled
    self.chk_gateway_opencode = self.chk_gateway_agent_enabled
    self.lbl_gateway_antigravity_credential = self.lbl_gateway_agent_credential
    self.lbl_gateway_opencode_credential = self.lbl_gateway_agent_credential
    self.btn_gateway_antigravity_provision = self.btn_gateway_provision
    self.btn_gateway_opencode_provision = self.btn_gateway_provision
    self.btn_gateway_antigravity_revoke = self.btn_gateway_revoke
    self.btn_gateway_opencode_revoke = self.btn_gateway_revoke

    self._gateway_workspace_status_timer = QTimer(self)
    self._gateway_workspace_status_timer.setInterval(2000)
    self._gateway_workspace_status_timer.timeout.connect(self.refresh_local_workspace_status)
    self._gateway_workspace_status_timer.start()

    self.tabs.addTab(gateway_tab, "MCP Gateway")
    self.refresh_gateway_settings(discard_drafts=True)

    # 3. 底部控制台（支持通过垂直分隔条由鼠标拖动调整上下区域大小）
    console_group = QGroupBox("控制台输出")
    console_layout = QVBoxLayout(console_group)
    console_top_bar = QHBoxLayout()
    console_top_bar.addStretch()
    self.btn_clear_console = QPushButton("🧹 清空控制台")
    self.btn_clear_console.setStyleSheet(
        "background-color: #333333; color: #BBBBBB; padding: 3px 12px;"
        " font-size: 11px;"
    )
    console_top_bar.addWidget(self.btn_clear_console)
    console_layout.addLayout(console_top_bar)

    self.txt_console = QTextEdit()
    self.txt_console.setReadOnly(True)
    console_layout.addWidget(self.txt_console)

    self.tabs.setMinimumHeight(180)
    console_group.setMinimumHeight(70)
    self.main_splitter = QSplitter(Qt.Orientation.Vertical)
    self.main_splitter.setChildrenCollapsible(False)
    self.main_splitter.setHandleWidth(6)
    self.main_splitter.addWidget(self.tabs)
    self.main_splitter.addWidget(console_group)
    self.main_splitter.setStretchFactor(0, 2)
    self.main_splitter.setStretchFactor(1, 1)
    self.main_splitter.setSizes([520, 220])
    main_layout.addWidget(self.main_splitter, stretch=1)

  def bind_events(self):
    self.btn_refresh.clicked.connect(self.scan_ports)
    self.btn_connect.clicked.connect(self.toggle_connect)
    self.btn_send_chat.clicked.connect(self.send_chat_msg)
    self.ipt_chat.returnPressed.connect(self.send_chat_msg)
    self.btn_clear_console.clicked.connect(self.txt_console.clear)
    self.btn_gateway_refresh.clicked.connect(self._confirm_refresh_gateway_settings)
    self.btn_gateway_save.clicked.connect(self.save_gateway_settings)
    self.chk_gateway_enabled.stateChanged.connect(self._on_gateway_global_enabled_changed)
    self.chk_gateway_agent_enabled.stateChanged.connect(self._on_gateway_agent_enabled_changed)
    self.cmb_gateway_agent.currentIndexChanged.connect(self._on_gateway_agent_selection_changed)
    self.chk_gateway_only_ready.toggled.connect(lambda _checked: self._rebuild_gateway_agent_combo())
    self.ipt_gateway_custom_agent_id.textChanged.connect(self._on_gateway_custom_agent_id_changed)
    self.btn_gateway_copy_json.clicked.connect(lambda: self._copy_manual_stdio_snippet("json"))
    self.btn_gateway_copy_toml.clicked.connect(lambda: self._copy_manual_stdio_snippet("toml"))
    self.btn_gateway_copy_cli.clicked.connect(lambda: self._copy_manual_stdio_snippet("cli"))
    self.btn_gateway_ai_prompt.clicked.connect(self._show_gateway_ai_prompt_dialog)
    self.cmb_gateway_scope_token.currentIndexChanged.connect(self._on_gateway_scope_token_changed)
    self.cmb_gateway_scope_profile.currentIndexChanged.connect(self._on_gateway_scope_profile_changed)
    self.btn_gateway_authorization_refresh.clicked.connect(self.refresh_gateway_authorization_controls)
    self.btn_gateway_apply_scope_profile.clicked.connect(self.apply_gateway_scope_profile)
    self.btn_gateway_provision.clicked.connect(lambda: self.provision_gateway_agent(self._selected_gateway_agent_id()))
    self.btn_gateway_revoke.clicked.connect(lambda: self.revoke_gateway_agent(self._selected_gateway_agent_id()))
    self.btn_gateway_antigravity_install.clicked.connect(lambda: self.install_gateway_adapter("antigravity"))
    self.btn_gateway_antigravity_remove.clicked.connect(lambda: self.remove_gateway_adapter("antigravity"))
    self.btn_gateway_opencode_install.clicked.connect(lambda: self.install_gateway_adapter("opencode"))
    self.btn_gateway_opencode_remove.clicked.connect(lambda: self.remove_gateway_adapter("opencode"))

    self.btn_detect_eda_vers.clicked.connect(self.detect_remote_eda_versions)
    self.btn_test_orcad.clicked.connect(self.trigger_builtin_orcad_test)
    self.btn_test_allegro.clicked.connect(self.trigger_builtin_allegro_test)
    self.btn_close_orcad.clicked.connect(self.trigger_close_orcad)
    self.btn_close_allegro.clicked.connect(self.trigger_close_allegro)
    self.btn_load_eda.clicked.connect(self.load_eda_file)
    self.btn_exec_eda.clicked.connect(self.run_eda_script)
    self.btn_abort_eda.clicked.connect(
        lambda: self.worker.send_frame(FrameType.EDA_FORCE_KILL, b"")
    )

    self.btn_browse.clicked.connect(self.browse_file)
    self.btn_send_file.clicked.connect(self.trigger_send_file)
    self.btn_abort_file.clicked.connect(self.trigger_abort_file)

    # RFS 事件
    self.btn_rfs_go.clicked.connect(self.rfs_navigate)
    self.btn_rfs_refresh.clicked.connect(self.rfs_navigate)
    self.btn_rfs_up.clicked.connect(self.rfs_up_level)
    self.btn_rfs_drives.clicked.connect(self.rfs_scan_drives)
    self.btn_rfs_mkdir.clicked.connect(self.rfs_create_dir)
    self.btn_rfs_read.clicked.connect(self.rfs_view_file)
    self.btn_rfs_del.clicked.connect(self.rfs_delete_selected)
    self.btn_rfs_download.clicked.connect(self.rfs_download_selected)
    self.btn_rfs_upload.clicked.connect(self.rfs_upload_to_current)
    self.table_rfs.cellDoubleClicked.connect(self.rfs_on_double_click)

    # 信号
    self.signals.sig_connected.connect(self.on_serial_connected)
    self.signals.sig_rx_log.connect(self.append_log)
    self.signals.sig_eda_log.connect(lambda l: self.append_log("REMOTE", l))
    self.signals.sig_tx_activity.connect(self.flash_tx)
    self.signals.sig_rx_activity.connect(self.flash_rx)
    self.signals.sig_file_progress.connect(self.update_file_progress)
    self.signals.sig_file_done.connect(self.on_file_complete)
    self.signals.sig_file_aborted.connect(self.on_file_aborted)
    self.signals.sig_fs_response.connect(self.on_rfs_response_arrived)

  def _selected_gateway_agent_id(self) -> str:
    selected = self.cmb_gateway_agent.currentData()
    if selected == "__custom__":
      candidate = self.ipt_gateway_custom_agent_id.text().strip().lower()
    else:
      candidate = str(selected or "").strip().lower()
    return candidate if _GATEWAY_AGENT_ID_PATTERN.fullmatch(candidate) else ""

  @staticmethod
  def _gateway_agent_display_name(agent_id: str) -> str:
    return next((name for name, value in GATEWAY_AGENT_PRESETS if value == agent_id), agent_id)

  def _gateway_policy_is_dirty(self) -> bool:
    draft_ids = set(self._gateway_draft_agents)
    persisted_ids = set(self._gateway_persisted_agents)
    agents_equal = all(
        bool(self._gateway_draft_agents.get(agent_id, False))
        == bool(self._gateway_persisted_agents.get(agent_id, False))
        for agent_id in draft_ids | persisted_ids
    )
    return (
        bool(self._gateway_draft_enabled) != bool(self._gateway_persisted_enabled)
        or not agents_equal
    )

  def _gateway_target_has_unsaved_policy(self, agent_id: str) -> bool:
    return (
        bool(self._gateway_draft_enabled) != bool(self._gateway_persisted_enabled)
        or bool(self._gateway_draft_agents.get(agent_id, False))
        != bool(self._gateway_persisted_agents.get(agent_id, False))
    )

  def _update_gateway_dirty_state(self):
    dirty = self._gateway_policy_is_dirty()
    self.lbl_gateway_unsaved_status.setText(
        "● 有未保存的开关修改" if dirty else "已保存"
    )
    self.lbl_gateway_unsaved_status.setStyleSheet(
        "color: #F0AD4E; font-weight: bold;" if dirty else "color: #6FBF73;"
    )
    self.btn_gateway_save.setEnabled(dirty or self._gateway_policy_invalid)
    self.chk_gateway_agent_enabled.setEnabled(bool(self._selected_gateway_agent_id()))
    self._update_selected_agent_summary()

  def _update_selected_agent_summary(self):
    agent_id = self._selected_gateway_agent_id()
    if not agent_id:
      self.lbl_gateway_selected_agent_summary.setText("Agent ID 无效；管理操作已禁用")
      return
    enabled = bool(self._gateway_draft_agents.get(agent_id, False))
    state = "草稿启用" if enabled else "草稿关闭"
    if self._gateway_persisted_agents.get(agent_id, False) != enabled:
      state += "（未保存）"
    self.lbl_gateway_selected_agent_summary.setText(state)

  def _on_gateway_global_enabled_changed(self, state):
    self._gateway_draft_enabled = bool(state)
    self._update_gateway_dirty_state()

  def _on_gateway_agent_enabled_changed(self, state):
    agent_id = self._selected_gateway_agent_id()
    if not agent_id:
      return
    if bool(state):
      self._gateway_draft_agents[agent_id] = True
    elif agent_id in self._gateway_persisted_agents:
      self._gateway_draft_agents[agent_id] = False
    else:
      self._gateway_draft_agents.pop(agent_id, None)
    self._update_gateway_dirty_state()

  def _on_gateway_custom_agent_id_changed(self, *_args):
    if self.cmb_gateway_agent.currentData() == "__custom__":
      self._refresh_selected_agent_controls()

  def _on_gateway_agent_selection_changed(self, *_args):
    custom = self.cmb_gateway_agent.currentData() == "__custom__"
    self.ipt_gateway_custom_agent_id.setVisible(custom)
    if custom:
      self.ipt_gateway_custom_agent_id.setFocus()
    self._refresh_selected_agent_controls()

  @staticmethod
  def _gateway_token_is_active(token: dict) -> bool:
    if not isinstance(token, dict) or not token.get("enabled"):
      return False
    expires_at = token.get("expires_at")
    if not expires_at:
      return True
    try:
      expires = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
      if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
      return expires > datetime.now(timezone.utc)
    except (TypeError, ValueError):
      return False

  def _gateway_active_tokens(self, agent_id: str) -> list[dict]:
    if not agent_id or self.gateway_security_store is None:
      return []
    rows = self.gateway_security_store.list_tokens(agent_id)
    return [
        item for item in rows
        if isinstance(item, dict)
        and item.get("agent_id") == agent_id
        and self._gateway_token_is_active(item)
        and isinstance(item.get("token_id"), str)
        and re.fullmatch(r"[0-9a-f]{32}", item.get("token_id"))
        and isinstance(item.get("scopes"), (list, tuple))
    ]

  def _gateway_selected_token(self):
    token_id = self.cmb_gateway_scope_token.currentData()
    if not isinstance(token_id, str) or not re.fullmatch(r"[0-9a-f]{32}", token_id):
      return None
    agent_id = self._selected_gateway_agent_id()
    if not agent_id or self.gateway_security_store is None:
      return None
    try:
      return next(
          (
              item for item in self._gateway_active_tokens(agent_id)
              if item.get("token_id") == token_id
          ),
          None,
      )
    except Exception:
      return None

  def _refresh_selected_agent_controls(self):
    agent_id = self._selected_gateway_agent_id()
    self.gateway_credential_group.setTitle(
        f"01 · Agent 接入与凭据 — {agent_id or '无效 Agent ID'}"
    )
    self.gateway_authorization_group.setTitle(
        f"02 · Scope 权限管理 — {agent_id or '无效 Agent ID'}"
    )
    self.chk_gateway_agent_enabled.blockSignals(True)
    self.chk_gateway_agent_enabled.setChecked(
        bool(self._gateway_draft_agents.get(agent_id, False)) if agent_id else False
    )
    self.chk_gateway_agent_enabled.blockSignals(False)
    self.chk_gateway_agent_enabled.setEnabled(bool(agent_id))
    self.btn_gateway_provision.setEnabled(False)
    self.btn_gateway_revoke.setEnabled(False)
    self.btn_gateway_apply_scope_profile.setEnabled(False)

    if not agent_id:
      self.lbl_gateway_agent_credential.setText("Agent ID 无效；凭据管理已 fail-closed。")
      self.lbl_gateway_token_summary.setText("活动 Token：不可用")
      self.lbl_gateway_authorization_status.setText(
          "Agent ID 无效：必须为 2–64 位小写字母、数字、点、下划线或连字符。"
      )
      self.lbl_gateway_current_scopes.setText("当前生效 Scopes：不可用")
      self.lbl_gateway_scope_preview.setText("权限差异：Agent ID 无效")
      self._refresh_gateway_client_panel()
      self._update_gateway_dirty_state()
      return

    self._update_gateway_dirty_state()
    self._refresh_gateway_credential_status(agent_id)
    self.refresh_gateway_authorization_controls()
    self._refresh_gateway_client_panel()

  def _refresh_gateway_credential_status(self, agent_id: str):
    if agent_id != self._selected_gateway_agent_id():
      return
    vault_present = self._gateway_agent_credential_present(agent_id)
    try:
      active_tokens = self._gateway_active_tokens(agent_id)
      registry_available = self.gateway_security_store is not None
    except Exception:
      active_tokens = []
      registry_available = False
    count_text = str(len(active_tokens)) if registry_available else "不可读取"
    vault_text = "已存在" if vault_present else "未配置"
    self.lbl_gateway_agent_credential.setText(
        f"本机 Credential Manager：{vault_text}；服务端活动 Token：{count_text}"
    )
    can_manage = (
        os.name == "nt"
        and registry_available
        and self.gateway_credential_store is not None
        and self.gateway_agent_admin is not None
    )
    self.btn_gateway_provision.setEnabled(can_manage and not active_tokens)
    self.btn_gateway_revoke.setEnabled(
        can_manage and (bool(active_tokens) or vault_present)
    )
    if active_tokens:
      selected = active_tokens[0]
      expiry = selected.get("expires_at") or "永不过期"
      self.lbl_gateway_token_summary.setText(
          f"Token {selected['token_id'][:12]}… · 到期 {expiry}"
      )
    elif registry_available:
      self.lbl_gateway_token_summary.setText("活动 Token：无")
    else:
      self.lbl_gateway_token_summary.setText("活动 Token：状态不可读取")

  def _gateway_agent_credential_present(self, agent_id: str) -> bool:
    if self.gateway_credential_store is None:
      return False
    try:
      # Presence-only inspection: never decode or materialize the credential blob.
      return bool(self.gateway_credential_store.exists(agent_id))
    except Exception:
      return False

  def _confirm_refresh_gateway_settings(self):
    if self._gateway_policy_is_dirty():
      answer = QMessageBox.question(
          self,
          "丢弃未保存修改？",
          "刷新将重新读取 gateway.json，并丢弃所有尚未保存的全局及 Agent 开关修改。是否继续？",
          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
          QMessageBox.StandardButton.No,
      )
      if answer != QMessageBox.StandardButton.Yes:
        return
    self.refresh_gateway_settings(discard_drafts=True)

  def refresh_gateway_settings(self, discard_drafts: bool = False):
    """Re-read persisted settings and non-secret metadata; drafts are never silently discarded."""
    if self._gateway_policy_is_dirty() and not discard_drafts:
      answer = QMessageBox.question(
          self,
          "丢弃未保存修改？",
          "重新读取真实策略将丢弃当前页面中的未保存开关修改。是否继续？",
          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
          QMessageBox.StandardButton.No,
      )
      if answer != QMessageBox.StandardButton.Yes:
        return
    try:
      enabled, agents = self.gateway_policy_store.read_snapshot()
      self._gateway_persisted_enabled = bool(enabled)
      self._gateway_persisted_agents = dict(agents)
      self._gateway_policy_agents = dict(agents)
      self._gateway_policy_invalid = False
      self.lbl_gateway_policy_status.setText(
          "策略已从当前 Windows 用户的 gateway.json 重新读取。"
          if self.gateway_policy_store.path is not None
          else "策略文件不可用；Gateway 保持 fail-closed。"
      )
    except (OSError, ValueError) as exc:
      self._gateway_persisted_enabled = False
      self._gateway_persisted_agents = {}
      self._gateway_policy_agents = {}
      self._gateway_policy_invalid = True
      self.lbl_gateway_policy_status.setText(
          f"Gateway 策略不可读取：{exc}。当前视为 OFF；保存修复前需要明确确认。"
      )

    self._gateway_draft_enabled = self._gateway_persisted_enabled
    self._gateway_draft_agents = dict(self._gateway_persisted_agents)
    self.chk_gateway_enabled.blockSignals(True)
    self.chk_gateway_enabled.setChecked(self._gateway_draft_enabled)
    self.chk_gateway_enabled.blockSignals(False)
    self._refresh_gateway_agent_discovery()
    self._rebuild_gateway_agent_combo()
    self._refresh_gateway_credential_status_for_selected()
    self._update_gateway_dirty_state()
    self.refresh_gateway_adapter_statuses()
    self._refresh_selected_agent_controls()
    self.refresh_local_workspace_status()
    if self.gateway_credential_store is None:
      self.lbl_gateway_policy_status.setText(
          self.lbl_gateway_policy_status.text() + " Windows Credential Manager 不可用，不能启用 Agent。"
      )
    if self.gateway_security_store is None:
      self.lbl_gateway_policy_status.setText(
          self.lbl_gateway_policy_status.text() + " Agent Security Registry 不可用；Provision / Revoke / Scope 操作已禁用。"
      )

  def _refresh_gateway_credential_status_for_selected(self):
    agent_id = self._selected_gateway_agent_id()
    if agent_id:
      self._refresh_gateway_credential_status(agent_id)

  def refresh_gateway_authorization_controls(self):
    if not hasattr(self, "cmb_gateway_scope_token"):
      return
    agent_id = self._selected_gateway_agent_id()
    self.cmb_gateway_scope_token.blockSignals(True)
    self.cmb_gateway_scope_token.clear()
    if not agent_id or self.gateway_security_store is None:
      self.cmb_gateway_scope_token.blockSignals(False)
      self.cmb_gateway_scope_token.setVisible(False)
      self.lbl_gateway_scope_token_single.setText(
          "不可读取" if agent_id else "Agent ID 无效"
      )
      self.lbl_gateway_scope_token_single.setVisible(True)
      self.lbl_gateway_current_scopes.setText("当前生效 Scopes：尚未读取")
      self.lbl_gateway_scope_preview.setText("权限差异：Registry 不可用或 Agent ID 无效")
      self.btn_gateway_apply_scope_profile.setEnabled(False)
      if agent_id:
        self.lbl_gateway_authorization_status.setText(
            "Agent Security Registry 不可用；Scope 管理已 fail-closed。"
        )
      return
    try:
      active_tokens = self._gateway_active_tokens(agent_id)
    except Exception as exc:
      self.cmb_gateway_scope_token.blockSignals(False)
      self.cmb_gateway_scope_token.setVisible(False)
      self.lbl_gateway_scope_token_single.setText("读取失败")
      self.lbl_gateway_scope_token_single.setVisible(True)
      self.lbl_gateway_authorization_status.setText(
          f"无法读取 {agent_id} 的 Token 元数据：{exc}；未执行权限变更。"
      )
      self.btn_gateway_apply_scope_profile.setEnabled(False)
      return
    active_tokens.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
    for token in active_tokens:
      token_id = token["token_id"]
      expiry = str(token.get("expires_at") or "永不过期")
      self.cmb_gateway_scope_token.addItem(f"{token_id[:12]}… · {expiry}", token_id)
    self.cmb_gateway_scope_token.blockSignals(False)
    multi_tokens = len(active_tokens) > 1
    self.cmb_gateway_scope_token.setVisible(multi_tokens)
    self.lbl_gateway_scope_token_single.setVisible(not multi_tokens)
    if not active_tokens:
      self.lbl_gateway_scope_token_single.setText("无活动 Token")
      self.lbl_gateway_token_summary.setText("活动 Token：无")
      self.lbl_gateway_current_scopes.setText("当前生效 Scopes：无活动 Token")
      self.lbl_gateway_scope_preview.setText("权限差异：Provision 后可选择授权档位")
      self.lbl_gateway_authorization_status.setText(
          f"{agent_id} 没有未过期的活动 Token；不会自动创建或轮换凭据。"
      )
      self.btn_gateway_apply_scope_profile.setEnabled(False)
      return
    selected_id = self.cmb_gateway_scope_token.currentData()
    token = next(
        (item for item in active_tokens if item.get("token_id") == selected_id),
        active_tokens[0],
    )
    if selected_id != token.get("token_id"):
      index = self.cmb_gateway_scope_token.findData(token["token_id"])
      if index >= 0:
        self.cmb_gateway_scope_token.setCurrentIndex(index)
    expiry = token.get("expires_at") or "永不过期"
    self.lbl_gateway_scope_token_single.setText(f"{token['token_id'][:12]}… · {expiry}")
    self.lbl_gateway_token_summary.setText(
        f"Token {token['token_id'][:12]}… · 到期 {expiry}"
    )
    self._display_gateway_token_scopes(token)

  def _display_gateway_token_scopes(self, token: dict):
    scopes = tuple(sorted(set(token.get("scopes") or [])))
    self.lbl_gateway_current_scopes.setText(
        f"当前生效 Scopes（Token {token['token_id'][:12]}…）："
        + ("、".join(scopes) if scopes else "（无有效 Scope）")
    )
    exact_profile = next(
        (
            profile_id for _name, profile_id, profile_scopes in GATEWAY_SCOPE_PROFILES
            if set(profile_scopes) == set(scopes)
        ),
        "__current__",
    )
    self.cmb_gateway_scope_profile.blockSignals(True)
    index = self.cmb_gateway_scope_profile.findData(exact_profile)
    self.cmb_gateway_scope_profile.setCurrentIndex(max(0, index))
    self.cmb_gateway_scope_profile.blockSignals(False)
    self._update_gateway_scope_preview()
    self.btn_gateway_apply_scope_profile.setEnabled(
        self.gateway_security_store is not None and len(GATEWAY_SCOPE_PROFILES) > 0
    )
    self.lbl_gateway_authorization_status.setText(
        "仅读取 Token 元数据，不读取 Credential Manager Secret；应用档位会原地更新所选 token_id。"
    )

  def _on_gateway_scope_token_changed(self, *_args):
    token = self._gateway_selected_token()
    if token is None:
      self.btn_gateway_apply_scope_profile.setEnabled(False)
      self.lbl_gateway_authorization_status.setText("所选 Token 已失效或不可读取，请刷新 Token 元数据。")
      return
    self._display_gateway_token_scopes(token)

  def _on_gateway_scope_profile_changed(self, *_args):
    self._update_gateway_scope_preview()

  def _update_gateway_scope_preview(self):
    token = self._gateway_selected_token()
    profile_id = self.cmb_gateway_scope_profile.currentData()
    if token is None:
      self.lbl_gateway_scope_preview.setText("权限差异：没有可用的活动 Token。")
      return
    current = set(token.get("scopes") or [])
    profiles = [
        (name, set(scopes), key)
        for name, key, scopes in GATEWAY_SCOPE_PROFILES
    ]
    if profile_id == "__current__":
      profile = min(
          profiles,
          key=lambda item: len(item[1] - current) + len(current - item[1]),
      )
      target_name, target, _target_id = profile
      heading = f"当前为自定义组合；最接近档位：{target_name}"
    else:
      profile = next((item for item in profiles if item[2] == profile_id), None)
      if profile is None:
        self.lbl_gateway_scope_preview.setText("权限差异：请选择一个目标档位。")
        return
      target_name, target, _target_id = profile
      heading = f"目标档位：{target_name}"
    missing = sorted(target - current)
    extra = sorted(current - target)
    if not missing and not extra:
      diff = "与目标档位完全一致，无权限差异。"
    else:
      diff = (
          "应用后将新增：" + ("、".join(missing) if missing else "无")
          + "；将移除：" + ("、".join(extra) if extra else "无")
      )
    self.lbl_gateway_scope_preview.setText(f"{heading}。{diff}")
    self.btn_gateway_apply_scope_profile.setEnabled(
        profile_id != "__current__" and self.gateway_security_store is not None
    )

  def apply_gateway_scope_profile(self):
    agent_id = self._selected_gateway_agent_id()
    token = self._gateway_selected_token()
    profile_id = self.cmb_gateway_scope_profile.currentData()
    profile = next(
        ((name, tuple(scopes)) for name, key, scopes in GATEWAY_SCOPE_PROFILES if key == profile_id),
        None,
    )
    if not agent_id or token is None or profile is None:
      self.lbl_gateway_authorization_status.setText(
          "未应用授权：请先选择合法 Agent、有效 Token 和明确的目标档位。"
      )
      return
    if self.gateway_security_store is None:
      self.lbl_gateway_authorization_status.setText("Agent Security Registry 不可用；未执行权限变更。")
      return
    profile_name, scopes = profile
    token_id = token["token_id"]
    answer = QMessageBox.question(
        self,
        "确认原地更新 Agent Scope",
        f"Agent：{agent_id}\nToken ID：{token_id}\n档位：{profile_name}\n"
        f"将把该活动 Token 的 Scope 原地替换为：\n"
        + "、".join(scopes)
        + "\n\n不创建新 Token、不轮换 Secret。下一次 HTTP 请求即时生效。是否继续？",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
      return
    try:
      result = self.gateway_security_store.update_token_scopes(token_id, list(scopes))
      if result.get("token_id") != token_id or result.get("agent_id") != agent_id:
        raise RuntimeError("Agent Security Registry returned a mismatched token identity")
      actual = next(
          (item for item in self._gateway_active_tokens(agent_id) if item.get("token_id") == token_id),
          None,
      )
      if actual is None or set(actual.get("scopes") or []) != set(scopes):
        raise RuntimeError("Scope 更新后回读值与目标档位不一致")
    except Exception as exc:
      self.lbl_gateway_authorization_status.setText(f"Scope 更新失败或回读不一致：{exc}")
      self.refresh_gateway_authorization_controls()
      return
    self.refresh_gateway_authorization_controls()
    self.lbl_gateway_authorization_status.setText(
        f"{agent_id} 的 Token {token_id[:12]}… 已原地更新为 {profile_name}；下一次 HTTP 请求即时生效，无需重启 STDIO。"
    )
    self.append_log("INFO", f"Agent {agent_id} token_id={token_id[:12]}… scopes updated in place")

  def refresh_local_workspace_status(self):
    label = getattr(self, "lbl_gateway_workspace_status", None)
    if label is None:
      return
    registry = getattr(getattr(self, "worker", None), "workspace_registry", None)
    if registry is None or not callable(getattr(registry, "active_count", None)):
      label.setText("本机 Worker Workspace：状态未知（Registry 不可用）")
      return
    try:
      count = registry.active_count()
      if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        raise ValueError("invalid active Workspace count")
    except Exception:
      label.setText("本机 Worker Workspace：状态未知（只读状态查询失败）")
      return
    state = "ACTIVE" if count else "IDLE"
    label.setText(f"{state} / {count}（只读）")

  def provision_gateway_agent(self, agent_id: str):
    agent_id = (agent_id or "").strip().lower()
    if not _GATEWAY_AGENT_ID_PATTERN.fullmatch(agent_id):
      self.lbl_gateway_authorization_status.setText("Agent ID 无效；未创建凭据。")
      return
    if self.gateway_security_store is None or self.gateway_agent_admin is None:
      QMessageBox.warning(self, "Provision 不可用", "Agent Security Registry 不可用；未创建凭据。")
      self._refresh_selected_agent_controls()
      return
    if self.gateway_credential_store is None or os.name != "nt":
      QMessageBox.warning(self, "Provision 不可用", "Provision 需要 Windows Credential Manager。")
      return
    try:
      active_tokens = self._gateway_active_tokens(agent_id)
    except Exception as exc:
      QMessageBox.warning(self, "Provision 不可用", f"无法核实现有 Token：{exc}")
      return
    if active_tokens:
      QMessageBox.information(self, "已有活动 Token", f"{agent_id} 已有活动 Token；为避免替换凭据，不会重复 Provision。")
      self._refresh_selected_agent_controls()
      return
    display = self._gateway_agent_display_name(agent_id)
    scopes = list(_GATEWAY_READ_SCOPES)
    answer = QMessageBox.question(
        self,
        f"Provision {display}",
        "将为该 Agent 创建 90 天服务端凭据并写入当前 Windows 用户 Credential Manager。\n"
        f"基础只读 Scope（{len(scopes)} 项）：\n"
        + "、".join(scopes)
        + "\n其中 fs.workspace.open 允许 Workspace 会话打开/关闭。\n"
        "Secret 不会显示，也不会写入 MCP 配置。是否继续？",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
      return
    try:
      from types import SimpleNamespace
      args = SimpleNamespace(
          agent_id=agent_id,
          scope=list(_GATEWAY_READ_SCOPES),
          label=f"{agent_id} local MCP",
          expires_days=90,
      )
      result = self.gateway_agent_admin._provision_agent(self.gateway_security_store, args)
      # Read both stores back; do not treat the command's return payload as durable state.
      tokens = self._gateway_active_tokens(agent_id)
      if not self._gateway_agent_credential_present(agent_id):
        raise RuntimeError("Credential Manager 未能确认新凭据存在")
      if not any(item.get("token_id") == result.get("token_id") for item in tokens):
        raise RuntimeError("服务端 Token 回读未找到刚创建的活动 Token")
    except Exception as exc:
      QMessageBox.warning(self, f"{display} Provision 失败", str(exc))
      self._refresh_selected_agent_controls()
      return
    self._refresh_gateway_agent_badges()
    self._refresh_selected_agent_controls()
    self.lbl_gateway_authorization_status.setText(
        f"{agent_id} 已创建基础只读 Token；实际权限已从 Agent Security Registry 回读。"
    )
    QMessageBox.information(
        self,
        f"{display} Provision 成功",
        f"Token ID：{result.get('token_id')}\n"
        "六项基础只读 Scope 已写入；Secret 只保存在 Credential Manager，未显示。"
    )

  def _persist_agent_disabled_for_immediate_operation(self, agent_id: str) -> tuple[bool, dict]:
    """Persist an Agent OFF state before Revoke or Adapter removal."""
    enabled, agents = self.gateway_policy_store.read_snapshot()
    agents = dict(agents)
    agents[agent_id] = False
    self.gateway_policy_store.write(enabled=enabled, agents=agents)
    actual_enabled, actual_agents = self.gateway_policy_store.read_snapshot()
    if actual_agents.get(agent_id, False):
      raise RuntimeError("gateway.json 回读仍显示 Agent 为 ON；已中止后续操作")
    self._gateway_persisted_enabled = bool(actual_enabled)
    self._gateway_persisted_agents = dict(actual_agents)
    self._gateway_policy_agents = dict(actual_agents)
    # Preserve unrelated draft edits while reflecting the mandatory OFF transition.
    self._gateway_draft_agents[agent_id] = False
    self._gateway_draft_enabled = bool(self.chk_gateway_enabled.isChecked())
    self._gateway_policy_invalid = False
    self.chk_gateway_enabled.blockSignals(True)
    self.chk_gateway_enabled.setChecked(self._gateway_draft_enabled)
    self.chk_gateway_enabled.blockSignals(False)
    self.chk_gateway_agent_enabled.blockSignals(True)
    if self._selected_gateway_agent_id() == agent_id:
      self.chk_gateway_agent_enabled.setChecked(False)
    self.chk_gateway_agent_enabled.blockSignals(False)
    self._refresh_gateway_agent_badges()
    self._update_gateway_dirty_state()
    return actual_enabled, actual_agents

  def revoke_gateway_agent(self, agent_id: str):
    agent_id = (agent_id or "").strip().lower()
    if not _GATEWAY_AGENT_ID_PATTERN.fullmatch(agent_id):
      self.lbl_gateway_authorization_status.setText("Agent ID 无效；未执行 Revoke。")
      return
    if self.gateway_security_store is None or not self.gateway_agent_admin:
      QMessageBox.warning(self, "Revoke 不可用", "Agent Security Registry 不可用。")
      return
    display = self._gateway_agent_display_name(agent_id)
    answer = QMessageBox.question(
        self,
        f"Revoke {display}",
        f"将先把 {agent_id} 的 gateway.json 策略持久化为 OFF；"
        "如有受 AirBridge 管理的内置 Adapter，将同步禁用；"
        "随后撤销该 Agent 的服务端活动凭据并清理对应 Credential Manager 条目。此操作不能撤销。是否继续？",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
      return
    try:
      gateway_enabled, agents = self._persist_agent_disabled_for_immediate_operation(agent_id)
    except Exception as exc:
      QMessageBox.critical(self, "无法安全撤销 Agent", f"Agent OFF 写入/回读失败；未执行凭据撤销。\n{exc}")
      return
    adapter_outcomes = self._sync_installed_gateway_adapters(gateway_enabled, agents, only_agent=agent_id)
    try:
      result, exit_code = self.gateway_agent_admin._revoke_agent(self.gateway_security_store, agent_id)
    except Exception as exc:
      QMessageBox.critical(
          self, f"{display} Revoke 失败",
          f"Agent 已持久化设为 OFF；服务端撤销未确认：{exc}",
      )
      self._refresh_selected_agent_controls()
      return
    actual_tokens = self._gateway_active_tokens(agent_id)
    vault_present = self._gateway_agent_credential_present(agent_id)
    cleanup = result.get("credential_cleanup", "unknown")
    detail = (
        f"服务端剩余活动 Token：{len(actual_tokens)}\n"
        f"Credential Manager：{'仍存在' if vault_present else '不存在'}\n"
        f"清理结果：{cleanup}"
    )
    if adapter_outcomes:
      detail += "\nAdapter： " + "; ".join(adapter_outcomes)
    if exit_code != 0 or cleanup == "failed" or actual_tokens or vault_present:
      QMessageBox.warning(self, f"{display} Revoke 部分完成", detail + "\nAgent 保持 OFF；请检查清理状态。")
    else:
      QMessageBox.information(self, f"{display} Revoke 完成", detail)
    self._refresh_gateway_agent_badges()
    self._refresh_selected_agent_controls()
    self.refresh_gateway_adapter_statuses()
    self.refresh_local_workspace_status()
    self._update_gateway_dirty_state()

  def _gateway_adapter_details(self, agent_id: str):
    if agent_id == "antigravity":
      return (
          self.gateway_antigravity_adapter, self.gateway_antigravity_config_path,
          self.lbl_gateway_antigravity_adapter_path, self.lbl_gateway_antigravity_adapter_status,
          self.btn_gateway_antigravity_install, self.btn_gateway_antigravity_remove,
      )
    if agent_id == "opencode":
      return (
          self.gateway_opencode_adapter, self.gateway_opencode_config_path,
          self.lbl_gateway_opencode_adapter_path, self.lbl_gateway_opencode_adapter_status,
          self.btn_gateway_opencode_install, self.btn_gateway_opencode_remove,
      )
    raise ValueError(f"Unsupported built-in Adapter Agent ID: {agent_id}")

  def _refresh_gateway_registry_agents(self):
    registry_agents: set[str] = set()
    store = getattr(self, "gateway_security_store", None)
    if store is not None:
      try:
        for token in store.list_tokens():
          if self._gateway_token_is_active(token):
            aid = str(token.get("agent_id") or "").strip().lower()
            if aid:
              registry_agents.add(aid)
      except Exception:
        pass
    self._gateway_known_registry_agents = registry_agents

  def _refresh_gateway_agent_badges(self):
    self._refresh_gateway_registry_agents()
    self._rebuild_gateway_agent_combo()

  def _refresh_gateway_agent_discovery(self):
    try:
      self._gateway_client_detections = self._detect_installed_clients_fn()
    except Exception:
      self._gateway_client_detections = {}
    self._refresh_gateway_registry_agents()

  def _gateway_agent_status_badge(self, agent_id: str) -> tuple[bool, str]:
    persisted = getattr(self, "_gateway_persisted_agents", {})
    has_policy = agent_id in persisted
    policy_on = bool(persisted.get(agent_id, False))
    has_token = agent_id in getattr(self, "_gateway_known_registry_agents", set())
    has_vault = self._gateway_agent_credential_present(agent_id)
    detection = getattr(self, "_gateway_client_detections", {}).get(agent_id)
    installed = bool(detection and detection.installed)

    if policy_on and has_token and has_vault:
      return True, " [已启用]"
    if has_policy or has_token or has_vault:
      return True, " [已配置·未启用]"
    if installed:
      return True, " [已安装]"
    return False, ""

  def _rebuild_gateway_agent_combo(self):
    if not hasattr(self, "cmb_gateway_agent"):
      return
    previous_data = self.cmb_gateway_agent.currentData()
    only_ready = bool(
        hasattr(self, "chk_gateway_only_ready") and self.chk_gateway_only_ready.isChecked()
    )
    preset_ids = [aid for _name, aid in GATEWAY_AGENT_PRESETS]
    extra_configured = sorted(
        (
            set(getattr(self, "_gateway_persisted_agents", {}).keys())
            | set(getattr(self, "_gateway_known_registry_agents", set()))
        )
        - set(preset_ids)
    )

    ready_items: list[tuple[str, str]] = []
    other_items: list[tuple[str, str]] = []
    for display_name, agent_id in GATEWAY_AGENT_PRESETS:
      is_ready, badge = self._gateway_agent_status_badge(agent_id)
      label = f"{display_name} ({agent_id}){badge}"
      if is_ready:
        ready_items.append((label, agent_id))
      else:
        other_items.append((label, agent_id))
    for agent_id in extra_configured:
      _is_ready, badge = self._gateway_agent_status_badge(agent_id)
      ready_items.append((f"{agent_id}{badge}", agent_id))

    self.cmb_gateway_agent.blockSignals(True)
    self.cmb_gateway_agent.clear()
    for label, agent_id in ready_items:
      self.cmb_gateway_agent.addItem(label, agent_id)
    if not only_ready and other_items:
      if ready_items:
        self.cmb_gateway_agent.insertSeparator(self.cmb_gateway_agent.count())
      for label, agent_id in other_items:
        self.cmb_gateway_agent.addItem(label, agent_id)
    self.cmb_gateway_agent.addItem("自定义 Agent ID…", "__custom__")

    if previous_data is not None:
      idx = self.cmb_gateway_agent.findData(previous_data)
      if idx >= 0:
        self.cmb_gateway_agent.setCurrentIndex(idx)
    self.cmb_gateway_agent.blockSignals(False)

  def _current_manual_stdio_snippets(self):
    agent_id = self._selected_gateway_agent_id()
    if not agent_id:
      return None
    exe_path = (
        str(self.gateway_adapter_executable)
        if getattr(self, "gateway_adapter_executable", None) is not None
        else None
    )
    return self._build_manual_stdio_snippets_fn(
        agent_id,
        exe_path,
        display_name=self._gateway_agent_display_name(agent_id),
    )

  def _copy_gateway_text(self, text: str, label: str):
    clipboard = QApplication.clipboard()
    if clipboard is not None:
      clipboard.setText(text)
    self.lbl_gateway_policy_status.setText(f"已将{label}复制到剪贴板。")

  def _copy_manual_stdio_snippet(self, kind: str):
    snippets = self._current_manual_stdio_snippets()
    if snippets is None:
      return
    if kind == "json":
      self._copy_gateway_text(snippets.json_snippet, "通用 JSON MCP 配置")
    elif kind == "toml" and snippets.toml_snippet:
      self._copy_gateway_text(snippets.toml_snippet, "TOML 配置")
    elif kind == "cli" and snippets.cli_command:
      self._copy_gateway_text(snippets.cli_command, "CLI 添加命令")

  def _show_gateway_ai_prompt_dialog(self):
    snippets = self._current_manual_stdio_snippets()
    if snippets is None:
      return
    dialog = QDialog(self)
    dialog.setWindowTitle("AI 自配置提示词")
    dialog.resize(620, 360)
    layout = QVBoxLayout(dialog)
    hint = QLabel("复制下方提示词粘贴到目标 AI 客户端对话中，由客户端自动完成 MCP STDIO 配置：")
    hint.setWordWrap(True)
    layout.addWidget(hint)
    editor = QTextEdit(dialog)
    editor.setReadOnly(True)
    editor.setPlainText(snippets.ai_prompt)
    layout.addWidget(editor)
    buttons = QDialogButtonBox(dialog)
    copy_btn = buttons.addButton("复制到剪贴板", QDialogButtonBox.ButtonRole.AcceptRole)
    close_btn = buttons.addButton("关闭", QDialogButtonBox.ButtonRole.RejectRole)
    copy_btn.clicked.connect(lambda: self._copy_gateway_text(snippets.ai_prompt, "AI 自配置提示词"))
    copy_btn.clicked.connect(dialog.accept)
    close_btn.clicked.connect(dialog.reject)
    layout.addWidget(buttons)
    dialog.exec()

  def _refresh_gateway_client_panel(self):
    agent_id = self._selected_gateway_agent_id()
    if agent_id != getattr(self, "_gateway_last_client_panel_agent_id", None):
      self._gateway_last_client_panel_agent_id = agent_id
      scroll = getattr(self, "gateway_client_scroll", None)
      if scroll is not None:
        scroll.verticalScrollBar().setValue(0)
        scroll.horizontalScrollBar().setValue(0)
    if agent_id in ("antigravity", "opencode"):
      self.gateway_client_stack.setCurrentIndex(0)
      self.gateway_builtin_adapter_stack.setCurrentIndex(0 if agent_id == "antigravity" else 1)
      return
    self.gateway_client_stack.setCurrentIndex(1)
    snippets = self._current_manual_stdio_snippets()
    if snippets is None:
      self.lbl_gateway_manual_client_title.setText("通用 STDIO 接入 · Agent ID 无效")
      self.lbl_gateway_manual_client_instructions.setText("请输入合法 Agent ID 后查看接入指引。")
      self.btn_gateway_copy_json.setEnabled(False)
      self.btn_gateway_copy_toml.setEnabled(False)
      self.btn_gateway_copy_cli.setEnabled(False)
      self.btn_gateway_ai_prompt.setEnabled(False)
      return
    self.lbl_gateway_manual_client_title.setText(f"{self._gateway_agent_display_name(agent_id)} · 手动 STDIO 接入")
    self.lbl_gateway_manual_client_instructions.setText(snippets.display_text)
    self.btn_gateway_copy_json.setEnabled(True)
    self.btn_gateway_copy_toml.setEnabled(bool(snippets.toml_snippet))
    self.btn_gateway_copy_cli.setEnabled(bool(snippets.cli_command))
    self.btn_gateway_ai_prompt.setEnabled(True)

  def refresh_gateway_adapter_statuses(self):
    """Inspect only the two supported current-user global client configurations."""
    for agent_id in ("antigravity", "opencode"):
      adapter, path, path_label, status_label, install_button, remove_button = (
          self._gateway_adapter_details(agent_id)
      )
      path_label.setText(f"当前用户全局配置：{path}")
      try:
        status = adapter.inspect(path, agent_id)
        migration_path = None
        if status.present and not status.owned:
          migration_path = adapter.inspect_migration_candidate(path, agent_id)
        if not status.present:
          status_text = "未安装"
        elif migration_path:
          status_text = (
              "检测到旧版 AirBridge STDIO Adapter；需确认迁移。"
              f"旧程序路径：{migration_path}"
          )
        elif not status.owned:
          status_text = "名称冲突：该条目不是可识别的 AirBridge 配置，未触碰"
        elif status.enabled is None:
          status_text = "AirBridge 条目存在，但 disabled 字段类型无效"
        elif status.enabled:
          status_text = "AirBridge Adapter 已安装且已启用"
        else:
          status_text = "AirBridge Adapter 已安装但已禁用"
        status_label.setText(f"配置状态：{status_text}")
        remove_button.setEnabled(
            self.gateway_adapter_actions_enabled and status.present and status.owned
        )
        install_button.setEnabled(
            self.gateway_adapter_actions_enabled
            and (not status.present or status.owned or bool(migration_path))
        )
      except Exception as exc:
        status_label.setText(f"配置状态：读取失败 / 配置无效（未修改）：{exc}")
        install_button.setEnabled(False)
        remove_button.setEnabled(False)
    self._refresh_gateway_client_panel()

  def _gateway_adapter_enabled_target(self, agent_id: str) -> bool:
    """Use only persisted policy and Credential Manager presence for Adapter enablement."""
    try:
      gateway_enabled, agents = self.gateway_policy_store.read_snapshot()
    except (OSError, ValueError):
      return False
    return (
        gateway_enabled
        and bool(agents.get(agent_id, False))
        and self._gateway_agent_credential_present(agent_id)
    )

  def install_gateway_adapter(self, agent_id: str):
    agent_id = (agent_id or "").strip().lower()
    if agent_id not in ("antigravity", "opencode"):
      self.lbl_gateway_policy_status.setText("该 Agent 没有内置 Adapter；请使用通用 STDIO 手动接入指引。")
      return
    if not self.gateway_adapter_actions_enabled:
      QMessageBox.information(
          self, "需要正式安装版本",
          "请在正式安装的 AirBridge.exe 中管理客户端配置；源码运行模式只显示状态，不修改客户端配置。",
      )
      return
    if self._gateway_target_has_unsaved_policy(agent_id):
      QMessageBox.warning(
          self, "存在未保存的策略修改",
          "全局 Gateway 开关或当前 Agent 的启用状态仍有未保存修改。请先点击顶部“保存设置”，再安装/更新 Adapter。",
      )
      return
    try:
      persisted_enabled, persisted_agents = self.gateway_policy_store.read_snapshot()
    except (OSError, ValueError) as exc:
      QMessageBox.warning(self, "Gateway 策略不可读取", f"未修改 Adapter。{exc}")
      return
    if persisted_enabled and persisted_agents.get(agent_id, False) and not self._gateway_agent_credential_present(agent_id):
      QMessageBox.warning(
          self, "Agent 凭据不可用",
          f"{agent_id} 的已保存策略为 ON，但 Credential Manager 中没有对应凭据；未修改 Adapter。",
      )
      return
    adapter, path, _path_label, _status_label, _install, _remove = self._gateway_adapter_details(agent_id)
    desired_enabled = self._gateway_adapter_enabled_target(agent_id)
    migration_path = None
    try:
      status = adapter.inspect(path, agent_id)
      if status.present and not status.owned:
        migration_path = adapter.inspect_migration_candidate(path, agent_id)
      if status.present and not status.owned and not migration_path:
        QMessageBox.warning(
            self, "MCP Adapter 名称冲突",
            "该条目不符合可识别的旧版 AirBridge 配置结构，未修改客户端配置。",
        )
        return
    except Exception as exc:
      QMessageBox.warning(self, "MCP Adapter 检查失败", f"未修改客户端配置。{exc}")
      self.refresh_gateway_adapter_statuses()
      return

    migration_notice = ""
    if migration_path:
      old_binary_note = "旧路径当前不存在于磁盘。" if not Path(migration_path).is_file() else "旧程序文件仍存在于磁盘。"
      migration_notice = (
          "\n\n检测到旧版 AirBridge Adapter 候选："
          f"\n旧程序：{migration_path}"
          f"\n旧程序状态：{old_binary_note}"
          f"\n新程序：{adapter.executable}"
          "\n\n仅凭配置结构不能证明旧程序来源。请确认该路径确实是此前安装的 AirBridge.exe。"
          "确认后将先备份配置，再只更新 AirBridge command 路径和 enabled 状态。"
      )
    answer = QMessageBox.question(
        self, "更新本机 MCP 配置",
        f"将只修改当前用户全局配置中的 {agent_id} AirBridge 专用条目：\n{path}\n\n"
        f"本次写入状态：{'启用' if desired_enabled else '禁用'}。"
        "如文件已存在会先备份；其它 MCP 条目和注释将保留。"
        f"{migration_notice}\n\n是否继续？",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
      return
    try:
      result = (
          adapter.migrate_legacy(path, agent_id, enabled=desired_enabled)
          if migration_path else adapter.install_or_update(path, agent_id, enabled=desired_enabled)
      )
      # Verify the client configuration from disk after the write.
      actual = adapter.inspect(path, agent_id)
      if not actual.present or not actual.owned or actual.enabled != desired_enabled:
        raise RuntimeError("Adapter 安装后回读状态与目标不一致")
    except Exception as exc:
      QMessageBox.warning(self, "MCP Adapter 更新失败", f"配置未能完成验证：{exc}")
      self.refresh_gateway_adapter_statuses()
      return
    detail = f"配置文件：{result.config_path}"
    if result.backup_path:
      detail += f"\n原文件备份：{result.backup_path}"
    self.lbl_gateway_policy_status.setText(
        f"{agent_id} Adapter 已{'更新' if result.changed else '检查，无需修改'}。{detail}"
    )
    self.refresh_gateway_adapter_statuses()

  def remove_gateway_adapter(self, agent_id: str):
    agent_id = (agent_id or "").strip().lower()
    if agent_id not in ("antigravity", "opencode") or not self.gateway_adapter_actions_enabled:
      return
    adapter, path, _path_label, _status_label, _install, _remove = self._gateway_adapter_details(agent_id)
    answer = QMessageBox.question(
        self, "移除 AirBridge MCP 配置",
        f"将先把 {agent_id} 的持久化策略设为 OFF，再只移除该配置文件中的 AirBridge 自有条目。"
        "不删除其它 MCP Server，不撤销或删除 Credential：\n"
        f"{path}\n\n是否继续？",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    if answer != QMessageBox.StandardButton.Yes:
      return
    try:
      self._persist_agent_disabled_for_immediate_operation(agent_id)
    except Exception as exc:
      QMessageBox.critical(self, "无法安全移除 Adapter", f"Agent OFF 写入/回读失败；未修改客户端配置。\n{exc}")
      return
    try:
      status = adapter.inspect(path, agent_id)
      if status.present and status.owned:
        result = adapter.remove_owned(path, agent_id)
      elif not status.present:
        result = None
      else:
        raise RuntimeError("Adapter 条目不属于该 Agent；拒绝删除")
      after = adapter.inspect(path, agent_id)
      if after.present and after.owned:
        raise RuntimeError("移除后回读仍检测到 AirBridge Adapter")
    except Exception as exc:
      QMessageBox.warning(self, "移除 Adapter 失败", f"Agent 已设为 OFF，但客户端配置未能确认移除。{exc}")
      self.refresh_gateway_adapter_statuses()
      return
    detail = f"配置文件：{path}"
    if result and result.backup_path:
      detail += f"\n原文件备份：{result.backup_path}"
    self.lbl_gateway_policy_status.setText(
        f"{agent_id} 的策略已设为 OFF；自有 Adapter 条目已移除。Credential 保留。{detail}"
    )
    self._refresh_gateway_agent_badges()
    self._refresh_selected_agent_controls()
    self.refresh_gateway_adapter_statuses()
    self.refresh_local_workspace_status()
    self._update_gateway_dirty_state()

  def _sync_installed_gateway_adapters(
      self, gateway_enabled: bool, agents: Dict[str, bool], only_agent: str | None = None
  ):
    """Synchronize policy flags on already-owned built-in entries; never create entries."""
    outcomes = []
    agent_ids = (only_agent,) if only_agent else ("antigravity", "opencode")
    for agent_id in agent_ids:
      if agent_id not in ("antigravity", "opencode"):
        continue
      adapter, path, _path_label, _status_label, _install, _remove = self._gateway_adapter_details(agent_id)
      try:
        status = adapter.inspect(path, agent_id)
        if not status.present or not status.owned:
          continue
        credential_ok = self._gateway_agent_credential_present(agent_id)
        desired_enabled = gateway_enabled and bool(agents.get(agent_id, False)) and credential_ok
        result = adapter.install_or_update(path, agent_id, enabled=desired_enabled)
        actual = adapter.inspect(path, agent_id)
        if not actual.present or not actual.owned or actual.enabled != desired_enabled:
          raise RuntimeError("Adapter 策略同步后回读不一致")
        if result.changed:
          outcomes.append(f"{agent_id}: {'enabled' if desired_enabled else 'disabled'}")
      except Exception as exc:
        outcomes.append(f"{agent_id}: not modified ({exc})")
    return outcomes

  def save_gateway_settings(self):
    """Persist all Agent drafts atomically and verify the durable snapshot."""
    if self._gateway_policy_invalid:
      answer = QMessageBox.question(
          self, "修复 Gateway 策略",
          "gateway.json 缺失以外的读取/格式错误。是否用当前页面草稿替换该策略文件？",
          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
          QMessageBox.StandardButton.No,
      )
      if answer != QMessageBox.StandardButton.Yes:
        return
    enabled = bool(self._gateway_draft_enabled)
    agents = dict(self._gateway_draft_agents)
    if enabled:
      missing = sorted(
          agent_id for agent_id, agent_enabled in agents.items()
          if agent_enabled and not self._gateway_agent_credential_present(agent_id)
      )
      if missing:
        QMessageBox.warning(
            self, "Agent 凭据不可用",
            "以下启用的 Agent 在当前 Windows 用户 Credential Manager 中没有可读取的凭据："
            + "、".join(missing) + "。请先完成 Provision；策略未保存。",
        )
        return
    try:
      self.gateway_policy_store.write(enabled=enabled, agents=agents)
      actual_enabled, actual_agents = self.gateway_policy_store.read_snapshot()
      if bool(actual_enabled) != enabled or dict(actual_agents) != agents:
        raise RuntimeError("gateway.json 保存后回读值与页面草稿不一致")
    except (OSError, ValueError, RuntimeError) as exc:
      QMessageBox.critical(self, "保存 Gateway 设置失败", f"持久化回读失败；页面草稿仍保留。\n{exc}")
      return
    self._gateway_persisted_enabled = bool(actual_enabled)
    self._gateway_persisted_agents = dict(actual_agents)
    self._gateway_policy_agents = dict(actual_agents)
    self._gateway_draft_enabled = bool(actual_enabled)
    self._gateway_draft_agents = dict(actual_agents)
    self._gateway_policy_invalid = False
    outcomes = self._sync_installed_gateway_adapters(actual_enabled, actual_agents)
    self._refresh_gateway_agent_badges()
    self._update_gateway_dirty_state()
    self.lbl_gateway_policy_status.setText(
        "Gateway 策略已保存并回读确认。现有 STDIO 子进程在下一次 Tool 调用时读取新策略；"
        "关闭 Gateway 不会自动删除或撤销 Credential。"
    )
    if outcomes:
      self.lbl_gateway_policy_status.setText(
          self.lbl_gateway_policy_status.text() + " Adapter 同步结果：" + "；".join(outcomes)
      )
    self.refresh_gateway_adapter_statuses()
    self._refresh_selected_agent_controls()
  def scan_ports(self):
    self.combo_ports.clear()
    for p in serial.tools.list_ports.comports():
      self.combo_ports.addItem(f"{p.device} ({p.description})", p.device)

  def toggle_connect(self):
    if self.worker.ser and self.worker.ser.is_open:
      self.worker.disconnect_serial()
    else:
      p = self.combo_ports.currentData()
      b = int(self.combo_baud.currentText())
      if p:
        self.worker.connect_serial(p, b)

  def on_serial_connected(self, conn: bool, desc: str):
    if self._shutdown_started:
      self.btn_connect.setEnabled(False)
      self.combo_ports.setEnabled(False)
      self.combo_baud.setEnabled(False)
      self.btn_refresh.setEnabled(False)
      return
    if conn:
      self.lbl_status.setText(f"链路: {desc}")
      self.lbl_status.setStyleSheet("color: #388A34; font-weight: bold;")
      self.btn_connect.setText("🔌 关闭串口")
      self.combo_ports.setEnabled(False)
      self.combo_baud.setEnabled(False)
      self.btn_refresh.setEnabled(False)
    else:
      self.lbl_status.setText(f"链路: {desc}")
      self.lbl_status.setStyleSheet("color: #E51400; font-weight: bold;")
      self.btn_connect.setText("🔌 打开串口")
      self.combo_ports.setEnabled(True)
      self.combo_baud.setEnabled(True)
      self.btn_refresh.setEnabled(True)

  def flash_tx(self):
    self.lbl_tx_led.setStyleSheet("color: #0E639C; font-weight: bold;")
    QTimer.singleShot(
        80,
        lambda: self.lbl_tx_led.setStyleSheet(
            "color: #888; font-weight: normal;"
        ),
    )

  def flash_rx(self):
    self.lbl_rx_led.setStyleSheet("color: #388A34; font-weight: bold;")
    QTimer.singleShot(
        80,
        lambda: self.lbl_rx_led.setStyleSheet(
            "color: #888; font-weight: normal;"
        ),
    )

  # ---------------- RFS 闭环交互调度 ----------------
  def _run_fs_call_async(self, req_dict: dict, label_info: str):
    self.append_log("INFO", label_info)

    def worker_fn():
      res = self.worker.send_fs_request_sync(req_dict, timeout=15.0)
      self.signals.sig_fs_response.emit(res)

    threading.Thread(target=worker_fn, daemon=True).start()

  def detect_remote_eda_versions(self):
    self._run_fs_call_async(
        {"action": "eda_versions"}, "正在扫描对端主机已安装的 Cadence 版本..."
    )

  def rfs_navigate(self):
    target = self.ipt_rfs_path.text().strip()
    if not target:
      target = "e:\\RK3588智能盒子"
    self._run_fs_call_async(
        {"action": "ls", "path": target}, f"请求浏览远程路径: {target}"
    )

  def rfs_up_level(self):
    cur = self.ipt_rfs_path.text().strip()
    parent = os.path.dirname(cur)
    if parent and parent != cur:
      self.ipt_rfs_path.setText(parent)
      self.rfs_navigate()

  def rfs_scan_drives(self):
    self._run_fs_call_async({"action": "drives"}, "请求远程驱动器列表...")

  def rfs_create_dir(self):
    cur = self.ipt_rfs_path.text().strip()
    name, ok = QInputDialog.getText(self, "新建远程目录", "请输入目录名称:")
    if ok and name.strip():
      new_path = os.path.join(cur, name.strip())
      self._run_fs_call_async(
          {"action": "mkdir", "path": new_path},
          f"请求创建远程目录: {new_path}",
      )

  def rfs_download_selected(self):
    row = self.table_rfs.currentRow()
    if row < 0:
      QMessageBox.information(self, "提示", "请先在列表中选中要下载的文件！")
      return
    name = self.table_rfs.item(row, 0).text()
    is_dir = self.table_rfs.item(row, 1).text() == "📁 目录"
    if is_dir:
      QMessageBox.information(
          self, "提示", "所选目标是目录，目前仅支持下载具体文件。"
      )
      return
    remote_path = os.path.join(self.ipt_rfs_path.text().strip(), name)
    self.append_log("INFO", f"启动拉取远程大文件: {remote_path}")
    self.tabs.setCurrentIndex(1)
    self.worker.pull_file_async(remote_path)

  def rfs_upload_to_current(self):
    p, _ = QFileDialog.getOpenFileName(
        self, "选择要推送到远程的文件", "", "所有文件 (*.*)"
    )
    if not p:
      return
    remote_cur = self.ipt_rfs_path.text().strip()
    self.append_log(
        "INFO", f"上传本地文件 [{os.path.basename(p)}] 至远程 [{remote_cur}]..."
    )
    self.tabs.setCurrentIndex(1)
    self.progress_file.setValue(0)
    self.btn_send_file.setEnabled(False)
    self.btn_abort_file.setEnabled(True)
    self.worker.send_file_async(p, remote_dest_dir=remote_cur)

  def rfs_view_file(self):
    row = self.table_rfs.currentRow()
    if row < 0:
      QMessageBox.information(self, "提示", "请先在列表中选中一个文件！")
      return
    name = self.table_rfs.item(row, 0).text()
    is_dir = self.table_rfs.item(row, 1).text() == "📁 目录"
    if is_dir:
      QMessageBox.information(self, "提示", "所选目标是目录，请双击进入。")
      return

    file_path = os.path.join(self.ipt_rfs_path.text().strip(), name)
    self._run_fs_call_async(
        {"action": "read", "path": file_path, "max_preview_bytes": 65536},
        f"正在请求读取/预览文件: {file_path}",
    )

  def rfs_delete_selected(self):
    row = self.table_rfs.currentRow()
    if row < 0:
      return
    name = self.table_rfs.item(row, 0).text()
    del_path = os.path.join(self.ipt_rfs_path.text().strip(), name)
    reply = QMessageBox.question(
        self,
        "确认删除",
        f"确定要永久删除远程目标吗？\n{del_path}",
        QMessageBox.Yes | QMessageBox.No,
    )
    if reply == QMessageBox.Yes:
      self._run_fs_call_async(
          {"action": "rm", "path": del_path}, f"请求删除远程目标: {del_path}"
      )

  def rfs_on_double_click(self, row, col):
    name = self.table_rfs.item(row, 0).text()
    is_dir = self.table_rfs.item(row, 1).text() == "📁 目录"
    if is_dir:
      cur = self.ipt_rfs_path.text().strip()
      self.ipt_rfs_path.setText(os.path.join(cur, name))
      self.rfs_navigate()
    else:
      self.rfs_view_file()

  def on_rfs_response_arrived(self, resp: dict):
    action = resp.get("action", "")
    success = resp.get("success", False)

    if not success:
      self.append_log("ERROR", f"[RFS 异常] {resp.get('error', '未知调用错误')}")
      return

    if action == "ls":
      self.ipt_rfs_path.setText(resp.get("path", ""))
      items = resp.get("items", [])
      self.table_rfs.setRowCount(len(items))
      for i, it in enumerate(items):
        is_dir = it.get("is_dir", False)
        self.table_rfs.setItem(i, 0, QTableWidgetItem(it.get("name", "")))
        self.table_rfs.setItem(
            i, 1, QTableWidgetItem("📁 目录" if is_dir else "📄 文件")
        )
        self.table_rfs.setItem(
            i, 2, QTableWidgetItem("-" if is_dir else str(it.get("size", 0)))
        )
        self.table_rfs.setItem(i, 3, QTableWidgetItem(it.get("mtime", "")))
      self.append_log(
          "SUCCESS",
          f"已成功加载远程目录 [{resp.get('path')}] (共 {len(items)} 项)",
      )

    elif action == "drives":
      drives = resp.get("drives", [])
      d_str = ", ".join(
          [f"{d['drive']} (可用: {d['free_gb']}GB)" for d in drives]
      )
      self.append_log("SUCCESS", f"远程驱动器列表: {d_str}")

    elif action == "eda_versions":
      vers = resp.get("versions", {})
      if not vers:
        self.append_log("WARN", "对端未扫描到标准 Cadence SPB 安装目录。")
      else:
        summary = ", ".join(
            [f"SPB {v} ({info.get('cdsroot')})" for v, info in vers.items()]
        )
        self.append_log("SUCCESS", f"对端可用 Cadence 版本: {summary}")

    elif action == "read":
      content = resp.get("content", "")
      sz = resp.get("size", len(content))
      is_trunc = resp.get("is_truncated", False)
      tip_str = (
          f"已捕获文件前 64KB 内容 (全文件大小: {sz/1024/1024:.2f} MB)"
          if is_trunc
          else f"文件读取完毕 (共 {sz} 字节)"
      )
      self.append_log("SUCCESS", tip_str)

      self.txt_console.append(
          f"<font color='#4EC9B0'><b>=== [远程文件预览: {resp.get('path')} ({sz}"
          " 字节)] ===</b></font>"
      )
      self.txt_console.append(content[:4000])
      if is_trunc:
        self.txt_console.append(
            "<font color='#CCA700'><b>\n... [后序省略，文件共"
            f" {sz/1024/1024:.2f} MB。如需完整文件，请直接在列表中点击【⬇"
            " 下载选中文件 (Pull)】] ...</b></font>"
        )
      self.txt_console.append(
          "<font color='#4EC9B0'><b>=== [预览结束] ===</b></font>"
      )

    elif action in ["mkdir", "rm", "mv"]:
      self.append_log(
          "SUCCESS", f"远程操作 [{action}] 成功！正在自动刷新目录..."
      )
      self.rfs_navigate()

  # ---------------- 基础通信逻辑 ----------------
  def browse_file(self):
    p, _ = QFileDialog.getOpenFileName(
        self, "选择要传输的文件", "", "所有文件 (*.*)"
    )
    if p:
      self.ipt_filepath.setText(p)

  def trigger_send_file(self):
    path = self.ipt_filepath.text().strip()
    if not path or not os.path.exists(path):
      self.append_log("WARN", "请先选择一个有效的文件！")
      return
    self.progress_file.setValue(0)
    self.btn_send_file.setEnabled(False)
    self.btn_abort_file.setEnabled(True)
    self.worker.send_file_async(path)

  def trigger_abort_file(self):
    self.worker.abort_file_send()
    self.btn_abort_file.setEnabled(False)

  def on_file_complete(self, fn: str):
    if self._shutdown_started:
      self.btn_send_file.setEnabled(False)
      self.btn_abort_file.setEnabled(False)
      return
    self.btn_send_file.setEnabled(True)
    self.btn_abort_file.setEnabled(False)
    self.progress_file.setValue(100)

  def on_file_aborted(self, reason: str):
    if self._shutdown_started:
      self.btn_send_file.setEnabled(False)
      self.btn_abort_file.setEnabled(False)
      self.progress_file.setValue(0)
      self.append_log("WARN", f"[停机期间传输中止] {reason}")
      return
    self.btn_send_file.setEnabled(True)
    self.btn_abort_file.setEnabled(False)
    self.progress_file.setValue(0)
    self.append_log("ERROR", f"[传输终止] {reason}")

  def update_file_progress(self, cur, total):
    pct = int((cur / total) * 100) if total > 0 else 0
    self.progress_file.setValue(pct)

  def send_chat_msg(self):
    t = self.ipt_chat.text().strip()
    if t:
      self.worker.send_frame(FrameType.TEXT_MSG, t.encode("utf-8"))
      self.txt_chat.append(f"<font color='#0E639C'><b>[我]:</b></font> {t}")
      self.ipt_chat.clear()

  def _browse_remote_eda_file(
      self, application: str, extensions: List[str]
  ) -> str:
    if not self.worker.ser or not self.worker.ser.is_open:
      QMessageBox.warning(
          self,
          "远程文件浏览",
          "当前尚未连接主机 B。请先建立 AirBridge 通信连接，再选择设计文件。",
      )
      return ""

    labels = {
        "capture": "选择主机 B 上的 OrCAD Capture 原理图 DSN",
        "allegro": "选择主机 B 上的 Allegro PCB BRD",
    }
    initial_path = (
        self.ipt_rfs_path.text().strip() or self.current_remote_dir
    )
    dialog = RemoteFileDialog(
        self.worker,
        self,
        labels.get(application, "选择主机 B 文件"),
        extensions,
        initial_path=initial_path,
    )
    if dialog.exec() != QDialog.DialogCode.Accepted:
      self.append_log("INFO", f"已取消 {application} 文件选择。")
      return ""

    selected_path = dialog.selected_path
    if selected_path:
      self.current_remote_dir = ntpath.dirname(selected_path)
      self.ipt_rfs_path.setText(self.current_remote_dir)
      self.append_log(
          "SUCCESS", f"已选择主机 B 文件: {selected_path}"
      )
    return selected_path

  def trigger_builtin_orcad_test(self):
    dsn_path = self._browse_remote_eda_file("capture", [".dsn"])
    if not dsn_path:
      return

    self.txt_eda_editor.setText(BUILTIN_TEST_ORCAD_TCL)
    self.current_hint = "builtin_test.tcl"
    ver = self.combo_eda_ver.currentData()
    self.append_log(
        "INFO",
        f"【打开原理图】已选择远程 DSN，准备通过 Capture 启动参数打开 "
        f"(目标版本: {ver})，正在下发...",
    )
    self._dispatch_script(
        BUILTIN_TEST_ORCAD_TCL,
        self.current_hint,
        ver,
        keep_open=True,
        target_file=dsn_path,
    )

  def trigger_builtin_allegro_test(self):
    brd_path = self._browse_remote_eda_file("allegro", [".brd"])
    if not brd_path:
      return

    self.txt_eda_editor.setText(BUILTIN_TEST_ALLEGRO_SKILL)
    self.current_hint = "builtin_test.il"
    ver = self.combo_eda_ver.currentData()
    self.append_log(
        "INFO",
        f"【打开PCB（Allegro）】已选择远程 BRD，准备启动 Allegro 并打开设计 "
        f"(目标版本: {ver})，正在下发...",
    )
    self._dispatch_script(
        BUILTIN_TEST_ALLEGRO_SKILL,
        self.current_hint,
        ver,
        keep_open=True,
        target_file=brd_path,
    )

  def trigger_close_orcad(self):
    self._dispatch_close_eda_application("capture")

  def trigger_close_allegro(self):
    self._dispatch_close_eda_application("allegro")

  def _dispatch_close_eda_application(self, application: str):
    labels = {
        "capture": "原理图 Capture",
        "allegro": "PCB Allegro",
    }
    label = labels.get(application, application)
    self.append_log("INFO", f"正在请求主机 B 关闭 {label}...")
    payload = json.dumps(
        {"application": application}, ensure_ascii=False
    ).encode("utf-8")
    self.worker.send_frame(FrameType.EDA_APP_CLOSE, payload)

  def load_eda_file(self):
    p, _ = QFileDialog.getOpenFileName(
        self,
        "选择脚本",
        "",
        "Cadence 脚本 (*.tcl *.il *.skill *.scr);;所有文件 (*.*)",
    )
    if p:
      self.current_hint = os.path.basename(p)
      with open(p, "r", encoding="utf-8", errors="ignore") as f:
        self.txt_eda_editor.setText(f.read())
      self.append_log("INFO", f"已载入本地脚本 [{self.current_hint}]")

  def run_eda_script(self):
    c = self.txt_eda_editor.toPlainText().strip()
    if not c:
      self.append_log("WARN", "编辑器内容为空，无法执行！")
      return
    ver = self.combo_eda_ver.currentData()
    self.append_log(
        "INFO",
        f"正在提交当前编辑器代码 (后缀: {self.current_hint}, 版本: {ver})...",
    )
    self._dispatch_script(c, self.current_hint, ver)

  def _dispatch_script(
      self,
      script_text: str,
      hint_name: str,
      version: str = "auto",
      keep_open: bool = False,
      target_file: str = "",
  ):
    payload = json.dumps(
        {
            "script": script_text,
            "hint": hint_name,
            "version": version,
            "keep_open": keep_open,
            "target_file": target_file,
        }
    ).encode("utf-8")
    self.worker.send_frame(FrameType.EDA_TASK_SUBMIT, payload)

  def append_log(self, level: str, msg: str):
    color = "#D4D4D4"
    if level == "ERROR":
      color = "#F44747"
    elif level == "WARN":
      color = "#CCA700"
    elif level == "REMOTE":
      color = "#4EC9B0"
    elif level == "MSG":
      color = "#3794FF"
    elif level == "SUCCESS":
      color = "#89D185"
    self.txt_console.append(
        f"<font color='#6A9955'>[{time.strftime('%H:%M:%S')}]</font> <font"
        f" color='{color}'>[{level}] {msg}</font>"
    )
