#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""One-command CLI for the Phase 0 OrCAD Capture capability probe.

Reuses ``export_pdf_cli`` transport/EXE discovery and graceful-close helpers.
Never modifies the target OPJ/DSN; in ``full`` mode, ``XMATIC_*`` outputs are
written strictly under ``<workspace-root>\\probe_out\\<job_id>``.

Example:
    python probe_capabilities_cli.py --opj "E:\\_airbridge_temp\\demo.opj" ^
        --mode full --out-json "probe_report.json" --authorize
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path, PureWindowsPath
from typing import Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent
_SKILLS_ROOT = _SCRIPTS_DIR.parent.parent
for _p in (str(_SKILLS_ROOT), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from capture_design import CaptureDesignCoordinator  # noqa: E402
from capture_exit import CaptureExitCoordinator  # noqa: E402
from capture_probe import CaptureCapabilityProber, validate_probe_inputs  # noqa: E402
from capture_process import CaptureProcessInspector  # noqa: E402
from capture_requests import CaptureTclQueue  # noqa: E402
from capture_session import CaptureConfig, CaptureSession, SessionManifest  # noqa: E402
from capture_startup import CaptureStartupCoordinator  # noqa: E402
from export_pdf_cli import (  # noqa: E402
    DEFAULT_AGENT_ID,
    DEFAULT_CAP_AUTOLOAD,
    DEFAULT_CAPTURE_EXE,
    DEFAULT_CAPTURE_VERSION,
    DEFAULT_WORKSPACE_ROOT,
    gracefully_close_existing_capture,
    resolve_airbridge_exe,
)
from transport import AirBridgeProvider  # noqa: E402
from transport_client import TransportClientAdapter  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Phase 0 OrCAD Capture schematic-design capability probe on Host B."
    )
    parser.add_argument("--opj", required=True, help="Absolute Host-B .opj path (opened read-only)")
    parser.add_argument(
        "--mode",
        choices=("readonly", "full"),
        default="readonly",
        help="readonly: Dbo/registered commands/resources only; full: also runs copy-on-write XMATIC XML round-trip",
    )
    parser.add_argument(
        "--olb",
        default=None,
        help="Optional absolute Host-B .olb path to also test XMATIC_OLB2XML in full mode",
    )
    parser.add_argument(
        "--out-dir",
        default=None,
        help="Optional Host-B output directory for full-mode round-trip files (defaults to <workspace-root>\\probe_out\\<job>)",
    )
    parser.add_argument(
        "--out-json",
        default=None,
        help="Optional Host-A path to save the complete JSON probe report",
    )
    parser.add_argument("--workspace-root", default=DEFAULT_WORKSPACE_ROOT)
    parser.add_argument("--session-root", default=None)
    parser.add_argument("--airbridge-exe", default=None)
    parser.add_argument("--agent-id", default=os.environ.get("AIRBRIDGE_AGENT_ID", DEFAULT_AGENT_ID))
    parser.add_argument("--capture-exe", default=os.environ.get("AIRBRIDGE_CAPTURE_EXE", DEFAULT_CAPTURE_EXE))
    parser.add_argument(
        "--cap-autoload-dir",
        default=os.environ.get("AIRBRIDGE_CAPTURE_AUTOLOAD_DIR", DEFAULT_CAP_AUTOLOAD),
    )
    parser.add_argument(
        "--capture-version",
        default=os.environ.get("AIRBRIDGE_CAPTURE_VERSION", DEFAULT_CAPTURE_VERSION),
    )
    parser.add_argument("--manifest-dir", default=None)
    parser.add_argument("--probe-timeout", type=float, default=180.0)
    parser.add_argument("--close-existing", action="store_true")
    parser.add_argument("--close-timeout", type=float, default=20.0)
    parser.add_argument("--keep-open", action="store_true")
    parser.add_argument("--authorize", action="store_true")
    return parser


def resolve_probe_defaults(args: argparse.Namespace) -> dict[str, str]:
    ws_root = str(args.workspace_root).strip()
    opj_path = str(args.opj).strip()
    if not PureWindowsPath(opj_path).is_absolute() or PureWindowsPath(opj_path).suffix.lower() != ".opj":
        raise ValueError("--opj must be an absolute Host-B .opj path")
    if not PureWindowsPath(ws_root).is_absolute():
        raise ValueError("--workspace-root must be an absolute Host-B directory path")
    job_id = uuid.uuid4().hex[:8]
    out_dir = (
        str(args.out_dir).strip()
        if args.out_dir
        else (str(PureWindowsPath(ws_root) / "probe_out" / job_id) if args.mode == "full" else "")
    )
    session_root = (
        str(args.session_root).strip()
        if args.session_root
        else str(PureWindowsPath(ws_root) / "capture_sessions")
    )
    validate_probe_inputs(args.mode, out_dir or None, args.olb)
    return {
        "workspace_root": ws_root,
        "opj_path": opj_path,
        "out_dir": out_dir,
        "session_root": session_root,
        "olb_path": str(args.olb).strip() if args.olb else "",
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.authorize:
        print(
            "Refused: pass --authorize to explicitly authorize launching Capture, "
            "opening the OPJ read-only, running the Phase 0 capability probe, and exiting when done.",
            file=sys.stderr,
        )
        return 2

    resolved = resolve_probe_defaults(args)
    default_manifest_dir = (
        Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
        / "AirBridgeSkills"
        / "Capture"
        / "manifests"
    )
    manifest_dir = Path(args.manifest_dir) if args.manifest_dir else default_manifest_dir
    manifest_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = manifest_dir / f"capture_probe_{uuid.uuid4().hex[:8]}.json"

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
            raise RuntimeError(
                f"Cannot open Host-B workspace {resolved['workspace_root']}: {r_ws.error_detail or r_ws.reason}"
            )
        ws_id = r_ws.result["workspace_id"]
        opened_workspaces.append((resolved["workspace_root"], ws_id))

        r_hook = provider.open_workspace(args.cap_autoload_dir, str(uuid.uuid4()), mode="rw")
        if not r_hook.success or not r_hook.result or "workspace_id" not in r_hook.result:
            raise RuntimeError(
                f"Cannot open capAutoLoad workspace {args.cap_autoload_dir}: {r_hook.error_detail or r_hook.reason}"
            )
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
            f"tcl={start_res.tcl_version})",
            flush=True,
        )

        queue = CaptureTclQueue(adapter, session, config, manifest_path, inspector=inspector)
        design = CaptureDesignCoordinator(adapter, queue, session, manifest_path)
        print(f"[2/4] Opening OPJ (read-only): {resolved['opj_path']}", flush=True)
        open_res = design.open_project(resolved["opj_path"], user_authorized=True, timeout_seconds=120.0)
        print(f"[OK] Active design: {open_res.active_design_name}", flush=True)

        print(f"[3/4] Running Phase 0 capability probe (mode={args.mode})...", flush=True)
        prober = CaptureCapabilityProber(queue, session)
        report = prober.run(
            mode=args.mode,
            out_dir=resolved["out_dir"] or None,
            olb_path=resolved["olb_path"] or None,
            user_authorized=True,
            timeout_seconds=float(args.probe_timeout),
        )
        summary = report.summary()
        print(f"[OK] Probe complete: {json.dumps(summary, ensure_ascii=False)}", flush=True)
        if args.out_json:
            out_path = Path(args.out_json)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                json.dumps(
                    {
                        "request_id": report.request_id,
                        "summary": summary,
                        "report": report.raw_payload,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(f"[OK] Saved probe report: {out_path}", flush=True)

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
                cr = provider.close_workspace(wid, str(uuid.uuid4()))
                if not cr.success:
                    print(f"[WARN] close_workspace({label}) returned ok={cr.success}", file=sys.stderr, flush=True)
            except Exception as exc:
                print(f"[WARN] close_workspace({label}) failed: {exc}", file=sys.stderr, flush=True)
        provider.close()


if __name__ == "__main__":
    raise SystemExit(main())
