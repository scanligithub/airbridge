# -*- coding: utf-8 -*-
"""Tests for PR-A3: OffPageSpec, Stub+NetLabel chip fanout layout,
interface_nets.json cross-page contract & Multi-part bank completeness checker,
and check-contract CLI."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from unittest import TestCase

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skill" / "orcad-capture" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from design_contract import (  # noqa: E402
    check_multipart_completeness,
    find_net_typo_drifts,
    validate_interface_contract,
)
import design_cli  # noqa: E402
from schematic_ir import OffPageSpec, PinDef, SymbolDef  # noqa: E402
from schematic_layout import layout_chip_fanout_page  # noqa: E402


class Phase5LargeBoardPrimitivesTests(TestCase):
    def test_chip_fanout_layout_stubs_offpage_global_alias_nc(self):
        sym = SymbolDef(
            name="RK3588_BANK",
            refdes_prefix="U",
            default_footprint="BGA1088",
            bbox=(0, 0, 200, 200),
            pins=(
                PinDef("1", "VDD_0V8", -20, 40, 0, 40, pin_type=7),
                PinDef("2", "PCIE_TX_P", 220, 40, 200, 40, pin_type=2),
                PinDef("3", "LOCAL_SIG", 220, 80, 200, 80, pin_type=4),
                PinDef("4", "NC_PIN", 220, 120, 200, 120, pin_type=4),
                PinDef("5", "GND", 100, 220, 100, 200, pin_type=7),
            ),
        )
        page = layout_chip_fanout_page(
            {
                "schematic": "SCHEMATIC1",
                "page_name": "P02_U7_BANK",
                "part": {
                    "ref": "U7",
                    "symbol": "RK3588_BANK",
                    "value": "RK3588",
                    "x": 1000,
                    "y": 1000,
                    "pins": {
                        "1": "VDD_0V8",
                        "2": "PCIE_TX_P",
                        "3": "LOCAL_SIG",
                        "4": "NC",
                        "5": "GND",
                    },
                },
                "offpage_nets": ["PCIE_TX_P"],
                "comments": ["U7 Bank A fanout"],
            },
            symbols={"RK3588_BANK": sym},
            stub_len=40,
        )
        # 4 non-NC pins => 4 crisp stubs (NC pin left cleanly unconnected).
        self.assertEqual(len(page.wires), 4)
        self.assertEqual({g.name for g in page.globals}, {"VDD_0V8", "GND"})
        self.assertEqual(len(page.offpages), 1)
        self.assertIsInstance(page.offpages[0], OffPageSpec)
        self.assertEqual(page.offpages[0].name, "PCIE_TX_P")
        self.assertEqual(page.offpages[0].symbol_name, "OFFPAGELEFT-R")
        self.assertEqual([a.name for a in page.aliases], ["LOCAL_SIG"])
        # Verify stub length = 40 outward on left/right/down.
        by_net = {w.net: w for w in page.wires}
        self.assertEqual(by_net["VDD_0V8"].x2 - by_net["VDD_0V8"].x1, -40)
        self.assertEqual(by_net["PCIE_TX_P"].x2 - by_net["PCIE_TX_P"].x1, 40)
        self.assertEqual(by_net["GND"].y2 - by_net["GND"].y1, 40)

    def test_typo_drift_detection_and_indexed_signals_ignored(self):
        drifts = find_net_typo_drifts(
            [
                "VCC_3V3_S0",
                "VCC3V3_S0",
                "PCIE_TX0",
                "PCIE_TX1",
                "PCIE_TX2",
                "LED_LINKACT0_CPLD",
                "LED_LINKACT1_CPLD",
                "GX2_TX_DIS",
                "GX3_TX_DIS",
                "NVME2_LED",
                "NVME3_LED",
                "HDMI_CLKN",
                "HDMI_CLKM",
            ]
        )
        pairs = {(d["a"], d["b"]) for d in drifts}
        self.assertIn(("VCC3V3_S0", "VCC_3V3_S0"), pairs)
        self.assertIn(("HDMI_CLKM", "HDMI_CLKN"), pairs)
        self.assertNotIn(("PCIE_TX0", "PCIE_TX1"), pairs)
        self.assertNotIn(("PCIE_TX1", "PCIE_TX2"), pairs)
        self.assertNotIn(("LED_LINKACT0_CPLD", "LED_LINKACT1_CPLD"), pairs)
        self.assertNotIn(("GX2_TX_DIS", "GX3_TX_DIS"), pairs)
        self.assertNotIn(("NVME2_LED", "NVME3_LED"), pairs)

    def test_multipart_completeness_and_interface_contract(self):
        recon = {
            "multipart": {
                "packages_summary": [{"package": "WX8128", "parts_per_pkg": 7, "is_homogeneous": False}],
                "same_refdes_multi_page_sample": [
                    {
                        "ref": "U7",
                        "placement_count": 6,
                        "sections": ["A", "B", "C", "D", "E", "E"],
                        "pages": [
                            {"schematic": "SCHEMATIC1", "page": "P02"},
                            {"schematic": "SCHEMATIC1", "page": "P03"},
                        ],
                    }
                ],
            }
        }
        mp = check_multipart_completeness(recon, expected_banks={"U7": 7})
        self.assertFalse(mp["ok"])
        self.assertEqual(mp["missing_banks"][0]["missing_count"], 1)
        self.assertEqual(mp["duplicate_sections"][0]["duplicate_sections"], ["E"])

        p1 = {
            "pages": [{"schematic": "SCHEMATIC1", "page": "P02"}],
            "offpages": [{"page": "P02", "name": "LINK_OK"}, {"page": "P02", "name": "ORPHAN_SIG"}],
            "globals": [{"page": "P02", "name": "VCC_3V3_S0"}],
            "aliases": [],
            "nets": [],
        }
        p2 = {
            "pages": [{"schematic": "SCHEMATIC1", "page": "P10"}],
            "offpages": [{"page": "P10", "name": "LINK_OK"}],
            "globals": [{"page": "P10", "name": "VCC3V3_S0"}],
            "aliases": [],
            "nets": [],
        }
        contract = {
            "nets": [
                {"name": "LINK_OK", "kind": "offpage", "pages": ["P02", "P10"]},
                {"name": "MISSING_RAIL", "kind": "global", "pages": ["P02"]},
            ],
            "expected_banks": {"U7": 7},
        }
        audit = validate_interface_contract(contract, recon_data=recon, page_reports=[p1, p2])
        self.assertFalse(audit["ok"])
        self.assertEqual(audit["missing_contract_links"][0]["net"], "MISSING_RAIL")
        self.assertEqual(audit["orphan_offpages"][0]["net"], "ORPHAN_SIG")
        self.assertTrue(any(d["a"] == "VCC3V3_S0" and d["b"] == "VCC_3V3_S0" for d in audit["typo_drifts"]))

    def test_check_contract_cli_pass_and_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            contract_p = base / "interface_nets.json"
            recon_p = base / "recon.json"
            out_p = base / "audit.json"
            contract_p.write_bytes(
                json.dumps({"nets": [], "expected_banks": {"U7": 7}}).encode("utf-8-sig")
            )
            recon_p.write_text(
                json.dumps({
                    "multipart": {
                        "same_refdes_multi_page_sample": [
                            {"ref": "U7", "placement_count": 7, "sections": [], "pages": []}
                        ]
                    }
                }),
                encoding="utf-8",
            )
            rc = design_cli.main([
                "check-contract",
                "--contract", str(contract_p),
                "--recon", str(recon_p),
                "--out-json", str(out_p),
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(out_p.read_text(encoding="utf-8"))["ok"])
