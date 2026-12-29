#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-command schematic design CLI for OrCAD Capture 17.2.

Designed so ANY LLM (including smaller / lower-active-parameter models) can
operate the full Phase 0–4 workflow with minimal code generation:
  1. ``catalog``    — search real Design Cache symbols (exact names & pins).
  2. ``build``      — turn a declarative JSON spec into DSN/OPJ/OLB/BOM/PDF/DRC.
  3. ``build-demo`` — run the built-in 2-page LDO + Buck reference design.
  4. ``export-bom`` — read-only BOM CSV export from an existing Host-B OPJ.
  5. ``run-drc``    — official capDRC + Dbo audit from an existing Host-B OPJ.

Strictly reuses ``AirBridgeProvider`` + ``TransportClientAdapter`` (zero Bearer
tokens, no ``/api/v1/eda/*`` or legacy ``/api/v1/fs/*``), ``push_remote_file()``,
open-source ``Ghostscript PDF``, and two-phase authorized graceful Exit.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Mapping, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
_SKILLS_ROOT = _SCRIPTS_DIR.parent.parent
for _p in (str(_SKILLS_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from capture_bom import CaptureBomCoordinator, group_bom_items, write_bom_csv  # noqa: E402
from capture_dbo_edit import (  # noqa: E402
    CaptureDboEditCoordinator,
    patches_from_json,
)
from capture_dbo_inspect import (  # noqa: E402
    CaptureDboInspectCoordinator,
    check_lck_delta,
    is_win_path_under_root,
    stage_dsn_copy,
    validate_ascii_staging_root,
)
from capture_design import CaptureDesignCoordinator  # noqa: E402
from capture_dialog_probe import inspect_capture_dialogs  # noqa: E402
from capture_netlist import (  # noqa: E402
    DEFAULT_ALLEGRO_CFG,
    DEFAULT_PSTSWP_EXE,
    run_pstswp_export,
)
from design_contract import validate_interface_contract  # noqa: E402
from design_diff import (  # noqa: E402
    diff_design_reports,
    diff_netlists,
    load_allegro_netlist_dir,
    render_diff_markdown,
    summarize_netlist_log,
)
from capture_drc import CaptureDrcCoordinator, evaluate_drc_report  # noqa: E402
from capture_exit import CaptureExitCoordinator  # noqa: E402
from capture_pdf_export import (  # noqa: E402
    CapturePdfExporter,
    pull_remote_file,
    push_remote_file,
)
from capture_process import CaptureProcessInspector  # noqa: E402
from capture_requests import CaptureTclQueue  # noqa: E402
from capture_session import (  # noqa: E402
    CaptureConfig,
    CaptureSession,
    SessionManifest,
)
from capture_startup import CaptureStartupCoordinator  # noqa: E402
from capture_warm_session import (  # noqa: E402
    default_warm_manifest_path,
    inspect_warm_session_status,
    load_and_verify_warm_session,
)
from capture_xml import CaptureXmlCoordinator  # noqa: E402
from export_pdf_cli import (  # noqa: E402
    DEFAULT_AGENT_ID,
    DEFAULT_ARTIFACT_LOCAL_ROOT_ID,
    DEFAULT_ARTIFACT_UPLOAD_ROOT_ID,
    DEFAULT_CAP_AUTOLOAD,
    DEFAULT_CAPTURE_EXE,
    DEFAULT_CAPTURE_VERSION,
    DEFAULT_GS_EXE,
    DEFAULT_PS_DRIVER,
    DEFAULT_WORKSPACE_ROOT,
    FAST_TRANSFER_THRESHOLD_BYTES,
    close_workspace_with_backoff,
    default_artifact_download_dir,
    default_artifact_upload_dir,
    gracefully_close_existing_capture,
    resolve_airbridge_exe,
    try_artifact_download_pdf,
    try_artifact_upload_file,
)
from schematic_ir import (  # noqa: E402
    BoxSpec,
    BusEntrySpec,
    BusSpec,
    OffPageSpec,
    PageIR,
    SchematicIRError,
    TitleBlockSpec,
    build_ldo_minimal_power_ir,
    reconcile_ir_with_inspect_json,
    validate_page_ir,
)
from schematic_layout import layout_chip_fanout_page, layout_power_module_json  # noqa: E402
from schematic_library import (  # noqa: E402
    CacheSymbolLibrary,
    SymbolLibraryError,
    build_library_xml,
    write_library_xml,
)
from schematic_opj import write_opj_file  # noqa: E402
from schematic_xml import build_multi_page_design_xml, write_design_xml  # noqa: E402
from transport import AirBridgeProvider  # noqa: E402
from transport_client import TransportClientAdapter  # noqa: E402


class DesignCliError(RuntimeError):
    """Structured error carrying a machine-readable code and an actionable hint."""

    def __init__(self, code: str, message: str, *, hint: str = "") -> None:
        self.code = code
        self.hint = hint
        super().__init__(message)


def _default_manifest_path(prefix: str, run_id: str) -> Path:
    manifest_dir = (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
        / "AirBridgeSkills"
        / "Capture"
        / "manifests"
    )
    manifest_dir.mkdir(parents=True, exist_ok=True)
    return manifest_dir / f"capture_{prefix}_{run_id}.json"


def _validate_stem(stem: str) -> str:
    clean = str(stem or "").strip()
    if not clean or any(ch in clean for ch in ("\\", "/", '"', ":", "*", "?", "<", ">", "|", "\r", "\n")):
        raise DesignCliError(
            "INVALID_STEM",
            f"Invalid design stem: {stem!r}",
            hint="Use simple letters, digits, underscores, or hyphens (e.g. power_e2e).",
        )
    return clean


def _emit_error(err: Exception) -> None:
    if isinstance(err, DesignCliError):
        payload = {"ok": False, "error_code": err.code, "error": str(err), "hint": err.hint}
    elif isinstance(err, SymbolLibraryError):
        payload = {
            "ok": False,
            "error_code": "SYMBOL_NOT_FOUND",
            "error": str(err),
            "hint": "Run 'python design_cli.py catalog --cache-xml <path> --query <keyword>' to get exact symbol names.",
        }
    elif isinstance(err, SchematicIRError):
        payload = {
            "ok": False,
            "error_code": "INVALID_SPEC",
            "error": str(err),
            "hint": "Check part refs, pin numbers, and net names against the 'catalog' output.",
        }
    else:
        text = str(err)
        if "WORKSPACE_LIMIT_REACHED" in text:
            payload = {
                "ok": False,
                "error_code": "WORKSPACE_LIMIT_REACHED",
                "error": text,
                "hint": "Restart AirBridge.exe on Host B to clear leaked Workspace handles, or use a different --agent-id.",
            }
        elif "10061" in text or "AIRBRIDGE_RESPONSE_UNCONFIRMED" in text:
            payload = {
                "ok": False,
                "error_code": "GATEWAY_UNREACHABLE",
                "error": text,
                "hint": "Start Host-A AirBridge GUI / MCP Gateway listening on 127.0.0.1:8888 and retry.",
            }
        else:
            payload = {"ok": False, "error_code": "EXECUTION_FAILED", "error": text, "hint": ""}
    print(json.dumps(payload, indent=2, ensure_ascii=False), file=sys.stderr, flush=True)


def build_demo_spec(stem: str = "power_e2e") -> dict[str, Any]:
    """Return the built-in 2-page LDO + Buck reference spec (15 parts total)."""
    return {
        "stem": stem,
        "schematic": "Schematic",
        "olb_name": "ai_demo_lib",
        "olb_packages": ["ET3417_SOT23-5_U2", "Inductor_L2", "CAP_C22", "RES1_R1"],
        "olb_globals": ["VCC_BAR", "GND_POWER"],
        "pages": [
            {
                "kind": "ldo_minimal",
                "page_name": "P01_LDO_3V3",
                "vin_net": "VCC_5V",
                "vout_net": "VCC_3V3",
            },
            {
                "kind": "power_module",
                "page_name": "P02_BUCK_1V8",
                "size_name": "B",
                "vin_net": "VCC_5V",
                "vout_net": "VCC_1V8",
                "gnd_net": "GND",
                "core_ref": "U2",
                "comments": ["ET3417 5V -> 1.8V Buck (Real Design Cache Symbols)"],
                "parts": [
                    {
                        "ref": "U2",
                        "symbol": "ET3417_SOT23-5_U2",
                        "value": "ET3417",
                        "footprint": "SOT-23-5",
                        "pins": {
                            "1": "BUCK_EN",
                            "2": "GND",
                            "3": "BUCK_SW",
                            "4": "VCC_5V",
                            "5": "BUCK_FB",
                        },
                    },
                    {
                        "ref": "L1",
                        "symbol": "Inductor_L2",
                        "value": "2.2uH",
                        "footprint": "3012I",
                        "pins": {"1": "BUCK_SW", "2": "VCC_1V8"},
                    },
                    {
                        "ref": "C5",
                        "symbol": "CAP_C22",
                        "value": "10uF/16V",
                        "footprint": "0805C",
                        "pins": {"1": "GND", "2": "VCC_5V"},
                    },
                    {
                        "ref": "C6",
                        "symbol": "CAP_C22",
                        "value": "100nF/16V",
                        "footprint": "0402C",
                        "pins": {"1": "GND", "2": "VCC_5V"},
                    },
                    {
                        "ref": "C7",
                        "symbol": "CAP_C22",
                        "value": "22uF/10V",
                        "footprint": "0805C",
                        "pins": {"1": "GND", "2": "VCC_1V8"},
                    },
                    {
                        "ref": "C8",
                        "symbol": "CAP_C22",
                        "value": "100nF/16V",
                        "footprint": "0402C",
                        "pins": {"1": "GND", "2": "VCC_1V8"},
                    },
                    {
                        "ref": "R2",
                        "symbol": "RES1_R1",
                        "value": "100k",
                        "footprint": "0402R",
                        "pins": {"1": "BUCK_EN", "2": "VCC_5V"},
                    },
                    {
                        "ref": "R3",
                        "symbol": "RES1_R1",
                        "value": "200k",
                        "footprint": "0402R",
                        "pins": {"1": "BUCK_FB", "2": "VCC_1V8"},
                    },
                    {
                        "ref": "R4",
                        "symbol": "RES1_R1",
                        "value": "100k",
                        "footprint": "0402R",
                        "pins": {"1": "GND", "2": "BUCK_FB"},
                    },
                ],
            },
        ],
    }


def load_spec_file(spec_path: Path | str) -> dict[str, Any]:
    target = Path(spec_path)
    if not target.is_file():
        raise DesignCliError(
            "SPEC_NOT_FOUND",
            f"Spec JSON file does not exist: {target}",
            hint="Pass an existing Host-A JSON file path to --spec.",
        )
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise DesignCliError(
            "SPEC_INVALID_JSON",
            f"Failed to parse spec JSON ({target}): {exc}",
            hint="Ensure --spec is valid UTF-8 JSON.",
        ) from exc
    if not isinstance(data, dict):
        raise DesignCliError("SPEC_INVALID_FORMAT", "Spec JSON root must be an object.")
    return data


def _apply_page_extras(page: PageIR, pspec: Mapping[str, Any], *, page_num: int, total_pages: int) -> PageIR:
    from dataclasses import replace

    updates: dict[str, Any] = {}
    if isinstance(pspec.get("buses"), list):
        updates["buses"] = tuple(
            BusSpec(
                name=str(b["name"]),
                x1=int(b["x1"]),
                y1=int(b["y1"]),
                x2=int(b["x2"]),
                y2=int(b["y2"]),
            )
            for b in pspec["buses"]
        )
    if isinstance(pspec.get("bus_entries"), list):
        updates["bus_entries"] = tuple(
            BusEntrySpec(
                bus_x=int(be["bus_x"]),
                bus_y=int(be["bus_y"]),
                end_x=int(be["end_x"]),
                end_y=int(be["end_y"]),
            )
            for be in pspec["bus_entries"]
        )
    if isinstance(pspec.get("boxes"), list):
        updates["boxes"] = tuple(
            BoxSpec(
                x1=int(bx["x1"]),
                y1=int(bx["y1"]),
                x2=int(bx["x2"]),
                y2=int(bx["y2"]),
                label=str(bx.get("label") or ""),
                line_style=int(bx.get("line_style", 1)),
            )
            for bx in pspec["boxes"]
        )
    if isinstance(pspec.get("offpages"), list):
        existing_ops = list(page.offpages)
        for op in pspec["offpages"]:
            existing_ops.append(
                OffPageSpec(
                    name=str(op["name"]),
                    x=int(op["x"]),
                    y=int(op["y"]),
                    symbol_name=str(op.get("symbol_name") or "OFFPAGELEFT-L"),
                    direction=str(op.get("direction") or "bidirectional"),
                    rotation=int(op.get("rotation") or 0),
                )
            )
        updates["offpages"] = tuple(existing_ops)
    raw_tb = pspec.get("title_block")
    if isinstance(raw_tb, Mapping):
        updates["title_block"] = TitleBlockSpec(
            title=str(raw_tb.get("title") or page.name),
            doc_number=str(raw_tb.get("doc_number") or ""),
            rev=str(raw_tb.get("rev") or ""),
            page_num=str(raw_tb.get("page_num") or page_num),
            total_pages=str(raw_tb.get("total_pages") or total_pages),
            date=str(raw_tb.get("date") or ""),
        )
    return replace(page, **updates) if updates else page


def compile_pages_from_spec(spec: Mapping[str, Any], lib: CacheSymbolLibrary) -> list[PageIR]:
    """Compile declarative JSON pages into validated ``PageIR`` instances."""
    schematic = str(spec.get("schematic") or "Schematic")
    raw_pages = spec.get("pages")
    if not isinstance(raw_pages, list) or not raw_pages:
        raise DesignCliError(
            "INVALID_SPEC",
            "Spec JSON must contain a non-empty 'pages' array.",
            hint="Use 'build-demo' as a reference or add at least one page entry.",
        )
    total_pages = len(raw_pages)
    pages: list[PageIR] = []
    for idx, pspec in enumerate(raw_pages, start=1):
        if not isinstance(pspec, Mapping):
            raise DesignCliError("INVALID_SPEC", f"pages[{idx - 1}] must be an object.")
        kind = str(pspec.get("kind") or "power_module").strip().lower()
        if kind == "ldo_minimal":
            page = build_ldo_minimal_power_ir(
                schematic=schematic,
                page_name=str(pspec.get("page_name") or f"P{idx:02d}_LDO_3V3"),
                vin_net=str(pspec.get("vin_net") or "VCC_5V"),
                vout_net=str(pspec.get("vout_net") or "VCC_3V3"),
            )
        elif kind == "power_module":
            payload = dict(pspec)
            payload.setdefault("schematic", schematic)
            payload.setdefault("page_name", f"P{idx:02d}_POWER")
            page = layout_power_module_json(payload, lib)
        elif kind == "chip_fanout":
            payload = dict(pspec)
            payload.setdefault("schematic", schematic)
            payload.setdefault("page_name", f"P{idx:02d}_CHIP_BANK")
            part_raw = dict(payload.get("part") or {})
            sym_name = str(part_raw.get("symbol") or "").strip()
            if not sym_name or not lib.has_package(sym_name):
                raise SymbolLibraryError(f"Symbol '{sym_name}' not found in CacheSymbolLibrary")
            sym_def = lib.get_package(sym_name).symbol_def
            page = layout_chip_fanout_page(payload, symbols={sym_name: sym_def})
        else:
            raise DesignCliError(
                "INVALID_PAGE_KIND",
                f"Unsupported page kind at pages[{idx - 1}]: {kind!r}",
                hint="Supported kinds are 'ldo_minimal', 'power_module', and 'chip_fanout'.",
            )
        page = _apply_page_extras(page, pspec, page_num=idx, total_pages=total_pages)
        validate_page_ir(page)
        pages.append(page)
    return pages


def _extract_olb_selection(spec: Mapping[str, Any], pages: Sequence[PageIR], lib: CacheSymbolLibrary) -> tuple[str, list[str], list[str]]:
    olb_stem = _validate_stem(str(spec.get("olb_name") or "ai_demo_lib"))
    raw_pkgs = spec.get("olb_packages")
    if isinstance(raw_pkgs, list) and raw_pkgs:
        pkg_names = [str(p) for p in raw_pkgs]
    else:
        pkg_names = sorted({part.symbol for pg in pages for part in pg.parts if lib.has_package(part.symbol)})
    raw_globals = spec.get("olb_globals")
    if isinstance(raw_globals, list) and raw_globals:
        global_names = [str(g) for g in raw_globals]
    else:
        global_names = sorted({g.symbol_name for pg in pages for g in pg.globals if lib.has_global_symbol(g.symbol_name)})
    return olb_stem, pkg_names, global_names


def query_catalog(
    cache_xml: Path | str,
    *,
    query: str = "",
    prefix: str = "",
    footprint: str = "",
    pin_count: Optional[int] = None,
    limit: int = 20,
) -> dict[str, Any]:
    xml_path = Path(cache_xml)
    if not xml_path.is_file():
        raise DesignCliError(
            "CACHE_XML_NOT_FOUND",
            f"Design Cache XML not found on Host A: {xml_path}",
            hint="Pass the local path to roundtrip.xml (e.g. ~/Downloads/AirBridgeDownloads/roundtrip.xml).",
        )
    lib = CacheSymbolLibrary.from_xml(xml_path)
    matches = lib.find_packages(
        name_contains=query,
        prefix=prefix,
        footprint=footprint,
        pin_count=pin_count,
        limit=limit,
    )
    return {
        "ok": True,
        "cache_xml": str(xml_path),
        "total_packages": len(lib.package_names),
        "match_count": len(matches),
        "global_symbols": {
            k: {"hotpt": [v.hotpt_x, v.hotpt_y], "source_lib": v.source_lib}
            for k, v in sorted(lib._globals.items())
        },
        "matches": [
            {
                "name": e.name,
                "prefix": e.refdes_prefix,
                "footprint": e.pcb_footprint,
                "pins": [
                    {"number": p.number, "name": p.name, "hotpt": [p.hotpt_x, p.hotpt_y]}
                    for p in e.symbol_def.pins
                ],
            }
            for e in matches
        ],
    }


def _push_file_smart(
    provider: Any,
    adapter: TransportClientAdapter,
    *,
    workspace_root: str,
    workspace_id: str,
    local_path: Path,
    remote_path: str,
    overwrite: bool = False,
    artifact_root_id: str = DEFAULT_ARTIFACT_UPLOAD_ROOT_ID,
    upload_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Upload a Host-A file via Artifact-RFS (>= 100 KiB) or chunked write (< 100 KiB)."""
    src = Path(local_path)
    if not src.is_file():
        raise FileNotFoundError(f"Local upload source does not exist: {src}")
    local_size = src.stat().st_size
    if local_size >= FAST_TRANSFER_THRESHOLD_BYTES and provider is not None:
        supports = getattr(provider, "supports_artifact_upload", None)
        ws_norm = workspace_root.rstrip("\\/")
        dst_norm = remote_path.replace("/", "\\")
        can_try = (
            callable(getattr(provider, "artifact_upload", None))
            and (not callable(supports) or bool(supports()))
            and dst_norm.lower().startswith(ws_norm.lower() + "\\")
        )
        if can_try:
            staging_root = upload_dir if upload_dir is not None else default_artifact_upload_dir()
            staging_root.mkdir(parents=True, exist_ok=True)
            local_rel = f"{uuid.uuid4().hex[:8]}_{src.name}"
            staged_copy = staging_root / local_rel
            digest = hashlib.sha256()
            with src.open("rb") as fh:
                for block in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(block)
            local_sha256 = digest.hexdigest()
            shutil.copy2(str(src), str(staged_copy))
            try:
                upload_timeout = max(600.0, float(local_size) / 6000.0)
                fast_res = try_artifact_upload_file(
                    provider,
                    workspace_root=workspace_root,
                    workspace_id=workspace_id,
                    remote_path=remote_path,
                    local_root_id=artifact_root_id,
                    local_relative_path=local_rel,
                    overwrite=overwrite,
                    timeout_seconds=upload_timeout,
                )
            finally:
                try:
                    if staged_copy.exists():
                        staged_copy.unlink()
                except OSError:
                    pass
            if fast_res is not None:
                remote_size = fast_res.get("size_bytes")
                if isinstance(remote_size, int) and not isinstance(remote_size, bool) and remote_size != local_size:
                    raise RuntimeError(
                        f"Artifact upload size mismatch for {remote_path}: expected {local_size}, got {remote_size}"
                    )
                remote_sha = str(fast_res.get("sha256") or "").strip().lower()
                if remote_sha and remote_sha != local_sha256:
                    raise RuntimeError(
                        f"Artifact upload SHA-256 mismatch for {remote_path}: expected {local_sha256}, got {remote_sha}"
                    )
                out: dict[str, Any] = {
                    "method": "artifact_upload",
                    "size": local_size,
                    "sha256": remote_sha or local_sha256,
                }
                if "wire_bytes" in fast_res:
                    out["wire_bytes"] = fast_res["wire_bytes"]
                if "compression" in fast_res:
                    out["compression"] = fast_res["compression"]
                return out
    pushed = push_remote_file(
        adapter,
        local_path=src,
        remote_path=remote_path,
        overwrite=overwrite,
    )
    return {
        "method": "workspace_write",
        "size": pushed.size,
        "sha256": pushed.sha256,
        "chunks": pushed.chunk_count,
    }


def _pull_file_smart(
    provider: Any,
    adapter: TransportClientAdapter,
    *,
    workspace_root: str,
    workspace_id: str,
    remote_path: str,
    remote_size: int,
    local_path: Path,
    overwrite: bool = True,
    artifact_root_id: str = DEFAULT_ARTIFACT_LOCAL_ROOT_ID,
) -> dict[str, Any]:
    """Download a Host-B file via Artifact-RFS (>= 100 KiB) or chunked read (< 100 KiB)."""
    if local_path.exists() and not overwrite:
        raise FileExistsError(f"Local output already exists: {local_path}")
    local_path.parent.mkdir(parents=True, exist_ok=True)
    if remote_size >= FAST_TRANSFER_THRESHOLD_BYTES and provider is not None:
        local_rel = f"{uuid.uuid4().hex[:8]}_{local_path.name}"
        download_timeout = max(600.0, float(remote_size) / 6000.0)
        fast_res = try_artifact_download_pdf(
            provider,
            workspace_root=workspace_root,
            workspace_id=workspace_id,
            remote_pdf_path=remote_path,
            local_root_id=artifact_root_id,
            local_relative_path=local_rel,
            overwrite=True,
            timeout_seconds=download_timeout,
        )
        if fast_res is not None:
            staged = default_artifact_download_dir() / local_rel
            shutil.move(str(staged), str(local_path))
            return {
                "method": "artifact_rfs",
                "local_path": str(local_path),
                "size": int(fast_res.get("size_bytes") or remote_size),
                "sha256": str(fast_res.get("sha256") or ""),
            }
    pulled = pull_remote_file(
        adapter,
        remote_path=remote_path,
        local_path=local_path,
        overwrite=overwrite,
    )
    return {
        "method": "workspace_read",
        "local_path": str(pulled.local_path),
        "size": pulled.size,
        "sha256": pulled.sha256,
        "chunks": pulled.chunk_count,
    }


def _open_capture_session(
    args: argparse.Namespace,
    *,
    workspace_root: str,
    session_prefix: str,
    run_id: str,
    provider_factory: Optional[Callable[..., Any]] = None,
) -> tuple[Any, list[tuple[str, str]], TransportClientAdapter, CaptureConfig, CaptureSession, Path, CaptureProcessInspector, CaptureTclQueue, CaptureDesignCoordinator]:
    airbridge_exe = resolve_airbridge_exe(args.airbridge_exe, args.agent_id)
    factory = provider_factory or AirBridgeProvider
    provider = factory(executable_path=airbridge_exe, agent_id=args.agent_id, timeout_seconds=120.0)
    opened_workspaces: list[tuple[str, str]] = []
    try:
        r_ws = provider.open_workspace(workspace_root, str(uuid.uuid4()), mode="rw")
        if not r_ws.success or not r_ws.result or "workspace_id" not in r_ws.result:
            raise RuntimeError(
                f"Cannot open Host-B workspace {workspace_root}: {r_ws.error_detail or r_ws.reason}"
            )
        ws_id = r_ws.result["workspace_id"]
        opened_workspaces.append((workspace_root, ws_id))

        r_hook = provider.open_workspace(args.cap_autoload_dir, str(uuid.uuid4()), mode="rw")
        if not r_hook.success or not r_hook.result or "workspace_id" not in r_hook.result:
            raise RuntimeError(
                f"Cannot open capAutoLoad workspace {args.cap_autoload_dir}: {r_hook.error_detail or r_hook.reason}"
            )
        hook_ws_id = r_hook.result["workspace_id"]
        opened_workspaces.append((args.cap_autoload_dir, hook_ws_id))

        adapter = TransportClientAdapter(
            provider,
            {workspace_root: ws_id, args.cap_autoload_dir: hook_ws_id},
            default_timeout_seconds=120.0,
        )
        config = CaptureConfig(
            capture_exe_path=args.capture_exe,
            cap_autoload_dir=args.cap_autoload_dir,
            expected_capture_version=args.capture_version,
            expected_tcl_version="8.6.0",
            remote_session_root=rf"{workspace_root}\capture_sessions",
            shell_timeout_seconds=60,
            bridge_ready_timeout_seconds=90,
            poll_interval_seconds=2.5,
        )
        manifest_path = _default_manifest_path(session_prefix, run_id)
        manifest = SessionManifest.create(config)
        session = CaptureSession(manifest, config)
        manifest.save(manifest_path)

        inspector = CaptureProcessInspector(adapter, shell_timeout_seconds=45)
        if args.close_existing:
            print("[INFO] Checking for pre-existing Capture processes on Host B...", flush=True)
            closed_pids = gracefully_close_existing_capture(
                adapter,
                inspector,
                user_authorized=True,
                wait_timeout_seconds=float(args.close_timeout),
            )
            if closed_pids:
                print(f"[OK] Gracefully closed pre-existing Capture PID(s): {closed_pids}", flush=True)
        return provider, opened_workspaces, adapter, config, session, manifest_path, inspector, None, None
    except Exception:
        for label, wid in reversed(opened_workspaces):
            try:
                close_workspace_with_backoff(provider, wid, label)
            except Exception as exc:
                print(f"[WARN] close_workspace({label}) failed: {exc}", file=sys.stderr, flush=True)
        provider.close()
        raise


def _attach_warm_runtime(
    args: argparse.Namespace,
    *,
    workspace_root: str,
    manifest_path: Path,
) -> tuple[Any, list[tuple[str, str]], TransportClientAdapter, CaptureConfig, CaptureSession, Path, CaptureProcessInspector]:
    """Attach to an already-READY Warm Session after triple-identity verification."""
    airbridge_exe = resolve_airbridge_exe(args.airbridge_exe, args.agent_id)
    provider = AirBridgeProvider(executable_path=airbridge_exe, agent_id=args.agent_id, timeout_seconds=120.0)
    opened_workspaces: list[tuple[str, str]] = []
    try:
        r_ws = provider.open_workspace(workspace_root, str(uuid.uuid4()), mode="rw")
        if not r_ws.success or not r_ws.result or "workspace_id" not in r_ws.result:
            raise RuntimeError(
                f"Cannot open Host-B workspace {workspace_root}: {r_ws.error_detail or r_ws.reason}"
            )
        ws_id = r_ws.result["workspace_id"]
        opened_workspaces.append((workspace_root, ws_id))
        adapter = TransportClientAdapter(provider, {workspace_root: ws_id}, default_timeout_seconds=120.0)
        inspector = CaptureProcessInspector(adapter, shell_timeout_seconds=45)
        session, config, _manifest, _assessment = load_and_verify_warm_session(
            manifest_path, inspector, workspace_root=workspace_root
        )
        return provider, opened_workspaces, adapter, config, session, manifest_path, inspector
    except Exception:
        for label, wid in reversed(opened_workspaces):
            try:
                close_workspace_with_backoff(provider, wid, label)
            except Exception:
                pass
        provider.close()
        raise


def _cleanup_session(
    provider: Any,
    opened_workspaces: list[tuple[str, str]],
    *,
    session: Optional[CaptureSession],
    queue: Optional[CaptureTclQueue],
    inspector: Optional[CaptureProcessInspector],
    manifest_path: Optional[Path],
    keep_open: bool,
) -> Optional[dict[str, Any]]:
    exit_info: Optional[dict[str, Any]] = None
    if (
        not keep_open
        and session is not None
        and session.state.value == "ready"
        and queue is not None
        and inspector is not None
        and manifest_path is not None
    ):
        try:
            exit_coord = CaptureExitCoordinator(queue, inspector, session, manifest_path)
            exit_coord.prepare_exit(user_authorized=True)
            ev = exit_coord.request_exit(
                user_authorized=True,
                design_saved_or_no_changes_confirmed=True,
                timeout_seconds=60.0,
                delay_ms=1000,
            )
            exit_info = {"pid": ev.pid, "process_absent": ev.process_absent}
            print(f"[OK] Capture exited cleanly (pid={ev.pid}, absent={ev.process_absent})", flush=True)
        except Exception as exc:
            exit_info = {"error": str(exc)}
            print(f"[WARN] Graceful Exit did not complete cleanly: {exc}", file=sys.stderr, flush=True)
    for label, wid in reversed(opened_workspaces):
        try:
            close_workspace_with_backoff(provider, wid, label)
        except Exception as exc:
            print(f"[WARN] close_workspace({label}) failed: {exc}", file=sys.stderr, flush=True)
    provider.close()
    return exit_info


def _run_build(args: argparse.Namespace, spec: Mapping[str, Any]) -> int:
    t0 = time.monotonic()
    run_id = uuid.uuid4().hex[:8]
    stem = _validate_stem(str(args.stem or spec.get("stem") or "ai_design"))
    cache_xml = Path(args.cache_xml)
    if not cache_xml.is_file():
        raise DesignCliError(
            "CACHE_XML_NOT_FOUND",
            f"Design Cache XML not found on Host A: {cache_xml}",
            hint="Pass --cache-xml pointing to your downloaded roundtrip.xml.",
        )

    out_dir = Path(args.out_dir)
    stage_dir = out_dir / f"staging_{stem}_{run_id}"
    stage_dir.mkdir(parents=True, exist_ok=True)

    workspace_root = str(args.workspace_root).rstrip("\\/")
    remote_dir = rf"{workspace_root}\{stem}_{run_id}"
    remote_xml = rf"{remote_dir}\{stem}.xml"
    remote_dsn = rf"{remote_dir}\{stem}.dsn"
    remote_opj = rf"{remote_dir}\{stem}.opj"
    remote_log = rf"{remote_dir}\xml2dsn.log"
    remote_inspect = rf"{remote_dir}\{stem}_inspect.json"

    lib = CacheSymbolLibrary.from_xml(cache_xml)
    pages = compile_pages_from_spec(spec, lib)
    design_tree = build_multi_page_design_xml(
        pages,
        design_dsn_name=remote_dsn.replace("\\", "/"),
        schematic_name=str(spec.get("schematic") or "Schematic"),
        symbol_library=lib,
    )
    local_xml = stage_dir / f"{stem}.xml"
    local_opj = stage_dir / f"{stem}.opj"
    write_design_xml(design_tree, local_xml)
    write_opj_file(stem, remote_dir, local_opj)

    summary: dict[str, Any] = {
        "ok": False,
        "run_id": run_id,
        "stem": stem,
        "local_only": bool(args.local_only),
        "remote_dir": remote_dir,
        "local_stage_dir": str(stage_dir),
        "pages": [p.name for p in pages],
        "expected_part_count": sum(len(p.parts) for p in pages),
        "local_xml": {"path": str(local_xml), "size": local_xml.stat().st_size},
        "local_opj": {"path": str(local_opj), "size": local_opj.stat().st_size},
    }

    local_olb_xml: Optional[Path] = None
    olb_stem = ""
    olb_pkgs: list[str] = []
    olb_globals: list[str] = []
    if args.export_olb:
        olb_stem, olb_pkgs, olb_globals = _extract_olb_selection(spec, pages, lib)
        remote_olb = rf"{remote_dir}\{olb_stem}.olb"
        olb_tree = build_library_xml(
            lib,
            olb_name=remote_olb.replace("\\", "/"),
            package_names=olb_pkgs,
            global_symbol_names=olb_globals,
        )
        local_olb_xml = stage_dir / f"{olb_stem}.xml"
        write_library_xml(olb_tree, local_olb_xml)
        summary["local_olb_xml"] = {
            "path": str(local_olb_xml),
            "size": local_olb_xml.stat().st_size,
            "packages": olb_pkgs,
            "globals": olb_globals,
        }

    if args.local_only:
        summary["ok"] = True
        summary["elapsed_seconds"] = round(time.monotonic() - t0, 2)
        summary_path = out_dir / f"{stem}_summary.json"
        summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)
        return 0

    if not args.authorize:
        raise DesignCliError(
            "AUTH_REQUIRED",
            "Refused: pass --authorize to launch Capture on Host B (or pass --local-only).",
            hint="Confirm with the user before adding --authorize.",
        )

    provider = None
    opened_workspaces: list[tuple[str, str]] = []
    session: Optional[CaptureSession] = None
    queue: Optional[CaptureTclQueue] = None
    inspector: Optional[CaptureProcessInspector] = None
    manifest_path: Optional[Path] = None
    try:
        provider, opened_workspaces, adapter, config, session, manifest_path, inspector, _, _ = (
            _open_capture_session(
                args,
                workspace_root=workspace_root,
                session_prefix="design",
                run_id=run_id,
            )
        )
        ws_id = opened_workspaces[0][1]

        print(
            f"[1/6] Uploading staging files to {remote_dir} "
            "(artifact_upload >= 100 KiB, workspace_write < 100 KiB)...",
            flush=True,
        )
        uploads: dict[str, Any] = {
            "xml": _push_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                local_path=local_xml,
                remote_path=remote_xml,
            ),
            "opj": _push_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                local_path=local_opj,
                remote_path=remote_opj,
            ),
        }
        remote_olb_xml = ""
        if local_olb_xml is not None:
            remote_olb_xml = rf"{remote_dir}\{olb_stem}.xml"
            uploads["olb_xml"] = _push_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                local_path=local_olb_xml,
                remote_path=remote_olb_xml,
            )
        summary["uploads"] = uploads

        print("[2/6] Starting OrCAD Capture and verifying READY handshake...", flush=True)
        startup = CaptureStartupCoordinator(
            adapter, config, inspector=inspector, process_discovery_timeout_seconds=30.0
        )
        start_res = startup.start(session, user_authorized=True, manifest_path=manifest_path)
        summary["capture"] = {
            "pid": start_res.pid,
            "version": start_res.capture_version,
            "tcl_version": start_res.tcl_version,
        }
        queue = CaptureTclQueue(adapter, session, config, manifest_path, inspector=inspector)
        xml_coord = CaptureXmlCoordinator(queue, session)
        design_coord = CaptureDesignCoordinator(adapter, queue, session, manifest_path)

        if local_olb_xml is not None:
            remote_olb = rf"{remote_dir}\{olb_stem}.olb"
            remote_olb_rt = rf"{remote_dir}\{olb_stem}_roundtrip.xml"
            print(f"[3/6] Converting OLB XML -> {remote_olb} and round-tripping...", flush=True)
            olb_res = xml_coord.xml_to_olb(
                remote_olb_xml,
                remote_olb,
                log_path=rf"{remote_dir}\xml2olb.log",
                user_authorized=True,
            )
            rt_res = xml_coord.olb_to_xml(
                remote_olb,
                remote_olb_rt,
                log_path=rf"{remote_dir}\olb2xml.log",
                user_authorized=True,
            )
            local_olb_rt = out_dir / f"{olb_stem}_roundtrip.xml"
            _pull_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                remote_path=remote_olb_rt,
                remote_size=rt_res.dst_size,
                local_path=local_olb_rt,
                overwrite=True,
            )
            rt_lib = CacheSymbolLibrary.from_xml(local_olb_rt)
            summary["olb"] = {
                "remote_olb": remote_olb,
                "size": olb_res.dst_size,
                "roundtrip_packages": sorted(rt_lib.package_names),
                "roundtrip_globals": sorted(rt_lib._globals.keys()),
                "matched": set(olb_pkgs) == set(rt_lib.package_names)
                and set(olb_globals) == set(rt_lib._globals.keys()),
            }

        print(f"[4/6] Converting XML -> DSN and opening {remote_opj}...", flush=True)
        dsn_res = xml_coord.xml_to_dsn(
            remote_xml,
            remote_dsn,
            log_path=remote_log,
            user_authorized=True,
        )
        open_res = design_coord.open_project(remote_opj, user_authorized=True, timeout_seconds=120.0)
        summary["dsn"] = {"remote_dsn": remote_dsn, "size": dsn_res.dst_size}
        summary["active_design"] = open_res.active_design_name

        print("[5/6] Inspecting DSN and reconciling all pages...", flush=True)
        insp_res = xml_coord.inspect_dsn(remote_dsn, remote_inspect, user_authorized=True)
        local_inspect = out_dir / f"{stem}_inspect.json"
        _pull_file_smart(
            provider,
            adapter,
            workspace_root=workspace_root,
            workspace_id=ws_id,
            remote_path=remote_inspect,
            remote_size=insp_res.dst_size,
            local_path=local_inspect,
            overwrite=True,
        )
        inspect_data = json.loads(local_inspect.read_text(encoding="utf-8-sig"))
        rec_pages = [reconcile_ir_with_inspect_json(p, inspect_data) for p in pages]
        summary["reconcile"] = {
            "all_ok": all(r["ok"] for r in rec_pages),
            "pages": rec_pages,
        }

        if args.export_bom:
            remote_bom_json = rf"{remote_dir}\{stem}_bom.json"
            print("[6/6] Exporting read-only BOM CSV...", flush=True)
            bom_coord = CaptureBomCoordinator(queue, session)
            bom_res = bom_coord.export_bom(remote_bom_json, user_authorized=True)
            local_bom_json = out_dir / f"{stem}_bom.json"
            _pull_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                remote_path=remote_bom_json,
                remote_size=bom_res.size,
                local_path=local_bom_json,
                overwrite=True,
            )
            bom_payload = json.loads(local_bom_json.read_text(encoding="utf-8-sig"))
            grouped = group_bom_items(bom_payload.get("items") or [])
            local_bom_csv = out_dir / f"{stem}_bom.csv"
            write_bom_csv(grouped, local_bom_csv)
            summary["bom"] = {
                "ok": bom_res.ok,
                "item_count": bom_res.item_count,
                "grouped_rows": len(grouped),
                "is_modified_before": bom_res.is_modified_before,
                "is_modified_after": bom_res.is_modified_after,
                "csv_path": str(local_bom_csv),
            }

        if args.export_pdf:
            pdf_name = f"{stem}.pdf"
            local_pdf = out_dir / pdf_name
            print(f"[INFO] Exporting PDF via '{args.ps_driver}' + Ghostscript...", flush=True)
            exporter = CapturePdfExporter(adapter, queue, session)
            pdf_res = exporter.export_active_design(
                out_dir=rf"{remote_dir}\pdf_out_gs",
                pdf_name=pdf_name,
                gs_exe=args.gs,
                ps_driver=args.ps_driver,
                overwrite=True,
                user_authorized=True,
                timeout_seconds=float(args.export_timeout),
            )
            pull_info = _pull_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                remote_path=pdf_res.pdf_path,
                remote_size=pdf_res.pdf_size,
                local_path=local_pdf,
                overwrite=True,
            )
            summary["pdf"] = {"remote_pdf": pdf_res.pdf_path, **pull_info}

        if args.run_drc:
            drc_dir = rf"{remote_dir}\drc_out"
            drc_json = rf"{drc_dir}\drc_report.json"
            print("[INFO] Running official capDRC + Dbo audit (runs last)...", flush=True)
            drc_coord = CaptureDrcCoordinator(queue, session)
            drc_sum = drc_coord.run_drc(drc_dir, drc_json, user_authorized=True)
            local_drc = out_dir / f"{stem}_drc.json"
            _pull_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                remote_path=drc_json,
                remote_size=drc_sum.size,
                local_path=local_drc,
                overwrite=True,
            )
            drc_report = json.loads(local_drc.read_text(encoding="utf-8-sig"))
            summary["drc"] = {
                "json_path": str(local_drc),
                "is_modified_before": drc_sum.is_modified_before,
                "is_modified_after": drc_sum.is_modified_after,
                **evaluate_drc_report(drc_report),
            }

        summary["ok"] = (
            bool(summary["reconcile"]["all_ok"])
            and (not args.export_olb or bool(summary.get("olb", {}).get("matched")))
            and (not args.export_bom or bool(summary.get("bom", {}).get("ok")))
            and (not args.export_pdf or int(summary.get("pdf", {}).get("size") or 0) > 0)
        )
        return 0 if summary["ok"] else 1
    finally:
        if provider is not None:
            exit_info = _cleanup_session(
                provider,
                opened_workspaces,
                session=session,
                queue=queue,
                inspector=inspector,
                manifest_path=manifest_path,
                keep_open=bool(args.keep_open),
            )
            if exit_info is not None:
                summary["exit"] = exit_info
        summary["elapsed_seconds"] = round(time.monotonic() - t0, 2)
        summary_path = out_dir / f"{stem}_summary.json"
        summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)


def _run_existing_opj_tool(args: argparse.Namespace, mode: str) -> int:
    if not args.authorize:
        raise DesignCliError(
            "AUTH_REQUIRED",
            f"Refused: pass --authorize to run {mode} on Host B.",
            hint="Confirm with the user before adding --authorize.",
        )
    opj_path = str(args.opj).strip()
    if not PureWindowsPath(opj_path).is_absolute() or not opj_path.lower().endswith(".opj"):
        raise DesignCliError("INVALID_OPJ", f"--opj must be an absolute Host-B .opj path: {opj_path!r}")

    run_id = uuid.uuid4().hex[:8]
    workspace_root = str(args.workspace_root).rstrip("\\/")
    remote_dir = rf"{workspace_root}\{mode}_{run_id}"
    provider = None
    opened_workspaces: list[tuple[str, str]] = []
    session: Optional[CaptureSession] = None
    queue: Optional[CaptureTclQueue] = None
    inspector: Optional[CaptureProcessInspector] = None
    manifest_path: Optional[Path] = None
    try:
        provider, opened_workspaces, adapter, config, session, manifest_path, inspector, _, _ = (
            _open_capture_session(
                args,
                workspace_root=workspace_root,
                session_prefix=mode,
                run_id=run_id,
            )
        )
        ws_id = opened_workspaces[0][1]
        startup = CaptureStartupCoordinator(
            adapter, config, inspector=inspector, process_discovery_timeout_seconds=30.0
        )
        startup.start(session, user_authorized=True, manifest_path=manifest_path)
        queue = CaptureTclQueue(adapter, session, config, manifest_path, inspector=inspector)
        design_coord = CaptureDesignCoordinator(adapter, queue, session, manifest_path)
        design_coord.open_project(opj_path, user_authorized=True, timeout_seconds=120.0)

        if mode == "bom":
            remote_bom_json = rf"{remote_dir}\bom.json"
            bom_res = CaptureBomCoordinator(queue, session).export_bom(
                remote_bom_json, user_authorized=True
            )
            out_csv = Path(args.out_csv)
            tmp_json = out_csv.with_suffix(".json")
            _pull_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                remote_path=remote_bom_json,
                remote_size=bom_res.size,
                local_path=tmp_json,
                overwrite=True,
            )
            payload = json.loads(tmp_json.read_text(encoding="utf-8-sig"))
            grouped = group_bom_items(payload.get("items") or [])
            write_bom_csv(grouped, out_csv)
            result = {
                "ok": bom_res.ok,
                "opj": opj_path,
                "item_count": bom_res.item_count,
                "grouped_rows": len(grouped),
                "is_modified_before": bom_res.is_modified_before,
                "is_modified_after": bom_res.is_modified_after,
                "csv_path": str(out_csv),
                "json_path": str(tmp_json),
            }
        else:
            drc_dir = rf"{remote_dir}\drc_out"
            drc_json = rf"{drc_dir}\drc_report.json"
            drc_sum = CaptureDrcCoordinator(queue, session).run_drc(
                drc_dir, drc_json, user_authorized=True
            )
            out_json = Path(args.out_json)
            _pull_file_smart(
                provider,
                adapter,
                workspace_root=workspace_root,
                workspace_id=ws_id,
                remote_path=drc_json,
                remote_size=drc_sum.size,
                local_path=out_json,
                overwrite=True,
            )
            report = json.loads(out_json.read_text(encoding="utf-8-sig"))
            result = {
                "ok": True,
                "opj": opj_path,
                "json_path": str(out_json),
                "is_modified_before": drc_sum.is_modified_before,
                "is_modified_after": drc_sum.is_modified_after,
                **evaluate_drc_report(report),
            }
        print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
        return 0 if result.get("ok") else 1
    finally:
        if provider is not None:
            _cleanup_session(
                provider,
                opened_workspaces,
                session=session,
                queue=queue,
                inspector=inspector,
                manifest_path=manifest_path,
                keep_open=bool(args.keep_open),
            )


def _run_recon_dsn(args: argparse.Namespace) -> int:
    if not args.authorize:
        raise DesignCliError(
            "AUTH_REQUIRED",
            "Refused: pass --authorize to stage a read-only DSN copy and inspect it on Host B.",
            hint="Confirm with the user before adding --authorize.",
        )
    src_dsn = str(args.dsn).strip()
    if not PureWindowsPath(src_dsn).is_absolute() or not src_dsn.lower().endswith(".dsn"):
        raise DesignCliError("INVALID_DSN", f"--dsn must be an absolute Host-B .dsn path: {src_dsn!r}")

    run_id = uuid.uuid4().hex[:8]
    workspace_root = str(args.workspace_root).rstrip("\\/")
    staging_root = str(args.staging_dir).rstrip("\\/") or rf"{workspace_root}\recon_{run_id}"
    try:
        staging_root = validate_ascii_staging_root(staging_root)
    except ValueError as exc:
        raise DesignCliError(
            "INVALID_STAGING_DIR",
            str(exc),
            hint="Use a pure ASCII absolute Host-B directory such as E:\\_airbridge_temp\\recon_staging.",
        ) from exc
    if not is_win_path_under_root(staging_root, workspace_root):
        raise DesignCliError(
            "STAGING_OUTSIDE_WORKSPACE",
            f"--staging-dir ({staging_root}) must reside under --workspace-root ({workspace_root}).",
            hint="Pass a subdirectory of --workspace-root or adjust --workspace-root to the ASCII parent dir.",
        )

    # Ensure staging_root is inside workspace_root or opened as its own rw Workspace.
    provider = None
    opened_workspaces: list[tuple[str, str]] = []
    session: Optional[CaptureSession] = None
    queue: Optional[CaptureTclQueue] = None
    inspector: Optional[CaptureProcessInspector] = None
    manifest_path: Optional[Path] = None
    staged = None
    adapter: Optional[TransportClientAdapter] = None
    warm_manifest_arg = str(getattr(args, "session_manifest", "") or "").strip()
    reused_warm = bool(warm_manifest_arg)
    result: dict[str, Any] = {
        "ok": False,
        "mode": args.mode,
        "src_dsn": src_dsn,
        "staging_root": staging_root,
        "reused_warm_session": reused_warm,
    }
    try:
        if reused_warm:
            provider, opened_workspaces, adapter, config, session, manifest_path, inspector = (
                _attach_warm_runtime(
                    args,
                    workspace_root=workspace_root,
                    manifest_path=Path(warm_manifest_arg),
                )
            )
        else:
            provider, opened_workspaces, adapter, config, session, manifest_path, inspector, _, _ = (
                _open_capture_session(
                    args,
                    workspace_root=workspace_root,
                    session_prefix="recon",
                    run_id=run_id,
                )
            )
        ws_id = opened_workspaces[0][1]
        # Copy ONLY .dsn (never .opj, which may embed GBK absolute paths to the original .dsn).
        staged = stage_dsn_copy(
            adapter,
            src_dsn,
            staging_root,
            staged_stem=f"recon_{run_id}",
            user_authorized=True,
            overwrite=bool(args.overwrite_staging),
        )
        result["staged_dsn"] = staged.staged_dsn
        result["src_sha256"] = staged.src_sha256
        result["staged_sha256"] = staged.staged_sha256

        if not reused_warm:
            startup = CaptureStartupCoordinator(
                adapter, config, inspector=inspector, process_discovery_timeout_seconds=30.0
            )
            startup.start(session, user_authorized=True, manifest_path=manifest_path)
        queue = CaptureTclQueue(adapter, session, config, manifest_path, inspector=inspector)

        # Pre-inspect modal dialog check (fail fast if Capture showed a startup dialog).
        cap_pid = session.manifest.pid
        if cap_pid:
            dlg = inspect_capture_dialogs(adapter, cap_pid)
            result["startup_dialogs"] = dlg.to_dict()
            if dlg.has_modal_dialog:
                raise DesignCliError(
                    "MODAL_DIALOG_DETECTED",
                    f"Blocking modal dialog detected on Capture PID {cap_pid}: {dlg.to_dict()['dialogs']}",
                    hint="Close or inspect the dialog on Host B before retrying.",
                )

        remote_out_json = rf"{staging_root}\recon_{run_id}_{args.mode}.json"
        coord = CaptureDboInspectCoordinator(queue, session)
        insp_res = coord.inspect_dsn(
            dsn_path=staged.staged_dsn,
            dst_json=remote_out_json,
            staging_root=staging_root,
            mode=args.mode,
            filter_schematic=args.schematic or "",
            filter_page=args.page or "",
            use_active=False,
            user_authorized=True,
            timeout_seconds=float(args.export_timeout),
        )
        out_json = Path(args.out_json)
        pull_info = _pull_file_smart(
            provider,
            adapter,
            workspace_root=workspace_root,
            workspace_id=ws_id,
            remote_path=remote_out_json,
            remote_size=insp_res.dst_size,
            local_path=out_json,
            overwrite=True,
        )
        lck_check = check_lck_delta(adapter, staged.original_dir, staged.original_lcks_before)
        result["lck_check"] = lck_check
        result.update(
            {
                "ok": bool(lck_check["ok"]),
                "schema_version": insp_res.schema_version,
                "json_path": str(out_json),
                "transfer": pull_info,
                "staging_assert_ok": insp_res.staging_assert_ok,
                "is_modified_before": insp_res.is_modified_before,
                "is_modified_after": insp_res.is_modified_after,
                "page_count": insp_res.page_count,
                "part_count": insp_res.part_count,
                "pin_count": insp_res.pin_count,
                "wire_count": insp_res.wire_count,
                "orjson_available": insp_res.orjson_available,
                "is_hierarchical": insp_res.is_hierarchical,
                "hidden_power_pin_count": insp_res.hidden_power_pin_count,
                "off_grid_10_part_count": insp_res.off_grid_10_part_count,
            }
        )
        if not lck_check["ok"]:
            print(
                json.dumps({"warning": "NEW_LCK_DETECTED_IN_ORIG_DIR", "lck_check": lck_check}, ensure_ascii=False),
                file=sys.stderr,
                flush=True,
            )
        print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
        return 0 if lck_check["ok"] else 1
    except Exception:
        if adapter is not None and session is not None and session.manifest.pid:
            try:
                dlg_err = inspect_capture_dialogs(adapter, session.manifest.pid)
                if dlg_err.has_modal_dialog:
                    print(
                        json.dumps({"modal_dialogs_on_error": dlg_err.to_dict()}, ensure_ascii=False),
                        file=sys.stderr,
                        flush=True,
                    )
            except Exception:
                pass
        raise
    finally:
        if adapter is not None and staged is not None and "lck_check" not in result:
            try:
                lck_check = check_lck_delta(adapter, staged.original_dir, staged.original_lcks_before)
                result["lck_check"] = lck_check
                if not lck_check["ok"]:
                    print(
                        json.dumps({"warning": "NEW_LCK_DETECTED_IN_ORIG_DIR", "lck_check": lck_check}, ensure_ascii=False),
                        file=sys.stderr,
                        flush=True,
                    )
            except Exception:
                pass
        if provider is not None:
            _cleanup_session(
                provider,
                opened_workspaces,
                session=session,
                queue=queue,
                inspector=inspector,
                manifest_path=manifest_path,
                keep_open=bool(args.keep_open) or reused_warm,
            )


def _add_runtime_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--authorize", action="store_true", help="Explicitly authorize Host-B Capture operations.")
    p.add_argument("--agent-id", default=DEFAULT_AGENT_ID, help="MCP client agent id (e.g. antigravity, opencode).")
    p.add_argument("--airbridge-exe", default=None, help="Override AirBridge.exe path (auto-resolved from MCP config).")
    p.add_argument("--workspace-root", default=DEFAULT_WORKSPACE_ROOT, help="Existing Host-B parent workspace dir.")
    p.add_argument("--capture-exe", default=DEFAULT_CAPTURE_EXE, help="Host-B capture.exe path.")
    p.add_argument("--cap-autoload-dir", default=DEFAULT_CAP_AUTOLOAD, help="Host-B capAutoLoad directory.")
    p.add_argument("--capture-version", default=DEFAULT_CAPTURE_VERSION, help="Expected Capture version string.")
    p.add_argument("--gs", default=DEFAULT_GS_EXE, help="Host-B Ghostscript gswin64c.exe path.")
    p.add_argument("--ps-driver", default=DEFAULT_PS_DRIVER, help="Host-B PostScript printer driver.")
    p.add_argument("--export-timeout", type=float, default=600.0, help="PDF export timeout in seconds.")
    p.add_argument("--close-existing", action="store_true", help="Gracefully WM_CLOSE pre-existing capture.exe.")
    p.add_argument("--close-timeout", type=float, default=30.0, help="Timeout waiting for WM_CLOSE exit.")
    p.add_argument("--keep-open", action="store_true", help="Leave Capture open after completion.")
    p.add_argument("--session-manifest", default="", help="Reuse an already-READY warm Session Manifest (skips cold start & exit).")


def _add_build_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cache-xml", required=True, help="Host-A path to downloaded Design Cache XML (roundtrip.xml).")
    p.add_argument("--out-dir", required=True, help="Host-A output directory for staging, summary, BOM, PDF, DRC.")
    p.add_argument("--stem", default="", help="Override design file stem (default from spec or 'power_e2e').")
    p.add_argument("--local-only", action="store_true", help="Generate & validate XML/OPJ locally without Host B.")
    p.add_argument("--export-olb", action="store_true", help="Also build .olb library XML and verify round-trip.")
    p.add_argument("--export-bom", action="store_true", help="Also extract read-only BOM CSV.")
    p.add_argument("--export-pdf", action="store_true", help="Also export Ghostscript PDF and pull to Host A.")
    p.add_argument("--run-drc", action="store_true", help="Also run official capDRC + Dbo audit (runs last).")
    _add_runtime_args(p)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="One-command OrCAD Capture 17.2 schematic design CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_cat = sub.add_parser("catalog", help="Search real Design Cache symbols in roundtrip.xml.")
    p_cat.add_argument("--cache-xml", required=True, help="Host-A path to roundtrip.xml.")
    p_cat.add_argument("--query", default="", help="Case-insensitive substring filter on symbol name.")
    p_cat.add_argument("--prefix", default="", help="Refdes prefix filter (e.g. U, R, C, L).")
    p_cat.add_argument("--footprint", default="", help="Exact footprint filter.")
    p_cat.add_argument("--pin-count", type=int, default=None, help="Exact pin count filter.")
    p_cat.add_argument("--limit", type=int, default=20, help="Max results to return.")
    p_cat.add_argument("--out", default="", help="Optional path to save JSON output.")

    p_build = sub.add_parser("build", help="Build a schematic from a declarative JSON spec.")
    p_build.add_argument("--spec", required=True, help="Host-A declarative design_spec.json file.")
    _add_build_flags(p_build)

    p_demo = sub.add_parser("build-demo", help="Run the built-in 2-page LDO + Buck reference design.")
    _add_build_flags(p_demo)

    p_bom = sub.add_parser("export-bom", help="Export read-only BOM CSV from an existing Host-B OPJ.")
    p_bom.add_argument("--opj", required=True, help="Absolute Host-B .opj path.")
    p_bom.add_argument("--out-csv", required=True, help="Host-A output CSV path.")
    _add_runtime_args(p_bom)

    p_drc = sub.add_parser("run-drc", help="Run capDRC + Dbo audit on an existing Host-B OPJ.")
    p_drc.add_argument("--opj", required=True, help="Absolute Host-B .opj path.")
    p_drc.add_argument("--out-json", required=True, help="Host-A output JSON report path.")
    _add_runtime_args(p_drc)

    p_recon = sub.add_parser(
        "recon-dsn",
        help="Stage a read-only .dsn copy (never .opj) and run pure-Dbo Schema v2 inspection.",
    )
    p_recon.add_argument("--dsn", required=True, help="Absolute Host-B .dsn path (copied read-only; .opj ignored).")
    p_recon.add_argument("--staging-dir", default="", help="Pure ASCII Host-B staging dir (default under workspace-root).")
    p_recon.add_argument("--mode", choices=("recon", "summary", "page"), default="recon", help="Inspection mode.")
    p_recon.add_argument("--schematic", default="", help="Exact schematic filter (for --mode page).")
    p_recon.add_argument("--page", default="", help="Exact page filter (for --mode page).")
    p_recon.add_argument("--out-json", required=True, help="Host-A output JSON report path.")
    p_recon.add_argument("--overwrite-staging", action="store_true", help="Allow overwriting staged copy inside staging-dir.")
    _add_runtime_args(p_recon)

    p_contract = sub.add_parser(
        "check-contract",
        help="Validate interface_nets.json cross-page contract & Multi-part bank completeness locally.",
    )
    p_contract.add_argument("--contract", required=True, help="Path to interface_nets.json contract.")
    p_contract.add_argument("--recon", default="", help="Optional Schema v2 recon JSON report.")
    p_contract.add_argument("--page-json", action="append", default=[], help="Optional Schema v2 page JSON report(s).")
    p_contract.add_argument("--out-json", default="", help="Optional path to write contract audit JSON.")

    p_edit = sub.add_parser(
        "edit-props",
        help="Stage a .dsn copy (never .opj) and apply controlled DbId-preserving Dbo property edits.",
    )
    p_edit.add_argument("--dsn", required=True, help="Absolute Host-B .dsn path (copied; original never modified).")
    p_edit.add_argument("--patches", required=True, help="Host-A JSON file listing property patch objects.")
    p_edit.add_argument("--staging-dir", default="", help="Pure ASCII Host-B staging dir (default under workspace-root).")
    p_edit.add_argument("--dry-run", action="store_true", help="Resolve targets & snapshot DbIds without mutating.")
    p_edit.add_argument("--allow-multi", action="store_true", help="Allow one patch to match multiple placements.")
    p_edit.add_argument("--overwrite-staging", action="store_true", help="Allow overwriting staged copy inside staging-dir.")
    p_edit.add_argument("--out-json", required=True, help="Host-A output JSON report path.")
    _add_runtime_args(p_edit)

    p_sopen = sub.add_parser("session-open", help="Start a reusable warm Capture session and persist its manifest.")
    p_sopen.add_argument("--out-manifest", default="", help="Host-A path to save the warm session manifest JSON.")
    _add_runtime_args(p_sopen)

    p_sstat = sub.add_parser("session-status", help="Read-only liveness & identity check for a warm Capture session.")
    _add_runtime_args(p_sstat)

    p_sclose = sub.add_parser("session-close", help="Gracefully close a warm Capture session (authorized Exit).")
    _add_runtime_args(p_sclose)

    p_ddiff = sub.add_parser(
        "diff-design",
        help="Compute semantic Schema v2 JSON diff (and optional Markdown) locally on Host A.",
    )
    p_ddiff.add_argument("--before", required=True, help="Before Schema v2 JSON report path.")
    p_ddiff.add_argument("--after", required=True, help="After Schema v2 JSON report path.")
    p_ddiff.add_argument("--out-json", default="", help="Optional path to write diff JSON.")
    p_ddiff.add_argument("--out-md", default="", help="Optional path to write Markdown diff report.")
    p_ddiff.add_argument("--max-items", type=int, default=50, help="Max items listed per Markdown section.")

    p_ndiff = sub.add_parser(
        "diff-netlist",
        help="Parse and diff two Allegro netlist directories (pstxnet/pstxprt/pstchip) locally.",
    )
    p_ndiff.add_argument("--before-dir", required=True, help="Before netlist directory.")
    p_ndiff.add_argument("--after-dir", required=True, help="After netlist directory.")
    p_ndiff.add_argument("--out-json", default="", help="Optional path to write diff JSON.")
    p_ndiff.add_argument("--out-md", default="", help="Optional path to write Markdown diff report.")
    p_ndiff.add_argument("--max-items", type=int, default=50, help="Max items listed per Markdown section.")

    p_expnet = sub.add_parser(
        "export-netlist",
        help="Headlessly export Allegro netlist (pstxnet/pstxprt/pstchip) via pstswp.exe on a DSN-only staged copy.",
    )
    p_expnet.add_argument("--dsn", required=True, help="Absolute Host-B .dsn path (copied; original never touched).")
    p_expnet.add_argument("--out-dir", required=True, help="Host-A local directory to store pulled netlist files.")
    p_expnet.add_argument("--staging-dir", default="", help="Pure ASCII Host-B staging dir (default under workspace-root).")
    p_expnet.add_argument("--pstswp", default=DEFAULT_PSTSWP_EXE, help="Host-B pstswp.exe path.")
    p_expnet.add_argument("--allegro-cfg", default=DEFAULT_ALLEGRO_CFG, help="Host-B allegro.cfg path.")
    p_expnet.add_argument("--netlist-timeout", type=int, default=120, help="pstswp.exe timeout in seconds.")
    p_expnet.add_argument("--overwrite-staging", action="store_true", help="Allow overwriting staged copy/output on Host B.")
    p_expnet.add_argument("--out-json", default="", help="Optional path to write export summary JSON.")
    _add_runtime_args(p_expnet)

    return parser


def _run_session_open(args: argparse.Namespace) -> int:
    if not args.authorize:
        raise DesignCliError(
            "AUTH_REQUIRED",
            "Refused: pass --authorize to launch a warm OrCAD Capture session on Host B.",
            hint="Confirm with the user before adding --authorize.",
        )
    workspace_root = str(args.workspace_root or DEFAULT_WORKSPACE_ROOT).strip()
    out_manifest = Path(args.out_manifest) if str(args.out_manifest or "").strip() else default_warm_manifest_path()
    out_manifest.parent.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex[:8]
    provider = None
    opened_workspaces: list[tuple[str, str]] = []
    try:
        provider, opened_workspaces, adapter, config, session, manifest_path, inspector, _, _ = (
            _open_capture_session(
                args,
                workspace_root=workspace_root,
                session_prefix="warm",
                run_id=run_id,
            )
        )
        startup = CaptureStartupCoordinator(
            adapter, config, inspector=inspector, process_discovery_timeout_seconds=30.0
        )
        start_res = startup.start(session, user_authorized=True, manifest_path=manifest_path)
        session.manifest.save(out_manifest)
        payload = {
            "ok": True,
            "state": session.manifest.state,
            "session_id": session.manifest.session_id,
            "pid": start_res.pid,
            "capture_version": start_res.capture_version,
            "tcl_version": start_res.tcl_version,
            "manifest_path": str(out_manifest),
            "remote_session_dir": session.manifest.remote_session_dir,
        }
        print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)
        return 0
    finally:
        if provider is not None:
            for label, wid in reversed(opened_workspaces):
                try:
                    close_workspace_with_backoff(provider, wid, label)
                except Exception:
                    pass
            provider.close()


def _run_session_status(args: argparse.Namespace) -> int:
    workspace_root = str(args.workspace_root or DEFAULT_WORKSPACE_ROOT).strip()
    manifest_path = (
        Path(args.session_manifest)
        if str(getattr(args, "session_manifest", "") or "").strip()
        else default_warm_manifest_path()
    )
    airbridge_exe = resolve_airbridge_exe(args.airbridge_exe, args.agent_id)
    provider = AirBridgeProvider(executable_path=airbridge_exe, agent_id=args.agent_id, timeout_seconds=60.0)
    ws_id = ""
    try:
        r_ws = provider.open_workspace(workspace_root, str(uuid.uuid4()), mode="ro")
        if not r_ws.success or not r_ws.result or "workspace_id" not in r_ws.result:
            raise RuntimeError(f"Cannot open Host-B workspace {workspace_root}: {r_ws.error_detail or r_ws.reason}")
        ws_id = r_ws.result["workspace_id"]
        adapter = TransportClientAdapter(provider, {workspace_root: ws_id}, default_timeout_seconds=60.0)
        inspector = CaptureProcessInspector(adapter, shell_timeout_seconds=45)
        status = inspect_warm_session_status(manifest_path, inspector)
        print(json.dumps(status, indent=2, ensure_ascii=False), flush=True)
        return 0 if status["ok"] else 1
    finally:
        if ws_id:
            try:
                close_workspace_with_backoff(provider, ws_id, workspace_root)
            except Exception:
                pass
        provider.close()


def _run_session_close(args: argparse.Namespace) -> int:
    if not args.authorize:
        raise DesignCliError(
            "AUTH_REQUIRED",
            "Refused: pass --authorize to gracefully close the warm OrCAD Capture session on Host B.",
            hint="Confirm with the user before adding --authorize.",
        )
    workspace_root = str(args.workspace_root or DEFAULT_WORKSPACE_ROOT).strip()
    manifest_path = (
        Path(args.session_manifest)
        if str(getattr(args, "session_manifest", "") or "").strip()
        else default_warm_manifest_path()
    )
    if not manifest_path.is_file():
        raise DesignCliError("MANIFEST_NOT_FOUND", f"Warm session manifest not found: {manifest_path}")
    airbridge_exe = resolve_airbridge_exe(args.airbridge_exe, args.agent_id)
    provider = AirBridgeProvider(executable_path=airbridge_exe, agent_id=args.agent_id, timeout_seconds=120.0)
    ws_id = ""
    try:
        r_ws = provider.open_workspace(workspace_root, str(uuid.uuid4()), mode="rw")
        if not r_ws.success or not r_ws.result or "workspace_id" not in r_ws.result:
            raise RuntimeError(f"Cannot open Host-B workspace {workspace_root}: {r_ws.error_detail or r_ws.reason}")
        ws_id = r_ws.result["workspace_id"]
        adapter = TransportClientAdapter(provider, {workspace_root: ws_id}, default_timeout_seconds=120.0)
        inspector = CaptureProcessInspector(adapter, shell_timeout_seconds=45)
        status = inspect_warm_session_status(manifest_path, inspector)
        if not status["alive"] and status.get("disposition") in ("original_process_absent", "no_process"):
            from datetime import datetime, timezone
            from capture_session import ProcessExitEvidence
            m = SessionManifest.load(manifest_path)
            if m.pid and m.process_started_at_utc:
                m.exit_evidence = ProcessExitEvidence(
                    pid=int(m.pid),
                    process_started_at_utc=m.process_started_at_utc,
                    checked_at_utc=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    process_absent=True,
                )
                m.state = "closed"
            else:
                m.state = "absent"
            m.save(manifest_path)
            out = {"ok": True, "already_absent": True, "pid": m.pid, "state": m.state, "manifest_path": str(manifest_path)}
            print(json.dumps(out, indent=2, ensure_ascii=False), flush=True)
            return 0
        session, config, _manifest, _assessment = load_and_verify_warm_session(
            manifest_path, inspector, workspace_root=workspace_root
        )
        queue = CaptureTclQueue(adapter, session, config, manifest_path, inspector=inspector)
        exit_coord = CaptureExitCoordinator(queue, inspector, session, manifest_path)
        exit_coord.prepare_exit(user_authorized=True)
        ev = exit_coord.request_exit(
            user_authorized=True,
            design_saved_or_no_changes_confirmed=True,
            timeout_seconds=60.0,
            delay_ms=1000,
        )
        out = {
            "ok": bool(ev.process_absent),
            "pid": ev.pid,
            "process_absent": ev.process_absent,
            "manifest_path": str(manifest_path),
            "state": session.manifest.state,
        }
        print(json.dumps(out, indent=2, ensure_ascii=False), flush=True)
        return 0 if ev.process_absent else 1
    finally:
        if ws_id:
            try:
                close_workspace_with_backoff(provider, ws_id, workspace_root)
            except Exception:
                pass
        provider.close()


def _run_edit_props(args: argparse.Namespace) -> int:
    if not args.authorize:
        raise DesignCliError(
            "AUTH_REQUIRED",
            "Refused: pass --authorize to stage a DSN copy and apply native Dbo property edits on Host B.",
            hint="Confirm with the user before adding --authorize.",
        )
    workspace_root = str(args.workspace_root or DEFAULT_WORKSPACE_ROOT).strip()
    staging_root = (
        str(args.staging_dir).strip()
        if str(args.staging_dir or "").strip()
        else rf"{workspace_root}\dbo_edit_staging"
    )
    staging_root = validate_ascii_staging_root(staging_root)
    if not is_win_path_under_root(staging_root, workspace_root):
        raise DesignCliError(
            "STAGING_OUTSIDE_WORKSPACE",
            f"--staging-dir ({staging_root}) must reside under --workspace-root ({workspace_root}).",
            hint="Pass a subdirectory of --workspace-root or adjust --workspace-root to the ASCII parent dir.",
        )
    raw_patches = json.loads(Path(args.patches).read_text(encoding="utf-8-sig"))
    patches = patches_from_json(raw_patches)
    run_id = uuid.uuid4().hex[:8]

    provider = None
    opened_workspaces: list[tuple[str, str]] = []
    adapter = None
    session: Optional[CaptureSession] = None
    queue: Optional[CaptureTclQueue] = None
    inspector: Optional[CaptureProcessInspector] = None
    manifest_path: Optional[Path] = None
    staged = None
    warm_manifest_arg = str(getattr(args, "session_manifest", "") or "").strip()
    reused_warm = bool(warm_manifest_arg)
    result: dict[str, Any] = {
        "ok": False,
        "run_id": run_id,
        "staging_root": staging_root,
        "dry_run": bool(args.dry_run),
        "reused_warm_session": reused_warm,
    }
    try:
        if reused_warm:
            provider, opened_workspaces, adapter, config, session, manifest_path, inspector = (
                _attach_warm_runtime(
                    args,
                    workspace_root=workspace_root,
                    manifest_path=Path(warm_manifest_arg),
                )
            )
        else:
            provider, opened_workspaces, adapter, config, session, manifest_path, inspector, _, _ = (
                _open_capture_session(
                    args,
                    workspace_root=workspace_root,
                    session_prefix="dbo_edit",
                    run_id=run_id,
                )
            )
        staged = stage_dsn_copy(
            adapter,
            args.dsn,
            staging_root,
            staged_stem=f"edit_{run_id}",
            overwrite=bool(args.overwrite_staging),
            user_authorized=True,
        )
        result["staged_dsn"] = staged.staged_dsn
        result["src_sha256"] = staged.src_sha256
        result["staged_sha256"] = staged.staged_sha256

        if reused_warm:
            result["capture_pid"] = session.manifest.pid
        else:
            startup = CaptureStartupCoordinator(
                adapter, config, inspector=inspector, process_discovery_timeout_seconds=30.0
            )
            start_res = startup.start(session, user_authorized=True, manifest_path=manifest_path)
            result["capture_pid"] = start_res.pid
        queue = CaptureTclQueue(adapter, session, config, manifest_path, inspector=inspector)
        coord = CaptureDboEditCoordinator(adapter, queue, session)
        edit_res = coord.apply_property_patches(
            dsn_path=staged.staged_dsn,
            staging_root=staging_root,
            patches=patches,
            dry_run=bool(args.dry_run),
            allow_multi=bool(args.allow_multi),
            user_authorized=True,
            timeout_seconds=float(args.export_timeout),
        )
        result.update(edit_res.to_dict())
        lck_check = check_lck_delta(adapter, staged.original_dir, staged.original_lcks_before)
        result["lck_check"] = lck_check
        out_path = Path(args.out_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
        return 0 if edit_res.ok and lck_check["ok"] else 1
    finally:
        if provider is not None:
            _cleanup_session(
                provider,
                opened_workspaces,
                session=session,
                queue=queue,
                inspector=inspector,
                manifest_path=manifest_path,
                keep_open=bool(args.keep_open) or reused_warm,
            )


def _run_export_netlist(args: argparse.Namespace) -> int:
    if not args.authorize:
        raise DesignCliError(
            "AUTH_REQUIRED",
            "Refused: pass --authorize to stage a DSN copy and run headless pstswp.exe netlist export on Host B.",
            hint="Confirm with the user before adding --authorize.",
        )
    src_dsn = str(args.dsn).strip()
    if not PureWindowsPath(src_dsn).is_absolute() or not src_dsn.lower().endswith(".dsn"):
        raise DesignCliError("INVALID_DSN", f"--dsn must be an absolute Host-B .dsn path: {src_dsn!r}")

    workspace_root = str(args.workspace_root or DEFAULT_WORKSPACE_ROOT).rstrip("\\/")
    run_id = uuid.uuid4().hex[:8]
    staging_root = (
        str(args.staging_dir).rstrip("\\/")
        if str(args.staging_dir or "").strip()
        else rf"{workspace_root}\netlist_{run_id}"
    )
    try:
        staging_root = validate_ascii_staging_root(staging_root)
    except ValueError as exc:
        raise DesignCliError(
            "INVALID_STAGING_DIR",
            str(exc),
            hint="Use a pure ASCII absolute Host-B directory under --workspace-root.",
        ) from exc
    if not is_win_path_under_root(staging_root, workspace_root):
        raise DesignCliError(
            "STAGING_OUTSIDE_WORKSPACE",
            f"--staging-dir ({staging_root}) must reside under --workspace-root ({workspace_root}).",
            hint="Pass a subdirectory of --workspace-root.",
        )

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    airbridge_exe = resolve_airbridge_exe(args.airbridge_exe, args.agent_id)
    provider = AirBridgeProvider(executable_path=airbridge_exe, agent_id=args.agent_id, timeout_seconds=180.0)
    ws_id = ""
    result: dict[str, Any] = {
        "ok": False,
        "run_id": run_id,
        "src_dsn": src_dsn,
        "staging_root": staging_root,
        "local_out_dir": str(out_dir),
    }
    try:
        r_ws = provider.open_workspace(workspace_root, str(uuid.uuid4()), mode="rw")
        if not r_ws.success or not r_ws.result or "workspace_id" not in r_ws.result:
            raise RuntimeError(f"Cannot open Host-B workspace {workspace_root}: {r_ws.error_detail or r_ws.reason}")
        ws_id = r_ws.result["workspace_id"]
        adapter = TransportClientAdapter(provider, {workspace_root: ws_id}, default_timeout_seconds=180.0)

        staged = stage_dsn_copy(
            adapter,
            src_dsn,
            staging_root,
            staged_stem=f"netlist_{run_id}",
            overwrite=bool(args.overwrite_staging),
            user_authorized=True,
        )
        result["staged_dsn"] = staged.staged_dsn
        result["src_sha256"] = staged.src_sha256
        result["staged_sha256"] = staged.staged_sha256

        remote_allegro_dir = rf"{staging_root}\allegro"
        export_res = run_pstswp_export(
            adapter,
            staged.staged_dsn,
            remote_allegro_dir,
            pstswp_exe=str(args.pstswp),
            allegro_cfg=str(args.allegro_cfg),
            timeout_seconds=int(args.netlist_timeout),
            overwrite=bool(args.overwrite_staging),
            user_authorized=True,
        )
        result.update(export_res.to_dict())

        pulled_files: dict[str, Any] = {}
        for name, info in export_res.files.items():
            if info.get("exists") and int(info.get("size") or 0) > 0:
                local_target = out_dir / name
                pull_info = _pull_file_smart(
                    provider,
                    adapter,
                    workspace_root=workspace_root,
                    workspace_id=ws_id,
                    remote_path=info["path"],
                    remote_size=int(info["size"]),
                    local_path=local_target,
                    overwrite=True,
                )
                pulled_files[name] = pull_info
        result["pulled_files"] = pulled_files

        log_path = out_dir / "netlist.log"
        if log_path.is_file():
            result["netlist_log_summary"] = summarize_netlist_log(
                log_path.read_text(encoding="gb18030", errors="replace")
            )

        lck_check = check_lck_delta(adapter, staged.original_dir, staged.original_lcks_before)
        result["lck_check"] = lck_check
        result["ok"] = bool(export_res.ok and lck_check["ok"])
        if args.out_json:
            out_j = Path(args.out_json)
            out_j.parent.mkdir(parents=True, exist_ok=True)
            out_j.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        print(json.dumps(result, indent=2, ensure_ascii=False), flush=True)
        return 0 if result["ok"] else 1
    finally:
        if ws_id:
            try:
                close_workspace_with_backoff(provider, ws_id, workspace_root)
            except Exception:
                pass
        provider.close()


def _write_diff_outputs(diff: dict[str, Any], out_json: str, out_md: str, max_items: int) -> None:
    text = json.dumps(diff, indent=2, ensure_ascii=False)
    if out_json:
        p = Path(out_json)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    if out_md:
        pm = Path(out_md)
        pm.parent.mkdir(parents=True, exist_ok=True)
        pm.write_text(render_diff_markdown(diff, max_items=max_items), encoding="utf-8")
    print(text, flush=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "catalog":
            res = query_catalog(
                args.cache_xml,
                query=args.query,
                prefix=args.prefix,
                footprint=args.footprint,
                pin_count=args.pin_count,
                limit=args.limit,
            )
            text = json.dumps(res, indent=2, ensure_ascii=False)
            if args.out:
                out_path = Path(args.out)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(text, encoding="utf-8")
            print(text, flush=True)
            return 0
        if args.command == "build":
            spec = load_spec_file(args.spec)
            return _run_build(args, spec)
        if args.command == "build-demo":
            return _run_build(args, build_demo_spec(args.stem or "power_e2e"))
        if args.command == "export-bom":
            return _run_existing_opj_tool(args, "bom")
        if args.command == "run-drc":
            return _run_existing_opj_tool(args, "drc")
        if args.command == "recon-dsn":
            return _run_recon_dsn(args)
        if args.command == "edit-props":
            return _run_edit_props(args)
        if args.command == "session-open":
            return _run_session_open(args)
        if args.command == "session-status":
            return _run_session_status(args)
        if args.command == "session-close":
            return _run_session_close(args)
        if args.command == "diff-design":
            before = json.loads(Path(args.before).read_text(encoding="utf-8-sig"))
            after = json.loads(Path(args.after).read_text(encoding="utf-8-sig"))
            diff = diff_design_reports(before, after)
            _write_diff_outputs(diff, args.out_json, args.out_md, int(args.max_items))
            return 0
        if args.command == "diff-netlist":
            before = load_allegro_netlist_dir(args.before_dir)
            after = load_allegro_netlist_dir(args.after_dir)
            diff = diff_netlists(before, after)
            _write_diff_outputs(diff, args.out_json, args.out_md, int(args.max_items))
            return 0
        if args.command == "export-netlist":
            return _run_export_netlist(args)
        if args.command == "check-contract":
            contract_data = json.loads(Path(args.contract).read_text(encoding="utf-8-sig"))
            recon_data = json.loads(Path(args.recon).read_text(encoding="utf-8-sig")) if args.recon else None
            page_reports = [json.loads(Path(p).read_text(encoding="utf-8-sig")) for p in (args.page_json or ())]
            res = validate_interface_contract(
                contract_data,
                recon_data=recon_data,
                page_reports=page_reports,
            )
            text = json.dumps(res, indent=2, ensure_ascii=False)
            if args.out_json:
                out_p = Path(args.out_json)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(text, encoding="utf-8")
            print(text, flush=True)
            return 0 if res["ok"] else 1
        raise DesignCliError("UNKNOWN_COMMAND", f"Unknown command: {args.command}")
    except Exception as exc:
        _emit_error(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
