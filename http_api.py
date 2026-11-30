from __future__ import annotations

# http_api.py
# -*- coding: utf-8 -*-
"""
AirBridge HTTP API server
多版本 Cadence 自适应 + 大文件吞吐 + 远程 Shell (PowerShell/CMD)
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hashlib
import math
import ntpath
import os
from pathlib import Path
import queue
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from build_identity import evaluate_build_identity, get_build_identity
from eda_engine import (
    CadenceVersionManager,
    EDAExecutor,
    EDALanguage,
    detect_script_type,
    find_cap_autoload_dirs,
)
from capture_tcl_bridge import CaptureTclAdapter
from fs_engine import FSEngine
from protocol import ABFPFrame, FrameParser, FrameType, MAX_PAYLOAD_LEN
from runtime_session_protocol import (
    CLIENT_VERSION,
    SESSION_PROTOCOL_ID,
    SessionProtocolError,
    decode_session_message,
    encode_session_message,
    make_session_capabilities,
    make_session_hello,
)
from request_tracker import (
    RequestTracker,
    RequestTrackerError,
    encode_bounded_json_payload,
)
from request_broker import RequestBroker, RequestBrokerError
from agent_security import (
    AgentAuthenticationError,
    AgentSecurityError,
    AgentSecurityStore,
)
from runtime_adapter import (
    RuntimeExecutionContext,
    RuntimeExecutionRequest,
    RuntimeProfile,
    create_legacy_runtime_registry,
    select_eda_profile,
)
from shell_engine import shell_engine, ShellEngine
    QApplication,
    QAbstractItemView,
    QComboBox,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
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
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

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




# 北向 REST API 服务器
# ==============================================================================
from serial_worker import SerialWorker


class AntigravityIPCServer:

  def __init__(
    self,
    worker: SerialWorker,
    port: int = 8888,
    security_store: Optional[AgentSecurityStore] = None,
    allow_eda_execute: Optional[bool] = None,
    read_requests_per_minute: Optional[int] = None,
    status_requests_per_minute: Optional[int] = None,
    execute_requests_per_minute: Optional[int] = None,
    max_pending_eda_per_agent: Optional[int] = None,
  ):
    self.worker = worker
    self.port = port
    self._owns_security_store = security_store is None
    self.security_store = (
        security_store if security_store is not None else AgentSecurityStore.from_env()
    )
    self._stop_lock = threading.Lock()
    self._handler_condition = threading.Condition()
    self._active_handlers = 0
    self._shutting_down = False
    self._shutdown_timeout_seconds = 5.0
    if allow_eda_execute is None:
      allow_eda_execute = os.environ.get(
          "AIRBRIDGE_ALLOW_EDA_EXECUTE", "0"
      ).strip().lower() in ("1", "true", "yes", "on")
    self.allow_eda_execute = bool(allow_eda_execute)

    def _positive_limit(value: Optional[int], env_name: str, default: int) -> int:
      raw = os.environ.get(env_name, str(default)) if value is None else value
      try:
        parsed = int(raw)
      except (TypeError, ValueError) as exc:
        raise ValueError(f"{env_name} must be a positive integer") from exc
      if isinstance(raw, bool) or parsed < 1:
        raise ValueError(f"{env_name} must be a positive integer")
      return parsed

    self.read_requests_per_minute = _positive_limit(
        read_requests_per_minute, "AIRBRIDGE_AGENT_READ_RPM", 60
    )
    self.status_requests_per_minute = _positive_limit(
        status_requests_per_minute, "AIRBRIDGE_AGENT_STATUS_RPM", 120
    )
    self.execute_requests_per_minute = _positive_limit(
        execute_requests_per_minute, "AIRBRIDGE_AGENT_EXECUTE_RPM", 5
    )
    self.max_pending_eda_per_agent = _positive_limit(
        max_pending_eda_per_agent, "AIRBRIDGE_AGENT_MAX_PENDING_EDA", 1
    )
    self._server = None
    self._server_thread = None
    self._server_ready = threading.Event()
    self._server_error = None

  def _handler_finished(self):
    with self._handler_condition:
      if self._active_handlers > 0:
        self._active_handlers -= 1
      self._handler_condition.notify_all()

  def start(self):
    worker_ref = self.worker
    server_owner = self
    security_ref = self.security_store
    allow_eda_execute = self.allow_eda_execute
    read_requests_per_minute = self.read_requests_per_minute
    status_requests_per_minute = self.status_requests_per_minute
    execute_requests_per_minute = self.execute_requests_per_minute
    max_pending_eda_per_agent = self.max_pending_eda_per_agent

    class Handler(BaseHTTPRequestHandler):

      def log_message(self, format, *args):
        pass

      def _send_json(self, status_code: int, data: dict, extra_headers: Optional[dict] = None):
        body = json.dumps(data).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for header_name, header_value in (extra_headers or {}).items():
          self.send_header(str(header_name), str(header_value))
        self.end_headers()
        self.wfile.write(body)

      def _reply_json(self, status_code: int, data: dict, extra_headers: Optional[dict] = None):
        # Admission is durably recorded by _authorize_api before an API handler
        # may touch the Runtime. A failure to write the final outcome must not
        # be converted into an apparently successful HTTP response.
        if (
            getattr(self, "_audit_path", "").startswith("/api/")
            and not getattr(self, "_audit_preflight_failed", False)
        ):
          try:
            security_ref.audit_request(
                agent_id=getattr(getattr(self, "_principal", None), "agent_id", None),
                token_id=getattr(getattr(self, "_principal", None), "token_id", None),
                method=getattr(self, "_audit_method", "GET"),
                path=self._audit_path,
                decision=getattr(self, "_audit_decision", "denied"),
                http_status=status_code,
                reason_code=getattr(self, "_audit_reason", None),
                request_id=getattr(self, "_audit_request_id", None),
                duration_ms=int((time.perf_counter() - self._audit_started) * 1000)
                if hasattr(self, "_audit_started") else None,
                payload_bytes=getattr(self, "_audit_payload_bytes", None),
                payload_sha256=getattr(self, "_audit_payload_sha256", None),
            )
          except Exception:
            request_id = getattr(self, "_audit_request_id", None)
            failure = {
                "success": False,
                "state": "unknown",
                "error": {
                    "code": "AGENT_AUDIT_FINALIZATION_FAILED",
                    "message": (
                        (
                            "The request may already have been admitted. Query this request_id; "
                            "do not submit the operation again."
                            if request_id else
                            "The operation outcome is unknown because its final audit record "
                            "could not be persisted. Do not repeat a non-idempotent operation blindly."
                        )
                    ),
                },
            }
            if request_id:
              failure["request_id"] = request_id
            self._send_json(503, failure)
            return

        self._send_json(status_code, data, extra_headers)

      @staticmethod
      def _required_scope(method: str, path: str) -> Optional[str]:
        if method == "GET":
          if path == "/api/v1/runtime/capabilities":
            return "runtime.read"
          if path == "/api/v1/eda/versions":
            return "eda.versions.read"
          if path.startswith("/api/v1/requests/"):
            return "request.read"
          if path.startswith("/api/v1/fs/"):
            return "filesystem.read"
          if path.startswith("/api/v1/shell/"):
            return "shell.read"
        elif method == "POST":
          if path == "/api/v1/runtime/negotiate":
            return "runtime.manage"
          if path in ("/api/v1/eda/execute", "/api/eda/exec"):
            return "eda.execute"
          if path == "/api/v1/eda/versions":
            return "eda.versions.read"
          if path in ("/api/v1/shell/exec", "/api/shell/exec"):
            return "shell.execute"
          if path in ("/api/v1/shell/kill", "/api/shell/kill"):
            return "shell.manage"
          if path in (
              "/api/v1/shell/tasks", "/api/v1/shell/list", "/api/shell/tasks"
          ):
            return "shell.read"
          if path == "/api/v1/message":
            return "runtime.message"
          if path.startswith("/api/v1/fs/"):
            fs_action = path.rsplit("/", 1)[-1]
            if fs_action in ("drives", "ls", "read", "stat", "pull"):
              return "filesystem.read"
            if fs_action in ("write", "mkdir", "rm", "mv", "exec"):
              return "filesystem.write"
        # Fail closed for new or unclassified /api routes. An explicit
        # administrator scope is required until the route is classified.
        return "api.admin"

      def _authorize_api(self, method: str, path: str) -> bool:
        if not path.startswith("/api/"):
          return True
        self._audit_method = method
        self._audit_path = path
        self._audit_started = time.perf_counter()
        self._audit_decision = "denied"
        self._audit_reason = None
        self._audit_request_id = (
            path.rsplit("/", 1)[-1]
            if (
                path.startswith("/api/v1/requests/")
                or path.startswith("/api/v1/shell/tasks/by-request/")
            )
            else None
        )
        self._principal = None

        try:
          principal = security_ref.authenticate(self.headers.get("Authorization"))
        except AgentAuthenticationError:
          self._audit_reason = "INVALID_AGENT_TOKEN"
          self._reply_json(401, {
              "success": False,
              "state": "unauthorized",
              "error": {
                  "code": "INVALID_AGENT_TOKEN",
                  "message": "A valid AirBridge Agent Bearer token is required.",
              },
          })
          return False
        except Exception:
          self._audit_reason = "AGENT_AUTH_SERVICE_UNAVAILABLE"
          self._reply_json(503, {
              "success": False,
              "state": "unavailable",
              "error": {
                  "code": "AGENT_AUTH_SERVICE_UNAVAILABLE",
                  "message": "Agent authentication service is unavailable.",
              },
          })
          return False

        self._principal = principal
        required_scope = self._required_scope(method, path)
        if not principal.allows(required_scope):
          self._audit_reason = "AGENT_SCOPE_DENIED"
          self._reply_json(403, {
              "success": False,
              "state": "forbidden",
              "error": {
                  "code": "AGENT_SCOPE_DENIED",
                  "required_scope": required_scope,
              },
          })
          return False

        if required_scope == "eda.execute" and not allow_eda_execute:
          self._audit_reason = "EDA_EXECUTION_DISABLED_SERVER"
          self._reply_json(403, {
              "success": False,
              "state": "disabled",
              "error": {
                  "code": "EDA_EXECUTION_DISABLED_SERVER",
                  "message": "EDA execution is disabled by the AirBridge server policy.",
              },
          })
          return False

        if required_scope == "request.read":
          quota_action = "status"
          quota_limit = status_requests_per_minute
        elif required_scope == "eda.execute":
          quota_action = "execute"
          quota_limit = execute_requests_per_minute
        else:
          quota_action = "api"
          quota_limit = read_requests_per_minute
        retry_after = security_ref.consume_rate_limit(
            principal.agent_id,
            quota_action,
            limit=quota_limit,
            window_seconds=60.0,
        )
        if retry_after:
          self._audit_reason = "AGENT_RATE_LIMITED"
          self._reply_json(429, {
              "success": False,
              "state": "rate_limited",
              "error": {
                  "code": "AGENT_RATE_LIMITED",
                  "action": quota_action,
                  "retry_after_seconds": retry_after,
              },
          }, extra_headers={"Retry-After": str(retry_after)})
          return False

        request_owner_required = (
            required_scope == "request.read"
            or (
                method == "GET"
                and path.startswith("/api/v1/shell/tasks/by-request/")
            )
        )
        if request_owner_required and not security_ref.can_read_request(
            self._audit_request_id or "", principal
        ):
          # Return the same result for unknown and foreign request IDs.
          self._audit_reason = "REQUEST_NOT_FOUND_OR_NOT_OWNED"
          self._reply_json(404, {
              "request_id": self._audit_request_id,
              "state": "not_found",
              "error": "request_id is unknown or expired",
          })
          return False

        self._audit_decision = "allowed"
        try:
          # Persist an admission record before the API handler can reach the
          # Runtime. If audit storage is unavailable, fail closed.
          security_ref.audit_request(
              agent_id=principal.agent_id,
              token_id=principal.token_id,
              method=method,
              path=path,
              decision="admitted",
              http_status=200,
              reason_code="REQUEST_ADMITTED",
              request_id=self._audit_request_id,
          )
        except Exception:
          self._audit_preflight_failed = True
          self._audit_decision = "denied"
          self._audit_reason = "AGENT_AUDIT_UNAVAILABLE"
          self._reply_json(503, {
              "success": False,
              "state": "unavailable",
              "error": {
                  "code": "AGENT_AUDIT_UNAVAILABLE",
                  "message": "Audit storage is unavailable; request was not admitted.",
              },
          })
          return False
        return True

      def _set_payload_audit(self, raw_body: str):
        encoded = raw_body.encode("utf-8")
        self._audit_payload_bytes = len(encoded)
        self._audit_payload_sha256 = hashlib.sha256(encoded).hexdigest()

      def _set_request_audit(self, request_id: str):
        self._audit_request_id = request_id

      def do_GET(self):
        path = urlsplit(self.path).path
        if not self._authorize_api("GET", path):
          return
        if path == "/api/v1/runtime/capabilities":
          self._reply_json(200, worker_ref.get_session_peer_status())
        elif path.startswith("/api/v1/requests/"):
          request_id = path.rsplit("/", 1)[-1]
          self._set_request_audit(request_id)
          try:
            result = worker_ref.request_tracker.get(request_id)
          except RequestTrackerError as exc:
            self._reply_json(400, {"error": str(exc)})
            return
          status_code = (
              202 if result.get("state") in ("pending", "accepted")
              else 404 if result.get("state") == "not_found"
              else 503 if result.get("state") == "unknown"
              else 502 if result.get("state") == "failed"
              else 200
          )
          self._reply_json(status_code, result)
        elif path.startswith("/api/v1/shell/tasks/by-request/"):
          request_id = path.rsplit("/", 1)[-1]
          self._set_request_audit(request_id)
          try:
            original = worker_ref.request_tracker.get(request_id)
          except RequestTrackerError as exc:
            self._reply_json(400, {"error": str(exc)})
            return

          if original.get("state") == "not_found" or original.get("kind") != "shell.exec":
            self._reply_json(404, {
                "request_id": request_id,
                "state": "not_found",
                "error": "Shell request is unknown or expired",
            })
            return

          original_state = original.get("state")
          if original_state == "pending":
            self._reply_json(202, original)
            return
          if original_state == "unknown":
            self._reply_json(503, original)
            return
          if original_state == "failed":
            self._reply_json(502, original)
            return

          original_result = original.get("result") or {}
          task_id = original_result.get("task_id")
          if not task_id:
            self._reply_json(409, {
                "request_id": request_id,
                "state": "not_ready",
                "error": "The Shell request has no task_id to query yet.",
            })
            return

          if not worker_ref.is_serial_connected():
            self._reply_json(503, {
                "request_id": request_id,
                "state": "unavailable",
                "error": "serial link is disconnected; Shell task status was not queried",
            })
            return

          peer_status = worker_ref.get_session_peer_status()
          if (
              peer_status.get("state") != "negotiated"
              or "request.correlation" not in peer_status.get("features", [])
              or "shell.task.result-query" not in peer_status.get("features", [])
          ):
            self._reply_json(503, {
                "request_id": request_id,
                "state": "unsupported",
                "error": "peer has not confirmed shell.task.result-query capability",
                "peer_state": peer_status.get("state"),
                "peer_features": peer_status.get("features", []),
            })
            return

          query_id = str(uuid.uuid4())
          try:
            security_ref.bind_request_owner(query_id, self._principal.agent_id)
            worker_ref.request_tracker.register(query_id, "shell.task.get")
          except (AgentSecurityError, RequestTrackerError) as exc:
            security_ref.release_request_owner(query_id, self._principal.agent_id)
            self._reply_json(503, {
                "request_id": request_id,
                "state": "not_submitted",
                "error": str(exc),
            })
            return

          try:
            worker_ref.send_frame(
                FrameType.SHELL_TASK_GET,
                json.dumps({
                    "request_id": query_id,
                    "task_id": task_id,
                }, ensure_ascii=False).encode("utf-8"),
            )
          except Exception as exc:
            worker_ref.request_tracker.fail(query_id, str(exc), state="unknown")
            query_result = worker_ref.request_tracker.get(query_id)
            self._reply_json(503, {
                "request_id": request_id,
                "query_request_id": query_id,
                "task_id": task_id,
                "state": "unknown",
                "error": query_result.get("error") or str(exc),
            })
            return

          query_result = worker_ref.request_tracker.wait(query_id, 5.0)
          query_state = query_result.get("state")
          status_code = (
              200 if query_state == "completed"
              else 202 if query_state in ("pending", "accepted")
              else 503 if query_state == "unknown"
              else 502 if query_state == "failed"
              else 404
          )
          self._reply_json(status_code, {
              "request_id": request_id,
              "query_request_id": query_id,
              "task_id": task_id,
              "state": query_state,
              "result": query_result.get("result"),
              "error": query_result.get("error"),
          })

        elif path == "/api/v1/eda/versions":
          res = worker_ref.send_fs_request_sync(
              {"action": "eda_versions"}, timeout=10.0
          )
          self._reply_json(200 if res.get("success") else 500, res)
        else:
          self._reply_json(404, {"error": "Not Found"})

      def do_POST(self):
        path = urlsplit(self.path).path
        if not self._authorize_api("POST", path):
          return
        content_len = int(self.headers.get("Content-Length", 0))
        raw_body = self.rfile.read(content_len).decode("utf-8", errors="ignore")
        self._set_payload_audit(raw_body)

        if self.path == "/api/v1/runtime/negotiate":
          result = worker_ref.begin_session_negotiation(waiter_expected=False)
          self._reply_json(202 if result.get("success") else 503, result)

        elif self.path in ["/api/v1/eda/execute", "/api/eda/exec"]:
          try:
            task = (
                json.loads(raw_body)
                if raw_body.strip().startswith("{")
                else {"script": raw_body, "hint": "agent_auto.tcl"}
            )
          except Exception:
            task = {"script": raw_body, "hint": "agent_auto.tcl"}

          if not isinstance(task, dict):
            self._reply_json(400, {"state": "not_submitted", "error": "request body must be a JSON object"})
            return

          if not worker_ref.is_serial_connected():
            self._reply_json(503, {"state": "not_submitted", "error": "serial link is disconnected"})
            return

          peer_status = worker_ref.get_session_peer_status()
          if (
              peer_status.get("state") != "negotiated"
              or "request.correlation" not in peer_status.get("features", [])
              or "request.deduplication" not in peer_status.get("features", [])
          ):
            self._reply_json(
                503,
                {
                    "state": "not_submitted",
                    "error": "peer has not confirmed request.correlation and request.deduplication capabilities",
                    "peer_state": peer_status.get("state"),
                    "peer_features": peer_status.get("features", []),
                },
            )
            return

          script = task.get("script") or task.get("script_content", "")
          hint = task.get("hint") or task.get("script_name", "agent_auto.tcl")
          version = task.get("version", "auto")
          target_file = task.get("target_file", "")
          try:
            timeout = int(task.get("timeout", 60))
          except (TypeError, ValueError):
            self._reply_json(400, {"state": "not_submitted", "error": "timeout must be an integer"})
            return
          if timeout < 0:
            self._reply_json(400, {"state": "not_submitted", "error": "timeout must be >= 0"})
            return
          keep_open = bool(task.get("keep_open", False))
          try:
            request_id = worker_ref.request_tracker.validate_request_id(
                task.get("request_id") or str(uuid.uuid4())
            )
          except RequestTrackerError as exc:
            self._reply_json(400, {"state": "not_submitted", "error": str(exc)})
            return
          self._set_request_audit(request_id)
          existing = worker_ref.request_tracker.get(request_id)
          if existing.get("state") != "not_found":
            if not security_ref.can_read_request(request_id, self._principal):
              self._reply_json(404, {
                  "request_id": request_id,
                  "state": "not_found",
                  "error": "request_id is unknown or expired",
              })
              return
            self._reply_json(
                409,
                {
                    "request_id": request_id,
                    "state": "already_registered",
                    "existing_state": existing.get("state"),
                    "hint": "query GET /api/v1/requests/{request_id} instead of resubmitting",
                },
            )
            return
          # Claim the globally unique request_id before reserving an execution
          # slot. Ownership survives RequestTracker eviction, so a foreign Agent
          # cannot reuse an old ID and reach a cached peer result.
          try:
            security_ref.bind_request_owner(request_id, self._principal.agent_id)
          except AgentSecurityError:
            self._audit_decision = "denied"
            self._audit_reason = "REQUEST_ID_ALREADY_OWNED"
            self._reply_json(409, {
                "request_id": request_id,
                "state": "already_registered",
                "error": "request_id already has an owner",
            })
            return

          if not security_ref.begin_execution(
              self._principal.agent_id,
              request_id,
              max_inflight=max_pending_eda_per_agent,
          ):
            # No Runtime frame has been submitted, so this new binding is safe
            # to release when the Agent is rejected by its in-flight limit.
            security_ref.release_request_owner(request_id, self._principal.agent_id)
            self._audit_reason = "AGENT_EXECUTION_IN_FLIGHT_LIMIT"
            self._reply_json(429, {
                "success": False,
                "state": "rate_limited",
                "error": {
                    "code": "AGENT_EXECUTION_IN_FLIGHT_LIMIT",
                    "max_pending": max_pending_eda_per_agent,
                    "message": (
                        "An earlier EDA request is still pending or indeterminate; "
                        "query its request_id before submitting another request."
                    ),
                },
            })
            return

          submit_payload = {
              "request_id": request_id,
              "script": script,
              "hint": hint,
              "version": version,
              "target_file": target_file,
              "timeout": timeout,
              "keep_open": keep_open,
          }
          try:
            worker_ref.request_tracker.register(request_id, "eda.execute")
          except Exception as exc:
            security_ref.release_request_owner(request_id, self._principal.agent_id)
            security_ref.end_execution(self._principal.agent_id, request_id)
            self._reply_json(503, {
                "request_id": request_id,
                "state": "not_submitted",
                "error": str(exc),
            })
            return

          try:
            worker_ref.send_frame(
                FrameType.EDA_TASK_SUBMIT,
                json.dumps(submit_payload, ensure_ascii=False).encode("utf-8"),
            )
          except Exception as exc:
            # A write failure can occur after some bytes reached the serial
            # transport. Do not claim "not submitted", release the quota, or
            # encourage a retry with a new request_id.
            worker_ref.request_tracker.fail(request_id, str(exc), state="unknown")
            self._audit_reason = "EDA_FRAME_SUBMISSION_UNCONFIRMED"
            self._reply_json(503, {
                "request_id": request_id,
                "state": "unknown",
                "error": {
                    "code": "EDA_FRAME_SUBMISSION_UNCONFIRMED",
                    "message": str(exc),
                    "next_step": "Query this request_id; do not submit a new request.",
                },
            })
            return

          try:
            wait_ms = int(task.get("wait_timeout_ms", min(max(timeout + 10, 5) * 1000, 300000)))
          except (TypeError, ValueError):
            wait_ms = min(max(timeout + 10, 5) * 1000, 300000)
          wait_ms = max(0, min(wait_ms, 300000))
          result = worker_ref.request_tracker.wait(request_id, wait_ms / 1000.0)
          if result.get("state") in ("completed", "failed"):
            security_ref.end_execution(self._principal.agent_id, request_id)
          else:
            owner_agent_id = self._principal.agent_id

            def release_when_request_finishes():
              try:
                final_state = worker_ref.request_tracker.wait(request_id, None).get("state")
                if final_state in ("completed", "failed", "unknown"):
                  final_http_status = (
                      200 if final_state == "completed"
                      else 502 if final_state == "failed"
                      else 503
                  )
                  try:
                    security_ref.audit_request(
                        agent_id=owner_agent_id,
                        token_id=self._principal.token_id,
                        method="ASYNC",
                        path="/api/v1/eda/execute",
                        decision=final_state,
                        http_status=final_http_status,
                        reason_code="ASYNC_EXECUTION_FINALIZED",
                        request_id=request_id,
                    )
                  except Exception:
                    # Admission was durably audited before dispatch; the
                    # final outcome event may be absent if storage is failing.
                    if final_state in ("unknown",):
                      return
                  if final_state in ("completed", "failed"):
                    security_ref.end_execution(owner_agent_id, request_id)
                # UNKNOWN / not_found means the outcome cannot be confirmed.
                # Keep the persistent reservation until its conservative TTL.
              except Exception:
                # Retain the reservation rather than freeing quota on uncertainty.
                return

            # Pending, accepted, and unknown requests keep the per-Agent
            # reservation. The waiter releases only on a known terminal result.
            if result.get("state") in ("pending", "accepted"):
              threading.Thread(
                  target=release_when_request_finishes,
                  name=f"AgentExecutionRelease-{request_id[:8]}",
                  daemon=True,
              ).start()
          status_code = (
              200 if result.get("state") == "completed"
              else 503 if result.get("state") == "unknown"
              else 502 if result.get("state") == "failed"
              else 202
          )
          self._reply_json(status_code, result)

        elif self.path == "/api/v1/eda/versions":
          res = worker_ref.send_fs_request_sync(
              {"action": "eda_versions"}, timeout=10.0
          )
          self._reply_json(200 if res.get("success") else 500, res)

        elif self.path == "/api/v1/message":
          worker_ref.send_frame(FrameType.TEXT_MSG, raw_body.encode("utf-8"))
          self._reply_json(200, {"status": "sent"})


        # ---------- Remote Shell API ----------
        elif self.path in ("/api/v1/shell/exec", "/api/shell/exec"):
          try:
            task = json.loads(raw_body) if raw_body.strip() else {}
          except Exception:
            task = {"command": raw_body}

          if not isinstance(task, dict):
            self._reply_json(400, {"state": "not_submitted", "error": "request body must be a JSON object"})
            return

          if not worker_ref.is_serial_connected():
            self._reply_json(503, {"state": "not_submitted", "error": "serial link is disconnected"})
            return

          peer_status = worker_ref.get_session_peer_status()
          if (
              peer_status.get("state") != "negotiated"
              or "request.correlation" not in peer_status.get("features", [])
              or "request.deduplication" not in peer_status.get("features", [])
          ):
            self._reply_json(
                503,
                {
                    "state": "not_submitted",
                    "error": "peer has not confirmed request.correlation and request.deduplication capabilities",
                    "peer_state": peer_status.get("state"),
                    "peer_features": peer_status.get("features", []),
                },
            )
            return

          try:
            remote_timeout = int(task.get("timeout", 60) or 60)
          except (TypeError, ValueError):
            self._reply_json(400, {"state": "not_submitted", "error": "timeout must be an integer"})
            return
          if remote_timeout < 0:
            self._reply_json(400, {"state": "not_submitted", "error": "timeout must be >= 0"})
            return
          task["timeout"] = remote_timeout
          is_async = bool(task.get("async", False))
          try:
            request_id = worker_ref.request_tracker.validate_request_id(
                task.get("request_id") or str(uuid.uuid4())
            )
          except RequestTrackerError as exc:
            self._reply_json(400, {"state": "not_submitted", "error": str(exc)})
            return
          self._set_request_audit(request_id)
          existing = worker_ref.request_tracker.get(request_id)
          if existing.get("state") != "not_found":
            if not security_ref.can_read_request(request_id, self._principal):
              self._reply_json(404, {
                  "request_id": request_id,
                  "state": "not_found",
                  "error": "request_id is unknown or expired",
              })
              return
            self._reply_json(
                409,
                {
                    "request_id": request_id,
                    "state": "already_registered",
                    "existing_state": existing.get("state"),
                    "hint": "query GET /api/v1/requests/{request_id} instead of resubmitting",
                },
            )
            return
          try:
            security_ref.bind_request_owner(request_id, self._principal.agent_id)
          except AgentSecurityError:
            self._audit_decision = "denied"
            self._audit_reason = "REQUEST_ID_ALREADY_OWNED"
            self._reply_json(409, {
                "request_id": request_id,
                "state": "already_registered",
                "error": "request_id already has an owner",
            })
            return
          task["request_id"] = request_id
          remote_task = {
              key: value for key, value in task.items() if key != "wait_timeout_ms"
          }
          try:
            worker_ref.request_tracker.register(request_id, "shell.exec")
          except Exception as exc:
            security_ref.release_request_owner(request_id, self._principal.agent_id)
            self._reply_json(503, {
                "request_id": request_id,
                "state": "not_submitted",
                "error": str(exc),
            })
            return

          try:
            worker_ref.send_frame(
                FrameType.SHELL_EXEC,
                json.dumps(remote_task, ensure_ascii=False).encode("utf-8"),
            )
          except Exception as exc:
            worker_ref.request_tracker.fail(request_id, str(exc), state="unknown")
            self._audit_reason = "SHELL_FRAME_SUBMISSION_UNCONFIRMED"
            self._reply_json(503, {
                "request_id": request_id,
                "state": "unknown",
                "error": {
                    "code": "SHELL_FRAME_SUBMISSION_UNCONFIRMED",
                    "message": str(exc),
                    "next_step": "Query this request_id; do not submit a new request.",
                },
            })
            return

          default_wait = 10000 if is_async else min(
              max(remote_timeout + 10, 5) * 1000, 300000
          )
          try:
            wait_ms = int(task.get("wait_timeout_ms", default_wait))
          except (TypeError, ValueError):
            wait_ms = default_wait
          wait_ms = max(0, min(wait_ms, 300000))
          result = worker_ref.request_tracker.wait(request_id, wait_ms / 1000.0)
          status_code = (
              202 if result.get("state") in ("pending", "accepted")
              else 503 if result.get("state") == "unknown"
              else 502 if result.get("state") == "failed"
              else 200
          )
          self._reply_json(status_code, result)

        elif self.path in ("/api/v1/shell/kill", "/api/shell/kill"):
          try:
            req = json.loads(raw_body) if raw_body.strip() else {}
          except Exception:
            req = {}
          worker_ref.send_frame(
              FrameType.SHELL_KILL,
              json.dumps(req, ensure_ascii=False).encode("utf-8"),
          )
          self._reply_json(200, {"status": "kill_submitted", "req": req})

        elif self.path in ("/api/v1/shell/tasks", "/api/v1/shell/list", "/api/shell/tasks"):
          worker_ref.send_frame(FrameType.SHELL_LIST, b"{}")
          self._reply_json(200, {
              "status": "list_submitted",
              "hint": "任务列表将通过 SHELL_LIST_RESP 回传并打印到控制台",
          })

        elif self.path == "/api/v1/fs/pull":
          try:
            req_data = json.loads(raw_body)
            remote_path = req_data.get("path", "")
            worker_ref.pull_file_async(remote_path)
            self._reply_json(
                200, {"status": "pulling", "remote_path": remote_path}
            )
          except Exception as e:
            self._reply_json(500, {"error": str(e)})

        elif self.path.startswith("/api/v1/fs/"):
          action = self.path.split("/")[-1]
          try:
            req_data = json.loads(raw_body) if raw_body else {}
          except Exception:
            req_data = {}

          if action != "exec":
            req_data["action"] = action

          res = worker_ref.send_fs_request_sync(
              req_data, timeout=req_data.get("timeout", 15.0)
          )
          self._reply_json(200 if res.get("success", False) else 500, res)

        else:
          self._reply_json(404, {"error": "Not Found"})

    class _TrackedThreadingHTTPServer(ThreadingHTTPServer):
      # Handler threads are daemonized so server_close() never performs an
      # unbounded implicit join. The owner performs an explicit bounded drain.
      daemon_threads = True
      block_on_close = False

      def process_request(self, request, client_address):
        with server_owner._handler_condition:
          if server_owner._shutting_down:
            self.shutdown_request(request)
            return
          server_owner._active_handlers += 1
        try:
          super().process_request(request, client_address)
        except Exception:
          server_owner._handler_finished()
          raise

      def process_request_thread(self, request, client_address):
        try:
          super().process_request_thread(request, client_address)
        finally:
          server_owner._handler_finished()

    def serve():
      try:
        server = _TrackedThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._server = server
        self.port = server.server_address[1]
        self._server_ready.set()
        server.serve_forever()
      except Exception as exc:
        self._server_error = exc
        self._server_ready.set()

    self._server_thread = threading.Thread(
        target=serve, name="AirBridgeHTTPServer", daemon=True
    )
    self._server_thread.start()
    if not self._server_ready.wait(timeout=5.0):
      raise RuntimeError("AirBridge HTTP server did not finish starting")
    if self._server_error is not None:
      raise RuntimeError(f"AirBridge HTTP server failed to start: {self._server_error}")

  def stop(self):
    with self._stop_lock:
      deadline = time.monotonic() + max(0.0, self._shutdown_timeout_seconds)
      with self._handler_condition:
        self._shutting_down = True
        while self._active_handlers:
          remaining = deadline - time.monotonic()
          if remaining <= 0:
            active = self._active_handlers
            # The close was not completed. Resume normal service so the GUI
            # can remain usable while the caller retries a later close.
            self._shutting_down = False
            self._handler_condition.notify_all()
            raise RuntimeError(
                f"AirBridge shutdown timed out with {active} "
                "in-flight HTTP handler(s); the window and API service remain open"
            )
          self._handler_condition.wait(timeout=remaining)

      # The drain completed while new accepted connections were being rejected.
      # It is now safe to stop the serve loop and close the listening socket.
      server = self._server
      if server is not None:
        server.shutdown()
        server.server_close()
        self._server = None

      thread = self._server_thread
      if thread is not None and thread is not threading.current_thread():
        # The drain deadline may already be consumed; allow a small, separate
        # bound for the serve_forever thread to return after shutdown().
        thread.join(timeout=max(1.0, deadline - time.monotonic()))
        if thread.is_alive():
          raise RuntimeError("AirBridge HTTP server thread did not stop")
        self._server_thread = None

      if self._owns_security_store and self.security_store is not None:
        self.security_store.close()
        self.security_store = None


# ==============================================================================
# 现代暗黑工程 GUI 界面
# ==============================================================================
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
"""
