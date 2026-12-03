"""Deterministic tests for the HTTP server graceful-shutdown lifecycle."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace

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
        tracker = _PendingTracker()
        server, store = self._make_server(tracker)
        server.start()
        try:
            started = server._start_execution_release_waiter(
                request_id="request-pending",
                owner_agent_id="agent-a",
                owner_token_id="token-id-not-a-token",
                worker_ref=SimpleNamespace(request_tracker=tracker),
                security_ref=store,
            )
            self.assertTrue(started)
            self.assertTrue(tracker.entered.wait(timeout=1.0))

            began = threading.Event()
            stopper = threading.Thread(
                target=lambda: (server.begin_shutdown(), began.set())
            )
            stopper.start()
            self.assertTrue(began.wait(timeout=1.0))
            stopper.join(timeout=1.0)
            self.assertFalse(stopper.is_alive())

            result = server.wait_for_shutdown(timeout=1.0)
            self.assertTrue(result["stopped"], result)
            self.assertEqual(store.end_calls, [])
            self.assertEqual(store.audit_calls, [])
            self.assertTrue(store.closed)
            self.assertEqual(result["active_release_threads"], 0)
            self.assertEqual(result["alive_release_thread_names"], [])
        finally:
            server.begin_shutdown()
            server.wait_for_shutdown(timeout=2.0)

    def test_completed_release_waiter_audits_and_releases_before_store_close(self):
        tracker = _TerminalTracker("completed")
        server, store = self._make_server(tracker)
        server.start()
        try:
            self.assertTrue(
                server._start_execution_release_waiter(
                    request_id="request-complete",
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
            self.assertEqual(store.audit_calls[0]["decision"], "completed")
            self.assertEqual(store.end_calls, [("agent-a", "request-complete")])
            self.assertTrue(store.closed)
        finally:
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
