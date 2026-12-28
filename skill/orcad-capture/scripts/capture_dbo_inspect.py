# -*- coding: utf-8 -*-
"""Standalone pure-Dbo read-only design inspector & safe DSN staging (Schema v2).

Decoupled from ``capture_xml.py`` / ``xmatic_ops.tcl``. Never copies original
``.opj`` files (which may embed GBK absolute paths pointing back at the
original ``.dsn``), enforces ASCII staging-root containment on both Host A and
inside Capture Tcl, and returns structured Schema v2 JSON without fragile
``sch/page:net`` string concatenation.
"""
from __future__ import annotations

import base64
import json
import ntpath
import uuid
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Optional

from airbridge_client import call_with_rate_limit_backoff
from capture_pdf_export import tcl_quote
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclQueue
from capture_session import (
    CaptureAuthorizationError,
    CaptureSession,
    CaptureStateTransitionError,
    SessionState,
)


DBO_INSPECT_MAGIC = "AB_CAPTURE_DBO_INSPECT_V2"
EXPORT_PKG_MAGIC = "AB_CAPTURE_EXPORT_PKG_V1"
VALID_MODES = frozenset({"recon", "summary", "page"})
DEFAULT_DBO_INSPECT_TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "dbo" / "inspect_design.tcl"
)
DEFAULT_EXPORT_PKG_TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "dbo" / "export_package.tcl"
)


class CaptureDboInspectError(RuntimeError):
    """Raised when staging or pure-Dbo inspection fails."""


class CaptureDboInspectOutcomeUnknown(CaptureDboInspectError):
    """Raised when the remote Tcl outcome is indeterminate; never resubmit."""

    def __init__(self, message: str, request_id: str):
        self.request_id = request_id
        super().__init__(message)


@dataclass(frozen=True)
class StagedDsnCopy:
    src_dsn: str
    staged_dsn: str
    staging_root: str
    src_size: int
    staged_size: int
    src_sha256: str
    staged_sha256: str
    original_dir: str
    original_lcks_before: tuple[str, ...]


@dataclass(frozen=True)
class CaptureDboInspectResult:
    request_id: str
    schema_version: int
    ok: bool
    mode: str
    dst: str
    dst_size: int
    staging_assert_ok: bool
    is_modified_before: int
    is_modified_after: int
    error: str
    page_count: int = 0
    part_count: int = 0
    pin_count: int = 0
    wire_count: int = 0
    orjson_available: bool = False
    is_hierarchical: bool = False
    hidden_power_pin_count: int = 0
    off_grid_10_part_count: int = 0


@dataclass(frozen=True)
class CaptureExportPackageResult:
    request_id: str
    ok: bool
    package: str
    dst_olb: str
    dst_size: int
    staging_assert_ok: bool
    is_modified_before: int
    is_modified_after: int
    error: str


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _tcl_fwd(path: str) -> str:
    return str(path).replace("\\", "/") if path else ""


def _validate_abs_win(value: str, label: str, *, suffix: Optional[str] = None) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} must be non-empty")
    if any(ch in text for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"{label} must not contain control characters")
    p = PureWindowsPath(text)
    if not p.is_absolute():
        raise ValueError(f"{label} must be an absolute Host-B Windows path")
    if suffix and p.suffix.lower() != suffix.lower():
        raise ValueError(f"{label} must end with {suffix}")
    return text


def validate_ascii_staging_root(staging_root: str) -> str:
    clean = _validate_abs_win(staging_root, "staging_root").rstrip("\\/")
    if not clean.isascii():
        raise ValueError(f"staging_root must be pure ASCII: {staging_root!r}")
    if ".." in PureWindowsPath(clean).parts:
        raise ValueError(f"staging_root must not contain '..': {staging_root!r}")
    return clean


def is_win_path_under_root(candidate: str, root: str) -> bool:
    raw_c = str(candidate or "").strip()
    raw_r = str(root or "").strip()
    if not raw_c or not raw_r:
        return False
    if ".." in PureWindowsPath(raw_c).parts:
        return False
    norm_c = ntpath.normcase(ntpath.normpath(raw_c.replace("/", "\\"))).rstrip("\\")
    norm_r = ntpath.normcase(ntpath.normpath(raw_r.replace("/", "\\"))).rstrip("\\")
    if norm_c == norm_r:
        return True
    return norm_c.startswith(norm_r + "\\")


def _extract_shell_json(response: Mapping[str, Any], context: str) -> dict[str, Any]:
    if not response.get("success", False):
        err = response.get("error") or response.get("stderr") or response
        raise CaptureDboInspectError(f"{context} failed: {err}")
    res = response.get("result")
    stdout = ""
    if isinstance(res, Mapping):
        if int(res.get("exit_code", 0) or 0) != 0:
            stderr = str(res.get("stderr") or "").strip()
            raise CaptureDboInspectError(f"{context} exited {res.get('exit_code')}: {stderr}")
        stdout = str(res.get("stdout") or "")
    else:
        stdout = str(response.get("stdout") or "")
    raw = stdout.strip()
    if not raw:
        raise CaptureDboInspectError(f"{context} returned empty stdout")
    for line in reversed(raw.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                parsed = json.loads(s)
            except json.JSONDecodeError as exc:
                raise CaptureDboInspectError(f"{context} returned invalid JSON: {exc}") from exc
            if isinstance(parsed, dict):
                return parsed
    raise CaptureDboInspectError(f"{context} did not contain a JSON object: {raw[:200]!r}")


def build_stage_dsn_command(
    src_dsn: str,
    staging_root: str,
    *,
    staged_stem: str = "staged_design",
    overwrite: bool = False,
) -> tuple[str, str]:
    """Return ``(powershell_command, staged_dsn_path)`` copying ONLY ``.dsn``.

    Never copies ``.opj`` files because legacy projects frequently embed GBK
    absolute paths that open the original ``.dsn`` instead of the staged copy.
    """
    clean_src = _validate_abs_win(src_dsn, "src_dsn", suffix=".dsn")
    clean_root = validate_ascii_staging_root(staging_root)
    clean_stem = str(staged_stem or "").strip()
    if not clean_stem or not clean_stem.isascii() or any(ch in clean_stem for ch in '\\/:"*?<>|\r\n\x00 '):
        raise ValueError(f"staged_stem must be a simple ASCII filename stem: {staged_stem!r}")

    staged_dsn = ntpath.join(clean_root, f"{clean_stem}.dsn")
    orig_dir = ntpath.dirname(clean_src.replace("/", "\\"))
    if is_win_path_under_root(orig_dir, clean_root) and ntpath.normcase(clean_src) == ntpath.normcase(staged_dsn):
        raise ValueError("staged_dsn must not point to src_dsn itself")

    ow_literal = "$true" if overwrite else "$false"
    cmd = (
        "$ErrorActionPreference='Stop'; "
        f"$src={_ps_quote(clean_src)}; "
        f"$root={_ps_quote(clean_root)}; "
        f"$dst={_ps_quote(staged_dsn)}; "
        f"$origDir={_ps_quote(orig_dir)}; "
        f"$ow={ow_literal}; "
        "if (-not (Test-Path -LiteralPath $src -PathType Leaf)) { throw 'source_dsn_missing' }; "
        "if ((Test-Path -LiteralPath $dst) -and (-not $ow)) { throw 'staged_dsn_exists' }; "
        "New-Item -ItemType Directory -Force -Path $root | Out-Null; "
        "$lcksBefore = @(Get-ChildItem -LiteralPath $origDir -Filter '*.lck' -File -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name | Sort-Object); "
        "Copy-Item -LiteralPath $src -Destination $dst -Force:$ow; "
        "$srcInfo = Get-Item -LiteralPath $src; "
        "$dstInfo = Get-Item -LiteralPath $dst; "
        "$srcHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $src).Hash.ToLowerInvariant(); "
        "$dstHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $dst).Hash.ToLowerInvariant(); "
        "if ($srcHash -ne $dstHash -or $srcInfo.Length -ne $dstInfo.Length) { throw 'stage_copy_hash_mismatch' }; "
        "@{ok=$true;src=$src;dst=$dst;src_size=[int64]$srcInfo.Length;dst_size=[int64]$dstInfo.Length;"
        "src_sha256=$srcHash;dst_sha256=$dstHash;orig_lcks=$lcksBefore} | ConvertTo-Json -Compress"
    )
    return cmd, staged_dsn


def stage_dsn_copy(
    adapter: Any,
    src_dsn: str,
    staging_root: str,
    *,
    staged_stem: str = "staged_design",
    user_authorized: bool = False,
    overwrite: bool = False,
    timeout_seconds: int = 60,
) -> StagedDsnCopy:
    """Copy ONLY the target ``.dsn`` into an ASCII staging dir and verify SHA-256."""
    if user_authorized is not True:
        raise CaptureAuthorizationError("DSN staging copy requires explicit user authorization")
    cmd, staged_dsn = build_stage_dsn_command(
        src_dsn, staging_root, staged_stem=staged_stem, overwrite=overwrite
    )
    rid = str(uuid.uuid4())
    resp = call_with_rate_limit_backoff(
        lambda: adapter.shell_execute(
            cmd,
            shell="powershell",
            task_timeout_seconds=int(timeout_seconds),
            async_mode=False,
            request_id=rid,
        )
    )
    data = _extract_shell_json(resp, "stage_dsn_copy")
    if not data.get("ok"):
        raise CaptureDboInspectError(f"stage_dsn_copy reported failure: {data}")
    orig_lcks = tuple(str(x) for x in (data.get("orig_lcks") or ()))
    src_hash = str(data.get("src_sha256") or "").lower()
    dst_hash = str(data.get("dst_sha256") or "").lower()
    if not src_hash or src_hash != dst_hash:
        raise CaptureDboInspectError("Staged DSN SHA-256 verification failed")
    return StagedDsnCopy(
        src_dsn=str(data.get("src") or src_dsn),
        staged_dsn=str(data.get("dst") or staged_dsn),
        staging_root=validate_ascii_staging_root(staging_root),
        src_size=int(data.get("src_size") or 0),
        staged_size=int(data.get("dst_size") or 0),
        src_sha256=src_hash,
        staged_sha256=dst_hash,
        original_dir=ntpath.dirname(_validate_abs_win(src_dsn, "src_dsn").replace("/", "\\")),
        original_lcks_before=orig_lcks,
    )


def check_lck_delta(
    adapter: Any,
    original_dir: str,
    lcks_before: tuple[str, ...],
    *,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Verify no new ``.lck`` lock files appeared in the original design directory."""
    clean_dir = _validate_abs_win(original_dir, "original_dir")
    cmd = (
        "$ErrorActionPreference='Stop'; "
        f"$d={_ps_quote(clean_dir)}; "
        "$lcks = @(Get-ChildItem -LiteralPath $d -Filter '*.lck' -File -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name | Sort-Object); "
        "@{ok=$true;lcks=$lcks} | ConvertTo-Json -Compress"
    )
    rid = str(uuid.uuid4())
    resp = call_with_rate_limit_backoff(
        lambda: adapter.shell_execute(
            cmd,
            shell="powershell",
            task_timeout_seconds=int(timeout_seconds),
            async_mode=False,
            request_id=rid,
        )
    )
    data = _extract_shell_json(resp, "check_lck_delta")
    after = tuple(str(x) for x in (data.get("lcks") or ()))
    new_lcks = sorted(set(after) - set(lcks_before))
    return {
        "ok": len(new_lcks) == 0,
        "original_dir": clean_dir,
        "before": list(lcks_before),
        "after": list(after),
        "new_lcks": new_lcks,
    }


def render_inspect_design_script(
    template_text: str,
    *,
    dsn_path: str,
    dst_json: str,
    staging_root: str,
    mode: str = "recon",
    filter_schematic: str = "",
    filter_page: str = "",
    use_active: bool = False,
) -> str:
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in VALID_MODES:
        raise ValueError(f"Unsupported inspect mode: {mode!r} (expected one of {sorted(VALID_MODES)})")
    clean_root = validate_ascii_staging_root(staging_root)
    clean_dst = _validate_abs_win(dst_json, "dst_json", suffix=".json")
    clean_dsn = ""
    if dsn_path:
        clean_dsn = _validate_abs_win(dsn_path, "dsn_path", suffix=".dsn")
        if not is_win_path_under_root(clean_dsn, clean_root):
            raise ValueError(
                f"dsn_path {clean_dsn!r} is outside staging_root {clean_root!r}"
            )
    elif not use_active:
        raise ValueError("dsn_path is required when use_active=False")

    replacements = {
        "@DSN@": tcl_quote(_tcl_fwd(clean_dsn)),
        "@DST@": tcl_quote(_tcl_fwd(clean_dst)),
        "@STAGING_ROOT@": tcl_quote(_tcl_fwd(clean_root)),
        "@MODE@": tcl_quote(clean_mode),
        "@FILTER_SCHEMATIC@": tcl_quote(str(filter_schematic or "")),
        "@FILTER_PAGE@": tcl_quote(str(filter_page or "")),
        "@USE_ACTIVE@": "1" if use_active else "0",
    }
    script = template_text
    for marker, val in replacements.items():
        if marker not in script:
            raise CaptureDboInspectError(f"inspect_design Tcl template missing marker: {marker}")
        script = script.replace(marker, val)
    for marker in replacements:
        if marker in script:
            raise CaptureDboInspectError(f"Unresolved marker in inspect_design Tcl script: {marker}")
    return script


def parse_inspect_design_result(stdout: str, *, request_id: str) -> CaptureDboInspectResult:
    lines = [line.strip() for line in str(stdout or "").splitlines() if line.strip()]
    if not lines or lines[0] != DBO_INSPECT_MAGIC:
        raise CaptureDboInspectError(f"Dbo inspect output missing magic header {DBO_INSPECT_MAGIC}")
    b64_value: Optional[str] = None
    for line in lines[1:]:
        if line.startswith("PAYLOAD_B64="):
            b64_value = line[len("PAYLOAD_B64=") :].strip()
            break
    if not b64_value:
        raise CaptureDboInspectError("Dbo inspect output missing PAYLOAD_B64 field")
    try:
        payload = json.loads(base64.b64decode(b64_value.encode("ascii"), validate=True).decode("utf-8"))
    except Exception as exc:
        raise CaptureDboInspectError(f"Invalid base64/JSON in Dbo inspect result: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CaptureDboInspectError("Dbo inspect payload must be a JSON object")
    return CaptureDboInspectResult(
        request_id=request_id,
        schema_version=int(payload.get("schema_version") or 0),
        ok=bool(payload.get("ok")),
        mode=str(payload.get("mode") or ""),
        dst=str(payload.get("dst") or ""),
        dst_size=int(payload.get("dst_size") or 0),
        staging_assert_ok=bool(payload.get("staging_assert_ok")),
        is_modified_before=int(payload.get("is_modified_before", -1)),
        is_modified_after=int(payload.get("is_modified_after", -1)),
        error=str(payload.get("error") or ""),
        page_count=int(payload.get("page_count") or 0),
        part_count=int(payload.get("part_count") or 0),
        pin_count=int(payload.get("pin_count") or 0),
        wire_count=int(payload.get("wire_count") or 0),
        orjson_available=bool(payload.get("orjson_available")),
        is_hierarchical=bool(payload.get("is_hierarchical")),
        hidden_power_pin_count=int(payload.get("hidden_power_pin_count") or 0),
        off_grid_10_part_count=int(payload.get("off_grid_10_part_count") or 0),
    )


def render_export_package_script(
    template_text: str,
    *,
    dsn_path: str,
    package_name: str,
    dst_olb: str,
    staging_root: str,
    overwrite: bool = False,
) -> str:
    clean_root = validate_ascii_staging_root(staging_root)
    clean_dsn = _validate_abs_win(dsn_path, "dsn_path", suffix=".dsn")
    clean_olb = _validate_abs_win(dst_olb, "dst_olb", suffix=".olb")
    clean_pkg = str(package_name or "").strip()
    if not clean_pkg:
        raise ValueError("package_name must be non-empty")
    if not is_win_path_under_root(clean_dsn, clean_root):
        raise ValueError(f"dsn_path {clean_dsn!r} is outside staging_root {clean_root!r}")
    if not is_win_path_under_root(clean_olb, clean_root):
        raise ValueError(f"dst_olb {clean_olb!r} is outside staging_root {clean_root!r}")
    replacements = {
        "@DSN@": tcl_quote(_tcl_fwd(clean_dsn)),
        "@PACKAGE_NAME@": tcl_quote(clean_pkg),
        "@DST_OLB@": tcl_quote(_tcl_fwd(clean_olb)),
        "@STAGING_ROOT@": tcl_quote(_tcl_fwd(clean_root)),
        "@OVERWRITE@": "1" if overwrite else "0",
    }
    script = template_text
    for marker, val in replacements.items():
        if marker not in script:
            raise CaptureDboInspectError(f"export_package Tcl template missing marker: {marker}")
        script = script.replace(marker, val)
    for marker in replacements:
        if marker in script:
            raise CaptureDboInspectError(f"Unresolved marker in export_package Tcl script: {marker}")
    return script


def parse_export_package_result(stdout: str, *, request_id: str) -> CaptureExportPackageResult:
    lines = [line.strip() for line in str(stdout or "").splitlines() if line.strip()]
    if not lines or lines[0] != EXPORT_PKG_MAGIC:
        raise CaptureDboInspectError(f"Export package output missing magic header {EXPORT_PKG_MAGIC}")
    b64_value: Optional[str] = None
    for line in lines[1:]:
        if line.startswith("PAYLOAD_B64="):
            b64_value = line[len("PAYLOAD_B64=") :].strip()
            break
    if not b64_value:
        raise CaptureDboInspectError("Export package output missing PAYLOAD_B64 field")
    payload = json.loads(base64.b64decode(b64_value.encode("ascii"), validate=True).decode("utf-8"))
    if not isinstance(payload, Mapping):
        raise CaptureDboInspectError("Export package payload must be a JSON object")
    return CaptureExportPackageResult(
        request_id=request_id,
        ok=bool(payload.get("ok")),
        package=str(payload.get("package") or ""),
        dst_olb=str(payload.get("dst_olb") or ""),
        dst_size=int(payload.get("dst_size") or 0),
        staging_assert_ok=bool(payload.get("staging_assert_ok")),
        is_modified_before=int(payload.get("is_modified_before", -1)),
        is_modified_after=int(payload.get("is_modified_after", -1)),
        error=str(payload.get("error") or ""),
    )


class CaptureDboInspectCoordinator:
    """Runs authorized pure-Dbo read-only inspection (Schema v2) inside Capture."""

    def __init__(
        self,
        queue: CaptureTclQueue,
        session: CaptureSession,
        *,
        template_path: Path = DEFAULT_DBO_INSPECT_TEMPLATE_PATH,
    ):
        self.queue = queue
        self.session = session
        self.template_path = Path(template_path)

    def inspect_dsn(
        self,
        *,
        dsn_path: str,
        dst_json: str,
        staging_root: str,
        mode: str = "recon",
        filter_schematic: str = "",
        filter_page: str = "",
        use_active: bool = False,
        user_authorized: bool = False,
        timeout_seconds: float = 300.0,
    ) -> CaptureDboInspectResult:
        if user_authorized is not True:
            raise CaptureAuthorizationError(
                "Pure-Dbo design inspection requires explicit user authorization"
            )
        if self.session.manifest.state != SessionState.READY.value:
            raise CaptureStateTransitionError(
                f"Capture session must be READY before Dbo inspect (current={self.session.manifest.state})"
            )
        tpl = self.template_path.read_text(encoding="utf-8")
        script = render_inspect_design_script(
            tpl,
            dsn_path=dsn_path,
            dst_json=dst_json,
            staging_root=staging_root,
            mode=mode,
            filter_schematic=filter_schematic,
            filter_page=filter_page,
            use_active=use_active,
        )
        try:
            res = self.queue.execute(script, user_authorized=True, timeout_seconds=float(timeout_seconds))
        except CaptureTclOutcomeUnknown as exc:
            raise CaptureDboInspectOutcomeUnknown(
                f"Pure-Dbo inspect outcome unknown for request {exc.request_id}; do not resubmit.",
                exc.request_id,
            ) from exc
        if not res.success:
            raise CaptureDboInspectError(
                f"Pure-Dbo inspect Tcl failed (request_id={res.request_id}): {res.error_info or res.value}"
            )
        parsed = parse_inspect_design_result(res.value, request_id=res.request_id)
        if not parsed.ok or not parsed.staging_assert_ok:
            raise CaptureDboInspectError(
                f"Pure-Dbo inspect failed (staging_assert_ok={parsed.staging_assert_ok}, error={parsed.error})"
            )
        return parsed

    def export_package(
        self,
        *,
        dsn_path: str,
        package_name: str,
        dst_olb: str,
        staging_root: str,
        overwrite: bool = False,
        user_authorized: bool = False,
        timeout_seconds: float = 120.0,
        export_template_path: Path = DEFAULT_EXPORT_PKG_TEMPLATE_PATH,
    ) -> CaptureExportPackageResult:
        """Export one cached ``<Package>`` directly to ``.olb`` via official Dbo API."""
        if user_authorized is not True:
            raise CaptureAuthorizationError(
                "Pure-Dbo package export requires explicit user authorization"
            )
        if self.session.manifest.state != SessionState.READY.value:
            raise CaptureStateTransitionError(
                f"Capture session must be READY before package export (current={self.session.manifest.state})"
            )
        tpl = Path(export_template_path).read_text(encoding="utf-8")
        script = render_export_package_script(
            tpl,
            dsn_path=dsn_path,
            package_name=package_name,
            dst_olb=dst_olb,
            staging_root=staging_root,
            overwrite=overwrite,
        )
        try:
            res = self.queue.execute(script, user_authorized=True, timeout_seconds=float(timeout_seconds))
        except CaptureTclOutcomeUnknown as exc:
            raise CaptureDboInspectOutcomeUnknown(
                f"Package export outcome unknown for request {exc.request_id}; do not resubmit.",
                exc.request_id,
            ) from exc
        if not res.success:
            raise CaptureDboInspectError(
                f"Package export Tcl failed (request_id={res.request_id}): {res.error_info or res.value}"
            )
        parsed = parse_export_package_result(res.value, request_id=res.request_id)
        if not parsed.ok or not parsed.staging_assert_ok:
            raise CaptureDboInspectError(
                f"Package export failed (staging_assert_ok={parsed.staging_assert_ok}, error={parsed.error})"
            )
        return parsed
