# -*- coding: utf-8 -*-
"""Tests for Manifest-based Warm Session reuse (zero-daemon, triple-identity verified)."""
from __future__ import annotations

import io
import json
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skill" / "orcad-capture" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from capture_process import CaptureProcessCandidate  # noqa: E402
from capture_session import CaptureConfig, SessionManifest, SessionState  # noqa: E402
from capture_warm_session import (  # noqa: E402
    WarmSessionError,
    inspect_warm_session_status,
    load_and_verify_warm_session,
)
import design_cli  # noqa: E402


def _make_manifest_file(
    directory: Path,
    *,
    state: str = SessionState.READY.value,
    pid: int = 4242,
    exe: str = r"D:\Cadence\SPB_17.2\tools\bin\capture.exe",
    started: str = "2026-12-29T08:00:00Z",
    ver: str = "17.2-2016",
) -> Path:
    cfg = CaptureConfig(
        capture_exe_path=exe,
        cap_autoload_dir=r"D:\Cadence\SPB_17.2\tools\capture\tclscripts\capAutoLoad",
        expected_capture_version=ver,
        expected_tcl_version="8.6.0",
        remote_session_root=r"E:\_airbridge_temp\capture_sessions",
    )
    m = SessionManifest.create(cfg)
    m.state = state
    m.pid = pid
    m.process_started_at_utc = started
    m.remote_session_dir = rf"E:\_airbridge_temp\capture_sessions\{m.session_id}"
    path = directory / "warm.json"
    m.save(path)
    return path


class _FakeInspector:
    def __init__(self, candidates):
        self._candidates = tuple(candidates)

    def inspect(self):
        return self._candidates


class CaptureWarmSessionTests(TestCase):
    def test_load_verify_owned_vs_absent_mismatch_and_non_ready(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Missing manifest
            with self.assertRaises(WarmSessionError):
                load_and_verify_warm_session(root / "nope.json", _FakeInspector([]))

            # Non-READY state
            m_bad = _make_manifest_file(root, state=SessionState.ABSENT.value)
            with self.assertRaises(WarmSessionError):
                load_and_verify_warm_session(m_bad, _FakeInspector([]))

            # READY + exact triple-identity match
            m_ok = _make_manifest_file(root)
            cand_ok = CaptureProcessCandidate(
                pid=4242,
                executable_path=r"d:\cadence\spb_17.2\tools\bin\capture.exe",
                started_at_utc="2026-12-29T08:00:00Z",
                file_version="17.2-2016",
                process_name="capture.exe",
            )
            sess, cfg, loaded, _ = load_and_verify_warm_session(m_ok, _FakeInspector([cand_ok]))
            self.assertEqual(sess.state, SessionState.READY)
            self.assertEqual(loaded.pid, 4242)
            self.assertEqual(cfg.remote_session_root, r"E:\_airbridge_temp\capture_sessions")

            # PID absent -> fail closed
            with self.assertRaises(WarmSessionError):
                load_and_verify_warm_session(m_ok, _FakeInspector([]))

            # Reused PID (different start time) -> fail closed
            cand_reused = CaptureProcessCandidate(
                pid=4242,
                executable_path=r"D:\Cadence\SPB_17.2\tools\bin\capture.exe",
                started_at_utc="2026-12-29T09:00:00Z",
                file_version="17.2-2016",
                process_name="capture.exe",
            )
            with self.assertRaises(WarmSessionError):
                load_and_verify_warm_session(m_ok, _FakeInspector([cand_reused]))

            # Read-only status reports cleanly for missing / matched / absent
            st_miss = inspect_warm_session_status(root / "nope.json", _FakeInspector([]))
            self.assertFalse(st_miss["ok"])
            self.assertEqual(st_miss["disposition"], "manifest_missing")

            st_ok = inspect_warm_session_status(m_ok, _FakeInspector([cand_ok]))
            self.assertTrue(st_ok["ok"])
            self.assertTrue(st_ok["identity_match"])
            self.assertEqual(st_ok["pid"], 4242)

            st_abs = inspect_warm_session_status(m_ok, _FakeInspector([]))
            self.assertFalse(st_abs["ok"])
            self.assertFalse(st_abs["alive"])

    def test_cli_warm_session_gates_and_reuse_skips_startup_and_exit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            m_path = _make_manifest_file(root)
            out_json = root / "recon.json"

            # Auth gates for session-open and session-close
            self.assertEqual(design_cli.main(["session-open", "--out-manifest", str(m_path)]), 1)
            self.assertEqual(design_cli.main(["session-close", "--session-manifest", str(m_path)]), 1)

            # recon-dsn with --session-manifest attaches to warm session, skips startup, keeps Capture open
            from capture_dbo_inspect import CaptureDboInspectResult, StagedDsnCopy
            cfg = CaptureConfig(
                capture_exe_path=r"D:\Cadence\SPB_17.2\tools\bin\capture.exe",
                cap_autoload_dir=r"D:\Cadence\SPB_17.2\tools\capture\tclscripts\capAutoLoad",
                expected_capture_version="17.2-2016",
                remote_session_root=r"E:\_airbridge_temp\capture_sessions",
            )
            fake_sess = SimpleNamespace(
                manifest=SessionManifest.load(m_path),
                config=cfg,
                state=SessionState.READY,
            )
            staged = StagedDsnCopy(
                src_dsn=r"E:\RK3588\a.dsn",
                staged_dsn=r"E:\_airbridge_temp\recon\a.dsn",
                staging_root=r"E:\_airbridge_temp\recon",
                src_size=10,
                staged_size=10,
                src_sha256="a" * 64,
                staged_sha256="a" * 64,
                original_dir=r"E:\RK3588",
                original_lcks_before=(),
            )
            insp_res = CaptureDboInspectResult(
                request_id="r1", schema_version=2, ok=True, mode="recon",
                dst=r"E:\_airbridge_temp\recon\out.json", dst_size=20,
                staging_assert_ok=True, is_modified_before=0, is_modified_after=0,
                error="", page_count=1, part_count=2, pin_count=4, wire_count=3,
            )
            buf = io.StringIO()
            with (
                mock.patch("design_cli._attach_warm_runtime", return_value=(object(), [("E:\\_airbridge_temp", "ws1")], object(), cfg, fake_sess, m_path, object())),
                mock.patch("design_cli.stage_dsn_copy", return_value=staged),
                mock.patch("design_cli.CaptureStartupCoordinator") as m_start,
                mock.patch("design_cli.CaptureTclQueue"),
                mock.patch("design_cli.inspect_capture_dialogs", return_value=SimpleNamespace(has_modal_dialog=False, to_dict=lambda: {"dialogs": []})),
                mock.patch("design_cli.CaptureDboInspectCoordinator") as m_coord,
                mock.patch("design_cli._pull_file_smart", return_value={"method": "workspace_read"}),
                mock.patch("design_cli.check_lck_delta", return_value={"ok": True, "original_dir": r"E:\RK3588", "before": [], "after": [], "new_lcks": []}),
                mock.patch("design_cli._cleanup_session") as m_clean,
                redirect_stdout(buf),
            ):
                m_coord.return_value.inspect_dsn.return_value = insp_res
                rc = design_cli.main([
                    "recon-dsn",
                    "--dsn", r"E:\RK3588\a.dsn",
                    "--staging-dir", r"E:\_airbridge_temp\recon",
                    "--out-json", str(out_json),
                    "--session-manifest", str(m_path),
                    "--authorize",
                ])
            self.assertEqual(rc, 0)
            m_start.assert_not_called()
            self.assertTrue(m_clean.call_args.kwargs["keep_open"])
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["reused_warm_session"])
