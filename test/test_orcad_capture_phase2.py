# -*- coding: utf-8 -*-
"""Offline unit tests for Phase 2: 429 submit backoff, real cache symbols, and auto-layout."""
from __future__ import annotations

import json
import ntpath
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import TestCase, main

ROOT = Path(__file__).resolve().parents[1]
CAPTURE_SCRIPTS = ROOT / "skill" / "orcad-capture" / "scripts"
if str(CAPTURE_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(CAPTURE_SCRIPTS))

from airbridge_client import AirBridgeHTTPError  # noqa: E402
from capture_requests import CaptureTclOutcomeUnknown, CaptureTclQueue  # noqa: E402
from capture_session import (  # noqa: E402
    CaptureConfig,
    CaptureSession,
    SessionManifest,
    SessionState,
)
from schematic_ir import pin_world_point, reconcile_ir_with_inspect_json, validate_page_ir  # noqa: E402
from schematic_layout import layout_power_module_json  # noqa: E402
from schematic_library import CacheSymbolLibrary, SymbolLibraryError  # noqa: E402
from schematic_xml import build_design_xml, write_design_xml  # noqa: E402


_SAMPLE_CACHE_XML = """<?xml version="1.0" encoding="UTF-8" standalone="no" ?>
<Design xmlns:xsd="http://www.w3.org/2001/XMLSchema" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <Defn name="sample.dsn" objectType="SCHEMATIC" rootName="Schematic" useExplicitDbId="1" />
  <DefaultValues />
  <Cache>
    <Defn />
    <GlobalSymbol>
      <Defn name="VCC_BAR" sourceLibName="C:\\Cadence\\CAPSYM.OLB" />
      <SymbolPinScalar><Defn hotptX="10" hotptY="10" name="VCC" position="0" startX="10" startY="0" type="7" visible="0" /></SymbolPinScalar>
    </GlobalSymbol>
    <GlobalSymbol>
      <Defn name="GND_POWER" sourceLibName="C:\\Cadence\\CAPSYM.OLB" />
      <SymbolPinScalar><Defn hotptX="10" hotptY="0" name="GND" position="0" startX="10" startY="0" type="7" visible="0" /></SymbolPinScalar>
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
          <SymbolBBox><Defn x1="0" x2="40" y1="0" y2="20" /></SymbolBBox>
          <Arc><Defn endX="10" endY="0" lineStyle="0" lineWidth="0" startX="0" startY="0" x1="0" x2="10" y1="-5" y2="5" /></Arc>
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
          <SymbolBBox><Defn x1="0" x2="21" y1="0" y2="10" /></SymbolBBox>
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
      <Defn alphabeticNumbering="2" isHomogeneous="1" name="RES1_R1" pcbFootprint="1206R" pcbLib="" refdesPrefix="R" sourceLibName="Z:\\CORP\\PROJECT.OLB" />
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


class _RateLimitFakeClient:
    def __init__(self, *, fail_shell_once: bool = True, fail_fs_once: bool = True, fail_code: str = "AGENT_RATE_LIMITED", fail_status: int = 429):
        self.fail_shell_once = fail_shell_once
        self.fail_fs_once = fail_fs_once
        self.fail_code = fail_code
        self.fail_status = fail_status
        self.shell_ids: list[str] = []
        self.fs_ids: list[str] = []
        self._buf: dict[str, bytes] = {}
        self._shell_failed = False
        self._fs_failed = False

    def _rate_err(self):
        return AirBridgeHTTPError(
            self.fail_status,
            {"error": {"code": self.fail_code, "retry_after_seconds": 1.5}},
        )

    def shell_execute(self, command: str, *, shell="powershell", task_timeout_seconds=60, async_mode=False, request_id=None):
        self.shell_ids.append(request_id)
        if self.fail_shell_once and not self._shell_failed:
            self._shell_failed = True
            raise self._rate_err()
        import base64, hashlib, re
        b64s = [base64.b64decode(x).decode("utf-8") for x in re.findall(r"FromBase64String\('([^']+)'\)", command)]
        if "CreateNew" in command:
            p = b64s[0]
            self._buf[ntpath.normcase(p)] = b""
            return {
                "request_id": request_id,
                "state": "completed",
                "result": {
                    "success": True,
                    "exit_code": 0,
                    "stdout": json.dumps({"path": p, "created": True, "length": 0}),
                },
            }
        # Publish command
        staging_p = next((x for x in b64s if x.endswith(".tmp")), "")
        req_p = next((x for x in b64s if x.endswith(".req")), "")
        data = self._buf.get(ntpath.normcase(staging_p), b"")
        return {
            "request_id": request_id,
            "state": "completed",
            "result": {
                "success": True,
                "exit_code": 0,
                "stdout": json.dumps({
                    "path": req_p,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "length": len(data),
                    "published": True,
                }),
            },
        }

    def filesystem(self, action: str, payload: dict, *, timeout_seconds=60):
        import base64
        cid = payload.get("request_id")
        self.fs_ids.append(cid)
        if self.fail_fs_once and not self._fs_failed:
            self._fs_failed = True
            raise self._rate_err()
        p = payload["path"]
        chunk = base64.b64decode(payload["content"])
        k = ntpath.normcase(p)
        self._buf[k] = self._buf.get(k, b"") + chunk
        return {"success": True, "path": p, "size": len(self._buf[k])}


def _ready_session() -> tuple[CaptureConfig, CaptureSession]:
    cfg = CaptureConfig(
        api_base_url="http://127.0.0.1:8888",
        capture_exe_path=r"D:\Cadence\SPB_17.2\tools\bin\capture.exe",
        cap_autoload_dir=r"D:\Cadence\SPB_17.2\tools\capture\tclscripts\capAutoLoad",
        expected_capture_version="17.2-2016",
        expected_tcl_version="8.6.0",
        remote_session_root=r"E:\_airbridge_temp\capture_sessions",
        shell_timeout_seconds=30,
    )
    m = SessionManifest.create(cfg)
    m.state = SessionState.READY.value
    m.pid = 1234
    m.capture_version = "17.2-2016"
    m.tcl_version = "8.6.0"
    m.process_started_at_utc = "2026-12-28T01:00:00Z"
    m.remote_session_dir = rf"E:\_airbridge_temp\capture_sessions\{m.session_id}"
    return cfg, CaptureSession(m, cfg)


class RateLimitSubmitBackoffTests(TestCase):
    def test_submit_retries_429_reusing_exact_request_ids(self):
        cfg, session = _ready_session()
        client = _RateLimitFakeClient(fail_shell_once=True, fail_fs_once=True)
        sleeps: list[float] = []
        with tempfile.TemporaryDirectory() as tmp:
            mpath = Path(tmp) / "manifest.json"
            session.manifest.save(mpath)
            queue = CaptureTclQueue(
                client,
                session,
                cfg,
                mpath,
                sleep_fn=sleeps.append,
                max_rate_limit_retries=3,
            )
            req = queue.submit("concat ok", user_authorized=True)
            self.assertTrue(req.request_id)
            self.assertEqual(sleeps, [1.5, 1.5])
            # First shell call retried with the exact same request_id
            self.assertEqual(client.shell_ids[0], client.shell_ids[1])
            # First chunk upload retried with the exact same request_id
            self.assertEqual(client.fs_ids[0], client.fs_ids[1])

    def test_submit_does_not_retry_non_429_errors(self):
        cfg, session = _ready_session()
        client = _RateLimitFakeClient(
            fail_shell_once=True,
            fail_fs_once=False,
            fail_code="AGENT_SCOPE_DENIED",
            fail_status=403,
        )
        sleeps: list[float] = []
        with tempfile.TemporaryDirectory() as tmp:
            mpath = Path(tmp) / "manifest.json"
            session.manifest.save(mpath)
            queue = CaptureTclQueue(client, session, cfg, mpath, sleep_fn=sleeps.append)
            with self.assertRaises(CaptureTclOutcomeUnknown):
                queue.submit("concat ok", user_authorized=True)
            self.assertEqual(sleeps, [])
            self.assertEqual(len(client.shell_ids), 1)


class CacheLibraryAndAutoLayoutTests(TestCase):
    def _load_lib(self) -> CacheSymbolLibrary:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "cache.xml"
            p.write_text(_SAMPLE_CACHE_XML, encoding="utf-8")
            return CacheSymbolLibrary.from_xml(p)

    def test_cache_library_parses_real_pin_order_and_filters(self):
        lib = self._load_lib()
        self.assertEqual(len(lib.package_names), 4)
        self.assertTrue(lib.has_global_symbol("VCC_BAR"))
        self.assertTrue(lib.has_global_symbol("GND_POWER"))
        u2 = lib.get_symbol_def("ET3417_SOT23-5_U2")
        # Pins sorted strictly by position 0..4 with authentic PhysicalPart numbers
        self.assertEqual([p.number for p in u2.pins], ["4", "3", "2", "1", "5"])
        self.assertEqual([p.name for p in u2.pins], ["IN", "SW", "GND", "EN", "FB"])
        self.assertEqual(len(lib.find_packages(prefix="U", pin_count=5)), 1)
        cat = lib.compact_catalog()
        self.assertEqual(cat["total_packages"], 4)
        with self.assertRaises(SymbolLibraryError):
            lib.get_package("NON_EXISTENT")

    def test_auto_layout_buck_power_module_and_xml_embedding(self):
        lib = self._load_lib()
        spec = {
            "schematic": "Schematic",
            "page_name": "P01_BUCK_3V3",
            "vin_net": "VCC_5V",
            "vout_net": "VCC_3V3",
            "gnd_net": "GND",
            "core_ref": "U1",
            "comments": ["ET3417 5V -> 3.3V Buck Demo (Real Cache Symbols)"],
            "parts": [
                {"ref": "U1", "symbol": "ET3417_SOT23-5_U2", "value": "ET3417", "footprint": "SOT-23-5",
                 "pins": {"1": "BUCK_EN", "2": "GND", "3": "BUCK_SW", "4": "VCC_5V", "5": "BUCK_FB"}},
                {"ref": "L1", "symbol": "Inductor_L2", "value": "2.2uH", "footprint": "3012I",
                 "pins": {"1": "BUCK_SW", "2": "VCC_3V3"}},
                {"ref": "C1", "symbol": "CAP_C22", "value": "10uF/16V", "footprint": "0805C",
                 "pins": {"1": "GND", "2": "VCC_5V"}},
                {"ref": "C2", "symbol": "CAP_C22", "value": "100nF/16V", "footprint": "0402C",
                 "pins": {"1": "GND", "2": "VCC_5V"}},
                {"ref": "C3", "symbol": "CAP_C22", "value": "22uF/10V", "footprint": "0805C",
                 "pins": {"1": "GND", "2": "VCC_3V3"}},
                {"ref": "C4", "symbol": "CAP_C22", "value": "100nF/16V", "footprint": "0402C",
                 "pins": {"1": "GND", "2": "VCC_3V3"}},
                {"ref": "R1", "symbol": "RES1_R1", "value": "100k", "footprint": "0402R",
                 "pins": {"1": "BUCK_EN", "2": "VCC_5V"}},
                {"ref": "R2", "symbol": "RES1_R1", "value": "453k", "footprint": "0402R",
                 "pins": {"1": "BUCK_FB", "2": "VCC_3V3"}},
                {"ref": "R3", "symbol": "RES1_R1", "value": "100k", "footprint": "0402R",
                 "pins": {"1": "GND", "2": "BUCK_FB"}},
            ],
        }
        page = layout_power_module_json(spec, lib)
        validate_page_ir(page)

        # Every placed part lies on the 10-unit grid and connects every pin to same-net wire endpoints
        wire_pts: dict[str, set[tuple[int, int]]] = {}
        for w in page.wires:
            wire_pts.setdefault(w.net, set()).update(((w.x1, w.y1), (w.x2, w.y2)))
        for p in page.parts:
            self.assertEqual(p.x % 10, 0)
            self.assertEqual(p.y % 10, 0)
            sym = page.symbols[p.symbol]
            for pin in sym.pins:
                net = p.pins[pin.number]
                self.assertIn(pin_world_point(p, pin), wire_pts.get(net, set()), f"{p.ref}.{pin.number} ({net}) disconnected")

        # L1 value text sits clear above the inductor arc and BUCK_SW alias
        l1 = next(p for p in page.parts if p.ref == "L1")
        self.assertLessEqual(l1.val_offset[1], -18)
        self.assertLess(l1.ref_offset[1], l1.val_offset[1])

        # Verify wire_hotspot reconciliation passes 100%
        insp = {
            "parts": [f"{page.name}|{p.ref}|{p.value}|{p.footprint}|{p.x},{p.y}|0" for p in page.parts],
            "pins": [f"{page.name}|{p.ref}.{num}=" for p in page.parts for num in p.pins],
            "wires": [f"{page.name}|{w.x1},{w.y1}->{w.x2},{w.y2}|{w.net}" for w in page.wires],
        }
        rec = reconcile_ir_with_inspect_json(page, insp)
        self.assertTrue(rec["ok"])

        # Real <Arc> graphic from Inductor_L2 must be embedded verbatim into <Cache>
        tree = build_design_xml(page, design_dsn_name=r"E:/_airbridge_temp/buck.dsn", symbol_library=lib)
        root = tree.getroot()
        self.assertIsNotNone(root.find("Cache/Package/LibPart/NormalView/Arc"))
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "buck.xml"
            write_design_xml(tree, out)
            parsed = ET.parse(out).getroot()
            self.assertEqual(parsed.find("Schematic")[1].tag, "MaxDbId")


if __name__ == "__main__":
    main()
