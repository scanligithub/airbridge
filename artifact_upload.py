# artifact_upload.py
# -*- coding: utf-8 -*-
"""Host-B single-active-transfer manager for Artifact-RFS binary uploads.

Symmetric counterpart to ``artifact_download.py``.  Receives ABFP
``FILE_START`` / ``FILE_CHUNK`` / ``FILE_END`` / ``FILE_ABORT`` frames directly
into a Workspace-validated Host-B target directory using 4 KiB default chunks,
optional ``zlib`` decompression with a strict zip-bomb cap, streaming SHA-256
verification, and atomic finalization — bypassing per-chunk HTTP 429 limits.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Set


DEFAULT_UPLOAD_LOCAL_ROOT_ID = "default-uploads"
DEFAULT_UPLOAD_CHUNK_SIZE = 4096
MIN_UPLOAD_CHUNK_SIZE = 1024
MAX_UPLOAD_CHUNK_SIZE = 16384
DEFAULT_MAX_UPLOAD_BYTES = 512 * 1024 * 1024  # 512 MiB
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


def default_artifact_upload_dir() -> str:
    """Return a safe per-user default upload staging dir (outside AirBridge control dir)."""
    return str(Path.home() / "Downloads" / "AirBridgeUploads")


class ArtifactUploadError(ValueError):
    """Structured error raised by ArtifactUploadManager."""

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


def _validate_sha256(value: Any, label: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not _HEX64_RE.fullmatch(value):
        raise ArtifactUploadError(
            "INVALID_SHA256", f"{label} must be a 64-character hex string"
        )
    return value.lower()


@dataclass
class _ActiveUpload:
    request_id: str
    owner_agent_id: str
    workspace_id: str
    relative_path: str
    target_path: str
    temp_path: str
    decompress_temp_path: str
    expected_sha256: Optional[str] = None
    wire_sha256: Optional[str] = None
    raw_sha256: Optional[str] = None
    max_file_bytes: Optional[int] = DEFAULT_MAX_UPLOAD_BYTES
    overwrite: bool = False
    file_handle: Any = None
    filesize: int = 0
    wire_size: int = 0
    compression: str = ""
    chunk_size: int = DEFAULT_UPLOAD_CHUNK_SIZE
    total_chunks: int = 0
    received_set: Set[int] = field(default_factory=set)
    expected_chunk: int = 0
    nak_sent_time: Dict[int, float] = field(default_factory=dict)
    started_at: float = field(default_factory=time.monotonic)


class ArtifactUploadManager:
    """Thread-safe manager for one in-flight Host-B Artifact binary upload."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: Optional[_ActiveUpload] = None

    def has_active(self) -> bool:
        with self._lock:
            return self._active is not None

    @property
    def active_request_id(self) -> Optional[str]:
        with self._lock:
            return self._active.request_id if self._active is not None else None

    @property
    def active_owner_agent_id(self) -> Optional[str]:
        with self._lock:
            return self._active.owner_agent_id if self._active is not None else None

    def start(
        self,
        *,
        request_id: str,
        owner_agent_id: str,
        workspace_id: str,
        relative_path: str,
        target_path: str,
        expected_sha256: Optional[str] = None,
        max_file_bytes: Optional[int] = DEFAULT_MAX_UPLOAD_BYTES,
        overwrite: bool = False,
    ) -> None:
        """Reserve the single active upload slot for an Agent-owned Workspace file."""
        try:
            normalized_req = str(uuid.UUID(str(request_id)))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ArtifactUploadError(
                "INVALID_REQUEST_ID", "request_id must be a UUID string"
            ) from exc
        try:
            normalized_ws = str(uuid.UUID(str(workspace_id)))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ArtifactUploadError(
                "INVALID_WORKSPACE_ID", "workspace_id must be a UUID string"
            ) from exc
        owner = str(owner_agent_id or "").strip().lower()
        if not _SAFE_OWNER_RE.fullmatch(owner):
            raise ArtifactUploadError(
                "INVALID_OWNER", "owner_agent_id has an invalid Agent ID format"
            )
        if not isinstance(relative_path, str) or not relative_path.strip():
            raise ArtifactUploadError(
                "INVALID_TARGET_PATH", "relative_path must be non-empty"
            )
        if max_file_bytes is not None and (
            isinstance(max_file_bytes, bool)
            or not isinstance(max_file_bytes, int)
            or max_file_bytes <= 0
        ):
            raise ArtifactUploadError(
                "INVALID_ARGUMENT", "max_file_bytes must be a positive integer or None"
            )
        normalized_sha = _validate_sha256(expected_sha256, "expected_sha256")
        target_dir = os.path.dirname(target_path)
        if not target_dir:
            raise ArtifactUploadError(
                "INVALID_TARGET_PATH", "target_path must include a parent directory"
            )
        temp_path = os.path.join(
            target_dir, f".airbridge_upload_{normalized_req}.part"
        )
        decompress_temp_path = os.path.join(
            target_dir, f".airbridge_upload_{normalized_req}.raw.part"
        )

        with self._lock:
            if self._active is not None:
                raise ArtifactUploadError(
                    "ARTIFACT_TRANSFER_BUSY",
                    "another Artifact upload is already in progress",
                )
            if not overwrite and os.path.exists(target_path):
                raise ArtifactUploadError(
                    "FILE_EXISTS",
                    "destination file already exists; pass overwrite=true to replace",
                )
            os.makedirs(target_dir, exist_ok=True)
            self._active = _ActiveUpload(
                request_id=normalized_req,
                owner_agent_id=owner,
                workspace_id=normalized_ws,
                relative_path=relative_path,
                target_path=target_path,
                temp_path=temp_path,
                decompress_temp_path=decompress_temp_path,
                expected_sha256=normalized_sha,
                max_file_bytes=max_file_bytes,
                overwrite=bool(overwrite),
            )

    def on_file_start(self, meta: Dict[str, Any]) -> Dict[str, Any]:
        """Open the Workspace staging temp file upon receiving FILE_START."""
        with self._lock:
            session = self._active
            if session is None:
                raise ArtifactUploadError(
                    "NO_ACTIVE_TRANSFER", "no active Artifact upload session"
                )
            filesize = int(meta.get("filesize", 0) or 0)
            chunk_size = int(
                meta.get("chunk_size", DEFAULT_UPLOAD_CHUNK_SIZE)
                or DEFAULT_UPLOAD_CHUNK_SIZE
            )
            total_chunks = int(meta.get("total_chunks", 0) or 0)
            compression = str(meta.get("compression") or "").strip().lower()
            if compression not in ("", "zlib"):
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "UNSUPPORTED_COMPRESSION",
                    f"unsupported artifact compression: {compression!r}",
                )
            if not (MIN_UPLOAD_CHUNK_SIZE <= chunk_size <= MAX_UPLOAD_CHUNK_SIZE):
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "INVALID_TRANSFER_METADATA",
                    f"chunk_size {chunk_size} out of bounds "
                    f"[{MIN_UPLOAD_CHUNK_SIZE}, {MAX_UPLOAD_CHUNK_SIZE}]",
                )
            wire_size = (
                int(meta.get("wire_size", filesize) or 0)
                if compression == "zlib"
                else filesize
            )
            try:
                raw_sha256 = _validate_sha256(meta.get("raw_sha256"), "raw_sha256")
                wire_sha256 = _validate_sha256(meta.get("wire_sha256"), "wire_sha256")
            except ArtifactUploadError:
                self._cleanup_locked(session)
                raise
            if filesize < 0 or wire_size < 0 or total_chunks < 0:
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "INVALID_TRANSFER_METADATA", "FILE_START metadata is invalid"
                )
            if wire_size > 0 and total_chunks == 0:
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "INVALID_TRANSFER_METADATA",
                    "total_chunks must be positive for non-empty uploads",
                )
            if session.max_file_bytes is not None and (
                filesize > session.max_file_bytes or wire_size > session.max_file_bytes
            ):
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                    f"upload size {filesize} exceeds limit {session.max_file_bytes}",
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
                raise ArtifactUploadError(
                    "STAGING_WRITE_FAILED", f"cannot open upload temp file: {exc}"
                ) from exc
            session.filesize = filesize
            session.wire_size = wire_size
            session.compression = compression
            session.raw_sha256 = raw_sha256
            session.wire_sha256 = wire_sha256
            session.chunk_size = chunk_size
            session.total_chunks = total_chunks
            session.received_set.clear()
            session.expected_chunk = 0
            session.nak_sent_time.clear()
            return {
                "request_id": session.request_id,
                "owner_agent_id": session.owner_agent_id,
                "workspace_id": session.workspace_id,
                "filesize": filesize,
                "wire_size": wire_size,
                "compression": compression,
                "chunk_size": chunk_size,
                "total_chunks": total_chunks,
            }

    def on_file_chunk(self, chunk_idx: int, chunk_data: bytes) -> Dict[str, Any]:
        """Write one chunk idempotently with bounds checks; return progress + optional NAK."""
        nak_idx: Optional[int] = None
        with self._lock:
            session = self._active
            if session is None or session.file_handle is None:
                return {"handled": False, "nak_idx": None, "received": 0, "total": 0}
            if isinstance(chunk_idx, bool) or not isinstance(chunk_idx, int) or chunk_idx < 0:
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "INVALID_CHUNK_INDEX", f"invalid chunk index: {chunk_idx!r}"
                )
            if session.total_chunks > 0 and chunk_idx >= session.total_chunks:
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "INVALID_CHUNK_INDEX",
                    f"chunk index {chunk_idx} exceeds total_chunks {session.total_chunks}",
                )
            if len(chunk_data) > session.chunk_size:
                self._cleanup_locked(session)
                raise ArtifactUploadError(
                    "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                    f"chunk length {len(chunk_data)} exceeds chunk_size {session.chunk_size}",
                )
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
                    raise ArtifactUploadError(
                        "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                        "received bytes exceed max_file_bytes",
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
        """Verify wire size/hash, safely decompress if zlib, check raw SHA-256, and commit."""
        with self._lock:
            session = self._active
            if session is None or session.file_handle is None:
                raise ArtifactUploadError(
                    "NO_ACTIVE_TRANSFER", "no active Artifact upload file handle"
                )
            self._active = None

        request_id = session.request_id
        temp_path = session.temp_path
        target_path = session.target_path
        try:
            expected_wire = (
                session.wire_size if session.compression == "zlib" else session.filesize
            )
            session.file_handle.truncate(expected_wire if expected_wire > 0 else 0)
            session.file_handle.flush()
            session.file_handle.close()
            session.file_handle = None

            actual_wire = os.path.getsize(temp_path)
            if expected_wire > 0 and actual_wire != expected_wire:
                raise ArtifactUploadError(
                    "ARTIFACT_SIZE_MISMATCH",
                    f"expected {expected_wire} wire bytes, received {actual_wire}",
                )
            if session.wire_sha256:
                actual_wire_sha = _sha256_file(temp_path)
                if actual_wire_sha != session.wire_sha256:
                    raise ArtifactUploadError(
                        "ARTIFACT_SHA256_MISMATCH",
                        f"expected wire sha256 {session.wire_sha256}, got {actual_wire_sha}",
                    )

            if session.compression == "zlib":
                actual_size, actual_sha256 = self._decompress_verified(session, temp_path)
                finalize_src = session.decompress_temp_path
            else:
                actual_size = actual_wire
                if session.max_file_bytes is not None and actual_size > session.max_file_bytes:
                    raise ArtifactUploadError(
                        "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                        f"received size {actual_size} exceeds limit {session.max_file_bytes}",
                    )
                actual_sha256 = _sha256_file(temp_path)
                finalize_src = temp_path

            if session.expected_sha256 and actual_sha256 != session.expected_sha256:
                raise ArtifactUploadError(
                    "ARTIFACT_SHA256_MISMATCH",
                    f"expected sha256 {session.expected_sha256}, got {actual_sha256}",
                )
            if session.raw_sha256 and actual_sha256 != session.raw_sha256:
                raise ArtifactUploadError(
                    "ARTIFACT_SHA256_MISMATCH",
                    f"expected raw sha256 {session.raw_sha256}, got {actual_sha256}",
                )
            if not session.overwrite and os.path.exists(target_path):
                raise ArtifactUploadError(
                    "FILE_EXISTS",
                    "destination file appeared before finalization",
                )
            os.replace(finalize_src, target_path)
            if finalize_src != temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            result: Dict[str, Any] = {
                "request_id": request_id,
                "owner_agent_id": session.owner_agent_id,
                "workspace_id": session.workspace_id,
                "relative_path": session.relative_path,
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

    @staticmethod
    def _decompress_verified(session: _ActiveUpload, temp_path: str) -> tuple[int, str]:
        """Decompress zlib wire stream with strict size/zip-bomb protection."""
        max_bytes = session.max_file_bytes
        decomp = zlib.decompressobj()
        digest = hashlib.sha256()
        actual_size = 0
        try:
            with open(temp_path, "rb") as src, open(session.decompress_temp_path, "wb") as dst:
                while True:
                    block = src.read(65536)
                    if not block:
                        break
                    limit = (
                        (max_bytes - actual_size + 1)
                        if max_bytes is not None
                        else (session.filesize - actual_size + 1 if session.filesize > 0 else 0)
                    )
                    chunk = decomp.decompress(block, limit)
                    if chunk:
                        actual_size += len(chunk)
                        if max_bytes is not None and actual_size > max_bytes:
                            raise ArtifactUploadError(
                                "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                                f"decompressed size exceeds limit {max_bytes}",
                            )
                        if session.filesize > 0 and actual_size > session.filesize:
                            raise ArtifactUploadError(
                                "ARTIFACT_SIZE_MISMATCH",
                                f"decompressed size exceeds expected {session.filesize} bytes",
                            )
                        digest.update(chunk)
                        dst.write(chunk)
                    if decomp.unconsumed_tail:
                        raise ArtifactUploadError(
                            "ARTIFACT_SIZE_LIMIT_EXCEEDED"
                            if max_bytes is not None and actual_size >= max_bytes
                            else "ARTIFACT_SIZE_MISMATCH",
                            "decompressed stream exceeded declared size limit",
                        )
                tail = decomp.flush()
                if tail:
                    actual_size += len(tail)
                    if max_bytes is not None and actual_size > max_bytes:
                        raise ArtifactUploadError(
                            "ARTIFACT_SIZE_LIMIT_EXCEEDED",
                            f"decompressed size exceeds limit {max_bytes}",
                        )
                    digest.update(tail)
                    dst.write(tail)
        except zlib.error as exc:
            raise ArtifactUploadError(
                "ARTIFACT_DECOMPRESS_FAILED",
                f"zlib decompression failed: {exc}",
            ) from exc
        if not decomp.eof or decomp.unused_data:
            raise ArtifactUploadError(
                "ARTIFACT_DECOMPRESS_FAILED",
                "zlib stream is truncated or contains trailing data",
            )
        if session.filesize > 0 and actual_size != session.filesize:
            raise ArtifactUploadError(
                "ARTIFACT_SIZE_MISMATCH",
                f"expected {session.filesize} decompressed bytes, got {actual_size}",
            )
        return actual_size, digest.hexdigest()

    def on_abort(self, reason: str = "TRANSFER_ABORTED") -> Optional[Dict[str, str]]:
        """Abort the active upload and unlink partial staging files."""
        with self._lock:
            session = self._active
            if session is None:
                return None
            request_id = session.request_id
            self._cleanup_locked(session)
            return {"request_id": request_id, "reason": reason}

    def _cleanup_locked(self, session: _ActiveUpload) -> None:
        if self._active is session:
            self._active = None
        self._close_and_remove(session)

    @staticmethod
    def _close_and_remove(session: _ActiveUpload) -> None:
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
