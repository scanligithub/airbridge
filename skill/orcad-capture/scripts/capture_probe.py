# -*- coding: utf-8 -*-
"""Phase 0 OrCAD Capture schematic-design capability probe.

Runs inside an already-READY Capture Session through ``CaptureTclQueue``
(ADR-006 / ADR-013 / ADR-014).  Never modifies the active OPJ/DSN; in ``full``
mode, ``XMATIC_*`` round-trip outputs are written strictly under ``out_dir``.
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Optional

from capture_pdf_export import tcl_quote
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclQueue
from capture_session import (
    CaptureAuthorizationError,
    CaptureSession,
    CaptureStateTransitionError,
    SessionState,
)


PROBE_MAGIC = "AB_CAPTURE_PROBE_V1"
DEFAULT_PROBE_TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "probe" / "design_capabilities_probe.tcl"
)
VALID_MODES = frozenset({"readonly", "full"})


class CaptureProbeError(RuntimeError):
    """Raised when the Phase 0 capability probe fails or returns invalid data."""


class CaptureProbeOutcomeUnknown(CaptureProbeError):
    """Raised when the probe Tcl request outcome is indeterminate; never resubmit."""

    def __init__(self, message: str, request_id: str):
        self.request_id = request_id
        super().__init__(message)


@dataclass(frozen=True)
class CaptureProbeReport:
    request_id: str
    mode: str
    tcl_pid: int
    tcl_version: str
    registered_commands: dict[str, int]
    resources: dict[str, Any]
    dbo: dict[str, Any]
    xmatic: Optional[dict[str, Any]]
    errors: tuple[str, ...]
    raw_payload: dict[str, Any]

    def summary(self) -> dict[str, Any]:
        cmds = self.registered_commands
        xmatic_ok = None
        if isinstance(self.xmatic, Mapping):
            xmatic_ok = {
                "dsn2xml_ok": bool(
                    self.xmatic.get("dsn2xml_attempted")
                    and self.xmatic.get("dsn2xml_rc") == 0
                    and int(self.xmatic.get("dsn2xml_size") or 0) > 0
                ),
                "xml2dsn_ok": bool(
                    self.xmatic.get("xml2dsn_attempted")
                    and self.xmatic.get("xml2dsn_rc") == 0
                    and int(self.xmatic.get("xml2dsn_size") or 0) > 0
                ),
                "dsn2xml_size": int(self.xmatic.get("dsn2xml_size") or 0),
                "xml2dsn_size": int(self.xmatic.get("xml2dsn_size") or 0),
                "olb2xml_size": int(self.xmatic.get("olb2xml_size") or 0),
            }
        return {
            "mode": self.mode,
            "tcl_pid": self.tcl_pid,
            "tcl_version": self.tcl_version,
            "registered_count": sum(1 for v in cmds.values() if v),
            "total_checked_commands": len(cmds),
            "missing_commands": sorted(k for k, v in cmds.items() if not v),
            "dsn_xsd_exists": bool(self.resources.get("dsn_xsd_exists")),
            "olb_xsd_exists": bool(self.resources.get("olb_xsd_exists")),
            "cap_drc_exists": bool(self.resources.get("cap_drc_exists")),
            "active_design_name": self.dbo.get("active_design_name", ""),
            "schematic_count": int(self.dbo.get("schematic_count") or 0),
            "page_count": int(self.dbo.get("page_count") or 0),
            "flat_net_count": int(self.dbo.get("flat_net_count") or 0),
            "xmatic": xmatic_ok,
            "errors": list(self.errors),
        }


def _tcl_forward_path(path: str) -> str:
    return str(path).replace("\\", "/")


def validate_probe_inputs(
    mode: str,
    out_dir: Optional[str],
    olb_path: Optional[str],
) -> tuple[str, str, str]:
    clean_mode = str(mode or "").strip().lower()
    if clean_mode not in VALID_MODES:
        raise ValueError("mode must be 'readonly' or 'full'")

    clean_out_dir = str(out_dir or "").strip()
    if clean_mode == "full":
        if not clean_out_dir:
            raise ValueError("out_dir is required when mode='full'")
        if any(ch in clean_out_dir for ch in ("\r", "\n", "\x00")):
            raise ValueError("out_dir must not contain control characters")
        if not PureWindowsPath(clean_out_dir).is_absolute():
            raise ValueError("out_dir must be an absolute Host-B Windows path")
    elif clean_out_dir:
        if any(ch in clean_out_dir for ch in ("\r", "\n", "\x00")):
            raise ValueError("out_dir must not contain control characters")
        if not PureWindowsPath(clean_out_dir).is_absolute():
            raise ValueError("out_dir must be an absolute Host-B Windows path")

    clean_olb = str(olb_path or "").strip()
    if clean_olb:
        if any(ch in clean_olb for ch in ("\r", "\n", "\x00")):
            raise ValueError("olb_path must not contain control characters")
        if (
            not PureWindowsPath(clean_olb).is_absolute()
            or PureWindowsPath(clean_olb).suffix.lower() != ".olb"
        ):
            raise ValueError("olb_path must be an absolute Host-B .olb path")

    return clean_mode, clean_out_dir, clean_olb


def render_probe_script(
    template_text: str,
    *,
    mode: str,
    out_dir: Optional[str] = None,
    olb_path: Optional[str] = None,
) -> str:
    clean_mode, clean_out_dir, clean_olb = validate_probe_inputs(mode, out_dir, olb_path)
    for marker in ("@MODE@", "@OUT_DIR@", "@OLB_PATH@"):
        if marker not in template_text:
            raise CaptureProbeError(f"Probe Tcl template is missing marker: {marker}")
    script = (
        template_text.replace("@MODE@", tcl_quote(clean_mode))
        .replace("@OUT_DIR@", tcl_quote(_tcl_forward_path(clean_out_dir) if clean_out_dir else ""))
        .replace("@OLB_PATH@", tcl_quote(_tcl_forward_path(clean_olb) if clean_olb else ""))
    )
    for marker in ("@MODE@", "@OUT_DIR@", "@OLB_PATH@"):
        if marker in script:
            raise CaptureProbeError(f"Unresolved marker remained in probe script: {marker}")
    return script


def parse_probe_report(stdout: str, *, request_id: str) -> CaptureProbeReport:
    lines = [line.strip() for line in str(stdout or "").splitlines() if line.strip()]
    if not lines or lines[0] != PROBE_MAGIC:
        raise CaptureProbeError(f"Probe output missing magic header {PROBE_MAGIC}")
    b64_value: Optional[str] = None
    for line in lines[1:]:
        if line.startswith("PAYLOAD_B64="):
            b64_value = line[len("PAYLOAD_B64=") :].strip()
            break
    if not b64_value:
        raise CaptureProbeError("Probe output missing PAYLOAD_B64 field")
    try:
        raw_bytes = base64.b64decode(b64_value.encode("ascii"), validate=True)
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise CaptureProbeError(f"Probe output contains invalid base64/JSON payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise CaptureProbeError("Probe payload must be a JSON object")

    raw_cmds = payload.get("registered_commands")
    if not isinstance(raw_cmds, dict):
        raise CaptureProbeError("Probe payload missing registered_commands dict")
    raw_resources = payload.get("resources")
    raw_dbo = payload.get("dbo")
    if not isinstance(raw_resources, dict) or not isinstance(raw_dbo, dict):
        raise CaptureProbeError("Probe payload missing resources/dbo objects")
    raw_xmatic = payload.get("xmatic")
    if raw_xmatic is not None and not isinstance(raw_xmatic, dict):
        raise CaptureProbeError("Probe payload xmatic must be dict or null")
    raw_errors = payload.get("errors")
    errors = tuple(str(x) for x in raw_errors) if isinstance(raw_errors, list) else ()

    return CaptureProbeReport(
        request_id=request_id,
        mode=str(payload.get("mode") or ""),
        tcl_pid=int(payload.get("tcl_pid") or 0),
        tcl_version=str(payload.get("tcl_version") or ""),
        registered_commands={str(k): int(v) for k, v in raw_cmds.items()},
        resources=raw_resources,
        dbo=raw_dbo,
        xmatic=raw_xmatic,
        errors=errors,
        raw_payload=payload,
    )


class CaptureCapabilityProber:
    """Runs the Phase 0 probe inside an authorized READY Capture Session."""

    def __init__(
        self,
        queue: CaptureTclQueue,
        session: CaptureSession,
        *,
        template_path: Path = DEFAULT_PROBE_TEMPLATE_PATH,
    ):
        self.queue = queue
        self.session = session
        self.template_path = Path(template_path)

    def run(
        self,
        *,
        mode: str = "readonly",
        out_dir: Optional[str] = None,
        olb_path: Optional[str] = None,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureProbeReport:
        if user_authorized is not True:
            raise CaptureAuthorizationError(
                "Capture capability probe requires explicit user authorization"
            )
        if self.session.manifest.state != SessionState.READY.value:
            raise CaptureStateTransitionError(
                f"Capture session must be READY before probing (current={self.session.manifest.state})"
            )
        template_text = self.template_path.read_text(encoding="utf-8")
        script = render_probe_script(
            template_text,
            mode=mode,
            out_dir=out_dir,
            olb_path=olb_path,
        )
        try:
            result = self.queue.execute(
                script,
                user_authorized=True,
                timeout_seconds=float(timeout_seconds),
            )
        except CaptureTclOutcomeUnknown as exc:
            raise CaptureProbeOutcomeUnknown(
                f"Probe outcome is indeterminate for request {exc.request_id}; do not resubmit.",
                exc.request_id,
            ) from exc

        if not result.success:
            raise CaptureProbeError(
                f"Probe Tcl failed (request_id={result.request_id}): {result.error_info or result.value}"
            )
        return parse_probe_report(result.value, request_id=result.request_id)
