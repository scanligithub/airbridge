# -*- coding: utf-8 -*-
"""AirBridge HTTP API server."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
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
    AgentAuthorizationError,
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
    self._shutdown_event = threading.Event()
    self._release_threads: set[threading.Thread] = set()
    self._active_release_threads = 0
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

  def _shutdown_status(self, *, started_at, stopped, error=None):
    with self._handler_condition:
      alive_release_threads = sorted(
          thread.name
          for thread in self._release_threads
          if thread.is_alive()
      )
      active_handlers = self._active_handlers
      active_release_threads = self._active_release_threads
    listener_open = self._server is not None
    security_store_open = self.security_store is not None

    if not stopped and error is None:
      reasons = []
      if active_handlers:
        reasons.append(f"in-flight HTTP handler(s): {active_handlers}")
      if active_release_threads:
        reasons.append(
            f"active AgentExecutionRelease thread(s): {active_release_threads}"
        )
      if alive_release_threads:
        reasons.append(
            "AgentExecutionRelease thread(s) still alive: "
            + ", ".join(alive_release_threads)
        )
      if listener_open:
        reasons.append("HTTP listener remains open")
      if security_store_open:
        reasons.append("SecurityStore remains open")
      error = "; ".join(reasons) or "HTTP shutdown is not yet complete"

    return {
        "stopped": bool(stopped),
        "state": "stopped" if stopped else "shutdown_blocked",
        "shutting_down": True,
        "active_handlers": active_handlers,
        "active_release_threads": active_release_threads,
        "alive_release_thread_names": alive_release_threads,
        "listener_open": listener_open,
        "security_store_open": security_store_open,
        "elapsed_ms": round((time.monotonic() - started_at) * 1000.0, 3),
        "error": error,
    }

  def _start_execution_release_waiter(
    self,
    *,
    request_id: str,
    owner_agent_id: str,
    owner_token_id: str,
    worker_ref,
    security_ref,
    poll_interval: float = 0.2,
  ) -> bool:
    """Start a tracked waiter; uncertainty or shutdown retains the execution reservation."""
    def release_when_request_finishes():
      try:
        while True:
          final_state = worker_ref.request_tracker.get(request_id).get("state")
          if final_state in ("completed", "failed", "unknown"):
            final_http_status = (
                200 if final_state == "completed"
                else 502 if final_state == "failed"
                else 503
            )
            try:
              security_ref.audit_request(
                  agent_id=owner_agent_id,
                  token_id=owner_token_id,
                  method="ASYNC",
                  path="/api/v1/eda/execute",
                  decision=final_state,
                  http_status=final_http_status,
                  reason_code="ASYNC_EXECUTION_FINALIZED",
                  request_id=request_id,
              )
            except Exception:
              # Keep the persistent reservation when the outcome/audit is uncertain.
              if final_state == "unknown":
                return
            if final_state in ("completed", "failed"):
              security_ref.end_execution(owner_agent_id, request_id)
            # UNKNOWN is terminal for this waiter but never frees the reservation.
            return

          # Event.wait() provides an immediate stop wakeup for pending/accepted/
          # not_found requests. No SecurityStore access follows this branch.
          if self._shutdown_event.wait(max(0.01, float(poll_interval))):
            return
      except Exception:
        # Retain the reservation rather than freeing quota on uncertainty.
        return
      finally:
        with self._handler_condition:
          if self._active_release_threads > 0:
            self._active_release_threads -= 1
          self._handler_condition.notify_all()

    with self._handler_condition:
      self._release_threads = {
          thread for thread in self._release_threads if thread.is_alive()
      }
      if self._shutting_down:
        return False

      thread = threading.Thread(
          target=release_when_request_finishes,
          name=f"AgentExecutionRelease-{request_id[:8]}",
          daemon=True,
      )
      self._release_threads.add(thread)
      self._active_release_threads += 1
      try:
        # Registration and start are atomic with begin_shutdown(): a waiter
        # cannot be omitted from the shutdown drain after admission.
        thread.start()
      except Exception:
        self._release_threads.discard(thread)
        self._active_release_threads -= 1
        self._handler_condition.notify_all()
        return False
      self._handler_condition.notify_all()
      return True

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
          if path == "/api/v1/artifact-staging/roots/upload":
            return "artifact.upload"
          if path == "/api/v1/artifact-staging/roots/download":
            return "artifact.download"
          if path.startswith("/api/v1/fs/"):
            return "filesystem.read"
          if path.startswith("/api/v1/shell/"):
            return "shell.read"
        elif method == "POST":
          if path == "/api/v1/rfs/roots":
            return "fs.roots.read"
          if path == "/api/v1/artifacts/download":
            return "artifact.download"
          if path == "/api/v1/artifacts/upload":
            return "artifact.upload"
          workspace_scopes = {"/api/v1/workspace/open": "fs.workspace.open", "/api/v1/workspace/close": "fs.workspace.open", "/api/v1/workspace/list_open": "fs.workspace.open", "/api/v1/workspace/release": "fs.workspace.open", "/api/v1/workspace/stat": "fs.read", "/api/v1/workspace/list": "fs.read", "/api/v1/workspace/read": "fs.read", "/api/v1/workspace/write": "fs.write", "/api/v1/workspace/mkdir": "fs.write", "/api/v1/workspace/move": "fs.move", "/api/v1/workspace/delete": "fs.delete"}
          if path in workspace_scopes:
            return workspace_scopes[path]
          if path in (
              "/api/v1/rfs/stat",
              "/api/v1/rfs/list",
              "/api/v1/rfs/read",
          ):
            return "fs.read"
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
        if not principal.allows(required_scope) and not (
            method == "POST"
            and path == "/api/v1/artifacts/download"
            and principal.allows("fs.read")
        ) and not (
            method == "POST"
            and path == "/api/v1/artifacts/upload"
            and principal.allows("fs.write")
        ):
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

        elif path in (
            "/api/v1/artifact-staging/roots/upload",
            "/api/v1/artifact-staging/roots/download",
        ):
          direction = path.rsplit("/", 1)[-1]
          try:
            from artifact_staging import (
                ArtifactStagingError,
                ArtifactStagingService,
            )
            result = ArtifactStagingService().list_roots(direction)
            self._reply_json(200, result)
          except ArtifactStagingError as exc:
            # Never expose configured paths or raw registry content in errors.
            self._reply_json(503, {
                "success": False,
                "error": {
                    "code": exc.code,
                    "message": "Artifact staging root discovery is unavailable or unsafe.",
                },
            })
          except Exception:
            self._reply_json(503, {
                "success": False,
                "error": {
                    "code": "STAGING_REGISTRY_UNAVAILABLE",
                    "message": "Artifact staging root discovery is unavailable.",
                },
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

            # Pending and accepted requests retain their durable execution
            # reservation. The server owns and drains the release waiter.
            if result.get("state") in ("pending", "accepted"):
              server_owner._start_execution_release_waiter(
                  request_id=request_id,
                  owner_agent_id=owner_agent_id,
                  owner_token_id=self._principal.token_id,
                  worker_ref=worker_ref,
                  security_ref=security_ref,
              )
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

        elif path == "/api/v1/artifacts/download":
          try:
            body = json.loads(raw_body) if raw_body else {}
          except (TypeError, ValueError):
            body = None
          if not isinstance(body, dict):
            self._reply_json(400, {"success": False, "state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "request body must be an object"}})
            return
          allowed = {
              "request_id",
              "workspace_id",
              "relative_path",
              "local_root_id",
              "local_relative_path",
              "expected_sha256",
              "overwrite",
          }
          required = {
              "request_id",
              "workspace_id",
              "relative_path",
              "local_root_id",
              "local_relative_path",
          }
          if set(body) - allowed or required - set(body):
            self._reply_json(400, {"success": False, "state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "missing or unexpected Artifact download fields"}})
            return
          try:
            rid = worker_ref.request_tracker.validate_request_id(body.get("request_id"))
          except RequestTrackerError as exc:
            self._reply_json(400, {"success": False, "state": "not_submitted", "error": {"code": "INVALID_REQUEST_ID", "message": str(exc)}})
            return
          self._set_request_audit(rid)
          agent = self._principal.agent_id
          wid = body.get("workspace_id")
          owner = security_ref.get_workspace_owner(wid) if isinstance(wid, str) else None
          if owner is None or owner["owner_agent_id"] != agent or owner["status"] != "active":
            self._audit_decision = "denied"
            self._audit_reason = "WORKSPACE_NOT_OWNED_OR_INACTIVE"
            self._reply_json(404, {"success": False, "request_id": rid, "state": "not_found"})
            return
          overwrite = body.get("overwrite", False)
          if not isinstance(overwrite, bool):
            self._reply_json(400, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "overwrite must be a boolean"}})
            return
          try:
            from rfs_engine import RFSException, validate_relative_path
            remote_parts = validate_relative_path(body.get("relative_path"), allow_root=False)
            local_parts = validate_relative_path(body.get("local_relative_path"), allow_root=False)
            remote_rel = "/".join(remote_parts)
            local_rel = "/".join(local_parts)
          except RFSException as exc:
            self._reply_json(400, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": exc.code, "message": exc.message}})
            return
          try:
            from artifact_download import (
                DEFAULT_LOCAL_ROOT_ID,
                DEFAULT_MAX_FILE_BYTES,
                default_artifact_download_dir,
            )
            from artifact_staging import ArtifactStagingError, ArtifactStagingService
            requested_root_id = body.get("local_root_id")
            if requested_root_id == DEFAULT_LOCAL_ROOT_ID:
              staging_root_id = DEFAULT_LOCAL_ROOT_ID
              staging_root_path = default_artifact_download_dir()
              staging_max_bytes = DEFAULT_MAX_FILE_BYTES
              os.makedirs(staging_root_path, exist_ok=True)
            else:
              staging_root = ArtifactStagingService().registry.get(
                  requested_root_id, "download"
              )
              staging_root_id = staging_root.local_root_id
              staging_root_path = staging_root.path
              staging_max_bytes = staging_root.max_file_bytes
            root_real = os.path.realpath(staging_root_path)
            target_path = os.path.realpath(os.path.join(root_real, *local_parts))
            if os.path.commonpath([root_real, target_path]) != root_real or target_path == root_real:
              raise ArtifactStagingError("STAGING_PATH_TRAVERSAL", "local_relative_path escapes staging root")
          except ArtifactStagingError as exc:
            status = 400 if exc.code in ("LOCAL_ROOT_ID_REQUIRED", "LOCAL_ROOT_NOT_FOUND", "STAGING_DIRECTION_DENIED", "STAGING_PATH_TRAVERSAL") else 503
            self._reply_json(status, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": exc.code, "message": exc.message}})
            return
          except Exception:
            self._reply_json(503, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": "STAGING_REGISTRY_UNAVAILABLE", "message": "Artifact staging root validation is unavailable."}})
            return

          security_ref.bind_request_owner(rid, agent)
          result = worker_ref.pull_workspace_artifact_async(
              request_id=rid,
              workspace_id=wid,
              relative_path=remote_rel,
              owner_agent_id=agent,
              target_path=target_path,
              local_root_id=staging_root_id,
              local_relative_path=local_rel,
              expected_sha256=body.get("expected_sha256"),
              max_file_bytes=staging_max_bytes,
              overwrite=overwrite,
          )
          if not result.get("success"):
            if result.get("state") == "not_submitted":
              security_ref.release_request_owner(rid, agent)
            err_code = (result.get("error") or {}).get("code", "")
            status = 409 if err_code in ("ARTIFACT_TRANSFER_BUSY", "FILE_EXISTS") else 400 if err_code in ("INVALID_SHA256", "INVALID_REQUEST_ID") else 503
            self._reply_json(status, result)
            return
          self._reply_json(202, result)

        elif path == "/api/v1/artifacts/upload":
          try:
            body = json.loads(raw_body) if raw_body else {}
          except (TypeError, ValueError):
            body = None
          if not isinstance(body, dict):
            self._reply_json(400, {"success": False, "state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "request body must be an object"}})
            return
          allowed = {
              "request_id",
              "local_root_id",
              "local_relative_path",
              "workspace_id",
              "relative_path",
              "overwrite",
              "compression",
              "chunk_size",
          }
          required = {
              "request_id",
              "local_root_id",
              "local_relative_path",
              "workspace_id",
              "relative_path",
          }
          if set(body) - allowed or required - set(body):
            self._reply_json(400, {"success": False, "state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "missing or unexpected Artifact upload fields"}})
            return
          try:
            rid = worker_ref.request_tracker.validate_request_id(body.get("request_id"))
          except RequestTrackerError as exc:
            self._reply_json(400, {"success": False, "state": "not_submitted", "error": {"code": "INVALID_REQUEST_ID", "message": str(exc)}})
            return
          self._set_request_audit(rid)
          agent = self._principal.agent_id
          wid = body.get("workspace_id")
          owner = security_ref.get_workspace_owner(wid) if isinstance(wid, str) else None
          if owner is None or owner["owner_agent_id"] != agent or owner["status"] != "active":
            self._audit_decision = "denied"
            self._audit_reason = "WORKSPACE_NOT_OWNED_OR_INACTIVE"
            self._reply_json(404, {"success": False, "request_id": rid, "state": "not_found"})
            return
          overwrite = body.get("overwrite", False)
          compression = body.get("compression", "auto")
          chunk_size = body.get("chunk_size", 4096)
          if not isinstance(overwrite, bool) or compression not in ("auto", "zlib", "none") or isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or not 1024 <= chunk_size <= 16384:
            self._reply_json(400, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "invalid upload overwrite/compression/chunk_size"}})
            return
          try:
            from rfs_engine import RFSException, validate_relative_path
            remote_parts = validate_relative_path(body.get("relative_path"), allow_root=False)
            local_parts = validate_relative_path(body.get("local_relative_path"), allow_root=False)
            remote_rel = "/".join(remote_parts)
          except RFSException as exc:
            self._reply_json(400, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": exc.code, "message": exc.message}})
            return
          try:
            from artifact_staging import ArtifactStagingError, ArtifactStagingService
            from artifact_upload import (
                DEFAULT_MAX_UPLOAD_BYTES,
                DEFAULT_UPLOAD_LOCAL_ROOT_ID,
                default_artifact_upload_dir,
            )
            requested_root_id = body.get("local_root_id")
            if requested_root_id == DEFAULT_UPLOAD_LOCAL_ROOT_ID:
              staging_root_path = default_artifact_upload_dir()
              staging_max_bytes = DEFAULT_MAX_UPLOAD_BYTES
              os.makedirs(staging_root_path, exist_ok=True)
            else:
              staging_root = ArtifactStagingService().registry.get(
                  requested_root_id, "upload"
              )
              staging_root_path = staging_root.path
              staging_max_bytes = staging_root.max_file_bytes
            root_real = os.path.realpath(staging_root_path)
            source_path = os.path.realpath(os.path.join(root_real, *local_parts))
            if os.path.commonpath([root_real, source_path]) != root_real or source_path == root_real or not os.path.isfile(source_path):
              raise ArtifactStagingError("STAGING_PATH_TRAVERSAL", "local_relative_path is missing or escapes upload root")
            raw_size = os.path.getsize(source_path)
            if staging_max_bytes is not None and raw_size > staging_max_bytes:
              raise ArtifactStagingError("SIZE_LIMIT", "upload source exceeds staging root max_file_bytes")
            digest = hashlib.sha256()
            with open(source_path, "rb") as sfh:
              while True:
                blk = sfh.read(1024 * 1024)
                if not blk:
                  break
                digest.update(blk)
            expected_sha256 = digest.hexdigest()
          except ArtifactStagingError as exc:
            status = 400 if exc.code in ("LOCAL_ROOT_ID_REQUIRED", "LOCAL_ROOT_NOT_FOUND", "STAGING_DIRECTION_DENIED", "STAGING_PATH_TRAVERSAL", "SIZE_LIMIT") else 503
            self._reply_json(status, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": exc.code, "message": exc.message}})
            return
          except Exception:
            self._reply_json(503, {"success": False, "request_id": rid, "state": "not_submitted", "error": {"code": "STAGING_REGISTRY_UNAVAILABLE", "message": "Artifact upload staging root validation is unavailable."}})
            return

          security_ref.bind_request_owner(rid, agent)
          result = worker_ref.push_workspace_artifact_async(
              request_id=rid,
              source_path=source_path,
              workspace_id=wid,
              owner_agent_id=agent,
              relative_path=remote_rel,
              expected_sha256=expected_sha256,
              overwrite=overwrite,
              compression=compression,
              chunk_size=chunk_size,
              max_file_bytes=staging_max_bytes,
          )
          if not result.get("success"):
            if result.get("state") == "not_submitted":
              security_ref.release_request_owner(rid, agent)
            err_code = (result.get("error") or {}).get("code", "")
            status = 409 if err_code in ("ARTIFACT_TRANSFER_BUSY", "FILE_EXISTS") else 400 if err_code in ("INVALID_SHA256", "INVALID_REQUEST_ID", "INVALID_ARGUMENT") else 503
            self._reply_json(status, result)
            return
          self._reply_json(202, result)

        elif path.startswith("/api/v1/workspace/"):
          routes = {
            "/api/v1/workspace/open": ("workspace_open", {"request_id","path","mode"}, {"request_id","path"}),
            "/api/v1/workspace/close": ("workspace_close", {"request_id","workspace_id"}, {"request_id","workspace_id"}),
            "/api/v1/workspace/list_open": ("workspace_list_open", {"request_id"}, {"request_id"}),
            "/api/v1/workspace/release": ("workspace_release", {"request_id","workspace_id","idle_only"}, {"request_id"}),
            "/api/v1/workspace/stat": ("workspace_stat", {"request_id","workspace_id","relative_path"}, {"request_id","workspace_id"}),
            "/api/v1/workspace/list": ("workspace_list", {"request_id","workspace_id","relative_path","cursor","limit"}, {"request_id","workspace_id"}),
            "/api/v1/workspace/read": ("workspace_read", {"request_id","workspace_id","relative_path","offset","length"}, {"request_id","workspace_id"}),
            "/api/v1/workspace/write": ("workspace_write", {"request_id","workspace_id","relative_path","content_base64","mode","expected_version"}, {"request_id","workspace_id","relative_path","content_base64"}),
            "/api/v1/workspace/mkdir": ("workspace_mkdir", {"request_id","workspace_id","relative_path","parents"}, {"request_id","workspace_id","relative_path"}),
            "/api/v1/workspace/move": ("workspace_move", {"request_id","workspace_id","source_relative_path","destination_relative_path","expected_version"}, {"request_id","workspace_id","source_relative_path","destination_relative_path"}),
            "/api/v1/workspace/delete": ("workspace_delete", {"request_id","workspace_id","relative_path"}, {"request_id","workspace_id","relative_path"}),
          }
          config = routes.get(path)
          if config is None:
            self._reply_json(404, {"success": False, "state": "not_found"}); return
          operation, allowed, required = config
          try:
            body = json.loads(raw_body) if raw_body else {}
          except (TypeError, ValueError):
            body = None
          if not isinstance(body, dict):
            self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "request body must be an object"}}); return
          if "owner_agent_id" in body or "allowed_ops" in body:
            self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "IDENTITY_FIELDS_FORBIDDEN", "message": "owner_agent_id and allowed_ops are server-controlled"}}); return
          if set(body) - allowed or required - set(body):
            self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "missing or unexpected Workspace fields"}}); return
          try:
            rid = worker_ref.request_tracker.validate_request_id(body.get("request_id"))
          except RequestTrackerError as exc:
            self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "INVALID_REQUEST_ID", "message": str(exc)}}); return
          self._set_request_audit(rid)
          agent = self._principal.agent_id
          wid = body.get("workspace_id")
          owner = None
          if operation not in ("workspace_open", "workspace_list_open") and not (operation == "workspace_release" and wid is None):
            owner = security_ref.get_workspace_owner(wid) if isinstance(wid, str) else None
            if owner is None or owner["owner_agent_id"] != agent or (owner["status"] != "active" and operation not in ("workspace_close", "workspace_release")):
              self._audit_decision = "denied"; self._audit_reason = "WORKSPACE_NOT_OWNED_OR_INACTIVE"
              self._reply_json(404, {"success": False, "request_id": rid, "request_state": "not_found"}); return
          if operation == "workspace_release" and "idle_only" in body and not isinstance(body.get("idle_only"), bool):
            self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "INVALID_ARGUMENT", "message": "idle_only must be a boolean"}}); return
          if operation == "workspace_open":
            has_write_capability = any(self._principal.allows(scope) for scope in ("fs.write", "fs.move", "fs.delete"))
            mode = body.get("mode") if "mode" in body else ("rw" if has_write_capability else "ro")
            if mode not in ("ro", "rw"):
              self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "INVALID_WORKSPACE_MODE", "message": "mode must be ro or rw"}}); return
            if mode == "rw" and not has_write_capability:
              self._reply_json(403, {"success": False, "request_state": "not_submitted", "error": {"code": "AGENT_SCOPE_DENIED", "message": "rw Workspace requires fs.write"}}); return
          if operation == "workspace_read":
            n = body.get("length", 40960)
            offset = body.get("offset", 0)
            if isinstance(n, bool) or not isinstance(n, int) or n < 0 or n > 40960 or isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > (2**63 - 1):
              self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "WORKSPACE_READ_LIMIT", "message": "length must be 0..40960 and offset a non-negative integer"}}); return
          if operation == "workspace_write":
            import base64, binascii
            encoded = body.get("content_base64")
            try:
              decoded = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else None
            except (ValueError, binascii.Error):
              decoded = None
            if decoded is None:
              self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "INVALID_BASE64", "message": "content_base64 is invalid"}}); return
            if len(decoded) > 40960:
              self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "WORKSPACE_WRITE_LIMIT", "message": "decoded content exceeds 40960 bytes"}}); return
          args = {k:v for k,v in body.items() if k != "request_id"}
          if operation == "workspace_open": args["mode"] = mode
          defaults = {"workspace_release":{"workspace_id":None,"idle_only":True}, "workspace_stat":{"relative_path":""}, "workspace_list":{"relative_path":"","cursor":None,"limit":100}, "workspace_read":{"relative_path":"","offset":0,"length":40960}, "workspace_write":{"mode":"create","expected_version":None}, "workspace_mkdir":{"parents":False}, "workspace_move":{"expected_version":None}}
          for k,v in defaults.get(operation, {}).items(): args.setdefault(k,v)
          canonical = json.dumps({"rfs_action":operation,"arguments":args},ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")
          try:
            security_ref.bind_rfs_request_contract(rid, agent, operation, hashlib.sha256(canonical).hexdigest())
          except AgentAuthorizationError:
            self._audit_decision="denied"; self._audit_reason="REQUEST_NOT_OWNED"
            self._reply_json(404, {"success":False,"request_id":rid,"request_state":"not_found"}); return
          except AgentSecurityError as exc:
            if "REQUEST_ID_CONFLICT" in str(exc):
              self._audit_decision="denied"; self._audit_reason="WORKSPACE_REQUEST_ID_CONFLICT"
              self._reply_json(409, {"success":False,"request_id":rid,"request_state":"unknown","error":{"code":"REQUEST_ID_CONFLICT","message":"request_id payload conflict"}})
            else:
              self._reply_json(503, {"success":False,"request_id":rid,"request_state":"unknown","error":{"code":"REQUEST_CONTRACT_UNAVAILABLE","message":"request contract unavailable"}})
            return
          cached = worker_ref.request_tracker.get(rid)
          if cached and cached.get("state") in ("pending","accepted"):
            self._reply_json(202, {"success":True,"request_id":rid,"request_state":"running","result":cached.get("result")}); return
          remote = {"request_id":rid,"rfs_action":operation,"owner_agent_id":agent,**args}
          try:
            result = worker_ref.send_rfs_request_sync(remote, timeout=15.0)
          except Exception:
            result = {"success":False,"request_id":rid,"request_state":"unknown","error":{"code":"WORKSPACE_SUBMISSION_UNKNOWN","message":"retry with the identical request_id and body"}}
          if not isinstance(result, dict):
            result = {"success":False,"request_id":rid,"request_state":"unknown","error":{"code":"WORKSPACE_RESPONSE_INVALID","message":"invalid response"}}
          result.setdefault("request_id", rid)
          state = result.get("request_state","unknown")
          payload = result.get("result") if isinstance(result.get("result"),dict) else {}
          if operation == "workspace_open" and isinstance(payload, dict):
            effective_ops = []
            if self._principal.allows("fs.read"):
              effective_ops.extend(("stat", "list", "read"))
            payload["mode"] = mode
            if mode == "rw":
              if self._principal.allows("fs.write"):
                effective_ops.extend(("write", "mkdir"))
              if self._principal.allows("fs.move"):
                effective_ops.append("move")
              if self._principal.allows("fs.delete"):
                effective_ops.append("delete")
            payload["allowed_ops"] = effective_ops
          if operation == "workspace_open" and state in ("completed","succeeded") and result.get("success") and isinstance(payload.get("workspace_id"),str):
            try:
              security_ref.bind_workspace_owner(payload["workspace_id"],agent)
            except AgentAuthorizationError:
              self._audit_decision="denied"; self._audit_reason="WORKSPACE_OWNER_CONFLICT"
              self._reply_json(404, {"success":False,"request_id":rid,"request_state":"not_found"}); return
          if operation == "workspace_close" and state in ("completed","succeeded") and result.get("success"):
            security_ref.close_workspace_owner(wid,agent)
          if operation == "workspace_release" and state in ("completed","succeeded") and result.get("success"):
            for released_id in payload.get("released_workspace_ids") or ():
              if isinstance(released_id, str):
                security_ref.close_workspace_owner(released_id, agent)
          err = result.get("error") if isinstance(result.get("error"),dict) else {}
          if err.get("code") == "REQUEST_ID_CONFLICT":
            result["request_state"]="unknown"; self._reply_json(409,result)
          elif state in ("completed","succeeded"): self._reply_json(200,result)
          elif state in ("running","accepted","pending"): self._reply_json(202,result)
          elif state == "failed": self._reply_json(502,result)
          else:
            result["request_state"]="unknown"; self._reply_json(503,result)

        elif path.startswith("/api/v1/rfs/"):
          # New root-aware RFS is a distinct channel. Never route this to the
          # legacy absolute-path FSEngine or send_fs_request_sync().
          try:
            req_data = json.loads(raw_body) if raw_body else {}
          except (TypeError, ValueError, json.JSONDecodeError):
            req_data = None
          route_actions = {
              "/api/v1/rfs/roots": ("roots_list", {"request_id"}, {"request_id"}),
              "/api/v1/rfs/stat": (
                  "stat", {"request_id", "root_id", "relative_path"},
                  {"request_id", "root_id", "relative_path"},
              ),
              "/api/v1/rfs/list": (
                  "list", {"request_id", "root_id", "relative_path", "cursor", "limit"},
                  {"request_id", "root_id", "relative_path"},
              ),
              "/api/v1/rfs/read": (
                  "read", {"request_id", "root_id", "relative_path", "offset", "length"},
                  {"request_id", "root_id", "relative_path"},
              ),
          }
          route_config = route_actions.get(path)
          if route_config is None:
            self._audit_reason = "RFS_ROUTE_NOT_FOUND"
            self._reply_json(404, {"success": False, "state": "not_found"})
            return

          operation, allowed_fields, required_fields = route_config
          if not isinstance(req_data, dict):
            self._reply_json(400, {
                "success": False, "state": "not_submitted",
                "error": {"code": "INVALID_ARGUMENT", "message": "request body must be a JSON object"},
            })
            return
          supplied_fields = set(req_data)
          if supplied_fields - allowed_fields or required_fields - supplied_fields:
            self._reply_json(400, {
                "success": False, "state": "not_submitted",
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": "RFS request has missing or unexpected fields",
                },
            })
            return

          if operation != "roots_list":
            root_id = req_data.get("root_id")
            relative_path = req_data.get("relative_path")
            if (
                not isinstance(root_id, str)
                or not root_id
                or len(root_id) > 128
                or not isinstance(relative_path, str)
                or len(relative_path) > 2048
            ):
              self._reply_json(400, {
                  "success": False, "state": "not_submitted",
                  "error": {
                      "code": "INVALID_ARGUMENT",
                      "message": "root_id and relative_path must be bounded strings",
                  },
              })
              return
          if operation == "list":
            cursor = req_data.get("cursor")
            limit = req_data.get("limit", 100)
            if cursor is not None and (
                not isinstance(cursor, str) or len(cursor) > 4096
            ):
              self._reply_json(400, {
                  "success": False, "state": "not_submitted",
                  "error": {"code": "INVALID_ARGUMENT", "message": "cursor is invalid"},
              })
              return
            if (
                isinstance(limit, bool)
                or not isinstance(limit, int)
                or not 1 <= limit <= 1000
            ):
              self._reply_json(400, {
                  "success": False, "state": "not_submitted",
                  "error": {"code": "INVALID_ARGUMENT", "message": "limit must be an integer in 1..1000"},
              })
              return
          if operation == "read":
            offset = req_data.get("offset", 0)
            length = req_data.get("length")
            if (
                isinstance(offset, bool)
                or not isinstance(offset, int)
                or not 0 <= offset <= (2**63 - 1)
                or (
                    length is not None
                    and (
                        isinstance(length, bool)
                        or not isinstance(length, int)
                        or length < 0
                    )
                )
            ):
              self._reply_json(400, {
                  "success": False, "state": "not_submitted",
                  "error": {
                      "code": "INVALID_ARGUMENT",
                      "message": "offset and length must be non-negative integers",
                  },
              })
              return

          try:
            request_id = worker_ref.request_tracker.validate_request_id(
                req_data.get("request_id")
            )
          except RequestTrackerError as exc:
            self._reply_json(400, {
                "success": False, "state": "not_submitted",
                "error": {"code": "INVALID_REQUEST_ID", "message": str(exc)},
            })
            return
          self._set_request_audit(request_id)

          existing = worker_ref.request_tracker.get(request_id)
          existing_state = existing.get("state")

          # Canonicalize optional defaults before binding the UUID. A caller
          # may omit a default parameter on a replay without changing the
          # logical operation or its payload identity.
          if operation == "roots_list":
            normalized_arguments = {}
          elif operation in ("stat",):
            normalized_arguments = {
                "root_id": req_data["root_id"],
                "relative_path": req_data["relative_path"],
            }
          elif operation == "list":
            normalized_arguments = {
                "root_id": req_data["root_id"],
                "relative_path": req_data["relative_path"],
                "cursor": req_data.get("cursor"),
                "limit": req_data.get("limit", 100),
            }
          else:
            normalized_arguments = {
                "root_id": req_data["root_id"],
                "relative_path": req_data["relative_path"],
                "offset": req_data.get("offset", 0),
                "length": req_data.get("length"),
            }
          canonical_contract = json.dumps(
              {
                  "rfs_action": operation,
                  "arguments": normalized_arguments,
              },
              ensure_ascii=False,
              sort_keys=True,
              separators=(",", ":"),
              allow_nan=False,
          ).encode("utf-8")
          contract_sha256 = hashlib.sha256(canonical_contract).hexdigest()
          try:
            security_ref.bind_rfs_request_contract(
                request_id,
                self._principal.agent_id,
                operation,
                contract_sha256,
            )
          except AgentAuthorizationError:
            self._audit_decision = "denied"
            self._audit_reason = "REQUEST_NOT_OWNED"
            self._reply_json(404, {
                "request_id": request_id,
                "state": "not_found",
                "error": "request_id is unknown or not owned by this Agent",
            })
            return
          except AgentSecurityError as exc:
            if "REQUEST_ID_CONFLICT" in str(exc):
              self._audit_decision = "denied"
              self._audit_reason = "RFS_REQUEST_ID_CONFLICT"
              preserved_state = (
                  existing_state
                  if existing_state in ("pending", "accepted", "completed", "failed", "unknown")
                  else "unknown"
              )
              self._reply_json(409, {
                  "request_id": request_id,
                  "request_state": preserved_state,
                  "success": False,
                  "error": {
                      "code": "REQUEST_ID_CONFLICT",
                      "message": "request_id is already bound to a different RFS operation or payload",
                  },
              })
              return
            self._audit_reason = "RFS_REQUEST_CONTRACT_UNAVAILABLE"
            self._reply_json(503, {
                "request_id": request_id,
                "request_state": "unknown",
                "success": False,
                "error": {
                    "code": "RFS_REQUEST_CONTRACT_UNAVAILABLE",
                    "message": "The request ownership and payload binding could not be verified; no RFS operation was submitted",
                },
            })
            return

          if existing_state in ("pending", "accepted"):
            self._reply_json(202, {
                "request_id": request_id,
                "request_state": "running",
                "result": existing.get("result"),
            })
            return
          if existing_state in ("completed", "failed"):
            cached = existing.get("result")
            if isinstance(cached, dict):
              status = 200 if existing_state == "completed" else 502
              self._reply_json(status, cached)
            else:
              self._reply_json(200 if existing_state == "completed" else 502, {
                  "request_id": request_id,
                  "request_state": existing_state,
                  "error": existing.get("error"),
              })
            return
          # UNKNOWN or an evicted Tracker entry may be explicitly re-sent
          # with the same UUID and exact contract. Host B RequestBroker
          # returns its cached outcome or applies its own de-duplication guard.

          remote_request = {
              "request_id": request_id,
              "rfs_action": operation,
              **normalized_arguments,
          }
          try:
            result = worker_ref.send_rfs_request_sync(
                remote_request, timeout=15.0
            )
          except Exception:
            # Submission may have crossed the serial boundary. Keep ownership
            # and report UNKNOWN rather than inviting a new request UUID.
            self._audit_reason = "RFS_SUBMISSION_OUTCOME_UNKNOWN"
            self._reply_json(503, {
                "success": False,
                "request_id": request_id,
                "request_state": "unknown",
                "error": {
                    "code": "RFS_SUBMISSION_OUTCOME_UNKNOWN",
                    "message": "RFS submission outcome could not be confirmed; query or retry this request_id",
                },
            })
            return

          if not isinstance(result, dict):
            result = {
                "success": False,
                "request_id": request_id,
                "request_state": "unknown",
                "error": {"code": "RFS_RESPONSE_INVALID", "message": "RFS response is not an object"},
            }
          if result.get("request_id") is None:
            result["request_id"] = request_id
          if (
              isinstance(result.get("error"), dict)
              and result["error"].get("code") == "REQUEST_ID_CONFLICT"
          ):
            # The B-side response is a conflict attempt, but the logical
            # request remains UNKNOWN and recoverable with its original body.
            result["request_state"] = "unknown"
            self._audit_reason = "RFS_REQUEST_ID_CONFLICT"
            self._reply_json(409, result)
            return
          state = result.get("request_state", "unknown")
          if state in ("completed", "succeeded"):
            status_code = 200
            self._audit_reason = "RFS_REQUEST_COMPLETED"
          elif state in ("running", "accepted", "pending"):
            status_code = 202
            self._audit_reason = "RFS_REQUEST_ACCEPTED"
          elif state == "failed":
            status_code = 502
            self._audit_reason = "RFS_REQUEST_FAILED"
          else:
            status_code = 503
            result["request_state"] = "unknown"
            self._audit_reason = "RFS_REQUEST_UNKNOWN"
          self._reply_json(status_code, result)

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
          try:
            legacy_body = json.loads(raw_body) if raw_body else {}
          except Exception:
            legacy_body = {}
          legacy_action = legacy_body.get("action") if isinstance(legacy_body, dict) else None
          if ((isinstance(legacy_action, str) and legacy_action.strip().lower() == "rfs") or (isinstance(legacy_body, dict) and "rfs_action" in legacy_body)):
            self._audit_decision = "denied"
            self._audit_reason = "LEGACY_FS_RFS_BYPASS_BLOCKED"
            self._reply_json(400, {"success": False, "request_state": "not_submitted", "error": {"code": "LEGACY_RFS_ROUTE_DISABLED", "message": "RFS requests must use the dedicated API"}})
            return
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

  def begin_shutdown(self) -> bool:
    """Permanently close HTTP admission and wake managed release waiters."""
    with self._handler_condition:
      changed = not self._shutting_down
      self._shutting_down = True
      self._shutdown_event.set()
      self._handler_condition.notify_all()
      return changed

  def wait_for_shutdown(
    self, timeout: Optional[float] = None
  ) -> Dict[str, Any]:
    """Drain HTTP handlers/release waiters and then release server-owned resources.

    A timeout is non-destructive: admission remains closed, the listener and
    SecurityStore remain available for a later retry, and no thread is killed.
    """
    started_at = time.monotonic()
    if not self._shutting_down:
      self.begin_shutdown()
    deadline = (
        None
        if timeout is None
        else time.monotonic() + max(0.0, float(timeout))
    )

    with self._stop_lock:
      with self._handler_condition:
        while self._active_handlers or self._active_release_threads:
          remaining = (
              None if deadline is None
              else deadline - time.monotonic()
          )
          if remaining is not None and remaining <= 0:
            return self._shutdown_status(
                started_at=started_at,
                stopped=False,
            )
          self._handler_condition.wait(timeout=remaining)
        release_threads = tuple(self._release_threads)

      # The active counter reaches zero just before the Python thread returns.
      # Join every registered waiter before closing its SecurityStore.
      for release_thread in release_threads:
        if release_thread is threading.current_thread():
          return self._shutdown_status(
              started_at=started_at,
              stopped=False,
              error="cannot join the current AgentExecutionRelease thread",
          )
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        release_thread.join(timeout=remaining)

      with self._handler_condition:
        alive_release_threads = [
            thread for thread in self._release_threads if thread.is_alive()
        ]
        self._release_threads = set(alive_release_threads)
        if self._active_handlers or self._active_release_threads or alive_release_threads:
          return self._shutdown_status(
              started_at=started_at,
              stopped=False,
          )

      # Listener shutdown is deliberately after Handler and release-thread
      # drain. Keep the store open if any listener/thread cleanup step fails.
      server = self._server
      if server is not None:
        try:
          server.shutdown()
          server.server_close()
          self._server = None
        except Exception as exc:
          return self._shutdown_status(
              started_at=started_at,
              stopped=False,
              error=f"HTTP listener shutdown failed: {exc}",
          )

      server_thread = self._server_thread
      if server_thread is threading.current_thread():
        return self._shutdown_status(
            started_at=started_at,
            stopped=False,
            error="cannot join the HTTP server thread from itself",
        )
      if server_thread is not None:
        remaining = (
            None if deadline is None
            else max(0.0, deadline - time.monotonic())
        )
        server_thread.join(timeout=remaining)
        if server_thread.is_alive():
          return self._shutdown_status(
              started_at=started_at,
              stopped=False,
              error="HTTP server thread did not stop",
          )
        self._server_thread = None

      if self._owns_security_store and self.security_store is not None:
        try:
          self.security_store.close()
        except Exception as exc:
          return self._shutdown_status(
              started_at=started_at,
              stopped=False,
              error=f"SecurityStore close failed: {exc}",
          )
        self.security_store = None

      return self._shutdown_status(
          started_at=started_at,
          stopped=True,
          error=None,
      )

  def stop(self, timeout: Optional[float] = None) -> None:
    """Compatibility wrapper: begin one-way shutdown and wait for a bounded drain."""
    self.begin_shutdown()
    effective_timeout = (
        self._shutdown_timeout_seconds if timeout is None else timeout
    )
    result = self.wait_for_shutdown(timeout=effective_timeout)
    if not result["stopped"]:
      raise RuntimeError(
          "AirBridge shutdown blocked: "
          + str(result.get("error") or "resources remain active")
      )
