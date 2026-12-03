"""Deterministic tests for application shutdown order, retries and isolation."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from shutdown_coordinator import ShutdownCoordinator


class FakeIPC:
    def __init__(self, log, results=None):
        self.log = log
        self.results = list(results or [{"stopped": True}])
        self._server = None
        self._server_thread = None
        self.security_store = None

    def begin_shutdown(self):
        self.log.append("http.begin")

    def wait_for_shutdown(self, timeout=None):
        self.log.append("http.wait")
        return self.results.pop(0)


class FakeBroker:
    def __init__(self, log, wait_results=None):
        self.log = log
        self._closed = False
        self._heartbeat_threads = set()
        self.wait_results = list(wait_results or [True])

    def begin_shutdown(self):
        self.log.append("broker.begin")

    def wait_for_idle(self, timeout=None):
        self.log.append("broker.wait")
        return self.wait_results.pop(0)

    def execute(self):
        self.log.append("broker.execute")
        return {"accepted": True}

    def close(self, timeout=None):
        self.log.append("broker.close")
        self._closed = True
        return True


class FakeWorker:
    def __init__(self, log, drain=True, stop=True):
        self.log = log
        self.drain = drain
        self.stop_ok = stop
        self.ser = None
        self._resource_finalize_error = None
        self.request_broker = FakeBroker(log)
        self.request_tracker = type(
            "Tracker", (), {"_records": {}, "_lock": threading.RLock()}
        )()

    def begin_shutdown(self):
        self.log.append("worker.begin")

    def wait_for_idle(self, timeout=None):
        self.log.append("worker.wait")
        # Model an already-admitted Worker task that still needs Broker access.
        self.request_broker.execute()
        return self.drain

    def stop(self, timeout=None):
        self.log.append("worker.stop")
        return self.stop_ok

    def is_alive(self):
        return False


class ShutdownCoordinatorTests(unittest.TestCase):
    def test_import_does_not_load_qt_or_gui_modules(self):
        root = Path(__file__).resolve().parents[1]
        code = """import sys
import shutdown_coordinator
forbidden = {'PySide6', 'airbridge_ui', 'airbridge_gui', 'airbridge_app'}
assert not any(
    name == item or name.startswith(item + '.')
    for name in sys.modules for item in forbidden
)
"""
        subprocess.run([sys.executable, "-c", code], cwd=root, check=True)

    def test_strict_order_and_idempotency(self):
        log = []
        worker = FakeWorker(log)
        coordinator = ShutdownCoordinator(ipc=FakeIPC(log), worker=worker)
        result = coordinator.shutdown()
        self.assertTrue(result["stopped"], result)
        self.assertEqual(
            log,
            ["http.begin", "http.wait", "worker.begin", "worker.wait",
             "broker.execute", "worker.stop", "broker.begin", "broker.wait", "broker.close"],
        )
        coordinator.shutdown()
        self.assertEqual(log.count("http.begin"), 1)

    def test_http_block_does_not_touch_worker_or_broker_then_retries(self):
        log = []
        ipc = FakeIPC(log, [{"stopped": False, "error": "handler active"}, {"stopped": True}])
        worker = FakeWorker(log)
        coordinator = ShutdownCoordinator(ipc=ipc, worker=worker)
        blocked = coordinator.shutdown()
        self.assertEqual(blocked["phase"], "http")
        self.assertEqual(log, ["http.begin", "http.wait"])
        self.assertTrue(coordinator.shutdown()["stopped"])

    def test_worker_drain_block_preserves_serial_and_broker(self):
        log = []
        worker = FakeWorker(log, drain=False)
        worker.ser = object()
        coordinator = ShutdownCoordinator(ipc=FakeIPC(log), worker=worker)
        blocked = coordinator.shutdown()
        self.assertEqual(blocked["phase"], "worker_drain")
        self.assertIsNotNone(worker.ser)
        self.assertNotIn("broker.begin", log)
        worker.drain = True
        worker.ser = None
        self.assertTrue(coordinator.shutdown()["stopped"])

    def test_serial_close_failure_is_retryable_before_broker_close(self):
        log = []
        worker = FakeWorker(log, stop=False)
        worker.ser = object()
        worker._resource_finalize_error = "driver close failed"
        coordinator = ShutdownCoordinator(ipc=FakeIPC(log), worker=worker)
        blocked = coordinator.shutdown()
        self.assertEqual(blocked["phase"], "worker_stop")
        self.assertNotIn("broker.begin", log)
        worker.stop_ok = True
        worker.ser = None
        worker._resource_finalize_error = None
        self.assertTrue(coordinator.shutdown()["stopped"])

    def test_broker_timeout_keeps_sqlite_open_and_can_retry(self):
        log = []
        worker = FakeWorker(log)
        worker.request_broker = FakeBroker(log, [False, True])
        coordinator = ShutdownCoordinator(ipc=FakeIPC(log), worker=worker)
        blocked = coordinator.shutdown()
        self.assertEqual(blocked["phase"], "broker_drain")
        self.assertFalse(worker.request_broker._closed)
        self.assertTrue(coordinator.shutdown()["stopped"])
        self.assertTrue(worker.request_broker._closed)

    def test_concurrent_calls_are_serialized(self):
        log = []
        coordinator = ShutdownCoordinator(ipc=FakeIPC(log), worker=FakeWorker(log))
        results = []
        threads = [
            threading.Thread(target=lambda: results.append(coordinator.shutdown()))
            for _ in range(4)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=2)
        self.assertTrue(all(result["stopped"] for result in results))
        self.assertEqual(log.count("http.begin"), 1)

    def test_diagnostics_are_redacted(self):
        coordinator = ShutdownCoordinator(ipc=FakeIPC([]), worker=FakeWorker([]))
        result = coordinator.shutdown()
        rendered = repr(result).lower()
        self.assertNotIn("token", rendered)
        self.assertNotIn("credential", rendered)
        self.assertIn("pending_request_ids", result)
        self.assertIn("resources", result)

    def test_five_real_http_server_shutdown_cycles(self):
        from agent_security import AgentSecurityStore
        from http_api import AntigravityIPCServer
        from request_broker import RequestBroker
        from request_tracker import RequestTracker

        class CycleWorker:
            def __init__(self, broker):
                self.request_broker = broker
                self.request_tracker = RequestTracker()
                self.ser = None
                self._resource_finalize_error = None
            def begin_shutdown(self):
                pass
            def wait_for_idle(self, timeout=None):
                return True
            def stop(self, timeout=None):
                return True
            def is_alive(self):
                return False

        with tempfile.TemporaryDirectory(prefix="airbridge-shutdown-cycles-") as temp:
            for index in range(5):
                with self.subTest(cycle=index):
                    root = Path(temp)
                    broker = RequestBroker(db_path=str(root / f"broker-{index}.sqlite3"))
                    worker = CycleWorker(broker)
                    store = AgentSecurityStore(str(root / f"security-{index}.sqlite3"))
                    ipc = AntigravityIPCServer(worker, port=0, security_store=store)
                    ipc._owns_security_store = True
                    ipc.start()
                    url = f"http://127.0.0.1:{ipc.port}/api/v1/runtime/capabilities"
                    try:
                        try:
                            with urllib.request.urlopen(url, timeout=2.0) as response:
                                self.assertIn(response.status, (200, 401, 403))
                        except urllib.error.HTTPError as exc:
                            self.assertIn(exc.code, (401, 403))
                        coordinator = ShutdownCoordinator(ipc=ipc, worker=worker)
                        result = coordinator.shutdown()
                        self.assertTrue(result["stopped"], result)
                        self.assertIsNone(worker.ser)
                        self.assertIsNone(ipc._server)
                        self.assertTrue(broker._closed)
                        self.assertIsNone(ipc.security_store)
                    finally:
                        if ipc._server is not None:
                            ipc.begin_shutdown()
                            ipc.wait_for_shutdown(timeout=3.0)
                        if not broker._closed:
                            broker.close(timeout=3.0)
            leftovers = [
                thread.name for thread in threading.enumerate()
                if thread.name.startswith(("AirBridgeHTTPServer", "AgentExecutionRelease-"))
            ]
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
