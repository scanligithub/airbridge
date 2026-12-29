# -*- coding: utf-8 -*-
"""Zero-touch PDF export workflow for an active OrCAD Capture Session.

Migrated from the legacy ``orcad-pdf-export`` Skill onto the Skill-owned
``CaptureTclQueue`` + generic ``TransportClientAdapter`` architecture
(ADR-006 / ADR-013 / ADR-014).  Never calls ``/api/v1/eda/*``, legacy
``/api/v1/fs/*``, ``target_file``, ``keep_open``, or ``WM_CLOSE``.
"""
from __future__ import annotations

import base64
import hashlib
import json
import ntpath
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Mapping, Optional

from airbridge_client import AirBridgeHTTPError, call_with_rate_limit_backoff
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclQueue
from capture_session import (
    CaptureAuthorizationError,
    CaptureSession,
    CaptureStateTransitionError,
    SessionState,
)


DEFAULT_TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "pdf" / "export_pdf.tcl"
)
_JOB_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_REQUIRED_RESULT_FIELDS = frozenset({"STATUS", "PDF_PATH", "PDF_SIZE", "MESSAGE"})


class CapturePdfExportError(RuntimeError):
    """Raised when Capture PDF export preflight, Tcl execution, or validation fails."""


class CapturePdfOutcomeUnknown(CapturePdfExportError):
    """Raised when the remote Tcl export outcome is indeterminate; never resubmit."""

    def __init__(self, message: str, request_id: str):
        self.request_id = request_id
        super().__init__(message)


DEFAULT_PULL_CHUNK_BYTES = 40960
DEFAULT_PUSH_CHUNK_BYTES = 24576
DEFAULT_MAX_RATE_LIMIT_RETRIES = 12


@dataclass(frozen=True)
class PulledFileResult:
    remote_path: str
    local_path: str
    size: int
    sha256: str
    chunk_count: int


@dataclass(frozen=True)
class PushedFileResult:
    local_path: str
    remote_path: str
    size: int
    sha256: str
    chunk_count: int


@dataclass(frozen=True)
class CapturePdfExportResult:
    request_id: str
    job_id: str
    pdf_path: str
    pdf_size: int
    result_marker_path: str
    message: str
    local_path: Optional[str] = None
    local_sha256: Optional[str] = None


def _normalize_windows_path(path: str) -> str:
    return ntpath.normcase(ntpath.normpath(str(path or "").replace("/", "\\")))


def _tcl_forward_path(path: str) -> str:
    return str(path).replace("\\", "/")


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def tcl_quote(value: str) -> str:
    """Quote a Tcl value without allowing substitutions or command injection."""
    escaped = (
        str(value)
        .replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("\r", "\\r")
        .replace("\n", "\\n")
        .replace("\t", "\\t")
    )
    return '"{}"'.format(escaped)


def validate_pages_spec(pages: Optional[str]) -> Optional[tuple[int, int]]:
    """Validate an optional 1-based schematic page or contiguous range (e.g. '3' or '1-3')."""
    if pages is None:
        return None
    text = str(pages).strip()
    if not text:
        return None
    match = re.fullmatch(r"([1-9][0-9]*)(?:\s*-\s*([1-9][0-9]*))?", text)
    if not match:
        raise CapturePdfExportError(
            "pages must be a positive 1-based page number or range (e.g. '3' or '1-3')"
        )
    first = int(match.group(1))
    last = int(match.group(2)) if match.group(2) else first
    if first > last or last > 10000:
        raise CapturePdfExportError(
            "pages range must satisfy 1 <= first <= last <= 10000"
        )
    return first, last


def validate_export_inputs(
    out_dir: str,
    pdf_name: str,
    gs_exe: str,
    ps_driver: str,
) -> tuple[str, str, str, str]:
    """Validate Host-B PDF export inputs without touching the Host-A filesystem."""
    clean_out_dir = str(out_dir or "").strip()
    clean_pdf_name = str(pdf_name or "").strip()
    clean_gs_exe = str(gs_exe or "").strip()
    clean_ps_driver = str(ps_driver or "").strip()

    for label, value in (
        ("out_dir", clean_out_dir),
        ("pdf_name", clean_pdf_name),
        ("gs_exe", clean_gs_exe),
        ("ps_driver", clean_ps_driver),
    ):
        if not value:
            raise ValueError("{} must be non-empty".format(label))
        if any(ch in value for ch in ("\r", "\n", "\x00")):
            raise ValueError("{} must not contain control newlines or NUL".format(label))

    if not PureWindowsPath(clean_out_dir).is_absolute():
        raise ValueError("out_dir must be an absolute Host-B Windows path")
    if not PureWindowsPath(clean_gs_exe).is_absolute():
        raise ValueError("gs_exe must be an absolute Host-B Windows path")
    if not clean_gs_exe.lower().endswith(".exe"):
        raise ValueError("gs_exe must point to gswin64c.exe")
    if (
        not clean_pdf_name.lower().endswith(".pdf")
        or clean_pdf_name.lower() == ".pdf"
        or clean_pdf_name in (".", "..")
        or "/" in clean_pdf_name
        or "\\" in clean_pdf_name
        or ":" in clean_pdf_name
    ):
        raise ValueError("pdf_name must be a plain filename ending in .pdf")

    return clean_out_dir, clean_pdf_name, clean_gs_exe, clean_ps_driver


def render_pdf_export_script(
    template_text: str,
    config_file: str,
    result_file: str,
) -> str:
    """Substitute config/result marker paths into the ASCII-safe Tcl template."""
    if "@CONFIG_FILE@" not in template_text or "@RESULT_FILE@" not in template_text:
        raise CapturePdfExportError("PDF export Tcl template is missing required markers")
    script = template_text.replace(
        "@CONFIG_FILE@", tcl_quote(_tcl_forward_path(config_file))
    ).replace(
        "@RESULT_FILE@", tcl_quote(_tcl_forward_path(result_file))
    )
    if "@CONFIG_FILE@" in script or "@RESULT_FILE@" in script:
        raise CapturePdfExportError("Unresolved marker remained in PDF export Tcl script")
    return script


def parse_pdf_export_result(text: str) -> dict[str, str]:
    """Parse the 4-line key=value PDF export summary."""
    values: dict[str, str] = {}
    for line in str(text or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    if not _REQUIRED_RESULT_FIELDS.issubset(values):
        missing = sorted(_REQUIRED_RESULT_FIELDS - set(values))
        raise CapturePdfExportError(
            "PDF export result is missing fields: {}".format(", ".join(missing))
        )
    return values


def _retry_after_seconds(exc: AirBridgeHTTPError) -> Optional[float]:
    if exc.status_code != 429:
        return None
    payload = exc.payload if isinstance(exc.payload, Mapping) else {}
    err = payload.get("error")
    code = ""
    raw_delay: Any = None
    if isinstance(err, Mapping):
        code = str(err.get("code") or "").strip().upper()
        raw_delay = err.get("retry_after_seconds")
    elif isinstance(err, str):
        code = err.strip().upper()
    if code and code != "AGENT_RATE_LIMITED":
        return None
    try:
        delay = float(raw_delay) if raw_delay is not None else 5.0
    except (TypeError, ValueError):
        delay = 5.0
    return max(0.1, min(delay, 60.0))


def _fs_call_with_rate_limit_backoff(
    client: Any,
    action: str,
    payload: Mapping[str, Any],
    *,
    max_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Call client.filesystem once, retrying ONLY on HTTP 429 with same request_id."""
    if max_retries < 0:
        raise ValueError("max_retries must be non-negative")
    args = dict(payload)
    if not args.get("request_id"):
        args["request_id"] = str(uuid.uuid4())
    attempts = 0
    while True:
        try:
            resp = client.filesystem(action, args)
        except AirBridgeHTTPError as exc:
            delay = _retry_after_seconds(exc)
            if delay is not None and attempts < max_retries:
                attempts += 1
                sleep_fn(delay)
                continue
            raise
        if not isinstance(resp, Mapping) or resp.get("success") is not True:
            raise CapturePdfExportError(
                "Workspace {} failed for {}".format(action, args.get("path", ""))
            )
        return dict(resp)


def _is_already_exists_error(exc: AirBridgeHTTPError) -> bool:
    payload = getattr(exc, "payload", None)
    if isinstance(payload, Mapping):
        err = payload.get("error")
        if isinstance(err, Mapping) and str(err.get("code") or "").upper() == "ALREADY_EXISTS":
            return True
        if str(payload.get("code") or "").upper() == "ALREADY_EXISTS":
            return True
    return "ALREADY_EXISTS" in str(exc).upper()


def _ensure_remote_dir(
    client: Any,
    remote_dir: str,
    *,
    max_rate_limit_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> None:
    try:
        resp = _fs_call_with_rate_limit_backoff(
            client,
            "mkdir",
            {"path": remote_dir, "parents": True, "request_id": str(uuid.uuid4())},
            max_retries=max_rate_limit_retries,
            sleep_fn=sleep_fn,
        )
    except AirBridgeHTTPError as exc:
        if not _is_already_exists_error(exc):
            raise
        info = _fs_call_with_rate_limit_backoff(
            client,
            "stat",
            {"path": remote_dir, "request_id": str(uuid.uuid4())},
            max_retries=max_rate_limit_retries,
            sleep_fn=sleep_fn,
        )
        if not isinstance(info, Mapping) or info.get("is_dir") is not True:
            raise CapturePdfExportError(
                "Remote parent path exists but is not a directory: {}".format(remote_dir)
            ) from exc
        return
    if not isinstance(resp, Mapping) or resp.get("success") is not True:
        raise CapturePdfExportError(
            "Cannot create remote directory: {}".format(remote_dir)
        )


def push_remote_file(
    client: Any,
    local_path: str | Path,
    remote_path: str,
    *,
    chunk_bytes: int = DEFAULT_PUSH_CHUNK_BYTES,
    overwrite: bool = False,
    ensure_parent_dir: bool = True,
    max_rate_limit_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> PushedFileResult:
    """Upload a local Host-A file to a bound Host-B Workspace with SHA-256 verification.

    Uses ``mode="w"`` for the first chunk and strictly ``mode="a"`` for every
    subsequent chunk (<= 40 KiB), backs off cleanly on HTTP 429
    ``AGENT_RATE_LIMITED`` while reusing the exact same ``request_id`` per chunk,
    checks cumulative receipt size after each chunk, and verifies final remote
    size and SHA-256 via ``stat``.
    """
    source = Path(local_path)
    if not source.is_file():
        raise CapturePdfExportError("local_path does not exist or is not a file: {}".format(source))
    clean_remote = str(remote_path or "").strip()
    if not clean_remote or not PureWindowsPath(clean_remote).is_absolute():
        raise ValueError("remote_path must be an absolute Host-B Windows path")
    if (
        isinstance(chunk_bytes, bool)
        or not isinstance(chunk_bytes, int)
        or not 1 <= chunk_bytes <= DEFAULT_PULL_CHUNK_BYTES
    ):
        raise ValueError("chunk_bytes must be between 1 and {}".format(DEFAULT_PULL_CHUNK_BYTES))

    # Non-overwrite guard via read-only stat before touching the remote file
    if not overwrite:
        try:
            existing = _fs_call_with_rate_limit_backoff(
                client,
                "stat",
                {"path": clean_remote, "request_id": str(uuid.uuid4())},
                max_retries=max_rate_limit_retries,
                sleep_fn=sleep_fn,
            )
            if isinstance(existing, Mapping) and existing.get("exists") is not False:
                if existing.get("is_dir") is True:
                    raise CapturePdfExportError("remote_path is a directory: {}".format(clean_remote))
                if existing.get("size") is not None or existing.get("exists") is True:
                    raise CapturePdfExportError(
                        "Remote file already exists: {}. Pass overwrite=True only when replacement is intended.".format(
                            clean_remote
                        )
                    )
        except AirBridgeHTTPError as exc:
            if getattr(exc, "status_code", None) != 404:
                raise

    if ensure_parent_dir:
        parent = str(PureWindowsPath(clean_remote).parent)
        if parent and parent != clean_remote:
            _ensure_remote_dir(
                client,
                parent,
                max_rate_limit_retries=max_rate_limit_retries,
                sleep_fn=sleep_fn,
            )

    data = source.read_bytes()
    local_size = len(data)
    local_sha256 = hashlib.sha256(data).hexdigest()

    offset = 0
    chunk_count = 0
    while offset < local_size or chunk_count == 0:
        piece = data[offset : offset + chunk_bytes]
        mode = "w" if chunk_count == 0 else "a"
        chunk_req_id = str(uuid.uuid4())
        receipt = _fs_call_with_rate_limit_backoff(
            client,
            "write",
            {
                "path": clean_remote,
                "content": base64.b64encode(piece).decode("ascii"),
                "is_base64": True,
                "mode": mode,
                "request_id": chunk_req_id,
            },
            max_retries=max_rate_limit_retries,
            sleep_fn=sleep_fn,
        )
        if not isinstance(receipt, Mapping) or receipt.get("success") is not True:
            raise CapturePdfExportError(
                "Remote write failed at chunk {} (offset {}) for {}".format(chunk_count, offset, clean_remote)
            )
        offset += len(piece)
        chunk_count += 1
        rec_size = receipt.get("size", receipt.get("total_size"))
        if isinstance(rec_size, int) and not isinstance(rec_size, bool) and rec_size != offset:
            raise CapturePdfExportError(
                "Remote chunk write size mismatch for {}: expected {}, got {}".format(
                    clean_remote, offset, rec_size
                )
            )
        if not piece:
            break

    st = _fs_call_with_rate_limit_backoff(
        client,
        "stat",
        {"path": clean_remote, "request_id": str(uuid.uuid4())},
        max_retries=max_rate_limit_retries,
        sleep_fn=sleep_fn,
    )
    if st.get("exists") is False or st.get("is_dir") is True:
        raise CapturePdfExportError("Uploaded remote file missing or is a directory: {}".format(clean_remote))
    remote_size = st.get("size", st.get("total_size", st.get("length")))
    if isinstance(remote_size, bool) or not isinstance(remote_size, int) or remote_size != local_size:
        raise CapturePdfExportError(
            "Uploaded file size mismatch for {}: expected {}, got {}".format(
                clean_remote, local_size, remote_size
            )
        )
    remote_sha = str(st.get("sha256") or "").strip().lower()
    if remote_sha and remote_sha != local_sha256:
        raise CapturePdfExportError(
            "Uploaded file SHA-256 mismatch for {}: expected {}, got {}".format(
                clean_remote, local_sha256, remote_sha
            )
        )
    return PushedFileResult(
        local_path=str(source),
        remote_path=clean_remote,
        size=local_size,
        sha256=local_sha256,
        chunk_count=chunk_count,
    )


def pull_remote_file(
    client: Any,
    remote_path: str,
    local_path: str | Path,
    *,
    chunk_bytes: int = DEFAULT_PULL_CHUNK_BYTES,
    overwrite: bool = False,
    max_rate_limit_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> PulledFileResult:
    """Download a file from a bound Host-B Workspace to Host A with SHA-256 verification.

    Reads in bounded chunks (<= 40 KiB), backs off cleanly on HTTP 429
    ``AGENT_RATE_LIMITED`` while preserving the same ``request_id`` per chunk,
    writes atomically via a temporary ``.part`` file, and cleans up on error.
    """
    clean_remote = str(remote_path or "").strip()
    if not clean_remote or not PureWindowsPath(clean_remote).is_absolute():
        raise ValueError("remote_path must be an absolute Host-B Windows path")
    if (
        isinstance(chunk_bytes, bool)
        or not isinstance(chunk_bytes, int)
        or not 1 <= chunk_bytes <= DEFAULT_PULL_CHUNK_BYTES
    ):
        raise ValueError("chunk_bytes must be between 1 and {}".format(DEFAULT_PULL_CHUNK_BYTES))

    target = Path(local_path)
    if target.exists():
        if target.is_dir():
            raise CapturePdfExportError("local_path is a directory: {}".format(target))
        if not overwrite:
            raise CapturePdfExportError(
                "Local file already exists: {}. Pass overwrite=True only when replacement is intended.".format(target)
            )
    target.parent.mkdir(parents=True, exist_ok=True)

    st = _fs_call_with_rate_limit_backoff(
        client,
        "stat",
        {"path": clean_remote, "request_id": str(uuid.uuid4())},
        max_retries=max_rate_limit_retries,
        sleep_fn=sleep_fn,
    )
    if st.get("exists") is False or st.get("is_dir") is True:
        raise CapturePdfExportError("Remote file does not exist or is a directory: {}".format(clean_remote))
    raw_size = st.get("size", st.get("total_size", st.get("length")))
    if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
        raise CapturePdfExportError("Remote stat returned invalid file size for {}".format(clean_remote))
    raw_sha = st.get("sha256")
    expected_sha256 = str(raw_sha).strip().lower() if raw_sha else ""
    if expected_sha256 and not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise CapturePdfExportError("Remote stat returned invalid sha256 digest")

    tmp_path = target.with_name("{}.{}.part".format(target.name, uuid.uuid4().hex[:8]))
    hasher = hashlib.sha256()
    offset = 0
    chunks = 0
    try:
        with tmp_path.open("wb") as fh:
            while offset < raw_size:
                req_len = min(chunk_bytes, raw_size - offset)
                resp = _fs_call_with_rate_limit_backoff(
                    client,
                    "read",
                    {
                        "path": clean_remote,
                        "offset": offset,
                        "as_base64": True,
                        "max_preview_bytes": req_len,
                        "request_id": str(uuid.uuid4()),
                    },
                    max_retries=max_rate_limit_retries,
                    sleep_fn=sleep_fn,
                )
                b64 = resp.get("content", "")
                piece = base64.b64decode(str(b64).encode("ascii")) if b64 else b""
                if not piece:
                    raise CapturePdfExportError(
                        "Remote file read stalled at offset {}/{} for {}".format(offset, raw_size, clean_remote)
                    )
                fh.write(piece)
                hasher.update(piece)
                offset += len(piece)
                chunks += 1
        actual_sha256 = hasher.hexdigest()
        if offset != raw_size:
            raise CapturePdfExportError(
                "Downloaded byte count mismatch: got={}, expected={}".format(offset, raw_size)
            )
        if expected_sha256 and actual_sha256 != expected_sha256:
            raise CapturePdfExportError(
                "Downloaded SHA-256 mismatch: local={}, remote={}".format(actual_sha256, expected_sha256)
            )
        if overwrite:
            os.replace(tmp_path, target)
        else:
            tmp_path.rename(target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return PulledFileResult(
        remote_path=clean_remote,
        local_path=str(target),
        size=offset,
        sha256=actual_sha256,
        chunk_count=chunks,
    )


def build_remote_stat_command(host_path: str) -> str:
    """Build a read-only PowerShell command returning JSON metadata for one path."""
    return (
        "$ErrorActionPreference='Stop'; "
        "$p=" + _ps_quote(host_path) + "; "
        "if (-not (Test-Path -LiteralPath $p)) { "
        "@{exists=$false; path=$p} | ConvertTo-Json -Compress; exit 0 }; "
        "$item=Get-Item -LiteralPath $p -Force; "
        "if ($item.PSIsContainer) { "
        "@{exists=$true; is_dir=$true; path=$item.FullName; length=0} | ConvertTo-Json -Compress } "
        "else { "
        "@{exists=$true; is_dir=$false; path=$item.FullName; length=[int64]$item.Length; "
        "last_write_utc=$item.LastWriteTimeUtc.ToString('o')} | ConvertTo-Json -Compress }"
    )


class CapturePdfExporter:
    """Export the active DboDesign of a READY Capture Session to PDF."""

    def __init__(
        self,
        client: Any,
        queue: CaptureTclQueue,
        session: CaptureSession,
        *,
        template_path: Optional[str | Path] = None,
    ) -> None:
        if client is None or queue is None or session is None:
            raise ValueError("client, queue, and session are required")
        self.client = client
        self.queue = queue
        self.session = session
        self.template_path = Path(template_path) if template_path else DEFAULT_TEMPLATE_PATH

    def export_active_design(
        self,
        *,
        out_dir: str,
        pdf_name: str,
        gs_exe: str,
        ps_driver: str = "Ghostscript PDF",
        overwrite: bool = False,
        pages: Optional[str] = None,
        page_name: Optional[str] = None,
        fast_visual: bool = False,
        user_authorized: bool = False,
        timeout_seconds: float = 600.0,
        job_id: Optional[str] = None,
        local_output_path: Optional[str | Path] = None,
        local_overwrite: bool = False,
        pull_chunk_bytes: int = DEFAULT_PULL_CHUNK_BYTES,
        max_rate_limit_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> CapturePdfExportResult:
        """Export the currently active DboDesign to PDF via the Tcl Bridge queue."""
        if user_authorized is not True:
            raise CaptureAuthorizationError(
                "PDF export requires explicit user authorization"
            )
        if self.session.state is not SessionState.READY:
            raise CaptureStateTransitionError(
                "PDF export requires a READY Capture Session (current: {})".format(
                    self.session.state.value
                )
            )
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
            or timeout_seconds > 3600
        ):
            raise ValueError("timeout_seconds must be in (0, 3600]")

        clean_out_dir, clean_pdf_name, clean_gs_exe, clean_ps_driver = (
            validate_export_inputs(out_dir, pdf_name, gs_exe, ps_driver)
        )
        clean_page_name = str(page_name or "").strip()
        if clean_page_name and any(ch in clean_page_name for ch in ("\r", "\n", "\x00")):
            raise ValueError("page_name must not contain control newlines or NUL")
        page_range = validate_pages_spec(pages)
        if clean_page_name and page_range is not None:
            raise ValueError("pages and page_name are mutually exclusive; choose one")
        selected_job_id = str(job_id).strip().lower() if job_id else uuid.uuid4().hex
        if not _JOB_ID_PATTERN.fullmatch(selected_job_id):
            raise ValueError("job_id must be a 32-character lowercase hex string")

        session_dir = str(self.session.manifest.remote_session_dir or "").strip()
        if not session_dir:
            raise CapturePdfExportError("Capture Session manifest has no remote_session_dir")

        # 1. Read-only Host-B preflight via generic Shell (supports paths outside
        #    the bound Workspace root, such as C:\Program Files\gs\...\gswin64c.exe).
        gs_info = self._remote_stat(clean_gs_exe, "Ghostscript")
        if not gs_info.get("exists") or gs_info.get("is_dir") or int(gs_info.get("length", 0)) <= 0:
            raise CapturePdfExportError(
                "Ghostscript executable does not exist as a file on Host B: {}".format(
                    clean_gs_exe
                )
            )

        expected_pdf_path = str(PureWindowsPath(clean_out_dir) / clean_pdf_name)
        existing_pdf = self._remote_stat(expected_pdf_path, "Target PDF")
        if existing_pdf.get("exists"):
            if existing_pdf.get("is_dir"):
                raise CapturePdfExportError(
                    "PDF output path is a directory: {}".format(expected_pdf_path)
                )
            if not overwrite:
                raise CapturePdfExportError(
                    "Output PDF already exists: {}. Pass overwrite=True only when replacement is intended.".format(
                        expected_pdf_path
                    )
                )

        # 2. Write UTF-8 config sidecar inside the bound Capture Session directory.
        export_dir = ntpath.join(session_dir, "pdf_export")
        config_file = ntpath.join(export_dir, "config_{}.txt".format(selected_job_id))
        result_file = ntpath.join(export_dir, "result_{}.txt".format(selected_job_id))
        self._rfs_mkdir(export_dir)
        config_lines = [
            _tcl_forward_path(clean_out_dir),
            clean_pdf_name,
            _tcl_forward_path(clean_gs_exe),
            clean_ps_driver,
            "1" if overwrite else "0",
        ]
        if page_range is not None or fast_visual or clean_page_name:
            config_lines.append(f"{page_range[0]}-{page_range[1]}" if page_range is not None else "")
        if fast_visual or clean_page_name:
            config_lines.append("1" if fast_visual else "0")
        if clean_page_name:
            config_lines.append(clean_page_name)
        config_text = "\n".join(config_lines)
        self._rfs_write_utf8(config_file, config_text)

        template_text = self.template_path.read_text(encoding="utf-8")
        script = render_pdf_export_script(template_text, config_file, result_file)

        # 3. Execute inside the Skill-owned READY Capture Session queue.
        try:
            tcl_result = self.queue.execute(
                script,
                user_authorized=True,
                timeout_seconds=timeout_seconds,
            )
        except CaptureTclOutcomeUnknown as exc:
            raise CapturePdfOutcomeUnknown(
                "Capture PDF export outcome is UNKNOWN; do not resubmit. Reconcile Request ID {}".format(
                    exc.request_id
                ),
                exc.request_id,
            ) from exc

        if not tcl_result.success:
            raise CapturePdfExportError(
                "Capture PDF export Tcl failed: {}".format(tcl_result.error_info)
            )

        parsed = parse_pdf_export_result(tcl_result.value)
        if parsed["STATUS"] != "OK":
            raise CapturePdfExportError(
                "PDF export failed on Host B ({}): {}".format(
                    parsed["STATUS"], parsed["MESSAGE"]
                )
            )

        reported_pdf_path = parsed["PDF_PATH"]
        if _normalize_windows_path(reported_pdf_path) != _normalize_windows_path(
            expected_pdf_path
        ):
            raise CapturePdfExportError(
                "Reported PDF path does not match requested target: {} != {}".format(
                    reported_pdf_path, expected_pdf_path
                )
            )

        try:
            expected_size = int(parsed["PDF_SIZE"])
        except ValueError as exc:
            raise CapturePdfExportError(
                "Reported PDF_SIZE is not an integer: {}".format(parsed["PDF_SIZE"])
            ) from exc
        if expected_size <= 0:
            raise CapturePdfExportError("Reported PDF_SIZE must be positive")

        # 4. Verify the final PDF exists on Host B and matches reported byte size.
        final_info = self._remote_stat(expected_pdf_path, "Generated PDF")
        if not final_info.get("exists") or final_info.get("is_dir"):
            raise CapturePdfExportError(
                "Generated PDF was not found on Host B: {}".format(expected_pdf_path)
            )
        actual_size = int(final_info.get("length", 0))
        if actual_size <= 0 or actual_size != expected_size:
            raise CapturePdfExportError(
                "PDF size verification failed: Tcl={}, HostB={}".format(
                    expected_size, actual_size
                )
            )

        # Best-effort cleanup of only this job's temporary config sidecar; keep
        # the result marker for auditability.
        try:
            self.client.filesystem(
                "rm",
                {"path": config_file, "request_id": str(uuid.uuid4())},
            )
        except Exception:
            pass

        local_path_out: Optional[str] = None
        local_sha_out: Optional[str] = None
        if local_output_path is not None:
            pulled = pull_remote_file(
                self.client,
                expected_pdf_path,
                local_output_path,
                chunk_bytes=pull_chunk_bytes,
                overwrite=local_overwrite,
                max_rate_limit_retries=max_rate_limit_retries,
                sleep_fn=sleep_fn,
            )
            local_path_out = pulled.local_path
            local_sha_out = pulled.sha256

        return CapturePdfExportResult(
            request_id=tcl_result.request_id,
            job_id=selected_job_id,
            pdf_path=expected_pdf_path,
            pdf_size=actual_size,
            result_marker_path=result_file,
            message=parsed["MESSAGE"],
            local_path=local_path_out,
            local_sha256=local_sha_out,
        )

    def _remote_stat(self, host_path: str, label: str) -> dict[str, Any]:
        rid = str(uuid.uuid4())
        timeout = (
            self.session.config.shell_timeout_seconds if self.session.config else 60
        )
        command = build_remote_stat_command(host_path)
        response = call_with_rate_limit_backoff(
            lambda: self.client.shell_execute(
                command,
                shell="powershell",
                task_timeout_seconds=timeout,
                async_mode=False,
                request_id=rid,
            )
        )
        if not isinstance(response, Mapping):
            raise CapturePdfExportError("{} stat returned a non-object response".format(label))
        if response.get("request_id") != rid or response.get("state") != "completed":
            raise CapturePdfExportError("{} stat was not confirmed complete".format(label))
        result = response.get("result")
        if (
            not isinstance(result, Mapping)
            or result.get("success") is not True
            or result.get("exit_code") != 0
        ):
            raise CapturePdfExportError("{} stat failed on Host B".format(label))
        try:
            payload = json.loads(str(result.get("stdout") or ""))
        except json.JSONDecodeError as exc:
            raise CapturePdfExportError("{} stat stdout is invalid JSON".format(label)) from exc
        if not isinstance(payload, Mapping) or "exists" not in payload:
            raise CapturePdfExportError("{} stat payload is incomplete".format(label))
        return dict(payload)

    def _rfs_mkdir(self, remote_dir: str) -> None:
        _ensure_remote_dir(self.client, remote_dir)

    def _rfs_write_utf8(self, remote_path: str, content: str) -> None:
        resp = _fs_call_with_rate_limit_backoff(
            self.client,
            "write",
            {
                "path": remote_path,
                "content": content,
                "is_base64": False,
                "mode": "w",
                "request_id": str(uuid.uuid4()),
            },
        )
        if not isinstance(resp, Mapping) or resp.get("success") is not True:
            raise CapturePdfExportError(
                "Cannot upload PDF export config sidecar: {}".format(remote_path)
            )
