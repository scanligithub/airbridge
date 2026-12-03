"""Deterministic graceful-shutdown and serial reconnect regression tests."""

from __future__ import annotations

import json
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


class _BlockingCloseHandle:
    def __init__(self, wrapped, entered, release):
        self._wrapped = wrapped
        self._entered = entered
        self._release = release

    def __getattr__(self, name):
        return getattr(self._wrapped, name)

    def close(self):
        self._entered.set()
        if not self._release.wait(timeout=1.0):
            raise AssertionError("test did not release blocked close()")
        self._wrapped.close()


class _ControlledAckEvent:
    def __init__(self):
        self.wait_entered = threading.Event()
        self.release = threading.Event()

    def clear(self):
        pass

    def wait(self, timeout=None):
        self.wait_entered.set()
        return self.release.wait(timeout=timeout)

    def set(self):
        self.release.set()


class _FailClosePort:
    def __init__(self):
        self.is_open = True
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        raise OSError("simulated driver close failure")


def _worker_with_port(port):
    worker = SerialWorker.__new__(SerialWorker)
    # The helper starts this object with Thread.start(), so initialize the
    # threading.Thread base state even though SerialWorker.__init__ is bypassed.
    threading.Thread.__init__(worker)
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


    def test_file_start_racing_shutdown_closes_unpublished_handle_and_drains(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            worker = SerialWorker.__new__(SerialWorker)
            worker._ensure_shutdown_state()
            worker.default_recv_dir = temp_dir
            worker.rx_nak_sent_time = {}
            worker.session_protocol_lock = threading.RLock()
            worker.session_last_peer_message_at = None
            worker.session_last_peer_message_monotonic = None
            sent = []
            worker.send_frame = lambda kind, payload=b"": sent.append((kind, payload))

            opened = threading.Event()
            release_open = threading.Event()
            opened_handles = []
            original_open = open

            def blocking_open(path, mode="r", *args, **kwargs):
                handle = original_open(path, mode, *args, **kwargs)
                opened_handles.append(handle)
                opened.set()
                if not release_open.wait(timeout=1.0):
                    raise AssertionError("test did not release FILE_START open")
                return handle

            frame = ABFPFrame(
                FrameType.FILE_START,
                1,
                json.dumps({
                    "filename": "race.bin",
                    "filesize": 4,
                    "chunk_size": 4,
                    "total_chunks": 1,
                    "dest_dir": "",
                }).encode("utf-8"),
            )
            errors = []
            handler = threading.Thread(
                target=lambda: self._capture_thread_error(
                    errors, worker._handle_incoming_frame, frame
                )
            )

            with patch("builtins.open", side_effect=blocking_open):
                handler.start()
                self.assertTrue(opened.wait(timeout=0.5))
                worker.begin_shutdown()
                drained = []
                waiter = threading.Thread(
                    target=lambda: drained.append(worker.wait_for_idle(timeout=1.0))
                )
                waiter.start()
                time.sleep(0.03)
                self.assertTrue(waiter.is_alive(), "Drain must wait for FILE_START admission")
                release_open.set()
                handler.join(timeout=1.0)
                waiter.join(timeout=1.0)

            self.assertFalse(handler.is_alive())
            self.assertFalse(waiter.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(drained, [True])
            self.assertTrue(opened_handles[0].closed)
            self.assertFalse(os.path.exists(os.path.join(temp_dir, "_temp_race.bin")))
            self.assertIsNone(worker.rx_file_handle)
            self.assertEqual(worker._active_inbound_frames, 0)
            self.assertIn((FrameType.FILE_ABORT, b"WORKER_SHUTTING_DOWN"), sent)

    def _capture_thread_error(self, errors, target, *args):
        try:
            target(*args)
        except BaseException as exc:
            errors.append(exc)

    def test_inbound_shell_kill_admitted_before_shutdown_is_counted_until_response(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.session_protocol_lock = threading.RLock()
        worker.session_last_peer_message_at = None
        worker.session_last_peer_message_monotonic = None
        entered = threading.Event()
        release = threading.Event()
        sent = []

        def kill_task(**kwargs):
            entered.set()
            if not release.wait(timeout=1.0):
                raise AssertionError("test did not release Shell kill")
            return {"success": True, "task_id": kwargs.get("task_id")}

        worker.shell_engine = SimpleNamespace(kill_task=kill_task)
        worker.send_frame = lambda kind, payload=b"": sent.append((kind, payload))
        frame = ABFPFrame(
            FrameType.SHELL_KILL,
            2,
            b'{"task_id":"task-1","pid":0}',
        )
        errors = []
        handler = threading.Thread(
            target=lambda: self._capture_thread_error(
                errors, worker._handle_incoming_frame, frame
            )
        )
        handler.start()
        self.assertTrue(entered.wait(timeout=0.5))

        worker.begin_shutdown()
        drained = []
        waiter = threading.Thread(
            target=lambda: drained.append(worker.wait_for_idle(timeout=1.0))
        )
        waiter.start()
        time.sleep(0.03)
        self.assertTrue(waiter.is_alive(), "Drain must wait for synchronous inbound work")

        release.set()
        handler.join(timeout=1.0)
        waiter.join(timeout=1.0)
        self.assertFalse(handler.is_alive())
        self.assertFalse(waiter.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(drained, [True])
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], FrameType.SHELL_RESULT)
        self.assertEqual(worker._active_inbound_frames, 0)

    def test_shutdown_rejection_response_remains_inbound_inflight_until_enqueued(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        entered = threading.Event()
        release = threading.Event()
        sent = []

        def blocking_send(kind, payload=b""):
            entered.set()
            if not release.wait(timeout=1.0):
                raise AssertionError("test did not release rejection response")
            sent.append((kind, payload))

        worker.send_frame = blocking_send
        worker.begin_shutdown()
        frame = ABFPFrame(
            FrameType.SHELL_EXEC,
            3,
            b'{"request_id":"00000000-0000-4000-8000-000000000001"}',
        )
        errors = []
        handler = threading.Thread(
            target=lambda: self._capture_thread_error(
                errors, worker._handle_incoming_frame, frame
            )
        )
        handler.start()
        self.assertTrue(entered.wait(timeout=0.5))

        drained = []
        waiter = threading.Thread(
            target=lambda: drained.append(worker.wait_for_idle(timeout=1.0))
        )
        waiter.start()
        time.sleep(0.03)
        self.assertTrue(waiter.is_alive(), "Drain must include rejection response submission")

        release.set()
        handler.join(timeout=1.0)
        waiter.join(timeout=1.0)
        self.assertEqual(errors, [])
        self.assertEqual(drained, [True])
        self.assertEqual(sent[0][0], FrameType.SHELL_RESULT)
        self.assertEqual(worker._active_inbound_frames, 0)

    def test_file_end_and_abort_racing_shutdown_finish_rx_cleanup_before_drain(self):
        for frame_type, filename in (
            (FrameType.FILE_END, "complete.bin"),
            (FrameType.FILE_ABORT, "aborted.bin"),
        ):
            with self.subTest(frame_type=frame_type), tempfile.TemporaryDirectory() as temp_dir:
                temp_path = os.path.join(temp_dir, f"_temp_{filename}")
                with open(temp_path, "wb") as stream:
                    stream.write(b"payload")
                entered = threading.Event()
                release = threading.Event()
                wrapped = open(temp_path, "r+b")
                handle = _BlockingCloseHandle(wrapped, entered, release)

                worker = SerialWorker.__new__(SerialWorker)
                worker._ensure_shutdown_state()
                worker._started = threading.Event()
                worker._started.set()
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
                sent = []
                worker.send_frame = lambda kind, payload=b"": sent.append((kind, payload))
                errors = []
                handler = threading.Thread(
                    target=lambda: self._capture_thread_error(
                        errors, worker._handle_incoming_frame,
                        ABFPFrame(frame_type, 4, b"")
                    )
                )
                handler.start()
                self.assertTrue(entered.wait(timeout=0.5))
                worker.begin_shutdown()

                drained = []
                waiter = threading.Thread(
                    target=lambda: drained.append(worker.wait_for_idle(timeout=1.0))
                )
                waiter.start()
                time.sleep(0.03)
                self.assertTrue(waiter.is_alive(), "Drain must wait for RX finalization")

                release.set()
                handler.join(timeout=1.0)
                waiter.join(timeout=1.0)
                self.assertEqual(errors, [])
                self.assertEqual(drained, [True])
                self.assertIsNone(worker.rx_file_handle)
                self.assertFalse(worker._rx_file_finalizing)
                self.assertFalse(worker._rx_shutdown_abort_requested)
                self.assertFalse(worker._rx_abort_notify_peer)
                self.assertEqual(worker._active_inbound_frames, 0)
                if frame_type == FrameType.FILE_END:
                    self.assertTrue(os.path.exists(os.path.join(temp_dir, filename)))
                    self.assertEqual(sent[-1][0], FrameType.ACK)
                else:
                    self.assertFalse(os.path.exists(temp_path))
                    self.assertFalse(sent)

    def test_abort_file_send_wakes_ack_wait_without_false_success(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.ack_event = _ControlledAckEvent()
        result = []
        waiter = threading.Thread(
            target=lambda: result.append(
                worker._wait_for_ack(b"END_ACK", timeout=1.0, max_retries=1)
            )
        )
        waiter.start()
        self.assertTrue(worker.ack_event.wait_entered.wait(timeout=0.5))

        worker.abort_file_send(force=True)
        waiter.join(timeout=1.0)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(result, [False])

    def test_send_fs_request_sync_cleans_pending_entry_when_payload_pack_fails(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        with patch(
            "serial_worker.FSEngine.pack_payload",
            side_effect=ValueError("simulated serialization failure"),
        ):
            result = worker.send_fs_request_sync({"action": "eda_versions"})

        self.assertFalse(result["success"])
        self.assertEqual(result["request_state"], "unknown")
        self.assertEqual(result["error"]["code"], "TRANSPORT_SUBMISSION_UNKNOWN")
        self.assertFalse(worker.fs_pending_requests)

    def test_connect_serial_open_does_not_hold_shutdown_condition(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.request_tracker = SimpleNamespace(fail_all_pending=lambda *_: None)
        worker._reset_session_peer_status = lambda *_: None
        worker._start_auto_session_negotiation = lambda: None
        worker.sig = SimpleNamespace(sig_connected=_Signal())
        port = _FakePort()
        open_entered = threading.Event()
        release_open = threading.Event()

        def blocking_serial(*args, **kwargs):
            open_entered.set()
            if not release_open.wait(timeout=1.0):
                raise AssertionError("test did not release serial open")
            return port

        results = []
        with patch("serial_worker.serial.Serial", side_effect=blocking_serial):
            connector = threading.Thread(
                target=lambda: results.append(worker.connect_serial("COM_TEST", 115200))
            )
            connector.start()
            self.assertTrue(open_entered.wait(timeout=0.5))

            shutdown_done = threading.Event()
            shutdown = threading.Thread(
                target=lambda: (worker.begin_shutdown(), shutdown_done.set())
            )
            shutdown.start()
            self.assertTrue(
                shutdown_done.wait(timeout=0.5),
                "begin_shutdown must not wait for the serial driver open call",
            )

            release_open.set()
            connector.join(timeout=1.0)
            shutdown.join(timeout=1.0)

        self.assertFalse(connector.is_alive())
        self.assertFalse(shutdown.is_alive())
        self.assertEqual(results[0]["state"], "shutting_down")
        self.assertTrue(port.closed)
        self.assertIsNone(worker.ser)
        self.assertEqual(worker._active_connection_attempts, 0)
        self.assertTrue(worker.wait_for_idle(timeout=0.5))

    def test_session_hello_frame_is_enqueued_after_releasing_worker_lock(self):
        worker = SerialWorker.__new__(SerialWorker)
        worker._ensure_shutdown_state()
        worker.ser = _FakePort()
        worker.session_protocol_lock = threading.RLock()
        worker.session_link_generation = 1
        worker.session_handshake_timeout = 1.0
        worker.session_pending_limit = 8
        worker.session_pending_handshakes = {}
        worker.session_negotiation_operation = {
            "operation_id": "op-1",
            "generation": 1,
            "phase": "retry_wait",
            "owner": "manual",
        }
        worker.session_peer_status = {"last_successful_handshake_at": None}
        worker._new_session_peer_status = lambda state, **kwargs: {"state": state, **kwargs}
        send_lock_results = []

        def send_frame(kind, payload):
            acquired = worker.lock.acquire(timeout=0.1)
            send_lock_results.append(acquired)
            if acquired:
                worker.lock.release()

        worker.send_frame = send_frame
        result = worker._begin_session_negotiation_attempt_admitted(
            generation=1, operation_id="op-1", timeout=1.0
        )

        self.assertTrue(result["success"])
        self.assertEqual(send_lock_results, [True])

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



    def test_failed_serial_close_can_be_retried(self):
        port = _FailClosePort()
        worker = _worker_with_port(port)
        worker._finalize_worker_resources()
        self.assertIs(worker.ser, port)
        self.assertIsNotNone(worker._resource_finalize_error)
        self.assertFalse(worker._resources_finalized)
        port.close = lambda: setattr(port, "is_open", False)
        worker._finalize_worker_resources()
        self.assertIsNone(worker.ser)
        self.assertIsNone(worker._resource_finalize_error)
        self.assertTrue(worker._resources_finalized)


if __name__ == "__main__":
    unittest.main()
