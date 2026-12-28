# -*- coding: utf-8 -*-
"""Read-only OrCAD Capture DRC runner (official capDRC suite + Dbo audit).

Runs inside an already-READY Skill-owned Capture session via ``CaptureTclQueue``
with ``createMarkers=0`` so the active design stays clean (``IS_MODIFIED=0``).
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Optional, Sequence

from capture_pdf_export import tcl_quote
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclQueue
from capture_session import (
    CaptureAuthorizationError,
    CaptureSession,
    CaptureStateTransitionError,
    SessionState,
)


DRC_MAGIC = "AB_CAPTURE_DRC_V1"
DEFAULT_DRC_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "assets" / "drc" / "drc_runner.tcl"

DEFAULT_CAP_DRC_CHECKS: tuple[str, ...] = (
    "capHangingWires",
    "capShortedDiscretePart",
    "capOverlapWires",
    "capInvalidPinNumber",
    "capPartReferencePrefixMismatch",
    "capDevicePinMismatch",
    "capPortPinMismatch",
    "capPhysicalShortedPackShort",
)


class CaptureDrcError(RuntimeError):
    """Raised when DRC runner rendering, validation, or execution fails."""


class CaptureDrcOutcomeUnknown(CaptureDrcError):
    """Raised when a DRC Tcl request becomes indeterminate (never resubmit blindly)."""

    def __init__(self, message: str, request_id: Optional[str] = None) -> None:
        self.request_id = request_id
        super().__init__(message)


@dataclass(frozen=True)
class CaptureDrcSummary:
    request_id: str
    ok: bool
    out_json: str
    size: int
    is_modified_before: int
    is_modified_after: int
    official_error_count: int
    official_warning_count: int
    audit_error: str = ""
    error: str = ""


def _tcl_fwd(path: str) -> str:
    return str(path).replace("\\", "/")


def render_drc_script(
    template_text: str,
    *,
    out_dir: str,
    out_json: str,
    checks: Sequence[str] = DEFAULT_CAP_DRC_CHECKS,
) -> str:
    clean_dir = str(out_dir or "").strip()
    clean_json = str(out_json or "").strip()
    if not clean_dir or not PureWindowsPath(clean_dir).is_absolute():
        raise ValueError("out_dir must be an absolute Host-B Windows directory")
    if not clean_json or not PureWindowsPath(clean_json).is_absolute():
        raise ValueError("out_json must be an absolute Host-B Windows path")
    clean_checks = [str(c).strip() for c in checks if str(c).strip()]
    if not clean_checks:
        raise ValueError("checks must contain at least one capDRC package name")
    for name in clean_checks:
        if not name.replace("_", "").isalnum():
            raise ValueError(f"invalid capDRC package name: {name!r}")

    replacements = {
        "@OUT_DIR@": tcl_quote(_tcl_fwd(clean_dir)),
        "@OUT_JSON@": tcl_quote(_tcl_fwd(clean_json)),
        "@CHECKS@": " ".join(tcl_quote(c) for c in clean_checks),
    }
    script = template_text
    for marker, val in replacements.items():
        if marker not in script:
            raise CaptureDrcError(f"DRC Tcl template missing marker: {marker}")
        script = script.replace(marker, val)
    for marker in replacements:
        if marker in script:
            raise CaptureDrcError(f"Unresolved marker in DRC Tcl script: {marker}")
    return script


def parse_drc_summary(stdout: str, *, request_id: str) -> CaptureDrcSummary:
    lines = [line.strip() for line in str(stdout or "").splitlines() if line.strip()]
    if not lines or lines[0] != DRC_MAGIC:
        raise CaptureDrcError(f"DRC output missing magic header {DRC_MAGIC}")
    b64_value: Optional[str] = None
    for line in lines[1:]:
        if line.startswith("PAYLOAD_B64="):
            b64_value = line[len("PAYLOAD_B64=") :].strip()
            break
    if not b64_value:
        raise CaptureDrcError("DRC output missing PAYLOAD_B64 field")
    try:
        payload = json.loads(base64.b64decode(b64_value.encode("ascii"), validate=True).decode("utf-8"))
    except Exception as exc:
        raise CaptureDrcError(f"Invalid base64/JSON in DRC summary: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CaptureDrcError("DRC summary payload must be a JSON object")
    return CaptureDrcSummary(
        request_id=request_id,
        ok=bool(payload.get("ok")),
        out_json=str(payload.get("out_json") or ""),
        size=int(payload.get("size") or 0),
        is_modified_before=int(payload.get("is_modified_before") if payload.get("is_modified_before") is not None else -1),
        is_modified_after=int(payload.get("is_modified_after") if payload.get("is_modified_after") is not None else -1),
        official_error_count=int(payload.get("official_error_count") or 0),
        official_warning_count=int(payload.get("official_warning_count") or 0),
        audit_error=str(payload.get("audit_error") or ""),
        error=str(payload.get("error") or ""),
    )


def evaluate_drc_report(report: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate a pulled DRC JSON report into a single pass/fail decision."""
    audit = report.get("dbo_audit") if isinstance(report.get("dbo_audit"), Mapping) else {}
    dup_ref = list(audit.get("duplicate_refdes") or [])
    shorted = list(audit.get("shorted_two_pin_parts") or [])
    nc_viol = list(audit.get("nc_violations") or [])
    dup_alias = list(audit.get("duplicate_aliases") or [])
    off_err = int(report.get("official_error_count") or 0)
    off_warn = int(report.get("official_warning_count") or 0)
    stayed_clean = (
        report.get("is_modified_before") == report.get("is_modified_after")
        and report.get("is_modified_after") in (0, -1)
    )
    dbo_errors = len(dup_ref) + len(shorted) + len(nc_viol) + len(dup_alias)
    return {
        "passed": bool(report.get("ok")) and off_err == 0 and dbo_errors == 0 and "error" not in audit,
        "stayed_clean": stayed_clean,
        "official_error_count": off_err,
        "official_warning_count": off_warn,
        "dbo_error_count": dbo_errors,
        "duplicate_refdes": dup_ref,
        "shorted_two_pin_parts": shorted,
        "nc_violations": nc_viol,
        "duplicate_aliases": dup_alias,
        "page_count": int(audit.get("page_count") or 0),
        "part_count": int(audit.get("part_count") or 0),
        "wire_count": int(audit.get("wire_count") or 0),
    }


class CaptureDrcCoordinator:
    """Execute read-only Capture DRC checks and collect structured JSON results."""

    def __init__(
        self,
        queue: CaptureTclQueue,
        session: CaptureSession,
        *,
        template_path: Path = DEFAULT_DRC_TEMPLATE_PATH,
    ) -> None:
        self.queue = queue
        self.session = session
        self.template_path = Path(template_path)

    def run_drc(
        self,
        out_dir: str,
        out_json: str,
        *,
        checks: Sequence[str] = DEFAULT_CAP_DRC_CHECKS,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureDrcSummary:
        if not user_authorized:
            raise CaptureAuthorizationError("DRC execution requires explicit user authorization")
        if self.session.state != SessionState.READY:
            raise CaptureStateTransitionError(
                f"Capture session must be READY before running DRC (current: {self.session.state.value})"
            )
        template_text = self.template_path.read_text(encoding="utf-8")
        script = render_drc_script(template_text, out_dir=out_dir, out_json=out_json, checks=checks)
        try:
            res = self.queue.execute(script, user_authorized=True, timeout_seconds=float(timeout_seconds))
        except CaptureTclOutcomeUnknown as exc:
            raise CaptureDrcOutcomeUnknown(
                f"DRC outcome unknown for request {exc.request_id}; do not resubmit.",
                request_id=exc.request_id,
            ) from exc
        if not res.succeeded:
            raise CaptureDrcError(f"DRC Tcl execution failed: {res.error_info or res.value}")
        return parse_drc_summary(res.value or "", request_id=res.request_id)
