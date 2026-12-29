# -*- coding: utf-8 -*-
"""Controlled native Dbo in-place property editor for staged OrCAD Capture DSN copies.

Decoupled from ``xmatic_ops.tcl``. Preserves ``DbId`` across edits (so paired
Allegro ``.brd`` back-annotation remains intact), strictly enforces ASCII
staging-root containment on both Host A and inside Capture Tcl, verifies
persistence by removing and reopening the staged ``.dsn``, and checks that
sampled/edited ``DbId``s remain unchanged.
"""
from __future__ import annotations

import base64
import json
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from capture_dbo_inspect import is_win_path_under_root, validate_ascii_staging_root
from capture_pdf_export import push_remote_file, tcl_quote
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclQueue
from capture_session import (
    CaptureAuthorizationError,
    CaptureSession,
    CaptureStateTransitionError,
    SessionState,
)


DBO_EDIT_MAGIC = "AB_CAPTURE_DBO_EDIT_V1"
MAX_PATCH_COUNT = 200
DEFAULT_DBO_EDIT_TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "assets" / "dbo" / "edit_design.tcl"
)


class CaptureDboEditError(RuntimeError):
    """Raised when a native Dbo in-place edit fails validation or execution."""


class CaptureDboEditOutcomeUnknown(CaptureDboEditError):
    """Raised when the remote Tcl edit outcome is indeterminate; never resubmit."""

    def __init__(self, message: str, request_id: str):
        self.request_id = request_id
        super().__init__(message)


@dataclass(frozen=True)
class PropertyPatch:
    ref: str
    prop_name: str
    prop_value: str
    schematic: str = ""
    page: str = ""


@dataclass(frozen=True)
class CaptureDboEditResult:
    request_id: str
    ok: bool
    staging_assert_ok: bool
    dry_run: bool
    applied_count: int
    verified_count: int
    dbid_checked_count: int
    dbid_preserved: bool
    is_modified_before: int
    is_modified_after_edit: int
    is_modified_after_save: int
    error: str
    changes: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "ok": self.ok,
            "staging_assert_ok": self.staging_assert_ok,
            "dry_run": self.dry_run,
            "applied_count": self.applied_count,
            "verified_count": self.verified_count,
            "dbid_checked_count": self.dbid_checked_count,
            "dbid_preserved": self.dbid_preserved,
            "is_modified_before": self.is_modified_before,
            "is_modified_after_edit": self.is_modified_after_edit,
            "is_modified_after_save": self.is_modified_after_save,
            "error": self.error,
            "changes": list(self.changes),
        }


def _check_text(label: str, value: str, *, allow_empty: bool = False) -> str:
    text = str(value if value is not None else "")
    if "\x00" in text or "\r" in text or "\n" in text:
        raise ValueError(f"{label} must not contain NUL or newline characters")
    if not allow_empty and not text.strip():
        raise ValueError(f"{label} must be non-empty")
    return text


def validate_patches(patches: Sequence[PropertyPatch]) -> list[PropertyPatch]:
    items = list(patches or ())
    if not items:
        raise ValueError("at least one PropertyPatch is required")
    if len(items) > MAX_PATCH_COUNT:
        raise ValueError(f"too many patches ({len(items)} > {MAX_PATCH_COUNT})")
    clean: list[PropertyPatch] = []
    for i, patch in enumerate(items):
        clean.append(
            PropertyPatch(
                schematic=_check_text(f"patches[{i}].schematic", patch.schematic, allow_empty=True),
                page=_check_text(f"patches[{i}].page", patch.page, allow_empty=True),
                ref=_check_text(f"patches[{i}].ref", patch.ref),
                prop_name=_check_text(f"patches[{i}].prop_name", patch.prop_name),
                prop_value=_check_text(f"patches[{i}].prop_value", patch.prop_value, allow_empty=True),
            )
        )
    return clean


def patches_from_json(raw: Sequence[Mapping[str, Any]]) -> list[PropertyPatch]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("patches JSON must be a list of objects")
    out: list[PropertyPatch] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise ValueError(f"patches[{i}] must be a JSON object")
        out.append(
            PropertyPatch(
                schematic=str(item.get("schematic") or ""),
                page=str(item.get("page") or ""),
                ref=str(item.get("ref") or ""),
                prop_name=str(item.get("prop_name") or item.get("property") or ""),
                prop_value=str(item.get("prop_value") if "prop_value" in item else item.get("value", "")),
            )
        )
    return validate_patches(out)


def encode_patch_sidecar(patches: Sequence[PropertyPatch]) -> bytes:
    """Encode patches as UTF-8 lines of 5 tab-separated Base64 fields."""
    validated = validate_patches(patches)
    lines: list[str] = []
    for p in validated:
        fields = [
            base64.b64encode(val.encode("utf-8")).decode("ascii")
            for val in (p.schematic, p.page, p.ref, p.prop_name, p.prop_value)
        ]
        lines.append("\t".join(fields))
    return ("\n".join(lines) + "\n").encode("utf-8")


def render_edit_design_script(
    template_text: str,
    *,
    dsn_path: str,
    patch_file: str,
    staging_root: str,
    dry_run: bool = False,
    allow_multi: bool = False,
) -> str:
    clean_root = validate_ascii_staging_root(staging_root)
    clean_dsn = str(dsn_path or "").strip()
    clean_patch = str(patch_file or "").strip()
    if not is_win_path_under_root(clean_dsn, clean_root):
        raise ValueError(f"dsn_path must reside strictly under staging_root: {clean_dsn}")
    if not is_win_path_under_root(clean_patch, clean_root):
        raise ValueError(f"patch_file must reside strictly under staging_root: {clean_patch}")
    for marker in ("@DSN@", "@PATCH_FILE@", "@STAGING_ROOT@", "@DRY_RUN@", "@ALLOW_MULTI@"):
        if marker not in template_text:
            raise CaptureDboEditError(f"edit_design.tcl template is missing marker {marker}")
    return (
        template_text.replace("@DSN@", tcl_quote(clean_dsn.replace("\\", "/")))
        .replace("@PATCH_FILE@", tcl_quote(clean_patch.replace("\\", "/")))
        .replace("@STAGING_ROOT@", tcl_quote(clean_root.replace("\\", "/")))
        .replace("@DRY_RUN@", "1" if dry_run else "0")
        .replace("@ALLOW_MULTI@", "1" if allow_multi else "0")
    )


def parse_edit_design_result(text: str, *, request_id: str) -> CaptureDboEditResult:
    raw = str(text or "")
    lines = raw.splitlines()
    b64_payload = ""
    found_magic = False
    for line in lines:
        s = line.strip()
        if s == DBO_EDIT_MAGIC:
            found_magic = True
        elif found_magic and s.startswith("PAYLOAD_B64="):
            b64_payload = s.partition("=")[2].strip()
            break
    if not found_magic or not b64_payload:
        raise CaptureDboEditError(
            f"Unexpected Dbo edit response (missing {DBO_EDIT_MAGIC} / PAYLOAD_B64)"
        )
    try:
        data = json.loads(base64.b64decode(b64_payload.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise CaptureDboEditError(f"Invalid Dbo edit JSON payload: {exc}") from exc
    if not isinstance(data, dict):
        raise CaptureDboEditError("Dbo edit payload must be a JSON object")
    changes_raw = data.get("changes") or ()
    return CaptureDboEditResult(
        request_id=request_id,
        ok=bool(data.get("ok")),
        staging_assert_ok=bool(data.get("staging_assert_ok")),
        dry_run=bool(data.get("dry_run")),
        applied_count=int(data.get("applied_count") or 0),
        verified_count=int(data.get("verified_count") or 0),
        dbid_checked_count=int(data.get("dbid_checked_count") or 0),
        dbid_preserved=bool(data.get("dbid_preserved")),
        is_modified_before=int(data.get("is_modified_before", -1)),
        is_modified_after_edit=int(data.get("is_modified_after_edit", -1)),
        is_modified_after_save=int(data.get("is_modified_after_save", -1)),
        error=str(data.get("error") or ""),
        changes=tuple(dict(c) for c in changes_raw if isinstance(c, Mapping)),
    )


class CaptureDboEditCoordinator:
    """Apply controlled in-place property patches on a staged DSN copy."""

    def __init__(
        self,
        adapter: Any,
        queue: CaptureTclQueue,
        session: CaptureSession,
        *,
        template_path: Path = DEFAULT_DBO_EDIT_TEMPLATE_PATH,
    ) -> None:
        self._adapter = adapter
        self._queue = queue
        self._session = session
        self._template_path = Path(template_path)

    def apply_property_patches(
        self,
        *,
        dsn_path: str,
        staging_root: str,
        patches: Sequence[PropertyPatch],
        dry_run: bool = False,
        allow_multi: bool = False,
        user_authorized: bool = False,
        timeout_seconds: float = 180.0,
    ) -> CaptureDboEditResult:
        if user_authorized is not True:
            raise CaptureAuthorizationError(
                "Applying native Dbo edits requires explicit user authorization"
            )
        if self._session.manifest.state != SessionState.READY.value:
            raise CaptureStateTransitionError(
                f"Capture session must be READY before Dbo edit (got {self._session.manifest.state})"
            )
        clean_root = validate_ascii_staging_root(staging_root)
        if not is_win_path_under_root(dsn_path, clean_root):
            raise ValueError(f"dsn_path must reside strictly under staging_root: {dsn_path}")

        sidecar_bytes = encode_patch_sidecar(patches)
        remote_patch = rf"{clean_root}\_dbo_edit_{uuid.uuid4().hex[:8]}.tsv"
        with tempfile.TemporaryDirectory(prefix="dbo_edit_") as td:
            local_patch = Path(td) / "patches.tsv"
            local_patch.write_bytes(sidecar_bytes)
            push_remote_file(
                self._adapter,
                local_path=local_patch,
                remote_path=remote_patch,
                overwrite=True,
            )

        template_text = self._template_path.read_text(encoding="utf-8")
        script = render_edit_design_script(
            template_text,
            dsn_path=dsn_path,
            patch_file=remote_patch,
            staging_root=clean_root,
            dry_run=dry_run,
            allow_multi=allow_multi,
        )
        try:
            tcl_res = self._queue.execute(
                script,
                user_authorized=True,
                timeout_seconds=float(timeout_seconds),
            )
        except CaptureTclOutcomeUnknown as exc:
            raise CaptureDboEditOutcomeUnknown(str(exc), exc.request_id) from exc
        if not tcl_res.success:
            raise CaptureDboEditError(
                f"Dbo edit Tcl execution failed: {tcl_res.error_info or tcl_res.value}"
            )
        return parse_edit_design_result(tcl_res.value, request_id=tcl_res.request_id)
