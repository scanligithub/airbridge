# -*- coding: utf-8 -*-
"""Unit and Tcl 8.6 tests for the migrated orcad-capture PDF export workflow."""
from __future__ import annotations

import json
import sys
import tempfile
import tkinter
from pathlib import Path
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_SCRIPTS = ROOT / "skill" / "orcad-capture" / "scripts"
SKILL_DIR = ROOT / "skill"
for p in (str(CAPTURE_SCRIPTS), str(SKILL_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from capture_pdf_export import (  # noqa: E402
    DEFAULT_TEMPLATE_PATH,
    CapturePdfExporter,
    CapturePdfExportError,
    CapturePdfOutcomeUnknown,
    parse_pdf_export_result,
    pull_remote_file,
    render_pdf_export_script,
    validate_export_inputs,
)
from airbridge_client import AirBridgeHTTPError  # noqa: E402
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclResult  # noqa: E402
from capture_session import (  # noqa: E402
    CaptureAuthorizationError,
    CaptureConfig,
    CaptureSession,
    CaptureStateTransitionError,
    SessionManifest,
    SessionState,
)
from transport import FakeProvider, OperationResponse  # noqa: E402
from transport_client import TransportClientAdapter  # noqa: E402


class _FakeQueue:
    def __init__(self, result: CaptureTclResult | Exception):
        self.result = result
        self.calls: list[dict] = []

    def execute(self, script: str, *, user_authorized: bool = False, timeout_seconds: float = 60.0):
        self.calls.append(
            {
                "script": script,
                "user_authorized": user_authorized,
                "timeout_seconds": timeout_seconds,
            }
        )
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _SequencedFakeProvider(FakeProvider):
    """FakeProvider that answers shell_execute from a queue of JSON payloads."""

    def __init__(self, roots, shell_payloads):
        super().__init__(roots=roots)
        self._shell_payloads = list(shell_payloads)
        self.shell_commands: list[str] = []

    def shell_execute(self, command, options, request_id):
        self.shell_commands.append(command)
        if not self._shell_payloads:
            raise AssertionError("unexpected shell_execute call: " + command)
        payload = self._shell_payloads.pop(0)
        return OperationResponse.completed(
            request_id,
            True,
            {
                "success": True,
                "exit_code": 0,
                "stdout": json.dumps(payload),
                "stderr": "",
            },
        )


def _make_ready_session(session_dir: str) -> CaptureSession:
    config = CaptureConfig(
        api_base_url="http://127.0.0.1:8888",
        remote_session_root=r"D:\airbridge_capture_sessions",
        shell_timeout_seconds=30,
    )
    manifest = SessionManifest.create(config)
    manifest.state = SessionState.READY.value
    manifest.remote_session_dir = session_dir
    return CaptureSession(manifest, config)


class CapturePdfExportTests(TestCase):
    def test_validate_export_inputs_rejects_bad_values(self):
        out_dir, pdf_name, gs_exe, ps_driver = validate_export_inputs(
            r"E:\设计输出", "board.pdf", r"C:\Program Files\gs\bin\gswin64c.exe", "OrCADPS_17.2"
        )
        self.assertEqual(out_dir, r"E:\设计输出")
        self.assertEqual(pdf_name, "board.pdf")
        self.assertEqual(gs_exe, r"C:\Program Files\gs\bin\gswin64c.exe")
        self.assertEqual(ps_driver, "OrCADPS_17.2")

        for args in (
            (r"relative\dir", "a.pdf", r"C:\gs\gswin64c.exe", "OrCADPS_17.2"),
            (r"E:\out", "../a.pdf", r"C:\gs\gswin64c.exe", "OrCADPS_17.2"),
            (r"E:\out", "a.txt", r"C:\gs\gswin64c.exe", "OrCADPS_17.2"),
            (r"E:\out", ".pdf", r"C:\gs\gswin64c.exe", "OrCADPS_17.2"),
            (r"E:\out", "a.pdf", r"C:\gs\gs.cmd", "OrCADPS_17.2"),
            (r"E:\out", "a.pdf", r"relative\gswin64c.exe", "OrCADPS_17.2"),
            (r"E:\out", "a.pdf", r"C:\gs\gswin64c.exe", "OrCADPS\n17.2"),
        ):
            with self.assertRaises(ValueError):
                validate_export_inputs(*args)

    def test_authorization_and_ready_state_gates_have_no_side_effects(self):
        provider = _SequencedFakeProvider(["ws-cap"], [])
        try:
            adapter = TransportClientAdapter(provider, {r"D:\airbridge_capture_sessions": "ws-cap"})
            session = _make_ready_session(r"D:\airbridge_capture_sessions\s1")
            queue = _FakeQueue(CaptureTclResult("11111111-1111-4111-8111-111111111111", "0" * 64, True, "", ""))
            exporter = CapturePdfExporter(adapter, queue, session)

            with self.assertRaises(CaptureAuthorizationError):
                exporter.export_active_design(
                    out_dir=r"E:\out",
                    pdf_name="demo.pdf",
                    gs_exe=r"C:\Program Files\gs\bin\gswin64c.exe",
                    user_authorized=False,
                )
            self.assertEqual(provider.shell_commands, [])
            self.assertEqual(queue.calls, [])

            session.manifest.state = SessionState.ABSENT.value
            with self.assertRaises(CaptureStateTransitionError):
                exporter.export_active_design(
                    out_dir=r"E:\out",
                    pdf_name="demo.pdf",
                    gs_exe=r"C:\Program Files\gs\bin\gswin64c.exe",
                    user_authorized=True,
                )
            self.assertEqual(provider.shell_commands, [])
            self.assertEqual(queue.calls, [])
        finally:
            provider.close()

    def test_overwrite_guard_blocks_before_writing_sidecar_or_submitting_tcl(self):
        provider = _SequencedFakeProvider(
            ["ws-cap"],
            [
                {"exists": True, "is_dir": False, "path": r"C:\Program Files\gs\bin\gswin64c.exe", "length": 1234},
                {"exists": True, "is_dir": False, "path": r"E:\out\demo.pdf", "length": 512},
            ],
        )
        try:
            adapter = TransportClientAdapter(provider, {r"D:\airbridge_capture_sessions": "ws-cap"})
            session = _make_ready_session(r"D:\airbridge_capture_sessions\s1")
            queue = _FakeQueue(CaptureTclResult("11111111-1111-4111-8111-111111111111", "0" * 64, True, "", ""))
            exporter = CapturePdfExporter(adapter, queue, session)

            with self.assertRaises(CapturePdfExportError) as ctx:
                exporter.export_active_design(
                    out_dir=r"E:\out",
                    pdf_name="demo.pdf",
                    gs_exe=r"C:\Program Files\gs\bin\gswin64c.exe",
                    overwrite=False,
                    user_authorized=True,
                )
            self.assertIn("already exists", str(ctx.exception))
            self.assertEqual(queue.calls, [])
        finally:
            provider.close()

    def test_export_roundtrip_over_transport_adapter_and_fake_provider(self):
        pdf_path = r"E:\设计输出\demo.pdf"
        gs_exe = r"C:\Program Files\gs\bin\gswin64c.exe"
        session_dir = r"D:\airbridge_capture_sessions\s1"
        job_id = "a" * 32
        provider = _SequencedFakeProvider(
            ["ws-cap"],
            [
                {"exists": True, "is_dir": False, "path": gs_exe, "length": 100000},
                {"exists": False, "path": pdf_path},
                {"exists": True, "is_dir": False, "path": pdf_path, "length": 4096},
            ],
        )
        try:
            adapter = TransportClientAdapter(provider, {r"D:\airbridge_capture_sessions": "ws-cap"})
            session = _make_ready_session(session_dir)
            tcl_summary = "\n".join(
                [
                    "STATUS=OK",
                    "PDF_PATH=" + pdf_path.replace("\\", "/"),
                    "PDF_SIZE=4096",
                    "MESSAGE=PDF export and Ghostscript validation completed.",
                ]
            )
            queue = _FakeQueue(
                CaptureTclResult(
                    "22222222-2222-4222-8222-222222222222",
                    "b" * 64,
                    True,
                    tcl_summary,
                    "",
                )
            )
            exporter = CapturePdfExporter(adapter, queue, session)
            result = exporter.export_active_design(
                out_dir=r"E:\设计输出",
                pdf_name="demo.pdf",
                gs_exe=gs_exe,
                overwrite=False,
                user_authorized=True,
                job_id=job_id,
            )

            self.assertEqual(result.pdf_path, pdf_path)
            self.assertEqual(result.pdf_size, 4096)
            self.assertEqual(result.job_id, job_id)
            self.assertEqual(len(queue.calls), 1)
            self.assertTrue(queue.calls[0]["user_authorized"])
            # Config sidecar must be removed after success.
            sidecar_stat = adapter.filesystem(
                "stat",
                {"path": session_dir + r"\pdf_export\config_" + job_id + ".txt"},
            )
            self.assertFalse(sidecar_stat.get("exists"))
            # Ensure no legacy APIs or lifecycle calls appear in executable Tcl lines.
            submitted_code = "\n".join(
                line for line in queue.calls[0]["script"].splitlines()
                if not line.lstrip().startswith("#")
            )
            self.assertNotIn("is_dbo_null", submitted_code)
            self.assertNotIn("ab_open_dsn", submitted_code)
            self.assertNotIn("ab_save_and_close", submitted_code)
            self.assertNotIn("/api/v1/eda/", submitted_code)
        finally:
            provider.close()

    def test_unknown_tcl_outcome_propagates_without_retry(self):
        provider = _SequencedFakeProvider(
            ["ws-cap"],
            [
                {"exists": True, "is_dir": False, "path": r"C:\Program Files\gs\bin\gswin64c.exe", "length": 1000},
                {"exists": False, "path": r"E:\out\demo.pdf"},
            ],
        )
        try:
            adapter = TransportClientAdapter(provider, {r"D:\airbridge_capture_sessions": "ws-cap"})
            session = _make_ready_session(r"D:\airbridge_capture_sessions\s1")
            queue = _FakeQueue(CaptureTclOutcomeUnknown("lost", "33333333-3333-4333-8333-333333333333"))
            exporter = CapturePdfExporter(adapter, queue, session)

            with self.assertRaises(CapturePdfOutcomeUnknown) as ctx:
                exporter.export_active_design(
                    out_dir=r"E:\out",
                    pdf_name="demo.pdf",
                    gs_exe=r"C:\Program Files\gs\bin\gswin64c.exe",
                    user_authorized=True,
                )
            self.assertEqual(ctx.exception.request_id, "33333333-3333-4333-8333-333333333333")
            self.assertEqual(len(queue.calls), 1)
        finally:
            provider.close()

    def _run_template_in_tcl(
        self,
        *,
        out_dir: Path,
        pdf_name: str,
        config_lines: list[str],
        active_design_value: str = "DESIGN_PTR_1",
        pdf_bytes: bytes = b"%PDF-1.4\nhello",
        create_pdf: bool = True,
        existing_pdf_bytes: bytes | None = None,
    ) -> tuple[dict[str, str], str]:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            config_file = tmp_path / "config.txt"
            result_file = tmp_path / "result.txt"
            gs_fake = tmp_path / "gswin64c.exe"
            gs_fake.write_bytes(b"MZ")
            config_file.write_text("\n".join(config_lines), encoding="utf-8")
            if existing_pdf_bytes is not None:
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / pdf_name).write_bytes(existing_pdf_bytes)

            template_text = DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8")
            script = render_pdf_export_script(template_text, str(config_file), str(result_file))

            tcl = tkinter.Tcl()
            tcl.eval(
                """
                set ::DboSession_s_pDboSession SESSION_1
                proc DboSession {args} { return 0 }
                proc DboDesign {args} { return 0 }
                proc SESSION_1 {method args} {
                    if {$method eq "GetActiveDesign"} { return %s }
                    error "unexpected session method: $method"
                }
                proc package {subcmd args} {
                    if {$subcmd eq "require" && [lindex $args 0] eq "OrHandlerPDFExport"} { return "1.0" }
                    error "unexpected package call"
                }
                namespace eval ::OrHandlerPDFExport {}
                proc ::OrHandlerPDFExport::printPDF {cfg} {
                    set ::last_pdf_cfg $cfg
                    set out_dir %s
                    set pdf_name %s
                    set target [file join $out_dir $pdf_name]
                    if {%d} {
                        set fp [open $target wb]
                        fconfigure $fp -translation binary -encoding binary
                        puts -nonewline $fp [binary decode base64 %s]
                        close $fp
                    }
                    return 0
                }
                rename exec _orig_exec
                proc exec {args} { return "gs nullpage ok" }
                """
                % (
                    json.dumps(active_design_value),
                    json.dumps(str(out_dir).replace("\\", "/")),
                    json.dumps(pdf_name),
                    1 if create_pdf else 0,
                    __import__("base64").b64encode(pdf_bytes).decode("ascii"),
                )
            )
            # Replace fake gs path reference only in template execution via actual file.
            raw_return = tcl.eval(script)
            marker_text = result_file.read_text(encoding="utf-8") if result_file.exists() else ""
            return parse_pdf_export_result(raw_return), marker_text, tcl.eval("expr {[info exists ::last_pdf_cfg] ? $::last_pdf_cfg : {}}")

    def test_tcl_template_success_with_unicode_output_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "原理图输出"
            gs_fake = tmp_path / "gswin64c.exe"
            gs_fake.write_bytes(b"MZ")
            parsed, marker, captured_cfg = self._run_template_in_tcl(
                out_dir=out_dir,
                pdf_name="demo.pdf",
                config_lines=[
                    str(out_dir).replace("\\", "/"),
                    "demo.pdf",
                    str(gs_fake).replace("\\", "/"),
                    "OrCADPS_17.2",
                    "0",
                ],
            )
            self.assertEqual(parsed["STATUS"], "OK")
            self.assertEqual(int(parsed["PDF_SIZE"]), len(b"%PDF-1.4\nhello"))
            self.assertIn("STATUS=OK", marker)
            # Ensure variable references are NOT brace-quoted so capPdfUtil::printPdfFromPS expands them.
            self.assertIn("-sOutputFile=$::capPdfUtil::mPdfFilePath", captured_cfg)
            self.assertNotIn("{-sOutputFile=", captured_cfg)
            self.assertNotIn("{$::capPdfUtil::mPSFilePath}", captured_cfg)

    def test_tcl_template_rejects_overwrite_null_dbo_bad_signature_and_4line_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "out"
            gs_fake = tmp_path / "gswin64c.exe"
            gs_fake.write_bytes(b"MZ")
            base_cfg = [
                str(out_dir).replace("\\", "/"),
                "demo.pdf",
                str(gs_fake).replace("\\", "/"),
                "OrCADPS_17.2",
                "0",
            ]
            # Existing PDF + overwrite=0 must keep original file untouched.
            parsed, _, _ = self._run_template_in_tcl(
                out_dir=out_dir,
                pdf_name="demo.pdf",
                config_lines=base_cfg,
                existing_pdf_bytes=b"%PDF-keep",
            )
            self.assertEqual(parsed["STATUS"], "ERROR")
            self.assertEqual((out_dir / "demo.pdf").read_bytes(), b"%PDF-keep")

            # NULL Dbo handle (no legacy is_dbo_null helper needed).
            parsed_null, _, _ = self._run_template_in_tcl(
                out_dir=out_dir,
                pdf_name="null.pdf",
                config_lines=base_cfg[:1] + ["null.pdf"] + base_cfg[2:],
                active_design_value="NULL",
            )
            self.assertEqual(parsed_null["STATUS"], "ERROR")
            self.assertIn("active DboDesign", parsed_null["MESSAGE"])

            # Non-%PDF- header.
            parsed_sig, _, _ = self._run_template_in_tcl(
                out_dir=out_dir,
                pdf_name="bad.pdf",
                config_lines=base_cfg[:1] + ["bad.pdf"] + base_cfg[2:],
                pdf_bytes=b"NOTAPDF",
            )
            self.assertEqual(parsed_sig["STATUS"], "ERROR")
            self.assertIn("PDF signature", parsed_sig["MESSAGE"])

            # Legacy 4-line config sidecar rejected.
            parsed_cfg, _, _ = self._run_template_in_tcl(
                out_dir=out_dir,
                pdf_name="cfg.pdf",
                config_lines=base_cfg[:4],
            )
            self.assertEqual(parsed_cfg["STATUS"], "ERROR")
            self.assertIn("five lines", parsed_cfg["MESSAGE"])

    def test_pull_remote_file_chunks_retries_429_and_verifies_sha256(self):
        import base64
        import hashlib

        payload = b"%PDF-1.4\n" + (b"0123456789abcdef" * 3500)  # > 40 KiB
        sha = hashlib.sha256(payload).hexdigest()
        remote = r"E:\_airbridge_temp\pdf_out_gs\demo.pdf"
        seen_ids: list[tuple[str, str]] = []
        sleeps: list[float] = []
        injected_429 = {"done": False}

        class _ChunkClient:
            def filesystem(self, action, args):
                seen_ids.append((action, args["request_id"]))
                if action == "stat":
                    return {"success": True, "exists": True, "is_dir": False, "size": len(payload), "sha256": sha}
                if action == "read":
                    if not injected_429["done"]:
                        injected_429["done"] = True
                        raise AirBridgeHTTPError(
                            429,
                            {"error": {"code": "AGENT_RATE_LIMITED", "retry_after_seconds": 3}},
                        )
                    off = int(args["offset"])
                    length = int(args["max_preview_bytes"])
                    chunk = payload[off : off + length]
                    return {
                        "success": True,
                        "content": base64.b64encode(chunk).decode("ascii"),
                        "is_truncated": off + len(chunk) < len(payload),
                        "size": len(payload),
                    }
                raise AssertionError("unexpected action: " + action)

        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "nested" / "demo.pdf"
            res = pull_remote_file(
                _ChunkClient(),
                remote,
                dst,
                chunk_bytes=20000,
                sleep_fn=sleeps.append,
            )
            self.assertEqual(res.size, len(payload))
            self.assertEqual(res.sha256, sha)
            self.assertEqual(res.chunk_count, 3)
            self.assertEqual(dst.read_bytes(), payload)
            self.assertEqual(sleeps, [3.0])
            # The retried read after 429 MUST reuse the exact same request_id.
            read_ids = [rid for act, rid in seen_ids if act == "read"]
            self.assertEqual(read_ids[0], read_ids[1])

            # Overwrite=False must refuse to clobber existing local PDF.
            with self.assertRaises(CapturePdfExportError):
                pull_remote_file(_ChunkClient(), remote, dst, overwrite=False)

    def test_pull_remote_file_rejects_sha256_mismatch_and_cleans_part(self):
        import base64

        class _BadHashClient:
            def filesystem(self, action, args):
                if action == "stat":
                    return {"success": True, "exists": True, "is_dir": False, "size": 5, "sha256": "0" * 64}
                return {"success": True, "content": base64.b64encode(b"%PDF-").decode("ascii"), "size": 5}

        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "bad.pdf"
            with self.assertRaises(CapturePdfExportError) as ctx:
                pull_remote_file(_BadHashClient(), r"E:\_airbridge_temp\bad.pdf", dst)
            self.assertIn("SHA-256 mismatch", str(ctx.exception))
            self.assertFalse(dst.exists())
            self.assertEqual(list(Path(tmp).glob("*.part")), [])

    def test_export_pdf_cli_requires_authorize_and_resolves_defaults(self):
        import export_pdf_cli

        rc = export_pdf_cli.main(["--opj", r"E:\_airbridge_temp\demo.opj"])
        self.assertEqual(rc, 2)

        parser = export_pdf_cli.build_parser()
        args = parser.parse_args(
            ["--opj", r"E:\_airbridge_temp\demo.opj", "--local-out", r"D:\out\demo.pdf", "--authorize"]
        )
        resolved = export_pdf_cli.resolve_defaults(args)
        self.assertEqual(resolved["out_dir"], r"E:\_airbridge_temp\pdf_out_gs")
        self.assertEqual(resolved["pdf_name"], "demo.pdf")
        self.assertEqual(resolved["session_root"], r"E:\_airbridge_temp\capture_sessions")

        bad_args = parser.parse_args(["--opj", r"E:\_airbridge_temp\demo.dsn", "--authorize"])
        with self.assertRaises(ValueError):
            export_pdf_cli.resolve_defaults(bad_args)

    def test_gracefully_close_existing_capture_safety_and_behavior(self):
        from types import SimpleNamespace
        import export_pdf_cli

        class _Clock:
            def __init__(self):
                self.t = 0.0

            def monotonic(self):
                return self.t

            def sleep(self, dt):
                self.t += dt

        class _Inspector:
            def __init__(self, sequences):
                self.sequences = list(sequences)

            def inspect(self):
                return self.sequences.pop(0) if len(self.sequences) > 1 else self.sequences[0]

        class _Client:
            def __init__(self):
                self.commands: list[str] = []

            def shell_execute(self, command, **kwargs):
                self.commands.append(command)
                return {"state": "completed", "success": True, "result": {"exit_code": 0, "stdout": "WM_CLOSE_SENT"}}

        # Authorization gate.
        with self.assertRaises(CaptureAuthorizationError):
            export_pdf_cli.gracefully_close_existing_capture(
                _Client(), _Inspector([[]]), user_authorized=False
            )

        # No existing process -> zero close commands sent.
        c_empty = _Client()
        self.assertEqual(
            export_pdf_cli.gracefully_close_existing_capture(c_empty, _Inspector([[]]), user_authorized=True),
            [],
        )
        self.assertEqual(c_empty.commands, [])

        # Existing process exits gracefully -> sends CloseMainWindow (no Force / taskkill).
        c_ok = _Client()
        clock = _Clock()
        closed = export_pdf_cli.gracefully_close_existing_capture(
            c_ok,
            _Inspector([[SimpleNamespace(pid=3228)], []]),
            user_authorized=True,
            wait_timeout_seconds=10.0,
            sleep_fn=clock.sleep,
            monotonic_fn=clock.monotonic,
        )
        self.assertEqual(closed, [3228])
        self.assertEqual(len(c_ok.commands), 1)
        self.assertIn("CloseMainWindow", c_ok.commands[0])
        self.assertNotIn("-Force", c_ok.commands[0])
        self.assertNotIn("taskkill", c_ok.commands[0].lower())

        # Save dialog keeps process alive -> fails closed without force-kill.
        c_stuck = _Client()
        clock2 = _Clock()
        with self.assertRaises(RuntimeError) as ctx:
            export_pdf_cli.gracefully_close_existing_capture(
                c_stuck,
                _Inspector([[SimpleNamespace(pid=3228)]]),
                user_authorized=True,
                wait_timeout_seconds=4.0,
                poll_interval_seconds=2.0,
                sleep_fn=clock2.sleep,
                monotonic_fn=clock2.monotonic,
            )
        self.assertIn("no force-kill", str(ctx.exception))

    def test_remote_pdf_exists_and_local_conflict_fail_fast(self):
        import export_pdf_cli

        class _ExistsAdapter:
            def __init__(self, stdout: str):
                self.stdout = stdout
                self.commands: list[str] = []

            def shell_execute(self, command, **_kwargs):
                self.commands.append(command)
                return {"state": "completed", "success": True, "result": {"exit_code": 0, "stdout": self.stdout}}

        a_exists = _ExistsAdapter("EXISTS\r\n")
        self.assertTrue(export_pdf_cli.remote_pdf_exists(a_exists, r"E:\_airbridge_temp\pdf_out_gs\demo.pdf"))
        self.assertIn("Test-Path -LiteralPath", a_exists.commands[0])

        a_missing = _ExistsAdapter("MISSING\n")
        self.assertFalse(export_pdf_cli.remote_pdf_exists(a_missing, r"E:\_airbridge_temp\pdf_out_gs\new.pdf"))

        a_bad = _ExistsAdapter("")
        with self.assertRaises(RuntimeError):
            export_pdf_cli.remote_pdf_exists(a_bad, r"E:\_airbridge_temp\pdf_out_gs\bad.pdf")

        # Local conflict fails fast before touching Host B.
        with tempfile.TemporaryDirectory() as tmp:
            existing_local = Path(tmp) / "already.pdf"
            existing_local.write_bytes(b"%PDF-1.4")
            rc = export_pdf_cli.main([
                "--opj", r"E:\_airbridge_temp\demo.opj",
                "--local-out", str(existing_local),
                "--authorize",
            ])
            self.assertEqual(rc, 2)

    def test_resolve_defaults_reuses_local_out_pdf_name_when_pdf_name_omitted(self):
        import export_pdf_cli

        parser = export_pdf_cli.build_parser()
        args = parser.parse_args([
            "--opj", r"E:\_airbridge_temp\yt9218m_official_sch.opj",
            "--local-out", r"E:\exports\yt9218m_opencode_test6.pdf",
        ])
        self.assertEqual(export_pdf_cli.resolve_defaults(args)["pdf_name"], "yt9218m_opencode_test6.pdf")

        args_explicit = parser.parse_args([
            "--opj", r"E:\_airbridge_temp\yt9218m_official_sch.opj",
            "--local-out", r"E:\exports\yt9218m_opencode_test6.pdf",
            "--pdf-name", "custom.pdf",
        ])
        self.assertEqual(export_pdf_cli.resolve_defaults(args_explicit)["pdf_name"], "custom.pdf")

        args_no_local = parser.parse_args([
            "--opj", r"E:\_airbridge_temp\yt9218m_official_sch.opj",
        ])
        self.assertEqual(export_pdf_cli.resolve_defaults(args_no_local)["pdf_name"], "yt9218m_official_sch.pdf")

    def test_resolve_airbridge_exe_reads_mcp_config(self):
        import json
        import export_pdf_cli

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            fake_exe = home / "AirBridge.exe"
            fake_exe.write_bytes(b"MZ")
            opencode_cfg = home / ".config" / "opencode" / "opencode.json"
            opencode_cfg.parent.mkdir(parents=True)
            opencode_cfg.write_text(
                json.dumps({
                    "mcp": {
                        "servers": {
                            "airbridge-opencode": {
                                "type": "local",
                                "command": [str(fake_exe), "mcp", "stdio"],
                            }
                        }
                    }
                }),
                encoding="utf-8",
            )
            self.assertEqual(
                export_pdf_cli.resolve_airbridge_exe(None, "opencode", home=home),
                str(fake_exe),
            )
            self.assertEqual(
                export_pdf_cli.resolve_airbridge_exe("C:\\custom\\AirBridge.exe", "opencode", home=home),
                "C:\\custom\\AirBridge.exe",
            )

    def test_try_artifact_download_pdf_success_and_fallback(self):
        from types import SimpleNamespace
        import export_pdf_cli

        class _FakeArtifactProvider:
            def __init__(self, *, supported=True, start_resp=None, op_resp=None):
                self._supported = supported
                self._start_resp = start_resp
                self._op_resp = op_resp

            def supports_artifact_download(self):
                return self._supported

            def artifact_download(self, **_kwargs):
                return self._start_resp

            def get_operation(self, _rid):
                return self._op_resp

        # Unsupported gateway -> returns None (graceful fallback)
        self.assertIsNone(
            export_pdf_cli.try_artifact_download_pdf(
                _FakeArtifactProvider(supported=False),
                workspace_root=r"E:\_airbridge_temp",
                workspace_id="ws-1",
                remote_pdf_path=r"E:\_airbridge_temp\pdf_out_gs\demo.pdf",
                local_root_id="dl-exports",
                local_relative_path="demo.pdf",
            )
        )

        # Scope denied or transient AIRBRIDGE_UNAVAILABLE -> returns None (graceful fallback)
        for code in ("AGENT_SCOPE_DENIED", "AIRBRIDGE_UNAVAILABLE"):
            denied = SimpleNamespace(
                success=False,
                status=SimpleNamespace(value="completed"),
                error_detail={"code": code, "message": code},
                reason=code,
            )
            self.assertIsNone(
                export_pdf_cli.try_artifact_download_pdf(
                    _FakeArtifactProvider(start_resp=denied),
                    workspace_root=r"E:\_airbridge_temp",
                    workspace_id="ws-1",
                    remote_pdf_path=r"E:\_airbridge_temp\pdf_out_gs\demo.pdf",
                    local_root_id="dl-exports",
                    local_relative_path="demo.pdf",
                )
            )

        # Accepted -> polled -> completed (using real uppercase OperationStatus values)
        from transport.contract import OperationResponse, OperationStatus
        rid = "11111111-1111-4111-8111-111111111111"
        accepted = OperationResponse.accepted(rid)
        self.assertEqual(accepted.status, OperationStatus.ACCEPTED)
        self.assertFalse(accepted.success)
        done = OperationResponse.completed(
            rid,
            True,
            result={
                "local_root_id": "dl-exports",
                "local_relative_path": "demo.pdf",
                "size_bytes": 1234,
                "sha256": "abc",
                "elapsed_seconds": 1.2,
            },
        )
        self.assertEqual(done.status, OperationStatus.COMPLETED)
        res = export_pdf_cli.try_artifact_download_pdf(
            _FakeArtifactProvider(start_resp=accepted, op_resp=done),
            workspace_root=r"E:\_airbridge_temp",
            workspace_id="ws-1",
            remote_pdf_path=r"E:\_airbridge_temp\pdf_out_gs\demo.pdf",
            local_root_id="dl-exports",
            local_relative_path="demo.pdf",
            poll_interval_seconds=0.0,
        )
        self.assertEqual(res["size_bytes"], 1234)
        self.assertEqual(res["sha256"], "abc")

    def test_pages_spec_validation_and_tcl_template_page_flags(self):
        from capture_pdf_export import CapturePdfExportError, validate_pages_spec

        self.assertIsNone(validate_pages_spec(None))
        self.assertIsNone(validate_pages_spec("  "))
        self.assertEqual(validate_pages_spec("3"), (3, 3))
        self.assertEqual(validate_pages_spec(" 1 - 4 "), (1, 4))
        for bad in ("0", "3-1", "1-10001", "abc", "1;rm -rf /", "1,3"):
            with self.assertRaises(CapturePdfExportError):
                validate_pages_spec(bad)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "out"
            gs_fake = tmp_path / "gswin64c.exe"
            gs_fake.write_bytes(b"MZ")
            base_cfg = [
                str(out_dir).replace("\\", "/"),
                "page3.pdf",
                str(gs_fake).replace("\\", "/"),
                "OrCADPS_17.2",
                "0",
            ]
            parsed, _, captured_cfg = self._run_template_in_tcl(
                out_dir=out_dir,
                pdf_name="page3.pdf",
                config_lines=base_cfg + ["3-3"],
            )
            self.assertEqual(parsed["STATUS"], "OK")
            self.assertIn("-dFirstPage=3 -dLastPage=3", captured_cfg)
            self.assertIn("-sOutputFile=$::capPdfUtil::mPdfFilePath", captured_cfg)

            parsed_bad, _, _ = self._run_template_in_tcl(
                out_dir=out_dir,
                pdf_name="badp.pdf",
                config_lines=base_cfg[:1] + ["badp.pdf"] + base_cfg[2:] + ["5-2"],
            )
            self.assertEqual(parsed_bad["STATUS"], "ERROR")
            self.assertIn("must not exceed", parsed_bad["MESSAGE"])

    def test_push_remote_file_chunked_backoff_overwrite_and_sha_check(self):
        import base64
        import hashlib
        from airbridge_client import AirBridgeHTTPError
        from capture_pdf_export import push_remote_file

        class _UploadClient:
            def __init__(self, *, exists: bool = False, fail_429_once: bool = False, corrupt_sha: bool = False, bad_chunk_size: bool = False):
                self.exists = exists
                self.fail_429_once = fail_429_once
                self.corrupt_sha = corrupt_sha
                self.bad_chunk_size = bad_chunk_size
                self._failed = False
                self.buf = bytearray()
                self.modes: list[str] = []
                self.req_ids: list[str] = []
                self.mkdir_called = False

            def filesystem(self, action, payload, **_kwargs):
                if action == "stat":
                    if not self.buf and not self.exists:
                        return {"success": True, "exists": False}
                    sha = "0" * 64 if self.corrupt_sha else hashlib.sha256(self.buf).hexdigest()
                    return {"success": True, "exists": True, "is_dir": False, "size": len(self.buf), "sha256": sha}
                if action == "mkdir":
                    self.mkdir_called = True
                    return {"success": True}
                if action == "write":
                    rid = payload["request_id"]
                    self.req_ids.append(rid)
                    if self.fail_429_once and not self._failed:
                        self._failed = True
                        raise AirBridgeHTTPError(429, {"error": {"code": "AGENT_RATE_LIMITED", "retry_after_seconds": 0.2}})
                    mode = payload["mode"]
                    self.modes.append(mode)
                    chunk = base64.b64decode(payload["content"])
                    if mode == "w":
                        self.buf = bytearray(chunk)
                    else:
                        self.buf.extend(chunk)
                    reported = len(self.buf) - 1 if self.bad_chunk_size else len(self.buf)
                    return {"success": True, "size": reported}
                raise AssertionError(f"unexpected action: {action}")

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "big.xml"
            payload_bytes = b"<Design>" + b"A" * 10000 + b"</Design>"
            src.write_bytes(payload_bytes)
            expected_sha = hashlib.sha256(payload_bytes).hexdigest()

            # Happy path: 3 chunks (4000, 4000, 2017) with 1 transient 429 on chunk 0
            c = _UploadClient(fail_429_once=True)
            sleeps: list[float] = []
            res = push_remote_file(
                c, src, r"E:\_airbridge_temp\sub\big.xml", chunk_bytes=4000, sleep_fn=sleeps.append
            )
            self.assertTrue(c.mkdir_called)
            self.assertEqual(c.modes, ["w", "a", "a"])
            self.assertEqual(bytes(c.buf), payload_bytes)
            self.assertEqual(sleeps, [0.2])
            self.assertEqual(c.req_ids[0], c.req_ids[1])
            self.assertEqual(res.chunk_count, 3)
            self.assertEqual(res.size, len(payload_bytes))
            self.assertEqual(res.sha256, expected_sha)

            # Non-overwrite guard refuses existing remote file
            with self.assertRaises(CapturePdfExportError):
                push_remote_file(_UploadClient(exists=True), src, r"E:\_airbridge_temp\sub\big.xml")

            # Cumulative chunk size mismatch fails immediately
            with self.assertRaises(CapturePdfExportError):
                push_remote_file(_UploadClient(bad_chunk_size=True), src, r"E:\_airbridge_temp\sub\big.xml", chunk_bytes=4000)

            # Final SHA-256 mismatch fails loudly
            with self.assertRaises(CapturePdfExportError):
                push_remote_file(_UploadClient(corrupt_sha=True), src, r"E:\_airbridge_temp\sub\big.xml", chunk_bytes=4000)

    def test_push_remote_file_tolerates_already_exists_directory(self):
        import base64
        import hashlib
        from airbridge_client import AirBridgeHTTPError
        from capture_pdf_export import push_remote_file

        class _TwoFileClient:
            def __init__(self, *, parent_is_dir: bool = True):
                self.dirs: set[str] = set()
                self.files: dict[str, bytearray] = {}
                self.parent_is_dir = parent_is_dir

            def filesystem(self, action, payload, **kwargs):
                path = payload["path"]
                if action == "stat":
                    if path in self.dirs:
                        return {"success": True, "exists": True, "is_dir": True}
                    if path in self.files:
                        b = bytes(self.files[path])
                        return {
                            "success": True,
                            "exists": True,
                            "is_dir": False,
                            "size": len(b),
                            "sha256": hashlib.sha256(b).hexdigest(),
                        }
                    if not self.parent_is_dir and path.endswith(r"\sub"):
                        return {"success": True, "exists": True, "is_dir": False}
                    return {"success": True, "exists": False}
                if action == "mkdir":
                    if path in self.dirs or (not self.parent_is_dir and path.endswith(r"\sub")):
                        raise AirBridgeHTTPError(
                            500,
                            {"error": {"code": "ALREADY_EXISTS", "message": "directory already exists"}},
                        )
                    self.dirs.add(path)
                    return {"success": True}
                if action == "write":
                    chunk = base64.b64decode(payload["content"])
                    if payload["mode"] == "w":
                        self.files[path] = bytearray(chunk)
                    else:
                        self.files[path].extend(chunk)
                    return {"success": True, "size": len(self.files[path])}
                raise AssertionError(f"unexpected action: {action}")

        with tempfile.TemporaryDirectory() as tmp:
            f1 = Path(tmp) / "a.xml"
            f2 = Path(tmp) / "a.opj"
            f1.write_bytes(b"<Design/>")
            f2.write_bytes(b'(ExpressProject "a")')

            c = _TwoFileClient(parent_is_dir=True)
            r1 = push_remote_file(c, f1, r"E:\_airbridge_temp\sub\a.xml")
            r2 = push_remote_file(c, f2, r"E:\_airbridge_temp\sub\a.opj")
            self.assertEqual(r1.size, 9)
            self.assertEqual(r2.size, 20)

            with self.assertRaises(CapturePdfExportError):
                push_remote_file(_TwoFileClient(parent_is_dir=False), f1, r"E:\_airbridge_temp\sub\a.xml")

    def test_tcl_fast_visual_disables_and_restores_all_annotate_flags(self):
        import base64
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_dir = base / "out"
            out_dir.mkdir()
            cfg_file = base / "cfg.txt"
            res_file = base / "res.txt"
            gs_fake = base / "gswin64c.exe"
            gs_fake.write_bytes(b"MZ")
            pdf_b64 = base64.b64encode(b"%PDF-1.4\nfast").decode("ascii")
            annotate_names = [
                "mAnnotateGraphics",
                "mAnnotateTexts",
                "mAnnotateTitleBlocks",
                "mAnnotatePartInsts",
                "mAnnotateWires",
                "mAnnotateOffpages",
                "mAnnotateGlobals",
                "mAnnotatePorts",
                "mAnnotateBusentries",
                "mAnnotateERCs",
            ]
            # 1) Valid 7-line sidecar with page range and fast_visual=1
            cfg_file.write_text(
                "\n".join([
                    str(out_dir).replace("\\", "/"),
                    "fast.pdf",
                    str(gs_fake).replace("\\", "/"),
                    "Ghostscript PDF",
                    "1",
                    "3-3",
                    "1",
                ]),
                encoding="utf-8",
            )
            script = render_pdf_export_script(
                DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8"),
                str(cfg_file),
                str(res_file),
            )
            tcl = tkinter.Tcl()
            init_flags = "\n".join(f"set ::capPdfUtil::{n} 1" for n in annotate_names)
            snap_flags = "\n".join(f"lappend ::seen_during $::capPdfUtil::{n}" for n in annotate_names)
            fast_pdf_tcl = json.dumps(str(out_dir / "fast.pdf").replace("\\", "/"))
            tcl.eval(
                f"""
                set ::DboSession_s_pDboSession SESSION_1
                proc DboSession {{args}} {{ return 0 }}
                proc DboDesign {{args}} {{ return 0 }}
                proc SESSION_1 {{method args}} {{ return "DESIGN_1" }}
                proc package {{subcmd args}} {{
                    if {{$subcmd eq "require"}} {{ return "1.0" }}
                    error "unexpected package call"
                }}
                namespace eval ::capPdfUtil {{}}
                {init_flags}
                set ::seen_during {{}}
                namespace eval ::OrHandlerPDFExport {{}}
                proc ::OrHandlerPDFExport::printPDF {{cfg}} {{
                    set ::last_cfg $cfg
                    {snap_flags}
                    set fp [open {fast_pdf_tcl} wb]
                    fconfigure $fp -translation binary -encoding binary
                    puts -nonewline $fp [binary decode base64 {pdf_b64}]
                    close $fp
                    return 0
                }}
                rename exec _orig_exec
                proc exec {{args}} {{ return "ok" }}
                """
            )
            out = tcl.eval(script)
            self.assertIn("STATUS=OK", out)
            cfg_seen = tcl.getvar("last_cfg")
            self.assertIn('"createNetAndPartBookmarks":"0"', cfg_seen)
            self.assertIn("-dFirstPage=3 -dLastPage=3", cfg_seen)
            self.assertEqual(tcl.eval("set ::seen_during"), " ".join(["0"] * 10))
            for n in annotate_names:
                self.assertEqual(tcl.eval(f"set ::capPdfUtil::{n}"), "1")

            # 2) Invalid 7th line fails closed
            cfg_file.write_text(
                "\n".join([
                    str(out_dir).replace("\\", "/"),
                    "bad.pdf",
                    str(gs_fake).replace("\\", "/"),
                    "Ghostscript PDF",
                    "1",
                    "",
                    "2",
                ]),
                encoding="utf-8",
            )
            bad_out = tcl.eval(script)
            self.assertIn("STATUS=ERROR", bad_out)
            self.assertIn("fast_visual flag must be 0 or 1", bad_out)

    def test_try_artifact_upload_file_success_fallback_and_fail_closed(self):
        from types import SimpleNamespace
        from transport.contract import OperationResponse, OperationStatus
        import export_pdf_cli

        class _FakeUploadProvider:
            def __init__(self, *, supported=True, start_resp=None, op_resps=None):
                self._supported = supported
                self._start_resp = start_resp
                self._op_resps = list(op_resps or [])
                self.calls = []

            def supports_artifact_upload(self):
                return self._supported

            def artifact_upload(self, **kwargs):
                self.calls.append(kwargs)
                return self._start_resp

            def get_operation(self, _rid):
                return self._op_resps.pop(0)

        # Unsupported gateway -> None (fallback)
        self.assertIsNone(
            export_pdf_cli.try_artifact_upload_file(
                _FakeUploadProvider(supported=False),
                workspace_root=r"E:\_airbridge_temp",
                workspace_id="ws-1",
                remote_path=r"E:\_airbridge_temp\sub\big.xml",
                local_root_id="default-uploads",
                local_relative_path="big.xml",
            )
        )

        # Path outside workspace root -> None (fallback)
        self.assertIsNone(
            export_pdf_cli.try_artifact_upload_file(
                _FakeUploadProvider(supported=True),
                workspace_root=r"E:\_airbridge_temp",
                workspace_id="ws-1",
                remote_path=r"D:\other\big.xml",
                local_root_id="default-uploads",
                local_relative_path="big.xml",
            )
        )

        # Availability/scope errors -> None (fallback)
        for code in ("AGENT_SCOPE_DENIED", "STAGING_REGISTRY_UNAVAILABLE", "AIRBRIDGE_UNAVAILABLE"):
            denied = SimpleNamespace(
                success=False,
                status=SimpleNamespace(value="completed"),
                error_detail={"code": code, "message": code},
                reason=code,
            )
            self.assertIsNone(
                export_pdf_cli.try_artifact_upload_file(
                    _FakeUploadProvider(start_resp=denied),
                    workspace_root=r"E:\_airbridge_temp",
                    workspace_id="ws-1",
                    remote_path=r"E:\_airbridge_temp\sub\big.xml",
                    local_root_id="default-uploads",
                    local_relative_path="big.xml",
                )
            )

        # FILE_EXISTS rejection -> raises RuntimeError (never silently falls back)
        exists_err = SimpleNamespace(
            success=False,
            status=SimpleNamespace(value="failed"),
            error_detail={"code": "FILE_EXISTS", "message": "already exists"},
            reason="FILE_EXISTS",
        )
        with self.assertRaises(RuntimeError) as ctx:
            export_pdf_cli.try_artifact_upload_file(
                _FakeUploadProvider(start_resp=exists_err),
                workspace_root=r"E:\_airbridge_temp",
                workspace_id="ws-1",
                remote_path=r"E:\_airbridge_temp\sub\big.xml",
                local_root_id="default-uploads",
                local_relative_path="big.xml",
            )
        self.assertIn("FILE_EXISTS", str(ctx.exception))

        # UNKNOWN start outcome -> raises RuntimeError (avoid double-write while in flight)
        unknown_resp = OperationResponse.unknown(
            "11111111-1111-4111-8111-111111111111",
            "timeout",
            error_detail={"code": "MCP_RESPONSE_UNCONFIRMED", "message": "timeout"},
        )
        with self.assertRaises(RuntimeError) as ctx:
            export_pdf_cli.try_artifact_upload_file(
                _FakeUploadProvider(start_resp=unknown_resp),
                workspace_root=r"E:\_airbridge_temp",
                workspace_id="ws-1",
                remote_path=r"E:\_airbridge_temp\sub\big.xml",
                local_root_id="default-uploads",
                local_relative_path="big.xml",
            )
        self.assertIn("unconfirmed", str(ctx.exception).lower())

        # Accepted -> transient 429 poll -> completed
        rid = "22222222-2222-4222-8222-222222222222"
        accepted = OperationResponse.accepted(rid)
        rate_limited = OperationResponse.completed(
            rid,
            False,
            error_detail={"code": "AGENT_RATE_LIMITED", "retry_after_seconds": 0.5},
        )
        done = OperationResponse.completed(
            rid,
            True,
            result={
                "size_bytes": 150000,
                "wire_bytes": 12000,
                "sha256": "abcd" * 16,
                "compression": "zlib",
            },
        )
        self.assertEqual(accepted.status, OperationStatus.ACCEPTED)
        prov = _FakeUploadProvider(start_resp=accepted, op_resps=[rate_limited, done])
        from unittest import mock
        with mock.patch("export_pdf_cli.time.sleep", return_value=None):
            res = export_pdf_cli.try_artifact_upload_file(
                prov,
                workspace_root=r"E:\_airbridge_temp",
                workspace_id="ws-1",
                remote_path=r"E:\_airbridge_temp\sub\big.xml",
                local_root_id="default-uploads",
                local_relative_path="big.xml",
                poll_interval_seconds=0.0,
            )
        self.assertEqual(res["size_bytes"], 150000)
        self.assertEqual(res["wire_bytes"], 12000)
        self.assertEqual(res["compression"], "zlib")
        self.assertEqual(prov.calls[0]["relative_path"], "sub/big.xml")

    def test_airbridge_provider_artifact_upload_methods(self):
        from transport.airbridge_provider import AirBridgeProvider
        from transport.contract import OperationStatus, UnsupportedCapabilityError
        from transport.stdio_client import McpStdioError

        class _FakeMcpClient:
            def __init__(self, tool_names, *, raise_err=False):
                self.tool_names = set(tool_names)
                self.raise_err = raise_err
                self.calls = []

            def call_tool(self, name, arguments, timeout_seconds=None):
                self.calls.append((name, dict(arguments)))
                if self.raise_err:
                    raise McpStdioError("unconfirmed")
                if name == "airbridge_artifact_upload_roots":
                    return {"success": True, "state": "completed", "result": {"roots": [{"local_root_id": "default-uploads"}]}}
                return {"success": True, "state": "accepted", "request_id": arguments["request_id"]}

            def close(self):
                pass

        # Not exposed
        p_no = AirBridgeProvider.__new__(AirBridgeProvider)
        p_no._closed = False
        p_no.timeout_seconds = 10.0
        p_no._client = _FakeMcpClient(set())
        self.assertFalse(p_no.supports_artifact_upload())
        with self.assertRaises(UnsupportedCapabilityError):
            p_no.artifact_upload_roots()

        # Exposed + validation + call forwarding
        client = _FakeMcpClient({"airbridge_artifact_upload_roots", "airbridge_artifact_upload"})
        p_yes = AirBridgeProvider.__new__(AirBridgeProvider)
        p_yes._closed = False
        p_yes.timeout_seconds = 10.0
        p_yes._client = client
        self.assertTrue(p_yes.supports_artifact_upload())
        roots_resp = p_yes.artifact_upload_roots()
        self.assertTrue(roots_resp.success)

        ws_id = "11111111-1111-4111-8111-111111111111"
        req_id = "22222222-2222-4222-8222-222222222222"
        with self.assertRaises(ValueError):
            p_yes.artifact_upload(
                local_root_id="default-uploads",
                local_relative_path="a.xml",
                workspace_id=ws_id,
                relative_path="sub/a.xml",
                request_id=req_id,
                compression="gzip",
            )
        with self.assertRaises(ValueError):
            p_yes.artifact_upload(
                local_root_id="default-uploads",
                local_relative_path="a.xml",
                workspace_id=ws_id,
                relative_path="sub/a.xml",
                request_id=req_id,
                chunk_size=512,
            )
        up_resp = p_yes.artifact_upload(
            local_root_id="default-uploads",
            local_relative_path="tmp_a.xml",
            workspace_id=ws_id,
            relative_path="sub/a.xml",
            request_id=req_id,
            overwrite=True,
        )
        self.assertEqual(up_resp.status, OperationStatus.ACCEPTED)
        name, args = client.calls[-1]
        self.assertEqual(name, "airbridge_artifact_upload")
        self.assertEqual(args["local_root_id"], "default-uploads")
        self.assertEqual(args["relative_path"], "sub/a.xml")
        self.assertTrue(args["overwrite"])
        self.assertEqual(args["compression"], "auto")
        self.assertEqual(args["chunk_size"], 4096)

        # McpStdioError -> UNKNOWN (never silently retried)
        p_err = AirBridgeProvider.__new__(AirBridgeProvider)
        p_err._closed = False
        p_err.timeout_seconds = 10.0
        p_err._client = _FakeMcpClient({"airbridge_artifact_upload"}, raise_err=True)
        err_resp = p_err.artifact_upload(
            local_root_id="default-uploads",
            local_relative_path="tmp_a.xml",
            workspace_id=ws_id,
            relative_path="sub/a.xml",
            request_id=req_id,
        )
        self.assertEqual(err_resp.status, OperationStatus.UNKNOWN)

        # _convert() preserves structured error_detail AND error text for polled failures
        conv_resp = AirBridgeProvider._convert(
            {
                "request_id": req_id,
                "state": "failed",
                "error": {"code": "FILE_EXISTS", "message": "destination already exists"},
            },
            req_id,
        )
        self.assertEqual(conv_resp.status, OperationStatus.COMPLETED)
        self.assertFalse(conv_resp.success)
        self.assertEqual(conv_resp.error_detail, {"code": "FILE_EXISTS", "message": "destination already exists"})
        self.assertIn("FILE_EXISTS", conv_resp.error or "")

        # Polled failure surfacing error string even when error_detail is None
        import export_pdf_cli

        class _FailPollProvider:
            def supports_artifact_upload(self):
                return True

            def artifact_upload(self, **_kwargs):
                return OperationResponse.accepted(req_id)

            def get_operation(self, _rid):
                return OperationResponse.completed(req_id, False, error="FILE_EXISTS: target exists")

        with self.assertRaises(RuntimeError) as ctx:
            export_pdf_cli.try_artifact_upload_file(
                _FailPollProvider(),
                workspace_root=r"E:\_airbridge_temp",
                workspace_id=ws_id,
                remote_path=r"E:\_airbridge_temp\sub\big.xml",
                local_root_id="default-uploads",
                local_relative_path="big.xml",
                poll_interval_seconds=0.0,
            )
        self.assertIn("FILE_EXISTS", str(ctx.exception))

    def test_single_page_name_uses_pm_select_and_direct_cap_pdf_print(self):
        import base64
        import json
        import tkinter
        from capture_pdf_export import (
            DEFAULT_TEMPLATE_PATH,
            CapturePdfExporter,
            render_pdf_export_script,
        )
        import export_pdf_cli

        # CLI parser accepts --page-name
        p = export_pdf_cli.build_parser()
        ns = p.parse_args(["--opj", r"E:\_t\a.opj", "--page-name", "P16-FIX-HOLES", "--fast-visual"])
        self.assertEqual(ns.page_name, "P16-FIX-HOLES")

        # Mutual exclusivity of pages and page_name in Python
        exporter = CapturePdfExporter(object(), object(), _make_ready_session(r"E:\_t\sess"))
        with self.assertRaises(ValueError):
            exporter.export_active_design(
                out_dir=r"E:\_t\out",
                pdf_name="p.pdf",
                gs_exe=r"C:\gs\gswin64c.exe",
                pages="1",
                page_name="P16-FIX-HOLES",
                user_authorized=True,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / "out"
            gs_fake = tmp_path / "gswin64c.exe"
            gs_fake.write_bytes(b"MZ")
            cfg_file = tmp_path / "cfg.txt"
            res_file = tmp_path / "res.txt"
            pdf_b64 = base64.b64encode(b"%PDF-1.4\n%%EOF\n").decode("ascii")
            script = render_pdf_export_script(
                DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8"),
                str(cfg_file),
                str(res_file),
            )
            cfg_file.write_text(
                "\n".join([
                    str(out_dir).replace("\\", "/"),
                    "p16.pdf",
                    str(gs_fake).replace("\\", "/"),
                    "Ghostscript PDF",
                    "1",
                    "",
                    "1",
                    "P16-FIX-HOLES",
                ]),
                encoding="utf-8",
            )
            tcl = tkinter.Tcl()
            out_pdf_tcl = json.dumps(str(out_dir / "p16.pdf").replace("\\", "/"))
            tcl.eval(
                f"""
                set ::DboSession_s_pDboSession SESSION_1
                proc DboSession {{args}} {{ return 0 }}
                proc DboDesign {{args}} {{ return 0 }}
                proc DboTclHelper_sMakeCString {{args}} {{ return "cs" }}
                proc DboTclHelper_sGetConstCharPtr {{args}} {{ return "SCHEMATIC1" }}
                proc DboTclHelper_sReleaseAllCreatedPtrs {{}} {{}}
                proc SESSION_1 {{method args}} {{ return "DESIGN_1" }}
                proc DESIGN_1 {{method args}} {{ return "SCH_1" }}
                proc SCH_1 {{method args}} {{ return 1 }}
                proc package {{subcmd args}} {{ return "1.0" }}
                set ::pm_calls {{}}
                proc SelectPMItem {{item}} {{
                    lappend ::pm_calls $item
                    if {{$item eq "NO_SUCH_PAGE"}} {{ error "not found" }}
                    return 0
                }}
                namespace eval ::capPdfUtil {{
                    set mPSToPDFConverterCommand "OLD_CMD"
                    set mAnnotateWires 1
                }}
                namespace eval ::OrHandlerPDFExport {{}}
                proc ::OrHandlerPDFExport::printPDF {{cfg}} {{
                    error "must not invoke OrHandlerPDFExport::printPDF in single-page mode"
                }}
                proc CapPdfPrint {{dir name}} {{
                    set ::cap_print_cmd $::capPdfUtil::mPSToPDFConverterCommand
                    set fp [open {out_pdf_tcl} wb]
                    fconfigure $fp -translation binary -encoding binary
                    puts -nonewline $fp [binary decode base64 {pdf_b64}]
                    close $fp
                    return 0
                }}
                rename exec _orig_exec
                proc exec {{args}} {{ return "ok" }}
                """
            )
            out = tcl.eval(script)
            self.assertIn("STATUS=OK", out)
            self.assertIn("P16-FIX-HOLES", tcl.eval("set ::pm_calls"))
            self.assertIn("-sDEVICE=pdfwrite", tcl.eval("set ::cap_print_cmd"))
            self.assertEqual(tcl.eval("set ::capPdfUtil::mPSToPDFConverterCommand"), "OLD_CMD")
            self.assertEqual(tcl.eval("set ::capPdfUtil::mAnnotateWires"), "1")

            # Missing PM page fails closed without calling CapPdfPrint
            cfg_file.write_text(
                "\n".join([
                    str(out_dir).replace("\\", "/"),
                    "miss.pdf",
                    str(gs_fake).replace("\\", "/"),
                    "Ghostscript PDF",
                    "1",
                    "",
                    "1",
                    "NO_SUCH_PAGE",
                ]),
                encoding="utf-8",
            )
            bad = tcl.eval(script)
            self.assertIn("STATUS=ERROR", bad)
            self.assertIn("NO_SUCH_PAGE", bad)


if __name__ == "__main__":
    main()
