# -*- coding: utf-8 -*-
"""Tests for large-page primitives: chip_fanout, OffPage, TitleBlock, Functional Box, Bus."""
from __future__ import annotations

import json
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import TestCase

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skill" / "orcad-capture" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import design_cli  # noqa: E402
from schematic_ir import BusSpec, OffPageSpec, PageIR, SchematicIRError, validate_page_ir  # noqa: E402
from schematic_library import CacheSymbolLibrary  # noqa: E402
from schematic_xml import build_multi_page_design_xml  # noqa: E402

_SAMPLE_CACHE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<Design>
  <Cache>
    <Defn />
    <GlobalSymbol><Defn name="VCC_BAR" sourceLibName="C:/capsym.olb" /><NormalView><Defn suffix="" /><SymbolPinScalar><Defn hotptX="0" hotptY="0" name="VCC_BAR" position="0" startX="0" startY="0" type="7" visible="0" /></SymbolPinScalar></NormalView></GlobalSymbol>
    <GlobalSymbol><Defn name="GND_POWER" sourceLibName="C:/capsym.olb" /><NormalView><Defn suffix="" /><SymbolPinScalar><Defn hotptX="0" hotptY="0" name="GND_POWER" position="0" startX="0" startY="0" type="7" visible="0" /></SymbolPinScalar></NormalView></GlobalSymbol>
    <Package>
      <Defn name="SOC_MINI" sourceLibName="C:/lib.olb" />
      <LibPart>
        <Defn name="SOC_MINI.Normal" />
        <NormalView>
          <Defn suffix="" />
          <SymbolDisplayProp><Defn name="Part Reference" locX="0" locY="0" /></SymbolDisplayProp>
          <SymbolUserProp><Defn name="PCB Footprint" val="QFN16" /></SymbolUserProp>
          <SymbolBBox><Defn x1="0" x2="100" y1="0" y2="80" /></SymbolBBox>
          <SymbolPinScalar><Defn hotptX="-20" hotptY="20" name="VDD" position="0" startX="0" startY="20" type="7" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="-20" hotptY="40" name="GND" position="1" startX="0" startY="40" type="7" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="120" hotptY="20" name="UART_TX" position="2" startX="100" startY="20" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="120" hotptY="40" name="UART_RX" position="3" startX="100" startY="40" type="4" visible="1" /></SymbolPinScalar>
          <SymbolPinScalar><Defn hotptX="120" hotptY="60" name="LOCAL_SIG" position="4" startX="100" startY="60" type="4" visible="1" /></SymbolPinScalar>
        </NormalView>
      </LibPart>
    </Package>
  </Cache>
</Design>
"""


class LargePagePrimitivesTests(TestCase):
    def test_chip_fanout_offpage_bus_box_titleblock_xml(self):
        with tempfile.TemporaryDirectory() as td:
            cache_xml = Path(td) / "cache.xml"
            cache_xml.write_text(_SAMPLE_CACHE_XML, encoding="utf-8")
            lib = CacheSymbolLibrary.from_xml(cache_xml)

            spec = {
                "schematic": "SCHEMATIC1",
                "pages": [
                    {
                        "kind": "chip_fanout",
                        "page_name": "P01_SOC_IO",
                        "power_nets": ["VCC_3V3"],
                        "offpage_nets": ["UART_TX", "UART_RX"],
                        "part": {
                            "ref": "U1A",
                            "symbol": "SOC_MINI",
                            "value": "RK3588_MINI",
                            "footprint": "QFN16",
                            "x": 2000,
                            "y": 2000,
                            "pins": {
                                "VDD": "VCC_3V3",
                                "GND": "GND",
                                "UART_TX": "UART_TX",
                                "UART_RX": "UART_RX",
                                "LOCAL_SIG": "LOCAL_SIG",
                            },
                        },
                        "buses": [{"name": "DATA[0..7]", "x1": 2400, "y1": 1800, "x2": 2400, "y2": 2400}],
                        "bus_entries": [{"bus_x": 2400, "bus_y": 2000, "end_x": 2380, "end_y": 2020}],
                        "boxes": [{"x1": 1800, "y1": 1700, "x2": 2600, "y2": 2500, "label": "SOC CORE"}],
                        "title_block": {
                            "title": "主控IO扇出页",
                            "doc_number": "SCH-001",
                            "rev": "V2",
                            "date": "2026-12-29",
                        },
                    }
                ],
            }
            pages = design_cli.compile_pages_from_spec(spec, lib)
            self.assertEqual(len(pages), 1)
            pg = pages[0]
            self.assertEqual(len(pg.offpages), 2)
            self.assertEqual(len(pg.buses), 1)
            self.assertEqual(len(pg.bus_entries), 1)
            self.assertEqual(len(pg.boxes), 1)
            self.assertIsNotNone(pg.title_block)
            self.assertEqual(pg.title_block.page_num, "1")
            self.assertEqual(pg.title_block.total_pages, "1")

            tree = build_multi_page_design_xml(
                pages,
                design_dsn_name="E:/_airbridge_temp/large.dsn",
                schematic_name="SCHEMATIC1",
                symbol_library=lib,
            )
            root = tree.getroot()
            cache = root.find("Cache")
            op_syms = cache.findall("OffPageSymbol")
            # Two OffPages both use OFFPAGELEFT-R -> deduplicated to 1 Cache symbol
            self.assertEqual(len(op_syms), 1)
            self.assertEqual(op_syms[0].find("Defn").attrib["name"], "OFFPAGELEFT-R")
            # dsn.xsd forbids <NormalView> inside <OffPageSymbol>
            self.assertIsNone(op_syms[0].find("NormalView"))
            self.assertIsNotNone(op_syms[0].find("SymbolPinScalar"))

            page_el = root.find(".//Page")
            self.assertEqual(len(page_el.findall("OffPageConnector")), 2)
            net_buses = page_el.findall("NetBus")
            self.assertEqual(len(net_buses), 1)
            self.assertEqual(net_buses[0].find("Defn").attrib["name"], "DATA[0..7]")
            self.assertEqual(len(net_buses[0].findall("WireBus")), 1)
            self.assertEqual(len(page_el.findall("BusEntry")), 1)
            # 1 functional box + 1 title block border
            self.assertEqual(len(page_el.findall("GraphicBoxInst")), 2)
            comment_texts = [c.find("Defn").attrib["name"] for c in page_el.findall("GraphicCommentTextInst")]
            self.assertIn("SOC CORE", comment_texts)
            self.assertTrue(any("主控IO扇出页" in t for t in comment_texts))
            self.assertTrue(any("SCH-001" in t and "V2" in t for t in comment_texts))

            # Verify build CLI works end-to-end in --local-only mode
            spec_path = Path(td) / "spec.json"
            spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
            rc = design_cli.main([
                "build",
                "--spec", str(spec_path),
                "--cache-xml", str(cache_xml),
                "--out-dir", str(Path(td) / "out"),
                "--stem", "soc_fanout_test",
                "--local-only",
            ])
            self.assertEqual(rc, 0)

    def test_validate_rejects_diagonal_bus_and_empty_offpage(self):
        with self.assertRaises(SchematicIRError):
            validate_page_ir(
                PageIR(schematic="S", name="P", buses=(BusSpec("D[0..7]", 0, 0, 100, 100),))
            )
        with self.assertRaises(SchematicIRError):
            validate_page_ir(
                PageIR(schematic="S", name="P", offpages=(OffPageSpec("", 0, 0),))
            )
