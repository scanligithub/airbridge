# artifact_download.py
# -*- coding: utf-8 -*-
"""Host-A single-active-transfer manager for Artifact-RFS binary downloads.

Routes incoming ABFP FILE_START / FILE_CHUNK / FILE_END / FILE_ABORT frames
directly into a validated Host-A Artifact Staging directory with streaming
SHA-256 verification and atomic finalization, bypassing MCP JSON/base64 chunking
and per-chunk HTTP rate limits.
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Set


DEFAULT_LOCAL_ROOT_ID = "default-downloads"
DEFAULT_MAX_FILE_BYTES = 512 * 1024 * 1024  # 512 MiB


def default_artifact_download_dir() -> str:
    """Return a safe per-user default download staging dir (outside AirBridge control dir)."""
    return str(Path.home() / "Downloads" / "AirBridgeDownloads")


class ArtifactDownloadError(ValueError):
    """Structured error raised by ArtifactDownloadManager."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_error(self) -> Dict[str, str]:
        return {"code": self.code, "message": self.message}


def _sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


@dataclass
class _ActiveDownload:
    request_id: str
    local_root_id: str
    local_relative_path: str
    target_path: str
    temp_path: str
    decompress_temp_path: Optional[str] = None
    expected_sha256: Optional[str] = None
    raw_sha256: Optional[str] = None
    max_file_bytes: Optional[int] = None
    overwrite: bool = False
    file_handle: Any = None
    filesize: int = 0
    wire_size: int = 0
    compression: str = ""
    chunk_size: int = 4096
    total_chunks: int = 0
    received_set: Set[int] = field(default_factory=set)
    expected_chunk: int = 0
    nak_sent_time: Dict[int, float] = field(default_factory=dict)
    started_at: float = field(default_factory=time.monotonic)


class ArtifactDownloadManager:
    """Thread-safe manager for one in-flight Host-A Artifact binary download."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: Optional[_ActiveDownload] = None

    def has_active(self) -> bool:
        with self._lock:
            return self._active is not None

    @property
    def active_request_id(self) -> Optional[str]:
        with self._lock:
            return self._active.request_id if self._active is not None else None

    def start(
        self,
        *,
        request_id: str,
        local_root_id: str,
        local_relative_path: str,
        target_path: str,
        expected_sha256: Optional[str] = None,
        max_file_bytes: Optional[int] = None,
        overwrite: bool = False,
    ) -> None:
        normalized_sha = None
        if expected_sha256 is not None:
            if (
                not isinstance(expected_sha256, str)
                or len(expected_sha256) != 64
                or any(ch not in "0123456789abcdefABCDEF" for ch in expected_sha256)
            ):
                raise ArtifactDownloadError(
                    "INVALID_SHA256", "expected_sha256 must be a 64-character hex string"
                )
            normalized_sha = expected_sha256.lower()

        target_dir = os.path.dirname(target_path)
        if not target_dir:
            raise ArtifactDownloadError(
                "INVALID_TARGET_PATH", "target_path must include a parent directory"
            )
        temp_path = os.path.join(
            target_dir, f".airbridge_artifact_{request_id}.part"
        )
        decompress_temp_path = os.path.join(
            target_dir, f".airbridge_artifact_{request_id}.raw.part"
        )

        with self._lock:
            if self._active is not None:
                raise ArtifactDownloadError(
                    "ARTIFACT_TRANSFER_BUSY",
                    "another Artifact download is already in progress",
                )
            if not overwrite and os.path.exists(target_path):
                raise ArtifactDownloadError(
                    "FILE_EXISTS",
                    "destination file already exists in staging root; pass overwrite=true to replace",
                )
            os.makedirs(target_dir, exist_ok=True)
            self._active = _ActiveDownload(
                request_id=request_id,
                local_root_id=local_root_id,
                local_relative_path=local_relative_path,
                target_path=target_path,
                temp_path=temp_path,
                decompress_temp_path=decompress_temp_path,
                expected_sha256=normalized_sha,
                max_file_bytes=max_file_bytes,
                overwrite=bool(overwrite),
            )

    def on_file_start(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """Open the staging temp file upon receiving FILE_START."""
        with self._lock:
            session = self._active
            if session is None:
                raise ArtifactDownloadError(
                    "NO_ACTIVE_TRANSFER", "no active Artifact download session"
                )
            filesize = int(meta.get("filesize", 0) or 0)
            chunk_size = int(meta.get("chunk_size", 4096) or 4096)
            total_chunks = int(meta.get("total_chunks", 0) or 0)
            compression = str(meta.get("compression") or "").strip().lower()
            if compression not in ("", "zlib"):
                self._cleanup_locked(session)
                raise ArtifactDownloadError(
                    "UNSUPPORTED_COMPRESSION",
                    f"unsupported artifact compression: {compression!r}",
                )
            wire_size = int(meta.get("wire_size", filesize) or 0) if compression == "zlib" else filesize
            raw_sha256 = meta.get("raw_sha256")
            if raw_sha256 is not None:
                if (
                    not isinstance(raw_sha256, str)
                    or len(raw_sha256) != 64
                    or any(ch not in "0123456789abcdefABCDEF" for ch in raw_sha256)
                ):
                    self._cleanup_locked(session)
                    raise ArtifactDownloadError(
                        "INVALID_TRANSFER_METADATA", "FILE_START raw_sha256 is invalid"
                    )
                raw_sha256 = raw_sha256.lower()
            if filesize < 0 or wire_size < 0 or chunk_size <= 0 or total_chunks < 0:
                self._cleanup_locked(session)
                raise ArtifactDownloadError(
                    "INVALID_TRANSFER_METADATA", "FILE_START metadata is invalid"
                )
            if session.max_file_bytes is not None and (
                filesize > session.max_file_bytes or wire_size > session.max_file_bytes
            ):
                self._cleanup_locked(session)
                raise ArtifactDownloadError(
                    "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                    f"remote file size {filesize} exceeds staging root limit {session.max_file_bytes}",
                )
            if session.file_handle is not None:
                try:
                    session.file_handle.close()
                except OSError:
                    pass
            try:
                session.file_handle = open(session.temp_path, "wb")
            except OSError as exc:
                self._cleanup_locked(session)
                raise ArtifactDownloadError(
                    "STAGING_WRITE_FAILED", f"cannot open staging temp file: {exc}"
                ) from exc
            session.filesize = filesize
            session.wire_size = wire_size
            session.compression = compression
            session.raw_sha256 = raw_sha256
            session.chunk_size = chunk_size
            session.total_chunks = total_chunks
            session.received_set.clear()
            session.expected_chunk = 0
            session.nak_sent_time.clear()
            return {
                "request_id": session.request_id,
                "filesize": filesize,
                "wire_size": wire_size,
                "compression": compression,
                "total_chunks": total_chunks,
            }

    def on_file_chunk(self, chunk_idx: int, chunk_data: bytes) -> Dict[str, Any]:
        """Write one chunk idempotently and return progress + optional NAK index."""
        nak_idx: Optional[int] = None
        with self._lock:
            session = self._active
            if session is None or session.file_handle is None:
                return {"handled": False, "nak_idx": None, "received": 0, "total": 0}
            if (
                chunk_idx > session.expected_chunk
                and session.expected_chunk not in session.received_set
            ):
                now = time.time()
                if now - session.nak_sent_time.get(session.expected_chunk, 0.0) > 0.25:
                    session.nak_sent_time[session.expected_chunk] = now
                    nak_idx = session.expected_chunk

            if chunk_idx not in session.received_set:
                end_offset = chunk_idx * session.chunk_size + len(chunk_data)
                if (
                    session.max_file_bytes is not None
                    and end_offset > session.max_file_bytes
                ):
                    self._cleanup_locked(session)
                    raise ArtifactDownloadError(
                        "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                        "received bytes exceed staging root max_file_bytes",
                    )
                session.file_handle.seek(chunk_idx * session.chunk_size)
                session.file_handle.write(chunk_data)
                session.received_set.add(chunk_idx)
                while session.expected_chunk in session.received_set:
                    session.expected_chunk += 1

            return {
                "handled": True,
                "nak_idx": nak_idx,
                "received": len(session.received_set),
                "total": session.total_chunks,
            }

    def on_file_end(self) -> Dict[str, Any]:
        """Finalize temp file, verify size & SHA-256, decompress if zlib, and atomically move into place."""
        with self._lock:
            session = self._active
            if session is None or session.file_handle is None:
                raise ArtifactDownloadError(
                    "NO_ACTIVE_TRANSFER", "no active Artifact download file handle"
                )
            self._active = None

        request_id = session.request_id
        temp_path = session.temp_path
        target_path = session.target_path
        try:
            expected_wire = session.wire_size if session.compression == "zlib" else session.filesize
            if expected_wire > 0:
                session.file_handle.truncate(expected_wire)
            else:
                session.file_handle.truncate(0)
            session.file_handle.flush()
            session.file_handle.close()
            session.file_handle = None

            actual_wire = os.path.getsize(temp_path)
            if expected_wire > 0 and actual_wire != expected_wire:
                raise ArtifactDownloadError(
                    "ARTIFACT_SIZE_MISMATCH",
                    f"expected {expected_wire} wire bytes, received {actual_wire}",
                )

            if session.compression == "zlib":
                out_path = session.decompress_temp_path or (temp_path + ".raw")
                max_bytes = session.max_file_bytes
                decomp = zlib.decompressobj()
                digest = hashlib.sha256()
                actual_size = 0
                try:
                    with open(temp_path, "rb") as src, open(out_path, "wb") as dst:
                        while True:
                            block = src.read(65536)
                            if not block:
                                break
                            remaining_limit = (
                                (max_bytes - actual_size + 1)
                                if max_bytes is not None
                                else (session.filesize - actual_size + 1 if session.filesize > 0 else 0)
                            )
                            chunk = decomp.decompress(block, remaining_limit)
                            if chunk:
                                actual_size += len(chunk)
                                if max_bytes is not None and actual_size > max_bytes:
                                    raise ArtifactDownloadError(
                                        "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                                        f"decompressed size exceeds limit {max_bytes}",
                                    )
                                if session.filesize > 0 and actual_size > session.filesize:
                                    raise ArtifactDownloadError(
                                        "ARTIFACT_SIZE_MISMATCH",
                                        f"decompressed size exceeds expected {session.filesize} bytes",
                                    )
                                digest.update(chunk)
                                dst.write(chunk)
                            if decomp.unconsumed_tail:
                                raise ArtifactDownloadError(
                                    "ARTIFACT_SIZE_LIMIT_EXCEEDED"
                                    if max_bytes is not None and actual_size >= max_bytes
                                    else "ARTIFACT_SIZE_MISMATCH",
                                    "decompressed stream exceeded declared size limit",
                                )
                        tail = decomp.flush()
                        if tail:
                            actual_size += len(tail)
                            if max_bytes is not None and actual_size > max_bytes:
                                raise ArtifactDownloadError(
                                    "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                                    f"decompressed size exceeds limit {max_bytes}",
                                )
                            digest.update(tail)
                            dst.write(tail)
                except zlib.error as exc:
                    raise ArtifactDownloadError(
                        "ARTIFACT_DECOMPRESS_FAILED",
                        f"zlib decompression failed: {exc}",
                    ) from exc
                if not decomp.eof or decomp.unused_data:
                    raise ArtifactDownloadError(
                        "ARTIFACT_DECOMPRESS_FAILED",
                        "zlib stream is truncated or contains trailing data",
                    )
                if session.filesize > 0 and actual_size != session.filesize:
                    raise ArtifactDownloadError(
                        "ARTIFACT_SIZE_MISMATCH",
                        f"expected {session.filesize} decompressed bytes, got {actual_size}",
                    )
                actual_sha256 = digest.hexdigest()
                finalize_src = out_path
            else:
                actual_size = actual_wire
                if session.max_file_bytes is not None and actual_size > session.max_file_bytes:
                    raise ArtifactDownloadError(
                        "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                        f"received size {actual_size} exceeds limit {session.max_file_bytes}",
                    )
                actual_sha256 = _sha256_file(temp_path)
                finalize_src = temp_path

            if session.expected_sha256 and actual_sha256 != session.expected_sha256:
                raise ArtifactDownloadError(
                    "ARTIFACT_SHA256_MISMATCH",
                    f"expected sha256 {session.expected_sha256}, got {actual_sha256}",
                )
            if session.raw_sha256 and actual_sha256 != session.raw_sha256:
                raise ArtifactDownloadError(
                    "ARTIFACT_SHA256_MISMATCH",
                    f"expected raw sha256 {session.raw_sha256}, got {actual_sha256}",
                )
            if not session.overwrite and os.path.exists(target_path):
                raise ArtifactDownloadError(
                    "FILE_EXISTS",
                    "destination file appeared before finalization",
                )
            os.replace(finalize_src, target_path)
            if finalize_src != temp_path:
                try:
                    if os.path.exists(temp_path):
                        os.remove(temp_path)
                except OSError:
                    pass
            result = {
                "request_id": request_id,
                "local_root_id": session.local_root_id,
                "local_relative_path": session.local_relative_path,
                "size_bytes": actual_size,
                "wire_bytes": actual_wire,
                "sha256": actual_sha256,
                "elapsed_seconds": round(max(0.0, time.monotonic() - session.started_at), 3),
            }
            if session.compression:
                result["compression"] = session.compression
            return result
        except Exception:
            self._close_and_remove(session)
            raise

    def on_abort(self, reason: str = "TRANSFER_ABORTED") -> Optional[Dict[str, str]]:
        """Abort the active transfer and delete any partial staging file."""
        with self._lock:
            session = self._active
            if session is None:
                return None
            request_id = session.request_id
            self._cleanup_locked(session)
            return {"request_id": request_id, "reason": reason}

    def _cleanup_locked(self, session: _ActiveDownload) -> None:
        if self._active is session:
            self._active = None
        self._close_and_remove(session)

    @staticmethod
    def _close_and_remove(session: _ActiveDownload) -> None:
        if session.file_handle is not None:
            try:
                session.file_handle.close()
            except OSError:
                pass
            session.file_handle = None
        for path in (session.temp_path, session.decompress_temp_path):
            if not path:
                continue
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
