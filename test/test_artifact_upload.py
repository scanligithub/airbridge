# -*- coding: utf-8 -*-
"""Unit tests for Host-B ArtifactUploadManager (PR-B2b)."""
from __future__ import annotations

import hashlib
import math
import os
import tempfile
import unittest
import uuid
import zlib

from artifact_upload import (
    DEFAULT_UPLOAD_CHUNK_SIZE,
    ArtifactUploadError,
    ArtifactUploadManager,
)


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ArtifactUploadManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mgr = ArtifactUploadManager()
        self.ws_id = str(uuid.uuid4())
        self.req_id = str(uuid.uuid4())

    def tearDown(self):
        self.tmp.cleanup()

    def _target(self, name: str = "board.xml") -> str:
        return os.path.join(self.tmp.name, name)

    def test_zlib_upload_roundtrip_with_dedup_and_nak(self):
        raw = (b"<Design><Part ref='U1' val='RK3588'/></Design>\n" * 600)
        comp = zlib.compress(raw)
        chunk_sz = 1024
        total = math.ceil(len(comp) / chunk_sz)
        target = self._target("rk.xml")

        self.mgr.start(
            request_id=self.req_id,
            owner_agent_id="antigravity",
            workspace_id=self.ws_id,
            relative_path="rk.xml",
            target_path=target,
            expected_sha256=_sha(raw),
        )
        self.mgr.on_file_start({
            "filesize": len(raw),
            "wire_size": len(comp),
            "compression": "zlib",
            "chunk_size": chunk_sz,
            "total_chunks": total,
            "raw_sha256": _sha(raw),
            "wire_sha256": _sha(comp),
        })
        # Out-of-order chunk 1 triggers NAK for chunk 0.
        if total >= 2:
            r1 = self.mgr.on_file_chunk(1, comp[chunk_sz : chunk_sz * 2])
            self.assertEqual(r1["nak_idx"], 0)
            # Duplicate chunk 1 is idempotent.
            r1_dup = self.mgr.on_file_chunk(1, comp[chunk_sz : chunk_sz * 2])
            self.assertEqual(r1_dup["received"], 1)
        for i in range(total):
            if total >= 2 and i == 1:
                continue
            self.mgr.on_file_chunk(i, comp[i * chunk_sz : (i + 1) * chunk_sz])

        res = self.mgr.on_file_end()
        self.assertEqual(res["size_bytes"], len(raw))
        self.assertEqual(res["wire_bytes"], len(comp))
        self.assertEqual(res["sha256"], _sha(raw))
        self.assertEqual(res["compression"], "zlib")
        self.assertFalse(self.mgr.has_active())
        with open(target, "rb") as fh:
            self.assertEqual(fh.read(), raw)
        # No leftover temp files.
        self.assertEqual(os.listdir(self.tmp.name), ["rk.xml"])

    def test_zip_bomb_rejected_and_temp_files_cleaned(self):
        # High-ratio compressible payload exceeding max_file_bytes.
        raw = b"\x00" * 64_000
        comp = zlib.compress(raw)
        target = self._target("bomb.bin")
        self.mgr.start(
            request_id=self.req_id,
            owner_agent_id="antigravity",
            workspace_id=self.ws_id,
            relative_path="bomb.bin",
            target_path=target,
            max_file_bytes=4096,
        )
        self.mgr.on_file_start({
            "filesize": 100,  # lies about decompressed size
            "wire_size": len(comp),
            "compression": "zlib",
            "chunk_size": DEFAULT_UPLOAD_CHUNK_SIZE,
            "total_chunks": 1,
        })
        self.mgr.on_file_chunk(0, comp)
        with self.assertRaises(ArtifactUploadError) as ctx:
            self.mgr.on_file_end()
        self.assertIn(ctx.exception.code, ("ARTIFACT_SIZE_LIMIT_EXCEEDED", "ARTIFACT_SIZE_MISMATCH"))
        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_overwrite_refusal_and_single_active_busy_lock(self):
        existing = self._target("exists.dsn")
        with open(existing, "wb") as fh:
            fh.write(b"orig")
        with self.assertRaises(ArtifactUploadError) as ctx:
            self.mgr.start(
                request_id=self.req_id,
                owner_agent_id="antigravity",
                workspace_id=self.ws_id,
                relative_path="exists.dsn",
                target_path=existing,
                overwrite=False,
            )
        self.assertEqual(ctx.exception.code, "FILE_EXISTS")

        # Start one active upload; second start must fail BUSY.
        self.mgr.start(
            request_id=self.req_id,
            owner_agent_id="antigravity",
            workspace_id=self.ws_id,
            relative_path="new.dsn",
            target_path=self._target("new.dsn"),
        )
        with self.assertRaises(ArtifactUploadError) as busy:
            self.mgr.start(
                request_id=str(uuid.uuid4()),
                owner_agent_id="opencode",
                workspace_id=self.ws_id,
                relative_path="other.dsn",
                target_path=self._target("other.dsn"),
            )
        self.assertEqual(busy.exception.code, "ARTIFACT_TRANSFER_BUSY")
        aborted = self.mgr.on_abort("USER_CANCEL")
        self.assertEqual(aborted["request_id"], self.req_id)
        self.assertFalse(self.mgr.has_active())

    def test_sha_mismatch_and_out_of_range_chunk_cleanup(self):
        raw = b"hello airbridge upload"
        target = self._target("badsha.bin")
        self.mgr.start(
            request_id=self.req_id,
            owner_agent_id="antigravity",
            workspace_id=self.ws_id,
            relative_path="badsha.bin",
            target_path=target,
            expected_sha256="0" * 64,
        )
        self.mgr.on_file_start({
            "filesize": len(raw),
            "compression": "",
            "chunk_size": DEFAULT_UPLOAD_CHUNK_SIZE,
            "total_chunks": 1,
        })
        self.mgr.on_file_chunk(0, raw)
        with self.assertRaises(ArtifactUploadError) as ctx:
            self.mgr.on_file_end()
        self.assertEqual(ctx.exception.code, "ARTIFACT_SHA256_MISMATCH")
        self.assertFalse(os.path.exists(target))
        self.assertEqual(os.listdir(self.tmp.name), [])

        # Out-of-range chunk index fails closed and releases active slot.
        self.mgr.start(
            request_id=str(uuid.uuid4()),
            owner_agent_id="antigravity",
            workspace_id=self.ws_id,
            relative_path="oor.bin",
            target_path=self._target("oor.bin"),
        )
        self.mgr.on_file_start({
            "filesize": len(raw),
            "compression": "",
            "chunk_size": DEFAULT_UPLOAD_CHUNK_SIZE,
            "total_chunks": 1,
        })
        with self.assertRaises(ArtifactUploadError) as oor:
            self.mgr.on_file_chunk(5, raw)
        self.assertEqual(oor.exception.code, "INVALID_CHUNK_INDEX")
        self.assertFalse(self.mgr.has_active())
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_invalid_inputs_rejected(self):
        for bad_kwargs in (
            dict(request_id="not-a-uuid", owner_agent_id="antigravity", workspace_id=self.ws_id, relative_path="a", target_path=self._target("a")),
            dict(request_id=self.req_id, owner_agent_id="BAD!", workspace_id=self.ws_id, relative_path="a", target_path=self._target("a")),
            dict(request_id=self.req_id, owner_agent_id="antigravity", workspace_id="bad", relative_path="a", target_path=self._target("a")),
            dict(request_id=self.req_id, owner_agent_id="antigravity", workspace_id=self.ws_id, relative_path="", target_path=self._target("a")),
            dict(request_id=self.req_id, owner_agent_id="antigravity", workspace_id=self.ws_id, relative_path="a", target_path=self._target("a"), expected_sha256="xyz"),
        ):
            with self.assertRaises(ArtifactUploadError):
                self.mgr.start(**bad_kwargs)

    def test_default_upload_root_id_and_dir_outside_control_dir(self):
        from pathlib import Path
        from artifact_upload import (
            DEFAULT_UPLOAD_LOCAL_ROOT_ID,
            default_artifact_upload_dir,
        )
        self.assertEqual(DEFAULT_UPLOAD_LOCAL_ROOT_ID, "default-uploads")
        upload_dir = Path(default_artifact_upload_dir())
        self.assertEqual(upload_dir.name, "AirBridgeUploads")
        self.assertNotIn("AppData", str(upload_dir))


if __name__ == "__main__":
    unittest.main()
