"""Deterministic graceful-shutdown and serial reconnect regression tests."""

from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from protocol import ABFPFrame, FrameParser, FrameType
from request_tracker import RequestTracker
from serial_worker import SerialWorker


class _Signal:
    def emit(self, *args, **kwargs):
        pass


class _FakePort:
    def __init__(self, *, fail_read=False, fail_write=False):
        self.is_open = True
        self.fail_read = fail_read
        self.fail_write = fail_write
        self.closed = False

    @property
    def in_waiting(self):
        if self.fail_read:
            self.fail_read = False
            raise OSError("simulated serial unplug during read")
        return 0

    def read(self, size):
        return b""

    def write(self, payload):
        if self.fail_write:
            self.fail_write = False
            raise OSError("simulated serial unplug during write")
        return len(payload)

    def close(self):
        self.closed = True
        self.is_open = False


class _FailClosePort:
    def __init__(self):
        self.is_open = True
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        raise OSError("simulated driver close failure")


def _worker_with_port(port):
    worker = SerialWorker.__new__(SerialWorker)
    worker._ensure_shutdown_state()
    worker.running = True
    worker.ser = port
    worker.lock = threading.Lock()
    worker.parser = FrameParser()
    worker.pending_dup_acks = []
    worker.sig = SimpleNamespace(
        sig_rx_log=_Signal(),
        sig_connected=_Signal(),
        sig_tx_activity=_Signal(),
        sig_rx_activity=_Signal(),
    )
    worker.request_tracker = SimpleNamespace(fail_all_pending=lambda *_: None)
    worker.session_protocol_lock = threading.RLock()
    worker._reset_session_peer_status = lambda *_: None
    worker._start_auto_session_negotiation = lambda: None
    return worker


class SerialWorkerShutdownRegressionTests(unittest.TestCase):
    def _assert_transient_io_error_keeps_worker_alive(self, *, fail_read, fail_write):
        first_port = _FakePort(fail_read=fail_read, fail_write=fail_write)
        worker = _worker_with_port(first_port)
        if fail_write:
            worker.tx_low_queue.put(ABFPFrame(FrameType.TEXT_MSG, 1, b"queued"))

        worker.start()
        deadline = time.monotonic() + 1.0
        while worker.ser is not None and time.monotonic() < deadline:
            time.sleep(0.005)

        self.assertIsNone(worker.ser, "failed serial port should be disconnected")
        self.assertTrue(first_port.closed)
        self.assertTrue(worker.is_alive(), "transient I/O failure must not terminate Worker")

        replacement = _FakePort()
        with patch("serial_worker.serial.Serial", return_value=replacement):
            result = worker.connect_serial("COM_TEST", 115200)
        self.assertTrue(result["success"], result)
        self.assertIs(worker.ser, replacement)

        # Stop the test thread directly; the production shutdown coordinator
        # exercises stop()/Drain separately.
        with worker._shutdown_condition:
            worker.running = False
            worker._shutdown_condition.notify_all()
        worker.join(timeout=1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(replacement.closed)

    def test_background_task_admission_closes_and_drain_waits_for_registered_task(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        entered = threading.Event()
        release = threading.Event()

        def blocked_task():
            entered.set()
            release.wait(timeout=1.0)

        task = worker._start_background_task(blocked_task)
        self.assertIsNotNone(task)
        self.assertTrue(entered.wait(timeout=0.5))
        self.assertEqual(worker._active_background_tasks, 1)

        with worker._shutdown_condition:
            worker.shutting_down = True
            worker._shutdown_event.set()
        self.assertIsNone(worker._start_background_task(lambda: None))

        result = []
        waiter = threading.Thread(
            target=lambda: result.append(worker.wait_for_idle(timeout=1.0))
        )
        waiter.start()
        time.sleep(0.03)
        self.assertTrue(waiter.is_alive())

        release.set()
        waiter.join(timeout=1.0)
        self.assertEqual(result, [True])
        self.assertEqual(worker._active_background_tasks, 0)
        self.assertFalse(worker._background_threads)
        self.assertFalse(task.is_alive())

    def test_new_inbound_shell_request_is_rejected_after_shutdown_gate(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.shutting_down = True
        sent = []
        worker.send_frame = lambda kind, payload=b"": sent.append((kind, payload))
        request = b'{"request_id":"00000000-0000-4000-8000-000000000001"}'

        rejected = worker._incoming_frame_is_rejected_during_shutdown(
            ABFPFrame(FrameType.SHELL_EXEC, 7, request)
        )

        self.assertTrue(rejected)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], FrameType.SHELL_RESULT)

    def test_read_error_disconnects_but_worker_can_reconnect(self):
        self._assert_transient_io_error_keeps_worker_alive(
            fail_read=True, fail_write=False
        )

    def test_write_error_disconnects_but_worker_can_reconnect(self):
        self._assert_transient_io_error_keeps_worker_alive(
            fail_read=False, fail_write=True
        )

    def _wait_for_pending_fs_request(self, worker):
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            with worker.fs_pending_lock:
                if worker.fs_pending_requests:
                    return
            time.sleep(0.005)
        self.fail("outbound FS/RFS request was not admitted")

    def test_shutdown_wakes_and_drains_pending_fs_sync_caller(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.send_frame = lambda *_args, **_kwargs: None
        result = []
        caller = threading.Thread(
            target=lambda: result.append(
                worker.send_fs_request_sync({"action": "eda_versions"}, timeout=5.0)
            )
        )
        caller.start()
        self._wait_for_pending_fs_request(worker)
        drain_result = []
        drain = threading.Thread(
            target=lambda: drain_result.append(worker.wait_for_idle(timeout=1.0))
        )
        drain.start()
        time.sleep(0.03)
        self.assertTrue(drain.is_alive())

        worker.begin_shutdown()
        caller.join(timeout=1.0)
        drain.join(timeout=1.0)

        self.assertFalse(caller.is_alive())
        self.assertEqual(result[0]["request_state"], "unknown")
        self.assertEqual(drain_result, [True])
        self.assertFalse(worker.fs_pending_requests)

    def test_shutdown_wakes_and_drains_pending_rfs_sync_caller(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.request_tracker = RequestTracker()
        worker.send_frame = lambda *_args, **_kwargs: None
        request = {
            "request_id": str(uuid.uuid4()),
            "rfs_action": "stat",
            "root_id": "workspace",
            "relative_path": "pending.txt",
        }
        result = []
        caller = threading.Thread(
            target=lambda: result.append(
                worker.send_rfs_request_sync(request, timeout=5.0)
            )
        )
        caller.start()
        self._wait_for_pending_fs_request(worker)
        drain_result = []
        drain = threading.Thread(
            target=lambda: drain_result.append(worker.wait_for_idle(timeout=1.0))
        )
        drain.start()
        time.sleep(0.03)
        self.assertTrue(drain.is_alive())

        worker.begin_shutdown()
        caller.join(timeout=1.0)
        drain.join(timeout=1.0)

        self.assertFalse(caller.is_alive())
        self.assertEqual(result[0]["request_state"], "unknown")
        self.assertEqual(drain_result, [True])
        self.assertFalse(worker.fs_pending_requests)
        self.assertEqual(worker._active_outbound_waiters, 0)
        self.assertEqual(worker._active_outbound_waiters, 0)

    def test_shutdown_discards_undeliverable_tx_only_after_producers_idle(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.ser = None
        worker.tx_high_queue.put(object())
        worker.tx_low_queue.put(object())
        entered = threading.Event()
        release = threading.Event()
        worker._start_background_task(
            lambda: (entered.set(), release.wait(timeout=1.0))
        )
        self.assertTrue(entered.wait(timeout=0.5))
        with worker._shutdown_condition:
            worker.shutting_down = True
            worker._shutdown_event.set()

        waiter_done = threading.Event()
        result = []

        def wait_for_idle():
            result.append(worker.wait_for_idle(timeout=1.0))
            waiter_done.set()

        waiter = threading.Thread(target=wait_for_idle)
        waiter.start()
        time.sleep(0.03)
        self.assertFalse(waiter_done.is_set())
        self.assertEqual(worker.tx_high_queue.qsize(), 1)
        self.assertEqual(worker.tx_low_queue.qsize(), 1)

        release.set()
        waiter.join(timeout=1.0)
        self.assertTrue(waiter_done.is_set())
        self.assertEqual(result, [True])
        self.assertTrue(worker.tx_high_queue.empty())
        self.assertTrue(worker.tx_low_queue.empty())
        self.assertEqual(worker._tx_dropped_on_shutdown, 2)

    def test_disconnect_closes_and_removes_partial_rx_file_and_notifies(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = os.path.join(temp_dir, "_temp_partial.bin")
            with open(temp_path, "wb") as stream:
                stream.write(b"partial")
            handle = open(temp_path, "ab")

            worker = SerialWorker.__new__(SerialWorker)
            worker._ensure_shutdown_state()
            worker.rx_file_handle = handle
            worker.rx_target_dir = temp_dir
            worker.rx_file_name = "partial.bin"

            waiter_ready = threading.Event()
            waiter_notified = threading.Event()

            def wait_for_cleanup_notification():
                with worker._shutdown_condition:
                    waiter_ready.set()
                    if worker._shutdown_condition.wait(timeout=1.0):
                        waiter_notified.set()

            waiter = threading.Thread(target=wait_for_cleanup_notification)
            waiter.start()
            self.assertTrue(waiter_ready.wait(timeout=0.5))
            worker._abort_rx_file_receive("test disconnect")
            waiter.join(timeout=1.0)

            self.assertTrue(handle.closed)
            self.assertIsNone(worker.rx_file_handle)
            self.assertFalse(os.path.exists(temp_path))
            self.assertFalse(worker._rx_file_finalizing)
            self.assertTrue(waiter_notified.is_set())

    def test_external_disconnect_defers_rx_handle_cleanup_to_worker_thread(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = os.path.join(temp_dir, "_temp_disconnect.bin")
            with open(temp_path, "wb") as stream:
                stream.write(b"partial")
            handle = open(temp_path, "ab")
            port = _FakePort()
            worker = _worker_with_port(port)
            worker.rx_file_handle = handle
            worker.rx_target_dir = temp_dir
            worker.rx_file_name = "disconnect.bin"
            worker.start()

            worker.disconnect_serial()

            deadline = time.monotonic() + 1.0
            while not handle.closed and time.monotonic() < deadline:
                time.sleep(0.005)

            self.assertTrue(handle.closed)
            self.assertFalse(os.path.exists(temp_path))
            self.assertTrue(port.closed)
            self.assertTrue(worker.is_alive())
            self.assertTrue(worker.stop(timeout=1.0))

    def test_stop_timeout_does_not_force_close_live_worker_or_serial(self):
        port = _FakePort()
        worker = _worker_with_port(port)
        entered = threading.Event()
        release = threading.Event()
        worker._start_background_task(
            lambda: (entered.set(), release.wait(timeout=2.0))
        )
        self.assertTrue(entered.wait(timeout=0.5))
        worker.start()

        self.assertFalse(worker.stop(timeout=0.05))
        self.assertTrue(worker.is_alive())
        self.assertIs(worker.ser, port)
        self.assertTrue(port.is_open)

        release.set()
        self.assertTrue(worker.stop(timeout=1.0))
        self.assertFalse(worker.is_alive())
        self.assertTrue(port.closed)

    def test_shutdown_aborts_incomplete_rx_without_waiting_for_file_end(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = os.path.join(temp_dir, "_temp_incomplete.bin")
            handle = open(temp_path, "wb")
            worker = _worker_with_port(_FakePort())
            worker.rx_file_handle = handle
            worker.rx_target_dir = temp_dir
            worker.rx_file_name = "incomplete.bin"
            worker.session_pending_handshakes = {}
            worker.session_negotiation_operation = None
            worker.session_auto_negotiation_generation = None
            worker.session_peer_status = {"state": "disconnected"}
            worker._new_session_peer_status = lambda state, **kwargs: {"state": state}

            worker.start()
            worker.begin_shutdown()
            self.assertTrue(worker.wait_for_idle(timeout=1.0))
            self.assertTrue(handle.closed)
            self.assertFalse(os.path.exists(temp_path))
            self.assertTrue(worker.stop(timeout=1.0))
            self.assertFalse(worker.is_alive())

    def test_file_end_and_abort_notify_rx_drain_waiters(self):
        for frame_type, filename in (
            (FrameType.FILE_END, "complete.bin"),
            (FrameType.FILE_ABORT, "aborted.bin"),
        ):
            with self.subTest(frame_type=frame_type), tempfile.TemporaryDirectory() as temp_dir:
                temp_path = os.path.join(temp_dir, f"_temp_{filename}")
                with open(temp_path, "wb") as stream:
                    stream.write(b"payload")
                handle = open(temp_path, "r+b")

                worker = SerialWorker.__new__(SerialWorker)
                worker._ensure_shutdown_state()
                worker.session_protocol_lock = threading.RLock()
                worker.session_last_peer_message_at = None
                worker.session_last_peer_message_monotonic = None
                worker.rx_file_handle = handle
                worker.rx_file_name = filename
                worker.rx_target_dir = temp_dir
                worker.rx_filesize = 7
                worker.sig = SimpleNamespace(
                    sig_rx_log=_Signal(),
                    sig_file_done=_Signal(),
                    sig_file_aborted=_Signal(),
                )
                sent_frames = []
                worker.send_frame = lambda kind, payload=b"": sent_frames.append((kind, payload))

                waiter_ready = threading.Event()
                waiter_notified = threading.Event()

                def wait_for_rx_notification():
                    with worker._shutdown_condition:
                        waiter_ready.set()
                        if worker._shutdown_condition.wait(timeout=1.0):
                            waiter_notified.set()

                waiter = threading.Thread(target=wait_for_rx_notification)
                waiter.start()
                self.assertTrue(waiter_ready.wait(timeout=0.5))
                worker._handle_incoming_frame(ABFPFrame(frame_type, 1, b""))
                waiter.join(timeout=1.0)

                self.assertTrue(waiter_notified.is_set())
                self.assertIsNone(worker.rx_file_handle)
                self.assertFalse(worker._rx_file_finalizing)
                if frame_type == FrameType.FILE_END:
                    self.assertTrue(os.path.exists(os.path.join(temp_dir, filename)))
                    self.assertEqual(sent_frames[0][0], FrameType.ACK)
                else:
                    self.assertFalse(os.path.exists(temp_path))
                self.assertTrue(handle.closed)

    def test_finalizer_retains_serial_handle_when_close_fails(self):
        port = _FailClosePort()
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.ser = port
        worker.sig = SimpleNamespace(sig_connected=_Signal(), sig_rx_log=_Signal())
        worker._reset_session_peer_status = lambda *_: None

        self.assertFalse(worker.stop(timeout=0.1))

        self.assertIs(worker.ser, port)
        self.assertEqual(port.close_calls, 1)
        self.assertIn("simulated driver close failure", worker._resource_finalize_error)


if __name__ == "__main__":
    unittest.main()
