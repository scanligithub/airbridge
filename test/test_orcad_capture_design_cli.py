#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline unit tests for schematic_opj.py, design_cli.py, and Ghostscript default."""
from __future__ import annotations

import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_ROOT = REPO_ROOT / "skill"
SKILL_SCRIPTS = SKILLS_ROOT / "orcad-capture" / "scripts"
for p in (str(SKILLS_ROOT), str(SKILL_SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import design_cli  # noqa: E402
from capture_pdf_export import CapturePdfExporter  # noqa: E402
from schematic_opj import make_opj_text, write_opj_file  # noqa: E402

SAMPLE_CACHE_XML = """<?xml version="1.0" encoding="UTF-8" standalone="no" ?>
<Design xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <Defn name="sample.dsn" objectType="SCHEMATIC" rootName="Schematic" />
  <DefaultValues />
  <Cache>
    <Defn />
    <GlobalSymbol>
      <Defn name="VCC_BAR" sourceLibName="CAPSYM.OLB" />
      <LibPart><NormalView><SymbolBBox><Defn x1="0" x2="20" y1="0" y2="10" /></SymbolBBox></NormalView></LibPart>
    </GlobalSymbol>
    <GlobalSymbol>
      <Defn name="GND_POWER" sourceLibName="CAPSYM.OLB" />
      <LibPart><NormalView><SymbolBBox><Defn x1="0" x2="20" y1="0" y2="10" /></SymbolBBox></NormalView></LibPart>
    </GlobalSymbol>
    <Package>
      <Defn alphabeticNumbering="2" isHomogeneous="1" name="ET3417_SOT23-5_U2" pcbFootprint="SOT-23-5" pcbLib="" refdesPrefix="U" sourceLibName="Z:\\CORP\\PROJECT.OLB" />
      <LibPart>
        <Defn CellName="ET3417_SOT23-5_U2" />
        <NormalView>
          <Defn suffix=".Normal" />
          <SymbolBBox><Defn x1="0" x2="60" y1="0" y2="70" /></SymbolBBox>
          <Rect><Defn fillStyle="0" hatchStyle="0" lineStyle="0" lineWidth="0" x1="0" x2="60" y1="0" y2="70" /></Rect>
          <SymbolPinScalar><Defn hotptX="-20" hotptY="50" name="EN" position="3" startX="0" startY="50" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="80" hotptY="50" name="FB" position="4" startX="60" startY="50" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="30" hotptY="90" name="GND" position="2" startX="30" startY="70" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="-20" hotptY="20" name="IN" position="0" startX="0" startY="20" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="80" hotptY="20" name="SW" position="1" startX="60" startY="20" type="4" visible="1" /></SymbolPinScalar>
        </NormalView>
        <PhysicalPart>
          <Defn />
          <PinNumber><Defn number="4" position="0" /></PinNumber>
          <PinNumber><Defn number="3" position="1" /></PinNumber>
          <PinNumber><Defn number="2" position="2" /></PinNumber>
          <PinNumber><Defn number="1" position="3" /></PinNumber>
          <PinNumber><Defn number="5" position="4" /></PinNumber>
        </PhysicalPart>
      </LibPart>
    </Package>
    <Package>
      <Defn alphabeticNumbering="2" isHomogeneous="1" name="Inductor_L2" pcbFootprint="3012I" pcbLib="" refdesPrefix="L" sourceLibName="Z:\\CORP\\PROJECT.OLB" />
      <LibPart>
        <Defn CellName="Inductor_L2" />
        <NormalView>
          <Defn suffix=".Normal" />
          <SymbolBBox><Defn x1="0" x2="40" y1="-10" y2="10" /></SymbolBBox>
          <SymbolPinScalar><Defn hotptX="-10" hotptY="0" name="1" position="0" startX="0" startY="0" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="50" hotptY="0" name="2" position="1" startX="40" startY="0" type="4" visible="1" /></SymbolPinScalar>
        </NormalView>
        <PhysicalPart>
          <Defn />
          <PinNumber><Defn number="1" position="0" /></PinNumber>
          <PinNumber><Defn number="2" position="1" /></PinNumber>
        </PhysicalPart>
      </LibPart>
    </Package>
    <Package>
      <Defn alphabeticNumbering="2" isHomogeneous="1" name="CAP_C22" pcbFootprint="0402C" pcbLib="" refdesPrefix="C" sourceLibName="Z:\\CORP\\PROJECT.OLB" />
      <LibPart>
        <Defn CellName="CAP_C22" />
        <NormalView>
          <Defn suffix=".Normal" />
          <SymbolBBox><Defn x1="0" x2="20" y1="0" y2="10" /></SymbolBBox>
          <SymbolPinScalar><Defn hotptX="10" hotptY="20" name="1" position="0" startX="10" startY="10" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="10" hotptY="-10" name="2" position="1" startX="10" startY="0" type="4" visible="1" /></SymbolPinScalar>
        </NormalView>
        <PhysicalPart>
          <Defn />
          <PinNumber><Defn number="1" position="0" /></PinNumber>
          <PinNumber><Defn number="2" position="1" /></PinNumber>
        </PhysicalPart>
      </LibPart>
    </Package>
    <Package>
      <Defn alphabeticNumbering="2" isHomogeneous="1" name="RES1_R1" pcbFootprint="0402R" pcbLib="" refdesPrefix="R" sourceLibName="Z:\\CORP\\PROJECT.OLB" />
      <LibPart>
        <Defn CellName="RES1_R1" />
        <NormalView>
          <Defn suffix=".Normal" />
          <SymbolBBox><Defn x1="0" x2="13" y1="0" y2="30" /></SymbolBBox>
          <SymbolPinScalar><Defn hotptX="10" hotptY="40" name="1" position="0" startX="10" startY="30" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="10" hotptY="-10" name="2" position="1" startX="10" startY="0" type="4" visible="1" /></SymbolPinScalar>
        </NormalView>
        <PhysicalPart>
          <Defn />
          <PinNumber><Defn number="1" position="0" /></PinNumber>
          <PinNumber><Defn number="2" position="1" /></PinNumber>
        </PhysicalPart>
      </LibPart>
    </Package>
  </Cache>
</Design>
"""


class SchematicOpjTests(unittest.TestCase):
    def test_make_opj_text_plain_sexp(self):
        text = make_opj_text("power_e2e", r"E:\_airbridge_temp\run1")
        self.assertTrue(text.startswith('(ExpressProject "power_e2e"\r\n'))
        self.assertIn(r'(File ".\power_e2e.dsn"', text)
        self.assertIn(r'(Path "Design Resources" "E:\_airbridge_temp\run1\power_e2e.dsn")', text)
        self.assertIn('(ISPCBBASICLICENSE "false")', text)

    def test_make_opj_text_validation(self):
        with self.assertRaises(ValueError):
            make_opj_text("", r"E:\_airbridge_temp\run1")
        with self.assertRaises(ValueError):
            make_opj_text("bad/stem", r"E:\_airbridge_temp\run1")
        with self.assertRaises(ValueError):
            make_opj_text("ok", r"relative\dir")

    def test_write_opj_file(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "sub" / "demo.opj"
            write_opj_file("demo", r"E:\_airbridge_temp\demo_dir", out)
            self.assertTrue(out.is_file())
            self.assertIn('(ExpressProject "demo"', out.read_text(encoding="utf-8"))


class DesignCliTests(unittest.TestCase):
    def test_export_active_design_defaults_to_ghostscript_pdf(self):
        sig = inspect.signature(CapturePdfExporter.export_active_design)
        self.assertEqual(sig.parameters["ps_driver"].default, "Ghostscript PDF")

    def test_catalog_query_returns_exact_symbols_and_pins(self):
        with tempfile.TemporaryDirectory() as td:
            cache_xml = Path(td) / "roundtrip.xml"
            cache_xml.write_text(SAMPLE_CACHE_XML, encoding="utf-8")
            res = design_cli.query_catalog(cache_xml, query="et3417")
            self.assertTrue(res["ok"])
            self.assertEqual(res["match_count"], 1)
            pkg = res["matches"][0]
            self.assertEqual(pkg["name"], "ET3417_SOT23-5_U2")
            self.assertEqual([p["number"] for p in pkg["pins"]], ["4", "3", "2", "1", "5"])

    def test_build_demo_local_only_generates_xml_opj_olb(self):
        with tempfile.TemporaryDirectory() as td:
            cache_xml = Path(td) / "roundtrip.xml"
            cache_xml.write_text(SAMPLE_CACHE_XML, encoding="utf-8")
            out_dir = Path(td) / "out"
            rc = design_cli.main(
                [
                    "build-demo",
                    "--cache-xml",
                    str(cache_xml),
                    "--out-dir",
                    str(out_dir),
                    "--export-olb",
                    "--local-only",
                ]
            )
            self.assertEqual(rc, 0)
            summary = json.loads((out_dir / "power_e2e_summary.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["pages"], ["P01_LDO_3V3", "P02_BUCK_1V8"])
            self.assertEqual(summary["expected_part_count"], 15)
            self.assertTrue(Path(summary["local_xml"]["path"]).is_file())
            self.assertTrue(Path(summary["local_opj"]["path"]).is_file())
            self.assertTrue(Path(summary["local_olb_xml"]["path"]).is_file())
            xml_text = Path(summary["local_xml"]["path"]).read_text(encoding="utf-8")
            self.assertIn("E:/_airbridge_temp/power_e2e_", xml_text)
            self.assertIn("<MaxDbId>", xml_text)

    def test_build_requires_authorize_without_local_only(self):
        with tempfile.TemporaryDirectory() as td:
            cache_xml = Path(td) / "roundtrip.xml"
            cache_xml.write_text(SAMPLE_CACHE_XML, encoding="utf-8")
            rc = design_cli.main(
                [
                    "build-demo",
                    "--cache-xml",
                    str(cache_xml),
                    "--out-dir",
                    str(Path(td) / "out"),
                ]
            )
            self.assertEqual(rc, 1)

    def test_build_from_custom_spec_json_local_only(self):
        with tempfile.TemporaryDirectory() as td:
            cache_xml = Path(td) / "roundtrip.xml"
            cache_xml.write_text(SAMPLE_CACHE_XML, encoding="utf-8")
            spec_path = Path(td) / "spec.json"
            spec_path.write_text(json.dumps(design_cli.build_demo_spec("custom_pwr")), encoding="utf-8")
            out_dir = Path(td) / "out"
            rc = design_cli.main(
                [
                    "build",
                    "--spec",
                    str(spec_path),
                    "--cache-xml",
                    str(cache_xml),
                    "--out-dir",
                    str(out_dir),
                    "--local-only",
                ]
            )
            self.assertEqual(rc, 0)
            summary = json.loads((out_dir / "custom_pwr_summary.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["stem"], "custom_pwr")

    def test_push_file_smart_routing_and_staging_cleanup(self):
        import hashlib
        from unittest import mock
        from capture_pdf_export import PushedFileResult

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            upload_dir = root / "staging"
            small_file = root / "small.opj"
            small_data = b"(ExpressProject)"
            small_file.write_bytes(small_data)
            small_sha = hashlib.sha256(small_data).hexdigest()

            big_file = root / "big.xml"
            big_data = b"X" * (120 * 1024)
            big_file.write_bytes(big_data)
            big_sha = hashlib.sha256(big_data).hexdigest()

            class _Prov:
                def __init__(self, supported=True):
                    self._supported = supported

                def supports_artifact_upload(self):
                    return self._supported

                def artifact_upload(self, **_kwargs):
                    raise AssertionError("should be patched")

            # 1) Small file (< 100 KiB) goes directly to push_remote_file
            with mock.patch(
                "design_cli.push_remote_file",
                return_value=PushedFileResult(str(small_file), r"E:\_airbridge_temp\sub\small.opj", len(small_data), small_sha, 1),
            ) as m_push, mock.patch("design_cli.try_artifact_upload_file") as m_fast:
                res = design_cli._push_file_smart(
                    _Prov(supported=True),
                    object(),
                    workspace_root=r"E:\_airbridge_temp",
                    workspace_id="ws-1",
                    local_path=small_file,
                    remote_path=r"E:\_airbridge_temp\sub\small.opj",
                    upload_dir=upload_dir,
                )
            self.assertEqual(res["method"], "workspace_write")
            self.assertEqual(res["chunks"], 1)
            m_fast.assert_not_called()
            m_push.assert_called_once()
            self.assertFalse(upload_dir.exists())

            # 2) Large file (>= 100 KiB) uses artifact_upload and cleans up staged copy
            seen_staged = []

            def _fake_fast(_prov, **kwargs):
                staged = upload_dir / kwargs["local_relative_path"]
                seen_staged.append(staged)
                self.assertTrue(staged.is_file())
                self.assertEqual(staged.read_bytes(), big_data)
                return {
                    "size_bytes": len(big_data),
                    "wire_bytes": 1234,
                    "sha256": big_sha,
                    "compression": "zlib",
                }

            with mock.patch("design_cli.try_artifact_upload_file", side_effect=_fake_fast), mock.patch(
                "design_cli.push_remote_file"
            ) as m_push:
                res = design_cli._push_file_smart(
                    _Prov(supported=True),
                    object(),
                    workspace_root=r"E:\_airbridge_temp",
                    workspace_id="ws-1",
                    local_path=big_file,
                    remote_path=r"E:\_airbridge_temp\sub\big.xml",
                    upload_dir=upload_dir,
                )
            self.assertEqual(res["method"], "artifact_upload")
            self.assertEqual(res["size"], len(big_data))
            self.assertEqual(res["wire_bytes"], 1234)
            self.assertEqual(res["sha256"], big_sha)
            self.assertEqual(res["compression"], "zlib")
            m_push.assert_not_called()
            self.assertFalse(seen_staged[0].exists())

            # 3) Large file when artifact_upload returns None -> cleans up and falls back
            with mock.patch("design_cli.try_artifact_upload_file", return_value=None), mock.patch(
                "design_cli.push_remote_file",
                return_value=PushedFileResult(str(big_file), r"E:\_airbridge_temp\sub\big.xml", len(big_data), big_sha, 5),
            ) as m_push:
                res = design_cli._push_file_smart(
                    _Prov(supported=True),
                    object(),
                    workspace_root=r"E:\_airbridge_temp",
                    workspace_id="ws-1",
                    local_path=big_file,
                    remote_path=r"E:\_airbridge_temp\sub\big.xml",
                    upload_dir=upload_dir,
                )
            self.assertEqual(res["method"], "workspace_write")
            self.assertEqual(res["chunks"], 5)
            m_push.assert_called_once()
            self.assertEqual(list(upload_dir.iterdir()), [])

            # 4) SHA-256 mismatch -> cleans up and raises RuntimeError
            with mock.patch(
                "design_cli.try_artifact_upload_file",
                return_value={"size_bytes": len(big_data), "sha256": "0" * 64},
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    design_cli._push_file_smart(
                        _Prov(supported=True),
                        object(),
                        workspace_root=r"E:\_airbridge_temp",
                        workspace_id="ws-1",
                        local_path=big_file,
                        remote_path=r"E:\_airbridge_temp\sub\big.xml",
                        upload_dir=upload_dir,
                    )
            self.assertIn("SHA-256 mismatch", str(ctx.exception))
            self.assertEqual(list(upload_dir.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
