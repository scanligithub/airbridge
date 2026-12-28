# -*- coding: utf-8 -*-
"""Read-only OrCAD Capture BOM exporter & CSV grouper (Phase 4).

Enumerates placed parts across all pages of an active ``READY`` Capture session
without modifying the design, groups identical parts, and writes clean CSV BOMs.
"""
from __future__ import annotations

import base64
import csv
import json
import re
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


BOM_MAGIC = "AB_CAPTURE_BOM_V1"
DEFAULT_BOM_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "assets" / "bom" / "export_bom.tcl"


class CaptureBomError(RuntimeError):
    """Raised when BOM rendering, execution, or parsing fails."""


class CaptureBomOutcomeUnknown(CaptureBomError):
    """Raised when a BOM Tcl request outcome is indeterminate (never resubmit)."""

    def __init__(self, message: str, request_id: Optional[str] = None) -> None:
        self.request_id = request_id
        super().__init__(message)


@dataclass(frozen=True)
class CaptureBomSummary:
    request_id: str
    ok: bool
    out_json: str
    size: int
    page_count: int
    item_count: int
    is_modified_before: int
    is_modified_after: int
    error: str = ""


def _natural_ref_key(ref: str) -> tuple[str, int, str]:
    m = re.fullmatch(r"([A-Za-z_]+)(\d+)(.*)", str(ref or "").strip())
    if not m:
        return (str(ref or "").upper(), 0, "")
    return (m.group(1).upper(), int(m.group(2)), m.group(3))


def render_bom_script(template_text: str, *, out_json: str) -> str:
    clean_json = str(out_json or "").strip()
    if not clean_json or not PureWindowsPath(clean_json).is_absolute():
        raise ValueError("out_json must be an absolute Host-B Windows path")
    if "@OUT_JSON@" not in template_text:
        raise CaptureBomError("BOM Tcl template missing marker: @OUT_JSON@")
    script = template_text.replace("@OUT_JSON@", tcl_quote(clean_json.replace("\\", "/")))
    if "@OUT_JSON@" in script:
        raise CaptureBomError("Unresolved marker in BOM Tcl script: @OUT_JSON@")
    return script


def parse_bom_summary(stdout: str, *, request_id: str) -> CaptureBomSummary:
    lines = [line.strip() for line in str(stdout or "").splitlines() if line.strip()]
    if not lines or lines[0] != BOM_MAGIC:
        raise CaptureBomError(f"BOM output missing magic header {BOM_MAGIC}")
    b64_value: Optional[str] = None
    for line in lines[1:]:
        if line.startswith("PAYLOAD_B64="):
            b64_value = line[len("PAYLOAD_B64=") :].strip()
            break
    if not b64_value:
        raise CaptureBomError("BOM output missing PAYLOAD_B64 field")
    try:
        payload = json.loads(base64.b64decode(b64_value.encode("ascii"), validate=True).decode("utf-8"))
    except Exception as exc:
        raise CaptureBomError(f"Invalid base64/JSON in BOM summary: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise CaptureBomError("BOM summary payload must be a JSON object")
    return CaptureBomSummary(
        request_id=request_id,
        ok=bool(payload.get("ok")),
        out_json=str(payload.get("out_json") or ""),
        size=int(payload.get("size") or 0),
        page_count=int(payload.get("page_count") or 0),
        item_count=int(payload.get("item_count") or 0),
        is_modified_before=int(payload.get("is_modified_before") if payload.get("is_modified_before") is not None else -1),
        is_modified_after=int(payload.get("is_modified_after") if payload.get("is_modified_after") is not None else -1),
        error=str(payload.get("error") or ""),
    )


def group_bom_items(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Group BOM line items by ``(value, footprint, part_number, package)``."""
    buckets: dict[tuple[str, str, str, str], list[str]] = {}
    for item in items:
        ref = str(item.get("refdes") or "").strip()
        key = (
            str(item.get("value") or "").strip(),
            str(item.get("footprint") or "").strip(),
            str(item.get("part_number") or "").strip(),
            str(item.get("package") or "").strip(),
        )
        buckets.setdefault(key, []).append(ref)

    rows: list[dict[str, Any]] = []
    for (val, fp, pn, pkg), refs in sorted(
        buckets.items(),
        key=lambda kv: _natural_ref_key(sorted(kv[1], key=_natural_ref_key)[0]) if kv[1] else ("", 0, ""),
    ):
        sorted_refs = sorted(refs, key=_natural_ref_key)
        rows.append(
            {
                "item": len(rows) + 1,
                "quantity": len(sorted_refs),
                "reference": ",".join(sorted_refs),
                "value": val,
                "footprint": fp,
                "part_number": pn,
                "package": pkg,
            }
        )
    return rows


def write_bom_csv(grouped_rows: Sequence[Mapping[str, Any]], csv_path: Path | str) -> None:
    """Write grouped BOM rows to a UTF-8-SIG CSV (Excel-friendly)."""
    target = Path(csv_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["item", "quantity", "reference", "value", "footprint", "part_number", "package"]
    with target.open("w", encoding="utf-8-sig", newline="") as fp:
        writer = csv.DictWriter(fp, fieldnames=fieldnames)
        writer.writeheader()
        for row in grouped_rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})


class CaptureBomCoordinator:
    """Run read-only Dbo BOM extraction inside a READY Capture session."""

    def __init__(
        self,
        queue: CaptureTclQueue,
        session: CaptureSession,
        *,
        template_path: Path = DEFAULT_BOM_TEMPLATE_PATH,
    ) -> None:
        self.queue = queue
        self.session = session
        self.template_path = Path(template_path)

    def export_bom(
        self,
        out_json: str,
        *,
        user_authorized: bool = False,
        timeout_seconds: float = 120.0,
    ) -> CaptureBomSummary:
        if not user_authorized:
            raise CaptureAuthorizationError("BOM export requires explicit user authorization")
        if self.session.state != SessionState.READY:
            raise CaptureStateTransitionError(
                f"Capture session must be READY before exporting BOM (current: {self.session.state.value})"
            )
        script = render_bom_script(self.template_path.read_text(encoding="utf-8"), out_json=out_json)
        try:
            res = self.queue.execute(script, user_authorized=True, timeout_seconds=float(timeout_seconds))
        except CaptureTclOutcomeUnknown as exc:
            raise CaptureBomOutcomeUnknown(
                f"BOM export outcome unknown for request {exc.request_id}; do not resubmit.",
                request_id=exc.request_id,
            ) from exc
        if not res.success:
            raise CaptureBomError(f"BOM Tcl execution failed: {res.error_info or res.value}")
        return parse_bom_summary(res.value or "", request_id=res.request_id)
