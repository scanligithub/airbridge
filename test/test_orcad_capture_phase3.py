# -*- coding: utf-8 -*-
"""Offline unit and Tcl 8.6 tests for Phase 3 DRC runner and multi-page XML builder."""
from __future__ import annotations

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

from capture_drc import (  # noqa: E402
    DEFAULT_CAP_DRC_CHECKS,
    DEFAULT_DRC_TEMPLATE_PATH,
    CaptureDrcCoordinator,
    CaptureDrcOutcomeUnknown,
    evaluate_drc_report,
    parse_drc_summary,
    render_drc_script,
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
from schematic_ir import build_ldo_minimal_power_ir  # noqa: E402
from schematic_layout import layout_power_module_json  # noqa: E402
from schematic_library import CacheSymbolLibrary  # noqa: E402
from schematic_xml import build_multi_page_design_xml  # noqa: E402
from test_orcad_capture_phase2 import _SAMPLE_CACHE_XML  # noqa: E402


class _FakeQueue:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def execute(self, script: str, *, user_authorized: bool = False, timeout_seconds: float = 60.0):
        self.calls.append({"script": script, "user_authorized": user_authorized})
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def _ready_session() -> CaptureSession:
    cfg = CaptureConfig(
        api_base_url="http://127.0.0.1:8888",
        remote_session_root=r"E:\_airbridge_temp\capture_sessions",
        shell_timeout_seconds=30,
    )
    m = SessionManifest.create(cfg)
    m.state = SessionState.READY.value
    return CaptureSession(m, cfg)


class CaptureDrcTests(TestCase):
    def test_render_drc_validation_and_gates(self):
        tpl = DEFAULT_DRC_TEMPLATE_PATH.read_text(encoding="utf-8")
        rendered = render_drc_script(
            tpl,
            out_dir=r"E:\_airbridge_temp\drc",
            out_json=r"E:\_airbridge_temp\drc\report.json",
        )
        for marker in ("@OUT_DIR@", "@OUT_JSON@", "@CHECKS@"):
            self.assertNotIn(marker, rendered)
        for name in DEFAULT_CAP_DRC_CHECKS:
            self.assertIn(name, rendered)

        with self.assertRaises(ValueError):
            render_drc_script(tpl, out_dir="relative", out_json=r"E:\a.json")
        with self.assertRaises(ValueError):
            render_drc_script(tpl, out_dir=r"E:\d", out_json=r"E:\a.json", checks=[])
        with self.assertRaises(ValueError):
            render_drc_script(tpl, out_dir=r"E:\d", out_json=r"E:\a.json", checks=["bad;cmd"])

        session = _ready_session()
        coord = CaptureDrcCoordinator(_FakeQueue(CaptureTclResult("r1", "0" * 64, True, "", "")), session)
        with self.assertRaises(CaptureAuthorizationError):
            coord.run_drc(r"E:\d", r"E:\d\r.json", user_authorized=False)
        session.manifest.state = SessionState.ABSENT.value
        with self.assertRaises(CaptureStateTransitionError):
            coord.run_drc(r"E:\d", r"E:\d\r.json", user_authorized=True)
        session.manifest.state = SessionState.READY.value
        unk = CaptureDrcCoordinator(_FakeQueue(CaptureTclOutcomeUnknown("t/o", "req-drc")), session)
        with self.assertRaises(CaptureDrcOutcomeUnknown) as ctx:
            unk.run_drc(r"E:\d", r"E:\d\r.json", user_authorized=True)
        self.assertEqual(ctx.exception.request_id, "req-drc")

    def test_tcl_drc_runner_non_destructive_and_parses_findings(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "drc"
            out_json = out_dir / "report.json"
            tpl = DEFAULT_DRC_TEMPLATE_PATH.read_text(encoding="utf-8")
            script = render_drc_script(
                tpl,
                out_dir=str(out_dir),
                out_json=str(out_json),
                checks=["capHangingWires", "capShortedDiscretePart"],
            )
            tcl = tkinter.Tcl()
            tcl.eval(
                """
set ::IterDefs_SCHEMATICS 1
set ::IterDefs_ALL 0
set ::DboSession_s_pDboSession SESS
proc DboSession {args} {}
proc SESS {m args} { if {$m eq {GetActiveDesign}} { return DSN }; return "" }
proc DboState {} { return ST }
proc ST {m args} { return 0 }
proc DboTclHelper_sMakeCString {{v ""}} { return $v }
proc DboTclHelper_sGetConstCharPtr {cs} { return $cs }
proc DboViewToDboSchematic {v} { return $v }
proc DSN {m args} {
    if {$m eq {GetName}} { upvar 0 [lindex $args 0] out; return "E:/demo.dsn" }
    if {$m eq {IsModified}} { return 0 }
    if {$m eq {NewViewsIter}} { return VI }
    return ""
}
set ::vi_done 0
proc VI {m args} { if {!$::vi_done} { set ::vi_done 1; return SCH }; return NULL }
proc SCH {m args} {
    if {$m eq {GetName}} { return "Schematic" }
    if {$m eq {NewPagesIter}} { return PI }
    return ""
}
set ::pi_done 0
proc PI {m args} { if {!$::pi_done} { set ::pi_done 1; return PG1 }; return NULL }
proc PG1 {m args} {
    if {$m eq {GetName}} { return "P01" }
    if {$m eq {NewPartInstsIter}} { return PTI }
    if {$m eq {NewGlobalsIter}} { return GI }
    return ""
}
set ::pti_done 0
proc PTI {m args} { if {!$::pti_done} { set ::pti_done 1; return R1 }; return NULL }
proc R1 {m args} {
    if {$m eq {GetEffectivePropStringValue}} { return "" }
    if {$m eq {NewPinsIter}} { return PINI }
    return ""
}
set ::pini_i 0
proc PINI {m args} { incr ::pini_i; if {$::pini_i <= 2} { return P$::pini_i }; return NULL }
proc P1 {m args} { if {$m eq {GetNet}} { return NET_A }; if {$m eq {GetIsNoConnect}} { return 0 }; return "" }
proc P2 {m args} { if {$m eq {GetNet}} { return NET_A }; if {$m eq {GetIsNoConnect}} { return 0 }; return "" }
proc GI {m args} { return NULL }
proc DboPageNetsIter {name pg flag} { proc $name {m args} { return NULL } }
proc delete_DboPartInstPinsIter {args} {}
proc delete_DboPagePartInstsIter {args} {}
proc delete_DboPageGlobalsIter {args} {}
proc delete_DboSchematicPagesIter {args} {}
proc delete_DboLibViewsIter {args} {}
# Stub capHangingWires with 1 ERROR line and capShortedDiscretePart clean
package provide capHangingWires 1.0
namespace eval ::capHangingWires {}
proc ::capHangingWires::capRunDrc {scope mode createMarkers logPath} {
    set ::saw_create_markers $createMarkers
    set f [open $logPath w]
    puts $f "ERROR(ORCAP-9999): Hanging wire at (10,20)"
    puts $f "WARNING(ORCAP-2354): Minor note"
    close $f
}
package provide capShortedDiscretePart 1.0
namespace eval ::capShortedDiscretePart {}
proc ::capShortedDiscretePart::capRunDrc {scope mode createMarkers logPath} {
    set f [open $logPath w]; puts $f "Clean"; close $f
}
"""
            )
            stdout = tcl.eval(script)
            self.assertEqual(tcl.eval("set ::saw_create_markers"), "0")
            summary = parse_drc_summary(stdout, request_id="r-drc")
            self.assertTrue(summary.ok)
            self.assertEqual(summary.is_modified_before, 0)
            self.assertEqual(summary.is_modified_after, 0)
            self.assertEqual(summary.official_error_count, 1)
            self.assertEqual(summary.official_warning_count, 1)
            report = json.loads(out_json.read_text(encoding="utf-8"))
            eval_res = evaluate_drc_report(report)
            self.assertFalse(eval_res["passed"])
            self.assertTrue(eval_res["stayed_clean"])


class MultiPageXmlTests(TestCase):
    def test_multi_page_design_shares_cache_and_enforces_unique_refdes(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cache.xml"
            p.write_text(_SAMPLE_CACHE_XML, encoding="utf-8")
            lib = CacheSymbolLibrary.from_xml(p)

        ldo = build_ldo_minimal_power_ir(page_name="P01_LDO_3V3")
        buck_spec = {
            "schematic": "Schematic",
            "page_name": "P02_BUCK_3V3",
            "vin_net": "VCC_5V",
            "vout_net": "VCC_3V3",
            "gnd_net": "GND",
            "core_ref": "U2",
            "parts": [
                {"ref": "U2", "symbol": "ET3417_SOT23-5_U2", "value": "ET3417", "footprint": "SOT-23-5",
                 "pins": {"1": "BUCK_EN", "2": "GND", "3": "BUCK_SW", "4": "VCC_5V", "5": "BUCK_FB"}},
                {"ref": "L1", "symbol": "Inductor_L2", "value": "2.2uH", "footprint": "3012I",
                 "pins": {"1": "BUCK_SW", "2": "VCC_3V3"}},
                {"ref": "C5", "symbol": "CAP_C22", "value": "10uF/16V", "footprint": "0805C",
                 "pins": {"1": "GND", "2": "VCC_5V"}},
                {"ref": "C6", "symbol": "CAP_C22", "value": "22uF/10V", "footprint": "0805C",
                 "pins": {"1": "GND", "2": "VCC_3V3"}},
                {"ref": "R2", "symbol": "RES1_R1", "value": "100k", "footprint": "0402R",
                 "pins": {"1": "BUCK_EN", "2": "VCC_5V"}},
            ],
        }
        buck = layout_power_module_json(buck_spec, lib)
        tree = build_multi_page_design_xml(
            [ldo, buck],
            design_dsn_name=r"E:/_airbridge_temp/multi.dsn",
            symbol_library=lib,
        )
        root = tree.getroot()
        pages = root.findall("Schematic/Page")
        self.assertEqual([pg.find("Defn").attrib["name"] for pg in pages], ["P01_LDO_3V3", "P02_BUCK_3V3"])

        # Shared deduplicated <Cache>
        pkg_names = [pkg.find("Defn").attrib["name"] for pkg in root.findall("Cache/Package")]
        self.assertEqual(len(pkg_names), len(set(pkg_names)))
        g_names = [g.find("Defn").attrib["name"] for g in root.findall("Cache/GlobalSymbol")]
        self.assertEqual(len(g_names), len(set(g_names)))

        # Globally unique dbIds and valid MaxDbId
        db_ids = [int(el.attrib["dbId"]) for el in root.iter() if "dbId" in el.attrib]
        self.assertEqual(len(db_ids), len(set(db_ids)))
        max_db_id = int(root.find("Schematic/MaxDbId/Defn").attrib["val"])
        self.assertGreaterEqual(max_db_id, max(db_ids))

        # Occurrences cover every placed part across both pages
        occs = root.findall("Occurrences/InstOccurrence/InstOccurrence")
        self.assertEqual(len(occs), len(ldo.parts) + len(buck.parts))

        # Duplicate refdes across pages must be rejected
        with self.assertRaises(ValueError):
            build_multi_page_design_xml([ldo, ldo], design_dsn_name=r"E:/dup.dsn")


if __name__ == "__main__":
    main()
