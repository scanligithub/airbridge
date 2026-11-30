# -*- coding: utf-8 -*-
"""EDA-neutral Transport Contract shared by Skills and Providers."""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Optional, Protocol


CONTRACT_VERSION = "1.1"
LEGACY_CONTRACT_VERSION = "1.0"


class TransportContractError(ValueError):
    """The caller supplied an invalid Transport Contract value."""


class RequestIdConflictError(TransportContractError):
    """A request ID was reused with a different operation payload."""


class UnsupportedCapabilityError(RuntimeError):
    """The selected Provider does not implement a requested capability."""


class ProviderClosedError(RuntimeError):
    """A closed Provider instance cannot accept further calls."""


def normalize_request_id(request_id: str) -> str:
    """Validate and canonicalize the UUID used for cross-provider correlation."""
    if not isinstance(request_id, str):
        raise TransportContractError("request_id must be a UUID string")
    try:
        return str(uuid.UUID(request_id))
    except (ValueError, TypeError, AttributeError) as exc:
        raise TransportContractError("request_id must be a valid UUID") from exc


class OperationStatus(str, Enum):
    """Backward-compatible three-state operation status."""

    COMPLETED = "COMPLETED"
    ACCEPTED = "ACCEPTED"
    UNKNOWN = "UNKNOWN"


class TaskState(str, Enum):
    """Detailed task lifecycle state carried alongside OperationStatus."""

    ACCEPTED = "ACCEPTED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


_TASK_TO_OPERATION_STATUS = {
    TaskState.ACCEPTED: OperationStatus.ACCEPTED,
    TaskState.RUNNING: OperationStatus.ACCEPTED,
    TaskState.CANCEL_REQUESTED: OperationStatus.ACCEPTED,
    TaskState.SUCCEEDED: OperationStatus.COMPLETED,
    TaskState.FAILED: OperationStatus.COMPLETED,
    TaskState.CANCELLED: OperationStatus.COMPLETED,
    TaskState.UNKNOWN: OperationStatus.UNKNOWN,
}


@dataclass(frozen=True)
class ProviderInfo:
    provider_name: str
    provider_version: str
    contract_version: str = CONTRACT_VERSION


@dataclass(frozen=True)
class Capability:
    name: str
    supported: bool
    metadata: Optional[Mapping[str, Any]] = None


@dataclass(frozen=True)
class OperationResponse:
    """Python API response object.

    The original v1.0 fields and their order are intentionally preserved.
    New v1.1 fields are appended with defaults so existing positional and
    keyword construction remains source-compatible.
    """

    status: OperationStatus
    request_id: str
    success: Optional[bool] = None
    result: Optional[Mapping[str, Any]] = None
    error: Optional[str] = None
    provider_request_id: Optional[str] = None
    reason: Optional[str] = None
    task_state: Optional[TaskState] = None
    contract_version: str = CONTRACT_VERSION
    error_detail: Optional[Mapping[str, Any]] = None
    transfer_id: Optional[str] = None

    def __post_init__(self) -> None:
        normalized = normalize_request_id(self.request_id)
        object.__setattr__(self, "request_id", normalized)

        if not isinstance(self.status, OperationStatus):
            try:
                object.__setattr__(self, "status", OperationStatus(self.status))
            except (TypeError, ValueError) as exc:
                raise TransportContractError("status must be a valid OperationStatus") from exc

        if self.task_state is not None and not isinstance(self.task_state, TaskState):
            try:
                object.__setattr__(self, "task_state", TaskState(self.task_state))
            except (TypeError, ValueError) as exc:
                raise TransportContractError("task_state must be a valid TaskState") from exc

        if self.success is not None and not isinstance(self.success, bool):
            raise TransportContractError("success must be a bool or None")
        if not isinstance(self.contract_version, str) or not self.contract_version.strip():
            raise TransportContractError("contract_version must be a non-empty string")
        if self.result is not None and not isinstance(self.result, Mapping):
            raise TransportContractError("result must be a mapping or None")
        if self.error_detail is not None and not isinstance(self.error_detail, Mapping):
            raise TransportContractError("error_detail must be a mapping or None")
        if self.transfer_id is not None and (
            not isinstance(self.transfer_id, str) or not self.transfer_id.strip()
        ):
            raise TransportContractError("transfer_id must be a non-empty string or None")

        if self.task_state is not None:
            expected_status = _TASK_TO_OPERATION_STATUS[self.task_state]
            if self.status != expected_status:
                raise TransportContractError(
                    "status does not match task_state compatibility mapping"
                )
            expected_success = (
                True
                if self.task_state == TaskState.SUCCEEDED
                else False
                if self.task_state in (TaskState.FAILED, TaskState.CANCELLED)
                else None
            )
            if self.success is not expected_success:
                raise TransportContractError(
                    "success does not match task_state terminal semantics"
                )

    @classmethod
    def completed(
        cls,
        request_id: str,
        success: bool,
        result: Optional[Mapping[str, Any]] = None,
        error: Optional[str] = None,
        *,
        error_detail: Optional[Mapping[str, Any]] = None,
        transfer_id: Optional[str] = None,
        contract_version: str = CONTRACT_VERSION,
    ) -> "OperationResponse":
        normalized = normalize_request_id(request_id)
        if not isinstance(success, bool):
            raise TransportContractError("success must be a bool")
        return cls(
            status=OperationStatus.COMPLETED,
            request_id=normalized,
            success=success,
            result=result,
            error=error,
            task_state=TaskState.SUCCEEDED if success else TaskState.FAILED,
            contract_version=contract_version,
            error_detail=error_detail,
            transfer_id=transfer_id,
        )

    @classmethod
    def accepted(
        cls,
        request_id: str,
        provider_request_id: Optional[str] = None,
        *,
        task_state: TaskState = TaskState.ACCEPTED,
        transfer_id: Optional[str] = None,
        contract_version: str = CONTRACT_VERSION,
    ) -> "OperationResponse":
        if task_state not in (
            TaskState.ACCEPTED,
            TaskState.RUNNING,
            TaskState.CANCEL_REQUESTED,
        ):
            raise TransportContractError("accepted response requires a non-terminal task_state")
        return cls(
            status=OperationStatus.ACCEPTED,
            request_id=normalize_request_id(request_id),
            provider_request_id=provider_request_id,
            task_state=task_state,
            contract_version=contract_version,
            transfer_id=transfer_id,
        )

    @classmethod
    def running(
        cls,
        request_id: str,
        provider_request_id: Optional[str] = None,
        *,
        transfer_id: Optional[str] = None,
        contract_version: str = CONTRACT_VERSION,
    ) -> "OperationResponse":
        return cls.accepted(
            request_id,
            provider_request_id,
            task_state=TaskState.RUNNING,
            transfer_id=transfer_id,
            contract_version=contract_version,
        )

    @classmethod
    def cancel_requested(
        cls,
        request_id: str,
        *,
        provider_request_id: Optional[str] = None,
        transfer_id: Optional[str] = None,
        contract_version: str = CONTRACT_VERSION,
    ) -> "OperationResponse":
        return cls.accepted(
            request_id,
            provider_request_id,
            task_state=TaskState.CANCEL_REQUESTED,
            transfer_id=transfer_id,
            contract_version=contract_version,
        )

    @classmethod
    def cancelled(
        cls,
        request_id: str,
        *,
        result: Optional[Mapping[str, Any]] = None,
        error: Optional[str] = None,
        error_detail: Optional[Mapping[str, Any]] = None,
        transfer_id: Optional[str] = None,
        contract_version: str = CONTRACT_VERSION,
    ) -> "OperationResponse":
        return cls(
            status=OperationStatus.COMPLETED,
            request_id=normalize_request_id(request_id),
            success=False,
            result=result,
            error=error,
            task_state=TaskState.CANCELLED,
            contract_version=contract_version,
            error_detail=error_detail,
            transfer_id=transfer_id,
        )

    @classmethod
    def unknown(
        cls,
        request_id: str,
        reason: str,
        *,
        error_detail: Optional[Mapping[str, Any]] = None,
        transfer_id: Optional[str] = None,
        contract_version: str = CONTRACT_VERSION,
    ) -> "OperationResponse":
        if not isinstance(reason, str) or not reason.strip():
            raise TransportContractError("UNKNOWN response requires a reason")
        return cls(
            status=OperationStatus.UNKNOWN,
            request_id=normalize_request_id(request_id),
            reason=reason,
            task_state=TaskState.UNKNOWN,
            contract_version=contract_version,
            error_detail=error_detail,
            transfer_id=transfer_id,
        )


def operation_response_to_wire(response: OperationResponse) -> dict[str, Any]:
    """Serialize the Python dataclass to the v1.1 MCP/HTTP JSON envelope."""
    if not isinstance(response, OperationResponse):
        raise TransportContractError("response must be an OperationResponse")

    error_detail = dict(response.error_detail or {})
    error_text = response.error or response.reason

    # Do not gate message/code synthesis on the detail mapping already being
    # non-empty: factories commonly carry only error or reason text.
    if error_text is not None or error_detail:
        if "message" not in error_detail:
            error_detail["message"] = error_text or "operation returned an error"
        if "code" not in error_detail:
            if response.status == OperationStatus.UNKNOWN:
                error_detail["code"] = "OUTCOME_UNKNOWN"
            elif response.task_state == TaskState.CANCELLED:
                error_detail["code"] = "OPERATION_CANCELLED"
            else:
                error_detail["code"] = "OPERATION_FAILED"

    error_value = error_detail or None

    return {
        "contract_version": response.contract_version,
        "request_id": response.request_id,
        "provider_request_id": response.provider_request_id,
        "state": response.status.value.lower(),
        "task_state": response.task_state.value if response.task_state else None,
        "success": response.success,
        "result": dict(response.result) if response.result is not None else None,
        "error": error_value,
        "transfer_id": response.transfer_id,
    }


def operation_response_from_wire(payload: Mapping[str, Any]) -> OperationResponse:
    """Parse a v1.0/v1.1 JSON response into the Python dataclass.

    v1.0 payloads may omit contract_version, task_state, and transfer_id.
    Their three-state status remains unchanged and a best-effort task_state is
    inferred only where the payload provides enough information.
    """
    if not isinstance(payload, Mapping):
        raise TransportContractError("wire response must be a mapping")

    request_id = payload.get("request_id")
    if request_id is None:
        raise TransportContractError("wire response requires request_id")

    raw_state = payload.get("state")
    if not isinstance(raw_state, str):
        raise TransportContractError("wire response requires string state")
    legacy_state = raw_state.upper()
    state_aliases = {
        "PENDING": OperationStatus.ACCEPTED,
        "NOT_FOUND": OperationStatus.UNKNOWN,
        "UNAVAILABLE": OperationStatus.UNKNOWN,
        "UNCONFIRMED": OperationStatus.UNKNOWN,
        "FAILED": OperationStatus.COMPLETED,
    }
    try:
        status = state_aliases.get(legacy_state) or OperationStatus(legacy_state)
    except ValueError as exc:
        raise TransportContractError("wire state must be completed, accepted, or unknown") from exc

    raw_task_state = payload.get("task_state")
    task_state: Optional[TaskState] = None
    success_value = payload.get("success")
    if legacy_state == "FAILED" and success_value is None:
        success_value = False
    if raw_task_state is not None:
        try:
            task_state = TaskState(str(raw_task_state).upper())
        except ValueError as exc:
            raise TransportContractError("wire task_state is invalid") from exc
    else:
        if status == OperationStatus.ACCEPTED:
            task_state = TaskState.ACCEPTED
        elif status == OperationStatus.UNKNOWN:
            task_state = TaskState.UNKNOWN
        elif status == OperationStatus.COMPLETED:
            if success_value is True:
                task_state = TaskState.SUCCEEDED
            elif success_value is False:
                task_state = TaskState.FAILED

    contract_version = str(payload.get("contract_version") or LEGACY_CONTRACT_VERSION)
    if contract_version not in (LEGACY_CONTRACT_VERSION, CONTRACT_VERSION):
        raise TransportContractError("unsupported Transport contract_version")

    raw_error = payload.get("error")
    error_text: Optional[str] = None
    error_detail: Optional[Mapping[str, Any]] = None
    if isinstance(raw_error, Mapping):
        error_detail = dict(raw_error)
        message = raw_error.get("message")
        error_text = str(message) if message is not None else None
    elif raw_error is not None:
        error_text = str(raw_error)

    raw_result = payload.get("result")
    if raw_result is not None and not isinstance(raw_result, Mapping):
        raise TransportContractError("wire result must be an object or null")

    reason = payload.get("reason")
    if status == OperationStatus.UNKNOWN and reason is None:
        reason = error_text
        error_text = None

    return OperationResponse(
        status=status,
        request_id=normalize_request_id(str(request_id)),
        success=success_value,
        result=raw_result,
        error=error_text,
        provider_request_id=payload.get("provider_request_id"),
        reason=reason,
        task_state=task_state,
        contract_version=contract_version,
        error_detail=error_detail,
        transfer_id=payload.get("transfer_id"),
    )


class TransportProvider(Protocol):
    """Base interface consumed by a domain-independent Skill.

    Optional features are expressed by separate capability protocols below;
    a Provider is not required to implement every feature.
    """

    def get_info(self) -> ProviderInfo:
        ...

    def get_capabilities(self) -> list[Capability]:
        ...

    def shell_execute(
        self,
        command: str,
        options: Optional[Mapping[str, Any]],
        request_id: str,
    ) -> OperationResponse:
        ...

    def get_operation(self, request_id: str) -> OperationResponse:
        """Read the existing operation by its original request ID; never resubmit."""
        ...

    def close(self) -> None:
        ...


class RFSProvider(Protocol):
    """Optional capability interface for root-constrained remote file access."""

    def roots_list(self, request_id: str) -> OperationResponse:
        ...

    def stat(self, root_id: str, relative_path: str, request_id: str) -> OperationResponse:
        ...

    def list(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        cursor: Optional[str] = None,
        limit: int = 100,
    ) -> OperationResponse:
        ...

    def read(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        offset: int = 0,
        length: Optional[int] = None,
    ) -> OperationResponse:
        ...

    def write(
        self,
        root_id: str,
        relative_path: str,
        content: bytes | str,
        request_id: str,
        mode: str = "create",
        expected_version: Optional[str] = None,
    ) -> OperationResponse:
        ...

    def mkdir(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        parents: bool = False,
    ) -> OperationResponse:
        ...

    def move(
        self,
        root_id: str,
        source_relative_path: str,
        destination_relative_path: str,
        request_id: str,
        expected_version: Optional[str] = None,
    ) -> OperationResponse:
        ...

    def delete(
        self,
        root_id: str,
        relative_path: str,
        request_id: str,
        recursive: bool = False,
    ) -> OperationResponse:
        ...


class TaskControlProvider(Protocol):
    """Optional capability interface for task cancellation."""

    def cancel_operation(self, request_id: str) -> OperationResponse:
        ...


class ArtifactTransferProvider(Protocol):
    """Optional capability interface for asynchronous Artifact-RFS transfers."""

    def upload_artifact(
        self,
        local_root_id: str,
        local_relative_path: str,
        root_id: str,
        relative_path: str,
        request_id: str,
        expected_size: int,
        sha256: str,
    ) -> OperationResponse:
        ...

    def download_artifact(
        self,
        root_id: str,
        relative_path: str,
        local_root_id: str,
        local_relative_path: str,
        request_id: str,
        expected_size: Optional[int] = None,
        sha256: Optional[str] = None,
    ) -> OperationResponse:
        ...

    def get_transfer(self, transfer_id: str, request_id: str) -> OperationResponse:
        ...

    def cancel_transfer(self, transfer_id: str, request_id: str) -> OperationResponse:
        ...

    def resume_transfer(self, transfer_id: str, request_id: str) -> OperationResponse:
        ...
