# -*- coding: utf-8 -*-
"""Zero-touch XMATIC XML & Dbo read-back coordinator for OrCAD Capture 17.2.

Wraps the verified ``XMATIC_DSN2XML``, ``XMATIC_XML2DSN``, ``XMATIC_OLB2XML``
and ``DboPageNetsIter`` read-back operations through ``CaptureTclQueue``
(ADR-006 / ADR-013 / ADR-014).  Never modifies original designs unless an
explicit overwrite mode is requested.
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


XML_MAGIC = "AB_CAPTURE_XML_V1"
DEFAULT_XMATIC_TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "xml" / "xmatic_ops.tcl"
)
VALID_ACTIONS = frozenset({"dsn2xml", "xml2dsn", "olb2xml", "xml2olb", "inspect_dsn"})


class CaptureXmlError(RuntimeError):
    """Raised when an XMATIC XML or Dbo inspection operation fails."""


class CaptureXmlOutcomeUnknown(CaptureXmlError):
    """Raised when the remote Tcl outcome is indeterminate; never resubmit."""

    def __init__(self, message: str, request_id: str):
        self.request_id = request_id
        super().__init__(message)


@dataclass(frozen=True)
class CaptureXmlResult:
    request_id: str
    action: str
    ok: bool
    state_ok: bool
    state_code: int
    state_msg: str
    dst: str
    dst_size: int
    error: str
    log_tail: str
    extra: Optional[dict[str, Any]] = None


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


def render_xmatic_script(
    template_text: str,
    *,
    action: str,
    src: str,
    dst: str,
    xsd: str = "",
    log: str = "",
    tcl_out: str = "",
    overwrite_mode: int = 0,
    preserve_dbid: int = 0,
) -> str:
    clean_action = str(action or "").strip().lower()
    if clean_action not in VALID_ACTIONS:
        raise ValueError(f"Unsupported action: {action!r}")

    src_suffix = {
        "dsn2xml": ".dsn",
        "xml2dsn": ".xml",
        "olb2xml": ".olb",
        "xml2olb": ".xml",
        "inspect_dsn": ".dsn",
    }[clean_action]
    dst_suffix = {
        "dsn2xml": ".xml",
        "xml2dsn": ".dsn",
        "olb2xml": ".xml",
        "xml2olb": ".olb",
        "inspect_dsn": ".json",
    }[clean_action]
    clean_src = _validate_abs_win(src, "src", suffix=src_suffix)
    clean_dst = _validate_abs_win(dst, "dst", suffix=dst_suffix)
    clean_xsd = _validate_abs_win(xsd, "xsd", suffix=".xsd") if str(xsd or "").strip() else ""
    clean_log = _validate_abs_win(log, "log") if str(log or "").strip() else ""
    clean_tcl_out = _validate_abs_win(tcl_out, "tcl_out") if str(tcl_out or "").strip() else ""

    if int(overwrite_mode) not in (0, 1):
        raise ValueError("overwrite_mode must be 0 or 1")
    if int(preserve_dbid) not in (0, 1):
        raise ValueError("preserve_dbid must be 0 or 1")

    replacements = {
        "@ACTION@": tcl_quote(clean_action),
        "@SRC@": tcl_quote(_tcl_fwd(clean_src)),
        "@DST@": tcl_quote(_tcl_fwd(clean_dst)),
        "@XSD@": tcl_quote(_tcl_fwd(clean_xsd)),
        "@LOG@": tcl_quote(_tcl_fwd(clean_log)),
        "@TCL_OUT@": tcl_quote(_tcl_fwd(clean_tcl_out)),
        "@OVERWRITE_MODE@": str(int(overwrite_mode)),
        "@PRESERVE_DBID@": str(int(preserve_dbid)),
    }
    script = template_text
    for marker, val in replacements.items():
        if marker not in script:
            raise CaptureXmlError(f"XMATIC Tcl template missing marker: {marker}")
        script = script.replace(marker, val)
    for marker in replacements:
        if marker in script:
            raise CaptureXmlError(f"Unresolved marker in XMATIC Tcl script: {marker}")
    return script


def parse_xmatic_result(stdout: str, *, request_id: str) -> CaptureXmlResult:
    lines = [line.strip() for line in str(stdout or "").splitlines() if line.strip()]
    if not lines or lines[0] != XML_MAGIC:
        raise CaptureXmlError(f"XMATIC output missing magic header {XML_MAGIC}")
    b64_value: Optional[str] = None
    for line in lines[1:]:
        if line.startswith("PAYLOAD_B64="):
            b64_value = line[len("PAYLOAD_B64=") :].strip()
            break
    if not b64_value:
        raise CaptureXmlError("XMATIC output missing PAYLOAD_B64 field")
    try:
        payload = json.loads(base64.b64decode(b64_value.encode("ascii"), validate=True).decode("utf-8"))
    except Exception as exc:
        raise CaptureXmlError(f"Invalid base64/JSON in XMATIC result: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CaptureXmlError("XMATIC payload must be a JSON object")
    extra = payload.get("extra")
    return CaptureXmlResult(
        request_id=request_id,
        action=str(payload.get("action") or ""),
        ok=bool(payload.get("ok")),
        state_ok=bool(payload.get("state_ok")),
        state_code=int(payload.get("state_code") or 0),
        state_msg=str(payload.get("state_msg") or ""),
        dst=str(payload.get("dst") or ""),
        dst_size=int(payload.get("dst_size") or 0),
        error=str(payload.get("error") or ""),
        log_tail=str(payload.get("log_tail") or ""),
        extra=dict(extra) if isinstance(extra, Mapping) else None,
    )


class CaptureXmlCoordinator:
    """Runs authorized XMATIC XML conversion and Dbo read-back operations."""

    def __init__(
        self,
        queue: CaptureTclQueue,
        session: CaptureSession,
        *,
        template_path: Path = DEFAULT_XMATIC_TEMPLATE_PATH,
    ):
        self.queue = queue
        self.session = session
        self.template_path = Path(template_path)

    def _exec(
        self,
        *,
        action: str,
        src: str,
        dst: str,
        xsd: str = "",
        log: str = "",
        tcl_out: str = "",
        overwrite_mode: int = 0,
        preserve_dbid: int = 0,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureXmlResult:
        if user_authorized is not True:
            raise CaptureAuthorizationError(
                f"Capture XML operation '{action}' requires explicit user authorization"
            )
        if self.session.manifest.state != SessionState.READY.value:
            raise CaptureStateTransitionError(
                f"Capture session must be READY before '{action}' (current={self.session.manifest.state})"
            )
        tpl = self.template_path.read_text(encoding="utf-8")
        script = render_xmatic_script(
            tpl,
            action=action,
            src=src,
            dst=dst,
            xsd=xsd,
            log=log,
            tcl_out=tcl_out,
            overwrite_mode=overwrite_mode,
            preserve_dbid=preserve_dbid,
        )
        try:
            res = self.queue.execute(script, user_authorized=True, timeout_seconds=float(timeout_seconds))
        except CaptureTclOutcomeUnknown as exc:
            raise CaptureXmlOutcomeUnknown(
                f"XMATIC '{action}' outcome unknown for request {exc.request_id}; do not resubmit.",
                exc.request_id,
            ) from exc
        if not res.success:
            raise CaptureXmlError(
                f"XMATIC '{action}' Tcl failed (request_id={res.request_id}): {res.error_info or res.value}"
            )
        parsed = parse_xmatic_result(res.value, request_id=res.request_id)
        if not parsed.ok:
            raise CaptureXmlError(
                f"XMATIC '{action}' reported failure (code={parsed.state_code}, "
                f"error={parsed.error or parsed.state_msg}, log_tail={parsed.log_tail[-300:]!r})"
            )
        return parsed

    def dsn_to_xml(
        self,
        src_dsn: str,
        dst_xml: str,
        *,
        xsd_path: str = "",
        log_path: str = "",
        overwrite_lib_path: bool = False,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureXmlResult:
        return self._exec(
            action="dsn2xml",
            src=src_dsn,
            dst=dst_xml,
            xsd=xsd_path,
            log=log_path,
            overwrite_mode=1 if overwrite_lib_path else 0,
            user_authorized=user_authorized,
            timeout_seconds=timeout_seconds,
        )

    def xml_to_dsn(
        self,
        src_xml: str,
        dst_dsn: str,
        *,
        log_path: str = "",
        tcl_out_path: str = "",
        overwrite_existing: bool = False,
        preserve_dbid: bool = False,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureXmlResult:
        return self._exec(
            action="xml2dsn",
            src=src_xml,
            dst=dst_dsn,
            log=log_path,
            tcl_out=tcl_out_path,
            overwrite_mode=1 if overwrite_existing else 0,
            preserve_dbid=1 if preserve_dbid else 0,
            user_authorized=user_authorized,
            timeout_seconds=timeout_seconds,
        )

    def olb_to_xml(
        self,
        src_olb: str,
        dst_xml: str,
        *,
        xsd_path: str = "",
        log_path: str = "",
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureXmlResult:
        return self._exec(
            action="olb2xml",
            src=src_olb,
            dst=dst_xml,
            xsd=xsd_path,
            log=log_path,
            user_authorized=user_authorized,
            timeout_seconds=timeout_seconds,
        )

    def xml_to_olb(
        self,
        src_xml: str,
        dst_olb: str,
        *,
        log_path: str = "",
        tcl_out_path: str = "",
        overwrite_existing: bool = False,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureXmlResult:
        return self._exec(
            action="xml2olb",
            src=src_xml,
            dst=dst_olb,
            log=log_path,
            tcl_out=tcl_out_path,
            overwrite_mode=1 if overwrite_existing else 0,
            user_authorized=user_authorized,
            timeout_seconds=timeout_seconds,
        )

    def inspect_dsn(
        self,
        src_dsn: str,
        dst_json: str,
        *,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureXmlResult:
        return self._exec(
            action="inspect_dsn",
            src=src_dsn,
            dst=dst_json,
            user_authorized=user_authorized,
            timeout_seconds=timeout_seconds,
        )
