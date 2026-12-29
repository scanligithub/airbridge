# -*- coding: utf-8 -*-
"""Host-A Provider using the credential-managed AirBridge MCP STDIO Gateway."""
from __future__ import annotations

import base64
import math
import os
import re
import uuid
from typing import Any, Mapping, Optional, Sequence

from .contract import (
    LEGACY_CONTRACT_VERSION,
    Capability,
    OperationResponse,
    ProviderClosedError,
    ProviderInfo,
    UnsupportedCapabilityError,
    normalize_request_id,
)
from .stdio_client import McpStdioClient, McpStdioError


AGENT_ID_ENV = "AIRBRIDGE_AGENT_ID"
EXE_PATH_ENV = "AIRBRIDGE_EXE_PATH"
WORKSPACE_CHUNK_LIMIT_BYTES = 40960
_AGENT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


class AirBridgeProviderError(RuntimeError):
    """AirBridge Provider configuration, authorization, or protocol error."""


def _child_environment(
    source: Mapping[str, str],
    agent_id: str,
) -> dict[str, str]:
    """Pass only OS runtime variables and non-secret AirBridge settings."""
    allowed_os = {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "LOCALAPPDATA",
        "APPDATA",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "PROGRAMDATA",
        "HOME",
        "TMPDIR",
    }
    result = {
        key: value
        for key, value in source.items()
        if key.upper() in allowed_os
    }
    for key in ("AIRBRIDGE_BASE_URL", "AIRBRIDGE_HTTP_TIMEOUT_SECONDS"):
        value = source.get(key)
        if value:
            result[key] = value
    # The STDIO executable itself sets the internal M2.5 policy marker.
    # No Agent Bearer token is read, copied, or passed to this child.
    result[AGENT_ID_ENV] = agent_id
    return result


class AirBridgeProvider:
    """Map the generic Transport Contract to the public AirBridge MCP STDIO tools.

    The Provider starts its own short-lived MCP client process. The executable
    loads the Agent credential internally from Windows Credential Manager;
    this Python process never receives the credential.
    """

    def __init__(
        self,
        executable_path: Optional[str] = None,
        agent_id: Optional[str] = None,
        timeout_seconds: float = 75.0,
        command: Optional[Sequence[str]] = None,
        environ: Optional[Mapping[str, str]] = None,
        popen_factory=None,
    ) -> None:
        source = os.environ if environ is None else environ
        selected_agent = str(agent_id if agent_id is not None else source.get(AGENT_ID_ENV, "")).strip().lower()
        if not _AGENT_ID_PATTERN.fullmatch(selected_agent):
            raise AirBridgeProviderError("A valid AIRBRIDGE_AGENT_ID is required")
        try:
            self.timeout_seconds = float(timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise AirBridgeProviderError("timeout_seconds must be positive") from exc
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise AirBridgeProviderError("timeout_seconds must be positive")

        if command is None:
            selected_exe = str(
                executable_path
                if executable_path is not None
                else source.get(EXE_PATH_ENV, "")
            ).strip()
            if not selected_exe:
                raise AirBridgeProviderError(
                    "AIRBRIDGE_EXE_PATH or executable_path is required"
                )
            child_command = [selected_exe, "mcp", "stdio"]
        else:
            child_command = list(command)
            if not child_command:
                raise AirBridgeProviderError("MCP stdio command must not be empty")

        self.agent_id = selected_agent
        child_env = _child_environment(source, selected_agent)
        try:
            self._client = McpStdioClient(
                command=child_command,
                environ=child_env,
                timeout_seconds=self.timeout_seconds,
                popen_factory=popen_factory,
            )
        except McpStdioError as exc:
            raise AirBridgeProviderError(str(exc)) from exc
        self._closed = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise ProviderClosedError("Transport Provider is closed")

    def get_info(self) -> ProviderInfo:
        self._ensure_open()
        return ProviderInfo("airbridge", "0.2.0", LEGACY_CONTRACT_VERSION)

    def get_capabilities(self) -> list[Capability]:
        self._ensure_open()
        return [
            Capability("shell.execute", "airbridge_shell_execute" in self._client.tool_names),
            Capability("request.read", "airbridge_request_status" in self._client.tool_names),
            Capability("rfs.roots", "airbridge_rfs_roots" in self._client.tool_names),
            *[Capability("workspace." + operation, "airbridge_workspace_" + operation in self._client.tool_names) for operation in ("open", "close", "stat", "list", "read", "write", "mkdir", "move", "delete")],
        ]

    @staticmethod
    def _error_text(value: Any, fallback: str) -> str:
        if isinstance(value, Mapping):
            code = value.get("code")
            message = value.get("message")
            if code and message:
                return "{}: {}".format(code, message)
            if message:
                return str(message)
            if code:
                return str(code)
            return fallback
        return str(value) if value else fallback

    @staticmethod
    def _convert(payload: Mapping[str, Any], request_id: str) -> OperationResponse:
        request_id = normalize_request_id(request_id)
        response_id = payload.get("request_id")
        if response_id is not None and normalize_request_id(str(response_id)) != request_id:
            raise AirBridgeProviderError("AirBridge response request_id did not match")
        state = str(payload.get("state") or "").lower()
        if state in ("pending", "accepted"):
            return OperationResponse.accepted(request_id, contract_version=LEGACY_CONTRACT_VERSION)
        if state in ("unknown", "not_found", "unavailable", "unconfirmed"):
            raw_unknown_err = payload.get("error")
            unknown_detail = (
                dict(raw_unknown_err) if isinstance(raw_unknown_err, Mapping) else None
            )
            return OperationResponse.unknown(
                request_id,
                AirBridgeProvider._error_text(
                    raw_unknown_err, "AirBridge outcome is unknown"
                ),
                error_detail=unknown_detail,
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        if state not in ("completed", "failed"):
            detail = AirBridgeProvider._error_text(
                payload.get("error"), "AirBridge rejected the operation"
            )
            raise AirBridgeProviderError(
                "AirBridge operation was not submitted or was denied: {}".format(detail)
            )
        result = payload.get("result")
        result = result if isinstance(result, dict) else {}
        exit_code = result.get("exit_code")
        success = (
            False
            if state == "failed"
            else (
                exit_code == 0 and not result.get("killed", False)
                if exit_code is not None
                else bool(result.get("success", True))
            )
        )
        raw_err = result.get("error") if isinstance(result.get("error"), Mapping) else payload.get("error")
        error_detail = dict(raw_err) if isinstance(raw_err, Mapping) else None
        error = None if success else AirBridgeProvider._error_text(
            result.get("stderr") or result.get("error") or payload.get("error"),
            "remote Shell command failed",
        )
        return OperationResponse.completed(
            request_id, success, result, error,
            error_detail=error_detail if not success else None,
            contract_version=LEGACY_CONTRACT_VERSION,
        )

    def shell_execute(
        self, command: str, options: Optional[Mapping[str, Any]], request_id: str
    ) -> OperationResponse:
        self._ensure_open()
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        request_id = normalize_request_id(request_id)
        if options is not None and not isinstance(options, Mapping):
            raise TypeError("options must be a mapping or None")
        opts = dict(options or {})
        unknown = set(opts) - {
            "shell", "cwd", "timeout", "http_timeout_seconds", "wait_timeout_ms"
        }
        if unknown:
            raise ValueError("unsupported Shell option: {}".format(sorted(unknown)[0]))
        shell = opts.get("shell", "powershell")
        task_timeout = opts.get("timeout", 60)
        if shell not in ("powershell", "cmd"):
            raise ValueError("shell must be 'powershell' or 'cmd'")
        if (
            isinstance(task_timeout, bool)
            or not isinstance(task_timeout, int)
            or not 1 <= task_timeout <= 300
        ):
            raise ValueError("timeout must be an integer between 1 and 300")
        cwd = opts.get("cwd", "")
        if not isinstance(cwd, str):
            raise TypeError("cwd must be a string")
        wait_timeout_ms = opts.get("wait_timeout_ms", 0)
        if (
            isinstance(wait_timeout_ms, bool)
            or not isinstance(wait_timeout_ms, int)
            or not 0 <= wait_timeout_ms <= 300_000
        ):
            raise ValueError("wait_timeout_ms must be an integer between 0 and 300000")
        call_timeout = opts.get("http_timeout_seconds", self.timeout_seconds)
        try:
            call_timeout = float(call_timeout)
        except (TypeError, ValueError) as exc:
            raise ValueError("http_timeout_seconds must be positive") from exc
        if not math.isfinite(call_timeout) or call_timeout <= 0:
            raise ValueError("http_timeout_seconds must be positive")

        arguments = {
            "request_id": request_id,
            "command": command,
            "shell": shell,
            "cwd": cwd,
            "timeout": task_timeout,
            "wait_timeout_ms": wait_timeout_ms,
        }
        try:
            payload = self._client.call_tool(
                "airbridge_shell_execute",
                arguments,
                timeout_seconds=call_timeout,
            )
        except McpStdioError:
            return OperationResponse.unknown(
                request_id,
                "AirBridge MCP STDIO response was not confirmed; query the same request_id",
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        return self._convert(payload, request_id)

    def get_operation(self, request_id: str) -> OperationResponse:
        """Read the original request record; this method never resubmits work."""
        self._ensure_open()
        request_id = normalize_request_id(request_id)
        try:
            payload = self._client.call_tool(
                "airbridge_request_status",
                {"request_id": request_id},
                timeout_seconds=self.timeout_seconds,
            )
        except McpStdioError:
            return OperationResponse.unknown(
                request_id,
                "AirBridge MCP status response was not confirmed",
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        return self._convert(payload, request_id)

    def workspace_call(
        self,
        operation: str,
        arguments: Optional[Mapping[str, Any]] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """Call one generic Agent-owned Workspace tool without exposing Host-A identity fields.

        An omitted request_id is generated here. If the result is UNKNOWN, callers
        must replay the same operation and arguments with the returned request_id.
        """
        self._ensure_open()
        tool_name = {
            "open": "airbridge_workspace_open",
            "close": "airbridge_workspace_close",
            "stat": "airbridge_workspace_stat",
            "list": "airbridge_workspace_list",
            "read": "airbridge_workspace_read",
            "write": "airbridge_workspace_write",
            "mkdir": "airbridge_workspace_mkdir",
            "move": "airbridge_workspace_move",
            "delete": "airbridge_workspace_delete",
        }.get(operation)
        if tool_name is None:
            raise ValueError("unsupported Workspace operation")
        if arguments is not None and not isinstance(arguments, Mapping):
            raise TypeError("arguments must be a mapping or None")
        payload = dict(arguments or {})
        forbidden = {"owner_agent_id", "allowed_ops", "request_id"} & set(payload)
        if forbidden:
            raise ValueError("Workspace identity and request_id are controlled by the Provider")
        canonical_id = normalize_request_id(request_id or str(uuid.uuid4()))
        payload["request_id"] = canonical_id
        try:
            result = self._client.call_tool(
                tool_name, payload, timeout_seconds=self.timeout_seconds
            )
        except McpStdioError as exc:
            return {
                "success": False, "state": "unknown", "request_state": "unknown",
                "request_id": canonical_id,
                "error": {
                    "code": "MCP_RESPONSE_UNCONFIRMED", "message": str(exc),
                    "next_step": "Retry the same Workspace operation with this request_id and identical arguments; do not generate a new UUID.",
                },
            }
        response_id = result.get("request_id")
        if response_id is not None and normalize_request_id(str(response_id)) != canonical_id:
            raise AirBridgeProviderError("Workspace response request_id did not match")
        result.setdefault("request_id", canonical_id)
        if result.get("request_state", result.get("state")) == "unknown":
            error = result.get("error")
            if not isinstance(error, dict):
                error = {}
                result["error"] = error
            error.setdefault("next_step", "Retry the same Workspace operation with this request_id and identical arguments; do not generate a new UUID.")
        return result

    @staticmethod
    def _workspace_to_operation_response(
        payload: Mapping[str, Any], request_id: str
    ) -> OperationResponse:
        """Convert a Workspace/RFS MCP tool dict into OperationResponse."""
        canonical_id = normalize_request_id(request_id)
        response_id = payload.get("request_id")
        if response_id is not None and normalize_request_id(str(response_id)) != canonical_id:
            raise AirBridgeProviderError("Workspace response request_id did not match")
        state = str(payload.get("request_state") or payload.get("state") or "").lower()
        raw_error = payload.get("error")
        error_detail = dict(raw_error) if isinstance(raw_error, Mapping) else None
        if state in ("pending", "accepted"):
            return OperationResponse.accepted(
                canonical_id, contract_version=LEGACY_CONTRACT_VERSION
            )
        if state in ("unknown", "not_found", "unavailable", "unconfirmed"):
            return OperationResponse.unknown(
                canonical_id,
                AirBridgeProvider._error_text(raw_error, "AirBridge outcome is unknown"),
                error_detail=error_detail,
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        result = payload.get("result")
        result_map = dict(result) if isinstance(result, Mapping) else {}
        if state in ("completed", "failed"):
            success = False if state == "failed" else bool(payload.get("success", True))
            error_text = None if success else AirBridgeProvider._error_text(
                raw_error or result_map.get("error"),
                "remote Workspace operation failed",
            )
            return OperationResponse.completed(
                canonical_id,
                success,
                result_map,
                error_text,
                error_detail=error_detail if not success else None,
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        # Fail-closed denials such as not_submitted / forbidden / unauthorized.
        return OperationResponse.completed(
            canonical_id,
            False,
            result_map,
            AirBridgeProvider._error_text(raw_error, "AirBridge rejected the operation"),
            error_detail=error_detail,
            contract_version=LEGACY_CONTRACT_VERSION,
        )

    def open_workspace(
        self,
        path: str,
        request_id: str,
        mode: Optional[str] = None,
    ) -> OperationResponse:
        """Open a Host-B directory as an Agent-owned Workspace."""
        if not isinstance(path, str) or not path.strip():
            raise ValueError("path must be a non-empty string")
        args: dict[str, Any] = {"path": path}
        if mode is not None:
            if mode not in ("ro", "rw"):
                raise ValueError("mode must be 'ro', 'rw', or None")
            args["mode"] = mode
        canonical_id = normalize_request_id(request_id)
        return self._workspace_to_operation_response(
            self.workspace_call("open", args, request_id=canonical_id),
            canonical_id,
        )

    def close_workspace(self, workspace_id: str, request_id: str) -> OperationResponse:
        """Close an Agent-owned Workspace handle."""
        canonical_ws = normalize_request_id(workspace_id)
        canonical_id = normalize_request_id(request_id)
        return self._workspace_to_operation_response(
            self.workspace_call(
                "close", {"workspace_id": canonical_ws}, request_id=canonical_id
            ),
            canonical_id,
        )

    def roots_list(self, request_id: str) -> OperationResponse:
        """List administrator-configured read-only Host-B RFS roots."""
        self._ensure_open()
        canonical_id = normalize_request_id(request_id)
        if "airbridge_rfs_roots" not in self._client.tool_names:
            raise UnsupportedCapabilityError("airbridge_rfs_roots is not exposed by Gateway")
        try:
            payload = self._client.call_tool(
                "airbridge_rfs_roots",
                {"request_id": canonical_id},
                timeout_seconds=self.timeout_seconds,
            )
        except McpStdioError as exc:
            return OperationResponse.unknown(
                canonical_id,
                str(exc),
                error_detail={"code": "MCP_RESPONSE_UNCONFIRMED", "message": str(exc)},
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        return self._workspace_to_operation_response(payload, canonical_id)

    def stat(
        self, root_id: str, relative_path: str, request_id: str
    ) -> OperationResponse:
        """Inspect metadata for a Workspace-relative path (root_id is workspace_id)."""
        canonical_ws = normalize_request_id(root_id)
        canonical_id = normalize_request_id(request_id)
        return self._workspace_to_operation_response(
            self.workspace_call(
                "stat",
                {"workspace_id": canonical_ws, "relative_path": str(relative_path)},
                request_id=canonical_id,
            ),
            canonical_id,
        )

    def list(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> OperationResponse:
        """List one bounded page inside a Workspace directory."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be an integer between 1 and 1000")
        canonical_ws = normalize_request_id(root_id)
        canonical_id = normalize_request_id(request_id)
        args: dict[str, Any] = {
            "workspace_id": canonical_ws,
            "relative_path": str(relative_path),
            "limit": limit,
        }
        if cursor is not None:
            args["cursor"] = str(cursor)
        return self._workspace_to_operation_response(
            self.workspace_call("list", args, request_id=canonical_id),
            canonical_id,
        )

    def read(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        offset: int = 0,
        length: Optional[int] = None,
    ) -> OperationResponse:
        """Read at most 40 KiB from a Workspace file."""
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        read_length = WORKSPACE_CHUNK_LIMIT_BYTES if length is None else length
        if (
            isinstance(read_length, bool)
            or not isinstance(read_length, int)
            or not 0 <= read_length <= WORKSPACE_CHUNK_LIMIT_BYTES
        ):
            raise ValueError(
                f"length must be an integer between 0 and {WORKSPACE_CHUNK_LIMIT_BYTES}"
            )
        canonical_ws = normalize_request_id(root_id)
        canonical_id = normalize_request_id(request_id)
        return self._workspace_to_operation_response(
            self.workspace_call(
                "read",
                {
                    "workspace_id": canonical_ws,
                    "relative_path": str(relative_path),
                    "offset": offset,
                    "length": read_length,
                },
                request_id=canonical_id,
            ),
            canonical_id,
        )

    def write(
        self,
        root_id: str,
        relative_path: str,
        content: bytes | str,
        request_id: str,
        mode: str = "create",
        expected_version: Optional[str] = None,
    ) -> OperationResponse:
        """Write at most 40 KiB to a Workspace file with optional SHA-256 CAS guard."""
        if mode not in ("create", "overwrite", "append"):
            raise ValueError("mode must be 'create', 'overwrite', or 'append'")
        if isinstance(content, bytes):
            raw = content
        elif isinstance(content, str):
            raw = content.encode("utf-8")
        else:
            raise TypeError("content must be bytes or str")
        if len(raw) > WORKSPACE_CHUNK_LIMIT_BYTES:
            raise ValueError(
                f"content exceeds {WORKSPACE_CHUNK_LIMIT_BYTES} bytes Workspace chunk limit"
            )
        canonical_ws = normalize_request_id(root_id)
        canonical_id = normalize_request_id(request_id)
        args: dict[str, Any] = {
            "workspace_id": canonical_ws,
            "relative_path": str(relative_path),
            "content_base64": base64.b64encode(raw).decode("ascii"),
            "mode": mode,
        }
        if expected_version is not None:
            args["expected_version"] = str(expected_version)
        return self._workspace_to_operation_response(
            self.workspace_call("write", args, request_id=canonical_id),
            canonical_id,
        )

    def mkdir(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        parents: bool = False,
    ) -> OperationResponse:
        """Create a directory inside a Workspace."""
        canonical_ws = normalize_request_id(root_id)
        canonical_id = normalize_request_id(request_id)
        return self._workspace_to_operation_response(
            self.workspace_call(
                "mkdir",
                {
                    "workspace_id": canonical_ws,
                    "relative_path": str(relative_path),
                    "parents": bool(parents),
                },
                request_id=canonical_id,
            ),
            canonical_id,
        )

    def move(
        self,
        root_id: str,
        source_relative_path: str,
        destination_relative_path: str,
        request_id: str,
        expected_version: Optional[str] = None,
    ) -> OperationResponse:
        """Move a path inside a Workspace with optional SHA-256 CAS guard."""
        canonical_ws = normalize_request_id(root_id)
        canonical_id = normalize_request_id(request_id)
        args: dict[str, Any] = {
            "workspace_id": canonical_ws,
            "source_relative_path": str(source_relative_path),
            "destination_relative_path": str(destination_relative_path),
        }
        if expected_version is not None:
            args["expected_version"] = str(expected_version)
        return self._workspace_to_operation_response(
            self.workspace_call("move", args, request_id=canonical_id),
            canonical_id,
        )

    def delete(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        recursive: bool = False,
    ) -> OperationResponse:
        """Delete one non-recursive path inside a Workspace."""
        if recursive:
            raise ValueError("Workspace delete is strictly non-recursive")
        canonical_ws = normalize_request_id(root_id)
        canonical_id = normalize_request_id(request_id)
        return self._workspace_to_operation_response(
            self.workspace_call(
                "delete",
                {"workspace_id": canonical_ws, "relative_path": str(relative_path)},
                request_id=canonical_id,
            ),
            canonical_id,
        )

    def supports_artifact_download(self) -> bool:
        """Return True when the connected Gateway exposes airbridge_artifact_download."""
        self._ensure_open()
        return "airbridge_artifact_download" in self._client.tool_names

    def artifact_download_roots(self) -> OperationResponse:
        """List validated Host-A Artifact staging roots permitted for download."""
        self._ensure_open()
        if "airbridge_artifact_download_roots" not in self._client.tool_names:
            raise UnsupportedCapabilityError(
                "airbridge_artifact_download_roots is not exposed by Gateway"
            )
        request_id = str(uuid.uuid4())
        try:
            payload = self._client.call_tool(
                "airbridge_artifact_download_roots",
                {},
                timeout_seconds=self.timeout_seconds,
            )
        except McpStdioError as exc:
            return OperationResponse.unknown(
                request_id,
                str(exc),
                error_detail={"code": "MCP_RESPONSE_UNCONFIRMED", "message": str(exc)},
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        return self._workspace_to_operation_response(payload, request_id)

    def artifact_download(
        self,
        *,
        workspace_id: str,
        relative_path: str,
        local_root_id: str,
        local_relative_path: str,
        request_id: str,
        expected_sha256: str | None = None,
        overwrite: bool = False,
    ) -> OperationResponse:
        """Start an asynchronous binary Artifact download from a Host-B Workspace."""
        self._ensure_open()
        canonical_ws = normalize_request_id(workspace_id)
        canonical_id = normalize_request_id(request_id)
        if "airbridge_artifact_download" not in self._client.tool_names:
            raise UnsupportedCapabilityError(
                "airbridge_artifact_download is not exposed by Gateway"
            )
        arguments: dict[str, Any] = {
            "request_id": canonical_id,
            "workspace_id": canonical_ws,
            "relative_path": str(relative_path),
            "local_root_id": str(local_root_id),
            "local_relative_path": str(local_relative_path),
            "overwrite": bool(overwrite),
        }
        if expected_sha256 is not None:
            arguments["expected_sha256"] = str(expected_sha256)
        try:
            payload = self._client.call_tool(
                "airbridge_artifact_download",
                arguments,
                timeout_seconds=self.timeout_seconds,
            )
        except McpStdioError as exc:
            return OperationResponse.unknown(
                canonical_id,
                str(exc),
                error_detail={"code": "MCP_RESPONSE_UNCONFIRMED", "message": str(exc)},
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        return self._workspace_to_operation_response(payload, canonical_id)

    def supports_artifact_upload(self) -> bool:
        """Return True when the connected Gateway exposes airbridge_artifact_upload."""
        self._ensure_open()
        return "airbridge_artifact_upload" in self._client.tool_names

    def artifact_upload_roots(self) -> OperationResponse:
        """List validated Host-A Artifact staging roots permitted for upload."""
        self._ensure_open()
        if "airbridge_artifact_upload_roots" not in self._client.tool_names:
            raise UnsupportedCapabilityError(
                "airbridge_artifact_upload_roots is not exposed by Gateway"
            )
        request_id = str(uuid.uuid4())
        try:
            payload = self._client.call_tool(
                "airbridge_artifact_upload_roots",
                {},
                timeout_seconds=self.timeout_seconds,
            )
        except McpStdioError as exc:
            return OperationResponse.unknown(
                request_id,
                str(exc),
                error_detail={"code": "MCP_RESPONSE_UNCONFIRMED", "message": str(exc)},
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        return self._workspace_to_operation_response(payload, request_id)

    def artifact_upload(
        self,
        *,
        local_root_id: str,
        local_relative_path: str,
        workspace_id: str,
        relative_path: str,
        request_id: str,
        overwrite: bool = False,
        compression: str = "auto",
        chunk_size: int = 4096,
    ) -> OperationResponse:
        """Start an asynchronous binary Artifact upload into a Host-B Workspace."""
        self._ensure_open()
        canonical_ws = normalize_request_id(workspace_id)
        canonical_id = normalize_request_id(request_id)
        if "airbridge_artifact_upload" not in self._client.tool_names:
            raise UnsupportedCapabilityError(
                "airbridge_artifact_upload is not exposed by Gateway"
            )
        if compression not in ("auto", "zlib", "none"):
            raise ValueError("compression must be 'auto', 'zlib', or 'none'")
        if (
            isinstance(chunk_size, bool)
            or not isinstance(chunk_size, int)
            or not 1024 <= chunk_size <= 16384
        ):
            raise ValueError("chunk_size must be an integer between 1024 and 16384")
        arguments: dict[str, Any] = {
            "request_id": canonical_id,
            "local_root_id": str(local_root_id),
            "local_relative_path": str(local_relative_path),
            "workspace_id": canonical_ws,
            "relative_path": str(relative_path),
            "overwrite": bool(overwrite),
            "compression": compression,
            "chunk_size": chunk_size,
        }
        try:
            payload = self._client.call_tool(
                "airbridge_artifact_upload",
                arguments,
                timeout_seconds=self.timeout_seconds,
            )
        except McpStdioError as exc:
            return OperationResponse.unknown(
                canonical_id,
                str(exc),
                error_detail={"code": "MCP_RESPONSE_UNCONFIRMED", "message": str(exc)},
                contract_version=LEGACY_CONTRACT_VERSION,
            )
        return self._workspace_to_operation_response(payload, canonical_id)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._client.close()
