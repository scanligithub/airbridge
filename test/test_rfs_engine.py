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

    def test_overwrite_preserves_protected_dacl_without_parent_inheritance(self):
        import ctypes
        import rfs_engine

        parent_grant = subprocess.run(
            [
                "icacls", self.root_path, "/grant",
                "*S-1-5-32-545:(OI)(CI)(RX)",
            ], capture_output=True, text=True,
        )
        self.assertEqual(parent_grant.returncode, 0, parent_grant.stdout + parent_grant.stderr)

        target = os.path.join(self.root_path, "protected.txt")
        with open(target, "wb") as stream:
            stream.write(b"before")
        identity = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True, text=True, check=True,
        ).stdout
        user_sid = identity.rsplit(",", 1)[-1].strip().strip('"')
        self.assertTrue(user_sid.startswith("S-1-"), identity)
        # Disable inheritance while retaining an explicit full-control ACE
        # for the test identity so the RFS worker can read and replace the file.
        protected = subprocess.run(
            ["icacls", target, "/inheritance:r", "/grant:r", f"*{user_sid}:(F)"],
            capture_output=True, text=True,
        )
        self.assertEqual(protected.returncode, 0, protected.stdout + protected.stderr)

        result = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "protected.txt",
            "content_base64": base64.b64encode(b"after").decode("ascii"),
            "mode": "overwrite",
        })
        self.assertTrue(result["success"], result)

        handle = rfs_engine._WindowsPathAccess._open_handle(
            target, 0x00020000, 0
        )
        descriptor = ctypes.c_void_p()
        dacl = ctypes.c_void_p()
        try:
            status = rfs_engine._ADVAPI32.GetSecurityInfo(
                handle, 1, 0x00000004, None, None, ctypes.byref(dacl), None,
                ctypes.byref(descriptor),
            )
            self.assertEqual(status, 0)
            control = ctypes.c_ushort()
            revision = ctypes.c_ulong()
            self.assertTrue(rfs_engine._ADVAPI32.GetSecurityDescriptorControl(
                descriptor, ctypes.byref(control), ctypes.byref(revision)
            ))
            self.assertTrue(control.value & 0x1000, "SE_DACL_PROTECTED was lost")
        finally:
            if descriptor:
                rfs_engine._KERNEL32.LocalFree(descriptor)
            rfs_engine._WindowsPathAccess._close(handle)

        final_acl = subprocess.run(
            ["icacls", target], capture_output=True, text=True, check=True
        ).stdout
        self.assertNotIn("S-1-5-32-545", final_acl)
        self.assertNotIn("BUILTIN\\Users", final_acl)

    def test_directory_listing_retains_exclusively_locked_files(self):
        import rfs_engine

        directory = os.path.join(self.root_path, "locked")
        os.makedirs(directory)
        target = os.path.join(directory, "held.bin")
        with open(target, "wb") as stream:
            stream.write(b"locked-content")

        handle = rfs_engine._WindowsPathAccess._open_handle(
            target, 0x80000000, 0, share_mode=0
        )
        try:
            listing = self.service.execute("list", {
                "root_id": "workspace",
                "relative_path": "locked",
                "cursor": None,
                "limit": 10,
            })
        finally:
            rfs_engine._WindowsPathAccess._close(handle)

        self.assertTrue(listing["success"], listing)
        self.assertEqual(len(listing["items"]), 1)
        self.assertEqual(listing["items"][0]["name"], "held.bin")
        self.assertEqual(listing["items"][0]["size"], len(b"locked-content"))
        self.assertIsNone(listing["items"][0]["sha256"])

    def test_directory_listing_hashes_only_the_requested_page(self):
        from unittest.mock import patch
        import rfs_engine

        directory = os.path.join(self.root_path, "paged")
        os.makedirs(directory)
        for index in range(5):
            with open(os.path.join(directory, f"item-{index}.txt"), "wb") as stream:
                stream.write(f"payload-{index}".encode("ascii"))

        with patch.object(
            rfs_engine._WindowsPathAccess,
            "_hash_handle",
            wraps=rfs_engine._WindowsPathAccess._hash_handle,
        ) as hash_handle:
            page = self.service.execute("list", {
                "root_id": "workspace",
                "relative_path": "paged",
                "cursor": None,
                "limit": 2,
            })

        self.assertTrue(page["success"], page)
        self.assertEqual(len(page["items"]), 2)
        self.assertEqual(page["next_cursor"], "2")
        self.assertEqual(hash_handle.call_count, 2)
        self.assertTrue(all(item["sha256"] for item in page["items"]))

    def test_handle_backed_write_read_stat_list_move_and_delete(self):
        encoded = base64.b64encode(b"AirBridge RFS handle I/O").decode("ascii")
        missing_parent = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": encoded,
            "mode": "create",
        })
        self.assertFalse(missing_parent["success"])
        self.assertEqual(missing_parent["error"]["code"], "PARENT_NOT_FOUND")

        self.assertTrue(self.service.execute("mkdir", {
            "root_id": "workspace",
            "relative_path": "new",
            "parents": False,
        })["success"])
        written = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": encoded,
            "mode": "create",
        })
        self.assertTrue(written["success"], written)
        self.assertEqual(written["size"], len(b"AirBridge RFS handle I/O"))
        first_version = written["version"]

        duplicate_create = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": encoded,
            "mode": "create",
        })
        self.assertFalse(duplicate_create["success"])
        self.assertEqual(duplicate_create["error"]["code"], "ALREADY_EXISTS")

        wrong_version = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": encoded,
            "mode": "overwrite",
            "expected_version": "0" * 64,
        })
        self.assertFalse(wrong_version["success"])
        self.assertEqual(wrong_version["error"]["code"], "VERSION_CONFLICT")

        appended = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "content_base64": base64.b64encode(b" + appended").decode("ascii"),
            "mode": "append",
            "expected_version": first_version,
        })
        self.assertTrue(appended["success"], appended)

        read = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "offset": 0,
            "length": None,
        })
        expected_content = b"AirBridge RFS handle I/O + appended"
        self.assertTrue(read["success"], read)
        self.assertEqual(base64.b64decode(read["content"]), expected_content)
        self.assertEqual(read["total_size"], len(expected_content))
        self.assertEqual(read["sha256"], appended["sha256"])

        partial = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "offset": 10,
            "length": 4,
        })
        self.assertEqual(base64.b64decode(partial["content"]), expected_content[10:14])
        self.assertEqual(partial["offset"], 10)

        beyond_eof = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
            "offset": len(expected_content) + 100,
            "length": None,
        })
        self.assertTrue(beyond_eof["success"], beyond_eof)
        self.assertEqual(base64.b64decode(beyond_eof["content"]), b"")
        self.assertEqual(beyond_eof["bytes_read"], 0)

        large_path = os.path.join(self.root_path, "large.bin")
        with open(large_path, "wb") as stream:
            stream.write(b"x" * (MAX_RFS_IO_BYTES + 1))
        large_beyond_eof = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "large.bin",
            "offset": MAX_RFS_IO_BYTES + 2,
            "length": None,
        })
        self.assertTrue(large_beyond_eof["success"], large_beyond_eof)
        self.assertEqual(base64.b64decode(large_beyond_eof["content"]), b"")
        self.assertEqual(large_beyond_eof["bytes_read"], 0)

        stat = self.service.execute("stat", {
            "root_id": "workspace",
            "relative_path": "new/design.txt",
        })
        self.assertTrue(stat["success"], stat)
        self.assertTrue(stat["exists"])
        self.assertEqual(stat["size"], len(expected_content))
        self.assertEqual(stat["sha256"], appended["sha256"])
        self.assertEqual(stat["version"], appended["version"])

        listing = self.service.execute("list", {
            "root_id": "workspace",
            "relative_path": "new",
            "cursor": None,
            "limit": 100,
        })
        self.assertTrue(listing["success"], listing)
        self.assertEqual([item["name"] for item in listing["items"]], ["design.txt"])
        self.assertEqual(listing["items"][0]["sha256"], appended["sha256"])
        self.assertIsNone(listing["next_cursor"])

        moved = self.service.execute("move", {
            "root_id": "workspace",
            "source_relative_path": "new/design.txt",
            "destination_relative_path": "new/renamed.txt",
            "expected_version": appended["version"],
        })
        self.assertTrue(moved["success"], moved)
        self.assertEqual(moved["root_id"], "workspace")
        self.assertTrue(self.service.execute("delete", {
            "root_id": "workspace",
            "relative_path": "new/renamed.txt",
            "recursive": False,
        })["success"])

        missing_stat = self.service.execute("stat", {
            "root_id": "workspace",
            "relative_path": "new/missing.txt",
        })
        self.assertTrue(missing_stat["success"])
        self.assertFalse(missing_stat["exists"])

    def test_create_target_that_is_directory_returns_is_directory(self):
        os.mkdir(os.path.join(self.root_path, "folder"))
        result = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "folder",
            "content_base64": base64.b64encode(b"x").decode("ascii"),
            "mode": "create",
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "IS_DIRECTORY")

    def test_write_modes_return_not_found_and_version_conflict(self):
        overwrite_missing = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "missing.txt",
            "content_base64": base64.b64encode(b"x").decode("ascii"),
            "mode": "overwrite",
        })
        self.assertFalse(overwrite_missing["success"])
        self.assertEqual(overwrite_missing["error"]["code"], "NOT_FOUND")

        missing_with_expected_version = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "missing.txt",
            "content_base64": base64.b64encode(b"x").decode("ascii"),
            "mode": "create",
            "expected_version": "0" * 64,
        })
        self.assertFalse(missing_with_expected_version["success"])
        self.assertEqual(missing_with_expected_version["error"]["code"], "VERSION_CONFLICT")

        self.assertTrue(self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "note.txt",
            "content_base64": base64.b64encode(b"old").decode("ascii"),
            "mode": "create",
        })["success"])
        wrong_version = self.service.execute("move", {
            "root_id": "workspace",
            "source_relative_path": "note.txt",
            "destination_relative_path": "renamed.txt",
            "expected_version": "f" * 64,
        })
        self.assertFalse(wrong_version["success"])
        self.assertEqual(wrong_version["error"]["code"], "VERSION_CONFLICT")

        overwritten = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "note.txt",
            "content_base64": base64.b64encode(b"new").decode("ascii"),
            "mode": "overwrite",
        })
        self.assertTrue(overwritten["success"])
        self.assertEqual(overwritten["size"], 3)

    def test_mkdir_parents_and_non_recursive_delete_semantics(self):
        nested = self.service.execute("mkdir", {
            "root_id": "workspace",
            "relative_path": "one/two/three",
            "parents": True,
        })
        self.assertTrue(nested["success"], nested)
        exists = self.service.execute("stat", {
            "root_id": "workspace",
            "relative_path": "one/two",
        })
        self.assertTrue(exists["exists"])
        duplicate = self.service.execute("mkdir", {
            "root_id": "workspace",
            "relative_path": "one/two/three",
            "parents": True,
        })
        self.assertFalse(duplicate["success"])
        self.assertEqual(duplicate["error"]["code"], "ALREADY_EXISTS")

        nonempty = self.service.execute("delete", {
            "root_id": "workspace",
            "relative_path": "one/two",
            "recursive": False,
        })
        self.assertFalse(nonempty["success"])
        self.assertEqual(nonempty["error"]["code"], "DIRECTORY_NOT_EMPTY")

        recursive = self.service.execute("delete", {
            "root_id": "workspace",
            "relative_path": "one/two",
            "recursive": True,
        })
        self.assertFalse(recursive["success"])
        self.assertEqual(recursive["error"]["code"], "RECURSIVE_DELETE_DISABLED")


    def test_directory_listing_caps_json_page_size(self):
        from rfs_engine import MAX_RFS_RESULT_BYTES
        # One byte per UTF-16 unit but three UTF-8 bytes after JSON encoding.
        for index in range(100):
            name = f"{index:03d}-" + ("界" * 190)
            open(os.path.join(self.root_path, name), "wb").close()

        result = self.service.execute("list", {
            "root_id": "workspace",
            "relative_path": "",
            "cursor": None,
            "limit": 200,
        })
        self.assertTrue(result["success"], result)
        encoded = __import__("json").dumps(
            result, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        self.assertLessEqual(len(encoded), MAX_RFS_RESULT_BYTES)
        self.assertLess(len(result["items"]), 100)
        self.assertIsNotNone(result["next_cursor"])
        second_page = self.service.execute("list", {
            "root_id": "workspace",
            "relative_path": "",
            "cursor": result["next_cursor"],
            "limit": 200,
        })
        self.assertTrue(second_page["success"], second_page)
        first_names = {item["name"] for item in result["items"]}
        second_names = {item["name"] for item in second_page["items"]}
        self.assertTrue(second_names)
        self.assertTrue(first_names.isdisjoint(second_names))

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
        partial = self.service.execute("read", {
            "root_id": "workspace",
            "relative_path": "oversized.bin",
            "offset": MAX_RFS_IO_BYTES,
            "length": 1,
        })
        self.assertTrue(partial["success"], partial)
        self.assertEqual(base64.b64decode(partial["content"]), b"x")

        write = self.service.execute("write", {
            "root_id": "workspace",
            "relative_path": "too-large.bin",
            "content_base64": base64.b64encode(oversized).decode("ascii"),
            "mode": "create",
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

    def test_omitted_contract_defaults_match_explicit_defaults_in_broker_digest(self):
        class StubService:
            def __init__(self):
                self.calls = 0

            def execute(self, operation, arguments):
                self.calls += 1
                return {"success": True, "arguments": arguments}

        service = StubService()
        request_id = str(uuid.uuid4())
        first = dispatch_brokered_rfs_request({
            "action": "rfs",
            "rfs_action": "write",
            "request_id": request_id,
            "req_id": 11,
            "root_id": "workspace",
            "relative_path": "file.txt",
            "content_base64": base64.b64encode(b"x").decode("ascii"),
        }, service, self.broker)
        replay = dispatch_brokered_rfs_request({
            "action": "rfs",
            "rfs_action": "write",
            "request_id": request_id,
            "req_id": 22,
            "timeout": 90,
            "root_id": "workspace",
            "relative_path": "file.txt",
            "content_base64": base64.b64encode(b"x").decode("ascii"),
            "mode": "create",
            "expected_version": None,
        }, service, self.broker)
        self.assertEqual(first["request_state"], "completed")
        self.assertEqual(replay["request_state"], "completed")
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
