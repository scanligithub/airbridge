# test_artifact_staging.py
# -*- coding: utf-8 -*-
import hashlib
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from artifact_staging import (
    ArtifactStagingError,
    ArtifactStagingRegistry,
    ArtifactStagingService,
)


class ArtifactStagingRegistryTests(unittest.TestCase):
    def setUp(self):
        self.valid = {
            "local_root_id": "workspace",
            "path": r"C:\AirBridgeWorkspace",
            "enabled": True,
            "allow_upload": True,
            "allow_download": False,
            "max_file_bytes": 1024 * 1024,
        }

    def test_registry_rejects_duplicate_ids_and_invalid_identifiers(self):
        with self.assertRaises(ArtifactStagingError):
            ArtifactStagingRegistry([self.valid, self.valid])
        with self.assertRaises(ArtifactStagingError):
            ArtifactStagingRegistry([{**self.valid, "local_root_id": "../workspace"}])

    def test_registry_rejects_invalid_paths_and_direction_flags(self):
        invalid = [
            {**self.valid, "path": r"C:\AirBridgeWorkspace\..\Windows"},
            {**self.valid, "path": r"C:\AirBridgeWorkspace:stream"},
            {**self.valid, "allow_upload": "true"},
            {**self.valid, "allow_upload": False, "allow_download": False},
            {**self.valid, "max_file_bytes": True},
            {**self.valid, "max_file_bytes": 0},
        ]
        for record in invalid:
            with self.subTest(record=record):
                with self.assertRaises(ArtifactStagingError):
                    ArtifactStagingRegistry([record])

    def test_remote_root_listing_never_discloses_local_absolute_paths(self):
        registry = ArtifactStagingRegistry([self.valid])
        result = registry.list_roots()
        rendered = str(result)
        self.assertIn("workspace", rendered)
        self.assertNotIn("AirBridgeWorkspace", rendered)
        self.assertNotIn("C:", rendered)
        self.assertNotIn("path", result[0])

    def test_direction_is_explicit_and_fail_closed(self):
        registry = ArtifactStagingRegistry([self.valid])
        self.assertEqual(registry.get("workspace", "upload").local_root_id, "workspace")
        with self.assertRaises(ArtifactStagingError) as denied:
            registry.get("workspace", "download")
        self.assertEqual(denied.exception.code, "STAGING_DIRECTION_DENIED")
        with self.assertRaises(ArtifactStagingError):
            registry.get("workspace", "unknown")


@unittest.skipUnless(os.name == "nt", "Windows handle and Junction tests require Windows")
class WindowsArtifactStagingTests(unittest.TestCase):
    def setUp(self):
        self.local_tmp = tempfile.TemporaryDirectory()
        self.data_tmp = tempfile.TemporaryDirectory()
        self.local_appdata = self.local_tmp.name
        self.reserved = os.path.join(self.local_appdata, "AirBridge")
        self.safe_root = os.path.join(self.data_tmp.name, "safe")
        os.makedirs(self.reserved)
        os.makedirs(self.safe_root)

        self.registry = ArtifactStagingRegistry([{
            "local_root_id": "workspace",
            "path": self.safe_root,
            "enabled": True,
            "allow_upload": True,
            "allow_download": True,
            "max_file_bytes": 1024 * 1024,
        }])
        self.service = ArtifactStagingService(
            self.registry, local_appdata=self.local_appdata
        )

    def tearDown(self):
        self.data_tmp.cleanup()
        self.local_tmp.cleanup()

    def test_direction_specific_listing_validates_and_filters_roots(self):
        upload_only = ArtifactStagingRegistry([
            {
                "local_root_id": "upload-only",
                "path": self.safe_root,
                "enabled": True,
                "allow_upload": True,
                "allow_download": False,
            },
        ])
        service = ArtifactStagingService(
            upload_only, local_appdata=self.local_appdata
        )
        upload_result = service.list_roots("upload")
        self.assertEqual(
            [item["local_root_id"] for item in upload_result["roots"]],
            ["upload-only"],
        )
        self.assertEqual(upload_result["direction"], "upload")
        download_result = service.list_roots("download")
        self.assertEqual(download_result["roots"], [])

    def test_direction_specific_listing_omits_reserved_roots(self):
        registry = ArtifactStagingRegistry([
            {
                "local_root_id": "safe",
                "path": self.safe_root,
                "enabled": True,
                "allow_upload": True,
                "allow_download": True,
            },
            {
                "local_root_id": "reserved",
                "path": self.reserved,
                "enabled": True,
                "allow_upload": True,
                "allow_download": True,
            },
        ])
        service = ArtifactStagingService(
            registry, local_appdata=self.local_appdata
        )
        result = service.list_roots("upload")
        self.assertEqual(
            [item["local_root_id"] for item in result["roots"]],
            ["safe"],
        )
        self.assertEqual(result["omitted_unsafe_root_count"], 1)
        self.assertNotIn(self.safe_root, str(result))
        self.assertNotIn(self.reserved, str(result))

    def test_safe_root_is_accepted_and_local_absolute_path_is_not_returned(self):
        result = self.service.validate_root("workspace", "upload")
        self.assertTrue(result["success"])
        self.assertNotIn("path", result)
        self.assertNotIn(self.safe_root, str(result))

    def test_reserved_directory_itself_and_its_descendants_are_denied(self):
        for index, unsafe_path in enumerate((
            self.reserved,
            os.path.join(self.reserved, "child"),
        )):
            with self.subTest(path=unsafe_path):
                os.makedirs(unsafe_path, exist_ok=True)
                registry = ArtifactStagingRegistry([{
                    "local_root_id": f"blocked{index}",
                    "path": unsafe_path,
                    "enabled": True,
                    "allow_upload": True,
                    "allow_download": True,
                }])
                service = ArtifactStagingService(
                    registry, local_appdata=self.local_appdata
                )
                with self.assertRaises(ArtifactStagingError) as denied:
                    service.validate_root(f"blocked{index}", "upload")
                self.assertEqual(denied.exception.code, "RESERVED_PATH_DENIED")

    def test_root_that_contains_reserved_directory_is_denied(self):
        registry = ArtifactStagingRegistry([{
            "local_root_id": "local-parent",
            "path": self.local_appdata,
            "enabled": True,
            "allow_upload": True,
            "allow_download": True,
        }])
        service = ArtifactStagingService(
            registry, local_appdata=self.local_appdata
        )
        with self.assertRaises(ArtifactStagingError) as denied:
            service.validate_root("local-parent", "download")
        self.assertEqual(denied.exception.code, "RESERVED_PATH_DENIED")

    def test_junction_alias_to_reserved_directory_is_denied(self):
        alias = os.path.join(self.data_tmp.name, "reserved-alias")
        result = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", alias, self.reserved],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        registry = ArtifactStagingRegistry([{
            "local_root_id": "junction",
            "path": alias,
            "enabled": True,
            "allow_upload": True,
            "allow_download": True,
        }])
        service = ArtifactStagingService(
            registry, local_appdata=self.local_appdata
        )
        with self.assertRaises(ArtifactStagingError) as denied:
            service.validate_root("junction", "upload")
        self.assertIn(
            denied.exception.code,
            ("REPARSE_POINT_DENIED", "RESERVED_PATH_DENIED"),
        )

    def test_upload_source_is_read_from_the_validated_handle(self):
        source_path = os.path.join(self.safe_root, "source.bin")
        expected = b"artifact-source-data"
        Path(source_path).write_bytes(expected)

        with self.service.open_upload_source("workspace", "source.bin") as source:
            self.assertEqual(source["local_root_id"], "workspace")
            self.assertEqual(source["relative_path"], "source.bin")
            self.assertEqual(source["size"], len(expected))
            self.assertEqual(source["sha256"], hashlib.sha256(expected).hexdigest())
            self.assertEqual(source["stream"].read(), expected)

    def test_download_target_validation_supports_missing_and_existing_files(self):
        missing = self.service.validate_download_target("workspace", "new.bin")
        self.assertFalse(missing["target_exists"])
        target_path = os.path.join(self.safe_root, "existing.bin")
        Path(target_path).write_bytes(b"existing")
        existing = self.service.validate_download_target("workspace", "existing.bin")
        self.assertTrue(existing["target_exists"])
        self.assertNotIn("path", existing)
        self.assertNotIn(self.safe_root, str(existing))

    def test_download_size_limit_is_enforced_before_transfer(self):
        with self.assertRaises(ArtifactStagingError) as denied:
            self.service.validate_download_target(
                "workspace", "new-large.bin", expected_size=2 * 1024 * 1024
            )
        self.assertEqual(denied.exception.code, "SIZE_LIMIT")

    def test_missing_local_appdata_fails_closed(self):
        service = ArtifactStagingService(self.registry, local_appdata="")
        with self.assertRaises(ArtifactStagingError) as denied:
            service.validate_root("workspace", "upload")
        self.assertEqual(denied.exception.code, "RESERVED_PATH_UNAVAILABLE")

    def test_reparse_point_at_reserved_directory_fails_closed(self):
        reserved_real = os.path.join(self.local_tmp.name, "AirBridge-real")
        os.makedirs(reserved_real)
        os.rmdir(self.reserved)
        result = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", self.reserved, reserved_real],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with self.assertRaises(ArtifactStagingError) as denied:
            self.service.validate_root("workspace", "upload")
        self.assertEqual(denied.exception.code, "RESERVED_PATH_UNAVAILABLE")


if __name__ == "__main__":
    unittest.main()
