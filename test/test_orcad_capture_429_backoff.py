#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for shared HTTP 429 AGENT_RATE_LIMITED backoff on preflight/stat/inventory."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / "skill"
SKILL_SCRIPTS = SKILLS_ROOT / "orcad-capture" / "scripts"
for p in (str(SKILLS_ROOT), str(SKILL_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import airbridge_client  # noqa: E402
import capture_design  # noqa: E402
import capture_pdf_export  # noqa: E402
import capture_process  # noqa: E402
import export_pdf_cli  # noqa: E402
from airbridge_client import AirBridgeHTTPError  # noqa: E402


def _make_429(retry_after: float = 0.5, code: str = "AGENT_RATE_LIMITED") -> AirBridgeHTTPError:
    return AirBridgeHTTPError(
        429,
        {"error": {"code": code, "message": "rate limited", "retry_after_seconds": retry_after}},
    )


class RateLimitBackoffTests(unittest.TestCase):
    def test_retry_after_parsing_and_clamping(self):
        self.assertIsNone(airbridge_client.rate_limit_retry_after(AirBridgeHTTPError(500, {"error": "boom"})))
        self.assertIsNone(airbridge_client.rate_limit_retry_after(_make_429(1.0, code="OTHER_LIMIT")))
        self.assertEqual(airbridge_client.rate_limit_retry_after(_make_429(0.1)), 0.5)
        self.assertEqual(airbridge_client.rate_limit_retry_after(_make_429(7.5)), 7.5)
        self.assertEqual(airbridge_client.rate_limit_retry_after(_make_429(999.0)), 60.0)

    def test_call_with_rate_limit_backoff_retries_and_fails_closed(self):
        calls = 0
        sleeps: list[float] = []

        def _flaky():
            nonlocal calls
            calls += 1
            if calls < 3:
                raise _make_429(1.25)
            return "ok"

        self.assertEqual(
            airbridge_client.call_with_rate_limit_backoff(_flaky, max_retries=4, sleep_fn=sleeps.append),
            "ok",
        )
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [1.25, 1.25])

        with self.assertRaises(AirBridgeHTTPError):
            airbridge_client.call_with_rate_limit_backoff(
                lambda: (_ for _ in ()).throw(_make_429(0.5)),
                max_retries=1,
                sleep_fn=lambda _: None,
            )

    def test_process_inventory_retries_429_with_same_request_id(self):
        seen: list[str] = []

        class _Client:
            def shell_execute(self, command, **kwargs):
                seen.append(kwargs["request_id"])
                if len(seen) == 1:
                    raise _make_429(0.5)
                return {
                    "request_id": kwargs["request_id"],
                    "state": "completed",
                    "result": {"success": True, "exit_code": 0, "stdout": "[]"},
                }

        with mock.patch("airbridge_client.time.sleep") as m_sleep:
            rows = capture_process.CaptureProcessInspector(_Client()).inspect()
        self.assertEqual(rows, ())
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        m_sleep.assert_called_once_with(0.5)

    def test_design_remote_preflight_retries_429_with_same_request_id(self):
        seen: list[str] = []
        opj_path = r"E:\_airbridge_temp\demo.opj"

        class _Client:
            def shell_execute(self, command, **kwargs):
                seen.append(kwargs["request_id"])
                if len(seen) == 1:
                    raise _make_429(0.5)
                return {
                    "request_id": kwargs["request_id"],
                    "state": "completed",
                    "result": {
                        "success": True,
                        "exit_code": 0,
                        "stdout": json.dumps({
                            "exists": True,
                            "path": opj_path,
                            "length": 123,
                            "last_write_utc": "2026-12-28T07:00:00Z",
                        }),
                    },
                }

        coord = object.__new__(capture_design.CaptureDesignCoordinator)
        coord.client = _Client()
        coord.session = mock.Mock(config=None)
        with mock.patch("airbridge_client.time.sleep") as m_sleep:
            ev = coord._remote_preflight(opj_path)
        self.assertEqual(ev["length"], 123)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        m_sleep.assert_called_once_with(0.5)

    def test_pdf_exporter_remote_stat_retries_429_with_same_request_id(self):
        seen: list[str] = []

        class _Client:
            def shell_execute(self, command, **kwargs):
                seen.append(kwargs["request_id"])
                if len(seen) == 1:
                    raise _make_429(0.5)
                return {
                    "request_id": kwargs["request_id"],
                    "state": "completed",
                    "result": {
                        "success": True,
                        "exit_code": 0,
                        "stdout": json.dumps({"exists": True, "is_dir": False, "length": 456}),
                    },
                }

        exporter = object.__new__(capture_pdf_export.CapturePdfExporter)
        exporter.client = _Client()
        exporter.session = mock.Mock(config=None)
        with mock.patch("airbridge_client.time.sleep") as m_sleep:
            info = exporter._remote_stat(r"C:\gs\gswin64c.exe", "Ghostscript")
        self.assertEqual(info["length"], 456)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        m_sleep.assert_called_once_with(0.5)

    def test_remote_pdf_exists_retries_429_with_same_request_id(self):
        seen: list[str] = []

        class _Adapter:
            def shell_execute(self, command, **kwargs):
                seen.append(kwargs["request_id"])
                if len(seen) == 1:
                    raise _make_429(0.5)
                return {
                    "request_id": kwargs["request_id"],
                    "state": "completed",
                    "result": {"success": True, "exit_code": 0, "stdout": "MISSING\n"},
                }

        with mock.patch("airbridge_client.time.sleep") as m_sleep:
            exists = export_pdf_cli.remote_pdf_exists(_Adapter(), r"E:\_airbridge_temp\out.pdf")
        self.assertFalse(exists)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        m_sleep.assert_called_once_with(0.5)

    def test_startup_wait_for_ready_retries_429(self):
        import capture_startup
        sleeps: list[float] = []
        calls = 0

        class _Client:
            def filesystem(self, action, payload, timeout_seconds=None):
                nonlocal calls
                calls += 1
                if calls == 1:
                    raise _make_429(4.0)
                return {
                    "success": True,
                    "is_truncated": False,
                    "content": json.dumps({"session_id": "s1", "pid": 123}),
                }

        coord = object.__new__(capture_startup.CaptureStartupCoordinator)
        coord.client = _Client()
        coord.config = mock.Mock(bridge_ready_timeout_seconds=10.0, shell_timeout_seconds=30, poll_interval_seconds=0.1)
        coord.monotonic_fn = lambda: 0.0
        coord.sleep_fn = sleeps.append
        payload = coord._wait_for_ready(r"E:\_airbridge_temp\ready.json")
        self.assertEqual(payload["pid"], 123)
        self.assertEqual(calls, 2)
        self.assertEqual(sleeps, [4.0])

    def test_startup_run_shell_retries_429_with_same_request_id(self):
        import capture_startup
        seen: list[str] = []
        sleeps: list[float] = []

        class _Client:
            def shell_execute(self, command, **kwargs):
                seen.append(kwargs["request_id"])
                if len(seen) == 1:
                    raise _make_429(2.0)
                return {
                    "request_id": kwargs["request_id"],
                    "state": "completed",
                    "result": {"success": True, "exit_code": 0, "stdout": "ok"},
                }

        coord = object.__new__(capture_startup.CaptureStartupCoordinator)
        coord.client = _Client()
        coord.config = mock.Mock(shell_timeout_seconds=30)
        coord.sleep_fn = sleeps.append
        res = coord._run_shell("echo ok", request_id="11111111-1111-4111-8111-111111111111", label="test")
        self.assertEqual(res["stdout"], "ok")
        self.assertEqual(seen, ["11111111-1111-4111-8111-111111111111", "11111111-1111-4111-8111-111111111111"])
        self.assertEqual(sleeps, [2.0])

    def test_close_workspace_with_backoff_retries_429_with_same_request_id(self):
        seen: list[str] = []
        sleeps: list[float] = []

        class _Resp:
            def __init__(self, ok, reason="", detail=""):
                self.success = ok
                self.reason = reason
                self.error_detail = detail

        class _Provider:
            def close_workspace(self, wid, rid):
                seen.append(rid)
                if len(seen) == 1:
                    return _Resp(False, "AGENT_RATE_LIMITED", '{"code":"AGENT_RATE_LIMITED","retry_after_seconds":3}')
                return _Resp(True)

        cr = export_pdf_cli.close_workspace_with_backoff(
            _Provider(), "22222222-2222-4222-8222-222222222222", "test", sleep_fn=sleeps.append
        )
        self.assertTrue(cr.success)
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(sleeps, [3.0])


if __name__ == "__main__":
    unittest.main()
