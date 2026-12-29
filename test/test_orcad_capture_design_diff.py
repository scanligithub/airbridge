# -*- coding: utf-8 -*-
"""Unit tests for semantic Design Diff, Allegro netlist parsers, and pstswp wrapper."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_REPO = Path(__file__).resolve().parent.parent
_SCRIPTS = _REPO / "skill" / "orcad-capture" / "scripts"
_SKILLS = _REPO / "skill"
for _p in (str(_SKILLS), str(_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import capture_netlist  # noqa: E402
import design_cli  # noqa: E402
import design_diff  # noqa: E402
from capture_session import CaptureAuthorizationError  # noqa: E402


SAMPLE_PSTXNET = """FILE_TYPE = EXPANDEDNETLIST;
{ Using PSTWRITER 17.2.0 d001 on Dec-29-2026 at 17:16:18 }
NET_NAME
'UART_SEL'
 '@PROBE.SCHEMATIC1(SCH_1):UART_SEL':
 C_SIGNAL='@probe.schematic1(sch_1):uart_sel';
NODE_NAME\tJ46 3
 '@PROBE.SCHEMATIC1(SCH_1):INS115592429@CONNECTOR.CON8A.NORMAL(CHIPS)':
 '3':;
NODE_NAME\tR490 2
 '@PROBE.SCHEMATIC1(SCH_1):INS115592447@RK3588.R_3.NORMAL(CHIPS)':
 '2':;
NET_NAME
'GND'
 '@PROBE.SCHEMATIC1(SCH_1):GND':
 C_SIGNAL='@probe.schematic1(sch_1):gnd';
NODE_NAME\tR490 1
 '@PROBE.SCHEMATIC1(SCH_1):INS115592447@RK3588.R_3.NORMAL(CHIPS)':
 '1':;
"""

SAMPLE_PSTXPRT = """FILE_TYPE = EXPANDEDPARTLIST;
{ Using PSTWRITER 17.2.0 d001 }
DIRECTIVES
 PST_VERSION='PST_HDL_CENTRIC_VERSION_0';
 ROOT_DRAWING='PROBE';
 SOURCE_TOOL='CAPTURE_WRITER';
END_DIRECTIVES;

PART_NAME
 R490 'RES_0402_10K':;

SECTION_NUMBER 1
 '@PROBE.SCHEMATIC1(SCH_1):INS115592447@RK3588.R_3.NORMAL(CHIPS)':
 C_PATH='@probe.schematic1(sch_1):ins115592447',
 P_PATH='@probe.schematic1(sch_1):page1_ins115592447',
 PRIM_FILE='.\\pstchip.dat',
 SECTION='';

PART_NAME
 U7 'WX8128_BGA':;

SECTION_NUMBER 1
 '@PROBE.SCHEMATIC1(SCH_1):INS115213352@RK3588.WX8128.NORMAL(CHIPS)':
 PRIM_FILE='.\\pstchip.dat',
 SECTION='A';

SECTION_NUMBER 2
 '@PROBE.SCHEMATIC1(SCH_1):INS115213360@RK3588.WX8128.NORMAL(CHIPS)':
 PRIM_FILE='.\\pstchip.dat',
 SECTION='B';
"""

SAMPLE_PSTCHIP = """FILE_TYPE=LIBRARY_PARTS;
{ Using PSTWRITER 17.2.0 }
primitive 'RES_0402_10K';
  pin
    '1':
      PIN_NUMBER='(1)';
      PINUSE='UNSPEC';
    '2':
      PIN_NUMBER='(2)';
      PINUSE='UNSPEC';
  end_pin;
  body
    PART_NAME='RES_0402';
    JEDEC_TYPE='0402R';
    VALUE='10K';
  end_body;
end_primitive;
"""


class TestAllegroNetlistParsingAndDiff(unittest.TestCase):
    def test_parse_pstxnet_extracts_nodes_and_ins_ids(self) -> None:
        parsed = design_diff.parse_pstxnet(SAMPLE_PSTXNET)
        self.assertEqual(parsed["net_count"], 2)
        self.assertEqual(parsed["node_count"], 3)
        uart = parsed["nets"]["UART_SEL"]
        self.assertEqual(len(uart), 2)
        self.assertEqual(uart[0]["ref"], "J46")
        self.assertEqual(uart[0]["pin"], "3")
        self.assertEqual(uart[0]["ins_id"], "115592429")
        self.assertEqual(uart[1]["ref"], "R490")
        self.assertEqual(uart[1]["pin_name"], "2")

    def test_parse_pstxprt_handles_directives_and_multipart(self) -> None:
        parsed = design_diff.parse_pstxprt(SAMPLE_PSTXPRT)
        self.assertEqual(parsed["directives"]["ROOT_DRAWING"], "PROBE")
        self.assertEqual(parsed["part_count"], 2)
        self.assertEqual(parsed["section_count"], 3)
        self.assertEqual(parsed["parts"]["U7"]["device"], "WX8128_BGA")
        secs = [s["section"] for s in parsed["parts"]["U7"]["sections"]]
        self.assertEqual(secs, ["A", "B"])
        self.assertEqual(parsed["parts"]["R490"]["sections"][0]["ins_id"], "115592447")

    def test_parse_pstchip_extracts_pins_and_body(self) -> None:
        parsed = design_diff.parse_pstchip(SAMPLE_PSTCHIP)
        self.assertEqual(parsed["primitive_count"], 1)
        prim = parsed["primitives"]["RES_0402_10K"]
        self.assertEqual(len(prim["pins"]), 2)
        self.assertEqual(prim["body"]["JEDEC_TYPE"], "0402R")

    def test_read_text_auto_gb18030_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "gbk.dat"
            p.write_bytes("'中文网络'\n".encode("gb18030"))
            self.assertEqual(design_diff.read_text_auto(p), "'中文网络'\n")

    def test_diff_netlists_detects_pin_move_device_and_ins_id_drift(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d1 = Path(td) / "before"
            d2 = Path(td) / "after"
            d1.mkdir()
            d2.mkdir()
            (d1 / "pstxnet.dat").write_text(SAMPLE_PSTXNET, encoding="utf-8")
            (d1 / "pstxprt.dat").write_text(SAMPLE_PSTXPRT, encoding="utf-8")
            (d1 / "pstchip.dat").write_text(SAMPLE_PSTCHIP, encoding="utf-8")
            (d1 / "netlist.log").write_text("#1 WARNING(ORCAP-36042): pin rename\n", encoding="utf-8")

            after_xnet = SAMPLE_PSTXNET.replace("INS115592447", "INS999999999").replace(
                "NODE_NAME\tJ46 3", "NODE_NAME\tJ46 4"
            )
            after_xprt = SAMPLE_PSTXPRT.replace("INS115592447", "INS999999999").replace(
                "RES_0402_10K", "RES_0402_20K"
            )
            after_chip = SAMPLE_PSTCHIP.replace("RES_0402_10K", "RES_0402_20K")
            (d2 / "pstxnet.dat").write_text(after_xnet, encoding="utf-8")
            (d2 / "pstxprt.dat").write_text(after_xprt, encoding="utf-8")
            (d2 / "pstchip.dat").write_text(after_chip, encoding="utf-8")

            b = design_diff.load_allegro_netlist_dir(d1)
            a = design_diff.load_allegro_netlist_dir(d2)
            self.assertEqual(b["netlist_log"]["warning_count"], 1)
            self.assertEqual(b["netlist_log"]["error_count"], 0)

            diff = design_diff.diff_netlists(b, a)
            self.assertTrue(diff["has_breaking_changes"])
            self.assertEqual(diff["dbid_changed_refs"], ["R490"])
            self.assertEqual(diff["summary"]["changed_nets"], 1)
            self.assertEqual(diff["changed_parts"][0]["changes"]["device"]["after"], "RES_0402_20K")
            self.assertEqual(diff["added_primitives"], ["RES_0402_20K"])
            self.assertEqual(diff["removed_primitives"], ["RES_0402_10K"])

            md = design_diff.render_diff_markdown(diff)
            self.assertIn("BREAKING CHANGES DETECTED", md)
            self.assertIn("R490", md)
            self.assertIn("UART_SEL", md)


class TestSchemaV2DesignDiff(unittest.TestCase):
    def test_diff_design_reports_no_changes(self) -> None:
        doc = {
            "schema_version": 2,
            "path": r"E:\_airbridge_temp\a.dsn",
            "page_count": 1,
            "pages": [{"schematic": "S1", "page": "P1", "parts": 2, "pins": 4, "wires": 3}],
            "design_cache": {"cache_total": 10},
        }
        diff = design_diff.diff_design_reports(doc, doc)
        self.assertFalse(diff["has_breaking_changes"])
        self.assertEqual(diff["summary"]["changed_pages"], 0)
        self.assertEqual(diff["dbid_changed_refs"], [])

    def test_diff_design_reports_detects_pin_net_and_dbid_changes(self) -> None:
        before = {
            "schema_version": 2,
            "pages": [{"schematic": "S1", "page": "P1", "parts": 1, "pins": 2, "wires": 2}],
            "parts": [
                {
                    "schematic": "S1",
                    "page": "P1",
                    "ref": "R1",
                    "value": "10k",
                    "footprint": "0402R",
                    "db_id": 100,
                }
            ],
            "pins": [
                {"schematic": "S1", "page": "P1", "ref": "R1", "pin_number": "1", "net": "VCC_3V3", "is_nc": False}
            ],
            "offpages": [{"schematic": "S1", "page": "P1", "name": "SIG_A"}],
        }
        after = {
            "schema_version": 2,
            "pages": [{"schematic": "S1", "page": "P1", "parts": 1, "pins": 2, "wires": 2}],
            "parts": [
                {
                    "schematic": "S1",
                    "page": "P1",
                    "ref": "R1",
                    "value": "20k",
                    "footprint": "0402R",
                    "db_id": 200,
                }
            ],
            "pins": [
                {"schematic": "S1", "page": "P1", "ref": "R1", "pin_number": "1", "net": "VCC_1V8", "is_nc": False}
            ],
            "offpages": [{"schematic": "S1", "page": "P1", "name": "SIG_B"}],
        }
        diff = design_diff.diff_design_reports(before, after)
        self.assertTrue(diff["has_breaking_changes"])
        self.assertEqual(diff["dbid_changed_refs"], ["R1"])
        self.assertEqual(diff["changed_parts"][0]["changes"]["value"], {"before": "10k", "after": "20k"})
        self.assertEqual(diff["changed_pins"][0]["changes"]["net"], {"before": "VCC_3V3", "after": "VCC_1V8"})
        self.assertEqual(len(diff["connectivity"]["offpages"]["added"]), 1)
        self.assertEqual(len(diff["connectivity"]["offpages"]["removed"]), 1)

        md = design_diff.render_diff_markdown(diff)
        self.assertIn("Schema v2 Design Diff Report", md)
        self.assertIn("R1.1", md)
        self.assertIn("offpages", md)


class TestCaptureNetlistWrapper(unittest.TestCase):
    def test_requires_explicit_authorization(self) -> None:
        with self.assertRaises(CaptureAuthorizationError):
            capture_netlist.run_pstswp_export(
                mock.MagicMock(),
                r"E:\_airbridge_temp\n\a.dsn",
                r"E:\_airbridge_temp\n\allegro",
                user_authorized=False,
            )

    def test_build_command_uses_process_start_info_and_avoids_blacklist(self) -> None:
        cmd = capture_netlist.build_pstswp_command(
            r"E:\_airbridge_temp\n\a.dsn",
            r"E:\_airbridge_temp\n\allegro",
            timeout_seconds=60,
        )
        self.assertIn("System.Diagnostics.ProcessStartInfo", cmd)
        self.assertIn("-pst -d", cmd)
        self.assertNotIn("Format-Table", cmd)
        self.assertNotIn("format ", cmd.lower())

    def test_run_pstswp_export_parses_result(self) -> None:
        payload = {
            "ok": True,
            "exit_code": 0,
            "elapsed_ms": 9500,
            "staged_dsn": r"E:\_airbridge_temp\n\a.dsn",
            "out_dir": r"E:\_airbridge_temp\n\allegro",
            "files": {
                "pstxnet.dat": {"exists": True, "path": r"E:\_airbridge_temp\n\allegro\pstxnet.dat", "size": 100, "sha256": "a" * 64},
                "pstxprt.dat": {"exists": True, "path": r"E:\_airbridge_temp\n\allegro\pstxprt.dat", "size": 80, "sha256": "b" * 64},
                "pstchip.dat": {"exists": True, "path": r"E:\_airbridge_temp\n\allegro\pstchip.dat", "size": 60, "sha256": "c" * 64},
                "netlist.log": {"exists": True, "path": r"E:\_airbridge_temp\n\allegro\netlist.log", "size": 40, "sha256": "d" * 64},
            },
            "stdout_tail": "packaging the design view...",
            "stderr_tail": "",
        }
        adapter = mock.MagicMock()
        adapter.shell_execute.return_value = {
            "success": True,
            "result": {"exit_code": 0, "stdout": json.dumps(payload), "stderr": ""},
        }
        res = capture_netlist.run_pstswp_export(
            adapter,
            r"E:\_airbridge_temp\n\a.dsn",
            r"E:\_airbridge_temp\n\allegro",
            user_authorized=True,
        )
        self.assertTrue(res.ok)
        self.assertEqual(res.elapsed_ms, 9500)
        self.assertEqual(res.files["pstxnet.dat"]["size"], 100)


class TestDesignCliDiffAndNetlist(unittest.TestCase):
    def test_cli_diff_design_and_diff_netlist(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            b_json = root / "b.json"
            a_json = root / "a.json"
            out_j = root / "diff.json"
            out_m = root / "diff.md"
            b_json.write_text(json.dumps({"schema_version": 2, "pages": [{"schematic": "S", "page": "P1", "parts": 1}]}), encoding="utf-8")
            a_json.write_text(json.dumps({"schema_version": 2, "pages": [{"schematic": "S", "page": "P1", "parts": 2}]}), encoding="utf-8")
            rc = design_cli.main(
                ["diff-design", "--before", str(b_json), "--after", str(a_json), "--out-json", str(out_j), "--out-md", str(out_m)]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out_j.is_file())
            self.assertIn("Changed Pages", out_m.read_text(encoding="utf-8"))

            d1 = root / "n1"
            d2 = root / "n2"
            d1.mkdir()
            d2.mkdir()
            for d in (d1, d2):
                (d / "pstxnet.dat").write_text(SAMPLE_PSTXNET, encoding="utf-8")
                (d / "pstxprt.dat").write_text(SAMPLE_PSTXPRT, encoding="utf-8")
            out_nj = root / "ndiff.json"
            out_nm = root / "ndiff.md"
            rc2 = design_cli.main(
                ["diff-netlist", "--before-dir", str(d1), "--after-dir", str(d2), "--out-json", str(out_nj), "--out-md", str(out_nm)]
            )
            self.assertEqual(rc2, 0)
            parsed = json.loads(out_nj.read_text(encoding="utf-8"))
            self.assertFalse(parsed["has_breaking_changes"])
            self.assertIn("No breaking changes", out_nm.read_text(encoding="utf-8"))

    def test_cli_export_netlist_requires_authorize(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc = design_cli.main(
                ["export-netlist", "--dsn", r"E:\Board\A.DSN", "--out-dir", td]
            )
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
