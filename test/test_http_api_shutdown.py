"""Deterministic tests for the HTTP server graceful-shutdown lifecycle."""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_security import AgentSecurityStore
from http_api import AntigravityIPCServer


class _FakeSecurityStore:
    def __init__(self):
        self.closed = False
        self.audit_calls = []
        self.end_calls = []

    def audit_request(self, **kwargs):
        self.audit_calls.append(dict(kwargs))

    def end_execution(self, agent_id, request_id):
        self.end_calls.append((agent_id, request_id))

    def close(self):
        self.closed = True


class _PendingTracker:
    def __init__(self):
        self.entered = threading.Event()

    def get(self, request_id):
        self.entered.set()
        return {"request_id": request_id, "state": "pending"}


class _TerminalTracker:
    def __init__(self, state):
        self.state = state
        self.entered = threading.Event()

    def get(self, request_id):
        self.entered.set()
        return {"request_id": request_id, "state": self.state}


class HttpApiShutdownTests(unittest.TestCase):
    def _make_server(self, tracker):
        store = _FakeSecurityStore()
        worker = SimpleNamespace(request_tracker=tracker)
        server = AntigravityIPCServer(
            worker,
            port=0,
            security_store=store,
        )
        # Mark this test store as server-owned to exercise close ordering.
        server._owns_security_store = True
        return server, store

    def test_begin_shutdown_is_one_way_and_unstarted_server_is_cleaned_idempotently(self):
        server, store = self._make_server(_PendingTracker())

        self.assertTrue(server.begin_shutdown())
        self.assertFalse(server.begin_shutdown())
        self.assertTrue(server._shutdown_event.is_set())

        first = server.wait_for_shutdown(timeout=1.0)
        self.assertTrue(first["stopped"], first)
        self.assertEqual(first["state"], "stopped")
        self.assertTrue(first["shutting_down"])
        self.assertFalse(first["listener_open"])
        self.assertFalse(first["security_store_open"])
        self.assertTrue(store.closed)

        second = server.wait_for_shutdown(timeout=0.0)
        self.assertTrue(second["stopped"], second)
        server.stop()
        self.assertTrue(store.closed)

    def test_pending_release_waiter_is_woken_without_releasing_execution_reservation(self):
        temp = tempfile.TemporaryDirectory()
        db_path = str(Path(temp.name) / "security.sqlite3")
        store = AgentSecurityStore(db_path)
        request_id = str(uuid.uuid4())
        self.assertTrue(store.begin_execution("agent-a", request_id))
        tracker = _PendingTracker()
        worker = SimpleNamespace(request_tracker=tracker)
        server = AntigravityIPCServer(worker, port=0, security_store=store)
        server._owns_security_store = True
        server.start()
        try:
            self.assertTrue(
                server._start_execution_release_waiter(
                    request_id=request_id,
                    owner_agent_id="agent-a",
                    owner_token_id="token-id-not-a-token",
                    worker_ref=worker,
                    security_ref=store,
                )
            )
            self.assertTrue(tracker.entered.wait(timeout=1.0))

            server.begin_shutdown()
            started_at = __import__("time").monotonic()
            result = server.wait_for_shutdown(timeout=1.0)
            elapsed = __import__("time").monotonic() - started_at

            self.assertTrue(result["stopped"], result)
            self.assertLess(elapsed, 1.0, "shutdown_event should wake the waiter promptly")
            self.assertEqual(result["active_release_threads"], 0)
            self.assertEqual(result["alive_release_thread_names"], [])
            with self.assertRaises(sqlite3.ProgrammingError):
                store.active_execution_count("agent-a")

            # The reservation remains durable after the owning store is closed.
            reopened = AgentSecurityStore(db_path)
            try:
                self.assertEqual(reopened.active_execution_count("agent-a"), 1)
            finally:
                reopened.close()
        finally:
            server.begin_shutdown()
            server.wait_for_shutdown(timeout=2.0)
            temp.cleanup()
    def test_terminal_release_waiter_audits_and_releases_before_store_close(self):
        for final_state in ("completed", "failed"):
            with self.subTest(final_state=final_state):
                tracker = _TerminalTracker(final_state)
                server, store = self._make_server(tracker)
                server.start()
                try:
                    self.assertTrue(
                        server._start_execution_release_waiter(
                            request_id="request-terminal",
                            owner_agent_id="agent-a",
                            owner_token_id="token-id-not-a-token",
                            worker_ref=SimpleNamespace(request_tracker=tracker),
                            security_ref=store,
                        )
                    )
                    self.assertTrue(tracker.entered.wait(timeout=1.0))
                    result = server.wait_for_shutdown(timeout=2.0)
                    self.assertTrue(result["stopped"], result)
                    self.assertEqual(len(store.audit_calls), 1)
                    self.assertEqual(store.audit_calls[0]["decision"], final_state)
                    self.assertEqual(store.end_calls, [("agent-a", "request-terminal")])
                    self.assertTrue(store.closed)
                finally:
                    server.begin_shutdown()
                    server.wait_for_shutdown(timeout=2.0)
    def test_release_registration_racing_begin_shutdown_is_counted_and_joined(self):
        tracker = _PendingTracker()
        server, store = self._make_server(tracker)
        server.start()
        release_child_start = threading.Event()
        child_start_entered = threading.Event()
        shutdown_done = threading.Event()
        start_result = []
        original_start = threading.Thread.start

        def gated_start(thread):
            if thread.name.startswith("AgentExecutionRelease-"):
                child_start_entered.set()
                if not release_child_start.wait(timeout=2.0):
                    raise RuntimeError("test did not release waiter thread start")
            return original_start(thread)

        try:
            with patch.object(threading.Thread, "start", new=gated_start):
                starter = threading.Thread(
                    name="release-registration-starter",
                    target=lambda: start_result.append(
                        server._start_execution_release_waiter(
                            request_id="request-race",
                            owner_agent_id="agent-a",
                            owner_token_id="token-id-not-a-token",
                            worker_ref=SimpleNamespace(request_tracker=tracker),
                            security_ref=store,
                        )
                    ),
                )
                starter.start()
                self.assertTrue(child_start_entered.wait(timeout=1.0))

                shutdown_thread = threading.Thread(
                    name="begin-shutdown-racer",
                    target=lambda: (server.begin_shutdown(), shutdown_done.set()),
                )
                shutdown_thread.start()
                self.assertFalse(
                    shutdown_done.wait(timeout=0.05),
                    "begin_shutdown must serialize behind waiter registration/start",
                )

                release_child_start.set()
                starter.join(timeout=1.0)
                shutdown_thread.join(timeout=1.0)
                self.assertFalse(starter.is_alive())
                self.assertFalse(shutdown_thread.is_alive())

            self.assertEqual(start_result, [True])
            result = server.wait_for_shutdown(timeout=1.0)
            self.assertTrue(result["stopped"], result)
            self.assertEqual(result["active_release_threads"], 0)
            self.assertEqual(result["alive_release_thread_names"], [])
            self.assertEqual(store.end_calls, [])
            self.assertTrue(store.closed)
        finally:
            release_child_start.set()
            server.begin_shutdown()
            server.wait_for_shutdown(timeout=2.0)

    def test_shutdown_gate_prevents_new_release_waiter_registration(self):
        tracker = _PendingTracker()
        server, store = self._make_server(tracker)
        server.begin_shutdown()

        started = server._start_execution_release_waiter(
            request_id="request-not-started",
            owner_agent_id="agent-a",
            owner_token_id="token-id-not-a-token",
            worker_ref=SimpleNamespace(request_tracker=tracker),
            security_ref=store,
        )
        self.assertFalse(started)
        self.assertFalse(tracker.entered.is_set())

        result = server.wait_for_shutdown(timeout=1.0)
        self.assertTrue(result["stopped"], result)
        self.assertEqual(store.end_calls, [])
        self.assertTrue(store.closed)


if __name__ == "__main__":
    unittest.main()
