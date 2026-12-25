# -*- coding: utf-8 -*-
"""Offline unit and Tcl 8.6 tests for the Phase 0 OrCAD Capture capability probe."""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import tkinter
from pathlib import Path
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_SCRIPTS = ROOT / "skill" / "orcad-capture" / "scripts"
if str(CAPTURE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(CAPTURE_SCRIPTS))

from capture_probe import (  # noqa: E402
    DEFAULT_PROBE_TEMPLATE_PATH,
    PROBE_MAGIC,
    CaptureCapabilityProber,
    CaptureProbeError,
    CaptureProbeOutcomeUnknown,
    parse_probe_report,
    render_probe_script,
    validate_probe_inputs,
)
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclResult  # noqa: E402
from capture_session import (  # noqa: E402
    CaptureAuthorizationError,
    CaptureConfig,
    CaptureSession,
    CaptureStateTransitionError,
    SessionManifest,
    SessionState,
)
from probe_capabilities_cli import main as cli_main  # noqa: E402
from probe_capabilities_cli import resolve_probe_defaults, build_parser  # noqa: E402


class _FakeQueue:
    def __init__(self, result):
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


def _make_ready_session() -> CaptureSession:
    cfg = CaptureConfig(
        api_base_url="http://127.0.0.1:8888",
        remote_session_root=r"E:\_airbridge_temp\capture_sessions",
        shell_timeout_seconds=30,
    )
    manifest = SessionManifest.create(cfg)
    manifest.state = SessionState.READY.value
    return CaptureSession(manifest, cfg)


def _encode_payload(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return f"{PROBE_MAGIC}\nPAYLOAD_B64={base64.b64encode(raw).decode('ascii')}"


class CaptureProbeUnitTests(TestCase):
    def test_validate_probe_inputs(self):
        self.assertEqual(validate_probe_inputs("readonly", None, None), ("readonly", "", ""))
        self.assertEqual(
            validate_probe_inputs("full", r"E:\_airbridge_temp\probe_out\j1", r"D:\Libs\parts.olb"),
            ("full", r"E:\_airbridge_temp\probe_out\j1", r"D:\Libs\parts.olb"),
        )
        for args in (
            ("invalid", None, None),
            ("full", None, None),
            ("full", r"relative\dir", None),
            ("readonly", "E:\\bad\ndir", None),
            ("readonly", None, r"relative.olb"),
            ("readonly", None, r"E:\not_a_lib.dsn"),
        ):
            with self.assertRaises(ValueError):
                validate_probe_inputs(*args)

    def test_render_probe_script_replaces_markers_and_quotes_safely(self):
        tpl = DEFAULT_PROBE_TEMPLATE_PATH.read_text(encoding="utf-8")
        rendered = render_probe_script(
            tpl,
            mode="full",
            out_dir=r"E:\设计 目录\$test[1]\out",
            olb_path=r"D:\Libs\my parts.olb",
        )
        self.assertNotIn("@MODE@", rendered)
        self.assertNotIn("@OUT_DIR@", rendered)
        self.assertNotIn("@OLB_PATH@", rendered)
        self.assertIn(r"\$test\[1\]", rendered)
        self.assertIn("设计 目录", rendered)

    def test_parse_probe_report_valid_and_invalid(self):
        sample = {
            "mode": "full",
            "tcl_pid": 4321,
            "tcl_version": "8.6.0",
            "registered_commands": {"XMATIC_DSN2XML": 1, "XMATIC_XML2DSN": 0},
            "resources": {"dsn_xsd_exists": True, "olb_xsd_exists": True, "cap_drc_exists": True},
            "dbo": {"active_design_name": r"E:\demo.dsn", "schematic_count": 1, "page_count": 9, "flat_net_count": 42},
            "xmatic": {
                "dsn2xml_attempted": True,
                "dsn2xml_rc": 0,
                "dsn2xml_size": 12345,
                "xml2dsn_attempted": False,
                "xml2dsn_rc": -1,
                "xml2dsn_size": 0,
                "olb2xml_size": 0,
            },
            "errors": [],
        }
        report = parse_probe_report(_encode_payload(sample), request_id="req-1")
        summary = report.summary()
        self.assertEqual(summary["registered_count"], 1)
        self.assertEqual(summary["missing_commands"], ["XMATIC_XML2DSN"])
        self.assertTrue(summary["xmatic"]["dsn2xml_ok"])
        self.assertFalse(summary["xmatic"]["xml2dsn_ok"])

        for bad in ("NO_MAGIC", f"{PROBE_MAGIC}\n", f"{PROBE_MAGIC}\nPAYLOAD_B64=%%%"):
            with self.assertRaises(CaptureProbeError):
                parse_probe_report(bad, request_id="req-bad")

    def test_authorization_ready_and_unknown_gates(self):
        session = _make_ready_session()
        queue = _FakeQueue(CaptureTclResult("r1", "0" * 64, True, "", ""))
        prober = CaptureCapabilityProber(queue, session)

        with self.assertRaises(CaptureAuthorizationError):
            prober.run(mode="readonly", user_authorized=False)
        self.assertEqual(queue.calls, [])

        session.manifest.state = SessionState.ABSENT.value
        with self.assertRaises(CaptureStateTransitionError):
            prober.run(mode="readonly", user_authorized=True)
        self.assertEqual(queue.calls, [])

        session.manifest.state = SessionState.READY.value
        unknown_queue = _FakeQueue(CaptureTclOutcomeUnknown("timeout", "req-unk"))
        unknown_prober = CaptureCapabilityProber(unknown_queue, session)
        with self.assertRaises(CaptureProbeOutcomeUnknown) as ctx:
            unknown_prober.run(mode="readonly", user_authorized=True)
        self.assertEqual(ctx.exception.request_id, "req-unk")
        self.assertEqual(len(unknown_queue.calls), 1)

        ok_payload = {
            "mode": "readonly",
            "tcl_pid": 999,
            "tcl_version": "8.6.0",
            "registered_commands": {"XMATIC_DSN2XML": 1},
            "resources": {"dsn_xsd_exists": True},
            "dbo": {"active_design_name": "demo.dsn"},
            "xmatic": None,
            "errors": [],
        }
        ok_queue = _FakeQueue(CaptureTclResult("req-ok", "0" * 64, True, _encode_payload(ok_payload), ""))
        ok_report = CaptureCapabilityProber(ok_queue, session).run(mode="readonly", user_authorized=True)
        self.assertEqual(ok_report.request_id, "req-ok")
        self.assertEqual(ok_report.tcl_pid, 999)

        fail_queue = _FakeQueue(CaptureTclResult("req-fail", "0" * 64, False, "", "boom"))
        with self.assertRaises(CaptureProbeError) as fail_ctx:
            CaptureCapabilityProber(fail_queue, session).run(mode="readonly", user_authorized=True)
        self.assertIn("boom", str(fail_ctx.exception))

    def test_cli_refuses_without_authorize_and_validates_defaults(self):
        self.assertEqual(cli_main(["--opj", r"E:\_airbridge_temp\demo.opj"]), 2)
        args = build_parser().parse_args(
            ["--opj", r"E:\_airbridge_temp\demo.opj", "--mode", "full", "--authorize"]
        )
        defaults = resolve_probe_defaults(args)
        self.assertTrue(defaults["out_dir"].startswith(r"E:\_airbridge_temp\probe_out" + "\\"))


class CaptureProbeTclExecutionTests(TestCase):
    def _build_mock_env(self, tcl: tkinter.Tcl, dsn_path: str, olb_path: str, cds_root: str):
        dsn_fwd = dsn_path.replace("\\", "/")
        olb_fwd = olb_path.replace("\\", "/")
        cds_fwd = cds_root.replace("\\", "/")
        mock_tcl = f"""
set ::mock_deleted [list]
set ::mock_cstr_seq 0
array set ::mock_cstr {{}}
set ::IterDefs_SCHEMATICS 1
set ::DboSession_s_pDboSession "MOCK_SESSION"

proc DboTclHelper_sMakeCString {{ {{val ""}} }} {{
    incr ::mock_cstr_seq
    set h "CSTR_$::mock_cstr_seq"
    set ::mock_cstr($h) $val
    return $h
}}
proc DboTclHelper_sGetConstCharPtr {{cstr}} {{
    if {{[info exists ::mock_cstr($cstr)]}} {{
        return $::mock_cstr($cstr)
    }}
    return ""
}}
proc DboTclHelper_sMakeDboValueType {{}} {{ return [list VTYPE 0] }}
proc DboTclHelper_sMakeInt {{}} {{ return [list INT 0] }}
proc DboTclHelper_sMakeCPoint {{x y}} {{ return [list PT $x $y] }}
proc DboTclHelper_sGetCPointX {{pt}} {{ return [lindex $pt 1] }}
proc DboTclHelper_sGetCPointY {{pt}} {{ return [lindex $pt 2] }}
proc DboTclHelper_sGetCRectTopLeft {{r}} {{ return [lindex $r 0] }}
proc DboTclHelper_sGetCRectBottomRight {{r}} {{ return [lindex $r 1] }}

proc DboState {{}} {{
    set obj "STATE_1"
    proc $obj {{method}} {{
        if {{$method eq "-delete"}} {{ lappend ::mock_deleted STATE_1; return 0 }}
        if {{$method eq "OK"}} {{ return 1 }}
        return 0
    }}
    return $obj
}}

proc mockStatusOk {{}} {{
    set s "OK_ST"
    if {{[llength [info commands $s]] == 0}} {{
        proc $s {{m}} {{ return [expr {{$m eq "OK" ? 1 : 0}}] }}
    }}
    return $s
}}
proc mockStatusEnd {{}} {{
    set s "END_ST"
    if {{[llength [info commands $s]] == 0}} {{
        proc $s {{m}} {{ return 0 }}
    }}
    return $s
}}

proc DboSession {{flag ptr}} {{ return 0 }}
proc MOCK_SESSION {{method args}} {{
    switch -- $method {{
        NewDesignsIter {{ return "DI" }}
        NewLibsIter {{ return "LI" }}
        GetActiveDesign {{ return "DSN1" }}
    }}
}}
proc DI {{method args}} {{
    if {{![info exists ::di_idx]}} {{ set ::di_idx 0 }}
    if {{$::di_idx == 0}} {{ incr ::di_idx; return "DSN1" }}
    return "NULL"
}}
proc delete_DboSessionDesignsIter {{it}} {{ lappend ::mock_deleted DI; return 0 }}
proc LI {{method args}} {{
    if {{![info exists ::li_idx]}} {{ set ::li_idx 0 }}
    if {{$::li_idx == 0}} {{ incr ::li_idx; return "LIB1" }}
    return "NULL"
}}
proc delete_DboSessionLibsIter {{it}} {{ lappend ::mock_deleted LI; return 0 }}
proc LIB1 {{method cstr}} {{
    set ::mock_cstr($cstr) "{olb_fwd}"
    return [mockStatusOk]
}}
proc DSN1 {{method args}} {{
    switch -- $method {{
        GetName {{ set ::mock_cstr([lindex $args 0]) "{dsn_fwd}"; return [mockStatusOk] }}
        GetRootName {{ set ::mock_cstr([lindex $args 0]) "ROOT1"; return [mockStatusOk] }}
        NewFlatNetsIter {{ return "FNI" }}
        NewViewsIter {{ return "VI" }}
    }}
}}
proc FNI {{method args}} {{
    if {{![info exists ::fn_idx]}} {{ set ::fn_idx 0 }}
    if {{$::fn_idx == 0}} {{ incr ::fn_idx; return "FN1" }}
    return "NULL"
}}
proc FN1 {{method cstr}} {{
    set ::mock_cstr($cstr) "VCC_3V3"
    return [mockStatusOk]
}}
proc delete_DboDesignFlatNetsIter {{it}} {{ lappend ::mock_deleted FNI; return 0 }}

proc VI {{method args}} {{
    if {{![info exists ::vi_idx]}} {{ set ::vi_idx 0 }}
    if {{$::vi_idx == 0}} {{ incr ::vi_idx; return "VIEW1" }}
    return "NULL"
}}
proc DboViewToDboSchematic {{v}} {{ return "SCH1" }}
proc delete_DboLibViewsIter {{it}} {{ lappend ::mock_deleted VI; return 0 }}
proc SCH1 {{method args}} {{
    switch -- $method {{
        GetName {{ set ::mock_cstr([lindex $args 0]) "SCHEMATIC1"; return [mockStatusOk] }}
        NewPagesIter {{ return "PI" }}
    }}
}}
proc PI {{method args}} {{
    if {{![info exists ::pi_idx]}} {{ set ::pi_idx 0 }}
    if {{$::pi_idx == 0}} {{ incr ::pi_idx; return "PG1" }}
    return "NULL"
}}
proc delete_DboSchematicPagesIter {{it}} {{ lappend ::mock_deleted PI; return 0 }}
proc PG1 {{method args}} {{
    switch -- $method {{
        GetName {{ set ::mock_cstr([lindex $args 0]) "PAGE1"; return [mockStatusOk] }}
        GetSizeName {{ set ::mock_cstr([lindex $args 0]) "A3"; return [mockStatusOk] }}
        GetIsMetric {{ return 1 }}
        GetPhysicalGranularity {{ return 100 }}
        GetPinToPinScaleFactor {{ return 1 }}
        NewPartInstsIter {{ return "INSTI" }}
        NewWiresIter {{ return "WI" }}
    }}
}}
proc INSTI {{method args}} {{
    if {{![info exists ::ii_idx]}} {{ set ::ii_idx 0 }}
    if {{$::ii_idx == 0}} {{ incr ::ii_idx; return "INST1" }}
    return "NULL"
}}
proc delete_DboPagePartInstsIter {{it}} {{ lappend ::mock_deleted INSTI; return 0 }}
proc DboPartInstToDboPlacedInst {{i}} {{ return $i }}
proc INST1 {{method args}} {{
    switch -- $method {{
        GetReference {{ set ::mock_cstr([lindex $args 0]) "U1"; return [mockStatusOk] }}
        GetPartValue {{ set ::mock_cstr([lindex $args 0]) "DEMO_IC"; return [mockStatusOk] }}
        GetSourceLibName {{ set ::mock_cstr([lindex $args 0]) "DEMO.OLB"; return [mockStatusOk] }}
        GetRotation {{ return 0 }}
        GetLocation {{ return [list PT 100 200] }}
        GetOffsetBoundingBox {{ return [list [list PT 80 180] [list PT 240 320]] }}
        NewPinsIter {{ return "PINI" }}
        NewEffectivePropsIter {{ return "PRI" }}
    }}
}}
proc PINI {{method args}} {{
    if {{![info exists ::pini_idx]}} {{ set ::pini_idx 0 }}
    if {{$::pini_idx == 0}} {{ incr ::pini_idx; return "PIN1" }}
    return "NULL"
}}
proc delete_DboPartInstPinsIter {{it}} {{ lappend ::mock_deleted PINI; return 0 }}
proc PIN1 {{method args}} {{
    switch -- $method {{
        GetName {{ set ::mock_cstr([lindex $args 0]) "VDD"; return [mockStatusOk] }}
        GetPinNumber {{ set ::mock_cstr([lindex $args 0]) "1"; return [mockStatusOk] }}
        GetStartPoint {{ return [list PT 80 200] }}
    }}
}}
proc PRI {{method args}} {{
    if {{![info exists ::pri_idx]}} {{ set ::pri_idx 0 }}
    if {{$::pri_idx == 0}} {{
        incr ::pri_idx
        set ::mock_cstr([lindex $args 0]) "PCB Footprint"
        set ::mock_cstr([lindex $args 1]) "QFN16"
        return [mockStatusOk]
    }}
    return [mockStatusEnd]
}}
proc delete_DboEffectivePropsIter {{it}} {{ lappend ::mock_deleted PRI; return 0 }}
proc WI {{method args}} {{
    if {{![info exists ::wi_idx]}} {{ set ::wi_idx 0 }}
    if {{$::wi_idx == 0}} {{ incr ::wi_idx; return "W1" }}
    return "NULL"
}}
proc delete_DboPageWiresIter {{it}} {{ lappend ::mock_deleted WI; return 0 }}
proc W1 {{method args}} {{
    switch -- $method {{
        GetNetName {{ set ::mock_cstr([lindex $args 0]) "VCC_3V3"; return [mockStatusOk] }}
        GetStartPoint {{ return [list PT 80 200] }}
        GetEndPoint {{ return [list PT 20 200] }}
    }}
}}
proc COrPathUtil_sGetCDSRootDir {{}} {{ return "{cds_fwd}" }}
proc XMATIC_DSN2XML {{dsn xml xsd log ow}} {{
    set fh [open $xml w]; puts $fh "<Design><Defn name='demo'/></Design>"; close $fh
    set lf [open $log w]; puts $lf "DSN2XML OK"; close $lf
    return 0
}}
proc XMATIC_XML2DSN {{xml dsn ow preserve log tclout}} {{
    set fh [open $dsn w]; puts $fh "MOCK_DSN"; close $fh
    set lf [open $log w]; puts $lf "XML2DSN OK"; close $lf
    return 0
}}
proc XMATIC_OLB2XML {{olb xml xsd log}} {{
    set fh [open $xml w]; puts $fh "<Lib/>"; close $fh
    set lf [open $log w]; puts $lf "OLB2XML OK"; close $lf
    return 0
}}
proc PlaceWire {{x1 y1 x2 y2}} {{ return 0 }}
"""
        tcl.eval(mock_tcl)

    def test_tcl_full_mode_roundtrip_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dsn = base / "demo.dsn"
            dsn.write_text("SRC_DSN", encoding="utf-8")
            olb = base / "demo.olb"
            olb.write_text("SRC_OLB", encoding="utf-8")
            cds = base / "cds"
            (cds / "tools" / "capture" / "tclscripts" / "capDB").mkdir(parents=True)
            (cds / "tools" / "capture" / "tclscripts" / "capDB" / "dsn.xsd").write_text("<xsd/>", encoding="utf-8")
            (cds / "tools" / "capture" / "tclscripts" / "capDB" / "olb.xsd").write_text("<xsd/>", encoding="utf-8")
            (cds / "tools" / "capture" / "tclscripts" / "capDRC").mkdir(parents=True)
            out_dir = base / "out_中文"

            tcl = tkinter.Tcl()
            self._build_mock_env(tcl, str(dsn), str(olb), str(cds))
            tpl = DEFAULT_PROBE_TEMPLATE_PATH.read_text(encoding="utf-8")
            script = render_probe_script(tpl, mode="full", out_dir=str(out_dir), olb_path=str(olb))
            stdout = tcl.eval(script)

            report = parse_probe_report(stdout, request_id="tcl-1")
            self.assertEqual(report.errors, ())
            self.assertEqual(report.registered_commands["XMATIC_DSN2XML"], 1)
            self.assertEqual(report.registered_commands["PlaceWire"], 1)
            self.assertTrue(report.resources["dsn_xsd_exists"])
            self.assertTrue(report.resources["olb_xsd_exists"])
            self.assertTrue(report.resources["cap_drc_exists"])
            self.assertEqual(report.dbo["flat_net_count"], 1)
            self.assertEqual(report.dbo["flat_net_samples"], ["VCC_3V3"])
            self.assertEqual(report.dbo["first_page"]["size_name"], "A3")
            self.assertEqual(report.dbo["first_page"]["physical_granularity"], 100)
            self.assertEqual(report.dbo["inst_samples"][0]["reference"], "U1")
            self.assertEqual(report.dbo["inst_samples"][0]["effective_props"][0]["name"], "PCB Footprint")
            self.assertEqual(report.dbo["design_iter_release_rc"], 0)
            self.assertEqual(report.dbo["lib_iter_release_rc"], 0)
            self.assertEqual(report.dbo["dbo_state_release_rc"], 0)
            self.assertIsNotNone(report.xmatic)
            assert report.xmatic is not None
            self.assertGreater(report.xmatic["dsn2xml_size"], 0)
            self.assertGreater(report.xmatic["xml2dsn_size"], 0)
            self.assertGreater(report.xmatic["olb2xml_size"], 0)
            self.assertIn("DSN2XML OK", report.xmatic["dsn2xml_log_tail"])
            self.assertIn("XML2DSN OK", report.xmatic["xml2dsn_log_tail"])
            self.assertIn("OLB2XML OK", report.xmatic["olb2xml_log_tail"])
            # Original source files untouched
            self.assertEqual(dsn.read_text(encoding="utf-8"), "SRC_DSN")
            self.assertEqual(olb.read_text(encoding="utf-8"), "SRC_OLB")


if __name__ == "__main__":
    main()
