# test_request_api_http.py
# -*- coding: utf-8 -*-
"""HTTP contract tests for the A-side correlated EDA and Shell endpoints."""
import json
import io
import sys
from contextlib import redirect_stdout
import os
import sqlite3
import tempfile
import threading
import time
import urllib.error
import urllib.request
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from agent_security import AgentSecurityStore
from http_api import AntigravityIPCServer
from protocol import FrameType
from request_tracker import RequestTracker
from tools import airbridge_agent_admin


class FakeWorker:
    def __init__(self):
        self.request_tracker = RequestTracker()
        self.connected = True
        self.auto_complete = True
        self.raise_on_send = False
        self.frames = []
        self.rfs_requests = []
        self.fs_requests = []
        self.rfs_responses = []
        self.shell_task_finished = True
        self.shell_task_missing = False
        self.peer_build_identity = None
        self.negotiate_calls = []

    def begin_session_negotiation(self, **kwargs):
        self.negotiate_calls.append(kwargs)
        return {
            "success": True,
            "state": "negotiating",
            "operation_id": "runtime-operation-test",
            "message_id": "runtime-message-test",
            "attached": False,
        }

    def is_serial_connected(self):
        return self.connected

    def send_fs_request_sync(self, req_dict, timeout=15.0):
        self.fs_requests.append(dict(req_dict))
        return {
            "req_id": req_dict.get("req_id", 1),
            "action": req_dict.get("action", ""),
            "success": True,
            "exists": True,
            "is_dir": False,
            "size": 5,
            "content": "hello",
        }

    def send_rfs_request_sync(self, request, timeout=15.0):
        self.rfs_requests.append(dict(request))
        request_id = request["request_id"]
        kind = "rfs." + request["rfs_action"]
        previous = self.request_tracker.get(request_id)
        if previous.get("state") == "not_found":
            self.request_tracker.register(request_id, kind)
        elif previous.get("state") == "unknown":
            if not self.request_tracker.retry_unknown(request_id, kind):
                return {
                    "request_id": request_id,
                    "request_state": "unknown",
                    "success": False,
                    "error": {"code": "REQUEST_RETRY_REJECTED"},
                }
        else:
            return previous.get("result") or {
                "request_id": request_id,
                "request_state": previous.get("state"),
                "success": False,
            }

        if self.rfs_responses:
            result = dict(self.rfs_responses.pop(0))
        else:
            result = {
                "request_id": request_id,
                "request_state": "completed",
                "success": True,
                "result": {"success": True, "exists": True},
            }
        error = result.get("error")
        if isinstance(error, dict) and error.get("code") == "REQUEST_ID_CONFLICT":
            tracker_state = "unknown"
        else:
            state = result.get("request_state", "unknown")
            tracker_state = (
                "completed" if state == "completed"
                else "accepted" if state in ("accepted", "running", "pending")
                else "failed" if state == "failed"
                else "unknown"
            )
        self.request_tracker.complete(request_id, result, state=tracker_state)
        return result

    def get_session_peer_status(self):
        return {
            "state": "negotiated",
            "features": ["handshake", "request.correlation", "request.deduplication", "shell.task.result-query"],
            "peer_build_identity": self.peer_build_identity,
        }

    def send_frame(self, frame_type, payload=b""):
        self.frames.append((frame_type, payload))
        if self.raise_on_send:
            raise OSError("serial write outcome is uncertain")
        if not self.auto_complete:
            return

        data = json.loads(payload.decode("utf-8"))
        request_id = data["request_id"]
        if frame_type == FrameType.EDA_TASK_SUBMIT:
            self.request_tracker.complete(
                request_id,
                {
                    "request_id": request_id,
                    "returncode": 0,
                    "output": "fake HTTP EDA result",
                },
            )
        elif frame_type == FrameType.SHELL_EXEC:
            result = {
                "request_id": request_id,
                "success": True,
                "task_id": "shell-http-test",
                "exit_code": 0,
                "stdout": "fake HTTP shell result",
                "stderr": "",
            }
            response_state = "completed"
            if data.get("async"):
                result.update({"status": "running", "async": True})
                response_state = "accepted"
            self.request_tracker.complete(
                request_id, result, state=response_state
            )
        elif frame_type == FrameType.SHELL_TASK_GET:
            if self.shell_task_missing:
                self.request_tracker.complete(
                    request_id,
                    {
                        "request_id": request_id,
                        "success": False,
                        "error": "任务不存在",
                        "request_state": "unknown",
                    },
                    state="unknown",
                )
                return
            finished = self.shell_task_finished
            result = {
                "request_id": request_id,
                "success": True,
                "task_id": data["task_id"],
                "finished": finished,
                "killed": False,
                "exit_code": 0 if finished else None,
                "stdout": "complete async shell output" if finished else "partial output",
                "stderr": "",
                "command": "Write-Output hello",
                "cwd": r"E:\\_airbridge_temp",
            }
            self.request_tracker.complete(
                request_id,
                result,
                state="completed" if finished else "accepted",
            )


class CorrelatedRequestHTTPTests(unittest.TestCase):
    def test_runtime_negotiate_endpoint_uses_async_pending_lifecycle(self):
        status, body = self._request_json(
            "POST", "/api/v1/runtime/negotiate"
        )
        self.assertEqual(status, 202, body)
        self.assertTrue(body["success"])
        self.assertEqual(
            self.worker.negotiate_calls,
            [{"waiter_expected": False}],
        )

    def test_capabilities_endpoint_exposes_peer_build_identity_read_only(self):
        identity = {
            "build_commit": "a" * 40,
            "build_version": "airbridge-v2.4",
            "build_timestamp": "2026-11-26T02:30:00Z",
            "build_platform": "windows-x64",
        }
        self.worker.peer_build_identity = identity
        status, body = self._request_json(
            "GET", "/api/v1/runtime/capabilities"
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["peer_build_identity"], identity)
        self.assertEqual(self.worker.frames, [])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.security = AgentSecurityStore(
            str(Path(self.temp.name) / "agent_security.sqlite3")
        )
        issued = self.security.issue_token(
            "test-agent",
            [
                "runtime.read",
                "runtime.manage",
                "runtime.message",
                "eda.versions.read",
                "eda.execute",
                "request.read",
                "shell.read",
                "shell.execute",
                "shell.manage",
                "filesystem.read",
                "filesystem.write",
            ],
        )
        self.token = issued["token"]
        self.worker = FakeWorker()
        self.server = AntigravityIPCServer(
            self.worker,
            port=0,
            security_store=self.security,
            allow_eda_execute=True,
        )
        self.server.start()
        self.base_url = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        self.security.close()
        self.temp.cleanup()

    def _request_json(self, method, path, payload=None, *, token="__default__", base_url=None):
        self.last_headers = {}
        body = (
            None
            if payload is None
            else json.dumps(payload).encode("utf-8")
        )
        headers = {"Content-Type": "application/json"}
        selected_token = self.token if token == "__default__" else token
        if selected_token:
            headers["Authorization"] = "Bearer " + selected_token
        request = urllib.request.Request(
            (base_url or self.base_url) + path,
            data=body,
            method=method,
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=3.0) as response:
                self.last_headers = dict(response.headers.items())
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            self.last_headers = dict(exc.headers.items())
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_artifact_staging_root_discovery_requires_directional_scope(self):
        from unittest.mock import Mock

        service = Mock()
        service.list_roots.side_effect = lambda direction: {
            "success": True,
            "direction": direction,
            "roots": [{"local_root_id": f"local-{direction}", "max_file_bytes": 4096}],
            "omitted_unsafe_root_count": 0,
        }
        upload_token = self.security.issue_token(
            "artifact-uploader", ["artifact.upload"]
        )["token"]
        download_token = self.security.issue_token(
            "artifact-downloader", ["artifact.download"]
        )["token"]
        rfs_only_token = self.security.issue_token(
            "rfs-only", ["fs.roots.read"]
        )["token"]

        with patch("artifact_staging.ArtifactStagingService", return_value=service):
            upload_status, upload = self._request_json(
                "GET", "/api/v1/artifact-staging/roots/upload",
                token=upload_token,
            )
            download_status, download = self._request_json(
                "GET", "/api/v1/artifact-staging/roots/download",
                token=download_token,
            )
            denied_status, denied = self._request_json(
                "GET", "/api/v1/artifact-staging/roots/upload",
                token=download_token,
            )
            unrelated_status, unrelated = self._request_json(
                "GET", "/api/v1/artifact-staging/roots/upload",
                token=rfs_only_token,
            )

        self.assertEqual(upload_status, 200, upload)
        self.assertEqual(download_status, 200, download)
        self.assertEqual(upload["direction"], "upload")
        self.assertEqual(download["direction"], "download")
        self.assertEqual(upload["roots"][0]["local_root_id"], "local-upload")
        self.assertEqual(download["roots"][0]["local_root_id"], "local-download")
        self.assertNotIn("path", upload["roots"][0])
        self.assertNotIn("path", download["roots"][0])
        self.assertEqual(denied_status, 403, denied)
        self.assertEqual(
            denied["error"]["required_scope"], "artifact.upload"
        )
        self.assertEqual(unrelated_status, 403, unrelated)
        self.assertEqual(
            unrelated["error"]["required_scope"], "artifact.upload"
        )
        self.assertEqual(
            service.list_roots.call_args_list,
            [unittest.mock.call("upload"), unittest.mock.call("download")],
        )

    def test_artifact_staging_errors_never_disclose_configured_paths(self):
        from artifact_staging import ArtifactStagingError

        token = self.security.issue_token(
            "artifact-error-reader", ["artifact.upload"]
        )["token"]
        with patch(
            "artifact_staging.ArtifactStagingService",
            side_effect=ArtifactStagingError(
                "STAGING_ROOT_PATH_INVALID",
                r"C:\Users\owner\AppData\Local\AirBridge\secret",
            ),
        ):
            status, body = self._request_json(
                "GET",
                "/api/v1/artifact-staging/roots/upload",
                token=token,
            )
        self.assertEqual(status, 503, body)
        self.assertEqual(body["error"]["code"], "STAGING_ROOT_PATH_INVALID")
        self.assertNotIn("C:", str(body))
        self.assertNotIn("secret", str(body))

    def test_rfs_read_and_write_actions_require_separate_scopes(self):
        read_token = self.security.issue_token(
            "rfs-reader",
            ["filesystem.read"],
        )
        write_token = self.security.issue_token(
            "rfs-writer",
            ["filesystem.write"],
        )

        read_status, read_result = self._request_json(
            "POST",
            "/api/v1/fs/read",
            {"path": r"E:\_airbridge_temp\probe.txt"},
            token=read_token["token"],
        )
        self.assertEqual(read_status, 200, read_result)
        self.assertTrue(read_result["success"])

        read_denied_status, read_denied = self._request_json(
            "POST",
            "/api/v1/fs/write",
            {
                "path": r"E:\_airbridge_temp\probe.txt",
                "content": "should not write",
            },
            token=read_token["token"],
        )
        self.assertEqual(read_denied_status, 403, read_denied)
        self.assertEqual(
            read_denied["error"]["required_scope"],
            "filesystem.write",
        )

        write_denied_status, write_denied = self._request_json(
            "POST",
            "/api/v1/fs/read",
            {"path": r"E:\_airbridge_temp\probe.txt"},
            token=write_token["token"],
        )
        self.assertEqual(write_denied_status, 403, write_denied)
        self.assertEqual(
            write_denied["error"]["required_scope"],
            "filesystem.read",
        )

        write_status, write_result = self._request_json(
            "POST",
            "/api/v1/fs/write",
            {
                "path": r"E:\_airbridge_temp\probe.txt",
                "content": "write allowed",
            },
            token=write_token["token"],
        )
        self.assertEqual(write_status, 200, write_result)

    def test_eda_post_returns_correlated_structured_result(self):
        status, body = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts hello", "hint": "ci.tcl", "timeout": 5},
        )

        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "completed")
        self.assertEqual(body["kind"], "eda.execute")
        self.assertEqual(body["result"]["returncode"], 0)
        self.assertEqual(body["result"]["output"], "fake HTTP EDA result")
        sent_frame = self.worker.frames[-1]
        self.assertEqual(sent_frame[0], FrameType.EDA_TASK_SUBMIT)
        submitted = json.loads(sent_frame[1].decode("utf-8"))
        self.assertEqual(submitted["request_id"], body["request_id"])

    def test_http_wait_timeout_returns_202_and_result_can_be_polled(self):
        self.worker.auto_complete = False
        status, pending = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {
                "script": "puts hello",
                "timeout": 30,
                "wait_timeout_ms": 0,
            },
        )

        self.assertEqual(status, 202, pending)
        self.assertEqual(pending["state"], "pending")
        request_id = pending["request_id"]

        self.assertTrue(
            self.worker.request_tracker.complete(
                request_id,
                {"request_id": request_id, "returncode": 0, "output": "late result"},
            )
        )
        poll_status, result = self._request_json(
            "GET", f"/api/v1/requests/{request_id}"
        )
        self.assertEqual(poll_status, 200, result)
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["result"]["output"], "late result")

    def test_shell_post_returns_correlated_structured_result(self):
        status, body = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Write-Output hello",
                "shell": "powershell",
                "timeout": 5,
                "async": False,
            },
        )

        self.assertEqual(status, 200, body)
        self.assertEqual(body["state"], "completed")
        self.assertEqual(body["kind"], "shell.exec")
        self.assertEqual(body["result"]["task_id"], "shell-http-test")
        self.assertEqual(body["result"]["stdout"], "fake HTTP shell result")
        sent_frame = self.worker.frames[-1]
        self.assertEqual(sent_frame[0], FrameType.SHELL_EXEC)
        submitted = json.loads(sent_frame[1].decode("utf-8"))
        self.assertEqual(submitted["request_id"], body["request_id"])

    def test_uncertain_shell_serial_send_is_unknown_and_request_can_be_polled(self):
        self.worker.raise_on_send = True
        status, body = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Write-Output uncertain",
                "timeout": 5,
                "async": False,
            },
        )

        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "unknown")
        self.assertEqual(
            body["error"]["code"], "SHELL_FRAME_SUBMISSION_UNCONFIRMED"
        )
        self.assertIn("Query this request_id", body["error"]["next_step"])
        request_id = body["request_id"]
        self.assertEqual(len(self.worker.frames), 1)
        self.assertEqual(
            self.worker.request_tracker._records[request_id]["state"], "unknown"
        )

        poll_status, polled = self._request_json(
            "GET", f"/api/v1/requests/{request_id}"
        )
        self.assertEqual(poll_status, 503, polled)
        self.assertEqual(polled["state"], "unknown")
        self.assertEqual(len(self.worker.frames), 1)

        audit = next(
            (
                record
                for record in self.security.list_audit(limit=20)
                if record["path"] == "/api/v1/shell/exec"
                and record["reason_code"] == "SHELL_FRAME_SUBMISSION_UNCONFIRMED"
            ),
            None,
        )
        self.assertIsNotNone(audit)

    def test_async_shell_returns_acceptance_not_false_completion(self):
        status, body = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Write-Output hello",
                "timeout": 5,
                "async": True,
            },
        )

        self.assertEqual(status, 202, body)
        self.assertEqual(body["state"], "accepted")
        self.assertEqual(body["result"]["status"], "running")

        poll_status, polled = self._request_json(
            "GET", f"/api/v1/requests/{body['request_id']}"
        )
        self.assertEqual(poll_status, 202, polled)
        self.assertEqual(polled["state"], "accepted")
        self.assertEqual(polled["result"]["status"], "running")

    def test_async_shell_task_result_can_be_queried_by_original_request_id(self):
        submit_status, accepted = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Write-Output hello",
                "timeout": 30,
                "async": True,
            },
        )
        self.assertEqual(submit_status, 202, accepted)
        self.assertEqual(accepted["state"], "accepted")
        original_request_id = accepted["request_id"]

        query_status, task = self._request_json(
            "GET",
            f"/api/v1/shell/tasks/by-request/{original_request_id}",
        )
        self.assertEqual(query_status, 200, task)
        self.assertEqual(task["request_id"], original_request_id)
        self.assertEqual(task["state"], "completed")
        self.assertEqual(task["result"]["task_id"], "shell-http-test")
        self.assertEqual(task["result"]["stdout"], "complete async shell output")

        sent_type, sent_payload = self.worker.frames[-1]
        self.assertEqual(sent_type, FrameType.SHELL_TASK_GET)
        query = json.loads(sent_payload.decode("utf-8"))
        self.assertEqual(query["task_id"], "shell-http-test")
        self.assertEqual(query["request_id"], task["query_request_id"])

        query_poll_status, query_poll = self._request_json(
            "GET", f"/api/v1/requests/{task['query_request_id']}"
        )
        self.assertEqual(query_poll_status, 200, query_poll)
        self.assertEqual(query_poll["kind"], "shell.task.get")
        self.assertTrue(query_poll["result"]["finished"])

    def test_async_shell_task_query_reports_missing_task_as_unknown(self):
        submit_status, accepted = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Write-Output hello",
                "timeout": 30,
                "async": True,
            },
        )
        self.assertEqual(submit_status, 202, accepted)
        self.worker.shell_task_missing = True

        query_status, task = self._request_json(
            "GET",
            f"/api/v1/shell/tasks/by-request/{accepted['request_id']}",
        )
        self.assertEqual(query_status, 503, task)
        self.assertEqual(task["state"], "unknown")
        self.assertEqual(task["result"]["request_state"], "unknown")

    def test_async_shell_task_query_reports_running_state(self):
        self.worker.shell_task_finished = False
        submit_status, accepted = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Start-LongRunningTask",
                "timeout": 120,
                "async": True,
            },
        )
        self.assertEqual(submit_status, 202, accepted)

        query_status, task = self._request_json(
            "GET",
            f"/api/v1/shell/tasks/by-request/{accepted['request_id']}",
        )
        self.assertEqual(query_status, 202, task)
        self.assertEqual(task["state"], "accepted")
        self.assertFalse(task["result"]["finished"])

    def test_async_shell_task_query_is_restricted_to_request_owner(self):
        submit_status, accepted = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Write-Output private",
                "timeout": 30,
                "async": True,
            },
        )
        self.assertEqual(submit_status, 202, accepted)
        other = self.security.issue_token(
            "other-agent",
            ["shell.read", "request.read"],
        )

        query_status, result = self._request_json(
            "GET",
            f"/api/v1/shell/tasks/by-request/{accepted['request_id']}",
            token=other["token"],
        )
        self.assertEqual(query_status, 404, result)
        self.assertEqual(result["state"], "not_found")
        self.assertEqual(self.worker.frames[-1][0], FrameType.SHELL_EXEC)

    def test_async_shell_task_query_requires_peer_capability(self):
        submit_status, accepted = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "command": "Write-Output hello",
                "timeout": 30,
                "async": True,
            },
        )
        self.assertEqual(submit_status, 202, accepted)
        self.worker.get_session_peer_status = lambda: {
            "state": "negotiated",
            "features": ["handshake", "request.correlation", "request.deduplication"],
        }

        query_status, result = self._request_json(
            "GET",
            f"/api/v1/shell/tasks/by-request/{accepted['request_id']}",
        )
        self.assertEqual(query_status, 503, result)
        self.assertEqual(result["state"], "unsupported")
        self.assertEqual(self.worker.frames[-1][0], FrameType.SHELL_EXEC)

    def test_caller_supplied_request_id_is_honored_and_not_submitted_twice(self):
        request_id = str(uuid.uuid4())
        payload = {
            "request_id": request_id,
            "script": "puts hello",
            "hint": "retry-safe.tcl",
            "timeout": 5,
        }

        first_status, first = self._request_json(
            "POST", "/api/v1/eda/execute", payload
        )
        self.assertEqual(first_status, 200, first)
        self.assertEqual(first["request_id"], request_id)
        self.assertEqual(len(self.worker.frames), 1)

        retry_status, retry = self._request_json(
            "POST", "/api/v1/eda/execute", payload
        )
        self.assertEqual(retry_status, 409, retry)
        self.assertEqual(retry["state"], "already_registered")
        self.assertEqual(retry["request_id"], request_id)
        self.assertEqual(len(self.worker.frames), 1)

        poll_status, polled = self._request_json(
            "GET", f"/api/v1/requests/{request_id}"
        )
        self.assertEqual(poll_status, 200, polled)
        self.assertEqual(polled["state"], "completed")

    def test_unknown_eda_request_id_cannot_be_resubmitted_after_tracker_eviction(self):
        self.worker.raise_on_send = True
        request_id = str(uuid.uuid4())
        first_status, first = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"request_id": request_id, "script": "puts uncertain"},
        )
        self.assertEqual(first_status, 503, first)
        self.assertEqual(first["state"], "unknown")
        self.assertEqual(first["request_id"], request_id)
        self.assertEqual(len(self.worker.frames), 1)
        self.assertEqual(self.security.active_execution_count("test-agent"), 1)

        # Even after the in-memory UNKNOWN record is evicted, the permanent
        # request owner prevents the same Agent from replaying this operation.
        self.worker.request_tracker._records.pop(request_id)
        self.security._conn.execute(
            "UPDATE agent_request_owners SET created_at = 0 WHERE request_id = ?",
            (request_id,),
        )
        retry_status, retry = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"request_id": request_id, "script": "puts must-not-replay"},
        )
        self.assertEqual(retry_status, 409, retry)
        self.assertEqual(retry["state"], "already_registered")
        self.assertEqual(retry["request_id"], request_id)
        self.assertEqual(len(self.worker.frames), 1)
        self.assertEqual(self.security.active_execution_count("test-agent"), 1)

        denial = next(
            record
            for record in self.security.list_audit(agent_id="test-agent", limit=20)
            if record["path"] == "/api/v1/eda/execute"
            and record["http_status"] == 409
            and record["request_id"] == request_id
        )
        self.assertEqual(denial["decision"], "denied")
        self.assertEqual(denial["reason_code"], "REQUEST_ID_ALREADY_OWNED")

    def test_foreign_agent_cannot_reuse_eda_request_id_after_tracker_eviction(self):
        self.worker.auto_complete = False
        request_id = str(uuid.uuid4())
        first_status, first = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {
                "request_id": request_id,
                "script": "puts owner-only",
                "wait_timeout_ms": 0,
            },
        )
        self.assertEqual(first_status, 202, first)
        self.assertEqual(first["request_id"], request_id)
        self.assertEqual(self.security.active_execution_count("test-agent"), 1)

        # Simulate the 15-minute in-memory RequestTracker eviction and an owner
        # record older than the former 30-minute ownership retention window.
        self.worker.request_tracker._records.pop(request_id)
        self.security._conn.execute(
            "UPDATE agent_request_owners SET created_at = 0 WHERE request_id = ?",
            (request_id,),
        )
        foreign = self.security.issue_token(
            "foreign-eda-agent", ["eda.execute", "request.read"]
        )

        retry_status, retry = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {
                "request_id": request_id,
                "script": "puts must-not-run",
                "wait_timeout_ms": 0,
            },
            token=foreign["token"],
        )
        self.assertEqual(retry_status, 409, retry)
        self.assertEqual(retry["state"], "already_registered")
        self.assertEqual(retry["request_id"], request_id)
        self.assertEqual(len(self.worker.frames), 1)
        self.assertEqual(self.security.active_execution_count("test-agent"), 1)
        self.assertEqual(
            self.security.active_execution_count("foreign-eda-agent"), 0
        )

        denial = next(
            record
            for record in self.security.list_audit(
                agent_id="foreign-eda-agent", limit=20
            )
            if record["path"] == "/api/v1/eda/execute"
            and record["http_status"] == 409
            and record["request_id"] == request_id
        )
        self.assertEqual(denial["decision"], "denied")
        self.assertEqual(denial["reason_code"], "REQUEST_ID_ALREADY_OWNED")

    def test_foreign_agent_cannot_reuse_shell_request_id_after_tracker_eviction(self):
        self.worker.auto_complete = False
        request_id = str(uuid.uuid4())
        first_status, first = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "request_id": request_id,
                "command": "Write-Output owner-only",
                "timeout": 30,
                "async": True,
                "wait_timeout_ms": 0,
            },
        )
        self.assertEqual(first_status, 202, first)
        self.assertEqual(first["request_id"], request_id)

        # The durable owner must outlive both the in-memory result and the old
        # 30-minute owner TTL, independently of the peer's 24-hour dedup cache.
        self.worker.request_tracker._records.pop(request_id)
        self.security._conn.execute(
            "UPDATE agent_request_owners SET created_at = 0 WHERE request_id = ?",
            (request_id,),
        )
        foreign = self.security.issue_token(
            "foreign-shell-agent", ["shell.execute", "shell.read", "request.read"]
        )

        retry_status, retry = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "request_id": request_id,
                "command": "Write-Output must-not-run",
                "timeout": 30,
                "async": True,
                "wait_timeout_ms": 0,
            },
            token=foreign["token"],
        )
        self.assertEqual(retry_status, 409, retry)
        self.assertEqual(retry["state"], "already_registered")
        self.assertEqual(retry["request_id"], request_id)
        self.assertEqual(len(self.worker.frames), 1)
        self.assertEqual(self.worker.frames[0][0], FrameType.SHELL_EXEC)

        query_status, hidden = self._request_json(
            "GET",
            f"/api/v1/shell/tasks/by-request/{request_id}",
            token=foreign["token"],
        )
        self.assertEqual(query_status, 404, hidden)
        self.assertEqual(hidden["state"], "not_found")

        denial = next(
            record
            for record in self.security.list_audit(
                agent_id="foreign-shell-agent", limit=20
            )
            if record["path"] == "/api/v1/shell/exec"
            and record["http_status"] == 409
            and record["request_id"] == request_id
        )
        self.assertEqual(denial["decision"], "denied")
        self.assertEqual(denial["reason_code"], "REQUEST_ID_ALREADY_OWNED")

    def test_peer_with_correlation_but_without_deduplication_is_rejected(self):
        self.worker.get_session_peer_status = lambda: {
            "state": "negotiated",
            "features": ["handshake", "request.correlation"],
        }
        status, body = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts hello"},
        )

        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_submitted")
        self.assertIn("request.deduplication", body["error"])
        self.assertEqual(len(self.worker.frames), 0)
        self.assertEqual(len(self.worker.request_tracker._records), 0)

    def test_disconnected_link_rejects_without_registering_request(self):
        self.worker.connected = False
        status, body = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts hello"},
        )

        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_submitted")
        self.assertEqual(len(self.worker.request_tracker._records), 0)
        self.assertEqual(len(self.worker.frames), 0)

    def test_peer_without_result_correlation_is_rejected_before_submission(self):
        self.worker.get_session_peer_status = lambda: {
            "state": "negotiated",
            "features": ["handshake"],
        }
        status, body = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts hello"},
        )

        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_submitted")
        self.assertIn("request.correlation", body["error"])
        self.assertEqual(len(self.worker.frames), 0)
        self.assertEqual(len(self.worker.request_tracker._records), 0)

    def test_invalid_shell_timeout_is_rejected_before_frame_submission(self):
        status, body = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {"command": "Write-Output hello", "timeout": "bad"},
        )

        self.assertEqual(status, 400, body)
        self.assertEqual(body["state"], "not_submitted")
        self.assertEqual(len(self.worker.frames), 0)
        self.assertEqual(len(self.worker.request_tracker._records), 0)



    def test_api_rejects_missing_bearer_before_any_operation(self):
        status, body = self._request_json(
            "GET", "/api/v1/runtime/capabilities", token=""
        )
        self.assertEqual(status, 401, body)
        self.assertEqual(body["error"]["code"], "INVALID_AGENT_TOKEN")
        self.assertEqual(self.worker.frames, [])


    def test_stop_does_not_close_injected_security_store(self):
        self.server.stop()
        issued = self.security.issue_token("store-owner-check", ["runtime.read"])
        self.assertTrue(issued["token_id"])

    def test_stop_closes_server_owned_security_store(self):
        db_path = str(Path(self.temp.name) / "server-owned.sqlite3")
        with patch.dict(os.environ, {"AIRBRIDGE_AGENT_SECURITY_DB": db_path}):
            server = AntigravityIPCServer(FakeWorker(), port=0)
            owned_store = server.security_store
            server.start()
            server.stop()
        with self.assertRaises(sqlite3.ProgrammingError):
            owned_store.list_tokens()

    def test_read_only_agent_cannot_submit_eda_execution(self):
        read_only = self.security.issue_token(
            "readonly-agent",
            ["runtime.read", "eda.versions.read", "request.read"],
        )
        status, body = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts should_not_run"},
            token=read_only["token"],
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["code"], "AGENT_SCOPE_DENIED")
        self.assertEqual(self.worker.frames, [])

        denial = next(
            (
                record
                for record in self.security.list_audit(limit=20)
                if record["path"] == "/api/v1/eda/execute"
                and record["reason_code"] == "AGENT_SCOPE_DENIED"
            ),
            None,
        )
        self.assertIsNotNone(denial)
        self.assertEqual(denial["agent_id"], "readonly-agent")
        self.assertEqual(denial["token_id"], read_only["token_id"])
        self.assertEqual(denial["http_status"], 403)

    def test_server_eda_kill_switch_blocks_scoped_agent_by_default(self):
        with patch.dict(os.environ, {"AIRBRIDGE_ALLOW_EDA_EXECUTE": "0"}):
            blocked = AntigravityIPCServer(
                self.worker,
                port=0,
                security_store=self.security,
            )
        self.assertFalse(blocked.allow_eda_execute)
        blocked.start()
        try:
            frame_count = len(self.worker.frames)
            status, body = self._request_json(
                "POST",
                "/api/v1/eda/execute",
                {"script": "puts must_not_run"},
                base_url=f"http://127.0.0.1:{blocked.port}",
            )
        finally:
            blocked.stop()

        self.assertEqual(status, 403, body)
        self.assertEqual(body["state"], "disabled")
        self.assertEqual(
            body["error"]["code"], "EDA_EXECUTION_DISABLED_SERVER"
        )
        self.assertEqual(len(self.worker.frames), frame_count)
        denial = next(
            (
                record
                for record in self.security.list_audit(limit=20)
                if record["path"] == "/api/v1/eda/execute"
                and record["reason_code"] == "EDA_EXECUTION_DISABLED_SERVER"
            ),
            None,
        )
        self.assertIsNotNone(denial)
        self.assertEqual(denial["agent_id"], "test-agent")
        self.assertEqual(denial["http_status"], 403)

    def test_scope_denial_precedes_body_read(self):
        read_only = self.security.issue_token(
            "scope-order-agent",
            ["runtime.read", "eda.versions.read", "request.read"],
        )
        blocked = AntigravityIPCServer(
            self.worker,
            port=0,
            security_store=self.security,
        )
        blocked.start()
        try:
            status, body = self._request_json(
                "POST",
                "/api/v1/eda/execute",
                {"script": "puts scope-order-must-not-run"},
                token=read_only["token"],
                base_url=f"http://127.0.0.1:{blocked.port}",
            )
            self.assertEqual(status, 403, body)
            self.assertEqual(body["error"]["code"], "AGENT_SCOPE_DENIED")
            self.assertEqual(body["error"]["required_scope"], "eda.execute")
            self.assertEqual(self.worker.frames, [])
            self.assertEqual(self.worker.request_tracker._records, {})

            denial = next(
                (
                    record
                    for record in self.security.list_audit(limit=20)
                    if record["agent_id"] == "scope-order-agent"
                    and record["path"] == "/api/v1/eda/execute"
                    and record["reason_code"] == "AGENT_SCOPE_DENIED"
                ),
                None,
            )
            self.assertIsNotNone(denial)
            self.assertEqual(denial["decision"], "denied")
            self.assertEqual(denial["http_status"], 403)
            # The handler rejects in _authorize_api before do_POST reads the body.
            self.assertIsNone(denial["payload_bytes"])
            self.assertIsNone(denial["payload_sha256"])
        finally:
            blocked.stop()

    def test_request_status_is_not_visible_to_another_agent(self):
        self.worker.auto_complete = False
        status, pending = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts pending", "wait_timeout_ms": 0},
        )
        self.assertEqual(status, 202, pending)
        request_id = pending["request_id"]

        other = self.security.issue_token("other-agent", ["request.read"])
        other_status, hidden = self._request_json(
            "GET",
            f"/api/v1/requests/{request_id}",
            token=other["token"],
        )
        self.assertEqual(other_status, 404, hidden)
        self.assertEqual(hidden["state"], "not_found")

        owner_status, visible = self._request_json(
            "GET", f"/api/v1/requests/{request_id}"
        )
        self.assertEqual(owner_status, 202, visible)
        self.assertEqual(visible["state"], "pending")

    def test_foreign_and_unknown_request_ids_have_same_404_audit(self):
        # Seed an inert request directly into the temporary stores. This tests
        # ownership enforcement without granting shell.execute / eda.execute
        # or submitting any frame to the Runtime.
        owner = self.security.issue_token("request-owner", ["request.read"])
        other = self.security.issue_token("request-reader", ["request.read"])
        request_id = str(uuid.uuid4())
        unknown_id = str(uuid.uuid4())

        self.security.bind_request_owner(request_id, "request-owner")
        self.worker.request_tracker.register(request_id, "synthetic.read-only")
        self.worker.request_tracker.complete(
            request_id,
            {"marker": "owner-visible-only"},
        )

        owner_status, visible = self._request_json(
            "GET",
            f"/api/v1/requests/{request_id}",
            token=owner["token"],
        )
        self.assertEqual(owner_status, 200, visible)
        self.assertEqual(visible["result"]["marker"], "owner-visible-only")

        foreign_status, foreign = self._request_json(
            "GET",
            f"/api/v1/requests/{request_id}",
            token=other["token"],
        )
        unknown_status, unknown = self._request_json(
            "GET",
            f"/api/v1/requests/{unknown_id}",
            token=other["token"],
        )

        self.assertEqual(foreign_status, 404, foreign)
        self.assertEqual(unknown_status, 404, unknown)
        self.assertEqual(foreign["state"], "not_found")
        self.assertEqual(unknown["state"], "not_found")
        self.assertEqual(foreign["error"], "request_id is unknown or expired")
        self.assertEqual(foreign["error"], unknown["error"])
        self.assertEqual(foreign["request_id"], request_id)
        self.assertEqual(unknown["request_id"], unknown_id)
        self.assertNotIn("result", foreign)
        self.assertNotIn("owner-visible-only", str(foreign))
        self.assertEqual(self.worker.frames, [])

        denied = [
            record
            for record in self.security.list_audit(agent_id="request-reader", limit=20)
            if record["path"].startswith("/api/v1/requests/")
        ]
        by_request_id = {record["request_id"]: record for record in denied}
        self.assertEqual(set(by_request_id), {request_id, unknown_id})
        for denied_id in (request_id, unknown_id):
            record = by_request_id[denied_id]
            self.assertEqual(record["decision"], "denied")
            self.assertEqual(record["http_status"], 404)
            self.assertEqual(
                record["reason_code"], "REQUEST_NOT_FOUND_OR_NOT_OWNED"
            )
            self.assertIsNone(record["payload_bytes"])
            self.assertIsNone(record["payload_sha256"])

    def test_revoked_token_is_rejected_by_existing_http_server(self):
        issued = self.security.issue_token(
            "revocation-live-http",
            ["runtime.read"],
        )

        first_status, first = self._request_json(
            "GET",
            "/api/v1/runtime/capabilities",
            token=issued["token"],
        )
        self.assertEqual(first_status, 200, first)
        self.assertEqual(first["state"], "negotiated")

        self.assertTrue(self.security.revoke_token(issued["token_id"]))

        second_status, second = self._request_json(
            "GET",
            "/api/v1/runtime/capabilities",
            token=issued["token"],
        )
        self.assertEqual(second_status, 401, second)
        self.assertEqual(second["error"]["code"], "INVALID_AGENT_TOKEN")
        self.assertEqual(self.worker.frames, [])

        audit = self.security.list_audit(
            agent_id="revocation-live-http",
            limit=10,
        )
        self.assertTrue(
            any(
                record["decision"] == "revoked"
                and record["reason_code"] == "AGENT_TOKEN_REVOKED"
                and record["http_status"] == 200
                for record in audit
            )
        )

    def test_authorization_attempts_are_audited_without_script_body(self):
        status, _ = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "secret-script-text"},
            token="",
        )
        self.assertEqual(status, 401)
        records = self.security.list_audit(limit=10)
        self.assertTrue(records)
        self.assertEqual(records[0]["decision"], "denied")
        self.assertNotIn("secret-script-text", str(records))

    def test_read_rate_limit_returns_429_and_retry_after_header(self):
        limited = AntigravityIPCServer(
            self.worker,
            port=0,
            security_store=self.security,
            read_requests_per_minute=1,
        )
        limited.start()
        try:
            base = f"http://127.0.0.1:{limited.port}"
            first_status, _ = self._request_json(
                "GET", "/api/v1/runtime/capabilities", base_url=base
            )
            second_status, second = self._request_json(
                "GET", "/api/v1/runtime/capabilities", base_url=base
            )
            self.assertEqual(first_status, 200)
            self.assertEqual(second_status, 429, second)
            self.assertEqual(second["error"]["code"], "AGENT_RATE_LIMITED")
            self.assertIn("Retry-After", self.last_headers)
        finally:
            limited.stop()

    def test_per_agent_inflight_eda_limit_rejects_second_pending_request(self):
        self.worker.auto_complete = False
        limited = AntigravityIPCServer(
            self.worker,
            port=0,
            security_store=self.security,
            allow_eda_execute=True,
            max_pending_eda_per_agent=1,
        )
        limited.start()
        try:
            base = f"http://127.0.0.1:{limited.port}"
            first_status, first = self._request_json(
                "POST",
                "/api/v1/eda/execute",
                {"script": "puts first", "wait_timeout_ms": 0},
                base_url=base,
            )
            self.assertEqual(first_status, 202, first)
            frame_count = len(self.worker.frames)
            second_status, second = self._request_json(
                "POST",
                "/api/v1/eda/execute",
                {"script": "puts second", "wait_timeout_ms": 0},
                base_url=base,
            )
            self.assertEqual(second_status, 429, second)
            self.assertEqual(
                second["error"]["code"], "AGENT_EXECUTION_IN_FLIGHT_LIMIT"
            )
            self.assertNotIn("request_id", second)
            self.assertEqual(len(self.worker.frames), frame_count)
        finally:
            limited.stop()

    def test_audit_admission_failure_fails_closed_before_runtime_access(self):
        original = self.security.audit_request

        def fail_audit(**_kwargs):
            raise OSError("simulated audit database failure")

        self.security.audit_request = fail_audit
        try:
            status, body = self._request_json(
                "GET", "/api/v1/runtime/capabilities"
            )
            self.assertEqual(status, 503, body)
            self.assertEqual(body["error"]["code"], "AGENT_AUDIT_UNAVAILABLE")
            self.assertEqual(self.worker.frames, [])
        finally:
            self.security.audit_request = original

    def test_audit_finalization_failure_never_returns_success_after_dispatch(self):
        original = self.security.audit_request
        request_id = str(uuid.uuid4())

        def fail_finalization(**kwargs):
            if kwargs.get("decision") == "admitted":
                return original(**kwargs)
            raise OSError("simulated final audit write failure")

        self.security.audit_request = fail_finalization
        try:
            status, body = self._request_json(
                "POST",
                "/api/v1/eda/execute",
                {"request_id": request_id, "script": "puts audit-finalization"},
            )
        finally:
            self.security.audit_request = original

        self.assertEqual(status, 503, body)
        self.assertEqual(body["error"]["code"], "AGENT_AUDIT_FINALIZATION_FAILED")
        self.assertEqual(body["state"], "unknown")
        self.assertEqual(body["request_id"], request_id)
        self.assertEqual(len(self.worker.frames), 1)

        poll_status, poll = self._request_json(
            "GET", f"/api/v1/requests/{request_id}"
        )
        self.assertEqual(poll_status, 200, poll)
        self.assertEqual(poll["state"], "completed")

    def test_stop_bounds_inflight_handlers_and_preserves_owned_store_until_drain(self):
        entered = threading.Event()
        release = threading.Event()

        class BlockingWorker(FakeWorker):
            def get_session_peer_status(self):
                entered.set()
                release.wait(timeout=5.0)
                return super().get_session_peer_status()

        db_path = str(Path(self.temp.name) / "owned-shutdown.sqlite3")
        with patch.dict(os.environ, {"AIRBRIDGE_AGENT_SECURITY_DB": db_path}):
            server = AntigravityIPCServer(BlockingWorker(), port=0)
        owned_store = server.security_store
        issued = owned_store.issue_token("shutdown-agent", ["runtime.read"])
        server._shutdown_timeout_seconds = 0.1
        server.start()

        request_result = []

        def send_request():
            request = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/v1/runtime/capabilities",
                headers={"Authorization": "Bearer " + issued["token"]},
                method="GET",
            )
            try:
                with urllib.request.urlopen(request, timeout=4.0) as response:
                    request_result.append((response.status, response.read()))
            except Exception as exc:
                request_result.append(exc)

        client = threading.Thread(target=send_request, daemon=True)
        client.start()
        try:
            self.assertTrue(entered.wait(timeout=2.0), "handler did not enter the blocking worker")
            started = time.monotonic()
            with self.assertRaisesRegex(RuntimeError, "in-flight HTTP handler"):
                server.stop()
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertTrue(server._shutting_down, "shutdown admission gate must never roll back")
            self.assertIsNotNone(server.security_store)
            self.assertEqual(len(owned_store.list_tokens("shutdown-agent")), 1)

            # The listener remains alive while the admitted Handler drains, but
            # its admission gate rejects new connections instead of reopening.
            follow_up = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/v1/runtime/capabilities",
                headers={"Authorization": "Bearer " + issued["token"]},
                method="GET",
            )
            with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
                urllib.request.urlopen(follow_up, timeout=2.0)

            release.set()
            client.join(timeout=3.0)
            self.assertFalse(client.is_alive(), "HTTP client did not finish after handler release")
            result = server.wait_for_shutdown(timeout=3.0)
            self.assertTrue(result["stopped"], result)
            self.assertTrue(server._shutting_down)
            self.assertIsNone(server._server)
            self.assertIsNone(server.security_store)
            with self.assertRaises(sqlite3.ProgrammingError):
                owned_store.list_tokens("shutdown-agent")

            # Compatibility stop is idempotent after wait_for_shutdown completed.
            server.stop()
        finally:
            release.set()
            client.join(timeout=3.0)
            if server.security_store is not None:
                server.wait_for_shutdown(timeout=3.0)
    def test_legacy_eda_execute_alias_requires_authentication(self):
        status, body = self._request_json(
            "POST",
            "/api/eda/exec",
            {"script": "puts must_not_run"},
            token="",
        )
        self.assertEqual(status, 401, body)
        self.assertEqual(body["error"]["code"], "INVALID_AGENT_TOKEN")
        self.assertEqual(self.worker.frames, [])

    def test_unclassified_api_route_requires_admin_scope(self):
        status, body = self._request_json(
            "GET", "/api/v1/future-sensitive-route"
        )
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"]["code"], "AGENT_SCOPE_DENIED")

    def test_uncertain_serial_send_is_unknown_and_keeps_inflight_reservation(self):
        self.worker.raise_on_send = True
        status, body = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts uncertain"},
        )
        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "unknown")
        self.assertEqual(
            body["error"]["code"], "EDA_FRAME_SUBMISSION_UNCONFIRMED"
        )
        request_id = body["request_id"]
        self.assertEqual(self.security.active_execution_count("test-agent"), 1)

        poll_status, polled = self._request_json(
            "GET", f"/api/v1/requests/{request_id}"
        )
        self.assertEqual(poll_status, 503, polled)
        self.assertEqual(polled["state"], "unknown")

        second_status, second = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts must_wait"},
        )
        self.assertEqual(second_status, 429, second)
        self.assertEqual(
            second["error"]["code"], "AGENT_EXECUTION_IN_FLIGHT_LIMIT"
        )
        self.assertEqual(len(self.worker.frames), 1)

    def test_eda_tracker_registration_failure_releases_owner_and_execution_slot(self):
        original_register = self.worker.request_tracker.register

        def fail_register(_request_id, _kind):
            raise RuntimeError("simulated tracker registration failure")

        self.worker.request_tracker.register = fail_register
        status, body = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"script": "puts must_not_run"},
        )

        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_submitted")
        self.assertEqual(len(self.worker.frames), 0)
        self.assertEqual(len(self.worker.request_tracker._records), 0)
        self.assertEqual(self.security.active_execution_count("test-agent"), 0)
        request_id = body["request_id"]
        principal = self.security.authenticate("Bearer " + self.token)
        self.assertFalse(self.security.can_read_request(request_id, principal))

        self.worker.request_tracker.register = original_register
        retry_status, retry = self._request_json(
            "POST",
            "/api/v1/eda/execute",
            {"request_id": request_id, "script": "puts retry"},
        )
        self.assertEqual(retry_status, 200, retry)
        self.assertEqual(retry["request_id"], request_id)
        self.assertEqual(retry["state"], "completed")
        self.assertEqual(len(self.worker.frames), 1)
        self.assertTrue(self.security.can_read_request(request_id, principal))

    def test_shell_tracker_registration_failure_releases_owner_without_unknown_state(self):
        original_register = self.worker.request_tracker.register

        def fail_register(_request_id, _kind):
            raise RuntimeError("simulated tracker registration failure")

        self.worker.request_tracker.register = fail_register
        status, body = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {"command": "Write-Output must_not_run", "timeout": 5},
        )

        self.assertEqual(status, 503, body)
        self.assertEqual(body["state"], "not_submitted")
        self.assertEqual(len(self.worker.frames), 0)
        self.assertEqual(len(self.worker.request_tracker._records), 0)
        request_id = body["request_id"]
        principal = self.security.authenticate("Bearer " + self.token)
        self.assertFalse(self.security.can_read_request(request_id, principal))
        self.assertFalse(
            any(
                record["path"] == "/api/v1/shell/exec"
                and record["reason_code"] == "SHELL_FRAME_SUBMISSION_UNCONFIRMED"
                for record in self.security.list_audit(limit=20)
            )
        )

        self.worker.request_tracker.register = original_register
        retry_status, retry = self._request_json(
            "POST",
            "/api/v1/shell/exec",
            {
                "request_id": request_id,
                "command": "Write-Output retry",
                "timeout": 5,
            },
        )
        self.assertEqual(retry_status, 200, retry)
        self.assertEqual(retry["request_id"], request_id)
        self.assertEqual(retry["state"], "completed")
        self.assertEqual(len(self.worker.frames), 1)
        self.assertTrue(self.security.can_read_request(request_id, principal))

    def test_root_aware_rfs_stat_uses_new_scope_and_separate_transport(self):
        issued = self.security.issue_token("rfs-reader", ["fs.read"])
        request_id = str(uuid.uuid4())
        status, body = self._request_json(
            "POST",
            "/api/v1/rfs/stat",
            {
                "request_id": request_id,
                "root_id": "workspace",
                "relative_path": "project/design.brd",
            },
            token=issued["token"],
        )
        self.assertEqual(status, 200, body)
        self.assertEqual(body["request_id"], request_id)
        self.assertEqual(self.worker.rfs_requests[0]["rfs_action"], "stat")
        self.assertEqual(self.worker.rfs_requests[0]["root_id"], "workspace")
        self.assertNotIn("path", self.worker.rfs_requests[0])
        self.assertEqual(self.worker.frames, [])

    def test_roots_discovery_and_rfs_read_have_distinct_scopes(self):
        roots_only = self.security.issue_token("roots-only", ["fs.roots.read"])
        read_only = self.security.issue_token("read-only", ["fs.read"])
        legacy = self.security.issue_token("legacy-fs", ["filesystem.read"])

        status, roots = self._request_json(
            "POST",
            "/api/v1/rfs/roots",
            {"request_id": str(uuid.uuid4())},
            token=roots_only["token"],
        )
        self.assertEqual(status, 200, roots)

        denied_status, denied = self._request_json(
            "POST",
            "/api/v1/rfs/roots",
            {"request_id": str(uuid.uuid4())},
            token=read_only["token"],
        )
        self.assertEqual(denied_status, 403, denied)
        self.assertEqual(denied["error"]["required_scope"], "fs.roots.read")

        legacy_status, legacy_denied = self._request_json(
            "POST",
            "/api/v1/rfs/stat",
            {
                "request_id": str(uuid.uuid4()),
                "root_id": "workspace",
                "relative_path": "board.brd",
            },
            token=legacy["token"],
        )
        self.assertEqual(legacy_status, 403, legacy_denied)
        self.assertEqual(legacy_denied["error"]["required_scope"], "fs.read")

    def test_rfs_list_default_parameters_have_stable_payload_identity(self):
        issued = self.security.issue_token("rfs-list-defaults", ["fs.read"])
        request_id = str(uuid.uuid4())

        first_status, first = self._request_json(
            "POST",
            "/api/v1/rfs/list",
            {
                "request_id": request_id,
                "root_id": "workspace",
                "relative_path": "project",
            },
            token=issued["token"],
        )
        self.assertEqual(first_status, 200, first)
        self.assertEqual(
            self.worker.rfs_requests[0],
            {
                "request_id": request_id,
                "rfs_action": "list",
                "root_id": "workspace",
                "relative_path": "project",
                "cursor": None,
                "limit": 100,
            },
        )

        second_status, second = self._request_json(
            "POST",
            "/api/v1/rfs/list",
            {
                "request_id": request_id,
                "root_id": "workspace",
                "relative_path": "project",
                "cursor": None,
                "limit": 100,
            },
            token=issued["token"],
        )
        self.assertEqual(second_status, 200, second)
        self.assertEqual(len(self.worker.rfs_requests), 1)

    def test_rfs_completed_uuid_rejects_different_operation_or_payload(self):
        issued = self.security.issue_token(
            "rfs-contract", ["fs.roots.read", "fs.read"]
        )
        request_id = str(uuid.uuid4())
        first_status, first = self._request_json(
            "POST",
            "/api/v1/rfs/roots",
            {"request_id": request_id},
            token=issued["token"],
        )
        self.assertEqual(first_status, 200, first)
        self.assertEqual(len(self.worker.rfs_requests), 1)

        changed_status, changed = self._request_json(
            "POST",
            "/api/v1/rfs/stat",
            {
                "request_id": request_id,
                "root_id": "workspace",
                "relative_path": "different.brd",
            },
            token=issued["token"],
        )
        self.assertEqual(changed_status, 409, changed)
        self.assertEqual(changed["error"]["code"], "REQUEST_ID_CONFLICT")
        self.assertEqual(changed["request_state"], "completed")
        self.assertEqual(len(self.worker.rfs_requests), 1)
        self.assertEqual(
            self.worker.request_tracker.get(request_id)["state"], "completed"
        )
        audit = self.security.list_audit(agent_id="rfs-contract", limit=20)
        conflict_audit = next(
            row for row in audit
            if row["request_id"] == request_id
            and row["path"] == "/api/v1/rfs/stat"
        )
        self.assertEqual(conflict_audit["decision"], "denied")
        self.assertEqual(conflict_audit["reason_code"], "RFS_REQUEST_ID_CONFLICT")
        self.assertEqual(conflict_audit["http_status"], 409)
        self.assertEqual(len(conflict_audit["payload_sha256"]), 64)
        self.assertGreater(conflict_audit["payload_bytes"], 0)

    def test_rfs_unknown_uuid_rejects_changed_payload_but_allows_original_replay(self):
        issued = self.security.issue_token(
            "rfs-unknown-contract", ["fs.roots.read", "fs.read"]
        )
        request_id = str(uuid.uuid4())
        self.worker.rfs_responses = [
            {
                "request_id": request_id,
                "request_state": "unknown",
                "success": False,
                "error": {"code": "RFS_OUTCOME_UNKNOWN"},
            },
        ]
        original = {"request_id": request_id}
        first_status, first = self._request_json(
            "POST", "/api/v1/rfs/roots", original, token=issued["token"]
        )
        self.assertEqual(first_status, 503, first)
        self.assertEqual(first["request_state"], "unknown")
        self.assertEqual(len(self.worker.rfs_requests), 1)

        changed_status, changed = self._request_json(
            "POST",
            "/api/v1/rfs/stat",
            {
                "request_id": request_id,
                "root_id": "workspace",
                "relative_path": "changed.brd",
            },
            token=issued["token"],
        )
        self.assertEqual(changed_status, 409, changed)
        self.assertEqual(changed["error"]["code"], "REQUEST_ID_CONFLICT")
        self.assertEqual(changed["request_state"], "unknown")
        self.assertEqual(len(self.worker.rfs_requests), 1)
        self.assertEqual(
            self.worker.request_tracker.get(request_id)["state"], "unknown"
        )

        replay_status, replay = self._request_json(
            "POST", "/api/v1/rfs/roots", original, token=issued["token"]
        )
        self.assertEqual(replay_status, 200, replay)
        self.assertEqual(len(self.worker.rfs_requests), 2)
        self.assertTrue(
            all(item["request_id"] == request_id for item in self.worker.rfs_requests)
        )

    def test_rfs_request_uuid_is_bound_to_exact_agent_even_with_any_read_scope(self):
        owner = self.security.issue_token("rfs-owner", ["fs.roots.read"])
        broad_reader = self.security.issue_token(
            "rfs-broad-reader", ["fs.roots.read", "request.read:any"]
        )
        request_id = str(uuid.uuid4())
        first_status, first = self._request_json(
            "POST", "/api/v1/rfs/roots",
            {"request_id": request_id}, token=owner["token"],
        )
        self.assertEqual(first_status, 200, first)
        self.assertEqual(len(self.worker.rfs_requests), 1)

        foreign_status, foreign = self._request_json(
            "POST", "/api/v1/rfs/roots",
            {"request_id": request_id}, token=broad_reader["token"],
        )
        self.assertEqual(foreign_status, 404, foreign)
        self.assertEqual(len(self.worker.rfs_requests), 1)

    def test_unknown_rfs_request_can_only_be_retried_with_original_uuid(self):
        issued = self.security.issue_token("rfs-retry", ["fs.roots.read"])
        request_id = str(uuid.uuid4())
        self.worker.rfs_responses = [
            {
                "request_id": request_id,
                "request_state": "unknown",
                "success": False,
                "error": {"code": "RFS_OUTCOME_UNKNOWN"},
            },
            {
                "request_id": request_id,
                "request_state": "completed",
                "success": True,
                "result": {"success": True, "roots": []},
            },
        ]
        payload = {"request_id": request_id}
        first_status, first = self._request_json(
            "POST", "/api/v1/rfs/roots", payload, token=issued["token"]
        )
        second_status, second = self._request_json(
            "POST", "/api/v1/rfs/roots", payload, token=issued["token"]
        )
        self.assertEqual(first_status, 503, first)
        self.assertEqual(first["request_state"], "unknown")
        self.assertEqual(second_status, 200, second)
        self.assertEqual(len(self.worker.rfs_requests), 2)
        self.assertEqual(
            [item["request_id"] for item in self.worker.rfs_requests],
            [request_id, request_id],
        )

    def test_request_id_conflict_remains_unknown_and_can_recover_from_broker_cache(self):
        issued = self.security.issue_token("rfs-conflict", ["fs.roots.read"])
        request_id = str(uuid.uuid4())
        self.worker.rfs_responses = [
            {
                "request_id": request_id,
                "request_state": "unknown",
                "success": False,
                "error": {"code": "RFS_OUTCOME_UNKNOWN"},
            },
            {
                "request_id": request_id,
                "request_state": "failed",
                "success": False,
                "error": {"code": "REQUEST_ID_CONFLICT"},
            },
            {
                "request_id": request_id,
                "request_state": "completed",
                "success": True,
                "result": {"success": True, "roots": []},
            },
        ]
        payload = {"request_id": request_id}
        first_status, _ = self._request_json(
            "POST", "/api/v1/rfs/roots", payload, token=issued["token"]
        )
        conflict_status, conflict = self._request_json(
            "POST", "/api/v1/rfs/roots", payload, token=issued["token"]
        )
        final_status, final = self._request_json(
            "POST", "/api/v1/rfs/roots", payload, token=issued["token"]
        )
        self.assertEqual(first_status, 503)
        self.assertEqual(conflict_status, 409, conflict)
        self.assertEqual(conflict["request_state"], "unknown")
        self.assertEqual(final_status, 200, final)
        self.assertEqual(len(self.worker.rfs_requests), 3)
        self.assertTrue(
            all(item["request_id"] == request_id for item in self.worker.rfs_requests)
        )

    def test_owned_rfs_uuid_can_be_replayed_after_tracker_entry_expires(self):
        issued = self.security.issue_token("rfs-expired-tracker", ["fs.roots.read"])
        request_id = str(uuid.uuid4())
        self.worker.rfs_responses = [
            {
                "request_id": request_id,
                "request_state": "unknown",
                "success": False,
                "error": {"code": "RFS_OUTCOME_UNKNOWN"},
            },
            {
                "request_id": request_id,
                "request_state": "completed",
                "success": True,
                "result": {"success": True, "roots": []},
            },
        ]
        payload = {"request_id": request_id}
        first_status, _ = self._request_json(
            "POST", "/api/v1/rfs/roots", payload, token=issued["token"]
        )
        self.assertEqual(first_status, 503)
        self.worker.request_tracker._records.pop(request_id)
        second_status, second = self._request_json(
            "POST", "/api/v1/rfs/roots", payload, token=issued["token"]
        )
        self.assertEqual(second_status, 200, second)
        self.assertEqual(len(self.worker.rfs_requests), 2)

    def test_rfs_rejects_extra_fields_without_dispatching(self):
        issued = self.security.issue_token("rfs-strict", ["fs.read"])
        status, body = self._request_json(
            "POST",
            "/api/v1/rfs/stat",
            {
                "request_id": str(uuid.uuid4()),
                "root_id": "workspace",
                "relative_path": "file.brd",
                "path": r"C:\Users\Public\secret.txt",
            },
            token=issued["token"],
        )
        self.assertEqual(status, 400, body)
        self.assertEqual(len(self.worker.rfs_requests), 0)

    def test_rfs_list_rejects_null_and_invalid_limit_without_binding_uuid(self):
        issued = self.security.issue_token("rfs-list-limit", ["fs.read"])
        request_id = str(uuid.uuid4())
        for invalid_limit in (None, True, 0, 1001, "10"):
            status, body = self._request_json(
                "POST",
                "/api/v1/rfs/list",
                {
                    "request_id": request_id,
                    "root_id": "workspace",
                    "relative_path": "project",
                    "limit": invalid_limit,
                },
                token=issued["token"],
            )
            self.assertEqual(status, 400, (invalid_limit, body))
            self.assertEqual(body["state"], "not_submitted")
            self.assertEqual(body["error"]["code"], "INVALID_ARGUMENT")
            self.assertEqual(self.worker.rfs_requests, [])
            self.assertFalse(
                self.security.owns_request(request_id, "rfs-list-limit")
            )

        ok_status, ok_body = self._request_json(
            "POST",
            "/api/v1/rfs/list",
            {
                "request_id": request_id,
                "root_id": "workspace",
                "relative_path": "project",
            },
            token=issued["token"],
        )
        self.assertEqual(ok_status, 200, ok_body)
        self.assertEqual(len(self.worker.rfs_requests), 1)
        self.assertEqual(self.worker.rfs_requests[0]["limit"], 100)
        self.assertTrue(
            self.security.owns_request(request_id, "rfs-list-limit")
        )


    def _workspace_token(self, agent_id, scopes):
        return self.security.issue_token(agent_id, scopes)["token"]

    def _workspace_open_result(self, workspace_id, mode="rw"):
        return {"request_state": "completed", "success": True, "result": {"workspace_id": workspace_id, "mode": mode}}

    def test_legacy_fs_rfs_bypass_rejects_action_variants_and_rfs_action(self):
        token = self._workspace_token("legacy-bypass", ["filesystem.read", "filesystem.write"])
        payloads = [
            {"action": "rfs", "rfs_action": "workspace_open", "owner_agent_id": "forged"},
            {"action": " RfS ", "path": "ignored"},
            {"action": "RFS"},
            {"rfs_action": "workspace_open"},
        ]
        for payload in payloads:
            status, body = self._request_json("POST", "/api/v1/fs/exec", payload, token=token)
            self.assertEqual(status, 400, (payload, body))
            self.assertEqual(body["error"]["code"], "LEGACY_RFS_ROUTE_DISABLED")
        self.assertEqual(self.worker.rfs_requests, [])
        self.assertEqual(self.worker.fs_requests, [])

    def test_workspace_rejects_client_identity_and_allowed_ops_fields(self):
        token = self._workspace_token("identity-fields", ["fs.workspace.open", "fs.read", "fs.write"])
        for field in ("owner_agent_id", "allowed_ops"):
            payload = {"request_id": str(uuid.uuid4()), "path": "project", field: "forged"}
            status, body = self._request_json("POST", "/api/v1/workspace/open", payload, token=token)
            self.assertEqual(status, 400, body)
            self.assertEqual(body["error"]["code"], "IDENTITY_FIELDS_FORBIDDEN")
        self.assertEqual(self.worker.rfs_requests, [])

    def test_workspace_route_scope_matrix_and_read_only_default_mode(self):
        routes = {
            "/api/v1/workspace/open": ("fs.workspace.open", {"request_id": str(uuid.uuid4()), "path": "project"}),
            "/api/v1/workspace/close": ("fs.workspace.open", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4())}),
            "/api/v1/workspace/stat": ("fs.read", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4())}),
            "/api/v1/workspace/list": ("fs.read", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4())}),
            "/api/v1/workspace/read": ("fs.read", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4())}),
            "/api/v1/workspace/write": ("fs.write", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4()), "relative_path": "x", "content_base64": ""}),
            "/api/v1/workspace/mkdir": ("fs.write", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4()), "relative_path": "d"}),
            "/api/v1/workspace/move": ("fs.move", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4()), "source_relative_path": "a", "destination_relative_path": "b"}),
            "/api/v1/workspace/delete": ("fs.delete", {"request_id": str(uuid.uuid4()), "workspace_id": str(uuid.uuid4()), "relative_path": "x"}),
        }
        for path, (scope, payload) in routes.items():
            token = self._workspace_token("no-scope-" + path.rsplit("/", 1)[-1], ["runtime.read"])
            status, body = self._request_json("POST", path, payload, token=token)
            self.assertEqual(status, 403, (path, body))
        readonly = self._workspace_token("workspace-readonly", ["fs.workspace.open", "fs.read"])
        workspace_id = str(uuid.uuid4())
        self.worker.rfs_responses = [self._workspace_open_result(workspace_id, "ro")]
        request_id = str(uuid.uuid4())
        status, body = self._request_json("POST", "/api/v1/workspace/open", {"request_id": request_id, "path": "project"}, token=readonly)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["result"]["mode"], "ro")
        self.assertEqual(body["result"]["allowed_ops"], ["stat", "list", "read"])
        self.assertEqual(self.worker.rfs_requests[-1], {
            "request_id": request_id, "rfs_action": "workspace_open",
            "owner_agent_id": "workspace-readonly", "path": "project", "mode": "ro",
        })
        explicit_rw = str(uuid.uuid4())
        status, body = self._request_json("POST", "/api/v1/workspace/open", {"request_id": explicit_rw, "path": "project", "mode": "rw"}, token=readonly)
        self.assertEqual(status, 403, body)
        for path, fields in (
            ("/api/v1/workspace/write", {"relative_path": "x", "content_base64": ""}),
            ("/api/v1/workspace/mkdir", {"relative_path": "d"}),
            ("/api/v1/workspace/move", {"source_relative_path": "a", "destination_relative_path": "b"}),
            ("/api/v1/workspace/delete", {"relative_path": "x"}),
        ):
            status, body = self._request_json("POST", path, {"request_id": str(uuid.uuid4()), "workspace_id": workspace_id, **fields}, token=readonly)
            self.assertEqual(status, 403, (path, body))

    def test_workspace_cross_agent_is_blocked_before_serial_dispatch(self):
        workspace_id = str(uuid.uuid4())
        self.security.bind_workspace_owner(workspace_id, "workspace-owner-a")
        token_b = self._workspace_token("workspace-owner-b", ["fs.workspace.open", "fs.read", "fs.write"])
        before = len(self.worker.rfs_requests)
        requests = [
            ("/api/v1/workspace/stat", {"workspace_id": workspace_id}),
            ("/api/v1/workspace/read", {"workspace_id": workspace_id}),
            ("/api/v1/workspace/write", {"workspace_id": workspace_id, "relative_path": "x", "content_base64": ""}),
            ("/api/v1/workspace/close", {"workspace_id": workspace_id}),
        ]
        for path, fields in requests:
            status, body = self._request_json("POST", path, {"request_id": str(uuid.uuid4()), **fields}, token=token_b)
            self.assertEqual(status, 404, (path, body))
        self.assertEqual(len(self.worker.rfs_requests), before)

    def test_workspace_close_tombstone_replay_and_closed_operations(self):
        token = self._workspace_token("workspace-lifecycle", ["fs.workspace.open", "fs.read", "fs.write"])
        workspace_id = str(uuid.uuid4())
        open_id = str(uuid.uuid4())
        open_payload = {"request_id": open_id, "path": "project", "mode": "rw"}
        self.worker.rfs_responses = [self._workspace_open_result(workspace_id, "rw")]
        status, body = self._request_json("POST", "/api/v1/workspace/open", open_payload, token=token)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.security.get_workspace_owner(workspace_id)["status"], "active")

        close_id = str(uuid.uuid4())
        close_payload = {"request_id": close_id, "workspace_id": workspace_id}
        self.worker.rfs_responses = [
            {"request_id": close_id, "request_state": "unknown", "success": False, "error": {"code": "RFS_OUTCOME_UNKNOWN"}},
            {"request_id": close_id, "request_state": "completed", "success": True, "result": {"already_closed": True}},
        ]
        status, body = self._request_json("POST", "/api/v1/workspace/close", close_payload, token=token)
        self.assertEqual(status, 503, body)
        self.assertEqual(self.security.get_workspace_owner(workspace_id)["status"], "active")
        status, body = self._request_json("POST", "/api/v1/workspace/close", close_payload, token=token)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["result"]["already_closed"])
        self.assertEqual(self.security.get_workspace_owner(workspace_id)["status"], "closed")

        for path, fields in (
            ("/api/v1/workspace/stat", {}),
            ("/api/v1/workspace/read", {}),
            ("/api/v1/workspace/write", {"relative_path": "x", "content_base64": ""}),
        ):
            before = len(self.worker.rfs_requests)
            status, body = self._request_json("POST", path, {"request_id": str(uuid.uuid4()), "workspace_id": workspace_id, **fields}, token=token)
            self.assertEqual(status, 404, (path, body))
            self.assertEqual(len(self.worker.rfs_requests), before)

        # Same-owner close replay remains accepted after the local tombstone is closed.
        status, body = self._request_json("POST", "/api/v1/workspace/close", close_payload, token=token)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.security.get_workspace_owner(workspace_id)["status"], "closed")

        # Replaying the original successful open request must not reactivate the tombstone.
        status, body = self._request_json("POST", "/api/v1/workspace/open", open_payload, token=token)
        self.assertEqual(status, 200, body)
        self.assertEqual(self.security.get_workspace_owner(workspace_id)["status"], "closed")

    def test_workspace_open_unknown_retry_binds_owner_and_enables_followup(self):
        token = self._workspace_token("workspace-retry-owner", ["fs.workspace.open", "fs.read"])
        workspace_id, request_id = str(uuid.uuid4()), str(uuid.uuid4())
        self.worker.rfs_responses = [
            {"request_id": request_id, "request_state": "unknown", "success": False, "error": {"code": "RFS_OUTCOME_UNKNOWN"}},
            self._workspace_open_result(workspace_id, "ro"),
            {"request_state": "completed", "success": True, "result": {"exists": True}},
        ]
        payload = {"request_id": request_id, "path": "project"}
        first_status, first = self._request_json("POST", "/api/v1/workspace/open", payload, token=token)
        self.assertEqual(first_status, 503, first)
        self.assertIsNone(self.security.get_workspace_owner(workspace_id))
        second_status, second = self._request_json("POST", "/api/v1/workspace/open", payload, token=token)
        self.assertEqual(second_status, 200, second)
        self.assertEqual(self.security.get_workspace_owner(workspace_id)["owner_agent_id"], "workspace-retry-owner")
        stat_status, stat = self._request_json("POST", "/api/v1/workspace/stat", {"request_id": str(uuid.uuid4()), "workspace_id": workspace_id}, token=token)
        self.assertEqual(stat_status, 200, stat)

    def test_workspace_limits_invalid_base64_and_request_id_conflict(self):
        token = self._workspace_token("workspace-limits", ["fs.workspace.open", "fs.read", "fs.write"])
        workspace_id = str(uuid.uuid4())
        self.security.bind_workspace_owner(workspace_id, "workspace-limits")
        for length in (40961, True, -1):
            status, body = self._request_json("POST", "/api/v1/workspace/read", {"request_id": str(uuid.uuid4()), "workspace_id": workspace_id, "length": length}, token=token)
            self.assertEqual(status, 400, body)
        for encoded in ("%%%not-base64%%%", __import__("base64").b64encode(b"x" * 40961).decode("ascii")):
            status, body = self._request_json("POST", "/api/v1/workspace/write", {"request_id": str(uuid.uuid4()), "workspace_id": workspace_id, "relative_path": "x", "content_base64": encoded}, token=token)
            self.assertEqual(status, 400, body)
        conflict_id = str(uuid.uuid4())
        good = {"request_id": conflict_id, "workspace_id": workspace_id, "relative_path": "x", "content_base64": ""}
        status, body = self._request_json("POST", "/api/v1/workspace/write", good, token=token)
        self.assertEqual(status, 200, body)
        status, body = self._request_json("POST", "/api/v1/workspace/write", dict(good, relative_path="different"), token=token)
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"]["code"], "REQUEST_ID_CONFLICT")

    def test_update_scopes_cli_keeps_existing_bearer_and_immediately_authorizes_http_write(self):
        issued = self.security.issue_token("workspace-cli-scope-refresh", ["fs.workspace.open", "fs.read"])
        workspace_id = str(uuid.uuid4())
        self.security.bind_workspace_owner(workspace_id, "workspace-cli-scope-refresh")
        class StoreProxy:
            def update_token_scopes(inner_self, token_id, scopes):
                return self.security.update_token_scopes(token_id, scopes)
            def close(inner_self):
                return None
        output = io.StringIO()
        with patch.object(AgentSecurityStore, "from_env", return_value=StoreProxy()):
            with patch.object(sys, "argv", ["airbridge_agent_admin.py", "update-scopes", "--token-id", issued["token_id"], "--scope", "fs.workspace.open", "--scope", "fs.read", "--scope", "fs.write"]):
                with redirect_stdout(output):
                    self.assertEqual(airbridge_agent_admin.main(), 0)
        self.assertNotIn(issued["token"], output.getvalue())
        status, body = self._request_json("POST", "/api/v1/workspace/write", {"request_id": str(uuid.uuid4()), "workspace_id": workspace_id, "relative_path": "x", "content_base64": ""}, token=issued["token"])
        self.assertEqual(status, 200, body)

if __name__ == "__main__":
    unittest.main()
