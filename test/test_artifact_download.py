# -*- coding: utf-8 -*-
"""Offline unit tests for Host-A ArtifactDownloadManager."""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path

from artifact_download import ArtifactDownloadError, ArtifactDownloadManager


class ArtifactDownloadManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manager = ArtifactDownloadManager()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_out_of_order_chunks_and_sha256_finalize_atomically(self) -> None:
        data = b"0123456789ABCDEF" * 10 + b"TAIL"
        expected_sha = hashlib.sha256(data).hexdigest()
        target = self.root / "out.pdf"
        self.manager.start(
            request_id="11111111-1111-4111-8111-111111111111",
            local_root_id="dl-root",
            local_relative_path="out.pdf",
            target_path=str(target),
            expected_sha256=expected_sha,
        )
        self.manager.on_file_start(
            {"filesize": len(data), "chunk_size": 32, "total_chunks": 6}
        )
        # Deliver chunk 1 before chunk 0 to trigger NAK detection.
        c1 = self.manager.on_file_chunk(1, data[32:64])
        self.assertEqual(c1["nak_idx"], 0)
        for idx in (0, 2, 3, 4, 5, 1):  # duplicate chunk 1 is idempotent
            chunk = data[idx * 32 : (idx + 1) * 32]
            self.manager.on_file_chunk(idx, chunk)
        result = self.manager.on_file_end()
        self.assertFalse(self.manager.has_active())
        self.assertEqual(result["size_bytes"], len(data))
        self.assertEqual(result["sha256"], expected_sha)
        self.assertEqual(target.read_bytes(), data)
        # No leftover .part temp file.
        self.assertEqual(list(self.root.glob("*.part")), [])

    def test_sha256_mismatch_removes_temp_and_clears_active(self) -> None:
        data = b"hello artifact"
        target = self.root / "bad.pdf"
        self.manager.start(
            request_id="22222222-2222-4222-8222-222222222222",
            local_root_id="dl-root",
            local_relative_path="bad.pdf",
            target_path=str(target),
            expected_sha256="0" * 64,
        )
        self.manager.on_file_start(
            {"filesize": len(data), "chunk_size": 64, "total_chunks": 1}
        )
        self.manager.on_file_chunk(0, data)
        with self.assertRaises(ArtifactDownloadError) as ctx:
            self.manager.on_file_end()
        self.assertEqual(ctx.exception.code, "ARTIFACT_SHA256_MISMATCH")
        self.assertFalse(self.manager.has_active())
        self.assertFalse(target.exists())
        self.assertEqual(list(self.root.glob("*.part")), [])

    def test_size_limit_exceeded_rejects_and_cleans_up(self) -> None:
        target = self.root / "big.pdf"
        self.manager.start(
            request_id="33333333-3333-4333-8333-333333333333",
            local_root_id="dl-root",
            local_relative_path="big.pdf",
            target_path=str(target),
            max_file_bytes=100,
        )
        with self.assertRaises(ArtifactDownloadError) as ctx:
            self.manager.on_file_start(
                {"filesize": 101, "chunk_size": 64, "total_chunks": 2}
            )
        self.assertEqual(ctx.exception.code, "ARTIFACT_SIZE_LIMIT_EXCEEDED")
        self.assertFalse(self.manager.has_active())
        self.assertEqual(list(self.root.glob("*.part")), [])

    def test_busy_and_existing_file_conflicts(self) -> None:
        target = self.root / "existing.pdf"
        target.write_bytes(b"old")
        with self.assertRaises(ArtifactDownloadError) as ctx:
            self.manager.start(
                request_id="44444444-4444-4444-8444-444444444444",
                local_root_id="dl-root",
                local_relative_path="existing.pdf",
                target_path=str(target),
                overwrite=False,
            )
        self.assertEqual(ctx.exception.code, "FILE_EXISTS")

        self.manager.start(
            request_id="44444444-4444-4444-8444-444444444444",
            local_root_id="dl-root",
            local_relative_path="existing.pdf",
            target_path=str(target),
            overwrite=True,
        )
        with self.assertRaises(ArtifactDownloadError) as ctx2:
            self.manager.start(
                request_id="55555555-5555-4555-8555-555555555555",
                local_root_id="dl-root",
                local_relative_path="other.pdf",
                target_path=str(self.root / "other.pdf"),
            )
        self.assertEqual(ctx2.exception.code, "ARTIFACT_TRANSFER_BUSY")
        aborted = self.manager.on_abort("USER_CANCELLED")
        self.assertIsNotNone(aborted)
        self.assertFalse(self.manager.has_active())
        self.assertEqual(target.read_bytes(), b"old")

    def test_validate_relative_path_and_request_tracker_complete_contract(self) -> None:
        from request_tracker import RequestTracker
        from rfs_engine import RFSException, validate_relative_path

        remote_parts = validate_relative_path("pdf_out_gs/demo.pdf", allow_root=False)
        local_parts = validate_relative_path("abcd1234_demo.pdf", allow_root=False)
        self.assertEqual(remote_parts, ("pdf_out_gs", "demo.pdf"))
        self.assertEqual("/".join(remote_parts), "pdf_out_gs/demo.pdf")
        with self.assertRaises(RFSException):
            validate_relative_path("", allow_root=False)

        data = b"%PDF-1.4\nfast"
        rid = "66666666-6666-4666-8666-666666666666"
        target = self.root.joinpath(*local_parts)
        tracker = RequestTracker()
        tracker.register(rid, "artifact.download")
        self.manager.start(
            request_id=rid,
            local_root_id="default-downloads",
            local_relative_path="/".join(local_parts),
            target_path=str(target),
        )
        self.manager.on_file_start(
            {"filesize": len(data), "chunk_size": 64, "total_chunks": 1}
        )
        self.manager.on_file_chunk(0, data)
        result = self.manager.on_file_end()
        self.assertTrue(tracker.complete(result["request_id"], result))
        snap = tracker.get(rid)
        self.assertEqual(snap["state"], "completed")
        self.assertEqual(snap["result"]["size_bytes"], len(data))

    def test_http_api_and_serial_worker_call_real_signatures(self) -> None:
        import ast

        repo = Path(__file__).resolve().parents[1]
        for filename in ("http_api.py", "serial_worker.py"):
            tree = ast.parse((repo / filename).read_text(encoding="utf-8"), filename=filename)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                kws = {kw.arg for kw in node.keywords if kw.arg}
                if isinstance(node.func, ast.Name) and node.func.id == "validate_relative_path":
                    self.assertNotIn(
                        "allow_empty", kws,
                        f"{filename}:{node.lineno} must pass allow_root, not allow_empty",
                    )
                if (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "complete"
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "request_tracker"
                ):
                    self.assertNotIn(
                        "success", kws,
                        f"{filename}:{node.lineno} RequestTracker.complete does not accept success=",
                    )

    def test_zlib_compressed_download_round_trip_and_cleanup(self) -> None:
        import math
        import zlib

        raw = (b"%PDF-1.4\nvector schematic line draw commands\n" * 1500) + b"%%EOF\n"
        raw_sha = hashlib.sha256(raw).hexdigest()
        wire = zlib.compress(raw, level=6)
        self.assertLess(len(wire), len(raw) // 5)
        chunk_size = 4096
        total_chunks = math.ceil(len(wire) / chunk_size)
        target = self.root / "sch_zlib.pdf"
        self.manager.start(
            request_id="77777777-7777-4777-8777-777777777777",
            local_root_id="default-downloads",
            local_relative_path="sch_zlib.pdf",
            target_path=str(target),
            max_file_bytes=len(raw) + 1024,
        )
        self.manager.on_file_start(
            {
                "filesize": len(raw),
                "wire_size": len(wire),
                "compression": "zlib",
                "raw_sha256": raw_sha,
                "chunk_size": chunk_size,
                "total_chunks": total_chunks,
            }
        )
        for idx in range(total_chunks):
            self.manager.on_file_chunk(idx, wire[idx * chunk_size : (idx + 1) * chunk_size])
        res = self.manager.on_file_end()
        self.assertEqual(res["size_bytes"], len(raw))
        self.assertEqual(res["wire_bytes"], len(wire))
        self.assertEqual(res["compression"], "zlib")
        self.assertEqual(res["sha256"], raw_sha)
        self.assertEqual(target.read_bytes(), raw)
        self.assertEqual(list(self.root.glob("*.part")), [])

    def test_zlib_rejects_unsupported_corrupt_and_oversized_decompression(self) -> None:
        import zlib

        # Unsupported compression rejected cleanly.
        target = self.root / "bad_comp.pdf"
        self.manager.start(
            request_id="88888888-8888-4888-8888-888888888888",
            local_root_id="default-downloads",
            local_relative_path="bad_comp.pdf",
            target_path=str(target),
        )
        with self.assertRaises(ArtifactDownloadError) as ctx:
            self.manager.on_file_start(
                {"filesize": 100, "wire_size": 50, "compression": "lz4", "chunk_size": 64, "total_chunks": 1}
            )
        self.assertEqual(ctx.exception.code, "UNSUPPORTED_COMPRESSION")
        self.assertFalse(self.manager.has_active())

        # Corrupt zlib stream fails and cleans up both temp files.
        bad_wire = b"not-a-valid-zlib-stream"
        self.manager.start(
            request_id="99999999-9999-4999-8999-999999999999",
            local_root_id="default-downloads",
            local_relative_path="corrupt.pdf",
            target_path=str(self.root / "corrupt.pdf"),
        )
        self.manager.on_file_start(
            {"filesize": 100, "wire_size": len(bad_wire), "compression": "zlib", "chunk_size": 64, "total_chunks": 1}
        )
        self.manager.on_file_chunk(0, bad_wire)
        with self.assertRaises(ArtifactDownloadError) as ctx2:
            self.manager.on_file_end()
        self.assertEqual(ctx2.exception.code, "ARTIFACT_DECOMPRESS_FAILED")
        self.assertFalse((self.root / "corrupt.pdf").exists())
        self.assertEqual(list(self.root.glob("*.part")), [])

        # Zip-bomb guard: decompressed size exceeds declared max_file_bytes.
        bomb_raw = b"A" * 100_000
        bomb_wire = zlib.compress(bomb_raw, level=9)
        self.assertLess(len(bomb_wire), 1024)
        self.manager.start(
            request_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            local_root_id="default-downloads",
            local_relative_path="bomb.pdf",
            target_path=str(self.root / "bomb.pdf"),
            max_file_bytes=4096,
        )
        self.manager.on_file_start(
            {"filesize": len(bomb_wire), "wire_size": len(bomb_wire), "compression": "zlib", "chunk_size": 4096, "total_chunks": 1}
        )
        self.manager.on_file_chunk(0, bomb_wire)
        with self.assertRaises(ArtifactDownloadError) as ctx3:
            self.manager.on_file_end()
        self.assertEqual(ctx3.exception.code, "ARTIFACT_SIZE_LIMIT_EXCEEDED")
        self.assertFalse((self.root / "bomb.pdf").exists())
        self.assertEqual(list(self.root.glob("*.part")), [])

        # Raw SHA-256 mismatch rejects and removes temp files.
        ok_raw = b"hello zlib world" * 100
        ok_wire = zlib.compress(ok_raw, level=6)
        self.manager.start(
            request_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
            local_root_id="default-downloads",
            local_relative_path="badsha.pdf",
            target_path=str(self.root / "badsha.pdf"),
        )
        self.manager.on_file_start(
            {
                "filesize": len(ok_raw),
                "wire_size": len(ok_wire),
                "compression": "zlib",
                "raw_sha256": "0" * 64,
                "chunk_size": 4096,
                "total_chunks": 1,
            }
        )
        self.manager.on_file_chunk(0, ok_wire)
        with self.assertRaises(ArtifactDownloadError) as ctx4:
            self.manager.on_file_end()
        self.assertEqual(ctx4.exception.code, "ARTIFACT_SHA256_MISMATCH")
        self.assertFalse((self.root / "badsha.pdf").exists())
        self.assertEqual(list(self.root.glob("*.part")), [])


if __name__ == "__main__":
    unittest.main()
