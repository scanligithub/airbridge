#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-command CLI for zero-touch OrCAD Capture PDF export and Host-A pull.

Uses only ``AirBridgeProvider`` (credential-managed ``mcp stdio``) and
``TransportClientAdapter`` (ADR-006 / ADR-013 / ADR-014).  Never reads Bearer
tokens and never calls ``/api/v1/eda/*`` or legacy ``/api/v1/fs/*``.

Example:
    python export_pdf_cli.py --opj "E:\\_airbridge_temp\\demo.opj" ^
        --local-out "D:\\exports\\demo.pdf" --authorize
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
_SKILLS_ROOT = _SCRIPTS_DIR.parent.parent
for _p in (str(_SKILLS_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from airbridge_client import call_with_rate_limit_backoff  # noqa: E402
from capture_design import CaptureDesignCoordinator  # noqa: E402
from capture_exit import CaptureExitCoordinator  # noqa: E402
from capture_pdf_export import CapturePdfExporter, pull_remote_file  # noqa: E402
from capture_process import CaptureProcessInspector  # noqa: E402
from capture_requests import CaptureTclQueue  # noqa: E402
from capture_session import (  # noqa: E402
    CaptureAuthorizationError,
    CaptureConfig,
    CaptureSession,
    SessionManifest,
)
from capture_startup import CaptureStartupCoordinator  # noqa: E402
from transport import AirBridgeProvider  # noqa: E402
from transport_client import TransportClientAdapter  # noqa: E402


DEFAULT_WORKSPACE_ROOT = r"E:\_airbridge_temp"
DEFAULT_CAPTURE_EXE = r"D:\Cadence\SPB_17.2\tools\bin\capture.exe"
DEFAULT_CAP_AUTOLOAD = r"D:\Cadence\SPB_17.2\tools\capture\tclscripts\capAutoLoad"
DEFAULT_CAPTURE_VERSION = "17.2-2016"
DEFAULT_GS_EXE = r"C:\Program Files\gs\gs9.50\bin\gswin64c.exe"
DEFAULT_PS_DRIVER = "Ghostscript PDF"
DEFAULT_AGENT_ID = "antigravity"
DEFAULT_AIRBRIDGE_EXE = (
    r"E:\download\AirBridge-Windows-x64-a71f1f31a514cb776e81d70ea6131b786c28d913\AirBridge.exe"
)
FAST_TRANSFER_THRESHOLD_BYTES = 100 * 1024  # < 100 KiB: small-chunk workspace I/O; >= 100 KiB: Artifact-RFS fast transfer
DEFAULT_ARTIFACT_LOCAL_ROOT_ID = "default-downloads"
DEFAULT_ARTIFACT_UPLOAD_ROOT_ID = "default-uploads"


def default_artifact_download_dir() -> Path:
    """Host-A per-user default download staging directory matching Core's default-downloads root."""
    return Path.home() / "Downloads" / "AirBridgeDownloads"


def default_artifact_upload_dir() -> Path:
    """Host-A per-user default upload staging directory matching Core's default-uploads root."""
    return Path.home() / "Downloads" / "AirBridgeUploads"


def _exe_from_mcp_config(agent_id: str, home: Optional[Path] = None) -> Optional[str]:
    """Read the AirBridge.exe path from the current user's MCP client config (no secrets)."""
    base_home = home or Path.home()
    normalized = (agent_id or "").strip().lower()
    if normalized == "opencode":
        candidates = (
            base_home / ".config" / "opencode" / "opencode.json",
            base_home / ".config" / "opencode" / "opencode.jsonc",
        )
        container_keys = ("mcp", "servers")
        entry_name = f"airbridge-{normalized}"
    elif normalized == "antigravity":
        candidates = (base_home / ".gemini" / "config" / "mcp_config.json",)
        container_keys = ("mcpServers",)
        entry_name = f"airbridge-{normalized}"
    else:
        return None

    for cfg_path in candidates:
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        node = data
        for key in container_keys:
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(key)
        if not isinstance(node, dict):
            continue
        entry = node.get(entry_name)
        if not isinstance(entry, dict):
            continue
        cmd = entry.get("command")
        exe: Optional[str] = None
        if isinstance(cmd, list) and cmd and isinstance(cmd[0], str):
            exe = cmd[0]
        elif isinstance(cmd, str):
            exe = cmd
        if exe and Path(exe).is_file():
            return exe
    return None


def resolve_airbridge_exe(
    explicit_path: Optional[str],
    agent_id: str,
    *,
    home: Optional[Path] = None,
) -> str:
    """Resolve Host-A AirBridge.exe without hardcoding a single commit directory."""
    if explicit_path and explicit_path.strip():
        return explicit_path.strip()
    env_path = os.environ.get("AIRBRIDGE_EXE_PATH", "").strip()
    if env_path:
        return env_path
    discovered = _exe_from_mcp_config(agent_id, home=home)
    if discovered:
        return discovered
    # Try the other known local MCP client config as a convenience fallback.
    for other_agent in ("opencode", "antigravity"):
        if other_agent != (agent_id or "").strip().lower():
            discovered = _exe_from_mcp_config(other_agent, home=home)
            if discovered:
                return discovered
    return DEFAULT_AIRBRIDGE_EXE


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export a Host-B OrCAD Capture OPJ to PDF (open-source Ghostscript) and optionally pull it to Host A."
    )
    parser.add_argument("--opj", required=True, help="Absolute Host-B .opj path")
    parser.add_argument(
        "--local-out",
        default=None,
        help="Optional Host-A destination .pdf path (auto-pulls with 429 backoff + SHA-256 check)",
    )
    parser.add_argument(
        "--artifact-local-root-id",
        default=os.environ.get("AIRBRIDGE_ARTIFACT_LOCAL_ROOT_ID") or None,
        help="Optional Host-A Artifact Staging download root ID to use fast binary airbridge_artifact_download",
    )
    parser.add_argument(
        "--artifact-local-relative-path",
        default=None,
        help="Optional relative filename inside --artifact-local-root-id (defaults to --local-out basename or remote pdf_name)",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Host-B PDF output directory (defaults to <workspace-root>\\pdf_out_gs)",
    )
    parser.add_argument(
        "--pdf-name",
        default=None,
        help="Remote PDF filename (defaults to <OPJ stem>.pdf)",
    )
    parser.add_argument(
        "--pages",
        default=None,
        help="Optional 1-based page number or contiguous range to export via Ghostscript (e.g. '3' or '1-3')",
    )
    parser.add_argument(
        "--page-name",
        default=None,
        help="Optional exact schematic page name to select in Project Manager for native single-page PS export (no viewer Shell launch; mutually exclusive with --pages)",
    )
    parser.add_argument(
        "--fast-visual",
        action="store_true",
        help="Disable PDF net/part bookmarks and capPdfUtil mAnnotate* traversal for faster visual review",
    )
    parser.add_argument(
        "--workspace-root",
        default=DEFAULT_WORKSPACE_ROOT,
        help="Host-B root directory to bind as a Workspace",
    )
    parser.add_argument(
        "--session-root",
        default=None,
        help="Host-B Capture session root (defaults to <workspace-root>\\capture_sessions)",
    )
    parser.add_argument(
        "--airbridge-exe",
        default=None,
        help="Host-A AirBridge.exe path (defaults to AIRBRIDGE_EXE_PATH or current user's MCP config)",
    )
    parser.add_argument(
        "--agent-id",
        default=os.environ.get("AIRBRIDGE_AGENT_ID", DEFAULT_AGENT_ID),
        help="Provisioned Agent ID in Host-A MCP Gateway (or set AIRBRIDGE_AGENT_ID)",
    )
    parser.add_argument(
        "--capture-exe",
        default=os.environ.get("AIRBRIDGE_CAPTURE_EXE", DEFAULT_CAPTURE_EXE),
        help="Host-B capture.exe path",
    )
    parser.add_argument(
        "--cap-autoload-dir",
        default=os.environ.get("AIRBRIDGE_CAPTURE_AUTOLOAD_DIR", DEFAULT_CAP_AUTOLOAD),
        help="Host-B capAutoLoad directory",
    )
    parser.add_argument(
        "--capture-version",
        default=os.environ.get("AIRBRIDGE_CAPTURE_VERSION", DEFAULT_CAPTURE_VERSION),
        help="Expected Capture file version",
    )
    parser.add_argument(
        "--gs",
        default=DEFAULT_GS_EXE,
        help="Host-B Ghostscript gswin64c.exe path",
    )
    parser.add_argument(
        "--ps-driver",
        default=DEFAULT_PS_DRIVER,
        help="Host-B PostScript printer name (default: Ghostscript PDF)",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow overwriting an existing PDF on Host B",
    )
    parser.add_argument(
        "--local-overwrite",
        action="store_true",
        help="Allow overwriting an existing PDF on Host A",
    )
    parser.add_argument(
        "--keep-open",
        action="store_true",
        help="Leave Capture open after export instead of running authorized graceful Exit",
    )
    parser.add_argument(
        "--manifest-dir",
        default=None,
        help="Host-A directory to store Session Manifest JSON (defaults to %%LOCALAPPDATA%%\\AirBridgeSkills\\Capture\\manifests)",
    )
    parser.add_argument(
        "--export-timeout",
        type=float,
        default=240.0,
        help="PDF export Tcl timeout in seconds (default: 240)",
    )
    parser.add_argument(
        "--close-existing",
        action="store_true",
        help="Explicitly allow requesting graceful WM_CLOSE on any pre-existing Host-B Capture process before startup (never force-kills)",
    )
    parser.add_argument(
        "--close-timeout",
        type=float,
        default=20.0,
        help="Seconds to wait for pre-existing Capture processes to exit after graceful close (default: 20)",
    )
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="Explicitly authorize launching Capture, opening the OPJ, exporting PDF, and exiting when done",
    )
    return parser


def build_graceful_close_command(pids: Sequence[int]) -> str:
    """Build a non-destructive PowerShell CloseMainWindow() command for exact PIDs."""
    clean_pids = [int(pid) for pid in pids if not isinstance(pid, bool) and int(pid) > 0]
    if not clean_pids:
        raise ValueError("at least one positive PID is required")
    pid_list = ",".join(str(pid) for pid in clean_pids)
    return (
        "$ErrorActionPreference='Continue'; "
        f"foreach ($id in @({pid_list})) {{ "
        "$p = Get-Process -Id $id -ErrorAction SilentlyContinue; "
        "if ($p -and $p.ProcessName -match '^capture$') { "
        "[void]$p.CloseMainWindow() } }; "
        "Write-Output 'WM_CLOSE_SENT'"
    )


def close_workspace_with_backoff(
    provider: Any,
    workspace_id: str,
    label: str,
    *,
    max_retries: int = 8,
    sleep_fn: Any = time.sleep,
) -> Any:
    """Close a Workspace retrying only HTTP 429 AGENT_RATE_LIMITED with the same request_id."""
    rid = str(uuid.uuid4())
    attempts = 0
    while True:
        cr = provider.close_workspace(workspace_id, rid)
        if getattr(cr, "success", False):
            return cr
        reason = str(getattr(cr, "reason", "") or "").upper()
        detail = str(getattr(cr, "error_detail", "") or "")
        combined = f"{reason} {detail}".upper()
        if "AGENT_RATE_LIMITED" not in combined and "RATE_LIMITED" not in combined and "429" not in combined:
            return cr
        if attempts >= max(0, int(max_retries)):
            return cr
        delay = 5.0
        import re as _re
        m = _re.search(r"retry_after_seconds[\"']?\s*[:=]\s*([0-9]+(?:\.[0-9]+)?)", detail, _re.IGNORECASE)
        if m:
            try:
                delay = max(0.5, min(float(m.group(1)), 60.0))
            except ValueError:
                delay = 5.0
        attempts += 1
        sleep_fn(delay)


def gracefully_close_existing_capture(
    client: Any,
    inspector: Any,
    *,
    user_authorized: bool = False,
    wait_timeout_seconds: float = 20.0,
    poll_interval_seconds: float = 2.0,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> list[int]:
    """Send graceful WM_CLOSE to pre-existing Host-B Capture processes if authorized.

    Never uses force-kill (Stop-Process -Force / taskkill /F).  Fails closed if
    any Capture process remains running after ``wait_timeout_seconds`` (for
    example because of a modal save confirmation dialog).
    """
    if user_authorized is not True:
        raise CaptureAuthorizationError(
            "Closing pre-existing Capture processes requires explicit user authorization (--close-existing)"
        )
    if (
        isinstance(wait_timeout_seconds, bool)
        or not isinstance(wait_timeout_seconds, (int, float))
        or wait_timeout_seconds <= 0
        or wait_timeout_seconds > 120
    ):
        raise ValueError("wait_timeout_seconds must be in (0, 120]")

    existing = inspector.inspect()
    if not existing:
        return []
    pids = [int(item.pid) for item in existing]
    resp = client.shell_execute(
        build_graceful_close_command(pids),
        shell="powershell",
        task_timeout_seconds=30,
        async_mode=False,
        request_id=str(uuid.uuid4()),
    )
    if not isinstance(resp, dict) or resp.get("state") != "completed":
        raise RuntimeError(
            f"Graceful close request for Capture PIDs {pids} was not confirmed complete"
        )

    deadline = monotonic_fn() + float(wait_timeout_seconds)
    while True:
        remaining = inspector.inspect()
        if not remaining:
            return pids
        if monotonic_fn() >= deadline:
            leftover = [int(item.pid) for item in remaining]
            raise RuntimeError(
                f"Pre-existing Capture process(es) {leftover} did not exit after graceful WM_CLOSE "
                "(a save/confirmation dialog may be open on Host B). Handle it manually; no force-kill was attempted."
            )
        sleep_fn(min(float(poll_interval_seconds), max(0.2, deadline - monotonic_fn())))


def resolve_defaults(args: argparse.Namespace) -> dict[str, str]:
    ws_root = str(args.workspace_root).strip()
    opj_path = str(args.opj).strip()
    if not PureWindowsPath(opj_path).is_absolute() or PureWindowsPath(opj_path).suffix.lower() != ".opj":
        raise ValueError("--opj must be an absolute Host-B .opj path")
    if not PureWindowsPath(ws_root).is_absolute():
        raise ValueError("--workspace-root must be an absolute Host-B directory path")

    out_dir = str(args.out_dir).strip() if args.out_dir else str(PureWindowsPath(ws_root) / "pdf_out_gs")
    session_root = (
        str(args.session_root).strip()
        if args.session_root
        else str(PureWindowsPath(ws_root) / "capture_sessions")
    )
    local_name = Path(str(args.local_out).strip()).name if args.local_out else ""
    if str(args.pdf_name or "").strip():
        pdf_name = str(args.pdf_name).strip()
    elif local_name.lower().endswith(".pdf"):
        pdf_name = local_name
    else:
        pdf_name = f"{PureWindowsPath(opj_path).stem}.pdf"
    return {
        "workspace_root": ws_root,
        "out_dir": out_dir,
        "session_root": session_root,
        "pdf_name": pdf_name,
        "opj_path": opj_path,
    }


def remote_pdf_exists(adapter: TransportClientAdapter, remote_pdf_path: str) -> bool:
    """Read-only check whether the target PDF already exists on Host B."""
    escaped = str(remote_pdf_path).replace("'", "''")
    cmd = f"if (Test-Path -LiteralPath '{escaped}' -PathType Leaf) {{ Write-Output 'EXISTS' }} else {{ Write-Output 'MISSING' }}"
    rid = str(uuid.uuid4())
    resp = call_with_rate_limit_backoff(
        lambda: adapter.shell_execute(
            cmd,
            shell="powershell",
            task_timeout_seconds=30,
            async_mode=False,
            request_id=rid,
        )
    )
    result = resp.get("result", resp) if isinstance(resp, dict) else {}
    stdout = str(result.get("stdout") or "").strip().upper()
    if stdout == "EXISTS":
        return True
    if stdout == "MISSING":
        return False
    raise RuntimeError(f"Could not determine remote PDF existence for {remote_pdf_path}: stdout={stdout!r}")


def try_artifact_download_pdf(
    provider: Any,
    *,
    workspace_root: str,
    workspace_id: str,
    remote_pdf_path: str,
    local_root_id: str,
    local_relative_path: str,
    overwrite: bool = False,
    timeout_seconds: float = 600.0,
    poll_interval_seconds: float = 2.0,
) -> Optional[dict]:
    """Attempt fast binary Artifact-RFS download; return None when unavailable so caller can fall back."""
    supports = getattr(provider, "supports_artifact_download", None)
    if callable(supports) and not supports():
        return None
    if not callable(getattr(provider, "artifact_download", None)):
        return None
    ws_norm = workspace_root.rstrip("\\/")
    pdf_norm = remote_pdf_path.replace("/", "\\")
    if not pdf_norm.lower().startswith(ws_norm.lower() + "\\"):
        return None
    remote_rel = pdf_norm[len(ws_norm) + 1 :].replace("\\", "/")

    rid = str(uuid.uuid4())
    try:
        start_resp = provider.artifact_download(
            workspace_id=workspace_id,
            relative_path=remote_rel,
            local_root_id=local_root_id,
            local_relative_path=local_relative_path,
            request_id=rid,
            overwrite=bool(overwrite),
        )
    except Exception:
        return None

    err = start_resp.error_detail if isinstance(getattr(start_resp, "error_detail", None), dict) else {}
    err_code = str(err.get("code", ""))
    start_status = str(getattr(start_resp.status, "value", start_resp.status)).lower()
    if not start_resp.success and start_status != "accepted":
        if err_code in (
            "AGENT_SCOPE_DENIED",
            "STAGING_REGISTRY_UNAVAILABLE",
            "LOCAL_ROOT_NOT_FOUND",
            "STAGING_DIRECTION_DENIED",
            "GATEWAY_DISABLED",
            "TOOL_DISABLED",
            "AIRBRIDGE_UNAVAILABLE",
        ):
            return None
        raise RuntimeError(f"Artifact download rejected ({err_code or start_resp.reason}): {err.get('message', '')}")

    deadline = time.monotonic() + float(timeout_seconds)
    while time.monotonic() < deadline:
        status_resp = provider.get_operation(rid)
        op_status = str(getattr(status_resp.status, "value", status_resp.status)).lower()
        if op_status == "completed":
            if not status_resp.success:
                err_info = (
                    status_resp.error_detail
                    or getattr(status_resp, "error", None)
                    or status_resp.reason
                )
                raise RuntimeError(f"Artifact download failed: {err_info}")
            return dict(status_resp.result or {})
        if op_status == "unknown":
            time.sleep(poll_interval_seconds)
            continue
        time.sleep(poll_interval_seconds)
    raise TimeoutError(f"Artifact download timed out after {timeout_seconds}s (request_id={rid})")


_ARTIFACT_FALLBACK_ERROR_CODES = frozenset(
    {
        "AGENT_SCOPE_DENIED",
        "STAGING_REGISTRY_UNAVAILABLE",
        "LOCAL_ROOT_NOT_FOUND",
        "STAGING_DIRECTION_DENIED",
        "GATEWAY_DISABLED",
        "TOOL_DISABLED",
        "AIRBRIDGE_UNAVAILABLE",
    }
)


def try_artifact_upload_file(
    provider: Any,
    *,
    workspace_root: str,
    workspace_id: str,
    remote_path: str,
    local_root_id: str,
    local_relative_path: str,
    overwrite: bool = False,
    compression: str = "auto",
    chunk_size: int = 4096,
    timeout_seconds: float = 600.0,
    poll_interval_seconds: float = 2.0,
) -> Optional[dict]:
    """Attempt fast binary Artifact-RFS upload; return None when unavailable so caller can fall back."""
    supports = getattr(provider, "supports_artifact_upload", None)
    if callable(supports) and not supports():
        return None
    if not callable(getattr(provider, "artifact_upload", None)):
        return None
    ws_norm = workspace_root.rstrip("\\/")
    dst_norm = remote_path.replace("/", "\\")
    if not dst_norm.lower().startswith(ws_norm.lower() + "\\"):
        return None
    remote_rel = dst_norm[len(ws_norm) + 1 :].replace("\\", "/")

    rid = str(uuid.uuid4())
    try:
        start_resp = provider.artifact_upload(
            local_root_id=local_root_id,
            local_relative_path=local_relative_path,
            workspace_id=workspace_id,
            relative_path=remote_rel,
            request_id=rid,
            overwrite=bool(overwrite),
            compression=compression,
            chunk_size=chunk_size,
        )
    except Exception:
        return None

    err = start_resp.error_detail if isinstance(getattr(start_resp, "error_detail", None), dict) else {}
    err_code = str(err.get("code", "")).upper()
    start_status = str(getattr(start_resp.status, "value", start_resp.status)).lower()
    if start_status == "completed" and start_resp.success:
        return dict(start_resp.result or {})
    if start_status == "unknown":
        raise RuntimeError(
            f"Artifact upload outcome unconfirmed ({err_code or start_resp.reason}, request_id={rid}): "
            "do not fall back to overwrite while upload may be in flight"
        )
    if not start_resp.success and start_status != "accepted":
        if err_code in _ARTIFACT_FALLBACK_ERROR_CODES:
            return None
        raise RuntimeError(f"Artifact upload rejected ({err_code or start_resp.reason}): {err.get('message', '')}")

    deadline = time.monotonic() + float(timeout_seconds)
    while time.monotonic() < deadline:
        status_resp = provider.get_operation(rid)
        op_status = str(getattr(status_resp.status, "value", status_resp.status)).lower()
        op_err = (
            status_resp.error_detail
            if isinstance(getattr(status_resp, "error_detail", None), dict)
            else {}
        )
        op_err_code = str(op_err.get("code", "")).upper()
        op_err_text = str(getattr(status_resp, "error", None) or "").strip()
        op_err_info = (
            status_resp.error_detail
            or op_err_text
            or status_resp.reason
        )
        if op_status == "completed":
            if not status_resp.success:
                if op_err_code == "AGENT_RATE_LIMITED" or "AGENT_RATE_LIMITED" in op_err_text.upper():
                    raw_delay = op_err.get("retry_after_seconds")
                    try:
                        delay = max(0.5, min(float(raw_delay), 60.0)) if raw_delay is not None else max(poll_interval_seconds, 5.0)
                    except (TypeError, ValueError):
                        delay = max(poll_interval_seconds, 5.0)
                    time.sleep(delay)
                    continue
                raise RuntimeError(f"Artifact upload failed: {op_err_info}")
            return dict(status_resp.result or {})
        if op_status == "failed":
            raise RuntimeError(f"Artifact upload failed: {op_err_info}")
        time.sleep(poll_interval_seconds)
    raise TimeoutError(f"Artifact upload timed out after {timeout_seconds}s (request_id={rid})")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.authorize:
        print(
            "Refused: pass --authorize to explicitly authorize launching Capture, "
            "opening the OPJ, exporting PDF, and exiting Capture when finished.",
            file=sys.stderr,
        )
        return 2

    resolved = resolve_defaults(args)
    if args.local_out and not args.local_overwrite and Path(args.local_out).exists():
        print(
            f"Refused: local output PDF already exists: {args.local_out} "
            "(pass --local-overwrite or choose another --local-out).",
            file=sys.stderr,
        )
        return 2
    default_manifest_dir = (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
        / "AirBridgeSkills"
        / "Capture"
        / "manifests"
    )
    manifest_dir = Path(args.manifest_dir) if args.manifest_dir else default_manifest_dir
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = manifest_dir / f"capture_pdf_{uuid.uuid4().hex[:8]}.json"

    airbridge_exe = resolve_airbridge_exe(args.airbridge_exe, args.agent_id)
    provider = AirBridgeProvider(
        executable_path=airbridge_exe,
        agent_id=args.agent_id,
        timeout_seconds=120.0,
    )
    opened_workspaces: list[tuple[str, str]] = []
    session: Optional[CaptureSession] = None
    queue: Optional[CaptureTclQueue] = None
    inspector: Optional[CaptureProcessInspector] = None
    exited = False

    try:
        r_ws = provider.open_workspace(resolved["workspace_root"], str(uuid.uuid4()), mode="rw")
        if not r_ws.success or not r_ws.result or "workspace_id" not in r_ws.result:
            raise RuntimeError(f"Cannot open Host-B workspace {resolved['workspace_root']}: {r_ws.error_detail or r_ws.reason}")
        ws_id = r_ws.result["workspace_id"]
        opened_workspaces.append((resolved["workspace_root"], ws_id))

        r_hook = provider.open_workspace(args.cap_autoload_dir, str(uuid.uuid4()), mode="rw")
        if not r_hook.success or not r_hook.result or "workspace_id" not in r_hook.result:
            raise RuntimeError(f"Cannot open capAutoLoad workspace {args.cap_autoload_dir}: {r_hook.error_detail or r_hook.reason}")
        hook_ws_id = r_hook.result["workspace_id"]
        opened_workspaces.append((args.cap_autoload_dir, hook_ws_id))

        adapter = TransportClientAdapter(
            provider,
            {
                resolved["workspace_root"]: ws_id,
                args.cap_autoload_dir: hook_ws_id,
            },
            default_timeout_seconds=120.0,
        )
        remote_pdf_path = str(PureWindowsPath(resolved["out_dir"]) / resolved["pdf_name"])
        if not args.overwrite and remote_pdf_exists(adapter, remote_pdf_path):
            print(
                f"Refused: remote output PDF already exists on Host B: {remote_pdf_path} "
                "(pass --overwrite or choose a different --pdf-name).",
                file=sys.stderr,
            )
            return 2
        config = CaptureConfig(
            capture_exe_path=args.capture_exe,
            cap_autoload_dir=args.cap_autoload_dir,
            expected_capture_version=args.capture_version,
            expected_tcl_version="8.6.0",
            remote_session_root=resolved["session_root"],
            shell_timeout_seconds=60,
            bridge_ready_timeout_seconds=90,
            poll_interval_seconds=2.5,
        )

        manifest = SessionManifest.create(config)
        session = CaptureSession(manifest, config)
        manifest.save(manifest_path)
        print(f"[INFO] Manifest: {manifest_path}", flush=True)

        inspector = CaptureProcessInspector(adapter, shell_timeout_seconds=45)
        if args.close_existing:
            print("[0/4] Checking for pre-existing Capture processes on Host B...", flush=True)
            closed_pids = gracefully_close_existing_capture(
                adapter,
                inspector,
                user_authorized=True,
                wait_timeout_seconds=float(args.close_timeout),
            )
            if closed_pids:
                print(f"[OK] Gracefully closed pre-existing Capture PID(s): {closed_pids}", flush=True)
            else:
                print("[OK] No pre-existing Capture process found.", flush=True)
        startup = CaptureStartupCoordinator(
            adapter,
            config,
            inspector=inspector,
            process_discovery_timeout_seconds=30.0,
        )
        print("[1/4] Starting OrCAD Capture and verifying READY handshake...", flush=True)
        start_res = startup.start(session, user_authorized=True, manifest_path=manifest_path)
        print(
            f"[OK] Capture READY (pid={start_res.pid}, ver={start_res.capture_version}, "
            f"tcl={start_res.tcl_version}, hook_removed={start_res.hook_cleanup_completed})",
            flush=True,
        )

        queue = CaptureTclQueue(adapter, session, config, manifest_path, inspector=inspector)
        design = CaptureDesignCoordinator(adapter, queue, session, manifest_path)
        print(f"[2/4] Opening OPJ: {resolved['opj_path']}", flush=True)
        open_res = design.open_project(resolved["opj_path"], user_authorized=True, timeout_seconds=120.0)
        print(f"[OK] Active design: {open_res.active_design_name}", flush=True)

        pages_label = (
            f" (page_name={args.page_name})"
            if args.page_name
            else (f" (pages={args.pages})" if args.pages else "")
        )
        print(
            f"[3/4] Exporting PDF via '{args.ps_driver}' + Ghostscript{pages_label} -> "
            f"{resolved['out_dir']}\\{resolved['pdf_name']}",
            flush=True,
        )
        exporter = CapturePdfExporter(adapter, queue, session)
        defer_pull = bool(args.local_out) or bool(args.artifact_local_root_id)
        pdf_res = exporter.export_active_design(
            out_dir=resolved["out_dir"],
            pdf_name=resolved["pdf_name"],
            gs_exe=args.gs,
            ps_driver=args.ps_driver,
            overwrite=bool(args.overwrite),
            pages=args.pages,
            page_name=args.page_name,
            fast_visual=bool(args.fast_visual),
            user_authorized=True,
            timeout_seconds=float(args.export_timeout),
            local_output_path=None if defer_pull else args.local_out,
            local_overwrite=bool(args.local_overwrite),
        )
        print(f"[OK] Remote PDF: {pdf_res.pdf_path} ({pdf_res.pdf_size} bytes)", flush=True)
        if defer_pull:
            should_use_fast = bool(args.artifact_local_root_id) or (
                pdf_res.pdf_size >= FAST_TRANSFER_THRESHOLD_BYTES
            )
            fast_res = None
            if should_use_fast:
                effective_root_id = args.artifact_local_root_id or DEFAULT_ARTIFACT_LOCAL_ROOT_ID
                is_default_root = effective_root_id == DEFAULT_ARTIFACT_LOCAL_ROOT_ID and not args.artifact_local_root_id
                local_rel = args.artifact_local_relative_path or (
                    f"{uuid.uuid4().hex[:8]}_{Path(args.local_out).name}"
                    if (is_default_root and args.local_out)
                    else (Path(args.local_out).name if args.local_out else resolved["pdf_name"])
                )
                print(
                    f"[INFO] Size {pdf_res.pdf_size} bytes >= {FAST_TRANSFER_THRESHOLD_BYTES}; "
                    f"using Artifact-RFS fast download ({effective_root_id})...",
                    flush=True,
                )
                download_timeout = max(
                    600.0,
                    float(args.export_timeout),
                    float(pdf_res.pdf_size) / 6000.0,
                )
                fast_res = try_artifact_download_pdf(
                    provider,
                    workspace_root=resolved["workspace_root"],
                    workspace_id=ws_id,
                    remote_pdf_path=pdf_res.pdf_path,
                    local_root_id=effective_root_id,
                    local_relative_path=local_rel,
                    overwrite=True if is_default_root else bool(args.local_overwrite),
                    timeout_seconds=download_timeout,
                )
                if fast_res is not None:
                    if is_default_root and args.local_out:
                        staged_path = default_artifact_download_dir() / local_rel
                        dest_path = Path(args.local_out)
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        if dest_path.exists() and not args.local_overwrite:
                            raise FileExistsError(f"Local output already exists: {dest_path}")
                        shutil.move(str(staged_path), str(dest_path))
                        print(
                            f"[OK] Pulled to Host A via Artifact-RFS: {dest_path} "
                            f"(size={fast_res.get('size_bytes')}, sha256={fast_res.get('sha256')}, "
                            f"elapsed={fast_res.get('elapsed_seconds')}s)",
                            flush=True,
                        )
                    else:
                        print(
                            f"[OK] Pulled via Artifact-RFS: root={fast_res.get('local_root_id')} "
                            f"rel={fast_res.get('local_relative_path')} size={fast_res.get('size_bytes')} "
                            f"sha256={fast_res.get('sha256')} elapsed={fast_res.get('elapsed_seconds')}s",
                            flush=True,
                        )
            if fast_res is None and args.local_out:
                if should_use_fast:
                    print("[INFO] Artifact-RFS unavailable; falling back to chunked workspace_read...", flush=True)
                else:
                    print(
                        f"[INFO] Size {pdf_res.pdf_size} bytes < {FAST_TRANSFER_THRESHOLD_BYTES}; "
                        "using chunked workspace_read...",
                        flush=True,
                    )
                pull_res = pull_remote_file(
                    adapter,
                    remote_path=pdf_res.pdf_path,
                    local_path=args.local_out,
                    overwrite=bool(args.local_overwrite),
                )
                print(
                    f"[OK] Pulled to Host A: {pull_res.local_path} "
                    f"(size={pull_res.size}, sha256={pull_res.sha256}, chunks={pull_res.chunk_count})",
                    flush=True,
                )
        elif pdf_res.local_path:
            print(f"[OK] Pulled to Host A: {pdf_res.local_path} (sha256={pdf_res.local_sha256})", flush=True)
        return 0
    finally:
        if (
            not args.keep_open
            and not exited
            and session is not None
            and session.state.value == "ready"
            and queue is not None
            and inspector is not None
        ):
            try:
                print("[4/4] Running two-phase authorized graceful Exit...", flush=True)
                exit_coord = CaptureExitCoordinator(queue, inspector, session, manifest_path)
                exit_coord.prepare_exit(user_authorized=True)
                ev = exit_coord.request_exit(
                    user_authorized=True,
                    design_saved_or_no_changes_confirmed=True,
                    timeout_seconds=60.0,
                    delay_ms=1000,
                )
                exited = True
                print(
                    f"[OK] Capture exited cleanly (pid={ev.pid}, absent={ev.process_absent})",
                    flush=True,
                )
            except Exception as exc:
                print(f"[WARN] Graceful Exit did not complete cleanly: {exc}", file=sys.stderr, flush=True)
        for label, wid in reversed(opened_workspaces):
            try:
                cr = close_workspace_with_backoff(provider, wid, label)
                if not cr.success:
                    print(f"[WARN] close_workspace({label}) returned ok={cr.success}", file=sys.stderr, flush=True)
            except Exception as exc:
                print(f"[WARN] close_workspace({label}) failed: {exc}", file=sys.stderr, flush=True)
        provider.close()


if __name__ == "__main__":
    raise SystemExit(main())
