# -*- coding: utf-8 -*-
"""Offline unit and Tcl 8.6 tests for Phase 1 XMATIC XML, IR, and layout builder."""
from __future__ import annotations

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

from capture_requests import CaptureTclOutcomeUnknown, CaptureTclResult  # noqa: E402
from capture_session import (  # noqa: E402
    CaptureAuthorizationError,
    CaptureConfig,
    CaptureSession,
    CaptureStateTransitionError,
    SessionManifest,
    SessionState,
)
from capture_xml import (  # noqa: E402
    DEFAULT_XMATIC_TEMPLATE_PATH,
    CaptureXmlCoordinator,
    CaptureXmlError,
    CaptureXmlOutcomeUnknown,
    parse_xmatic_result,
    render_xmatic_script,
)
from schematic_ir import (  # noqa: E402
    PageIR,
    PartSpec,
    SchematicIRError,
    build_ldo_minimal_power_ir,
    default_symbol_library,
    pin_world_point,
    reconcile_ir_with_inspect_json,
    validate_page_ir,
)
from schematic_xml import build_design_xml, extract_catalog  # noqa: E402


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


class CaptureXmlTests(TestCase):
    def test_render_xmatic_validation_and_gates(self):
        tpl = DEFAULT_XMATIC_TEMPLATE_PATH.read_text(encoding="utf-8")
        rendered = render_xmatic_script(
            tpl,
            action="xml2dsn",
            src=r"E:\_airbridge_temp\ldo.xml",
            dst=r"E:\_airbridge_temp\ldo.dsn",
            log=r"E:\_airbridge_temp\ldo.log",
        )
        self.assertNotIn("@ACTION@", rendered)
        self.assertNotIn("@SRC@", rendered)
        self.assertNotIn("@DST@", rendered)
        for kwargs in (
            dict(action="bad", src=r"E:\a.dsn", dst=r"E:\b.xml"),
            dict(action="dsn2xml", src=r"E:\a.xml", dst=r"E:\b.xml"),
            dict(action="xml2dsn", src=r"relative.xml", dst=r"E:\b.dsn"),
            dict(action="xml2dsn", src=r"E:\a.xml", dst=r"E:\b.dsn", overwrite_mode=2),
        ):
            with self.assertRaises(ValueError):
                render_xmatic_script(tpl, **kwargs)

        session = _ready_session()
        q = _FakeQueue(CaptureTclResult("r1", "0" * 64, True, "", ""))
        coord = CaptureXmlCoordinator(q, session)
        with self.assertRaises(CaptureAuthorizationError):
            coord.dsn_to_xml(r"E:\a.dsn", r"E:\b.xml", user_authorized=False)
        session.manifest.state = SessionState.ABSENT.value
        with self.assertRaises(CaptureStateTransitionError):
            coord.dsn_to_xml(r"E:\a.dsn", r"E:\b.xml", user_authorized=True)
        session.manifest.state = SessionState.READY.value
        unk = CaptureXmlCoordinator(_FakeQueue(CaptureTclOutcomeUnknown("t/o", "req-u")), session)
        with self.assertRaises(CaptureXmlOutcomeUnknown) as ctx:
            unk.xml_to_dsn(r"E:\a.xml", r"E:\b.dsn", user_authorized=True)
        self.assertEqual(ctx.exception.request_id, "req-u")

    def test_tcl_xmatic_ops_dsn2xml_xml2dsn_and_state_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src_dsn = base / "src.dsn"
            src_dsn.write_text("DSN", encoding="utf-8")
            out_xml = base / "out.xml"
            out_dsn = base / "re.dsn"
            log = base / "x.log"
            tcl = tkinter.Tcl()
            tcl.eval(
                """
set ::deleted [list]
proc DboTclHelper_sMakeCString { {val ""} } { return $val }
proc DboTclHelper_sGetConstCharPtr {cs} { return $cs }
proc makeSt {ok} {
    set s "ST_$ok"
    if {[llength [info commands $s]] == 0} {
        proc $s {m args} "
            if {\\$m eq {OK}} { return $ok }
            if {\\$m eq {Code}} { return [expr {$ok ? 0 : 42}] }
            if {\\$m eq {Message}} { return 0 }
            if {\\$m eq {-delete}} { lappend ::deleted ST_$ok; return 0 }
            return 0
        "
    }
    return $s
}
proc XMATIC_DSN2XML {src dst xsd log ow} {
    set f [open $dst w]; puts $f "<Design/>"; close $f
    set lf [open $log w]; puts $lf "DSN2XML OK"; close $lf
    return [makeSt 1]
}
proc XMATIC_XML2DSN {src dst ow preserve log tclout} {
    set f [open $dst w]; puts $f "NEWDSN"; close $f
    set lf [open $log w]; puts $lf "XML2DSN OK"; close $lf
    return [makeSt 1]
}
"""
            )
            tpl = DEFAULT_XMATIC_TEMPLATE_PATH.read_text(encoding="utf-8")
            s1 = render_xmatic_script(tpl, action="dsn2xml", src=str(src_dsn), dst=str(out_xml), log=str(log))
            r1 = parse_xmatic_result(tcl.eval(s1), request_id="r1")
            self.assertTrue(r1.ok)
            self.assertTrue(r1.state_ok)
            self.assertGreater(r1.dst_size, 0)
            self.assertIn("DSN2XML OK", r1.log_tail)

            s2 = render_xmatic_script(tpl, action="xml2dsn", src=str(out_xml), dst=str(out_dsn), log=str(log))
            r2 = parse_xmatic_result(tcl.eval(s2), request_id="r2")
            self.assertTrue(r2.ok)
            self.assertGreater(r2.dst_size, 0)
            self.assertIn("ST_1", tcl.eval("set ::deleted"))


class SchematicIrAndXmlTests(TestCase):
    def test_ldo_ir_pins_connect_to_wires_and_xml_roundtrips_catalog(self):
        page = build_ldo_minimal_power_ir()
        validate_page_ir(page)

        # Every non-NC pin hotspot must lie on at least one wire endpoint of the same net
        wire_endpoints_by_net: dict[str, set[tuple[int, int]]] = {}
        for w in page.wires:
            pts = wire_endpoints_by_net.setdefault(w.net, set())
            pts.add((w.x1, w.y1))
            pts.add((w.x2, w.y2))
        for part in page.parts:
            sym = page.symbols[part.symbol]
            for pin in sym.pins:
                net = part.pins[pin.number]
                if net.upper() == "NC":
                    continue
                pt = pin_world_point(part, pin)
                self.assertIn(
                    pt,
                    wire_endpoints_by_net.get(net, set()),
                    f"{part.ref}.{pin.number} ({net}) at {pt} is disconnected",
                )

        # Every global symbol hotspot must also match its net's wire endpoints
        for g in page.globals:
            self.assertIn((g.x, g.y), wire_endpoints_by_net.get(g.name, set()))

        tree = build_design_xml(page, design_dsn_name=r"E:\_airbridge_temp\ldo_3v3.dsn")
        root = tree.getroot()
        # Unique dbIds across all elements
        db_ids = [el.attrib["dbId"] for el in root.iter() if "dbId" in el.attrib]
        self.assertEqual(len(db_ids), len(set(db_ids)))
        # LDO_EN alias attached
        aliases = [el.attrib.get("name") for el in root.iter("Defn") if el.attrib.get("name") == "LDO_EN"]
        self.assertEqual(aliases, ["LDO_EN"])
        # Pin 4 NC marked IsNoConnect=1
        u1_nc = 0
        for pi in root.findall("Schematic/Page/PartInst"):
            ref = pi.find("Reference/Defn").attrib["name"]
            if ref == "U1":
                for pis in pi.findall("PortInstScalar"):
                    if pis.find("Defn").attrib["name"] == "NC":
                        u1_nc = int(pis.find("IsNoConnect/Defn").attrib["val"])
        self.assertEqual(u1_nc, 1)

        # MaxDbId present before <Page> and >= max assigned dbId
        sch_el = root.find("Schematic")
        self.assertEqual(sch_el[1].tag, "MaxDbId")
        self.assertGreaterEqual(int(sch_el[1].find("Defn").attrib["val"]), max(int(x) for x in db_ids))

        # PageDateTime contains full date + time strings matching Capture 17.2 exports
        pdt = root.find("Schematic/Page/PageDateTime/Defn").attrib
        self.assertIn("createTime", pdt)
        self.assertIn("modifyTime", pdt)
        self.assertNotEqual(pdt["createDate"], "0")

        # PortOccurrence uses pin names (matching Capture 17.2 XMATIC_DSN2XML round-trip)
        u1_occ_ports = [
            po.find("Defn").attrib["refPortName"]
            for po in root.findall("Occurrences/InstOccurrence/InstOccurrence/PortOccurrence")
        ]
        self.assertIn("VIN", u1_occ_ports)
        self.assertIn("VOUT", u1_occ_ports)

        # U1 value text placed above package to avoid overlapping bottom GND pin (pin 2)
        u1_spec = next(p for p in page.parts if p.ref == "U1")
        self.assertLess(u1_spec.val_offset[1], 0)
        self.assertLess(u1_spec.ref_offset[1], u1_spec.val_offset[1])

        with tempfile.TemporaryDirectory() as tmp:
            xml_path = Path(tmp) / "ldo.xml"
            tree.write(xml_path, encoding="utf-8", xml_declaration=True)
            cat = extract_catalog(xml_path)
            self.assertIn("LDO_SOT23_5", cat["packages"])
            self.assertIn("RES_V", cat["packages"])
            self.assertIn("CAP_V", cat["packages"])
            self.assertIn("VCC_BAR", cat["global_symbols"])
            self.assertIn("GND_POWER", cat["global_symbols"])
            self.assertEqual(cat["pages"][0]["part_count"], 6)

    def test_ir_validation_rejects_bad_parts(self):
        syms = default_symbol_library()
        bad = PageIR(
            schematic="Schematic",
            name="P1",
            symbols=syms,
            parts=(
                PartSpec("R1", "RES_V", "10k", "0402R", {"1": "A", "2": "B"}, 100, 100),
                PartSpec("R1", "RES_V", "10k", "", {"1": "A"}, 200, 100),
            ),
        )
        with self.assertRaises(SchematicIRError):
            validate_page_ir(bad)

    def test_reconcile_ir_with_inspect_json_exact_and_mismatch(self):
        page = build_ldo_minimal_power_ir()
        parts = [f"{page.name}|{p.ref}|{p.value}|{p.footprint}|{p.x},{p.y}|0" for p in page.parts]
        pins = [
            f"{page.name}|{p.ref}.{pin_num}={net}"
            for p in page.parts
            for pin_num, net in p.pins.items()
            if net.upper() != "NC"
        ]
        ok_res = reconcile_ir_with_inspect_json(page, {"parts": parts, "pins": pins})
        self.assertTrue(ok_res["ok"])
        self.assertEqual(ok_res["expected_pin_count"], 14)

        bad_pins = [x.replace("=LDO_EN", "=WRONG_NET") for x in pins]
        bad_res = reconcile_ir_with_inspect_json(page, {"parts": parts, "pins": bad_pins})
        self.assertFalse(bad_res["ok"])
        self.assertEqual(len(bad_res["pin_mismatches"]), 2)

        # Wire-hotspot fallback when standalone Capture session leaves pin->GetNet empty
        empty_pins = [f"{page.name}|{p.ref}.{pin_num}=" for p in page.parts for pin_num in p.pins]
        wires = [f"{page.name}|{w.x1},{w.y1}->{w.x2},{w.y2}|{w.net}" for w in page.wires]
        wh_ok = reconcile_ir_with_inspect_json(page, {"parts": parts, "pins": empty_pins, "wires": wires})
        self.assertTrue(wh_ok["ok"])
        self.assertEqual(wh_ok["mode"], "wire_hotspot")
        self.assertEqual(wh_ok["nc_violations"], [])

        # NC short detection on wire_hotspot fallback
        shorted_wires = wires + [f"{page.name}|540,290->560,290|BAD_SHORT"]
        wh_bad = reconcile_ir_with_inspect_json(page, {"parts": parts, "pins": empty_pins, "wires": shorted_wires})
        self.assertFalse(wh_bad["ok"])
        self.assertEqual(len(wh_bad["nc_violations"]), 1)


if __name__ == "__main__":
    main()
