"""Pure-Python coordinator for ordered, retryable AirBridge shutdown.

No Qt, GUI, or EDA modules are imported here. The coordinator owns only the
ordering of existing component lifecycle APIs and emits redacted diagnostics.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, Optional


class ShutdownCoordinator:
    RUNNING = "RUNNING"
    QUIESCING = "QUIESCING"
    DRAINING = "DRAINING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    SHUTDOWN_BLOCKED = "SHUTDOWN_BLOCKED"

    def __init__(
        self,
        *,
        ipc: Any,
        worker: Any,
        broker: Any = None,
        http_timeout: float = 5.0,
        worker_drain_timeout: float = 15.0,
        worker_stop_timeout: float = 5.0,
        broker_timeout: float = 10.0,
    ) -> None:
        self.ipc = ipc
        self.worker = worker
        self.broker = broker if broker is not None else getattr(worker, "request_broker", None)
        self.timeouts = {
            "http": max(0.0, float(http_timeout)),
            "worker_drain": max(0.0, float(worker_drain_timeout)),
            "worker_stop": max(0.0, float(worker_stop_timeout)),
            "broker": max(0.0, float(broker_timeout)),
        }
        self._state_lock = threading.RLock()
        self._run_lock = threading.Lock()
        self._state = self.RUNNING
        self._completed = set()
        self._components: Dict[str, Dict[str, Any]] = {}

    @property
    def state(self) -> str:
        with self._state_lock:
            return self._state

    def shutdown(self) -> Dict[str, Any]:
        """Serialize shutdown attempts; a blocked attempt can be safely retried."""
        with self._run_lock:
            with self._state_lock:
                if self._state == self.STOPPED:
                    return self._result(True, "complete", None)
                self._state = self.QUIESCING

            result = self._http_stage()
            if result is not None:
                return result

            with self._state_lock:
                self._state = self.DRAINING
            result = self._worker_stage()
            if result is not None:
                return result

            with self._state_lock:
                self._state = self.STOPPING
            result = self._broker_stage()
            if result is not None:
                return result

            with self._state_lock:
                self._state = self.STOPPED
            return self._result(True, "complete", None)

    def _http_stage(self) -> Optional[Dict[str, Any]]:
        if "http" in self._completed:
            return None
        started = time.monotonic()
        try:
            begin = getattr(self.ipc, "begin_shutdown", None)
            wait = getattr(self.ipc, "wait_for_shutdown", None)
            if callable(begin) and callable(wait):
                begin()
                outcome = wait(timeout=self.timeouts["http"])
                if not isinstance(outcome, dict) or outcome.get("stopped") is not True:
                    error = outcome.get("error") if isinstance(outcome, dict) else None
                    return self._blocked(
                        "http", error or "HTTP handlers/release waiters have not drained",
                        started, outcome,
                    )
            else:
                # Compatibility for old injected GUI smoke-test doubles.
                stop = getattr(self.ipc, "stop", None)
                if not callable(stop):
                    raise RuntimeError("HTTP server exposes no shutdown lifecycle API")
                stop(timeout=self.timeouts["http"])
            self._completed.add("http")
            self._components["http"] = {
                "state": "STOPPED", "elapsed_ms": self._elapsed(started), "error": None
            }
            return None
        except Exception as exc:
            return self._blocked("http", f"{type(exc).__name__}: {exc}", started)

    def _worker_stage(self) -> Optional[Dict[str, Any]]:
        if "worker" in self._completed:
            return None
        started = time.monotonic()
        try:
            begin = getattr(self.worker, "begin_shutdown", None)
            if callable(begin):
                begin()
            wait_idle = getattr(self.worker, "wait_for_idle", None)
            if not callable(wait_idle):
                raise RuntimeError("SerialWorker exposes no wait_for_idle()")
            if wait_idle(timeout=self.timeouts["worker_drain"]) is not True:
                return self._blocked(
                    "worker_drain", "SerialWorker did not drain admitted work", started
                )

            stop = getattr(self.worker, "stop", None)
            if not callable(stop):
                raise RuntimeError("SerialWorker exposes no stop()")
            if stop(timeout=self.timeouts["worker_stop"]) is not True:
                return self._blocked(
                    "worker_stop", "SerialWorker.stop() did not confirm finalization", started
                )

            is_alive = getattr(self.worker, "is_alive", None)
            if callable(is_alive) and is_alive():
                return self._blocked("worker_stop", "SerialWorker thread is still alive", started)
            if getattr(self.worker, "ser", None) is not None:
                return self._blocked("worker_stop", "Serial port handle remains attached", started)
            finalize_error = getattr(self.worker, "_resource_finalize_error", None)
            if finalize_error:
                return self._blocked("worker_stop", str(finalize_error), started)

            self._completed.add("worker")
            self._components["worker"] = {
                "state": "STOPPED", "elapsed_ms": self._elapsed(started), "error": None
            }
            return None
        except Exception as exc:
            return self._blocked("worker", f"{type(exc).__name__}: {exc}", started)

    def _broker_stage(self) -> Optional[Dict[str, Any]]:
        if "broker" in self._completed:
            return None
        started = time.monotonic()
        broker = self.broker
        if broker is None:
            self._completed.add("broker")
            self._components["broker"] = {
                "state": "NOT_PRESENT", "elapsed_ms": self._elapsed(started), "error": None
            }
            return None

        begin = getattr(broker, "begin_shutdown", None)
        wait_idle = getattr(broker, "wait_for_idle", None)
        close = getattr(broker, "close", None)
        if not (callable(begin) and callable(wait_idle) and callable(close)):
            # Old GUI-only stubs have no durable broker and no SQLite resource.
            self._completed.add("broker")
            self._components["broker"] = {
                "state": "NOT_IMPLEMENTED_BY_STUB",
                "elapsed_ms": self._elapsed(started), "error": None
            }
            return None
        try:
            begin()
            if wait_idle(timeout=self.timeouts["broker"]) is not True:
                return self._blocked(
                    "broker_drain", "RequestBroker execute/heartbeat work is still active", started
                )
            if close(timeout=self.timeouts["broker"]) is not True:
                return self._blocked(
                    "broker_close", "RequestBroker did not confirm SQLite closure", started
                )
            self._completed.add("broker")
            self._components["broker"] = {
                "state": "STOPPED", "elapsed_ms": self._elapsed(started), "error": None
            }
            return None
        except Exception as exc:
            return self._blocked("broker", f"{type(exc).__name__}: {exc}", started)

    def _blocked(
        self, phase: str, error: str, started: float, outcome: Any = None
    ) -> Dict[str, Any]:
        self._components[phase] = {
            "state": "SHUTDOWN_BLOCKED",
            "elapsed_ms": self._elapsed(started),
            "error": str(error),
        }
        with self._state_lock:
            self._state = self.SHUTDOWN_BLOCKED
        return self._result(False, phase, str(error), outcome)

    @staticmethod
    def _elapsed(started: float) -> float:
        return round((time.monotonic() - started) * 1000.0, 3)

    def _alive_threads(self) -> list[str]:
        names = set()
        for component in (self.ipc, self.worker, self.broker):
            if component is None:
                continue
            server_thread = getattr(component, "_server_thread", None)
            if server_thread is not None and server_thread.is_alive():
                names.add(server_thread.name)
            for attr in ("_release_threads", "_background_threads", "_heartbeat_threads"):
                for thread in getattr(component, attr, ()) or ():
                    if thread.is_alive():
                        names.add(thread.name)
            is_alive = getattr(component, "is_alive", None)
            if callable(is_alive) and is_alive():
                names.add(getattr(component, "name", "SerialWorker"))
        return sorted(names)

    def _pending_request_ids(self) -> list[str]:
        tracker = getattr(self.worker, "request_tracker", None)
        records = getattr(tracker, "_records", None)
        lock = getattr(tracker, "_lock", None)
        if not isinstance(records, dict):
            return []

        def collect() -> list[str]:
            return sorted(
                request_id for request_id, record in records.items()
                if isinstance(record, dict)
                and record.get("state") in ("pending", "accepted")
            )

        if lock is None:
            return collect()
        with lock:
            return collect()

    def _resources(self) -> Dict[str, Any]:
        return {
            "serial_port_closed": getattr(self.worker, "ser", None) is None,
            "http_listener_closed": getattr(self.ipc, "_server", None) is None,
            "security_store_closed": getattr(self.ipc, "security_store", None) is None,
            "request_broker_sqlite_closed": (
                getattr(self.broker, "_closed", True) is True
                if self.broker is not None else True
            ),
        }

    def _result(
        self, stopped: bool, phase: str, error: Optional[str], outcome: Any = None
    ) -> Dict[str, Any]:
        if isinstance(outcome, dict):
            details = {
                key: outcome[key]
                for key in (
                    "active_handlers", "active_release_threads",
                    "alive_release_thread_names", "listener_open",
                    "security_store_open", "elapsed_ms",
                )
                if key in outcome
            }
            if details:
                self._components["http_details"] = details
        return {
            "state": self.STOPPED if stopped else self.SHUTDOWN_BLOCKED,
            "stopped": bool(stopped),
            "phase": phase,
            "components": {key: dict(value) for key, value in self._components.items()},
            "alive_threads": self._alive_threads(),
            "pending_request_ids": self._pending_request_ids(),
            "resources": self._resources(),
            "error": error,
            "retryable": not stopped,
        }
