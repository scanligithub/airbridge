# serial_worker.py
# -*- coding: utf-8 -*-
"""Transport/runtime worker implementation, independent of the Qt UI layer."""

from __future__ import annotations

import hashlib
import json
import math
import ntpath
import os
from pathlib import Path
import queue
import serial
import sys
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from artifact_download import ArtifactDownloadError, ArtifactDownloadManager
from artifact_upload import (
    DEFAULT_UPLOAD_CHUNK_SIZE,
    MAX_UPLOAD_CHUNK_SIZE,
    MIN_UPLOAD_CHUNK_SIZE,
    ArtifactUploadError,
    ArtifactUploadManager,
)
from build_identity import evaluate_build_identity, get_build_identity
from capture_tcl_bridge import CaptureTclAdapter
from eda_engine import CadenceVersionManager, EDAExecutor
from fs_engine import FSEngine
from protocol import ABFPFrame, FrameParser, FrameType, MAX_PAYLOAD_LEN
from request_broker import RequestBroker
from rfs_engine import (
    RFSException,
    RFSService,
    WorkspaceRegistry,
    WorkspaceService,
    WORKSPACE_OPERATIONS,
    dispatch_brokered_rfs_request,
    dispatch_brokered_workspace_request,
    validate_relative_path,
)
from request_tracker import (
    RequestTracker,
    RequestTrackerError,
    encode_bounded_json_payload,
)
from runtime_adapter import (
    RuntimeExecutionContext,
    RuntimeExecutionRequest,
    RuntimeProfile,
    create_legacy_runtime_registry,
    select_eda_profile,
)
from runtime_session_protocol import (
    CLIENT_VERSION,
    SESSION_PROTOCOL_ID,
    SessionProtocolError,
    decode_session_message,
    encode_session_message,
    make_session_capabilities,
    make_session_hello,
)
from shell_engine import shell_engine

if TYPE_CHECKING:
    from airbridge_ui import SerialWorkerSignals


class SerialWorker(threading.Thread):

  def __init__(self, signals: SerialWorkerSignals):
    super().__init__(daemon=True)
    self.sig = signals
    self.ser: serial.Serial = None
    self.running = True
    self.tx_high_queue = queue.Queue()  # 高优先级控制帧队列（ACK, NACK, ABORT, HEARTBEAT）
    self.tx_low_queue = queue.Queue()   # 常规数据帧队列（FILE_CHUNK, FS_REQ, EDA等）
    self.parser = FrameParser()
    self.seq_counter = 0
    self.eda_executor = EDAExecutor()
    self.shell_engine = shell_engine
    self.capture_tcl_adapter = CaptureTclAdapter(
        workspace_dir=self.eda_executor.workspace_dir
    )
    self.runtime_registry = create_legacy_runtime_registry(
        lambda: self.eda_executor,
        lambda: self.shell_engine,
    )
    self.runtime_registry.register_adapter(self.capture_tcl_adapter)
    self.runtime_registry.register_profile(
        RuntimeProfile(
            profile_id="capture-tcl-session",
            adapter_id=self.capture_tcl_adapter.adapter_id,
            display_name="OrCAD Capture persistent Tcl Session",
            operations=self.capture_tcl_adapter.operations,
            capabilities=self.capture_tcl_adapter.capabilities,
            execution_mode="persistent-gui-session",
        )
    )
    self.capture_tcl_adapter_registered = True
    # 远程 Shell 输出回调：把 stdout/stderr 实时推回对端
    def _shell_output_cb(task_id: str, stream: str, line: str):
      payload = json.dumps({
          "task_id": task_id,
          "stream": stream,
          "line": line,
      }, ensure_ascii=False).encode("utf-8")
      self.send_frame(FrameType.SHELL_OUTPUT, payload)
    self.shell_engine.set_output_callback(_shell_output_cb)
    self.lock = threading.Lock()

    # Graceful shutdown admission and task/TX accounting.
    self._shutdown_condition = threading.Condition(threading.RLock())
    self.shutting_down = False
    self._shutdown_event = threading.Event()
    self._background_threads = set()
    self._active_background_tasks = 0
    self._tx_inflight = 0
    self._active_outbound_waiters = 0
    self._resources_finalized = False
    self._resource_finalize_error = None
    self._disconnect_requested = False
    self._rx_file_finalizing = False
    self._rx_shutdown_abort_requested = False
    self._rx_abort_notify_peer = False
    self._tx_dropped_on_shutdown = 0

    # 滑动窗口流控（Sliding Window Pipeline）状态管理
    self.file_transfer_abort = False
    self.is_sending_file = False
    self.ack_event = threading.Event()
    self.expected_ack_tag = None

    self.window_lock = threading.Lock()
    self.window_cv = threading.Condition(self.window_lock)
    self.unacked_chunks: Dict[int, Dict[str, Any]] = {}
    self.acked_chunks = set()
    self.window_base = 0
    self.tx_total_chunks = 0
    self.sliding_window_size = 4  # 初始弹性窗口深度 (4KB * 4 = 16KB)，自适应爬升至 16KB~64KB

    self.rx_file_handle = None
    self.rx_file_name = ""
    self.rx_target_dir = ""
    self.rx_filesize = 0
    self.rx_chunk_size = 4096
    self.rx_total_chunks = 0
    self.rx_recv_chunks = 0
    self.rx_received_set = set()
    self.rx_expected_chunk = 0
    self.rx_nak_sent_time: Dict[int, float] = {}
    self.pending_dup_acks: List[Tuple[bytes, float]] = []
    self.default_recv_dir = os.path.abspath("./received_files")
    os.makedirs(self.default_recv_dir, exist_ok=True)

    self.fs_pending_lock = threading.Lock()
    self.fs_pending_requests: Dict[int, Dict[str, Any]] = {}

    # A-side HTTP <-> ABFP waiter correlation.
    self.request_tracker = RequestTracker()

    # B-side durable request admission / deduplication. The Broker remains
    # engine-agnostic; actual execution is resolved through runtime profiles.
    self.request_broker = RequestBroker()

    # Dynamic Agent-Selected Workspaces are process-local Host B state.
    # The protected-path inventory is collected on workspace_open, not at
    # startup, so a missing/invalid security inventory fails closed per request.
    self.workspace_registry = WorkspaceRegistry()
    self.workspace_service = WorkspaceService(self.workspace_registry)
    self.artifact_download_manager = ArtifactDownloadManager()
    self.artifact_upload_manager = ArtifactUploadManager()
    self._active_upload_request_id: Optional[str] = None
    self._active_upload_abort_reason: Optional[str] = None

    # Runtime Session protocol negotiation state. This is transport-level
    # capability discovery only; it does not create or manage Runtime Sessions.
    self.session_protocol_lock = threading.RLock()
    self.session_pending_handshakes: Dict[str, Dict[str, Any]] = {}
    self.session_link_generation = 0
    self.session_handshake_timeout = 1.0
    self.session_pending_retention = 5.0
    self.session_pending_limit = 32
    self.session_negotiation_operation: Optional[Dict[str, Any]] = None
    self.session_auto_negotiation_generation: Optional[int] = None
    self.session_last_peer_message_at: Optional[float] = None
    self.session_last_peer_message_monotonic: Optional[float] = None
    self.session_peer_status: Dict[str, Any] = self._new_session_peer_status("disconnected")

  def _ensure_shutdown_state(self) -> None:
    """Initialize lifecycle primitives for legacy __new__-based test workers."""
    if not hasattr(self, "_shutdown_condition"):
      self._shutdown_condition = threading.Condition(threading.RLock())
    defaults = {
        "shutting_down": False,
        "ser": None,
        "_shutdown_event": threading.Event(),
        "_background_threads": set(),
        "_active_background_tasks": 0,
        "_active_inbound_frames": 0,
        "_active_connection_attempts": 0,
        "_connect_serial_lock": threading.Lock(),
        "_tx_inflight": 0,
        "_active_outbound_waiters": 0,
        "_resources_finalized": False,
        "_resource_finalize_error": None,
        "_disconnect_requested": False,
        "_rx_file_finalizing": False,
        "_rx_shutdown_abort_requested": False,
        "_rx_abort_notify_peer": False,
        "_tx_dropped_on_shutdown": 0,
        "rx_file_handle": None,
        "fs_pending_lock": threading.Lock(),
        "fs_pending_requests": {},
        "tx_high_queue": queue.Queue(),
        "tx_low_queue": queue.Queue(),
        "lock": threading.Lock(),
        "seq_counter": 0,
        "running": True,
        "file_transfer_abort": False,
        "is_sending_file": False,
        "ack_event": threading.Event(),
        "window_cv": threading.Condition(threading.Lock()),
        "session_protocol_lock": threading.RLock(),
        "session_pending_handshakes": {},
        "session_link_generation": 0,
        "session_negotiation_operation": None,
        "session_auto_negotiation_generation": None,
        "session_peer_status": {"state": "disconnected"},
    }
    for name, value in defaults.items():
      if not hasattr(self, name):
        setattr(self, name, value)

  def _is_shutting_down(self) -> bool:
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      return self.shutting_down

  def _worker_shutting_down_result(
      self, action: Optional[str] = None, request_id: Optional[str] = None
  ) -> Dict[str, Any]:
    result = {
        "success": False,
        "state": "shutting_down",
        "request_state": "rejected",
        "error": {
            "code": "WORKER_SHUTTING_DOWN",
            "message": "SerialWorker is shutting down and no longer accepts new work",
        },
    }
    if action is not None:
      result["action"] = action
    if request_id is not None:
      result["request_id"] = request_id
    return result

  def _start_background_task(
      self, target, args: Tuple[Any, ...] = (),
      kwargs: Optional[Dict[str, Any]] = None, name: Optional[str] = None,
  ) -> Optional[threading.Thread]:
    """Atomically admit and register a task for later join during Drain."""
    self._ensure_shutdown_state()
    task_kwargs = dict(kwargs or {})

    def run_registered_task():
      current = threading.current_thread()
      try:
        target(*args, **task_kwargs)
      finally:
        with self._shutdown_condition:
          if current in self._background_threads:
            # Keep the Thread object registered until a Drain waiter joins it;
            # decrementing here alone would expose a tiny still-alive window.
            self._active_background_tasks = max(0, self._active_background_tasks - 1)
          self._shutdown_condition.notify_all()

    with self._shutdown_condition:
      # Reap completed task Thread objects opportunistically during normal
      # operation; Drain performs the definitive join before shutdown.
      for completed_thread in tuple(self._background_threads):
        if not completed_thread.is_alive():
          self._background_threads.discard(completed_thread)
      if self.shutting_down:
        return None
      thread = threading.Thread(
          target=run_registered_task,
          name=name or f"AirBridgeTask-{getattr(target, '__name__', 'worker')}",
          daemon=True,
      )
      self._background_threads.add(thread)
      self._active_background_tasks += 1
      try:
        thread.start()
      except Exception:
        self._background_threads.discard(thread)
        self._active_background_tasks = max(0, self._active_background_tasks - 1)
        self._shutdown_condition.notify_all()
        raise
      self._shutdown_condition.notify_all()
      return thread

  def begin_shutdown(self) -> bool:
    """Close all new-work admission while preserving RX/TX for accepted work."""
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      changed = not self.shutting_down
      self.shutting_down = True
      self._shutdown_event.set()
      if getattr(self, "rx_file_handle", None) is not None:
        # A peer may disappear without sending FILE_END/FILE_ABORT. Request
        # a protocol-level abort; the Worker thread performs the actual close.
        self._rx_shutdown_abort_requested = True
        self._rx_abort_notify_peer = True
      self._shutdown_condition.notify_all()

    self.abort_file_send(force=True)

    # Wake synchronous outbound FS/RFS callers. Their remote outcome is no
    # longer guaranteed once shutdown starts, so settle them as UNKNOWN and
    # let their own finally paths remove the pending correlation entries.
    pending_lock = getattr(self, "fs_pending_lock", None)
    if pending_lock is not None:
      with pending_lock:
        for pending in getattr(self, "fs_pending_requests", {}).values():
          if pending.get("response") is None:
            pending["response"] = {
                "success": False,
                "request_state": "unknown",
                "error": {
                    "code": "TRANSPORT_OUTCOME_UNKNOWN",
                    "message": "SerialWorker shutdown began before the remote response was confirmed",
                },
            }
          pending["event"].set()
    tracker = getattr(self, "request_tracker", None)
    fail_pending = getattr(tracker, "fail_all_pending", None)
    if callable(fail_pending):
      fail_pending("SerialWorker shutdown began before the remote outcome was confirmed")

    # Wake a registered auto-negotiation waiter so its task can exit.
    with self.session_protocol_lock:
      now = time.monotonic()
      for pending in self.session_pending_handshakes.values():
        if pending.get("response") is None:
          pending["response"] = {
              "state": "shutting_down",
              "error": "SerialWorker is shutting down",
          }
          pending["completed_at"] = now
          pending["event"].set()
      operation = self.session_negotiation_operation
      if operation and operation.get("phase") in ("retry_wait", "negotiating"):
        operation["phase"] = "completed"
        operation["completed_at"] = now
      if self.session_peer_status.get("state") == "negotiating":
        previous = self.session_peer_status
        self.session_peer_status = self._new_session_peer_status(
            "unconfirmed",
            generation=previous.get("link_generation"),
            error="SerialWorker is shutting down",
            last_handshake_id=previous.get("last_handshake_id"),
            last_handshake_started_at=previous.get("last_handshake_started_at"),
            last_successful_handshake_at=previous.get("last_successful_handshake_at"),
        )
      self.session_auto_negotiation_generation = None

    started_event = getattr(self, "_started", None)
    if (
        self._rx_shutdown_abort_requested
        and not (started_event and started_event.is_set())
    ):
      if self._rx_abort_notify_peer:
        self.send_frame(FrameType.FILE_ABORT, b"WORKER_SHUTTING_DOWN")
      self._abort_rx_file_receive(
          "worker shutdown cancelled incomplete receive before thread start"
      )
    return changed

  def wait_for_idle(self, timeout: Optional[float] = None) -> bool:
    """Wait for registered tasks to exit, TX to settle, and RX state to close."""
    self._ensure_shutdown_state()
    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    while True:
      threads_to_join = []
      with self._shutdown_condition:
        producers_idle = self._active_background_tasks == 0
        pending_lock = getattr(self, "fs_pending_lock", None)
        if pending_lock is None:
          outbound_idle = True
        else:
          with pending_lock:
            outbound_idle = not getattr(self, "fs_pending_requests", {})
        operations_idle = (
            producers_idle
            and outbound_idle
            and self._active_outbound_waiters == 0
            and self._active_inbound_frames == 0
            and self._active_connection_attempts == 0
        )
        if producers_idle and self._background_threads:
          threads_to_join = list(self._background_threads)

        tasks_idle = operations_idle and not self._background_threads
        tx_idle = (
            self.tx_high_queue.empty()
            and self.tx_low_queue.empty()
            and self._tx_inflight == 0
        )
        rx_idle = (
            getattr(self, "rx_file_handle", None) is None
            and not getattr(self, "_rx_file_finalizing", False)
        )
        # Once shutdown has closed admission, a disconnected serial link can
        # never drain queued frames. After all producers have exited, settle
        # those undeliverable frames as unknown instead of waiting forever.
        started_event = getattr(self, "_started", None)
        worker_started = bool(started_event and started_event.is_set())
        if (
            self.shutting_down
            and operations_idle
            and (not self.is_serial_connected() or not worker_started)
        ):
          for pending_queue in (self.tx_high_queue, self.tx_low_queue):
            while True:
              try:
                pending_queue.get_nowait()
                self._tx_dropped_on_shutdown += 1
              except queue.Empty:
                break
          tx_idle = self._tx_inflight == 0

        if tasks_idle and tx_idle and rx_idle:
          return True

        if not threads_to_join:
          if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
              return False
            self._shutdown_condition.wait(timeout=remaining)
          else:
            self._shutdown_condition.wait()
          continue

      # Join outside the Condition: each registered task has already run its
      # finally block and decremented the active count, and is now returning.
      for task_thread in threads_to_join:
        if task_thread is threading.current_thread():
          return False
        remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
        task_thread.join(timeout=remaining)

      alive_threads = []
      with self._shutdown_condition:
        for task_thread in threads_to_join:
          if not task_thread.is_alive():
            self._background_threads.discard(task_thread)
          else:
            alive_threads.append(task_thread)
        self._shutdown_condition.notify_all()
      if alive_threads and deadline is not None and time.monotonic() >= deadline:
        return False

  def stop(self, timeout: Optional[float] = 5.0) -> bool:
    """Drain first, then stop the loop; a live Worker never has its port force-closed."""
    self._ensure_shutdown_state()
    deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
    self.begin_shutdown()
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    if not self.wait_for_idle(remaining):
      return False

    with self._shutdown_condition:
      self.running = False
      self._shutdown_condition.notify_all()

    started_event = getattr(self, "_started", None)
    if not (started_event and started_event.is_set()):
      # Safe fallback for tests/callers that constructed but never started Thread.
      self._finalize_worker_resources()
      worker_stopped = (
          getattr(self, "ser", None) is None
          and getattr(self, "_resource_finalize_error", None) is None
      )
      if not worker_stopped:
        return False
      remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
      return self._clear_workspace_registry_after_broker_drain(remaining)
    if threading.current_thread() is self:
      return False
    # Only retry here when the thread had already exited before this stop()
    # invocation. The first caller must preserve a failed finalizer for a
    # later explicit retry instead of immediately repeating a driver close.
    worker_was_alive = self.is_alive()
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    self.join(timeout=remaining)
    if not worker_was_alive and not self.is_alive() and (
        getattr(self, "ser", None) is not None
        or getattr(self, "_resource_finalize_error", None) is not None
    ):
      self._finalize_worker_resources()
    worker_stopped = (
        not self.is_alive()
        and getattr(self, "ser", None) is None
        and getattr(self, "_resource_finalize_error", None) is None
    )
    if not worker_stopped:
      return False
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    return self._clear_workspace_registry_after_broker_drain(remaining)

  def _clear_workspace_registry_after_broker_drain(self, timeout: Optional[float]) -> bool:
    """Clear ephemeral Workspaces after Worker work and Broker executions drain."""
    broker = getattr(self, "request_broker", None)
    wait_for_idle = getattr(broker, "wait_for_idle", None)
    if callable(wait_for_idle):
      try:
        if wait_for_idle(timeout=timeout) is not True:
          return False
      except Exception:
        return False
    registry = getattr(self, "workspace_registry", None)
    clear = getattr(registry, "clear_after_drain", None)
    if callable(clear):
      try:
        return clear() is True
      except Exception:
        return False
    return True

  def _finalize_worker_resources(self) -> None:
    """Release resources from run() finally, or locally if the Thread never started."""
    with self._shutdown_condition:
      if self._resources_finalized and getattr(self, "ser", None) is None:
        return
      self._resources_finalized = False
      self.running = False
      self._shutdown_condition.notify_all()

    reason = "SerialWorker stopped before the remote outcome was confirmed"
    tracker = getattr(self, "request_tracker", None)
    if tracker is not None:
      tracker.fail_all_pending(reason)

    pending_lock = getattr(self, "fs_pending_lock", None)
    if pending_lock is not None:
      with pending_lock:
        for pending in getattr(self, "fs_pending_requests", {}).values():
          if pending.get("response") is None:
            pending["response"] = {
                "success": False,
                "request_state": "unknown",
                "error": {
                    "code": "TRANSPORT_OUTCOME_UNKNOWN",
                    "message": reason,
                },
            }
          pending["event"].set()

    self._abort_rx_file_receive("SerialWorker stopped during file receive")

    reset_session_status = getattr(self, "_reset_session_peer_status", None)
    if callable(reset_session_status):
      reset_session_status(reason)

    with self.lock:
      serial_instance = self.ser
      if serial_instance is not None:
        try:
          if getattr(serial_instance, "is_open", False):
            serial_instance.close()
        except Exception as exc:
          self._resource_finalize_error = str(exc)
          logger = getattr(getattr(self, "sig", None), "sig_rx_log", None)
          if logger is not None:
            logger.emit("WARN", f"关闭串口时发生异常，保留句柄供诊断: {exc}")
        else:
          self.ser = None
          self._resource_finalize_error = None

    with self._shutdown_condition:
      self._resources_finalized = (
          getattr(self, "ser", None) is None
          and getattr(self, "_resource_finalize_error", None) is None
      )
      self._shutdown_condition.notify_all()
    connected_signal = getattr(getattr(self, "sig", None), "sig_connected", None)
    if connected_signal is not None:
      connected_signal.emit(False, "串口已关闭（AirBridge 停机）")

  def is_serial_connected(self) -> bool:
    self._ensure_shutdown_state()
    with self.lock:
      serial_instance = getattr(self, "ser", None)
      return serial_instance is not None and bool(
          getattr(serial_instance, "is_open", False)
      )

  def connect_serial(self, port: str, baud: int):
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result("serial.connect")
      self._active_connection_attempts += 1
      self._shutdown_condition.notify_all()

    connected = False
    error_message = None
    candidate = None
    try:
      fail_pending = getattr(getattr(self, "request_tracker", None), "fail_all_pending", None)
      if callable(fail_pending):
        fail_pending("serial connection is being reinitialized")
      self._reset_session_peer_status("serial connection is being reinitialized")

      # Serialize concurrent connects, but never hold _shutdown_condition while
      # opening a driver handle or configuring its buffers.
      with self._connect_serial_lock:
        with self.lock:
          existing_port = self.ser
          if existing_port is not None:
            if getattr(existing_port, "is_open", False):
              raise RuntimeError(
                  "existing serial port is still open; disconnect it before reconnecting"
              )
            self.ser = None

        candidate = serial.Serial(port, baudrate=baud, timeout=0.1)
        if sys.platform == "win32":
          try:
            candidate.set_buffer_size(rx_size=65536, tx_size=65536)
          except Exception:
            pass

        with self.lock:
          self.parser = FrameParser()
          self.ser = candidate

        with self._shutdown_condition:
          shutdown_started = self.shutting_down

        if shutdown_started:
          with self.lock:
            if self.ser is candidate:
              self.ser = None
          try:
            candidate.close()
          except Exception:
            # Preserve an unclosed handle so the Worker finalizer can retry.
            with self.lock:
              if self.ser is None:
                self.ser = candidate
          return self._worker_shutting_down_result("serial.connect")

        connected = True
    except Exception as exc:
      error_message = str(exc)
      if "87" in error_message and baud > 115200:
        error_message += " (主板原生 COM 端口最高仅支持 115200，请调低波特率！)"
    finally:
      with self._shutdown_condition:
        self._active_connection_attempts = max(
            0, self._active_connection_attempts - 1
        )
        self._shutdown_condition.notify_all()

    if connected:
      self.sig.sig_connected.emit(True, f"已连接 {port} @ {baud}")
      self._start_auto_session_negotiation()
      return {"success": True, "state": "connected"}

    self.sig.sig_connected.emit(False, f"连接失败: {error_message or 'unknown error'}")
    return {
        "success": False,
        "state": "disconnected",
        "error": error_message or "serial connection failed",
    }

  def _abort_rx_file_receive(self, reason: str = "serial link disconnected") -> None:
    """Close and remove an incomplete RX file, then wake graceful-shutdown waiters."""
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      self._rx_file_finalizing = True
      rx_handle = getattr(self, "rx_file_handle", None)
      rx_dir = getattr(self, "rx_target_dir", "")
      rx_name = getattr(self, "rx_file_name", "")
      self.rx_file_handle = None
      self.pending_dup_acks = []
      self._rx_shutdown_abort_requested = False
      self._rx_abort_notify_peer = False
    try:
      if rx_handle is not None:
        try:
          rx_handle.close()
        except Exception:
          pass
        if rx_dir and rx_name:
          temp_path = os.path.join(rx_dir, f"_temp_{rx_name}")
          try:
            if os.path.exists(temp_path):
              os.remove(temp_path)
          except Exception:
            pass
      if rx_handle is not None and reason:
        logger = getattr(getattr(self, "sig", None), "sig_rx_log", None)
        if logger is not None:
          logger.emit("WARN", f"接收文件因链路/停机中断，已清理临时文件: {reason}")
    finally:
      with self._shutdown_condition:
        self._rx_file_finalizing = False
        self._shutdown_condition.notify_all()

  def disconnect_serial(self):
    self._ensure_shutdown_state()
    current_thread_is_worker = threading.current_thread() is self
    with self._shutdown_condition:
      if self.shutting_down and not current_thread_is_worker:
        return self._worker_shutting_down_result("serial.disconnect")
      started_event = getattr(self, "_started", None)
      worker_alive = bool(
          started_event and started_event.is_set()
          and self.running and self.is_alive()
      )
      if not current_thread_is_worker and worker_alive:
        # The Worker owns its serial port and RX file handle. Ask run() to
        # perform the disconnect after the current frame handler completes.
        self._disconnect_requested = True
        self._shutdown_condition.notify_all()
        return {"success": True, "state": "disconnect_requested"}

    with self.lock:
      serial_instance = self.ser
      if serial_instance is not None:
        try:
          if getattr(serial_instance, "is_open", False):
            serial_instance.close()
        except Exception as exc:
          logger = getattr(getattr(self, "sig", None), "sig_rx_log", None)
          if logger is not None:
            logger.emit("WARN", f"断开串口失败，保留句柄供后续重试: {exc}")
        else:
          self.ser = None
      self.sig.sig_connected.emit(False, "串口已断开")
    self._abort_rx_file_receive("serial link disconnected")
    self._reset_session_peer_status("serial link disconnected")
    self.request_tracker.fail_all_pending("serial link disconnected")
    return {"success": True, "state": "disconnected"}

  def _new_session_peer_status(
      self,
      state: str,
      generation: Optional[int] = None,
      error: Optional[str] = None,
      last_handshake_id: Optional[str] = None,
      **values: Any,
  ) -> Dict[str, Any]:
    now = time.time()
    status = {
        "state": state,
        "negotiated": state == "negotiated",
        "protocol": SESSION_PROTOCOL_ID,
        "supported_protocols": [],
        "features": [],
        "profiles": [],
        "max_frame_payload": None,
        "peer_version": None,
        "peer_build_identity": None,
        "last_handshake_id": last_handshake_id,
        "error": error,
        "link_generation": self.session_link_generation if generation is None else generation,
        "state_updated_at": now,
        "last_handshake_started_at": None,
        "last_successful_handshake_at": None,
        "handshake_duration_ms": None,
        "peer_capabilities_fresh": False,
    }
    status.update(values)
    return status

  def _expire_session_handshakes_locked(
      self,
      now: Optional[float] = None,
      force_message_id: Optional[str] = None,
  ) -> None:
    """Settle expired attempts and prune completed records; caller holds session_protocol_lock."""
    current = time.monotonic() if now is None else now
    for message_id, pending in list(self.session_pending_handshakes.items()):
      if pending.get("response") is None and (
          current >= pending.get("deadline_monotonic", current + 1.0)
          or message_id == force_message_id
      ):
        response = {
            "state": "unconfirmed",
            "error": "peer did not answer the capability handshake",
        }
        pending["response"] = response
        pending["completed_at"] = current
        pending["event"].set()
        operation = self.session_negotiation_operation
        if (
            operation
            and operation.get("operation_id") == pending.get("operation_id")
        ):
          operation["phase"] = "completed"
          operation["completed_at"] = current
          operation["current_message_id"] = message_id
        if (
            self.session_peer_status.get("last_handshake_id") == message_id
            and self.session_peer_status.get("link_generation") == pending.get("generation")
            and self.session_peer_status.get("state") == "negotiating"
        ):
          previous = self.session_peer_status
          self.session_peer_status = self._new_session_peer_status(
              "unconfirmed",
              generation=pending.get("generation"),
              error=response["error"],
              last_handshake_id=message_id,
              last_handshake_started_at=previous.get("last_handshake_started_at"),
              last_successful_handshake_at=previous.get("last_successful_handshake_at"),
              handshake_duration_ms=max(
                  0.0,
                  (current - pending.get("started_monotonic", current)) * 1000.0,
              ),
          )
      completed_at = pending.get("completed_at")
      if completed_at is not None and current - completed_at >= self.session_pending_retention:
        self.session_pending_handshakes.pop(message_id, None)

    operation = self.session_negotiation_operation
    if (
        operation
        and operation.get("phase") == "completed"
        and current - operation.get("completed_at", current) >= self.session_pending_retention
    ):
      if self.session_negotiation_operation is operation:
        self.session_negotiation_operation = None

  def _settle_session_negotiation_failure_locked(
      self,
      operation_id: str,
      generation: int,
      state: str,
      error: Optional[str],
      message_id: Optional[str] = None,
  ) -> None:
    """Finish a failed attempt without leaving a stale negotiating snapshot."""
    operation = self.session_negotiation_operation
    if (
        not operation
        or operation.get("operation_id") != operation_id
        or operation.get("generation") != generation
    ):
      return

    operation["phase"] = "completed"
    operation["completed_at"] = time.monotonic()

    status = self.session_peer_status
    if (
        status.get("link_generation") != generation
        or status.get("state") != "negotiating"
        or (
            message_id is not None
            and status.get("last_handshake_id") not in (None, message_id)
        )
    ):
      return

    self.session_peer_status = self._new_session_peer_status(
        "disconnected" if state == "disconnected" else "unconfirmed",
        generation=generation,
        error=error or state,
        last_handshake_id=message_id or status.get("last_handshake_id"),
        last_handshake_started_at=status.get("last_handshake_started_at"),
        last_successful_handshake_at=status.get("last_successful_handshake_at"),
    )

  def _reset_session_peer_status(self, reason: str):
    pending = []
    with self.session_protocol_lock:
      self.session_link_generation += 1
      pending = list(self.session_pending_handshakes.values())
      self.session_pending_handshakes.clear()
      self.session_negotiation_operation = None
      self.session_auto_negotiation_generation = None
      self.session_last_peer_message_at = None
      self.session_last_peer_message_monotonic = None
      self.session_peer_status = self._new_session_peer_status(
          "disconnected", generation=self.session_link_generation, error=reason
      )
    for item in pending:
      item["response"] = {"state": "disconnected", "error": reason}
      item["completed_at"] = time.monotonic()
      item["event"].set()

  def get_session_peer_status(self) -> Dict[str, Any]:
    with self.session_protocol_lock:
      self._expire_session_handshakes_locked()
      status = dict(self.session_peer_status)
      status["supported_protocols"] = list(status.get("supported_protocols", []))
      status["features"] = list(status.get("features", []))
      status["profiles"] = list(status.get("profiles", []))
      identity = status.get("peer_build_identity")
      status["peer_build_identity"] = dict(identity) if isinstance(identity, dict) else None
      local_identity = get_build_identity()
      build_evaluation = evaluate_build_identity(
          local_identity, status["peer_build_identity"]
      )
      status["local_build_identity"] = dict(local_identity)
      status["build_identity_status"] = build_evaluation["status"]
      status["build_identity_reason"] = build_evaluation["reason"]
      status["build_identity_differences"] = list(build_evaluation["differences"])
      status["last_peer_message_at"] = self.session_last_peer_message_at
      if self.session_last_peer_message_monotonic is None:
        status["peer_activity_age_ms"] = None
      else:
        status["peer_activity_age_ms"] = max(
            0.0,
            (time.monotonic() - self.session_last_peer_message_monotonic) * 1000.0,
        )
      status["can_create_session"] = (
          status.get("state") == "negotiated"
          and status.get("negotiated") is True
          and status.get("peer_capabilities_fresh") is True
          and "session.create" in status["features"]
      )
      return status

  def _begin_session_negotiation_attempt(
      self,
      generation: int,
      operation_id: str,
      timeout: Optional[float] = None,
      waiter_expected: bool = True,
  ) -> Dict[str, Any]:
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result("session.negotiate")
      return self._begin_session_negotiation_attempt_admitted(
          generation, operation_id, timeout, waiter_expected
      )

  def _begin_session_negotiation_attempt_admitted(
      self,
      generation: int,
      operation_id: str,
      timeout: Optional[float] = None,
      waiter_expected: bool = True,
  ) -> Dict[str, Any]:
    envelope = make_session_hello(CLIENT_VERSION)
    message_id = envelope["message_id"]
    try:
      payload = encode_session_message(FrameType.SESSION_HELLO, envelope)
    except SessionProtocolError as exc:
      return {"success": False, "state": "failed", "error": str(exc)}

    now = time.monotonic()
    timeout_value = self.session_handshake_timeout if timeout is None else max(0.0, timeout)
    with self.lock:
      connected = self.ser is not None and bool(getattr(self.ser, "is_open", False))
      if not connected:
        return {"success": False, "state": "disconnected", "error": "serial link is not connected"}
      with self.session_protocol_lock:
        self._expire_session_handshakes_locked(now)
        if generation != self.session_link_generation:
          return {"success": False, "state": "stale", "error": "serial link generation changed"}
        operation = self.session_negotiation_operation
        if (
            not operation
            or operation.get("operation_id") != operation_id
            or operation.get("generation") != generation
            or operation.get("phase") not in ("retry_wait", "negotiating")
        ):
          return {"success": False, "state": "stale", "error": "negotiation operation is no longer active"}
        if operation.get("phase") == "negotiating":
          current_id = operation.get("current_message_id")
          return {
              "success": True,
              "state": "negotiating",
              "operation_id": operation_id,
              "message_id": current_id,
              "attached": True,
          }
        if len(self.session_pending_handshakes) >= self.session_pending_limit:
          return {"success": False, "state": "busy", "error": "too many pending handshakes"}

        started_at = time.time()
        operation["phase"] = "negotiating"
        operation["current_message_id"] = message_id
        operation["attempt_started_monotonic"] = now
        self.session_pending_handshakes[message_id] = {
            "event": threading.Event(),
            "response": None,
            "generation": generation,
            "operation_id": operation_id,
            "owner": operation.get("owner", "manual"),
            "waiter_expected": waiter_expected,
            "waiter_attached": False,
            "started_monotonic": now,
            "deadline_monotonic": now + timeout_value,
            "completed_at": None,
        }
        previous_success = self.session_peer_status.get("last_successful_handshake_at")
        self.session_peer_status = self._new_session_peer_status(
            "negotiating",
            generation=generation,
            last_handshake_id=message_id,
            last_handshake_started_at=started_at,
            last_successful_handshake_at=previous_success,
        )
    try:
      self.send_frame(FrameType.SESSION_HELLO, payload)
    except Exception:
      with self.session_protocol_lock:
        pending = self.session_pending_handshakes.get(message_id)
        if pending and pending.get("response") is None:
          pending["response"] = {
              "state": "unconfirmed",
              "error": "failed to submit SESSION_HELLO",
          }
          pending["completed_at"] = time.monotonic()
          pending["event"].set()
        self._settle_session_negotiation_failure_locked(
            operation_id,
            generation,
            "unconfirmed",
            "failed to submit SESSION_HELLO",
            message_id,
        )
      raise
    return {
        "success": True,
        "state": "negotiating",
        "operation_id": operation_id,
        "message_id": message_id,
        "attached": False,
    }

  def begin_session_negotiation(
      self,
      expected_generation: Optional[int] = None,
      timeout: Optional[float] = None,
      waiter_expected: bool = True,
  ) -> Dict[str, Any]:
    if self._is_shutting_down():
      return self._worker_shutting_down_result("session.negotiate")
    if not self.is_serial_connected():
      return {"success": False, "state": "disconnected", "error": "serial link is not connected"}
    with self.session_protocol_lock:
      self._expire_session_handshakes_locked()
      generation = self.session_link_generation
      if expected_generation is not None and expected_generation != generation:
        return {"success": False, "state": "stale", "error": "serial link generation changed"}
      operation = self.session_negotiation_operation
      if operation and operation.get("generation") == generation and operation.get("phase") in (
          "negotiating", "retry_wait"
      ):
        return {
            "success": True,
            "state": "negotiating",
            "operation_id": operation["operation_id"],
            "message_id": operation.get("current_message_id"),
            "attached": True,
        }
      operation_id = str(uuid.uuid4())
      self.session_negotiation_operation = {
          "operation_id": operation_id,
          "generation": generation,
          "owner": "manual",
          "phase": "retry_wait",
          "current_message_id": None,
          "started_at": time.time(),
          "peer_hello_seen": False,
      }
      previous_success = self.session_peer_status.get("last_successful_handshake_at")
      self.session_peer_status = self._new_session_peer_status(
          "negotiating",
          generation=generation,
          last_successful_handshake_at=previous_success,
          last_handshake_started_at=time.time(),
      )
    result = self._begin_session_negotiation_attempt(
        generation, operation_id, timeout=timeout,
        waiter_expected=waiter_expected,
    )
    if not result.get("success"):
      with self.session_protocol_lock:
        self._settle_session_negotiation_failure_locked(
            operation_id,
            generation,
            result.get("state", "failed"),
            result.get("error") or result.get("state", "negotiation failed"),
            result.get("message_id"),
        )
    return result

  def _wait_session_negotiation(
      self, message_id: Optional[str], timeout: float
  ) -> Dict[str, Any]:
    if not message_id:
      return self.get_session_peer_status()
    with self.session_protocol_lock:
      self._expire_session_handshakes_locked()
      pending = self.session_pending_handshakes.get(message_id)
      if pending is not None:
        pending["waiter_attached"] = True
    if pending is None:
      return {"success": False, "state": "unknown", "error": "handshake is no longer pending"}

    if not pending["event"].wait(timeout=max(0.0, timeout)):
      with self.session_protocol_lock:
        self._expire_session_handshakes_locked(force_message_id=message_id)
    with self.session_protocol_lock:
      pending = self.session_pending_handshakes.get(message_id, pending)
      response = pending.get("response")
      self.session_pending_handshakes.pop(message_id, None)
    if response:
      if response.get("state") == "disconnected":
        return {"success": False, **response}
      return {
          "success": response.get("state") == "negotiated",
          "state": response.get("state"),
          "negotiated": response.get("state") == "negotiated",
          "message_id": message_id,
          "peer_capabilities": response.get("payload", {}),
          "error": response.get("error"),
      }
    return self.get_session_peer_status()

  def _start_auto_session_negotiation(self):
    self._ensure_shutdown_state()
    with self.session_protocol_lock:
      generation = self.session_link_generation
      self._expire_session_handshakes_locked()
      operation = self.session_negotiation_operation
      if operation and operation.get("generation") == generation and operation.get("phase") in (
          "negotiating", "retry_wait"
      ):
        return False
      operation_id = str(uuid.uuid4())
      self.session_negotiation_operation = {
          "operation_id": operation_id,
          "generation": generation,
          "owner": "auto",
          "phase": "retry_wait",
          "current_message_id": None,
          "started_at": time.time(),
          "peer_hello_seen": False,
      }
      previous_success = self.session_peer_status.get("last_successful_handshake_at")
      self.session_peer_status = self._new_session_peer_status(
          "negotiating",
          generation=generation,
          last_successful_handshake_at=previous_success,
          last_handshake_started_at=time.time(),
      )
      self.session_auto_negotiation_generation = generation
    thread = self._start_background_task(
        self._auto_negotiate_session_peer,
        args=(generation, operation_id),
        name="AirBridgeSessionNegotiation",
    )
    if thread is None:
      with self.session_protocol_lock:
        operation = self.session_negotiation_operation
        if operation and operation.get("operation_id") == operation_id:
          operation["phase"] = "completed"
          operation["completed_at"] = time.monotonic()
        if self.session_auto_negotiation_generation == generation:
          self.session_auto_negotiation_generation = None
        self.session_peer_status = self._new_session_peer_status(
            "unconfirmed", generation=generation,
            error="SerialWorker is shutting down",
        )
      return False
    return True

  def _auto_negotiate_session_peer(
      self, generation: int, operation_id: Optional[str] = None
  ):
    if operation_id is None:
      with self.session_protocol_lock:
        operation = self.session_negotiation_operation
        if not operation or operation.get("generation") != generation:
          return
        operation_id = operation.get("operation_id")
    try:
      for attempt in range(1, 4):
        if self._is_shutting_down():
          return
        with self.session_protocol_lock:
          if generation != self.session_link_generation:
            return
          operation = self.session_negotiation_operation
          if (
              not operation
              or operation.get("operation_id") != operation_id
              or operation.get("phase") not in ("retry_wait", "negotiating")
          ):
            return
          operation["phase"] = "retry_wait"
          operation["current_message_id"] = None
        submitted = self._begin_session_negotiation_attempt(
            generation, operation_id, timeout=self.session_handshake_timeout
        )
        if not submitted.get("success"):
          with self.session_protocol_lock:
            self._settle_session_negotiation_failure_locked(
                operation_id,
                generation,
                submitted.get("state", "failed"),
                submitted.get("error") or submitted.get("state", "negotiation failed"),
                submitted.get("message_id"),
            )
          return
        status = self._wait_session_negotiation(
            submitted.get("message_id"), timeout=self.session_handshake_timeout
        )
        if self._is_shutting_down():
          return
        with self.session_protocol_lock:
          if generation != self.session_link_generation:
            return
          operation = self.session_negotiation_operation
          if not operation or operation.get("operation_id") != operation_id:
            return
        if status.get("state") == "negotiated":
          self.sig.sig_rx_log.emit(
              "INFO",
              "Runtime Session protocol handshake complete; features=" +
              ",".join(status.get("peer_capabilities", {}).get("features", [])),
          )
          return
        if status.get("state") in ("no_common_protocol", "handshake_not_supported"):
          self.sig.sig_rx_log.emit(
              "WARN", "对端未声明可用的 Runtime Session 握手能力。"
          )
          return
        if status.get("state") == "disconnected":
          return
        if attempt < 3:
          with self.session_protocol_lock:
            operation = self.session_negotiation_operation
            if operation and operation.get("operation_id") == operation_id:
              operation["phase"] = "retry_wait"
              operation["current_message_id"] = None
          self._shutdown_event.wait(0.25)
      self.sig.sig_rx_log.emit(
          "WARN",
          "Runtime Session 能力协商未得到确认；对端可能是旧版本，也可能是链路暂时无响应。",
      )
    finally:
      with self.session_protocol_lock:
        operation = self.session_negotiation_operation
        if operation and operation.get("operation_id") == operation_id:
          operation["phase"] = "completed"
          operation["completed_at"] = time.monotonic()
        current_operation = self.session_negotiation_operation
        if (
            self.session_auto_negotiation_generation == generation
            and current_operation
            and current_operation.get("operation_id") == operation_id
        ):
          self.session_auto_negotiation_generation = None

  def _handle_session_hello(self, frame: ABFPFrame):
    try:
      hello = decode_session_message(FrameType.SESSION_HELLO, frame.payload)
      response = make_session_capabilities(hello["message_id"], CLIENT_VERSION)
      encoded = encode_session_message(FrameType.SESSION_CAPABILITIES, response)
      self.send_frame(FrameType.SESSION_CAPABILITIES, encoded)

      start_recovery = False
      with self.session_protocol_lock:
        operation = self.session_negotiation_operation
        current_pending_exists = any(
            item.get("generation") == self.session_link_generation
            and (
                item.get("response") is None
                or (
                    item.get("waiter_expected", True)
                    and item.get("response", {}).get("state")
                    not in ("unconfirmed", "disconnected")
                )
            )
            for item in self.session_pending_handshakes.values()
        )
        if current_pending_exists or (
            operation
            and operation.get("generation") == self.session_link_generation
            and operation.get("phase") in ("negotiating", "retry_wait")
        ):
          if operation and operation.get("generation") == self.session_link_generation:
            operation["peer_hello_seen"] = True
        elif self.session_peer_status.get("state") in (
            "unconfirmed", "negotiated", "no_common_protocol", "handshake_not_supported"
        ):
          previous_success = self.session_peer_status.get("last_successful_handshake_at")
          self.session_peer_status = self._new_session_peer_status(
              "negotiating",
              generation=self.session_link_generation,
              last_successful_handshake_at=previous_success,
          )
          start_recovery = True
      if start_recovery:
        self.sig.sig_rx_log.emit(
            "INFO",
            "收到对端 Runtime Session HELLO；重新发起能力协商以刷新对端构建身份。",
        )
        self._start_auto_session_negotiation()
    except SessionProtocolError as exc:
      self.sig.sig_rx_log.emit("WARN", f"Runtime Session HELLO 无效: {exc}")

  def _handle_session_capabilities(self, frame: ABFPFrame):
    try:
      capabilities = decode_session_message(
          FrameType.SESSION_CAPABILITIES, frame.payload
      )
    except SessionProtocolError as exc:
      self.sig.sig_rx_log.emit("WARN", f"Runtime Session CAPABILITIES 无效: {exc}")
      return

    correlation_id = capabilities.get("correlation_id")
    with self.session_protocol_lock:
      self._expire_session_handshakes_locked()
      pending = self.session_pending_handshakes.get(correlation_id)
      if (
          pending is None
          or pending.get("generation") != self.session_link_generation
          or pending.get("response") is not None
          or time.monotonic() >= pending.get("deadline_monotonic", 0.0)
      ):
        self.sig.sig_rx_log.emit(
            "WARN", "收到未关联或已过期的 Runtime Session CAPABILITIES，已忽略。"
        )
        return
      payload = capabilities["payload"]
      supported = payload.get("supported_protocols", [])
      features = list(payload.get("features", []))
      protocol_common = SESSION_PROTOCOL_ID in supported
      handshake_supported = "handshake" in features
      common = protocol_common and handshake_supported
      if common:
        state = "negotiated"
      elif not protocol_common:
        state = "no_common_protocol"
      else:
        state = "handshake_not_supported"

      now = time.monotonic()
      operation = self.session_negotiation_operation
      if (
          operation
          and operation.get("operation_id") == pending.get("operation_id")
          and operation.get("generation") == pending.get("generation")
      ):
        operation["phase"] = "completed"
        operation["completed_at"] = now
      previous_success = self.session_peer_status.get("last_successful_handshake_at")
      started_at = self.session_peer_status.get("last_handshake_started_at")
      duration = max(0.0, (now - pending.get("started_monotonic", now)) * 1000.0)
      if self.session_peer_status.get("last_handshake_id") == correlation_id:
        self.session_peer_status = self._new_session_peer_status(
            state,
            generation=pending.get("generation"),
            error=None if common else state,
            last_handshake_id=correlation_id,
            supported_protocols=list(supported),
            features=features,
            profiles=list(payload.get("profiles", [])),
            max_frame_payload=payload.get("max_frame_payload"),
            peer_version=payload.get("server_version"),
            peer_build_identity=payload.get("build_identity"),
            last_handshake_started_at=started_at,
            last_successful_handshake_at=time.time() if common else previous_success,
            handshake_duration_ms=duration,
            peer_capabilities_fresh=common,
        )
      pending["response"] = {"state": state, "payload": payload}
      pending["completed_at"] = now
      pending["event"].set()

  def send_frame(self, frame_type: int, payload: bytes = b""):
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      self.seq_counter = (self.seq_counter + 1) & 0xFFFF
      frame = ABFPFrame(frame_type, self.seq_counter, payload)
      # Internal responses and control frames remain admissible during Drain.
      if frame_type in (
          FrameType.ACK,
          FrameType.NACK,
          FrameType.FILE_ABORT,
          FrameType.HEARTBEAT,
          FrameType.SESSION_HELLO,
          FrameType.SESSION_CAPABILITIES,
      ):
        self.tx_high_queue.put(frame)
      else:
        self.tx_low_queue.put(frame)
      self._shutdown_condition.notify_all()

  def send_fs_request_sync(
      self, req_dict: Dict[str, Any], timeout: float = 15.0
  ) -> Dict[str, Any]:
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result(req_dict.get("action"))
      wait_event = threading.Event()
      with self.fs_pending_lock:
        req_id = int(time.time() * 1000) & 0x7FFFFFFF
        while req_id in self.fs_pending_requests:
          req_id = (req_id + 1) & 0x7FFFFFFF
        req_dict["req_id"] = req_id
        self.fs_pending_requests[req_id] = {
            "event": wait_event,
            "response": None,
        }
      try:
        compressed_payload = FSEngine.pack_payload(req_dict)
        self.send_frame(FrameType.FS_REQUEST, compressed_payload)
      except Exception as exc:
        with self.fs_pending_lock:
          self.fs_pending_requests.pop(req_id, None)
        self._shutdown_condition.notify_all()
        return {
            "success": False,
            "request_state": "unknown",
            "action": req_dict.get("action"),
            "error": {
                "code": "TRANSPORT_SUBMISSION_UNKNOWN",
                "message": str(exc),
            },
        }

    ok = wait_event.wait(timeout=timeout)
    with self.fs_pending_lock:
      data = self.fs_pending_requests.pop(req_id, None)
    with self._shutdown_condition:
      self._shutdown_condition.notify_all()

    if not ok or not data or not data["response"]:
      return {
          "success": False,
          "error": f"远程调用超时 ({timeout}s) 或对端无响应",
          "action": req_dict.get("action"),
      }
    return data["response"]

  def send_rfs_request_sync(
      self, request: Dict[str, Any], timeout: float = 15.0
  ) -> Dict[str, Any]:
    """Send one UUID-correlated RFS operation and track its lifetime for Drain.

    A timeout is UNKNOWN, never FAILED. A caller may explicitly invoke this
    method again with the same request_id and identical operation payload;
    the B-side RequestBroker enforces de-duplication.
    """
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result(
            request.get("rfs_action"), request.get("request_id")
        )
      self._active_outbound_waiters += 1
      self._shutdown_condition.notify_all()
    try:
      return self._send_rfs_request_sync_admitted(request, timeout)
    finally:
      with self._shutdown_condition:
        self._active_outbound_waiters = max(0, self._active_outbound_waiters - 1)
        self._shutdown_condition.notify_all()

  def _send_rfs_request_sync_admitted(
      self, request: Dict[str, Any], timeout: float = 15.0
  ) -> Dict[str, Any]:
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result(
            request.get("rfs_action"), request.get("request_id")
        )
    outgoing = dict(request)
    operation = outgoing.get("rfs_action")
    request_id = outgoing.get("request_id")
    try:
      request_id = self.request_tracker.validate_request_id(request_id)
    except RequestTrackerError as exc:
      return {
          "request_id": request_id,
          "request_state": "failed",
          "success": False,
          "error": {"code": "INVALID_REQUEST_ID", "message": str(exc)},
      }
    if not isinstance(operation, str) or not operation:
      return {
          "request_id": request_id,
          "request_state": "failed",
          "success": False,
          "error": {"code": "INVALID_OPERATION", "message": "rfs_action is required"},
      }

    kind = f"rfs.{operation}"
    previous = self.request_tracker.get(request_id)
    if previous.get("state") == "not_found":
      try:
        self.request_tracker.register(request_id, kind)
      except RequestTrackerError as exc:
        return {
            "request_id": request_id,
            "request_state": "unknown",
            "success": False,
            "error": {"code": "REQUEST_TRACKER_ERROR", "message": str(exc)},
        }
    elif previous.get("state") == "unknown":
      if not self.request_tracker.retry_unknown(request_id, kind):
        return {
            "request_id": request_id,
            "request_state": "unknown",
            "success": False,
            "error": {"code": "REQUEST_RETRY_REJECTED", "message": "UNKNOWN request could not be re-armed"},
        }
    elif previous.get("state") != "pending":
      cached = previous.get("result")
      if isinstance(cached, dict):
        return cached
      return {
          "request_id": request_id,
          "request_state": previous.get("state", "unknown"),
          "success": previous.get("state") in ("completed", "accepted"),
          "error": previous.get("error"),
      }
    else:
      # An existing caller already owns the active transport attempt.
      return {
          "request_id": request_id,
          "request_state": "running",
          "success": True,
      }

    wait_event = threading.Event()
    req_id = None
    with self.fs_pending_lock:
      req_id = int(time.time() * 1000) & 0x7FFFFFFF
      while req_id in self.fs_pending_requests:
        req_id = (req_id + 1) & 0x7FFFFFFF
      outgoing["action"] = "rfs"
      outgoing["request_id"] = request_id
      outgoing["req_id"] = req_id
      self.fs_pending_requests[req_id] = {
          "event": wait_event,
          "response": None,
          "request_id": request_id,
      }

    try:
      compressed_payload = FSEngine.pack_payload(outgoing)
      with self._shutdown_condition:
        if self.shutting_down:
          with self.fs_pending_lock:
            self.fs_pending_requests.pop(req_id, None)
          self.request_tracker.fail(
              request_id,
              "SerialWorker began shutdown before the RFS frame was queued",
              state="unknown",
          )
          return self._worker_shutting_down_result(operation, request_id)
        self.send_frame(FrameType.FS_REQUEST, compressed_payload)
    except Exception as exc:
      with self.fs_pending_lock:
        self.fs_pending_requests.pop(req_id, None)
      self.request_tracker.fail(
          request_id, f"RFS request submission outcome is unknown: {exc}", state="unknown"
      )
      return {
          "request_id": request_id,
          "request_state": "unknown",
          "success": False,
          "error": {"code": "TRANSPORT_SUBMISSION_UNKNOWN", "message": str(exc)},
      }

    deadline = time.monotonic() + max(0.0, float(timeout))
    tracked = self.request_tracker.wait(
        request_id, max(0.0, deadline - time.monotonic())
    )
    if tracked.get("state") == "pending":
      # A transport timeout is never a business FAILED. The logical request
      # may have reached B; keep the same UUID available for explicit retry.
      self.request_tracker.fail(
          request_id, "RFS response deadline elapsed; remote outcome is unknown",
          state="unknown",
      )
      tracked = self.request_tracker.get(request_id)

    with self.fs_pending_lock:
      self.fs_pending_requests.pop(req_id, None)

    result = tracked.get("result")
    if isinstance(result, dict):
      return result
    state = tracked.get("state", "unknown")
    return {
        "request_id": request_id,
        "request_state": state if state != "not_found" else "unknown",
        "success": state in ("completed", "accepted"),
        "error": tracked.get("error") or {
            "code": "RFS_OUTCOME_UNKNOWN",
            "message": "remote RFS result was not confirmed before timeout or tracker expiry",
        },
    }

  def abort_file_send(self, force: bool = False):
    if force or self.is_sending_file:
      self.file_transfer_abort = True
      with self.window_cv:
        self.window_cv.notify_all()
      self.ack_event.set()

  def _on_chunk_ack_received(self, chunk_idx: int):
    """滑动窗口 ACK 响应回调：推进窗口右滑，并自适应测量 RTT 进行弹性伸缩"""
    with self.window_cv:
      if chunk_idx not in self.acked_chunks:
        self.acked_chunks.add(chunk_idx)
        info = self.unacked_chunks.pop(chunk_idx, None)

        # 动态自适应 RTT 测速：自动识别 USB CDC 高速通道与慢速物理串口
        if info and info.get("tx_time", 0.0) > 0.0:
          rtt = time.time() - info["tx_time"]
          if rtt < 0.08:
            # 极低延时 (<80ms)，判定为 USB CDC / 虚拟串口高速通道，逐步放开窗口
            if self.sliding_window_size < 16:
              self.sliding_window_size += 1
          elif rtt > 0.35:
            # 较长延时 (>350ms)，判定为 115200 等窄带物理串口，收敛窗口以减轻信道压力
            if self.sliding_window_size > 4:
              self.sliding_window_size = 4

        while self.window_base in self.acked_chunks:
          self.window_base += 1
        if self.tx_total_chunks > 0:
          self.sig.sig_file_progress.emit(len(self.acked_chunks), self.tx_total_chunks)
        self.window_cv.notify_all()

  def _on_chunk_nack_received(self, chunk_idx: int):
    """收到对端 NAK 快速负确认：无需等待 2.5s 超时，毫秒级就地重传缺失分片"""
    with self.window_cv:
      if chunk_idx in self.unacked_chunks:
        info = self.unacked_chunks[chunk_idx]
        if info["retries"] < 5:
          info["retries"] += 1
          info["tx_time"] = 0.0  # 重新入队，等待物理硬件真正写出时刷新时间戳
          payload_to_resend = info["payload"]
          retries = info["retries"]
          self.sig.sig_rx_log.emit(
              "WARN", f"[BLE快速重传] 收到对端 NAK，立刻重传分片 #{chunk_idx} ({retries}/5)..."
          )
          self.send_frame(FrameType.FILE_CHUNK, payload_to_resend)
          # 发生丢包时动态收敛窗口，保护弱网/蓝牙信道
          if self.sliding_window_size > 4:
            self.sliding_window_size = 4

  def pull_workspace_artifact_async(
      self,
      *,
      request_id: str,
      workspace_id: str,
      relative_path: str,
      owner_agent_id: str,
      target_path: str,
      local_root_id: str,
      local_relative_path: str,
      expected_sha256: Optional[str] = None,
      max_file_bytes: Optional[int] = None,
      overwrite: bool = False,
  ) -> Dict[str, Any]:
    """Initiate a fast binary Artifact download from a Host-B Workspace into Host-A staging."""
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result("artifact.download")
      if self.rx_file_handle is not None:
        return {
            "success": False,
            "state": "not_submitted",
            "error": {
                "code": "ARTIFACT_TRANSFER_BUSY",
                "message": "another file receive is currently active",
            },
        }
      try:
        self.artifact_download_manager.start(
            request_id=request_id,
            local_root_id=local_root_id,
            local_relative_path=local_relative_path,
            target_path=target_path,
            expected_sha256=expected_sha256,
            max_file_bytes=max_file_bytes,
            overwrite=overwrite,
        )
      except ArtifactDownloadError as exc:
        return {
            "success": False,
            "state": "not_submitted",
            "error": exc.as_error(),
        }
      try:
        self.request_tracker.register(request_id, "artifact.download")
      except RequestTrackerError as exc:
        self.artifact_download_manager.on_abort(str(exc))
        return {
            "success": False,
            "state": "not_submitted",
            "error": {"code": "INVALID_REQUEST_ID", "message": str(exc)},
        }
      try:
        payload = json.dumps({
            "request_id": request_id,
            "workspace_id": workspace_id,
            "owner_agent_id": owner_agent_id,
            "relative_path": relative_path,
            "accept_compression": "zlib",
        }).encode("utf-8")
        self.send_frame(FrameType.FILE_PULL_REQ, payload)
      except Exception as exc:
        self.artifact_download_manager.on_abort(str(exc))
        self.request_tracker.fail(request_id, f"ARTIFACT_SEND_FAILED: {exc}")
        return {
            "success": False,
            "state": "failed",
            "error": {"code": "ARTIFACT_SEND_FAILED", "message": str(exc)},
        }
    return {
        "success": True,
        "request_id": request_id,
        "state": "accepted",
        "kind": "artifact.download",
    }

  def push_workspace_artifact_async(
      self,
      *,
      request_id: str,
      source_path: str,
      workspace_id: str,
      owner_agent_id: str,
      relative_path: str,
      expected_sha256: Optional[str] = None,
      overwrite: bool = False,
      compression: str = "auto",
      chunk_size: int = DEFAULT_UPLOAD_CHUNK_SIZE,
      max_file_bytes: Optional[int] = None,
  ) -> Dict[str, Any]:
    """Initiate a fast binary Artifact upload from Host-A staging into a Host-B Workspace."""
    self._ensure_shutdown_state()
    if not (MIN_UPLOAD_CHUNK_SIZE <= int(chunk_size) <= MAX_UPLOAD_CHUNK_SIZE):
      return {
          "success": False,
          "state": "not_submitted",
          "error": {
              "code": "INVALID_ARGUMENT",
              "message": f"chunk_size must be in [{MIN_UPLOAD_CHUNK_SIZE}, {MAX_UPLOAD_CHUNK_SIZE}]",
          },
      }
    if compression not in ("auto", "zlib", "none"):
      return {
          "success": False,
          "state": "not_submitted",
          "error": {
              "code": "INVALID_ARGUMENT",
              "message": "compression must be 'auto', 'zlib', or 'none'",
          },
      }
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result("artifact.upload")
      if self.is_sending_file or self.artifact_download_manager.has_active():
        return {
            "success": False,
            "state": "not_submitted",
            "error": {
                "code": "ARTIFACT_TRANSFER_BUSY",
                "message": "another Artifact transfer is currently active",
            },
        }
      try:
        self.request_tracker.register(request_id, "artifact.upload")
      except RequestTrackerError as exc:
        return {
            "success": False,
            "state": "not_submitted",
            "error": {"code": "INVALID_REQUEST_ID", "message": str(exc)},
        }
      extra_meta = {
          "direction": "upload",
          "request_id": request_id,
          "workspace_id": workspace_id,
          "owner_agent_id": owner_agent_id,
          "relative_path": relative_path,
          "overwrite": bool(overwrite),
          "expected_sha256": expected_sha256,
          "max_file_bytes": max_file_bytes,
      }
      compress_flag = compression != "none"
      thread = self._start_background_task(
          self._send_file_worker_managed,
          args=(source_path, "", compress_flag, extra_meta, int(chunk_size), request_id),
          name="AirBridgeUploadArtifact",
      )
      if thread is None:
        self.request_tracker.fail(request_id, "WORKER_SHUTTING_DOWN")
        return self._worker_shutting_down_result("artifact.upload")
    return {
        "success": True,
        "request_id": request_id,
        "state": "accepted",
        "kind": "artifact.upload",
    }

  def pull_file_async(self, remote_file_path: str):
    """向对端发起反向拉取文件请求."""
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        return self._worker_shutting_down_result("file.pull")
      self.sig.sig_rx_log.emit(
          "INFO", f"正在请求对端回传文件: {remote_file_path}"
      )
      payload = json.dumps({"remote_path": remote_file_path}).encode("utf-8")
      self.send_frame(FrameType.FILE_PULL_REQ, payload)
    return {"success": True, "state": "accepted"}

  def send_file_async(self, file_path: str, remote_dest_dir: str = "", compress: bool = False):
    thread = self._start_background_task(
        self._send_file_worker_managed,
        args=(file_path, remote_dest_dir, bool(compress)),
        name="AirBridgeSendFile",
    )
    if thread is None:
      return self._worker_shutting_down_result("file.send")
    return {"success": True, "state": "started"}

  def _send_file_worker_managed(
      self,
      file_path: str,
      remote_dest_dir: str = "",
      compress: bool = False,
      extra_meta: Optional[Dict[str, Any]] = None,
      chunk_size: int = 4096,
      track_request_id: Optional[str] = None,
  ):
    try:
      self._send_file_worker(
          file_path,
          remote_dest_dir,
          compress=compress,
          extra_meta=extra_meta,
          chunk_size=chunk_size,
          track_request_id=track_request_id,
      )
    except Exception as exc:
      if track_request_id:
        try:
          self.request_tracker.fail(track_request_id, f"ARTIFACT_UPLOAD_ERROR: {exc}")
        except Exception:
          pass
    finally:
      self.is_sending_file = False
      if self._is_shutting_down():
        self.file_transfer_abort = True
      with self.window_cv:
        self.window_cv.notify_all()
      with self._shutdown_condition:
        self._shutdown_condition.notify_all()

  def _wait_for_ack(
      self, expected_tag: bytes, timeout: float = 1.2, max_retries: int = 3
  ) -> bool:
    self.expected_ack_tag = expected_tag
    for retry in range(max_retries):
      if self.file_transfer_abort:
        return False
      self.ack_event.clear()
      if self.ack_event.wait(timeout=timeout):
        return not self.file_transfer_abort
      if retry < max_retries - 1:
        self.sig.sig_rx_log.emit(
            "WARN", f"分片确认重试 ({retry + 1}/{max_retries})..."
        )
    return False

  def _send_file_worker(
      self,
      file_path: str,
      remote_dest_dir: str = "",
      compress: bool = False,
      extra_meta: Optional[Dict[str, Any]] = None,
      chunk_size: int = 4096,
      track_request_id: Optional[str] = None,
  ):
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      if self.shutting_down:
        if track_request_id:
          self.request_tracker.fail(track_request_id, "WORKER_SHUTTING_DOWN")
        return
      self.is_sending_file = True
      self.file_transfer_abort = False
      self._active_upload_request_id = track_request_id
      self._active_upload_abort_reason = None

    if not os.path.exists(file_path):
      self.sig.sig_rx_log.emit("ERROR", f"文件不存在: {file_path}")
      if track_request_id:
        self.request_tracker.fail(track_request_id, "SOURCE_FILE_MISSING")
      return

    filename = os.path.basename(file_path)
    filesize = os.path.getsize(file_path)
    chunk_size = int(chunk_size or 4096)  # 方案2：默认 4KB 高抗干扰分片
    wire_size = filesize
    compression = ""
    raw_sha256: Optional[str] = None
    stream_obj = None

    if compress and filesize >= 16 * 1024:
      import hashlib
      import tempfile
      import zlib

      try:
        comp = zlib.compressobj(level=6)
        digest = hashlib.sha256()
        spooled = tempfile.SpooledTemporaryFile(max_size=16 * 1024 * 1024)
        z_size = 0
        with open(file_path, "rb") as raw_fp:
          while True:
            block = raw_fp.read(65536)
            if not block:
              break
            digest.update(block)
            out = comp.compress(block)
            if out:
              spooled.write(out)
              z_size += len(out)
          tail = comp.flush()
          if tail:
            spooled.write(tail)
            z_size += len(tail)
        if z_size > 0 and z_size < int(filesize * 0.95):
          spooled.seek(0)
          stream_obj = spooled
          wire_size = z_size
          compression = "zlib"
          raw_sha256 = digest.hexdigest()
        else:
          spooled.close()
      except Exception as exc:
        self.sig.sig_rx_log.emit("WARN", f"zlib 压缩跳过，回退原始流: {exc}")
        if stream_obj is not None:
          try:
            stream_obj.close()
          except OSError:
            pass
          stream_obj = None

    total_chunks = math.ceil(wire_size / chunk_size) if wire_size > 0 else 1

    if compression == "zlib":
      ratio = (wire_size / filesize * 100.0) if filesize > 0 else 100.0
      self.sig.sig_rx_log.emit(
          "INFO",
          f"启动大文件传输 [zlib 流水线模式]: {filename} (原始 {filesize/1024/1024:.2f} MB -> "
          f"压缩 {wire_size/1024/1024:.2f} MB [{ratio:.1f}%], 共 {total_chunks} 包, "
          f"单包 4KB, 窗口深度 {self.sliding_window_size})...",
      )
    else:
      self.sig.sig_rx_log.emit(
          "INFO",
          f"启动大文件传输 [流水线模式]: {filename} ({filesize/1024/1024:.2f} MB, 共"
          f" {total_chunks} 包, 单包 4KB, 窗口深度 {self.sliding_window_size})...",
      )

    meta_dict: Dict[str, Any] = {
        "filename": filename,
        "filesize": filesize,
        "chunk_size": chunk_size,
        "total_chunks": total_chunks,
        "dest_dir": remote_dest_dir,
    }
    if compression == "zlib":
      meta_dict["compression"] = "zlib"
      meta_dict["wire_size"] = wire_size
      meta_dict["raw_sha256"] = raw_sha256
    if extra_meta:
      meta_dict.update(extra_meta)
    meta = json.dumps(meta_dict).encode("utf-8")

    handshake_ok = False
    for _ in range(3):
      if self.file_transfer_abort:
        break
      self.send_frame(FrameType.FILE_START, meta)
      if self._wait_for_ack(b"START_ACK", timeout=1.5, max_retries=1):
        handshake_ok = True
        break

    if not handshake_ok:
      if stream_obj is not None:
        try:
          stream_obj.close()
        except OSError:
          pass
      if track_request_id and getattr(self, "_active_upload_request_id", None) == track_request_id:
        self._active_upload_request_id = None
        self.request_tracker.fail(
            track_request_id,
            self._active_upload_abort_reason or "UPLOAD_HANDSHAKE_TIMEOUT",
        )
      self.sig.sig_rx_log.emit(
          "ERROR", "【超时熔断】对端未响应传输握手，传输已终止！"
      )
      self.sig.sig_file_aborted.emit("对端未响应握手")
      self.is_sending_file = False
      return

    self.sig.sig_rx_log.emit("INFO", "对端就绪，开始流式滑动窗口全速推流...")

    # 初始化滑动窗口状态
    with self.window_cv:
      self.unacked_chunks.clear()
      self.acked_chunks.clear()
      self.window_base = 0
      self.tx_total_chunks = total_chunks

    chunk_timeout = 2.5      # 单分片物理重传超时 (仅计算真实出厂后的耗时，彻底排除队列排队延时)
    max_chunk_retries = 5    # 单分片最大重试次数

    from contextlib import nullcontext
    ctx = nullcontext(stream_obj) if stream_obj is not None else open(file_path, "rb")
    try:
     with ctx as f:
      next_seq = 0
      while len(self.acked_chunks) < total_chunks:
        if self.file_transfer_abort:
          self.send_frame(FrameType.FILE_ABORT, filename.encode("utf-8"))
          self.sig.sig_rx_log.emit("WARN", "传输已手动终止！")
          self.sig.sig_file_aborted.emit("传输已手动终止")
          self.is_sending_file = False
          return

        # 1. 窗口内快速推流（只要未超出滑动窗口深度且还有后续分片）
        while next_seq < total_chunks:
          with self.window_cv:
            if (next_seq - self.window_base) >= self.sliding_window_size:
              break

          f.seek(next_seq * chunk_size)
          data = f.read(chunk_size)
          chunk_header = (next_seq & 0xFFFF).to_bytes(2, byteorder="big")
          frame_payload = chunk_header + data

          with self.window_cv:
            self.unacked_chunks[next_seq] = {
                "payload": frame_payload,
                "tx_time": 0.0,  # 0.0 表示尚在串口队列排队，未真正写入物理线缆，不计入超时倒计时！
                "retries": 0,
            }

          self.send_frame(FrameType.FILE_CHUNK, frame_payload)
          next_seq += 1

        # 2. 检查窗口内已真正写入物理串口但尚未确认的分片是否超时
        now = time.time()
        resend_list = []
        with self.window_cv:
          for idx, info in list(self.unacked_chunks.items()):
            tx_time = info.get("tx_time", 0.0)
            if tx_time <= 0.0:
              continue  # 关键保障：仍在串口排队中，硬件尚未发出，绝不误判超时！
            if now - tx_time > chunk_timeout:
              if info["retries"] >= max_chunk_retries:
                self.sig.sig_rx_log.emit(
                    "ERROR", f"【物理中断】分片 #{idx} 重试超限 ({max_chunk_retries} 次)！"
                )
                self.send_frame(FrameType.FILE_ABORT, filename.encode("utf-8"))
                self.sig.sig_file_aborted.emit(f"分片 #{idx} 重传超限")
                self.is_sending_file = False
                return
              resend_list.append((idx, info["payload"], info["retries"] + 1))
              info["tx_time"] = 0.0  # 重发包重新进入排队等待物理发送状态
              info["retries"] += 1

        # 针对超时的分片重发
        for r_idx, r_payload, r_retry_cnt in resend_list:
          self.sig.sig_rx_log.emit(
              "WARN", f"分片 #{r_idx} 超时重试 ({r_retry_cnt}/{max_chunk_retries})..."
          )
          self.send_frame(FrameType.FILE_CHUNK, r_payload)

        # 3. 阻塞挂起等待：窗口占满或全部发完等待对端 ACK 收尾
        with self.window_cv:
          need_wait = (
              (next_seq - self.window_base >= self.sliding_window_size)
              or (next_seq >= total_chunks and len(self.acked_chunks) < total_chunks)
          )
          if need_wait and not self.file_transfer_abort:
            self.window_cv.wait(timeout=0.03)  # 30ms 细粒度轮转兼顾 ACK 唤醒与超时扫描

     self.send_frame(FrameType.FILE_END, filename.encode("utf-8"))
     if self._wait_for_ack(b"END_ACK", timeout=3.0, max_retries=2):
       self.sig.sig_rx_log.emit(
           "SUCCESS", f"大文件 [{filename}] 双端校验通过，全量安全落盘！"
       )
       if track_request_id:
         self.request_tracker.complete(
             track_request_id,
             {
                 "request_id": track_request_id,
                 "size_bytes": filesize,
                 "wire_bytes": wire_size,
                 "compression": compression,
                 "sha256": raw_sha256 or "",
             },
         )
       self.sig.sig_file_done.emit(filename)
     else:
       self.sig.sig_rx_log.emit(
           "WARN", f"文件 [{filename}] 已传完，落盘确认超时。"
       )
       if track_request_id and getattr(self, "_active_upload_request_id", None) == track_request_id:
         self._active_upload_request_id = None
         self.request_tracker.fail(
             track_request_id,
             self._active_upload_abort_reason or "UPLOAD_END_ACK_TIMEOUT",
         )
       self.sig.sig_file_aborted.emit("落盘确认超时")
    finally:
      if track_request_id and getattr(self, "_active_upload_request_id", None) == track_request_id:
        self._active_upload_request_id = None
      if stream_obj is not None:
        try:
          stream_obj.close()
        except OSError:
          pass
    self.is_sending_file = False

  def run(self):
    try:
      while self.running:
        with self._shutdown_condition:
          disconnect_requested = self._disconnect_requested
          self._disconnect_requested = False
        if disconnect_requested:
          self.disconnect_serial()

        had_activity = False
        with self.lock:
          ser_inst = self.ser
          is_open = ser_inst is not None and bool(getattr(ser_inst, "is_open", False))

        if ser_inst is not None and not is_open:
          # Some drivers flip is_open to False without raising from read().
          # Normalize that state through the same disconnect/RX cleanup path.
          self.disconnect_serial()

        if is_open:
          try:
            if ser_inst.in_waiting > 0:
              raw = ser_inst.read(ser_inst.in_waiting)
              self.sig.sig_rx_activity.emit()
              for received in self.parser.feed(raw):
                self._handle_incoming_frame(received)
              had_activity = True
          except (OSError, serial.SerialException) as exc:
            self.sig.sig_rx_log.emit("WARN", f"物理链路断开: {exc}")
            self.disconnect_serial()
            if self._is_shutting_down():
              self.running = False
              break
            # A transient unplug/error must not kill the Worker thread; the GUI
            # can reconnect the port and the same run loop will resume RX/TX.
            continue

        with self._shutdown_condition:
          abort_incomplete_rx = (
              self._rx_shutdown_abort_requested
              and getattr(self, "rx_file_handle", None) is not None
          )
          notify_peer = self._rx_abort_notify_peer and is_open
          if abort_incomplete_rx:
            self._rx_shutdown_abort_requested = False
            self._rx_abort_notify_peer = False
        if abort_incomplete_rx:
          if notify_peer:
            self.send_frame(FrameType.FILE_ABORT, b"WORKER_SHUTTING_DOWN")
          self._abort_rx_file_receive("worker/disconnect cancelled incomplete receive")

        if is_open and self.pending_dup_acks:
          now_t = time.time()
          ready_acks = [ack for ack, due in self.pending_dup_acks if now_t >= due]
          self.pending_dup_acks = [
              (ack, due) for ack, due in self.pending_dup_acks if now_t < due
          ]
          for ack_tag in ready_acks:
            self.send_frame(FrameType.ACK, ack_tag)
            had_activity = True

        if is_open:
          # Dequeue and mark in-flight under the same condition wait_for_idle uses.
          with self._shutdown_condition:
            frame = None
            try:
              frame = self.tx_high_queue.get_nowait()
            except queue.Empty:
              try:
                frame = self.tx_low_queue.get_nowait()
              except queue.Empty:
                frame = None
            if frame is not None:
              self._tx_inflight += 1
              self._shutdown_condition.notify_all()

          if frame is not None:
            try:
              wrote_frame = False
              with self.lock:
                if self.ser and self.ser.is_open:
                  self.ser.write(frame.pack())
                  self.sig.sig_tx_activity.emit()
                  wrote_frame = True
              if wrote_frame:
                had_activity = True
                if frame.frame_type == FrameType.FILE_CHUNK and len(frame.payload) >= 2:
                  chunk_idx = int.from_bytes(frame.payload[:2], byteorder="big")
                  with self.window_cv:
                    if chunk_idx in self.unacked_chunks:
                      self.unacked_chunks[chunk_idx]["tx_time"] = time.time()
            except (OSError, serial.SerialException) as exc:
              self.sig.sig_rx_log.emit("WARN", f"写入异常: {exc}")
              self.disconnect_serial()
              if self._is_shutting_down():
                self.running = False
                break
              # The dequeued frame has an unknown delivery outcome. Keep the
              # Worker alive so a later reconnect can resume queued traffic.
              continue
            finally:
              with self._shutdown_condition:
                self._tx_inflight = max(0, self._tx_inflight - 1)
                self._shutdown_condition.notify_all()

        time.sleep(0.0005 if had_activity else 0.003)
    finally:
      # A live Worker closes its own serial port here, never from the caller.
      # RequestBroker is intentionally not closed by SerialWorker.
      self._finalize_worker_resources()

  def _shutdown_rejected_frame_types(self):
    return {
        FrameType.FILE_PULL_REQ,
        FrameType.FILE_START,
        FrameType.EDA_TASK_SUBMIT,
        FrameType.EDA_APP_CLOSE,
        FrameType.EDA_FORCE_KILL,
        FrameType.SHELL_EXEC,
        FrameType.SHELL_KILL,
        FrameType.FS_REQUEST,
    }

  def _incoming_frame_is_rejected_during_shutdown(self, frame: ABFPFrame) -> bool:
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      rejected = (
          self.shutting_down
          and frame.frame_type in self._shutdown_rejected_frame_types()
      )
    if rejected:
      self._send_incoming_shutdown_rejection(frame)
    return rejected

  def _send_incoming_shutdown_rejection(self, frame: ABFPFrame) -> None:
    error = {
        "code": "WORKER_SHUTTING_DOWN",
        "message": "SerialWorker is shutting down and rejects new business requests",
    }
    try:
      if frame.frame_type == FrameType.FS_REQUEST:
        try:
          request = FSEngine.unpack_payload(frame.payload)
        except Exception:
          request = {}
        response = {
            "req_id": request.get("req_id", 0),
            "action": request.get("action", ""),
            "request_id": request.get("request_id"),
            "request_state": "failed",
            "success": False,
            "error": error,
        }
        self.send_frame(FrameType.FS_RESPONSE, FSEngine.pack_payload(response))
      elif frame.frame_type == FrameType.SHELL_EXEC:
        try:
          request = json.loads(frame.payload.decode("utf-8", errors="replace"))
        except Exception:
          request = {}
        response = {
            "request_id": request.get("request_id"),
            "request_state": "failed",
            "success": False,
            "error": error,
        }
        self.send_frame(
            FrameType.SHELL_RESULT,
            encode_bounded_json_payload(response, MAX_PAYLOAD_LEN),
        )
      elif frame.frame_type == FrameType.EDA_TASK_SUBMIT:
        try:
          request = json.loads(frame.payload.decode("utf-8", errors="replace"))
        except Exception:
          request = {}
        response = {
            "request_id": request.get("request_id"),
            "request_state": "failed",
            "returncode": -1,
            "error": error,
        }
        self.send_frame(
            FrameType.EDA_TASK_FIN,
            encode_bounded_json_payload(response, MAX_PAYLOAD_LEN),
        )
      elif frame.frame_type == FrameType.SHELL_KILL:
        try:
          request = json.loads(frame.payload.decode("utf-8", errors="replace"))
        except Exception:
          request = {}
        response = {
            "request_id": request.get("request_id"),
            "success": False,
            "error": error,
        }
        self.send_frame(
            FrameType.SHELL_RESULT,
            encode_bounded_json_payload(response, MAX_PAYLOAD_LEN),
        )
      elif frame.frame_type in (FrameType.EDA_APP_CLOSE, FrameType.EDA_FORCE_KILL):
        self.send_frame(
            FrameType.EDA_LOG_STREAM,
            f"[AirBridge] {error['message']}".encode("utf-8"),
        )
      elif frame.frame_type == FrameType.FILE_START:
        self.send_frame(FrameType.FILE_ABORT, b"WORKER_SHUTTING_DOWN")
      elif frame.frame_type == FrameType.FILE_PULL_REQ:
        self.sig.sig_rx_log.emit("WARN", error["message"])
    except Exception as exc:
      self.sig.sig_rx_log.emit("WARN", f"拒绝停机期间的新请求时发送响应失败: {exc}")

  def _handle_incoming_frame(self, frame: ABFPFrame):
    self._ensure_shutdown_state()
    with self._shutdown_condition:
      self._active_inbound_frames += 1
      rejected = (
          self.shutting_down
          and frame.frame_type in self._shutdown_rejected_frame_types()
      )
      self._shutdown_condition.notify_all()
    try:
      if rejected:
        # Keep a shutdown rejection response inside the in-flight window.
        self._send_incoming_shutdown_rejection(frame)
        return
      self._handle_incoming_frame_admitted(frame)
    finally:
      with self._shutdown_condition:
        self._active_inbound_frames = max(0, self._active_inbound_frames - 1)
        self._shutdown_condition.notify_all()

  def _handle_incoming_frame_admitted(self, frame: ABFPFrame):
    with self.session_protocol_lock:
      self.session_last_peer_message_at = time.time()
      self.session_last_peer_message_monotonic = time.monotonic()
    if frame.frame_type == FrameType.SESSION_HELLO:
      self._handle_session_hello(frame)

    elif frame.frame_type == FrameType.SESSION_CAPABILITIES:
      self._handle_session_capabilities(frame)

    elif frame.frame_type == FrameType.ACK:
      if self.expected_ack_tag and frame.payload == self.expected_ack_tag:
        self.ack_event.set()
      # 支持流水线滑动窗口的分块 ACK
      if frame.payload.startswith(b"CHUNK_") and len(frame.payload) == 8:
        ack_idx = int.from_bytes(frame.payload[6:8], byteorder="big")
        self._on_chunk_ack_received(ack_idx)

    elif frame.frame_type == FrameType.NACK:
      # BLE 增强：处理对端快速 NAK 负确认
      if len(frame.payload) >= 2:
        nak_idx = int.from_bytes(frame.payload[:2], byteorder="big")
        self._on_chunk_nack_received(nak_idx)

    elif frame.frame_type == FrameType.TEXT_MSG:
      msg = frame.payload.decode("utf-8", errors="ignore")
      self.sig.sig_rx_log.emit("MSG", f"[对端消息] {msg}")

    elif frame.frame_type == FrameType.FILE_PULL_REQ:
      try:
        p_data = json.loads(frame.payload.decode("utf-8"))
        if "workspace_id" in p_data:
          workspace_id = p_data.get("workspace_id")
          owner_agent_id = p_data.get("owner_agent_id")
          rel_path = p_data.get("relative_path", "")
          try:
            rel_parts = validate_relative_path(rel_path, allow_root=False)
            with self.workspace_service.registry.lease(workspace_id, owner_agent_id) as record:
              root_real = os.path.realpath(record.root.path)
              candidate = os.path.join(root_real, *rel_parts)
              if os.path.islink(candidate):
                raise RFSException("SYMLINK_FORBIDDEN", "symlinks are not allowed in Artifact downloads")
              candidate_real = os.path.realpath(candidate)
              if os.path.commonpath([root_real, candidate_real]) != root_real:
                raise RFSException("PATH_TRAVERSAL", "resolved path escapes workspace root")
              if not os.path.isfile(candidate_real):
                raise RFSException("NOT_FOUND", "workspace file does not exist")
              target_path = candidate_real
            accept_zlib = p_data.get("accept_compression") == "zlib"
            result = self.send_file_async(target_path, compress=accept_zlib)
            if not isinstance(result, dict) or not result.get("success"):
              self.send_frame(FrameType.FILE_ABORT, b"WORKER_SHUTTING_DOWN")
          except RFSException as exc:
            self.sig.sig_rx_log.emit("ERROR", f"Workspace Artifact 拉取被拒绝: {exc.code}: {exc.message}")
            self.send_frame(FrameType.FILE_ABORT, exc.code.encode("utf-8", errors="ignore"))
        else:
          target_path = p_data.get("remote_path", "")
          self.sig.sig_rx_log.emit(
              "INFO", f"对端请求拉取本地文件: {target_path}，正在准备推流..."
          )
          if os.path.exists(target_path):
            accept_zlib = p_data.get("accept_compression") == "zlib"
            result = self.send_file_async(target_path, compress=accept_zlib)
            if not isinstance(result, dict) or not result.get("success"):
              self.send_frame(FrameType.FILE_ABORT, b"WORKER_SHUTTING_DOWN")
          else:
            self.sig.sig_rx_log.emit("ERROR", f"被请求的文件不存在: {target_path}")
      except Exception as e:
        self.sig.sig_rx_log.emit("ERROR", f"处理拉取请求失败: {e}")
        self.send_frame(FrameType.FILE_ABORT, b"PULL_REQ_ERROR")

    elif frame.frame_type == FrameType.FILE_START:
      meta = json.loads(frame.payload.decode("utf-8"))
      if meta.get("direction") == "upload":
        upload_mgr = getattr(self, "artifact_upload_manager", None)
        if upload_mgr is None:
          self.send_frame(FrameType.FILE_ABORT, b"UPLOAD_UNSUPPORTED")
          return
        try:
          ws_id = meta.get("workspace_id")
          owner_id = meta.get("owner_agent_id")
          rel_path = meta.get("relative_path", "")
          rel_parts = validate_relative_path(rel_path, allow_root=False)
          with self.workspace_service.registry.lease(ws_id, owner_id) as record:
            if record.mode != "rw":
              raise RFSException("WORKSPACE_READ_ONLY", "Workspace is read-only")
            root_real = os.path.realpath(record.root.path)
            candidate = os.path.join(root_real, *rel_parts)
            if os.path.islink(candidate):
              raise RFSException("SYMLINK_FORBIDDEN", "symlinks are not allowed in Artifact uploads")
            candidate_real = os.path.realpath(candidate)
            if os.path.commonpath([root_real, candidate_real]) != root_real or candidate_real == root_real:
              raise RFSException("PATH_TRAVERSAL", "resolved path escapes workspace root")
            target_path = candidate_real
          upload_mgr.start(
              request_id=meta.get("request_id", ""),
              owner_agent_id=owner_id,
              workspace_id=ws_id,
              relative_path="/".join(rel_parts),
              target_path=target_path,
              expected_sha256=meta.get("expected_sha256"),
              max_file_bytes=meta.get("max_file_bytes"),
              overwrite=bool(meta.get("overwrite", False)),
          )
          info = upload_mgr.on_file_start(meta)
          self.sig.sig_file_progress.emit(0, info["total_chunks"])
          self.send_frame(FrameType.ACK, b"START_ACK")
        except (RFSException, ArtifactUploadError) as exc:
          upload_mgr.on_abort(exc.code)
          self.send_frame(FrameType.FILE_ABORT, exc.code.encode("utf-8", errors="ignore"))
        except Exception:
          upload_mgr.on_abort("UPLOAD_START_ERROR")
          self.send_frame(FrameType.FILE_ABORT, b"UPLOAD_START_ERROR")
        return
      artifact_mgr = getattr(self, "artifact_download_manager", None)
      if artifact_mgr is not None and artifact_mgr.has_active():
        req_id = artifact_mgr.active_request_id
        try:
          info = artifact_mgr.on_file_start(meta)
          self.sig.sig_file_progress.emit(0, info["total_chunks"])
          self.send_frame(FrameType.ACK, b"START_ACK")
        except ArtifactDownloadError as exc:
          if req_id:
            self.request_tracker.fail(req_id, f"{exc.code}: {exc.message}")
          self.send_frame(FrameType.FILE_ABORT, exc.code.encode("utf-8", errors="ignore"))
        return
      rx_file_name = meta["filename"]
      rx_filesize = meta.get("filesize", 0)
      rx_chunk_size = meta.get("chunk_size", 4096)
      rx_total_chunks = meta["total_chunks"]
      dest_dir = meta.get("dest_dir", "").strip()
      rx_target_dir = (
          dest_dir
          if dest_dir and os.path.isdir(dest_dir)
          else self.default_recv_dir
      )
      os.makedirs(rx_target_dir, exist_ok=True)
      temp_path = os.path.join(rx_target_dir, f"_temp_{rx_file_name}")
      rx_handle = open(temp_path, "wb")

      # Open outside the Condition, then publish the handle atomically with
      # begin_shutdown()'s RX-handle check.
      with self._shutdown_condition:
        shutdown_started = self.shutting_down
        if not shutdown_started:
          self.rx_file_name = rx_file_name
          self.rx_filesize = rx_filesize
          self.rx_chunk_size = rx_chunk_size
          self.rx_total_chunks = rx_total_chunks
          self.rx_target_dir = rx_target_dir
          self.rx_recv_chunks = 0
          self.rx_received_set = set()
          self.rx_expected_chunk = 0
          self.rx_nak_sent_time.clear()
          self.rx_file_handle = rx_handle
          self._shutdown_condition.notify_all()

      if shutdown_started:
        try:
          rx_handle.close()
        finally:
          try:
            if os.path.exists(temp_path):
              os.remove(temp_path)
          except OSError:
            pass
        self.send_frame(FrameType.FILE_ABORT, b"WORKER_SHUTTING_DOWN")
        return

      self.sig.sig_rx_log.emit(
          "INFO", f"正在接收文件: {self.rx_file_name} -> {self.rx_target_dir}..."
      )
      self.sig.sig_file_progress.emit(0, self.rx_total_chunks)
      self.send_frame(FrameType.ACK, b"START_ACK")

    elif frame.frame_type == FrameType.FILE_CHUNK:
      upload_mgr = getattr(self, "artifact_upload_manager", None)
      if upload_mgr is not None and upload_mgr.has_active():
        chunk_header = frame.payload[:2]
        chunk_idx = int.from_bytes(chunk_header, byteorder="big")
        chunk_data = frame.payload[2:]
        try:
          info = upload_mgr.on_file_chunk(chunk_idx, chunk_data)
          if info["nak_idx"] is not None:
            self.send_frame(FrameType.NACK, info["nak_idx"].to_bytes(2, byteorder="big"))
          if info["handled"]:
            self.sig.sig_file_progress.emit(info["received"], info["total"])
          self.send_frame(FrameType.ACK, b"CHUNK_" + chunk_header)
          if len(self.pending_dup_acks) < 16:
            self.pending_dup_acks.append((b"CHUNK_" + chunk_header, time.time() + 0.008))
        except ArtifactUploadError as exc:
          self.send_frame(FrameType.FILE_ABORT, exc.code.encode("utf-8", errors="ignore"))
        return
      artifact_mgr = getattr(self, "artifact_download_manager", None)
      if artifact_mgr is not None and artifact_mgr.has_active():
        req_id = artifact_mgr.active_request_id
        chunk_header = frame.payload[:2]
        chunk_idx = int.from_bytes(chunk_header, byteorder="big")
        chunk_data = frame.payload[2:]
        try:
          info = artifact_mgr.on_file_chunk(chunk_idx, chunk_data)
          if info["nak_idx"] is not None:
            self.send_frame(FrameType.NACK, info["nak_idx"].to_bytes(2, byteorder="big"))
          if info["handled"]:
            self.sig.sig_file_progress.emit(info["received"], info["total"])
          self.send_frame(FrameType.ACK, b"CHUNK_" + chunk_header)
          if len(self.pending_dup_acks) < 16:
            self.pending_dup_acks.append((b"CHUNK_" + chunk_header, time.time() + 0.008))
        except ArtifactDownloadError as exc:
          if req_id:
            self.request_tracker.fail(req_id, f"{exc.code}: {exc.message}")
          self.send_frame(FrameType.FILE_ABORT, exc.code.encode("utf-8", errors="ignore"))
        return
      if self.rx_file_handle:
        chunk_header = frame.payload[:2]
        chunk_idx = int.from_bytes(chunk_header, byteorder="big")
        chunk_data = frame.payload[2:]

        # BLE 增强：快速 NAK 探测。若检测到序号跳变（空洞），立即主动索取丢失的分片
        if chunk_idx > self.rx_expected_chunk and self.rx_expected_chunk not in self.rx_received_set:
          now_n = time.time()
          if now_n - self.rx_nak_sent_time.get(self.rx_expected_chunk, 0) > 0.25:
            self.rx_nak_sent_time[self.rx_expected_chunk] = now_n
            self.send_frame(FrameType.NACK, self.rx_expected_chunk.to_bytes(2, byteorder="big"))

        # 基于分片索引随机寻址幂等写入，完全适应乱序或重传分片
        if chunk_idx not in self.rx_received_set:
          self.rx_file_handle.seek(chunk_idx * self.rx_chunk_size)
          self.rx_file_handle.write(chunk_data)
          self.rx_received_set.add(chunk_idx)
          while self.rx_expected_chunk in self.rx_received_set:
            self.rx_expected_chunk += 1
          self.rx_recv_chunks = len(self.rx_received_set)
          self.sig.sig_file_progress.emit(
              self.rx_recv_chunks, self.rx_total_chunks
          )

        # 立即回送当前分片 ACK
        self.send_frame(FrameType.ACK, b"CHUNK_" + chunk_header)
        # BLE 增强：延时 8ms 预约一次微冗余 ACK，抗击下行单向饱和导致的逆向 ACK 丢失
        if len(self.pending_dup_acks) < 16:
          self.pending_dup_acks.append((b"CHUNK_" + chunk_header, time.time() + 0.008))

    elif frame.frame_type == FrameType.FILE_END:
      upload_mgr = getattr(self, "artifact_upload_manager", None)
      if upload_mgr is not None and upload_mgr.has_active():
        try:
          upload_mgr.on_file_end()
          self.send_frame(FrameType.ACK, b"END_ACK")
        except ArtifactUploadError as exc:
          self.send_frame(FrameType.FILE_ABORT, exc.code.encode("utf-8", errors="ignore"))
        except Exception:
          self.send_frame(FrameType.FILE_ABORT, b"ARTIFACT_FINALIZE_FAILED")
        return
      artifact_mgr = getattr(self, "artifact_download_manager", None)
      if artifact_mgr is not None and artifact_mgr.has_active():
        req_id = artifact_mgr.active_request_id
        try:
          result = artifact_mgr.on_file_end()
          self.request_tracker.complete(
              result["request_id"],
              result,
          )
          self.send_frame(FrameType.ACK, b"END_ACK")
        except ArtifactDownloadError as exc:
          if req_id:
            self.request_tracker.fail(req_id, f"{exc.code}: {exc.message}")
          self.send_frame(FrameType.FILE_ABORT, exc.code.encode("utf-8", errors="ignore"))
        except Exception as exc:
          if req_id:
            self.request_tracker.fail(req_id, f"ARTIFACT_FINALIZE_FAILED: {exc}")
          self.send_frame(FrameType.FILE_ABORT, b"ARTIFACT_FINALIZE_FAILED")
        return
      if self.rx_file_handle:
        with self._shutdown_condition:
          self._rx_file_finalizing = True
        try:
          rx_handle = self.rx_file_handle
          if self.rx_filesize > 0:
            rx_handle.truncate(self.rx_filesize)
          rx_handle.flush()
          rx_handle.close()
          with self._shutdown_condition:
            self.rx_file_handle = None
            self._rx_shutdown_abort_requested = False
            self._rx_abort_notify_peer = False
            self._shutdown_condition.notify_all()
          temp_path = os.path.join(
              self.rx_target_dir, f"_temp_{self.rx_file_name}"
          )
          final_path = os.path.join(self.rx_target_dir, self.rx_file_name)
          if os.path.exists(final_path):
            os.remove(final_path)
          os.rename(temp_path, final_path)
          self.sig.sig_rx_log.emit(
              "SUCCESS",
              f"文件 [{self.rx_file_name}] 已成功落盘于 {final_path}！",
          )
          self.sig.sig_file_done.emit(self.rx_file_name)
          # Queue the final ACK before marking RX receive state idle.
          self.send_frame(FrameType.ACK, b"END_ACK")
        finally:
          with self._shutdown_condition:
            self._rx_file_finalizing = False
            if self.rx_file_handle is None:
              self._rx_shutdown_abort_requested = False
              self._rx_abort_notify_peer = False
            self._shutdown_condition.notify_all()

    elif frame.frame_type == FrameType.FILE_ABORT:
      upload_req_id = getattr(self, "_active_upload_request_id", None)
      if upload_req_id:
        reason = frame.payload.decode("utf-8", errors="ignore").strip() or "TRANSFER_ABORTED"
        self._active_upload_abort_reason = reason
        self._active_upload_request_id = None
        self.file_transfer_abort = True
        self.ack_event.set()
        with self.window_cv:
          self.window_cv.notify_all()
        self.request_tracker.fail(upload_req_id, reason)
        return
      upload_mgr = getattr(self, "artifact_upload_manager", None)
      if upload_mgr is not None and upload_mgr.has_active():
        reason = frame.payload.decode("utf-8", errors="ignore").strip() or "TRANSFER_ABORTED"
        upload_mgr.on_abort(reason)
        return
      artifact_mgr = getattr(self, "artifact_download_manager", None)
      if artifact_mgr is not None and artifact_mgr.has_active():
        reason = frame.payload.decode("utf-8", errors="ignore").strip() or "TRANSFER_ABORTED"
        aborted = artifact_mgr.on_abort(reason)
        if aborted:
          self.request_tracker.fail(aborted["request_id"], aborted["reason"])
        return
      with self._shutdown_condition:
        self._rx_file_finalizing = True
      try:
        rx_handle = self.rx_file_handle
        if rx_handle:
          rx_handle.close()
          with self._shutdown_condition:
            self.rx_file_handle = None
            self._rx_shutdown_abort_requested = False
            self._rx_abort_notify_peer = False
            self._shutdown_condition.notify_all()
          temp_path = os.path.join(
              self.rx_target_dir, f"_temp_{self.rx_file_name}"
          )
          if os.path.exists(temp_path):
            try:
              os.remove(temp_path)
            except Exception:
              pass
        self.sig.sig_rx_log.emit(
            "WARN", "对端中止了文件传输，已清理临时碎片。"
        )
        self.sig.sig_file_aborted.emit("对端已取消发送")
      finally:
        with self._shutdown_condition:
          self._rx_file_finalizing = False
          if self.rx_file_handle is None:
            self._rx_shutdown_abort_requested = False
            self._rx_abort_notify_peer = False
          self._shutdown_condition.notify_all()

    elif frame.frame_type == FrameType.EDA_LOG_STREAM:
      self.sig.sig_eda_log.emit(frame.payload.decode("utf-8", errors="ignore"))

    elif frame.frame_type == FrameType.EDA_TASK_FIN:
      try:
        result = json.loads(frame.payload.decode("utf-8", errors="replace"))
        request_id = result.get("request_id")
        response_state = (
            "unknown"
            if result.get("request_state") == "unknown"
            else "failed"
            if (
                result.get("request_state") == "failed"
                or isinstance(result.get("error"), dict)
                or result.get("returncode", 0) not in (0, None)
            )
            else "completed"
        )
        if request_id and self.request_tracker.complete(
            request_id, result, state=response_state
        ):
          self.sig.sig_rx_log.emit(
              "EDA",
              f"请求 {request_id} 状态={response_state}，returncode={result.get('returncode')}",
          )
        else:
          self.sig.sig_rx_log.emit(
              "EDA",
              f"收到未关联或重复的 EDA_TASK_FIN: {json.dumps(result, ensure_ascii=False)[:500]}",
          )
      except Exception as exc:
        self.sig.sig_rx_log.emit("ERROR", f"EDA_TASK_FIN 解码失败: {exc}")

    elif frame.frame_type == FrameType.EDA_TASK_SUBMIT:
      self.sig.sig_rx_log.emit(
          "EDA", "[任务调度] 收到 Cadence 自动化脚本，启动执行..."
      )
      try:
        task_data = json.loads(frame.payload.decode("utf-8"))

        def stream_back_log(line: str):
          self.send_frame(FrameType.EDA_LOG_STREAM, line.encode("utf-8"))

        thread = self._start_background_task(
            self._exec_eda_async,
            args=(
                task_data.get("script", ""),
                task_data.get("hint", "auto.tcl"),
                stream_back_log,
                task_data.get("version", "auto"),
                task_data.get("target_file", ""),
                task_data.get("timeout", 60),
                task_data.get("keep_open", False),
                task_data.get("request_id"),
            ),
            name="AirBridgeEDAExecute",
        )
        if thread is None:
          self._send_incoming_shutdown_rejection(
              ABFPFrame(FrameType.EDA_TASK_SUBMIT, frame.seq, frame.payload)
          )
      except Exception as e:
        self.send_frame(
            FrameType.EDA_LOG_STREAM, f"[Fatal] 载荷解析失败: {e}".encode("utf-8")
        )

    elif frame.frame_type == FrameType.EDA_APP_CLOSE:
      try:
        close_data = json.loads(frame.payload.decode("utf-8"))
        application = close_data.get("application", "")
        self.sig.sig_rx_log.emit(
            "EDA", f"[任务调度] 收到关闭 Cadence 应用请求: {application}"
        )
        thread = self._start_background_task(
            self._close_eda_application_async,
            args=(application,),
            name="AirBridgeEDAClose",
        )
        if thread is None:
          self._send_incoming_shutdown_rejection(
              ABFPFrame(FrameType.EDA_APP_CLOSE, frame.seq, frame.payload)
          )
      except Exception as e:
        self.send_frame(
            FrameType.EDA_LOG_STREAM,
            f"[EDA Close] 关闭请求解析失败: {e}".encode("utf-8"),
        )

    elif frame.frame_type == FrameType.EDA_FORCE_KILL:
      self.sig.sig_rx_log.emit("WARN", "[任务调度] 收到强杀指令，正在终止进程...")
      self.eda_executor.kill_active_task()

    # ---------- Remote Shell ----------
    elif frame.frame_type == FrameType.SHELL_EXEC:
      try:
        req = json.loads(frame.payload.decode("utf-8", errors="replace"))
      except Exception:
        req = {}
      thread = self._start_background_task(
          self._handle_shell_exec, args=(req,), name="AirBridgeShellExecute"
      )
      if thread is None:
        self._send_incoming_shutdown_rejection(
            ABFPFrame(FrameType.SHELL_EXEC, frame.seq, frame.payload)
        )

    elif frame.frame_type == FrameType.SHELL_KILL:
      try:
        req = json.loads(frame.payload.decode("utf-8", errors="replace"))
      except Exception:
        req = {}
      res = self.shell_engine.kill_task(
          task_id=req.get("task_id", ""),
          pid=int(req.get("pid", 0) or 0),
      )
      self.send_frame(
          FrameType.SHELL_RESULT,
          json.dumps(res, ensure_ascii=False).encode("utf-8"),
      )

    elif frame.frame_type == FrameType.SHELL_LIST:
      tasks = self.shell_engine.list_tasks()
      self.send_frame(
          FrameType.SHELL_LIST_RESP,
          json.dumps({"success": True, "tasks": tasks}, ensure_ascii=False).encode("utf-8"),
      )

    elif frame.frame_type == FrameType.SHELL_TASK_GET:
      # Read-only query: return the current state of an existing Shell task.
      try:
        req = json.loads(frame.payload.decode("utf-8", errors="replace"))
      except Exception:
        req = {}
      request_id = req.get("request_id")
      try:
        request_id = str(uuid.UUID(request_id))
      except (ValueError, TypeError, AttributeError):
        self.sig.sig_rx_log.emit("WARN", "Shell task query 缺少有效 request_id，已忽略")
        return

      task_id = req.get("task_id", "")
      try:
        result = self.shell_engine.get_task_result(task_id)
      except Exception as exc:
        result = {
            "success": False,
            "request_state": "unknown",
            "error": {"code": "SHELL_TASK_QUERY_ERROR", "message": str(exc)},
        }

      if result.get("success") is False and result.get("error") == "任务不存在":
        result["request_state"] = "unknown"
      elif result.get("finished") is False:
        result["request_state"] = "accepted"
      else:
        result.setdefault("request_state", "completed")
      result["request_id"] = request_id
      try:
        response_payload = encode_bounded_json_payload(result, MAX_PAYLOAD_LEN)
      except RequestTrackerError as exc:
        response_payload = encode_bounded_json_payload({
            "request_id": request_id,
            "success": False,
            "request_state": "failed",
            "error": {
                "code": "RESULT_ENCODING_ERROR",
                "message": str(exc),
            },
        }, MAX_PAYLOAD_LEN)
      self.send_frame(FrameType.SHELL_RESULT, response_payload)

    elif frame.frame_type == FrameType.SHELL_OUTPUT:
      # 对端推来的实时输出，转成日志显示
      try:
        obj = json.loads(frame.payload.decode("utf-8", errors="replace"))
        tid = obj.get("task_id", "")
        stream = obj.get("stream", "stdout")
        line = obj.get("line", "")
        self.sig.sig_rx_log.emit("SHELL", f"[{tid}][{stream}] {line}")
      except Exception:
        pass

    elif frame.frame_type == FrameType.SHELL_RESULT:
      try:
        obj = json.loads(frame.payload.decode("utf-8", errors="replace"))
        request_id = obj.get("request_id")
        response_state = (
            "unknown"
            if obj.get("request_state") == "unknown"
            else "failed"
            if obj.get("request_state") == "failed" or obj.get("success") is False and obj.get("error")
            else "accepted"
            if (
                obj.get("finished") is False
                or obj.get("status") == "running" and obj.get("async") is True
            )
            else "completed"
        )
        if request_id and self.request_tracker.complete(
            request_id, obj, state=response_state
        ):
          self.sig.sig_rx_log.emit(
              "SHELL",
              f"请求 {request_id} 已返回 task_id={obj.get('task_id', '')}",
          )
        else:
          self.sig.sig_rx_log.emit(
              "SHELL",
              f"任务结果: {json.dumps(obj, ensure_ascii=False)[:500]}",
          )
      except Exception as exc:
        self.sig.sig_rx_log.emit("ERROR", f"SHELL_RESULT 解码失败: {exc}")

    elif frame.frame_type == FrameType.SHELL_LIST_RESP:
      try:
        obj = json.loads(frame.payload.decode("utf-8", errors="replace"))
        self.sig.sig_rx_log.emit(
            "SHELL",
            f"任务列表: {len(obj.get('tasks', []))} 个",
        )
      except Exception:
        pass

    elif frame.frame_type == FrameType.FS_REQUEST:
      try:
        req_obj = FSEngine.unpack_payload(frame.payload)
        thread = self._start_background_task(
            self._handle_fs_request_worker,
            args=(req_obj,),
            name="AirBridgeFSRequest",
        )
        if thread is None:
          self._send_incoming_shutdown_rejection(
              ABFPFrame(FrameType.FS_REQUEST, frame.seq, frame.payload)
          )
      except Exception as e:
        self.sig.sig_rx_log.emit("ERROR", f"FS Request 解码异常: {e}")

    elif frame.frame_type == FrameType.FS_RESPONSE:
      try:
        resp_obj = FSEngine.unpack_payload(frame.payload)
        logical_request_id = resp_obj.get("request_id")
        response_error = resp_obj.get("error")
        # A payload conflict is an error for this attempt, but it does not
        # establish the outcome of the original logical request. Preserve
        # UNKNOWN so a later retry with the original payload can reach the
        # B-side Broker and retrieve its cached result.
        is_request_id_conflict = (
            isinstance(response_error, dict)
            and response_error.get("code") == "REQUEST_ID_CONFLICT"
        )
        response_state = (
            "unknown"
            if is_request_id_conflict
            else {
                "completed": "completed",
                "failed": "failed",
                "unknown": "unknown",
                "running": None,
            }.get(resp_obj.get("request_state"), None)
        )
        if logical_request_id and response_state is not None:
          self.request_tracker.complete(
              logical_request_id, resp_obj, state=response_state
          )
        req_id = resp_obj.get("req_id")
        with self.fs_pending_lock:
          if req_id in self.fs_pending_requests:
            self.fs_pending_requests[req_id]["response"] = resp_obj
            self.fs_pending_requests[req_id]["event"].set()
        self.sig.sig_fs_response.emit(resp_obj)
      except Exception as e:
        self.sig.sig_rx_log.emit("ERROR", f"FS Response 解码异常: {e}")

  def _handle_fs_request_worker(self, req_obj: Dict[str, Any]):
    # The root-aware RFS path is isolated from legacy absolute-path FSEngine.
    if req_obj.get("action") == "rfs":
      try:
        rfs_action = req_obj.get("rfs_action")
        if rfs_action in WORKSPACE_OPERATIONS:
          service = getattr(self, "workspace_service", None)
          if service is None:
            registry = getattr(self, "workspace_registry", None)
            if registry is None:
              registry = WorkspaceRegistry()
              self.workspace_registry = registry
            service = WorkspaceService(registry)
            self.workspace_service = service
          result = dispatch_brokered_workspace_request(
              req_obj, service, self.request_broker
          )
        else:
          service = getattr(self, "rfs_service", None)
          if service is None:
            service = RFSService()
            self.rfs_service = service
          result = dispatch_brokered_rfs_request(
              req_obj, service, self.request_broker
          )
      except RFSException as exc:
        result = {
            "req_id": req_obj.get("req_id", 0),
            "action": "rfs",
            "request_id": req_obj.get("request_id"),
            "request_state": "failed",
            "success": False,
            "error": exc.as_error(),
        }
      except Exception as exc:
        result = {
            "req_id": req_obj.get("req_id", 0),
            "action": "rfs",
            "request_id": req_obj.get("request_id"),
            "request_state": "unknown",
            "success": False,
            "error": {
                "code": "RFS_DISPATCH_UNKNOWN",
                "message": "remote RFS dispatch failed before a reliable result could be recorded",
            },
        }
    # Legacy EDA discovery and GUI filesystem commands remain unchanged.
    elif req_obj.get("action") == "eda_versions":
      installs = CadenceVersionManager.discover_installations()
      result = {
          "req_id": req_obj.get("req_id", 0),
          "action": "eda_versions",
          "success": True,
          "versions": installs,
      }
    else:
      result = FSEngine.dispatch(req_obj)
    compressed_resp = FSEngine.pack_payload(result)
    self.send_frame(FrameType.FS_RESPONSE, compressed_resp)

  def _ensure_runtime_registry(self):
    """Return the local generic registry, including for lightweight test workers."""
    registry = getattr(self, "runtime_registry", None)
    if registry is None:
      registry = create_legacy_runtime_registry(
          lambda: self.eda_executor,
          lambda: self.shell_engine,
      )
      self.runtime_registry = registry
    return registry

  def _exec_eda_async(
      self,
      script: str,
      hint: str,
      log_fn,
      version: str = "auto",
      target_file: str = "",
      timeout: int = 60,
      keep_open: bool = False,
      request_id: Optional[str] = None,
  ):
    def execute_script() -> Dict[str, Any]:
      request = RuntimeExecutionRequest(
          operation="execute",
          request_id=request_id,
          payload={
              "script": script,
              "hint": hint,
              "version": version,
              "target_file": target_file,
              "timeout": timeout,
              "keep_open": keep_open,
          },
      )
      profile_id = select_eda_profile(
          script,
          hint,
          capture_session_enabled=getattr(
              self, "capture_tcl_adapter_registered", False
          ),
      )
      return self._ensure_runtime_registry().execute(
          profile_id,
          request,
          RuntimeExecutionContext(log_callback=log_fn),
      )

    if request_id:
      broker_payload = {
          "script": script,
          "hint": hint,
          "version": version,
          "target_file": target_file,
          "timeout": timeout,
          "keep_open": keep_open,
      }
      try:
        outcome = self.request_broker.execute(
            request_id,
            "eda.execute",
            broker_payload,
            execute_script,
        )
      except Exception as exc:
        outcome = {
            "disposition": "unknown",
            "state": "unknown",
            "error": {
                "code": "BROKER_STORAGE_ERROR",
                "message": str(exc),
            },
        }

      if outcome.get("disposition") == "in_progress":
        # The original worker owns execution and will publish the single result.
        return

      if outcome.get("error"):
        response = {
            "returncode": -1,
            "request_state": "failed",
            "error": outcome["error"],
        }
      else:
        response = dict(outcome.get("result") or {})
        if outcome.get("state") == "unknown":
          response["request_state"] = "unknown"
          response.setdefault("returncode", -1)
        elif outcome.get("state") == "failed":
          response["request_state"] = "failed"
          response.setdefault("returncode", -1)

      response["request_id"] = request_id
      try:
        encoded = encode_bounded_json_payload(response, MAX_PAYLOAD_LEN)
      except RequestTrackerError as exc:
        fallback = {
            "request_id": request_id,
            "returncode": -1,
            "request_state": "failed",
            "error": {
                "code": "RESULT_ENCODING_ERROR",
                "message": str(exc),
            },
        }
        encoded = encode_bounded_json_payload(fallback, MAX_PAYLOAD_LEN)
      self.send_frame(FrameType.EDA_TASK_FIN, encoded)
      return

    # Legacy GUI-originated one-shot task: preserve the old response shape.
    try:
      result = execute_script()
      response = {"returncode": result["returncode"]}
    except Exception as exc:
      response = {"returncode": -1}
      log_fn(f"[AirBridge] EDA execution failed: {exc}")
    self.send_frame(
        FrameType.EDA_TASK_FIN,
        json.dumps(response).encode("utf-8"),
    )


# ==============================================================================

  def _close_eda_application_async(self, application: str):
    """Close a previously launched Cadence GUI without force-killing it."""
    def stream_log(line: str):
      self.send_frame(FrameType.EDA_LOG_STREAM, line.encode("utf-8"))

    try:
      app_key = (application or "").strip().lower()
      if app_key == "capture":
        adapter = getattr(self, "capture_tcl_adapter", None)
        if adapter is None:
          stream_log(
              "[EDA Close] Capture Runtime Adapter 不可用；"
              "不会尝试关闭用户手动启动的 Capture"
          )
          return
        success, message = adapter.close_session(
            RuntimeExecutionContext(log_callback=stream_log)
        )
        if not success:
          stream_log(message)
        return
      self.eda_executor.close_application(application, stream_log)
    except Exception as exc:
      stream_log(f"[EDA Close] 关闭 {application} 时发生异常: {exc}")

  def _handle_shell_exec(self, req: Dict[str, Any]):
    """Execute a remote Shell request through the generic B-side request broker."""
    command = req.get("command") or req.get("cmd") or ""
    shell = req.get("shell", "powershell")
    cwd = req.get("cwd", "")
    try:
      timeout = int(req.get("timeout", 60) or 60)
    except (TypeError, ValueError):
      timeout = 60
    async_mode = bool(req.get("async", False))
    env = req.get("env") or {}
    safe_env = env if isinstance(env, dict) else {}

    request_id = req.get("request_id")

    def execute_shell() -> Dict[str, Any]:
      request = RuntimeExecutionRequest(
          operation="execute",
          request_id=request_id,
          payload={
              "command": command,
              "shell": shell,
              "cwd": cwd,
              "timeout": timeout,
              "async": async_mode,
              "env": safe_env,
          },
      )
      return self._ensure_runtime_registry().execute(
          "legacy-shell-process",
          request,
      )
    if request_id:
      broker_payload = {
          key: value
          for key, value in req.items()
          if key not in ("request_id", "wait_timeout_ms")
      }
      try:
        outcome = self.request_broker.execute(
            request_id,
            "shell.exec",
            broker_payload,
            execute_shell,
        )
      except Exception as exc:
        outcome = {
            "disposition": "unknown",
            "state": "unknown",
            "error": {
                "code": "BROKER_STORAGE_ERROR",
                "message": str(exc),
            },
        }

      if outcome.get("disposition") == "in_progress":
        # A duplicate frame must not launch a second process. The original
        # request thread will deliver its result when execution returns.
        return

      if outcome.get("error"):
        res = {
            "success": False,
            "request_state": "failed",
            "error": outcome["error"],
        }
      else:
        res = dict(outcome.get("result") or {})
        if outcome.get("state") == "unknown":
          res["request_state"] = "unknown"
          res.setdefault("success", False)
        elif outcome.get("state") == "failed":
          res["request_state"] = "failed"
          res.setdefault("success", False)
      res["request_id"] = request_id
    else:
      # Legacy uncorrelated GUI request: keep the previous direct behavior.
      try:
        res = execute_shell()
      except Exception as exc:
        res = {"success": False, "error": str(exc)}

    # Sync result or async-start acknowledgement is returned as one bounded frame.
    try:
      response_payload = encode_bounded_json_payload(res, MAX_PAYLOAD_LEN)
    except RequestTrackerError as exc:
      bounded = {
          "success": False,
          "request_id": request_id,
          "error": {
              "code": "RESULT_ENCODING_ERROR",
              "message": f"result exceeds ABFP frame capacity: {exc}",
          },
      }
      response_payload = encode_bounded_json_payload(bounded, MAX_PAYLOAD_LEN)
    self.send_frame(FrameType.SHELL_RESULT, response_payload)
    if not async_mode:
      if res.get("success"):
        self.sig.sig_rx_log.emit(
            "SHELL",
            f"[{res.get('task_id')}] exit={res.get('exit_code')} "
            f"stdout_len={len(res.get('stdout') or '')}",
        )
      else:
        self.sig.sig_rx_log.emit(
            "SHELL",
            f"执行失败: {res.get('error', res)}",
        )
