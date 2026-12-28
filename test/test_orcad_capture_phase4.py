# -*- coding: utf-8 -*-
"""Offline unit and Tcl 8.6 tests for Phase 4 BOM export and XML2OLB support."""
from __future__ import annotations

import csv
import json
import sys
import tempfile
import tkinter
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_SCRIPTS = ROOT / "skill" / "orcad-capture" / "scripts"
if str(CAPTURE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(CAPTURE_SCRIPTS))

from capture_bom import (  # noqa: E402
    DEFAULT_BOM_TEMPLATE_PATH,
    CaptureBomCoordinator,
    CaptureBomOutcomeUnknown,
    group_bom_items,
    parse_bom_summary,
    render_bom_script,
    write_bom_csv,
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
from capture_xml import DEFAULT_XMATIC_TEMPLATE_PATH, render_xmatic_script  # noqa: E402
from schematic_library import CacheSymbolLibrary, build_library_xml, write_library_xml  # noqa: E402
from test_orcad_capture_phase2 import _SAMPLE_CACHE_XML  # noqa: E402


class _FakeQueue:
    def __init__(self, result):
        self.result = result

    def execute(self, script: str, *, user_authorized: bool = False, timeout_seconds: float = 60.0):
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


class CaptureBomTests(TestCase):
    def test_group_and_write_bom_csv_natural_sort(self):
        items = [
            {"refdes": "R10", "value": "10k", "footprint": "0402R", "part_number": "PN1", "package": "RES1_R1"},
            {"refdes": "R2", "value": "10k", "footprint": "0402R", "part_number": "PN1", "package": "RES1_R1"},
            {"refdes": "R1", "value": "10k", "footprint": "0402R", "part_number": "PN1", "package": "RES1_R1"},
            {"refdes": "C1", "value": "100nF", "footprint": "0402C", "part_number": "", "package": "CAP_C22"},
        ]
        grouped = group_bom_items(items)
        self.assertEqual(len(grouped), 2)
        self.assertEqual(grouped[0]["reference"], "C1")
        self.assertEqual(grouped[0]["quantity"], 1)
        self.assertEqual(grouped[1]["reference"], "R1,R2,R10")
        self.assertEqual(grouped[1]["quantity"], 3)

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "bom.csv"
            write_bom_csv(grouped, csv_path)
            with csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
                rows = list(csv.DictReader(fp))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[1]["reference"], "R1,R2,R10")

    def test_bom_gates_and_tcl_execution(self):
        tpl = DEFAULT_BOM_TEMPLATE_PATH.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            render_bom_script(tpl, out_json="relative.json")

        session = _ready_session()
        coord = CaptureBomCoordinator(_FakeQueue(CaptureTclResult("r1", "0" * 64, True, "", "")), session)
        with self.assertRaises(CaptureAuthorizationError):
            coord.export_bom(r"E:\bom.json", user_authorized=False)
        session.manifest.state = SessionState.ABSENT.value
        with self.assertRaises(CaptureStateTransitionError):
            coord.export_bom(r"E:\bom.json", user_authorized=True)
        session.manifest.state = SessionState.READY.value
        unk = CaptureBomCoordinator(_FakeQueue(CaptureTclOutcomeUnknown("t/o", "req-bom")), session)
        with self.assertRaises(CaptureBomOutcomeUnknown) as ctx:
            unk.export_bom(r"E:\bom.json", user_authorized=True)
        self.assertEqual(ctx.exception.request_id, "req-bom")

        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "bom.json"
            script = render_bom_script(tpl, out_json=str(out_json))
            tcl = tkinter.Tcl()
            tcl.eval(
                """
set ::IterDefs_SCHEMATICS 1
set ::DboSession_s_pDboSession SESS
proc DboSession {args} {}
proc SESS {m args} { if {$m eq {GetActiveDesign}} { return DSN }; return "" }
proc DboState {} { return ST }
proc ST {m args} { return 0 }
proc DboTclHelper_sMakeCString {{v ""}} { return $v }
proc DboTclHelper_sGetConstCharPtr {cs} { return $cs }
proc DboViewToDboSchematic {v} { return $v }
proc DSN {m args} {
    if {$m eq {GetName}} { return "E:/demo.dsn" }
    if {$m eq {IsModified}} { return 0 }
    if {$m eq {NewViewsIter}} { return VI }
    return ""
}
set ::vi_done 0
proc VI {m args} { if {!$::vi_done} { set ::vi_done 1; return SCH }; return NULL }
proc SCH {m args} { if {$m eq {GetName}} { return "Schematic" }; if {$m eq {NewPagesIter}} { return PI }; return "" }
set ::pi_done 0
proc PI {m args} { if {!$::pi_done} { set ::pi_done 1; return PG1 }; return NULL }
proc PG1 {m args} { if {$m eq {GetName}} { return "P01" }; if {$m eq {NewPartInstsIter}} { return PTI }; return "" }
set ::pti_done 0
proc PTI {m args} { if {!$::pti_done} { set ::pti_done 1; return U1 }; return NULL }
proc U1 {m args} { return "" }
proc delete_DboPagePartInstsIter {args} {}
proc delete_DboSchematicPagesIter {args} {}
proc delete_DboLibViewsIter {args} {}
"""
            )
            summary = parse_bom_summary(tcl.eval(script), request_id="r-bom")
            self.assertTrue(summary.ok)
            self.assertEqual(summary.page_count, 1)
            self.assertEqual(summary.item_count, 1)
            self.assertEqual(summary.is_modified_after, 0)
            data = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(data["items"]), 1)


class LibraryXmlAndXml2OlbTests(TestCase):
    def test_build_library_xml_and_render_xml2olb(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src = base / "cache.xml"
            src.write_text(_SAMPLE_CACHE_XML, encoding="utf-8")
            lib = CacheSymbolLibrary.from_xml(src)
            tree = build_library_xml(
                lib,
                olb_name=r"E:/_airbridge_temp/ai_power_lib.olb",
                package_names=["ET3417_SOT23-5_U2", "Inductor_L2", "CAP_C22"],
                global_symbol_names=["VCC_BAR", "GND_POWER"],
            )
            out_xml = base / "ai_power_lib.xml"
            write_library_xml(tree, out_xml)
            root = ET.parse(out_xml).getroot()
            self.assertEqual(root.tag, "Lib")
            self.assertEqual(len(root.findall("Package")), 3)
            self.assertEqual(len(root.findall("GlobalSymbol")), 2)

            tpl = DEFAULT_XMATIC_TEMPLATE_PATH.read_text(encoding="utf-8")
            rendered = render_xmatic_script(
                tpl,
                action="xml2olb",
                src=str(out_xml),
                dst=str(base / "ai_power_lib.olb"),
                log=str(base / "xml2olb.log"),
            )
            self.assertIn("xml2olb", rendered)
            self.assertIn("XMATIC_XML2OLB", rendered)


if __name__ == "__main__":
    main()
