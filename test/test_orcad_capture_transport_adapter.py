# -*- coding: utf-8 -*-
"""Contract tests for orcad-capture TransportClientAdapter."""
from __future__ import annotations

import base64
import json
import sys
import uuid
from pathlib import Path
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_SCRIPTS = ROOT / "skill" / "orcad-capture" / "scripts"
SKILL_DIR = ROOT / "skill"
for p in (str(CAPTURE_SCRIPTS), str(SKILL_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from airbridge_client import (  # noqa: E402
    AirBridgeConfigurationError,
    AirBridgeHTTPError,
    AirBridgeTransportError,
)
from transport import FakeProvider, OperationResponse  # noqa: E402
from transport_client import TransportClientAdapter  # noqa: E402


class TransportClientAdapterTests(TestCase):
    def setUp(self):
        self.root_id = "ws-session"
        self.root_path = r"D:\airbridge_capture_sessions"
        self.shell_rid = str(uuid.uuid4())
        self.provider = FakeProvider(
            roots=[self.root_id],
            responses={
                self.shell_rid: OperationResponse.completed(
                    self.shell_rid,
                    True,
                    {"success": True, "exit_code": 0, "stdout": "ok:hostname", "stderr": ""},
                )
            },
        )
        self.adapter = TransportClientAdapter(
            self.provider,
            {self.root_path: self.root_id},
        )

    def tearDown(self):
        self.provider.close()

    def test_shell_execute_maps_through_provider_without_tokens(self):
        resp = self.adapter.shell_execute("hostname", cwd=self.root_path, request_id=self.shell_rid)
        self.assertTrue(resp["success"])
        self.assertEqual(resp["request_id"], self.shell_rid)
        self.assertEqual(resp["result"]["stdout"], "ok:hostname")
        # Synchronous shell_execute must request server-side waiting instead of wait_timeout_ms=0.
        wait_rid = str(uuid.uuid4())
        self.adapter.shell_execute("ver", task_timeout_seconds=30, request_id=wait_rid)
        recorded = [c for c in self.provider.executed_commands if c["request_id"] == wait_rid]
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0]["options"]["wait_timeout_ms"], 30_000)
        self.assertGreaterEqual(recorded[0]["options"]["http_timeout_seconds"], 45.0)

    def test_async_shell_mode_fails_closed(self):
        with self.assertRaises(AirBridgeConfigurationError):
            self.adapter.shell_execute("hostname", async_mode=True)

    def test_path_escape_and_legacy_actions_are_rejected(self):
        with self.assertRaises(AirBridgeConfigurationError):
            self.adapter.filesystem("stat", {"path": r"C:\Windows\win.ini"})
        with self.assertRaises(AirBridgeConfigurationError):
            self.adapter.filesystem("stat", {"path": r"D:\airbridge_capture_sessions\..\secret.txt"})
        with self.assertRaises(ValueError):
            self.adapter.filesystem("drives", {})
        with self.assertRaises(ValueError):
            self.adapter.filesystem("pull", {"path": r"D:\airbridge_capture_sessions\a.txt"})

    def test_mkdir_write_append_chunked_read_stat_move_delete_roundtrip(self):
        sub_dir = self.root_path + r"\sess-1"
        file_path = sub_dir + r"\payload.bin"
        moved_path = sub_dir + r"\moved.bin"

        self.assertTrue(self.adapter.filesystem("mkdir", {"path": sub_dir})["success"])
        part1 = b"A" * 30000
        part2 = b"B" * 20000
        # mode='w' creates when absent on FakeProvider and overwrites when present.
        w1 = self.adapter.filesystem(
            "write",
            {"path": file_path, "content": base64.b64encode(part1).decode("ascii"), "is_base64": True, "mode": "w"},
        )
        self.assertTrue(w1["success"])
        self.assertEqual(w1["size"], 30000)

        w2 = self.adapter.filesystem(
            "write",
            {"path": file_path, "content": base64.b64encode(part2).decode("ascii"), "is_base64": True, "mode": "a"},
        )
        self.assertTrue(w2["success"])
        self.assertEqual(w2["size"], 50000)

        # Read > 40 KiB seamlessly across two 40 KiB chunks.
        read_resp = self.adapter.filesystem(
            "read",
            {"path": file_path, "as_base64": True, "max_preview_bytes": 65536},
        )
        self.assertTrue(read_resp["success"])
        self.assertFalse(read_resp["is_truncated"])
        self.assertEqual(read_resp["encoding"], "base64")
        self.assertEqual(base64.b64decode(read_resp["content"]), part1 + part2)

        # Truncated preview read.
        preview = self.adapter.filesystem(
            "read",
            {"path": file_path, "as_base64": True, "max_preview_bytes": 100},
        )
        self.assertTrue(preview["is_truncated"])
        self.assertEqual(len(base64.b64decode(preview["content"])), 100)

        stat_resp = self.adapter.filesystem("stat", {"path": file_path})
        self.assertTrue(stat_resp["success"])

        ls_resp = self.adapter.filesystem("ls", {"path": sub_dir})
        self.assertTrue(ls_resp["success"])

        self.assertTrue(self.adapter.filesystem("mv", {"src": file_path, "dst": moved_path})["success"])
        self.assertTrue(self.adapter.filesystem("rm", {"path": moved_path})["success"])

    def test_unknown_outcome_and_scope_denial_map_to_expected_capture_exceptions(self):
        self.provider.inject_fault("operation.after_commit", "lose_response")
        with self.assertRaises(AirBridgeTransportError):
            self.adapter.shell_execute("hostname")

        with self.assertRaises(AirBridgeHTTPError) as ctx:
            self.adapter.filesystem("read", {"path": self.root_path + r"\missing.txt"})
        self.assertEqual(ctx.exception.status_code, 404)

        rate_resp = OperationResponse.completed(
            "44444444-4444-4444-8444-444444444444",
            False,
            error="AGENT_RATE_LIMITED",
            error_detail={"code": "AGENT_RATE_LIMITED", "retry_after_seconds": 5},
        )
        with self.assertRaises(AirBridgeHTTPError) as rl_ctx:
            TransportClientAdapter._raise_for_failure(
                rate_resp, "44444444-4444-4444-8444-444444444444"
            )
        self.assertEqual(rl_ctx.exception.status_code, 429)

    def test_missing_file_error_helper_distinguishes_not_found_from_workspace_errors(self):
        from capture_requests import _is_missing_file_error
        from capture_startup import CaptureStartupCoordinator, CaptureStartupOutcomeUnknown

        self.assertTrue(
            _is_missing_file_error({"error": {"code": "NOT_FOUND", "message": "absent"}}, status_code=404)
        )
        self.assertTrue(
            _is_missing_file_error({"error": "NOT_FOUND"}, status_code=404)
        )
        self.assertFalse(
            _is_missing_file_error({"error": {"code": "WORKSPACE_NOT_FOUND", "message": "gone"}}, status_code=404)
        )
        self.assertFalse(
            _is_missing_file_error({"error": {"code": "AGENT_SCOPE_DENIED", "message": "denied"}}, status_code=403)
        )

        # CaptureStartupCoordinator._wait_for_ready must keep polling on 404 NOT_FOUND
        # and fail closed as UNKNOWN on WORKSPACE_NOT_FOUND.
        class _Clock:
            def __init__(self):
                self.t = 0.0

            def monotonic(self):
                return self.t

            def sleep(self, dt):
                self.t += dt

        class _Config:
            shell_timeout_seconds = 30
            bridge_ready_timeout_seconds = 5
            poll_interval_seconds = 0.5

        class _StubClient:
            def __init__(self, responses):
                self.responses = list(responses)

            def filesystem(self, action, payload, timeout_seconds=None):
                item = self.responses.pop(0)
                if isinstance(item, Exception):
                    raise item
                return item

        clock = _Clock()
        coord = CaptureStartupCoordinator.__new__(CaptureStartupCoordinator)
        coord.config = _Config()
        coord.monotonic_fn = clock.monotonic
        coord.sleep_fn = clock.sleep
        coord.client = _StubClient(
            [
                AirBridgeHTTPError(404, {"error": {"code": "NOT_FOUND", "message": "absent"}}),
                {"success": True, "is_truncated": False, "content": json.dumps({"ok": True})},
            ]
        )
        self.assertEqual(coord._wait_for_ready(self.root_path + r"\ready.json"), {"ok": True})

        coord.client = _StubClient(
            [
                AirBridgeHTTPError(404, {"error": {"code": "WORKSPACE_NOT_FOUND", "message": "gone"}}),
            ]
        )
        with self.assertRaises(CaptureStartupOutcomeUnknown):
            coord._wait_for_ready(self.root_path + r"\ready.json")

    def test_works_with_airbridge_provider_over_mcp_stdio(self):
        from transport import AirBridgeProvider

        ws_id = "11111111-1111-4111-8111-111111111111"
        mini_mcp = r"""
import json, sys
def send(m):
    sys.stdout.write(json.dumps(m, separators=(",", ":")) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    if not line.strip():
        continue
    req = json.loads(line)
    if "id" not in req:
        continue
    mid, m = req["id"], req.get("method")
    if m == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "t", "version": "1"}}})
    elif m == "tools/list":
        names = ["airbridge_shell_execute", "airbridge_request_status"] + ["airbridge_workspace_" + o for o in ("open","close","stat","list","read","write","mkdir","move","delete")]
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": n, "inputSchema": {"type": "object"}} for n in names]}})
    elif m == "tools/call":
        p = req["params"]; name = p["name"]; args = p.get("arguments", {}); rid = args.get("request_id")
        if name == "airbridge_shell_execute":
            v = {"request_id": rid, "state": "completed", "result": {"success": True, "exit_code": 0, "stdout": "via-mcp", "stderr": ""}}
        elif name == "airbridge_workspace_read":
            v = {"success": True, "request_id": rid, "request_state": "completed", "result": {"content_base64": "aGk=", "total_size": 2, "eof": True}}
        elif name == "airbridge_workspace_stat":
            v = {"success": False, "request_id": rid, "request_state": "not_submitted", "error": {"code": "AGENT_SCOPE_DENIED", "message": "denied"}}
        else:
            v = {"success": True, "request_id": rid, "request_state": "completed", "result": {"size": 2}}
        send({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(v)}], "structuredContent": v, "isError": False}})
"""
        import os
        safe_env = {
            k: v for k, v in os.environ.items()
            if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
        }
        ab = AirBridgeProvider(
            agent_id="antigravity",
            command=[sys.executable, "-u", "-c", mini_mcp],
            timeout_seconds=10,
            environ=safe_env,
        )
        try:
            adapter = TransportClientAdapter(ab, {self.root_path: ws_id})
            sh = adapter.shell_execute("hostname")
            self.assertEqual(sh["result"]["stdout"], "via-mcp")
            rd = adapter.filesystem("read", {"path": self.root_path + r"\hi.txt", "as_base64": False, "max_preview_bytes": 100})
            self.assertEqual(rd["content"], "hi")
            self.assertFalse(rd["is_truncated"])
            with self.assertRaises(AirBridgeHTTPError) as ctx:
                adapter.filesystem("stat", {"path": self.root_path + r"\hi.txt"})
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            ab.close()

    def test_shell_execute_maps_provider_error_rate_limit_to_http_429(self):
        class RateLimitedProvider:
            def shell_execute(self, command, options, request_id):
                del command, options, request_id
                raise RuntimeError(
                    "AirBridge operation was not submitted or was denied: AGENT_RATE_LIMITED"
                )

            def filesystem(self):
                return self

        adapter = TransportClientAdapter(RateLimitedProvider(), {self.root_path: "ws-1"})
        with self.assertRaises(AirBridgeHTTPError) as ctx:
            adapter.shell_execute("hostname")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.payload["error"]["code"], "AGENT_RATE_LIMITED")
        self.assertGreater(ctx.exception.payload["error"]["retry_after_seconds"], 0)


if __name__ == "__main__":
    main()
