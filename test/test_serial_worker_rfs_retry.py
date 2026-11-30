# test_serial_worker_rfs_retry.py
# -*- coding: utf-8 -*-
import os
import sys
import tempfile
import types
import unittest
import uuid

# The integration exercises frame dispatch and broker correlation, not the
# physical serial driver. Keep pyserial optional in this focused test module.
try:
    import serial  # noqa: F401
except ImportError:
    serial_stub = types.ModuleType("serial")
    serial_stub.Serial = object
    sys.modules["serial"] = serial_stub

from fs_engine import FSEngine
from protocol import ABFPFrame, FrameType
from request_broker import RequestBroker
from serial_worker import SerialWorker


class _Signal:
    def emit(self, *args, **kwargs):
        pass


class _Signals:
    sig_rx_log = _Signal()
    sig_fs_response = _Signal()


class _CountingRFSService:
    def __init__(self):
        self.execution_count = 0

    def execute(self, operation, payload):
        self.execution_count += 1
        return {
            "success": True,
            "operation": operation,
            "content_base64": payload["content_base64"],
        }


class SerialWorkerRFSRetryIntegrationTests(unittest.TestCase):
    def test_timeout_conflict_then_original_payload_replays_cached_result(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            broker = RequestBroker(
                db_path=os.path.join(temp_dir, "broker.sqlite3"),
            )
            service = _CountingRFSService()
            worker = SerialWorker.__new__(SerialWorker)
            worker.sig = _Signals()
            worker.session_protocol_lock = __import__("threading").RLock()
            worker.session_last_peer_message_at = None
            worker.session_last_peer_message_monotonic = None
            worker.request_tracker = __import__(
                "request_tracker"
            ).RequestTracker()
            worker.fs_pending_lock = __import__("threading").Lock()
            worker.fs_pending_requests = {}
            delivered_responses = []
            drop_next_response = True

            def simulated_duplex_send(frame_type, payload):
                nonlocal drop_next_response
                self.assertEqual(frame_type, FrameType.FS_REQUEST)
                request = FSEngine.unpack_payload(payload)
                response = __import__(
                    "rfs_engine"
                ).dispatch_brokered_rfs_request(request, service, broker)
                if drop_next_response:
                    drop_next_response = False
                    return
                delivered_responses.append(response)
                worker._handle_incoming_frame(
                    ABFPFrame(
                        FrameType.FS_RESPONSE,
                        0,
                        FSEngine.pack_payload(response),
                    )
                )

            worker.send_frame = simulated_duplex_send
            request_id = str(uuid.uuid4())
            original = {
                "request_id": request_id,
                "rfs_action": "write",
                "root_id": "workspace",
                "relative_path": "result.bin",
                "content_base64": "b3JpZ2luYWw=",
                "mode": "create",
            }

            first = worker.send_rfs_request_sync(original, timeout=0.001)
            self.assertEqual(first["request_state"], "unknown")
            self.assertEqual(service.execution_count, 1)

            altered = dict(original, content_base64="bW9kaWZpZWQ=")
            conflict = worker.send_rfs_request_sync(altered, timeout=0.1)
            self.assertEqual(conflict["error"]["code"], "REQUEST_ID_CONFLICT")
            self.assertEqual(worker.request_tracker.get(request_id)["state"], "unknown")
            self.assertEqual(service.execution_count, 1)

            replay = worker.send_rfs_request_sync(original, timeout=0.1)
            self.assertEqual(replay["request_state"], "completed")
            self.assertTrue(replay["success"])
            self.assertEqual(service.execution_count, 1)
            self.assertEqual(len(delivered_responses), 2)
            self.assertEqual(
                delivered_responses[0]["error"]["code"], "REQUEST_ID_CONFLICT"
            )
            self.assertEqual(delivered_responses[1]["result"]["content_base64"], "b3JpZ2luYWw=")
            broker.close()


if __name__ == "__main__":
    unittest.main()
