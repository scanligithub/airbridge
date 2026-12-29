# -*- coding: utf-8 -*-
"""Manifest-based Warm Session reuse for OrCAD Capture 17.2.

Eliminates repeated ~70-80s Capture cold-start and graceful-exit cycles across
multi-step brownfield workflows (``recon-dsn``, ``edit-props``, PDF export)
without any background daemon or TCP socket.

Safety guarantees:
  - Strictly validates full process identity (PID + executable path + process
    start timestamp + file version) via ``assess_capture_processes()``.
  - Refuses to attach to unowned, ambiguous, missing, or non-READY sessions.
  - Short-lived MCP Workspaces are closed after every command so Host B stays
    at ``active_count == 0`` between CLI calls.
  - Never force-kills Capture; closing requires explicit ``session-close --authorize``.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

from capture_process import (
    CaptureProcessAssessment,
    CaptureProcessDisposition,
    CaptureProcessInspector,
    assess_capture_processes,
)
from capture_session import (
    CaptureConfig,
    CaptureSession,
    SessionManifest,
    SessionState,
)


class WarmSessionError(RuntimeError):
    """Raised when a persisted Warm Session cannot be safely attached."""


def default_warm_manifest_path() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    return base / "AirBridgeSkills" / "Capture" / "warm_session.json"


def build_config_from_manifest(
    manifest: SessionManifest,
    *,
    workspace_root: str = r"E:\_airbridge_temp",
    shell_timeout_seconds: int = 60,
    bridge_ready_timeout_seconds: int = 90,
    poll_interval_seconds: float = 2.5,
) -> CaptureConfig:
    import ntpath

    ws_clean = workspace_root.rstrip("\\/")
    remote_root = ws_clean + r"\capture_sessions"
    raw_dir = str(manifest.remote_session_dir or "").strip()
    if raw_dir:
        parent = ntpath.dirname(raw_dir.replace("/", "\\").rstrip("\\"))
        if parent:
            remote_root = parent
    return CaptureConfig(
        capture_exe_path=manifest.capture_exe_path,
        cap_autoload_dir=manifest.cap_autoload_dir,
        expected_capture_version=manifest.expected_capture_version,
        expected_tcl_version=manifest.expected_tcl_version or "8.6.0",
        remote_session_root=remote_root,
        shell_timeout_seconds=int(shell_timeout_seconds),
        bridge_ready_timeout_seconds=int(bridge_ready_timeout_seconds),
        poll_interval_seconds=float(poll_interval_seconds),
    )


def load_and_verify_warm_session(
    manifest_path: str | Path,
    inspector: CaptureProcessInspector,
    *,
    workspace_root: str = r"E:\_airbridge_temp",
    require_ready: bool = True,
) -> tuple[CaptureSession, CaptureConfig, SessionManifest, CaptureProcessAssessment]:
    """Load a persisted SessionManifest and prove the owned Capture PID is alive."""
    path = Path(manifest_path)
    if not path.is_file():
        raise WarmSessionError(
            f"Warm session manifest not found: {path}. Run 'design_cli.py session-open --authorize' first."
        )
    manifest = SessionManifest.load(path)
    if require_ready and manifest.state != SessionState.READY.value:
        raise WarmSessionError(
            f"Warm session manifest is not READY (state={manifest.state!r}, pid={manifest.pid}). "
            "Close or reconcile it before opening a new warm session."
        )
    candidates = inspector.inspect()
    assessment = assess_capture_processes(candidates, manifest)
    if require_ready and assessment.disposition is not CaptureProcessDisposition.OWNED_INSTANCE:
        raise WarmSessionError(
            f"Warm session identity check failed ({assessment.disposition.value}): "
            f"{assessment.detail or 'process does not match manifest'}"
        )
    config = build_config_from_manifest(manifest, workspace_root=workspace_root)
    session = CaptureSession(manifest, config)
    return session, config, manifest, assessment


def inspect_warm_session_status(
    manifest_path: str | Path,
    inspector: CaptureProcessInspector,
) -> dict[str, Any]:
    """Read-only status check for a persisted Warm Session manifest."""
    path = Path(manifest_path)
    if not path.is_file():
        return {
            "ok": False,
            "manifest_path": str(path),
            "exists": False,
            "alive": False,
            "identity_match": False,
            "state": "missing",
            "pid": None,
            "disposition": "manifest_missing",
            "detail": "Warm session manifest does not exist.",
        }
    manifest = SessionManifest.load(path)
    candidates = inspector.inspect()
    assessment = assess_capture_processes(candidates, manifest)
    is_owned = assessment.disposition is CaptureProcessDisposition.OWNED_INSTANCE
    return {
        "ok": is_owned and manifest.state == SessionState.READY.value,
        "manifest_path": str(path),
        "exists": True,
        "alive": bool(candidates),
        "identity_match": is_owned,
        "state": manifest.state,
        "session_id": manifest.session_id,
        "pid": manifest.pid,
        "capture_version": manifest.expected_capture_version,
        "remote_session_dir": manifest.remote_session_dir,
        "disposition": assessment.disposition.value,
        "detail": assessment.detail or "",
    }
