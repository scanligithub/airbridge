# -*- coding: utf-8 -*-
"""Deterministic in-memory Fake Provider for Transport Contract tests."""
from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional

from .contract import (
    CONTRACT_VERSION,
    Capability,
    OperationResponse,
    OperationStatus,
    ProviderClosedError,
    ProviderInfo,
    RequestIdConflictError,
    TaskState,
    TransportContractError,
    UnsupportedCapabilityError,
    normalize_request_id,
)


_KNOWN_CAPABILITIES = frozenset({
    "shell.execute",
    "request.read",
    "shell.cancel",
    "rfs.roots.read",
    "rfs.stat",
    "rfs.list",
    "rfs.read",
    "rfs.write",
    "rfs.mkdir",
    "rfs.move",
    "rfs.delete",
    "rfs.delete_recursive",
    "artifact.upload",
    "artifact.download",
    "artifact.status",
    "artifact.cancel",
    "artifact.resume",
})

_ROOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
})
_INVALID_PATH_CHARS = frozenset('<>:"\\|?*')


class FakeProviderError(RuntimeError):
    """A deterministic failure injected into the Fake Provider."""


class FakeProviderFault(FakeProviderError):
    """A failure injected at a named execution boundary."""


@dataclass
class _FakeRoot:
    directories: set[str] = field(default_factory=lambda: {""})
    files: dict[str, bytes] = field(default_factory=dict)


@dataclass
class _OperationRecord:
    fingerprint: str
    response: OperationResponse


class FakeProvider:
    """In-memory Provider with request de-duplication, RFS, and fault injection.

    This Provider never opens, reads, writes, or deletes host filesystem paths.
    Its VFS uses root IDs and normalized POSIX-style relative paths only.
    """

    _ALLOWED_FAULTS = {
        "operation.before_execute": {"raise"},
        "operation.after_commit": {"lose_response"},
        "operation.query": {"unavailable"},
    }

    _ALLOWED_TRANSITIONS = {
        TaskState.ACCEPTED: {
            TaskState.RUNNING,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCEL_REQUESTED,
        },
        TaskState.RUNNING: {
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCEL_REQUESTED,
        },
        TaskState.CANCEL_REQUESTED: {
            TaskState.CANCELLED,
            TaskState.SUCCEEDED,
            TaskState.FAILED,
        },
    }

    def __init__(
        self,
        responses: Optional[Mapping[str, OperationResponse]] = None,
        supported_capabilities: Optional[Iterable[str]] = None,
        *,
        roots: Optional[Iterable[str]] = None,
        initial_files: Optional[Mapping[str, Mapping[str, bytes | str]]] = None,
    ) -> None:
        self._responses = {
            normalize_request_id(key): value
            for key, value in (responses or {}).items()
        }
        default_capabilities = {
            "shell.execute",
            "request.read",
            "shell.cancel",
            "rfs.roots.read",
            "rfs.stat",
            "rfs.list",
            "rfs.read",
            "rfs.write",
            "rfs.mkdir",
            "rfs.move",
            "rfs.delete",
        }
        self._supported = frozenset(
            default_capabilities
            if supported_capabilities is None
            else supported_capabilities
        )
        self._closed = False
        self._operations: dict[str, _OperationRecord] = {}
        self._faults: dict[str, list[str]] = {}
        self.executed_commands: list[dict[str, Any]] = []
        self.audit_events: list[dict[str, Any]] = []

        selected_roots = tuple(roots) if roots is not None else ("workspace",)
        self._roots: dict[str, _FakeRoot] = {}
        for root_id in selected_roots:
            self._roots[self._validate_root_id(root_id)] = _FakeRoot()

        for root_id, files in (initial_files or {}).items():
            normalized_root = self._validate_root_id(root_id)
            if normalized_root not in self._roots:
                self._roots[normalized_root] = _FakeRoot()
            for relative_path, value in files.items():
                path = self._normalize_relative_path(relative_path, allow_root=False)
                data = value.encode("utf-8") if isinstance(value, str) else bytes(value)
                self._create_parent_directories(self._roots[normalized_root], path)
                self._roots[normalized_root].files[path] = data

    def _ensure_open(self) -> None:
        if self._closed:
            raise ProviderClosedError("Transport Provider is closed")

    @staticmethod
    def _validate_root_id(root_id: str) -> str:
        if not isinstance(root_id, str) or not _ROOT_ID_RE.fullmatch(root_id):
            raise TransportContractError("root_id must be a short stable identifier")
        return root_id

    @staticmethod
    def _normalize_relative_path(
        relative_path: str,
        *,
        allow_root: bool = True,
    ) -> str:
        if not isinstance(relative_path, str):
            raise TransportContractError("relative_path must be a string")
        if relative_path == "":
            if allow_root:
                return ""
            raise TransportContractError("relative_path must not be empty")
        if len(relative_path) > 1024:
            raise TransportContractError("relative_path exceeds the 1024 character limit")
        if (
            relative_path.startswith("/")
            or relative_path.startswith("\\")
            or "\\" in relative_path
            or ":" in relative_path
            or "\x00" in relative_path
        ):
            raise TransportContractError("relative_path must be a relative POSIX-style path")

        parts = relative_path.split("/")
        if len(parts) > 128 or any(part in ("", ".", "..") for part in parts):
            raise TransportContractError("relative_path contains an invalid path segment")

        for part in parts:
            if len(part) > 255:
                raise TransportContractError("path segment exceeds the 255 character limit")
            if part.endswith((" ", ".")):
                raise TransportContractError("path segments may not end in a dot or space")
            if any(ord(character) < 32 or character in _INVALID_PATH_CHARS for character in part):
                raise TransportContractError("relative_path contains an invalid character")
            device_stem = part.split(".", 1)[0].upper()
            if device_stem in _WINDOWS_RESERVED_NAMES:
                raise TransportContractError("relative_path contains a reserved device name")

        return "/".join(parts)

    @staticmethod
    def _parent_path(path: str) -> str:
        return path.rpartition("/")[0]

    @staticmethod
    def _path_exists(root: _FakeRoot, path: str) -> bool:
        return path == "" or path in root.directories or path in root.files

    @staticmethod
    def _create_parent_directories(root: _FakeRoot, path: str) -> None:
        parent = FakeProvider._parent_path(path)
        if not parent:
            return
        current = ""
        for part in parent.split("/"):
            current = f"{current}/{part}" if current else part
            root.directories.add(current)

    @staticmethod
    def _payload_value(value: Any) -> Any:
        if isinstance(value, bytes):
            return {
                "__type__": "bytes",
                "length": len(value),
                "sha256": hashlib.sha256(value).hexdigest(),
            }
        if isinstance(value, Mapping):
            return {
                str(key): FakeProvider._payload_value(item)
                for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
            }
        if isinstance(value, (list, tuple)):
            return [FakeProvider._payload_value(item) for item in value]
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        return repr(value)

    @classmethod
    def _fingerprint(cls, kind: str, payload: Mapping[str, Any]) -> str:
        canonical = json.dumps(
            {"kind": kind, "payload": cls._payload_value(payload)},
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def inject_fault(self, point: str, action: str, count: int = 1) -> None:
        """Queue a deterministic one-shot fault at a supported execution point."""
        self._ensure_open()
        allowed = self._ALLOWED_FAULTS.get(point)
        if allowed is None or action not in allowed:
            raise ValueError("unsupported Fake Provider fault point or action")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError("fault count must be a positive integer")
        self._faults.setdefault(point, []).extend([action] * count)

    def _consume_fault(self, point: str) -> Optional[str]:
        queued = self._faults.get(point)
        if not queued:
            return None
        action = queued.pop(0)
        if not queued:
            self._faults.pop(point, None)
        return action

    def _require_capability(self, name: str) -> None:
        if name not in self._supported:
            raise UnsupportedCapabilityError(
                f"Provider does not support {name}"
            )

    def _record_audit(
        self,
        event: str,
        operation: str,
        request_id: str,
        **details: Any,
    ) -> None:
        self.audit_events.append({
            "event": event,
            "operation": operation,
            "request_id": request_id,
            **details,
        })

    @staticmethod
    def _failure(
        request_id: str,
        code: str,
        message: str,
        *,
        result: Optional[Mapping[str, Any]] = None,
    ) -> OperationResponse:
        return OperationResponse.completed(
            request_id=request_id,
            success=False,
            result=result,
            error=message,
            error_detail={"code": code, "message": message},
        )

    @staticmethod
    def _success(
        request_id: str,
        result: Optional[Mapping[str, Any]] = None,
    ) -> OperationResponse:
        return OperationResponse.completed(
            request_id=request_id,
            success=True,
            result=result,
        )

    def _run_operation(
        self,
        request_id: str,
        kind: str,
        payload: Mapping[str, Any],
        execute: Callable[[], OperationResponse],
    ) -> OperationResponse:
        normalized_id = normalize_request_id(request_id)
        fingerprint = self._fingerprint(kind, payload)
        existing = self._operations.get(normalized_id)
        if existing is not None:
            if existing.fingerprint != fingerprint:
                self._record_audit(
                    "request_id_conflict",
                    kind,
                    normalized_id,
                    existing_fingerprint=existing.fingerprint,
                    attempted_fingerprint=fingerprint,
                )
                raise RequestIdConflictError(
                    "request_id is already bound to a different operation payload"
                )
            return existing.response

        if self._consume_fault("operation.before_execute") == "raise":
            self._record_audit("injected_failure_before_execute", kind, normalized_id)
            raise FakeProviderFault("injected failure before operation execution")

        configured = self._responses.get(normalized_id)
        if configured is not None:
            if configured.request_id != normalized_id:
                raise TransportContractError(
                    "configured response request_id does not match"
                )
            response = configured
        else:
            response = execute()

        if response.request_id != normalized_id:
            raise TransportContractError("operation response request_id does not match")

        self._operations[normalized_id] = _OperationRecord(
            fingerprint=fingerprint,
            response=response,
        )
        self._record_audit("operation_recorded", kind, normalized_id, state=response.status.value)

        if self._consume_fault("operation.after_commit") == "lose_response":
            self._record_audit("response_lost_after_commit", kind, normalized_id)
            return OperationResponse.unknown(
                normalized_id,
                "response was lost after the operation was committed; query this request_id",
            )
        return response

    def get_info(self) -> ProviderInfo:
        self._ensure_open()
        return ProviderInfo(
            provider_name="fake",
            provider_version="1.1.0",
            contract_version=CONTRACT_VERSION,
        )

    def get_capabilities(self) -> list[Capability]:
        self._ensure_open()
        names = sorted(_KNOWN_CAPABILITIES | set(self._supported))
        return [
            Capability(
                name=name,
                supported=name in self._supported,
                metadata=(
                    {"path_model": "root_id+relative_path", "storage": "memory"}
                    if name.startswith("rfs.")
                    else None
                ),
            )
            for name in names
        ]

    def shell_execute(
        self,
        command: str,
        options: Optional[Mapping[str, Any]],
        request_id: str,
    ) -> OperationResponse:
        self._ensure_open()
        if not isinstance(command, str) or not command.strip():
            raise ValueError("command must be a non-empty string")
        normalized_id = normalize_request_id(request_id)
        if options is not None and not isinstance(options, Mapping):
            raise TypeError("options must be a mapping or None")
        self._require_capability("shell.execute")
        normalized_options = dict(options or {})
        payload = {"command": command, "options": normalized_options}

        def execute() -> OperationResponse:
            self.executed_commands.append({
                "command": command,
                "options": normalized_options,
                "request_id": normalized_id,
            })
            if normalized_options.get("async") is True:
                return OperationResponse.accepted(normalized_id)
            return self._success(
                normalized_id,
                {
                    "exit_code": 0,
                    "stdout": "FAKE: " + command,
                    "stderr": "",
                },
            )

        return self._run_operation(normalized_id, "shell.execute", payload, execute)

    def get_operation(self, request_id: str) -> OperationResponse:
        self._ensure_open()
        normalized_id = normalize_request_id(request_id)
        self._require_capability("request.read")
        if self._consume_fault("operation.query") == "unavailable":
            self._record_audit("injected_query_unavailable", "operation.get", normalized_id)
            return OperationResponse.unknown(
                normalized_id,
                "operation status query is temporarily unavailable",
            )
        record = self._operations.get(normalized_id)
        if record is not None:
            return record.response
        return OperationResponse.unknown(
            normalized_id,
            "operation not found in Fake Provider",
        )

    def advance_operation(
        self,
        request_id: str,
        next_state: TaskState,
        *,
        result: Optional[Mapping[str, Any]] = None,
        error: Optional[str] = None,
    ) -> OperationResponse:
        """Advance a fake asynchronous task through one legal state transition."""
        self._ensure_open()
        normalized_id = normalize_request_id(request_id)
        if not isinstance(next_state, TaskState):
            try:
                next_state = TaskState(next_state)
            except (TypeError, ValueError) as exc:
                raise TransportContractError("next_state must be a valid TaskState") from exc
        record = self._operations.get(normalized_id)
        if record is None:
            raise KeyError("operation does not exist")
        current_state = record.response.task_state
        if current_state is None or next_state not in self._ALLOWED_TRANSITIONS.get(current_state, set()):
            raise TransportContractError(
                f"illegal task state transition: {current_state} -> {next_state}"
            )

        if next_state == TaskState.RUNNING:
            response = OperationResponse.running(
                normalized_id,
                provider_request_id=record.response.provider_request_id,
            )
        elif next_state == TaskState.CANCEL_REQUESTED:
            response = OperationResponse.cancel_requested(
                normalized_id,
                provider_request_id=record.response.provider_request_id,
            )
        elif next_state == TaskState.CANCELLED:
            response = OperationResponse.cancelled(
                normalized_id,
                result=result,
                error=error,
            )
        elif next_state == TaskState.SUCCEEDED:
            response = OperationResponse.completed(
                normalized_id,
                success=True,
                result=result,
            )
        elif next_state == TaskState.FAILED:
            response = OperationResponse.completed(
                normalized_id,
                success=False,
                result=result,
                error=error or "simulated task failure",
                error_detail={
                    "code": "FAKE_TASK_FAILED",
                    "message": error or "simulated task failure",
                },
            )
        else:
            raise TransportContractError("unsupported task state transition")

        self._operations[normalized_id] = _OperationRecord(
            fingerprint=record.fingerprint,
            response=response,
        )
        self._record_audit(
            "task_state_changed",
            "shell.execute",
            normalized_id,
            previous_state=current_state.value,
            task_state=next_state.value,
        )
        return response

    def cancel_operation(self, request_id: str) -> OperationResponse:
        self._ensure_open()
        self._require_capability("shell.cancel")
        normalized_id = normalize_request_id(request_id)
        record = self._operations.get(normalized_id)
        if record is None:
            return OperationResponse.unknown(
                normalized_id,
                "operation not found in Fake Provider",
            )
        state = record.response.task_state
        if state in (TaskState.ACCEPTED, TaskState.RUNNING):
            return self.advance_operation(normalized_id, TaskState.CANCEL_REQUESTED)
        return record.response

    def roots_list(self, request_id: str) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.roots.read")
        normalized_id = normalize_request_id(request_id)
        return self._run_operation(
            normalized_id,
            "rfs.roots_list",
            {},
            lambda: self._success(
                normalized_id,
                {
                    "roots": [
                        {"root_id": root_id, "label": root_id, "storage": "memory"}
                        for root_id in sorted(self._roots)
                    ]
                },
            ),
        )

    def _get_root(self, root_id: str) -> _FakeRoot:
        normalized_root = self._validate_root_id(root_id)
        root = self._roots.get(normalized_root)
        if root is None:
            raise KeyError(normalized_root)
        return root

    @staticmethod
    def _file_version(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def _stat_result(self, path: str, root: _FakeRoot) -> dict[str, Any]:
        if path in root.files:
            data = root.files[path]
            return {
                "exists": True,
                "is_dir": False,
                "size": len(data),
                "sha256": self._file_version(data),
                "version": self._file_version(data),
            }
        if path in root.directories:
            return {
                "exists": True,
                "is_dir": True,
                "size": 0,
                "sha256": None,
                "version": None,
            }
        return {"exists": False, "is_dir": False, "size": 0, "sha256": None, "version": None}

    def stat(self, root_id: str, relative_path: str, request_id: str) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.stat")
        normalized_id = normalize_request_id(request_id)
        normalized_root = self._validate_root_id(root_id)
        path = self._normalize_relative_path(relative_path)
        payload = {"root_id": normalized_root, "relative_path": path}

        def execute() -> OperationResponse:
            root = self._roots.get(normalized_root)
            if root is None:
                return self._failure(normalized_id, "ROOT_NOT_FOUND", "root_id is not registered")
            return self._success(normalized_id, self._stat_result(path, root))

        return self._run_operation(normalized_id, "rfs.stat", payload, execute)

    def list(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.list")
        normalized_id = normalize_request_id(request_id)
        normalized_root = self._validate_root_id(root_id)
        path = self._normalize_relative_path(relative_path)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise TransportContractError("limit must be an integer between 1 and 1000")
        try:
            start = int(cursor) if cursor is not None else 0
        except (TypeError, ValueError) as exc:
            raise TransportContractError("cursor must be a non-negative integer string") from exc
        if start < 0:
            raise TransportContractError("cursor must be a non-negative integer string")
        payload = {
            "root_id": normalized_root,
            "relative_path": path,
            "cursor": str(start),
            "limit": limit,
        }

        def execute() -> OperationResponse:
            root = self._roots.get(normalized_root)
            if root is None:
                return self._failure(normalized_id, "ROOT_NOT_FOUND", "root_id is not registered")
            if path not in root.directories:
                return self._failure(normalized_id, "NOT_DIRECTORY", "path is not a directory")
            prefix = f"{path}/" if path else ""
            candidates: dict[str, dict[str, Any]] = {}
            all_paths = set(root.directories) | set(root.files)
            for candidate in all_paths:
                if candidate == path or not candidate.startswith(prefix):
                    continue
                suffix = candidate[len(prefix):]
                if not suffix or "/" in suffix:
                    continue
                is_dir = candidate in root.directories
                data = root.files.get(candidate, b"")
                candidates[suffix] = {
                    "name": suffix,
                    "is_dir": is_dir,
                    "size": 0 if is_dir else len(data),
                    "sha256": None if is_dir else self._file_version(data),
                }
            ordered = [candidates[name] for name in sorted(candidates, key=str.casefold)]
            page = ordered[start:start + limit]
            next_index = start + limit
            return self._success(
                normalized_id,
                {
                    "path": path,
                    "items": page,
                    "next_cursor": str(next_index) if next_index < len(ordered) else None,
                },
            )

        return self._run_operation(normalized_id, "rfs.list", payload, execute)

    def read(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        offset: int = 0,
        length: Optional[int] = None,
    ) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.read")
        normalized_id = normalize_request_id(request_id)
        normalized_root = self._validate_root_id(root_id)
        path = self._normalize_relative_path(relative_path, allow_root=False)
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise TransportContractError("offset must be a non-negative integer")
        if length is not None and (
            isinstance(length, bool) or not isinstance(length, int) or length < 0
        ):
            raise TransportContractError("length must be a non-negative integer or None")
        payload = {
            "root_id": normalized_root,
            "relative_path": path,
            "offset": offset,
            "length": length,
        }

        def execute() -> OperationResponse:
            root = self._roots.get(normalized_root)
            if root is None:
                return self._failure(normalized_id, "ROOT_NOT_FOUND", "root_id is not registered")
            data = root.files.get(path)
            if data is None:
                code = "IS_DIRECTORY" if path in root.directories else "NOT_FOUND"
                return self._failure(normalized_id, code, "path is not a readable file")
            selected = data[offset:] if length is None else data[offset:offset + length]
            return self._success(
                normalized_id,
                {
                    "encoding": "base64",
                    "content": base64.b64encode(selected).decode("ascii"),
                    "offset": offset,
                    "bytes_read": len(selected),
                    "total_size": len(data),
                    "sha256": self._file_version(data),
                },
            )

        return self._run_operation(normalized_id, "rfs.read", payload, execute)

    def write(
        self,
        root_id: str,
        relative_path: str,
        content: bytes | str,
        request_id: str,
        mode: str = "create",
        expected_version: Optional[str] = None,
    ) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.write")
        normalized_id = normalize_request_id(request_id)
        normalized_root = self._validate_root_id(root_id)
        path = self._normalize_relative_path(relative_path, allow_root=False)
        if not isinstance(content, (bytes, str)):
            raise TransportContractError("content must be bytes or str")
        if mode not in ("create", "overwrite", "append"):
            raise TransportContractError("mode must be create, overwrite, or append")
        data = content if isinstance(content, bytes) else content.encode("utf-8")
        payload = {
            "root_id": normalized_root,
            "relative_path": path,
            "content": data,
            "mode": mode,
            "expected_version": expected_version,
        }

        def execute() -> OperationResponse:
            root = self._roots.get(normalized_root)
            if root is None:
                return self._failure(normalized_id, "ROOT_NOT_FOUND", "root_id is not registered")
            if path in root.directories:
                return self._failure(normalized_id, "IS_DIRECTORY", "target path is a directory")
            exists = path in root.files
            if mode == "create" and exists:
                return self._failure(normalized_id, "ALREADY_EXISTS", "target file already exists")
            if mode in ("overwrite", "append") and not exists:
                return self._failure(normalized_id, "NOT_FOUND", "target file does not exist")
            if expected_version is not None:
                if not exists or self._file_version(root.files[path]) != expected_version:
                    return self._failure(normalized_id, "VERSION_CONFLICT", "target version does not match")
            parent = self._parent_path(path)
            if parent not in root.directories:
                return self._failure(normalized_id, "PARENT_NOT_FOUND", "parent directory does not exist")
            if mode == "append":
                root.files[path] += data
            else:
                root.files[path] = data
            return self._success(
                normalized_id,
                {
                    "path": path,
                    "size": len(root.files[path]),
                    "sha256": self._file_version(root.files[path]),
                    "version": self._file_version(root.files[path]),
                },
            )

        return self._run_operation(normalized_id, "rfs.write", payload, execute)

    def mkdir(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        parents: bool = False,
    ) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.mkdir")
        normalized_id = normalize_request_id(request_id)
        normalized_root = self._validate_root_id(root_id)
        path = self._normalize_relative_path(relative_path, allow_root=False)
        if not isinstance(parents, bool):
            raise TransportContractError("parents must be a bool")
        payload = {
            "root_id": normalized_root,
            "relative_path": path,
            "parents": parents,
        }

        def execute() -> OperationResponse:
            root = self._roots.get(normalized_root)
            if root is None:
                return self._failure(normalized_id, "ROOT_NOT_FOUND", "root_id is not registered")
            if self._path_exists(root, path):
                return self._failure(normalized_id, "ALREADY_EXISTS", "directory already exists")
            parent = self._parent_path(path)
            if parent not in root.directories and not parents:
                return self._failure(normalized_id, "PARENT_NOT_FOUND", "parent directory does not exist")
            current = ""
            for part in path.split("/"):
                current = f"{current}/{part}" if current else part
                root.directories.add(current)
            return self._success(normalized_id, {"path": path, "created": True})

        return self._run_operation(normalized_id, "rfs.mkdir", payload, execute)

    def move(
        self,
        root_id: str,
        source_relative_path: str,
        destination_relative_path: str,
        request_id: str,
        expected_version: Optional[str] = None,
    ) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.move")
        normalized_id = normalize_request_id(request_id)
        normalized_root = self._validate_root_id(root_id)
        source = self._normalize_relative_path(source_relative_path, allow_root=False)
        destination = self._normalize_relative_path(destination_relative_path, allow_root=False)
        payload = {
            "root_id": normalized_root,
            "source_relative_path": source,
            "destination_relative_path": destination,
            "expected_version": expected_version,
        }

        def execute() -> OperationResponse:
            root = self._roots.get(normalized_root)
            if root is None:
                return self._failure(normalized_id, "ROOT_NOT_FOUND", "root_id is not registered")
            if not self._path_exists(root, source):
                return self._failure(normalized_id, "NOT_FOUND", "source path does not exist")
            if self._path_exists(root, destination):
                return self._failure(normalized_id, "ALREADY_EXISTS", "destination path already exists")
            if source in root.directories and destination.startswith(source + "/"):
                return self._failure(normalized_id, "INVALID_MOVE", "directory cannot be moved into itself")
            if source in root.files:
                if expected_version is not None and self._file_version(root.files[source]) != expected_version:
                    return self._failure(normalized_id, "VERSION_CONFLICT", "source version does not match")
                if self._parent_path(destination) not in root.directories:
                    return self._failure(normalized_id, "PARENT_NOT_FOUND", "destination parent does not exist")
                root.files[destination] = root.files.pop(source)
            else:
                if self._parent_path(destination) not in root.directories:
                    return self._failure(normalized_id, "PARENT_NOT_FOUND", "destination parent does not exist")
                moved_dirs = sorted(
                    [item for item in root.directories if item == source or item.startswith(source + "/")],
                    key=len,
                )
                moved_files = [
                    item for item in root.files if item.startswith(source + "/")
                ]
                for old_path in moved_dirs:
                    suffix = old_path[len(source):]
                    root.directories.add(destination + suffix)
                for old_path in moved_files:
                    suffix = old_path[len(source):]
                    root.files[destination + suffix] = root.files.pop(old_path)
                for old_path in moved_dirs:
                    root.directories.discard(old_path)
            return self._success(
                normalized_id,
                {
                    "source_relative_path": source,
                    "destination_relative_path": destination,
                    "root_id": normalized_root,
                },
            )

        return self._run_operation(normalized_id, "rfs.move", payload, execute)

    def delete(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        recursive: bool = False,
    ) -> OperationResponse:
        self._ensure_open()
        self._require_capability("rfs.delete")
        normalized_id = normalize_request_id(request_id)
        normalized_root = self._validate_root_id(root_id)
        path = self._normalize_relative_path(relative_path, allow_root=False)
        if not isinstance(recursive, bool):
            raise TransportContractError("recursive must be a bool")
        if recursive:
            self._require_capability("rfs.delete_recursive")
        payload = {
            "root_id": normalized_root,
            "relative_path": path,
            "recursive": recursive,
        }

        def execute() -> OperationResponse:
            root = self._roots.get(normalized_root)
            if root is None:
                return self._failure(normalized_id, "ROOT_NOT_FOUND", "root_id is not registered")
            if path in root.files:
                del root.files[path]
                return self._success(normalized_id, {"path": path, "deleted": True})
            if path not in root.directories:
                return self._failure(normalized_id, "NOT_FOUND", "target path does not exist")
            descendants = [
                item for item in (set(root.directories) | set(root.files))
                if item.startswith(path + "/")
            ]
            if descendants and not recursive:
                return self._failure(normalized_id, "DIRECTORY_NOT_EMPTY", "directory is not empty")
            for item in descendants:
                root.directories.discard(item)
                root.files.pop(item, None)
            root.directories.discard(path)
            return self._success(normalized_id, {"path": path, "deleted": True})

        return self._run_operation(normalized_id, "rfs.delete", payload, execute)

    def close(self) -> None:
        self._closed = True
