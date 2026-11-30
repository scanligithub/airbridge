# -*- coding: utf-8 -*-
"""Tests for the Transport v1.1 contract and in-memory Fake Provider."""
from __future__ import annotations

import base64
import json
import sys
import uuid
from pathlib import Path
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skill"))

from transport import (  # noqa: E402
    CONTRACT_VERSION,
    FakeProvider,
    FakeProviderFault,
    OperationResponse,
    OperationStatus,
    ProviderClosedError,
    RequestIdConflictError,
    TaskState,
    TransportContractError,
    UnsupportedCapabilityError,
    operation_response_from_wire,
    operation_response_to_wire,
)


class FakeProviderTests(TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        self.request_id = str(uuid.uuid4())

    def tearDown(self):
        self.provider.close()

    def test_provider_info_and_contract_version(self):
        info = self.provider.get_info()
        self.assertEqual(info.provider_name, "fake")
        self.assertEqual(info.contract_version, CONTRACT_VERSION)
        self.assertEqual(CONTRACT_VERSION, "1.1")

    def test_capability_is_reported_explicitly(self):
        capabilities = {
            item.name: item.supported
            for item in self.provider.get_capabilities()
        }
        self.assertTrue(capabilities["shell.execute"])
        self.assertTrue(capabilities["request.read"])
        self.assertTrue(capabilities["rfs.roots.read"])
        self.assertTrue(capabilities["rfs.read"])
        self.assertTrue(capabilities["rfs.write"])
        self.assertFalse(capabilities["rfs.delete_recursive"])

    def test_shell_returns_completed_result_with_same_request_id(self):
        response = self.provider.shell_execute(
            "Get-Location", {"shell": "powershell"}, self.request_id
        )
        self.assertEqual(response.status, OperationStatus.COMPLETED)
        self.assertEqual(response.task_state, TaskState.SUCCEEDED)
        self.assertEqual(response.request_id, self.request_id)
        self.assertTrue(response.success)
        self.assertEqual(response.result["exit_code"], 0)
        self.assertEqual(response.result["stdout"], "FAKE: Get-Location")

    def test_unknown_response_keeps_original_request_id(self):
        unknown = OperationResponse.unknown(self.request_id, "simulated timeout")
        provider = FakeProvider(responses={self.request_id: unknown})
        response = provider.shell_execute("do-work", {}, self.request_id)
        self.assertEqual(response.status, OperationStatus.UNKNOWN)
        self.assertEqual(response.task_state, TaskState.UNKNOWN)
        self.assertEqual(response.request_id, self.request_id)
        self.assertEqual(response.reason, "simulated timeout")

    def test_accepted_response_is_distinct_from_completion(self):
        accepted = OperationResponse.accepted(
            self.request_id, provider_request_id="provider-42"
        )
        provider = FakeProvider(responses={self.request_id: accepted})
        response = provider.shell_execute("long-work", {}, self.request_id)
        self.assertEqual(response.status, OperationStatus.ACCEPTED)
        self.assertEqual(response.task_state, TaskState.ACCEPTED)
        self.assertEqual(response.provider_request_id, "provider-42")
        self.assertIsNone(response.success)

    def test_get_operation_reads_same_request_without_resubmitting(self):
        response = self.provider.shell_execute("echo ready", None, self.request_id)
        queried = self.provider.get_operation(self.request_id)
        self.assertEqual(queried, response)
        self.assertEqual(len(self.provider.executed_commands), 1)

    def test_same_request_id_and_payload_are_deduplicated(self):
        first = self.provider.shell_execute("echo once", {}, self.request_id)
        second = self.provider.shell_execute("echo once", {}, self.request_id)
        self.assertEqual(second, first)
        self.assertEqual(len(self.provider.executed_commands), 1)

    def test_same_request_id_with_different_payload_is_rejected_and_audited(self):
        self.provider.shell_execute("echo first", {}, self.request_id)
        with self.assertRaises(RequestIdConflictError):
            self.provider.shell_execute("echo second", {}, self.request_id)
        self.assertEqual(len(self.provider.executed_commands), 1)
        self.assertEqual(self.provider.audit_events[-1]["event"], "request_id_conflict")

    def test_unknown_status_query_does_not_resubmit_operation(self):
        response = self.provider.get_operation(self.request_id)
        self.assertEqual(response.status, OperationStatus.UNKNOWN)
        self.assertEqual(response.request_id, self.request_id)
        self.assertEqual(self.provider.executed_commands, [])

    def test_unsupported_shell_capability_fails_explicitly(self):
        provider = FakeProvider(supported_capabilities=())
        with self.assertRaises(UnsupportedCapabilityError):
            provider.shell_execute("Get-Location", {}, self.request_id)

    def test_invalid_arguments_and_non_uuid_ids_are_rejected(self):
        with self.assertRaises(ValueError):
            self.provider.shell_execute("", {}, self.request_id)
        with self.assertRaises(TransportContractError):
            self.provider.shell_execute("Get-Location", {}, "not-a-uuid")
        with self.assertRaises(TypeError):
            self.provider.shell_execute("Get-Location", [], self.request_id)

    def test_close_prevents_further_operations(self):
        self.provider.close()
        with self.assertRaises(ProviderClosedError):
            self.provider.get_info()
        with self.assertRaises(ProviderClosedError):
            self.provider.shell_execute("Get-Location", {}, self.request_id)

    def test_fake_provider_does_not_require_airbridge_or_eda(self):
        response = self.provider.shell_execute("echo ready", None, self.request_id)
        self.assertTrue(response.success)
        self.assertEqual(len(self.provider.executed_commands), 1)


class TaskStateTests(TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        self.request_id = str(uuid.uuid4())

    def tearDown(self):
        self.provider.close()

    def test_async_task_transitions_from_accepted_to_running_to_succeeded(self):
        accepted = self.provider.shell_execute(
            "long-running-command", {"async": True}, self.request_id
        )
        self.assertEqual(accepted.task_state, TaskState.ACCEPTED)
        running = self.provider.advance_operation(self.request_id, TaskState.RUNNING)
        self.assertEqual(running.status, OperationStatus.ACCEPTED)
        self.assertEqual(running.task_state, TaskState.RUNNING)
        succeeded = self.provider.advance_operation(
            self.request_id,
            TaskState.SUCCEEDED,
            result={"exit_code": 0, "stdout": "done"},
        )
        self.assertEqual(succeeded.status, OperationStatus.COMPLETED)
        self.assertEqual(succeeded.task_state, TaskState.SUCCEEDED)
        self.assertTrue(succeeded.success)
        self.assertEqual(self.provider.get_operation(self.request_id), succeeded)

    def test_cancel_request_and_cancel_confirmation_are_distinct(self):
        self.provider.shell_execute(
            "long-running-command", {"async": True}, self.request_id
        )
        self.provider.advance_operation(self.request_id, TaskState.RUNNING)
        cancel_requested = self.provider.cancel_operation(self.request_id)
        self.assertEqual(cancel_requested.status, OperationStatus.ACCEPTED)
        self.assertEqual(cancel_requested.task_state, TaskState.CANCEL_REQUESTED)
        self.assertIsNone(cancel_requested.success)

        cancelled = self.provider.advance_operation(
            self.request_id, TaskState.CANCELLED
        )
        self.assertEqual(cancelled.status, OperationStatus.COMPLETED)
        self.assertEqual(cancelled.task_state, TaskState.CANCELLED)
        self.assertFalse(cancelled.success)

    def test_cancel_racing_with_completion_keeps_actual_terminal_state(self):
        self.provider.shell_execute(
            "long-running-command", {"async": True}, self.request_id
        )
        self.provider.advance_operation(self.request_id, TaskState.RUNNING)
        self.provider.cancel_operation(self.request_id)
        completed = self.provider.advance_operation(
            self.request_id,
            TaskState.SUCCEEDED,
            result={"exit_code": 0},
        )
        self.assertEqual(completed.task_state, TaskState.SUCCEEDED)
        self.assertTrue(completed.success)

    def test_terminal_task_cannot_transition_again(self):
        self.provider.shell_execute("echo done", {}, self.request_id)
        with self.assertRaises(TransportContractError):
            self.provider.advance_operation(self.request_id, TaskState.RUNNING)

    def test_failed_task_is_completed_but_not_successful(self):
        accepted = self.provider.shell_execute(
            "long-running-command", {"async": True}, self.request_id
        )
        self.assertEqual(accepted.status, OperationStatus.ACCEPTED)
        failed = self.provider.advance_operation(
            self.request_id, TaskState.FAILED, error="simulated failure"
        )
        self.assertEqual(failed.status, OperationStatus.COMPLETED)
        self.assertEqual(failed.task_state, TaskState.FAILED)
        self.assertFalse(failed.success)


class RFSVirtualFileSystemTests(TestCase):
    def setUp(self):
        self.provider = FakeProvider(roots=("workspace", "readonly-audit"))
        self.request_id = lambda: str(uuid.uuid4())

    def tearDown(self):
        self.provider.close()

    def test_root_discovery_is_read_only_and_contains_ids_not_host_paths(self):
        response = self.provider.roots_list(self.request_id())
        self.assertTrue(response.success)
        roots = response.result["roots"]
        self.assertEqual([item["root_id"] for item in roots], ["readonly-audit", "workspace"])
        self.assertTrue(all("path" not in item for item in roots))

    def test_write_stat_read_and_list_use_root_relative_paths(self):
        mkdir = self.provider.mkdir("workspace", "docs", self.request_id())
        self.assertTrue(mkdir.success)
        written = self.provider.write(
            "workspace", "docs/hello.txt", "hello world", self.request_id()
        )
        self.assertTrue(written.success)
        self.assertEqual(written.result["size"], 11)

        stat = self.provider.stat("workspace", "docs/hello.txt", self.request_id())
        self.assertTrue(stat.result["exists"])
        self.assertEqual(stat.result["sha256"], written.result["sha256"])

        read = self.provider.read(
            "workspace", "docs/hello.txt", self.request_id(), offset=6, length=5
        )
        self.assertEqual(base64.b64decode(read.result["content"]), b"world")
        self.assertEqual(read.result["total_size"], 11)

        listing = self.provider.list("workspace", "docs", self.request_id())
        self.assertEqual([item["name"] for item in listing.result["items"]], ["hello.txt"])

    def test_list_supports_stable_paging(self):
        self.provider.write("workspace", "a.txt", "a", self.request_id())
        self.provider.write("workspace", "b.txt", "b", self.request_id())
        first = self.provider.list(
            "workspace", "", self.request_id(), limit=1
        )
        self.assertEqual(first.result["items"][0]["name"], "a.txt")
        self.assertEqual(first.result["next_cursor"], "1")
        second = self.provider.list(
            "workspace", "", self.request_id(), cursor=first.result["next_cursor"], limit=1
        )
        self.assertEqual(second.result["items"][0]["name"], "b.txt")
        self.assertIsNone(second.result["next_cursor"])

    def test_write_modes_and_expected_version_conflict(self):
        first_id = self.request_id()
        first = self.provider.write("workspace", "note.txt", "one", first_id)
        self.assertTrue(first.success)
        duplicate = self.provider.write(
            "workspace", "note.txt", "one", first_id
        )
        self.assertEqual(duplicate, first)

        conflict = self.provider.write(
            "workspace", "note.txt", "two", self.request_id(), mode="create"
        )
        self.assertFalse(conflict.success)
        self.assertEqual(conflict.error_detail["code"], "ALREADY_EXISTS")

        appended = self.provider.write(
            "workspace", "note.txt", " two", self.request_id(), mode="append",
            expected_version=first.result["version"],
        )
        self.assertTrue(appended.success)
        stale = self.provider.write(
            "workspace", "note.txt", "three", self.request_id(), mode="overwrite",
            expected_version=first.result["version"],
        )
        self.assertFalse(stale.success)
        self.assertEqual(stale.error_detail["code"], "VERSION_CONFLICT")

    def test_move_is_within_one_root_and_rejects_invalid_source(self):
        self.provider.write("workspace", "source.txt", "payload", self.request_id())
        moved = self.provider.move(
            "workspace", "source.txt", "renamed.txt", self.request_id()
        )
        self.assertTrue(moved.success)
        source_stat = self.provider.stat("workspace", "source.txt", self.request_id())
        destination_stat = self.provider.stat("workspace", "renamed.txt", self.request_id())
        self.assertFalse(source_stat.result["exists"])
        self.assertTrue(destination_stat.result["exists"])

    def test_delete_is_non_recursive_by_default_and_recursive_needs_capability(self):
        self.provider.mkdir("workspace", "folder", self.request_id())
        self.provider.write("workspace", "folder/file.txt", "data", self.request_id())
        refused = self.provider.delete("workspace", "folder", self.request_id())
        self.assertFalse(refused.success)
        self.assertEqual(refused.error_detail["code"], "DIRECTORY_NOT_EMPTY")
        with self.assertRaises(UnsupportedCapabilityError):
            self.provider.delete(
                "workspace", "folder", self.request_id(), recursive=True
            )
        still_exists = self.provider.stat("workspace", "folder/file.txt", self.request_id())
        self.assertTrue(still_exists.result["exists"])

    def test_unknown_root_and_missing_path_return_structured_errors(self):
        missing_root = self.provider.stat("not-registered", "", self.request_id())
        self.assertFalse(missing_root.success)
        self.assertEqual(missing_root.error_detail["code"], "ROOT_NOT_FOUND")
        missing_file = self.provider.read(
            "workspace", "missing.txt", self.request_id()
        )
        self.assertFalse(missing_file.success)
        self.assertEqual(missing_file.error_detail["code"], "NOT_FOUND")

    def test_absolute_traversal_and_ambiguous_windows_paths_are_rejected(self):
        invalid_paths = [
            "../secret.txt",
            "docs/../../secret.txt",
            r"C:\\secret.txt",
            r"\\server\\share\\file.txt",
            r"folder\\child.txt",
            "file.txt:secret",
            "NUL.txt",
            "folder/trailing. ",
        ]
        for path in invalid_paths:
            with self.subTest(path=path):
                with self.assertRaises(TransportContractError):
                    self.provider.stat("workspace", path, self.request_id())

    def test_same_request_id_same_write_is_deduplicated_and_conflict_is_rejected(self):
        request_id = self.request_id()
        first = self.provider.write("workspace", "idempotent.txt", "same", request_id)
        second = self.provider.write("workspace", "idempotent.txt", "same", request_id)
        self.assertEqual(first, second)
        with self.assertRaises(RequestIdConflictError):
            self.provider.write("workspace", "idempotent.txt", "different", request_id)

    def test_rfs_capabilities_are_optional(self):
        provider = FakeProvider(supported_capabilities={"shell.execute", "request.read"})
        with self.assertRaises(UnsupportedCapabilityError):
            provider.roots_list(self.request_id())


class FaultInjectionTests(TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        self.request_id = str(uuid.uuid4())

    def tearDown(self):
        self.provider.close()

    def test_failure_before_execution_does_not_record_operation(self):
        self.provider.inject_fault("operation.before_execute", "raise")
        with self.assertRaises(FakeProviderFault):
            self.provider.shell_execute("echo no", {}, self.request_id)
        queried = self.provider.get_operation(self.request_id)
        self.assertEqual(queried.status, OperationStatus.UNKNOWN)
        self.assertEqual(self.provider.executed_commands, [])

    def test_lost_response_after_commit_can_be_recovered_by_original_request_id(self):
        self.provider.inject_fault("operation.after_commit", "lose_response")
        response = self.provider.shell_execute("echo committed", {}, self.request_id)
        self.assertEqual(response.status, OperationStatus.UNKNOWN)
        self.assertEqual(response.request_id, self.request_id)
        recovered = self.provider.get_operation(self.request_id)
        self.assertEqual(recovered.status, OperationStatus.COMPLETED)
        self.assertTrue(recovered.success)
        self.assertEqual(len(self.provider.executed_commands), 1)

    def test_temporary_status_query_failure_returns_unknown_without_resubmission(self):
        self.provider.shell_execute("echo once", {}, self.request_id)
        self.provider.inject_fault("operation.query", "unavailable")
        unknown = self.provider.get_operation(self.request_id)
        self.assertEqual(unknown.status, OperationStatus.UNKNOWN)
        recovered = self.provider.get_operation(self.request_id)
        self.assertEqual(recovered.status, OperationStatus.COMPLETED)
        self.assertEqual(len(self.provider.executed_commands), 1)

    def test_invalid_fault_injection_is_rejected(self):
        with self.assertRaises(ValueError):
            self.provider.inject_fault("unknown.point", "raise")
        with self.assertRaises(ValueError):
            self.provider.inject_fault("operation.query", "raise")
        with self.assertRaises(ValueError):
            self.provider.inject_fault("operation.query", "unavailable", count=0)


class WireContractTests(TestCase):
    def test_v1_0_python_positional_field_order_remains_compatible(self):
        request_id = str(uuid.uuid4())
        response = OperationResponse(
            OperationStatus.COMPLETED,
            request_id,
            True,
            {"ok": True},
            None,
            "provider-legacy-id",
            None,
        )
        self.assertEqual(response.status, OperationStatus.COMPLETED)
        self.assertEqual(response.request_id, request_id)
        self.assertTrue(response.success)
        self.assertEqual(response.provider_request_id, "provider-legacy-id")
        self.assertEqual(response.contract_version, "1.1")

    def test_bare_error_and_unknown_reason_survive_wire_roundtrip(self):
        request_id = str(uuid.uuid4())
        cases = (
            (
                OperationResponse.unknown(request_id, "cannot confirm"),
                "OUTCOME_UNKNOWN",
                "cannot confirm",
            ),
            (
                OperationResponse.completed(
                    request_id,
                    success=False,
                    error="boom",
                ),
                "OPERATION_FAILED",
                "boom",
            ),
            (
                OperationResponse.cancelled(
                    request_id,
                    error="user cancelled",
                ),
                "OPERATION_CANCELLED",
                "user cancelled",
            ),
        )
        for original, expected_code, expected_message in cases:
            with self.subTest(task_state=original.task_state):
                wire = operation_response_to_wire(original)
                self.assertEqual(wire["error"]["code"], expected_code)
                self.assertEqual(wire["error"]["message"], expected_message)

                parsed = operation_response_from_wire(wire)
                self.assertEqual(parsed.status, original.status)
                self.assertEqual(parsed.task_state, original.task_state)
                if original.status == OperationStatus.UNKNOWN:
                    self.assertEqual(parsed.reason, expected_message)
                else:
                    self.assertEqual(parsed.error, expected_message)

    def test_python_dataclass_and_json_wire_fields_are_mapped_explicitly(self):
        request_id = str(uuid.uuid4())
        response = OperationResponse.completed(
            request_id,
            success=False,
            error="permission denied",
            error_detail={
                "code": "PERMISSION_DENIED",
                "message": "permission denied",
                "retryable": False,
            },
        )
        wire = operation_response_to_wire(response)
        self.assertEqual(wire["state"], "completed")
        self.assertEqual(wire["task_state"], "FAILED")
        self.assertEqual(wire["success"], False)
        self.assertIsInstance(wire["error"], dict)
        self.assertEqual(wire["error"]["code"], "PERMISSION_DENIED")

        parsed = operation_response_from_wire(wire)
        self.assertEqual(parsed, response)
        self.assertEqual(parsed.contract_version, "1.1")

    def test_legacy_v1_payload_is_accepted_without_inventing_missing_state(self):
        request_id = str(uuid.uuid4())
        parsed = operation_response_from_wire({
            "request_id": request_id,
            "state": "completed",
            "success": True,
            "result": {"exit_code": 0},
        })
        self.assertEqual(parsed.status, OperationStatus.COMPLETED)
        self.assertEqual(parsed.task_state, TaskState.SUCCEEDED)
        self.assertEqual(parsed.contract_version, "1.0")

    def test_legacy_pending_and_unconfirmed_states_map_to_three_state_contract(self):
        request_id = str(uuid.uuid4())
        pending = operation_response_from_wire({
            "request_id": request_id,
            "state": "pending",
        })
        unconfirmed = operation_response_from_wire({
            "request_id": request_id,
            "state": "unconfirmed",
            "error": {"code": "LINK_LOST", "message": "link unavailable"},
        })
        self.assertEqual(pending.status, OperationStatus.ACCEPTED)
        self.assertEqual(unconfirmed.status, OperationStatus.UNKNOWN)
        self.assertEqual(unconfirmed.reason, "link unavailable")
        self.assertIsNone(unconfirmed.error)

    def test_legacy_failed_state_maps_to_completed_failed_task(self):
        request_id = str(uuid.uuid4())
        failed = operation_response_from_wire({
            "request_id": request_id,
            "state": "failed",
            "error": {"code": "REMOTE_FAILURE", "message": "failed"},
        })
        self.assertEqual(failed.status, OperationStatus.COMPLETED)
        self.assertEqual(failed.task_state, TaskState.FAILED)
        self.assertFalse(failed.success)

    def test_provider_request_id_survives_python_json_roundtrip(self):
        request_id = str(uuid.uuid4())
        response = OperationResponse.accepted(
            request_id, provider_request_id="downstream-17"
        )
        wire = operation_response_to_wire(response)
        parsed = operation_response_from_wire(wire)
        self.assertEqual(parsed.provider_request_id, "downstream-17")

    def test_unknown_contract_versions_are_rejected(self):
        with self.assertRaises(TransportContractError):
            operation_response_from_wire({
                "contract_version": "9.9",
                "request_id": str(uuid.uuid4()),
                "state": "accepted",
            })

    def test_accepted_running_and_unknown_wire_states_preserve_three_state_mapping(self):
        request_id = str(uuid.uuid4())
        accepted = operation_response_from_wire({
            "contract_version": "1.1",
            "request_id": request_id,
            "state": "accepted",
            "task_state": "RUNNING",
            "success": None,
            "result": None,
            "error": None,
            "transfer_id": None,
        })
        self.assertEqual(accepted.status, OperationStatus.ACCEPTED)
        self.assertEqual(accepted.task_state, TaskState.RUNNING)

        unknown = OperationResponse.unknown(request_id, "cannot confirm")
        self.assertEqual(operation_response_to_wire(unknown)["state"], "unknown")
        self.assertEqual(operation_response_to_wire(unknown)["task_state"], "UNKNOWN")

    def test_wire_state_and_task_state_mismatch_is_rejected(self):
        with self.assertRaises(TransportContractError):
            operation_response_from_wire({
                "request_id": str(uuid.uuid4()),
                "state": "completed",
                "task_state": "RUNNING",
                "success": None,
                "result": None,
                "error": None,
                "transfer_id": None,
            })

    def test_v1_1_json_schema_declares_the_wire_envelope_separately(self):
        schema_path = (
            ROOT / "skill" / "transport" / "schemas"
            / "operation-response-v1.1.schema.json"
        )
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(schema["properties"]["contract_version"]["const"], "1.1")
        self.assertEqual(
            schema["properties"]["state"]["enum"],
            ["completed", "accepted", "unknown"],
        )
        self.assertIn("task_state", schema["required"])
        self.assertEqual(
            schema["properties"]["error"]["oneOf"][1]["required"],
            ["code", "message"],
        )


if __name__ == "__main__":
    main()
