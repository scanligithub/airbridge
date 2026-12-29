"""MCP-facing operations over AirBridge's existing HTTP API."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import uuid
from typing import Any

from .config import GatewayConfig
from .http_client import AirBridgeHttpClient, AirBridgeTransportError
from .gateway_policy import GatewayPolicyStore
from .gateway_policy_audit import GatewayPolicyAuditStore


logger = logging.getLogger(__name__)


class AirBridgeGateway:
    """Domain-neutral gateway; it does not interpret Tcl or EDA business semantics."""

    def __init__(
        self,
        config: GatewayConfig | None = None,
        client: AirBridgeHttpClient | None = None,
        policy_store: GatewayPolicyStore | None = None,
        audit_store: GatewayPolicyAuditStore | None = None,
    ):
        self.config = config or GatewayConfig.from_env()
        self.client = client or AirBridgeHttpClient(self.config)
        self.policy_store = policy_store
        if self.policy_store is None and self.config.enforce_gateway_policy:
            self.policy_store = GatewayPolicyStore.for_current_user()
        self.audit_store = audit_store
        if self.audit_store is None and self.policy_store is not None:
            self.audit_store = GatewayPolicyAuditStore.for_policy_store(self.policy_store)

    def _record_local_denial(self, tool_name: str, reason_code: str) -> None:
        if self.audit_store is None:
            return
        try:
            self.audit_store.record_denial(
                agent_id=self.config.agent_id,
                tool_name=tool_name,
                reason_code=reason_code,
            )
        except Exception:
            # Audit failure must never turn a policy denial into an allowed call.
            logger.warning(
                "Gateway local denial audit write failed; request remains denied "
                "(reason_code=%s)",
                reason_code,
            )

    def _policy_denial(self, tool_name: str) -> dict[str, Any] | None:
        if self.policy_store is None:
            return None
        decision = self.policy_store.check(self.config.agent_id)
        if decision.allowed:
            return None
        self._record_local_denial(tool_name, decision.code)
        return decision.as_tool_result()

    def get_capabilities(self) -> dict[str, Any]:
        denied = self._policy_denial("airbridge_get_capabilities")
        if denied is not None:
            return denied
        try:
            return self.client.get_capabilities()
        except AirBridgeTransportError as exc:
            return self._unavailable(exc)

    def get_eda_versions(self) -> dict[str, Any]:
        denied = self._policy_denial("airbridge_get_eda_versions")
        if denied is not None:
            return denied
        try:
            return self.client.get_eda_versions()
        except AirBridgeTransportError as exc:
            return self._unavailable(exc)

    def execute_eda(
        self,
        script: str,
        hint: str = "agent_request.tcl",
        version: str = "auto",
        target_file: str = "",
        timeout: int = 60,
        keep_open: bool = True,
        wait_timeout_ms: int = 60_000,
    ) -> dict[str, Any]:
        """Submit opaque script text; this layer never parses or rewrites it."""
        denied = self._policy_denial("airbridge_eda_execute")
        if denied is not None:
            return denied
        if not self.config.enable_eda_execute:
            self._record_local_denial("airbridge_eda_execute", "EDA_EXECUTION_DISABLED")
            return {
                "success": False,
                "state": "disabled",
                "error": {
                    "code": "EDA_EXECUTION_DISABLED",
                    "message": (
                        "EDA execution is disabled. Set AIRBRIDGE_ENABLE_EDA_EXECUTE=1 "
                        "only for a trusted local MCP client."
                    ),
                },
            }
        validation = self._validate_eda_arguments(
            script, hint, version, target_file, timeout, keep_open, wait_timeout_ms
        )
        if validation is not None:
            return validation

        request_id = str(uuid.uuid4())
        payload: dict[str, Any] = {
            "request_id": request_id,
            "script": script,
            "hint": hint,
            "version": version,
            "target_file": target_file,
            "timeout": timeout,
            "keep_open": keep_open,
            "wait_timeout_ms": wait_timeout_ms,
        }
        encoded_size = len(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
        )
        if encoded_size > self.config.max_request_body_bytes:
            return {
                "success": False,
                "state": "not_submitted",
                "error": {
                    "code": "REQUEST_TOO_LARGE",
                    "message": (
                        f"Serialized HTTP request is {encoded_size} bytes; gateway limit is "
                        f"{self.config.max_request_body_bytes}. Use the existing artifact/RFS "
                        "path for larger payloads; this gateway does not upload artifacts."
                    ),
                },
            }

        http_timeout = max(
            self.config.http_timeout_seconds,
            wait_timeout_ms / 1000.0 + 15.0,
        )
        try:
            result = self.client.execute_eda(
                payload,
                http_timeout_seconds=http_timeout,
            )
            if result.get("state") not in {
                "disabled",
                "not_submitted",
                "rate_limited",
                "forbidden",
                "unauthorized",
                "unavailable",
                "not_found",
            }:
                result.setdefault("request_id", request_id)
            return result
        except AirBridgeTransportError as exc:
            return {
                "success": False,
                "state": "unconfirmed",
                "request_id": request_id,
                "error": {
                    "code": "AIRBRIDGE_RESPONSE_UNCONFIRMED",
                    "message": str(exc),
                    "next_step": "Call airbridge_request_status with this request_id; do not resubmit.",
                },
            }

    def execute_shell(
        self,
        request_id: str,
        command: str,
        shell: str = "powershell",
        cwd: str = "",
        timeout: int = 60,
        wait_timeout_ms: int = 0,
    ) -> dict[str, Any]:
        """Submit one generic Shell operation using the caller's original UUID."""
        denied = self._policy_denial("airbridge_shell_execute")
        if denied is not None:
            return denied
        validation = self._validate_shell_arguments(
            request_id, command, shell, cwd, timeout, wait_timeout_ms
        )
        if validation is not None:
            return validation
        canonical_id = str(uuid.UUID(request_id))
        payload: dict[str, Any] = {
            "request_id": canonical_id,
            "command": command,
            "shell": shell,
            "cwd": cwd,
            "timeout": timeout,
            "async": False,
            "wait_timeout_ms": wait_timeout_ms,
        }
        encoded_size = len(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        if encoded_size > self.config.max_request_body_bytes:
            return {
                "success": False,
                "state": "not_submitted",
                "error": {
                    "code": "REQUEST_TOO_LARGE",
                    "message": (
                        f"Serialized HTTP request is {encoded_size} bytes; gateway limit is "
                        f"{self.config.max_request_body_bytes}."
                    ),
                },
            }
        http_timeout = max(
            self.config.http_timeout_seconds,
            wait_timeout_ms / 1000.0 + 15.0,
        )
        try:
            result = self.client.execute_shell(
                payload,
                http_timeout_seconds=http_timeout,
            )
            if result.get("state") not in {
                "not_submitted",
                "rate_limited",
                "forbidden",
                "unauthorized",
                "unavailable",
                "not_found",
                "already_registered",
            }:
                result.setdefault("request_id", canonical_id)
            return result
        except AirBridgeTransportError as exc:
            return {
                "success": False,
                "state": "unknown",
                "request_id": canonical_id,
                "error": {
                    "code": "AIRBRIDGE_RESPONSE_UNCONFIRMED",
                    "message": str(exc),
                    "next_step": (
                        "Call airbridge_request_status with this request_id; do not resubmit."
                    ),
                },
            }

    @staticmethod
    def _validate_shell_arguments(
        request_id: str,
        command: str,
        shell: str,
        cwd: str,
        timeout: int,
        wait_timeout_ms: int,
    ) -> dict[str, Any] | None:
        try:
            uuid.UUID(request_id)
        except (AttributeError, TypeError, ValueError):
            return AirBridgeGateway._invalid("request_id must be a UUID")
        if not isinstance(command, str) or not command.strip():
            return AirBridgeGateway._invalid("command must be a non-empty string")
        if shell not in ("powershell", "cmd"):
            return AirBridgeGateway._invalid("shell must be powershell or cmd")
        if not isinstance(cwd, str):
            return AirBridgeGateway._invalid("cwd must be a string")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 300:
            return AirBridgeGateway._invalid("timeout must be an integer in 1..300 seconds")
        if (
            isinstance(wait_timeout_ms, bool)
            or not isinstance(wait_timeout_ms, int)
            or not 0 <= wait_timeout_ms <= 300_000
        ):
            return AirBridgeGateway._invalid(
                "wait_timeout_ms must be an integer in 0..300000"
            )
        return None

    def _send_rfs(
        self,
        tool_name: str,
        method_name: str,
        request_id: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        denied = self._policy_denial(tool_name)
        if denied is not None:
            return denied
        try:
            canonical_id = str(uuid.UUID(request_id))
        except (AttributeError, TypeError, ValueError):
            return self._invalid("request_id must be a UUID")
        normalized = dict(payload)
        normalized["request_id"] = canonical_id
        try:
            method = getattr(self.client, method_name)
            result = method(normalized)
            result.setdefault("request_id", canonical_id)
            return result
        except AirBridgeTransportError as exc:
            # A control request may have reached Host A before the HTTP
            # response was lost. Keep the caller's UUID and report UNKNOWN.
            return {
                "success": False,
                "request_id": canonical_id,
                "request_state": "unknown",
                "state": "unknown",
                "error": {
                    "code": "AIRBRIDGE_UNAVAILABLE",
                    "message": (
                        "RFS outcome could not be confirmed; retry only with "
                        "the same request_id and identical operation payload"
                    ),
                },
            }

    def rfs_roots(self, request_id: str) -> dict[str, Any]:
        return self._send_rfs(
            "airbridge_rfs_roots",
            "rfs_roots",
            request_id,
            {},
        )

    def rfs_stat(
        self, request_id: str, root_id: str, relative_path: str = ""
    ) -> dict[str, Any]:
        invalid = self._validate_rfs_path_arguments(root_id, relative_path)
        if invalid is not None:
            return invalid
        return self._send_rfs(
            "airbridge_rfs_stat",
            "rfs_stat",
            request_id,
            {"root_id": root_id, "relative_path": relative_path},
        )

    def rfs_list(
        self,
        request_id: str,
        root_id: str,
        relative_path: str = "",
        cursor: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        invalid = self._validate_rfs_path_arguments(root_id, relative_path)
        if invalid is not None:
            return invalid
        if cursor is not None and (
            not isinstance(cursor, str) or len(cursor) > 4096
        ):
            return self._invalid("cursor must be a string of at most 4096 characters")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            return self._invalid("limit must be an integer in 1..1000")
        return self._send_rfs(
            "airbridge_rfs_list",
            "rfs_list",
            request_id,
            {
                "root_id": root_id,
                "relative_path": relative_path,
                "cursor": cursor,
                "limit": limit,
            },
        )

    def rfs_read(
        self,
        request_id: str,
        root_id: str,
        relative_path: str,
        offset: int = 0,
        length: int | None = None,
    ) -> dict[str, Any]:
        invalid = self._validate_rfs_path_arguments(
            root_id, relative_path, allow_empty=False
        )
        if invalid is not None:
            return invalid
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= (2**63 - 1):
            return self._invalid("offset must be a non-negative 64-bit integer")
        if length is not None and (
            isinstance(length, bool) or not isinstance(length, int) or length < 0
        ):
            return self._invalid("length must be a non-negative integer or null")
        return self._send_rfs(
            "airbridge_rfs_read",
            "rfs_read",
            request_id,
            {
                "root_id": root_id,
                "relative_path": relative_path,
                "offset": offset,
                "length": length,
            },
        )

    @staticmethod
    def _workspace_request_id(request_id: str | None) -> str | dict[str, Any]:
        if request_id is None:
            return str(uuid.uuid4())
        try:
            return str(uuid.UUID(request_id))
        except (AttributeError, TypeError, ValueError):
            return AirBridgeGateway._invalid("request_id must be a UUID")

    @staticmethod
    def _workspace_id(workspace_id: str) -> str | dict[str, Any]:
        try:
            return str(uuid.UUID(workspace_id))
        except (AttributeError, TypeError, ValueError):
            return AirBridgeGateway._invalid("workspace_id must be a UUID returned by workspace_open")

    @staticmethod
    def _workspace_path(value: str, *, allow_empty: bool = True) -> dict[str, Any] | None:
        if not isinstance(value, str) or len(value) > 2048 or (not allow_empty and not value):
            return AirBridgeGateway._invalid("relative_path must be a bounded root-relative string")
        return None

    @staticmethod
    def _workspace_version(value: str | None) -> dict[str, Any] | None:
        if value is not None and (not isinstance(value, str) or len(value) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in value)):
            return AirBridgeGateway._invalid("expected_version must be a SHA-256 hex string or null")
        return None

    def _send_workspace(self, tool_name: str, method_name: str, request_id: str | None, arguments: dict[str, Any]) -> dict[str, Any]:
        denied = self._policy_denial(tool_name)
        if denied is not None:
            return denied
        canonical_id = self._workspace_request_id(request_id)
        if isinstance(canonical_id, dict):
            return canonical_id
        payload = {"request_id": canonical_id, **arguments}
        encoded_size = len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if encoded_size > self.config.max_request_body_bytes:
            return {"success": False, "state": "not_submitted", "request_state": "not_submitted",
                    "error": {"code": "REQUEST_TOO_LARGE", "message": "Serialized Workspace request exceeds the configured HTTP body limit"}}
        try:
            result = getattr(self.client, method_name)(payload)
            if not isinstance(result, dict):
                raise AirBridgeTransportError("Workspace endpoint returned a non-object response")
            result.setdefault("request_id", canonical_id)
            if result.get("request_state", result.get("state")) == "unknown":
                result.setdefault("state", "unknown")
                error = result.get("error")
                if not isinstance(error, dict):
                    error = {}
                    result["error"] = error
                error.setdefault("next_step", "Retry this exact tool call with the same request_id and identical arguments; do not generate a new UUID.")
            return result
        except AirBridgeTransportError as exc:
            return {"success": False, "state": "unknown", "request_state": "unknown", "request_id": canonical_id,
                    "error": {"code": "AIRBRIDGE_RESPONSE_UNCONFIRMED", "message": str(exc),
                              "next_step": "Retry this exact tool call with the same request_id and identical arguments; do not generate a new UUID."}}

    def workspace_open(self, path: str, mode: str | None = None, request_id: str | None = None) -> dict[str, Any]:
        if not isinstance(path, str) or not path or len(path) > 32767:
            return self._invalid("path must be a non-empty Host-B path of at most 32767 characters")
        if mode is not None and mode not in ("ro", "rw"):
            return self._invalid("mode must be ro, rw, or omitted for scope-derived access")
        args: dict[str, Any] = {"path": path}
        if mode is not None:
            args["mode"] = mode
        return self._send_workspace("airbridge_workspace_open", "workspace_open", request_id, args)

    def workspace_close(self, workspace_id: str, request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        return self._send_workspace("airbridge_workspace_close", "workspace_close", request_id, {"workspace_id": wid})

    def workspace_list_open(self, request_id: str | None = None) -> dict[str, Any]:
        return self._send_workspace("airbridge_workspace_list_open", "workspace_list_open", request_id, {})

    def workspace_release(
        self,
        workspace_id: str | None = None,
        idle_only: bool = True,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(idle_only, bool):
            return self._invalid("idle_only must be a boolean")
        args: dict[str, Any] = {"idle_only": idle_only}
        if workspace_id is not None:
            wid = self._workspace_id(workspace_id)
            if isinstance(wid, dict):
                return wid
            args["workspace_id"] = wid
        return self._send_workspace("airbridge_workspace_release", "workspace_release", request_id, args)

    def workspace_stat(self, workspace_id: str, relative_path: str = "", request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path)
        if invalid is not None:
            return invalid
        return self._send_workspace("airbridge_workspace_stat", "workspace_stat", request_id, {"workspace_id": wid, "relative_path": relative_path})

    def workspace_list(self, workspace_id: str, relative_path: str = "", cursor: str | None = None, limit: int = 100, request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path)
        if invalid is not None:
            return invalid
        if cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096):
            return self._invalid("cursor must be a string of at most 4096 characters or null")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            return self._invalid("limit must be an integer in 1..1000")
        return self._send_workspace("airbridge_workspace_list", "workspace_list", request_id, {"workspace_id": wid, "relative_path": relative_path, "cursor": cursor, "limit": limit})

    def workspace_read(self, workspace_id: str, relative_path: str, offset: int = 0, length: int = 40960, request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path, allow_empty=False)
        if invalid is not None:
            return invalid
        if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 2**63 - 1:
            return self._invalid("offset must be a non-negative 64-bit integer")
        if isinstance(length, bool) or not isinstance(length, int) or not 0 <= length <= 40960:
            return self._invalid("length must be an integer in 0..40960 bytes")
        return self._send_workspace("airbridge_workspace_read", "workspace_read", request_id, {"workspace_id": wid, "relative_path": relative_path, "offset": offset, "length": length})

    def workspace_write(self, workspace_id: str, relative_path: str, content_base64: str, mode: str = "create", expected_version: str | None = None, request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path, allow_empty=False)
        if invalid is not None:
            return invalid
        if mode not in ("create", "overwrite", "append"):
            return self._invalid("mode must be create, overwrite, or append")
        invalid = self._workspace_version(expected_version)
        if invalid is not None:
            return invalid
        if not isinstance(content_base64, str):
            return self._invalid("content_base64 must be a base64 string")
        try:
            decoded = base64.b64decode(content_base64, validate=True)
        except (ValueError, binascii.Error):
            return self._invalid("content_base64 is invalid")
        if len(decoded) > 40960:
            return self._invalid("decoded content_base64 exceeds 40960 bytes")
        return self._send_workspace("airbridge_workspace_write", "workspace_write", request_id, {"workspace_id": wid, "relative_path": relative_path, "content_base64": content_base64, "mode": mode, "expected_version": expected_version})

    def workspace_mkdir(self, workspace_id: str, relative_path: str, parents: bool = False, request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path, allow_empty=False)
        if invalid is not None:
            return invalid
        if not isinstance(parents, bool):
            return self._invalid("parents must be a Boolean")
        return self._send_workspace("airbridge_workspace_mkdir", "workspace_mkdir", request_id, {"workspace_id": wid, "relative_path": relative_path, "parents": parents})

    def workspace_move(self, workspace_id: str, source_relative_path: str, destination_relative_path: str, expected_version: str | None = None, request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        for path in (source_relative_path, destination_relative_path):
            invalid = self._workspace_path(path, allow_empty=False)
            if invalid is not None:
                return invalid
        invalid = self._workspace_version(expected_version)
        if invalid is not None:
            return invalid
        return self._send_workspace("airbridge_workspace_move", "workspace_move", request_id, {"workspace_id": wid, "source_relative_path": source_relative_path, "destination_relative_path": destination_relative_path, "expected_version": expected_version})

    def workspace_delete(self, workspace_id: str, relative_path: str, request_id: str | None = None) -> dict[str, Any]:
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path, allow_empty=False)
        if invalid is not None:
            return invalid
        return self._send_workspace("airbridge_workspace_delete", "workspace_delete", request_id, {"workspace_id": wid, "relative_path": relative_path})

    def artifact_upload_roots(self) -> dict[str, Any]:
        denied = self._policy_denial("airbridge_artifact_upload_roots")
        if denied is not None:
            return denied
        try:
            return self.client.artifact_upload_roots()
        except AirBridgeTransportError as exc:
            return self._unavailable(exc)

    def artifact_download_roots(self) -> dict[str, Any]:
        denied = self._policy_denial("airbridge_artifact_download_roots")
        if denied is not None:
            return denied
        try:
            return self.client.artifact_download_roots()
        except AirBridgeTransportError as exc:
            return self._unavailable(exc)

    def artifact_download(
        self,
        *,
        workspace_id: str,
        relative_path: str,
        local_root_id: str,
        local_relative_path: str,
        expected_sha256: str | None = None,
        overwrite: bool = False,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        denied = self._policy_denial("airbridge_artifact_download")
        if denied is not None:
            return denied
        rid = self._workspace_request_id(request_id)
        if isinstance(rid, dict):
            return rid
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path, allow_empty=False)
        if invalid is not None:
            return invalid
        invalid_local = self._validate_rfs_path_arguments(
            local_root_id, local_relative_path, allow_empty=False
        )
        if invalid_local is not None:
            return invalid_local
        invalid_sha = self._workspace_version(expected_sha256)
        if invalid_sha is not None:
            return invalid_sha
        payload: dict[str, Any] = {
            "request_id": rid,
            "workspace_id": wid,
            "relative_path": relative_path,
            "local_root_id": local_root_id,
            "local_relative_path": local_relative_path,
            "overwrite": bool(overwrite),
        }
        if expected_sha256 is not None:
            payload["expected_sha256"] = expected_sha256
        try:
            return self.client.artifact_download(payload)
        except AirBridgeTransportError as exc:
            return self._unavailable(exc)

    def artifact_upload(
        self,
        local_root_id: str,
        local_relative_path: str,
        workspace_id: str,
        relative_path: str,
        overwrite: bool = False,
        compression: str = "auto",
        chunk_size: int = 4096,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        denied = self._policy_denial("airbridge_artifact_upload")
        if denied is not None:
            return denied
        rid = self._workspace_request_id(request_id)
        if isinstance(rid, dict):
            return rid
        wid = self._workspace_id(workspace_id)
        if isinstance(wid, dict):
            return wid
        invalid = self._workspace_path(relative_path, allow_empty=False)
        if invalid is not None:
            return invalid
        invalid_local = self._validate_rfs_path_arguments(
            local_root_id, local_relative_path, allow_empty=False
        )
        if invalid_local is not None:
            return invalid_local
        if compression not in ("auto", "zlib", "none"):
            return self._invalid("compression must be auto, zlib, or none")
        if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or not 1024 <= chunk_size <= 16384:
            return self._invalid("chunk_size must be an integer in 1024..16384")
        payload: dict[str, Any] = {
            "request_id": rid,
            "local_root_id": local_root_id,
            "local_relative_path": local_relative_path,
            "workspace_id": wid,
            "relative_path": relative_path,
            "overwrite": bool(overwrite),
            "compression": compression,
            "chunk_size": chunk_size,
        }
        try:
            return self.client.artifact_upload(payload)
        except AirBridgeTransportError as exc:
            return self._unavailable(exc)

    @staticmethod
    def _validate_rfs_path_arguments(
        root_id: str, relative_path: str, *, allow_empty: bool = True
    ) -> dict[str, Any] | None:
        if not isinstance(root_id, str) or not root_id.strip() or len(root_id) > 128:
            return AirBridgeGateway._invalid("root_id must be a non-empty string of at most 128 characters")
        if (
            not isinstance(relative_path, str)
            or len(relative_path) > 2048
            or (not allow_empty and not relative_path)
        ):
            return AirBridgeGateway._invalid("relative_path is invalid")
        return None

    def get_request_status(self, request_id: str) -> dict[str, Any]:
        denied = self._policy_denial("airbridge_request_status")
        if denied is not None:
            return denied
        try:
            parsed = uuid.UUID(request_id)
        except (AttributeError, TypeError, ValueError):
            return {
                "success": False,
                "state": "not_submitted",
                "error": {
                    "code": "INVALID_REQUEST_ID",
                    "message": "request_id must be a UUID returned by an AirBridge execution tool",
                },
            }
        canonical_id = str(parsed)
        try:
            result = self.client.get_request_status(canonical_id)
            result.setdefault("request_id", canonical_id)
            return result
        except AirBridgeTransportError as exc:
            return self._unavailable(exc, request_id=canonical_id)

    @staticmethod
    def _validate_eda_arguments(
        script: str,
        hint: str,
        version: str,
        target_file: str,
        timeout: int,
        keep_open: bool,
        wait_timeout_ms: int,
    ) -> dict[str, Any] | None:
        if not isinstance(script, str) or not script.strip():
            return AirBridgeGateway._invalid("script must be a non-empty string")
        if not isinstance(hint, str) or not hint.strip():
            return AirBridgeGateway._invalid("hint must be a non-empty string")
        if not isinstance(version, str) or not version.strip():
            return AirBridgeGateway._invalid("version must be a non-empty string")
        if not isinstance(target_file, str):
            return AirBridgeGateway._invalid("target_file must be a string")
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 300:
            return AirBridgeGateway._invalid("timeout must be an integer in 1..300 seconds")
        if not isinstance(keep_open, bool):
            return AirBridgeGateway._invalid("keep_open must be a boolean")
        if (
            isinstance(wait_timeout_ms, bool)
            or not isinstance(wait_timeout_ms, int)
            or not 0 <= wait_timeout_ms <= 300_000
        ):
            return AirBridgeGateway._invalid("wait_timeout_ms must be an integer in 0..300000")
        return None

    @staticmethod
    def _invalid(message: str) -> dict[str, Any]:
        return {
            "success": False,
            "state": "not_submitted",
            "error": {"code": "INVALID_ARGUMENT", "message": message},
        }

    @staticmethod
    def _unavailable(
        exc: AirBridgeTransportError, *, request_id: str | None = None
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "success": False,
            "state": "unavailable",
            "error": {"code": "AIRBRIDGE_UNAVAILABLE", "message": str(exc)},
        }
        if request_id is not None:
            result["request_id"] = request_id
        return result
