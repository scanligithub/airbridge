# test_rfs_engine.py
# -*- coding: utf-8 -*-
import base64
import os
import subprocess
import tempfile
import unittest
import uuid

from request_broker import RequestBroker
from rfs_engine import (
    MAX_RFS_IO_BYTES,
    RFSException,
    RFSService,
    RootRegistry,
    dispatch_brokered_rfs_request,
    validate_relative_path,
)


class RFSPathValidationTests(unittest.TestCase):
    def test_empty_path_is_only_allowed_for_root_level_reads(self):
        self.assertEqual(validate_relative_path(""), ())
        with self.assertRaises(RFSException):
            validate_relative_path("", allow_root=False)

    def test_valid_relative_components_are_preserved(self):
        self.assertEqual(
            validate_relative_path("workspace/designs/board.brd"),
            ("workspace", "designs", "board.brd"),
        )

    def test_absolute_traversal_ads_device_and_ambiguous_paths_are_rejected(self):
        invalid_paths = [
            "../outside.txt",
            "a/../outside.txt",
            "/etc/passwd",
            "C:/Windows/win.ini",
            "\\\\server/share/file",
            "folder\\file.txt",
            "file.txt:stream",
            "CON",
            "CONOUT$",
            "folder/NUL.txt",
            "folder/NUL .txt",
            "file*name.txt",
            "file|name.txt",
            ".__airbridge_rfs_reserved.tmp",
            "trailing.",
            "trailing ",
            "double//separator",
            "./file.txt",
        ]
        for path in invalid_paths:
            with self.subTest(path=path):
                with self.assertRaises(RFSException):
                    validate_relative_path(path)

    def test_root_registry_rejects_invalid_records_and_duplicate_ids(self):
        valid = {
            "root_id": "workspace",
            "path": r"C:\\airbridge-data",
            "enabled": True,
            "allowed_ops": ["stat", "list", "read"],
        }
        with self.assertRaises(RFSException):
            RootRegistry([valid, valid])
        with self.assertRaises(RFSException):
            RootRegistry([{**valid, "root_id": "../workspace"}])
        with self.assertRaises(RFSException):
            RootRegistry([{**valid, "path": r"C:\\airbridge-data\\..\\Windows"}])
        with self.assertRaises(RFSException):
            RootRegistry([{**valid, "path": r"D:/AirBridge/../Windows"}])
        with self.assertRaises(RFSException):
            RootRegistry([{**valid, "path": r"C:\\"}])
        with self.assertRaises(RFSException):
            RootRegistry([{**valid, "path": r"C:\\airbridge-data:stream"}])
        with self.assertRaises(RFSException):
            RootRegistry([{**valid, "allowed_ops": ["recursive_delete"]}])
        with self.assertRaises(RFSException):
            RootRegistry([{**valid, "max_read_bytes": MAX_RFS_IO_BYTES + 1}])

    def test_rfs_service_marks_unexpected_execution_exception_unknown(self):
        from unittest.mock import patch
        import rfs_engine

        registry = RootRegistry([{
            "root_id": "workspace",
            "path": r"C:\\airbridge-data",
            "enabled": True,
            "allowed_ops": ["stat"],
        }])
        service = RFSService(registry)
        with patch.object(rfs_engine, "_WindowsPathAccess", side_effect=RuntimeError("unexpected I/O failure")):
            result = service.execute("stat", {
                "root_id": "workspace",
                "relative_path": "file.txt",
            })
        self.assertFalse(result["success"])
        self.assertEqual(result["request_state"], "unknown")
        self.assertEqual(result["error"]["code"], "RFS_INTERNAL_ERROR")

    def test_remote_root_discovery_does_not_disclose_host_paths(self):
        registry = RootRegistry([{
            "root_id": "workspace",
            "path": r"C:\\private\\engineering",
            "enabled": True,
            "allowed_ops": ["list", "read"],
        }])
        rendered = str(registry.list_roots())
        self.assertIn("workspace", rendered)
        self.assertNotIn("private", rendered)
        self.assertNotIn("C:", rendered)


@unittest.skipUnless(os.name == "nt", "Windows handle and Junction tests require Windows")
class WindowsRFSHandleTests(unittest.TestCase):
    def setUp(self):
        self.root_tmp = tempfile.TemporaryDirectory()
        self.outside_tmp = tempfile.TemporaryDirectory()
        self.root_path = self.root_tmp.name
        self.outside_path = self.outside_tmp.name
        self.registry = RootRegistry([{
            "root_id": "workspace",
            "path": self.root_path,
            "enabled": True,
            "allowed_ops": ["stat", "list", "read", "write", "mkdir", "move", "delete"],
        }])
        self.service = RFSService(self.registry)

    def tearDown(self):
        self.root_tmp.cleanup()
        self.outside_tmp.cleanup()

    def test_handle_backed_write_read_stat_list_move_and_delete(self):
        encoded = base64.b64encode(b"AirBridge RFS handle I/O").decode("ascii")
        written = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": encoded,
        })
        self.assertFalse(written["success"])
        self.assertEqual(written["error"]["code"], "NOT_FOUND")

        self.assertTrue(self.service.execute("mkdir", {
            "root_id": "workspace",
            "relative_path": "new",
        })["success"])
        written = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": encoded,
        })
        self.assertTrue(written["success"], written)
        self.assertTrue(written["atomic"])
        appended = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": base64.b64encode(b" + appended").decode("ascii"),
            "append": True,
        })
        self.assertTrue(appended["success"], appended)
        self.assertTrue(appended["atomic"])
        read = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
        })
        self.assertTrue(read["success"], read)
        self.assertEqual(
            base64.b64decode(read["content_base64"]),
            b"AirBridge RFS handle I/O + appended",
        )

        stat = self.service.execute("stat", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
        })
        self.assertTrue(stat["success"], stat)
        self.assertEqual(stat["size"], len(b"AirBridge RFS handle I/O + appended"))

        listing = self.service.execute("list", {
            "root_id": "workspace",
            "relative_path": "new",
        })
        self.assertTrue(listing["success"], listing)
        self.assertEqual([item["name"] for item in listing["items"]], ["design.txt"])

        moved = self.service.execute("move", {
            "root_id": "workspace",
            "source_relative_path": "new/design.txt",
            "destination_relative_path": "new/renamed.txt",
        })
        self.assertTrue(moved["success"], moved)
        self.assertTrue(self.service.execute("delete", {
            "root_id": "workspace",
            "relative_path": "new/renamed.txt",
        })["success"])

    def test_directory_listing_caps_json_page_size(self):
        from rfs_engine import MAX_RFS_RESULT_BYTES
        # One byte per UTF-16 unit but three UTF-8 bytes after JSON encoding.
        for index in range(100):
            name = f"{index:03d}-" + ("界" * 190)
            open(os.path.join(self.root_path, name), "wb").close()

        result = self.service.execute("list", {
            "root_id": "workspace",
            "relative_path": "",
            "offset": 0,
            "limit": 200,
        })
        self.assertTrue(result["success"], result)
        encoded = __import__("json").dumps(
            result, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), MAX_RFS_RESULT_BYTES)
        self.assertLess(result["limit"], 100)
        self.assertIsNotNone(result["next_offset"])

    def test_read_and_write_enforce_the_40_kibibyte_limit(self):
        oversized = b"x" * (MAX_RFS_IO_BYTES + 1)
        path = os.path.join(self.root_path, "oversized.bin")
        with open(path, "wb") as stream:
            stream.write(oversized)

        read = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "oversized.bin",
        })
        self.assertFalse(read["success"])
        self.assertEqual(read["error"]["code"], "SIZE_LIMIT")

        write = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "too-large.bin",
            "content_base64": base64.b64encode(oversized).decode("ascii"),
        })
        self.assertFalse(write["success"])
        self.assertEqual(write["error"]["code"], "SIZE_LIMIT")

    def test_hardlinked_file_cannot_expose_content_from_outside_root(self):
        outside_secret = os.path.join(self.outside_path, "hardlink-secret.txt")
        with open(outside_secret, "w", encoding="utf-8") as stream:
            stream.write("outside-root-secret")
        linked_path = os.path.join(self.root_path, "linked-secret.txt")
        try:
            os.link(outside_secret, linked_path)
        except OSError as exc:
            self.skipTest(f"hard links are unavailable on this Windows volume: {exc}")

        result = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "linked-secret.txt",
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "HARD_LINK_DENIED")

    def test_real_directory_junction_escape_is_denied(self):
        outside_secret = os.path.join(self.outside_path, "secret.txt")
        with open(outside_secret, "w", encoding="utf-8") as stream:
            stream.write("outside-root")

        junction = os.path.join(self.root_path, "junction")
        created = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", junction, self.outside_path],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)

        result = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "junction/secret.txt",
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "REPARSE_POINT_DENIED")

    def test_registered_root_with_a_junction_ancestor_is_denied(self):
        outside_root = os.path.join(self.outside_path, "real-root")
        os.makedirs(outside_root)
        junction = os.path.join(self.root_path, "root-junction")
        created = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", junction, outside_root],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        nested_registry = RootRegistry([{
            "root_id": "bad-root",
            "path": os.path.join(junction, "child"),
            "enabled": True,
            "allowed_ops": ["list"],
        }])
        result = RFSService(nested_registry).execute("list", {
            "root_id": "bad-root",
            "relative_path": "",
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "REPARSE_POINT_DENIED")


class BrokeredRFSRequestTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.broker = RequestBroker(os.path.join(self.temp_dir.name, "rfs.sqlite3"))

    def tearDown(self):
        self.broker.close()
        self.temp_dir.cleanup()

    def test_transient_transport_fields_are_excluded_from_digest(self):
        class StubService:
            def __init__(self):
                self.calls = 0

            def execute(self, operation, arguments):
                self.calls += 1
                return {"success": True, "value": arguments["relative_path"]}

        service = StubService()
        request_id = str(uuid.uuid4())
        first = dispatch_brokered_rfs_request({
            "action": "rfs",
            "rfs_action": "stat",
            "request_id": request_id,
            "req_id": 100,
            "timeout": 5,
            "root_id": "workspace",
            "relative_path": "one.txt",
        }, service, self.broker)
        second = dispatch_brokered_rfs_request({
            "action": "rfs",
            "rfs_action": "stat",
            "request_id": request_id,
            "req_id": 200,
            "timeout": 30,
            "root_id": "workspace",
            "relative_path": "one.txt",
        }, service, self.broker)
        self.assertEqual(first["request_state"], "completed")
        self.assertEqual(second["request_state"], "completed")
        self.assertEqual(second["result"]["value"], "one.txt")
        self.assertEqual(service.calls, 1)

    def test_same_uuid_with_changed_logical_payload_is_rejected(self):
        class StubService:
            def execute(self, operation, arguments):
                return {"success": True, "value": arguments["relative_path"]}

        service = StubService()
        request_id = str(uuid.uuid4())
        dispatch_brokered_rfs_request({
            "action": "rfs", "rfs_action": "stat", "request_id": request_id,
            "req_id": 1, "root_id": "workspace", "relative_path": "one.txt",
        }, service, self.broker)
        conflict = dispatch_brokered_rfs_request({
            "action": "rfs", "rfs_action": "stat", "request_id": request_id,
            "req_id": 2, "root_id": "workspace", "relative_path": "two.txt",
        }, service, self.broker)
        self.assertEqual(conflict["request_state"], "failed")
        self.assertEqual(conflict["error"]["code"], "REQUEST_ID_CONFLICT")

    def test_invalid_uuid_and_unexpected_transport_payload_fields_are_rejected(self):
        class StubService:
            def execute(self, operation, arguments):
                self.fail("invalid requests must not reach the service")

        invalid_id = dispatch_brokered_rfs_request({
            "action": "rfs", "rfs_action": "stat", "request_id": "not-a-uuid",
            "req_id": 1, "root_id": "workspace", "relative_path": "file.txt",
        }, StubService(), self.broker)
        self.assertEqual(invalid_id["request_state"], "failed")
        self.assertEqual(invalid_id["error"]["code"], "INVALID_REQUEST_ID")

        unexpected = dispatch_brokered_rfs_request({
            "action": "rfs", "rfs_action": "stat", "request_id": str(uuid.uuid4()),
            "req_id": 2, "root_id": "workspace", "relative_path": "file.txt",
            "absolute_path": r"C:\\outside.txt",
        }, StubService(), self.broker)
        self.assertEqual(unexpected["request_state"], "failed")
        self.assertEqual(unexpected["error"]["code"], "UNEXPECTED_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
