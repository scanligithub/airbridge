# -*- coding: utf-8 -*-
"""Tests for PR-A2: GBK/GB18030 encoding-safe sanitization & streaming XML parsing."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest import TestCase

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skill" / "orcad-capture" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from schematic_library import CacheSymbolLibrary  # noqa: E402
from xml_stream import (  # noqa: E402
    decode_and_sanitize_xml_bytes,
    extract_catalog_streaming,
    iter_cache_elements,
)


_SAMPLE_XML_TEMPLATE = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Design>\n'
    '  <DefaultValues><Defn foo="bar"/></DefaultValues>\n'
    '  <Cache>\n'
    '    <Package>\n'
    '      <Defn name="RK3588_SOC" refdesPrefix="U" pcbFootprint="BGA1088" '
    'sourceLibName="{lib_path}"/>\n'
    '      <LibPart>\n'
    '        <NormalView>\n'
    '          <SymbolBBox><Defn x1="0" y1="0" x2="100" y2="100"/></SymbolBBox>\n'
    '          <SymbolPinScalar>\n'
    '            <Defn name="VDD_0V8" position="1" hotptX="0" hotptY="20" startX="20" startY="20" type="7"/>\n'
    '          </SymbolPinScalar>\n'
    '        </NormalView>\n'
    '      </LibPart>\n'
    '    </Package>\n'
    '    <GlobalSymbol>\n'
    '      <Defn name="GND_POWER" sourceLibName="C:\\lib\\capsym.olb"/>\n'
    '      <SymbolPinScalar><Defn hotptX="10" hotptY="0"/></SymbolPinScalar>\n'
    '    </GlobalSymbol>\n'
    '  </Cache>\n'
    '  <Schematic>\n'
    '    <Defn name="SCHEMATIC1"/>\n'
    '    <Page>\n'
    '      <Defn name="P29_WIFI/BD_GPS"/>\n'
    '      <PageSize><Defn val="B"/></PageSize>\n'
    '      <PageSizeInfo><Defn IsMetric="0" width="15200" height="9700"/></PageSizeInfo>\n'
    '      <PartInst/><PartInst/>\n'
    '    </Page>\n'
    '  </Schematic>\n'
    '</Design>\n'
)


class XmlStreamTests(TestCase):
    def test_gbk_bytes_claiming_utf8_and_illegal_control_chars(self):
        xml_text = _SAMPLE_XML_TEMPLATE.format(lib_path=r"E:\RK3588智能盒子\soc.olb")
        # Inject illegal XML 1.0 control chars (\x01, \x0b) and encode as GBK while claiming UTF-8!
        raw_gbk = (xml_text.replace("foo=\"bar\"", "foo=\"bar\x01\x0b\"")).encode("gb18030")
        cleaned, detected = decode_and_sanitize_xml_bytes(raw_gbk)
        self.assertEqual(detected, "gb18030")
        self.assertNotIn("\x01", cleaned)
        self.assertNotIn("\x0b", cleaned)
        self.assertIn("RK3588智能盒子", cleaned)

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mixed.xml"
            p.write_bytes(raw_gbk)
            cat = extract_catalog_streaming(p)
            self.assertEqual(cat["detected_encoding"], "gb18030")
            self.assertIn("RK3588_SOC", cat["packages"])
            self.assertEqual(cat["packages"]["RK3588_SOC"]["source_lib"], r"E:\RK3588智能盒子\soc.olb")
            self.assertEqual(cat["pages"][0]["schematic"], "SCHEMATIC1")
            self.assertEqual(cat["pages"][0]["name"], "P29_WIFI/BD_GPS")
            self.assertEqual(cat["pages"][0]["part_count"], 2)

            lib = CacheSymbolLibrary.from_xml(p)
            self.assertTrue(lib.has_package("RK3588_SOC"))
            self.assertTrue(lib.has_global_symbol("GND_POWER"))
            self.assertEqual(lib.get_package("RK3588_SOC").source_lib, r"E:\RK3588智能盒子\soc.olb")

    def test_iter_cache_elements_yields_expected_kinds(self):
        xml_text = _SAMPLE_XML_TEMPLATE.format(lib_path=r"C:\lib\soc.olb")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "clean.xml"
            p.write_text(xml_text, encoding="utf-8")
            kinds = [kind for kind, _elem in iter_cache_elements(p)]
            self.assertEqual(kinds, ["DefaultValues", "Package", "GlobalSymbol"])
