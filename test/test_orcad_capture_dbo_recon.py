# -*- coding: utf-8 -*-
"""Tests for PR-A1: pure-Dbo read-only recon (Schema v2), safe DSN staging,
standalone Win32 modal dialog probe, and design_cli recon-dsn wiring."""
from __future__ import annotations

import ast
import json
import sys
import tempfile
import tkinter
from pathlib import Path
from unittest import TestCase

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skill" / "orcad-capture" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from capture_dbo_inspect import (  # noqa: E402
    DEFAULT_DBO_INSPECT_TEMPLATE_PATH,
    CaptureDboInspectCoordinator,
    CaptureDboInspectError,
    CaptureDboInspectOutcomeUnknown,
    build_stage_dsn_command,
    check_lck_delta,
    is_win_path_under_root,
    render_inspect_design_script,
    stage_dsn_copy,
    validate_ascii_staging_root,
)
from capture_dialog_probe import (  # noqa: E402
    CaptureModalDialogDetected,
    build_dialog_probe_command,
    inspect_capture_dialogs,
    is_modal_dialog_window,
    parse_dialog_probe_response,
    raise_if_modal_dialog,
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
import design_cli  # noqa: E402


def _ready_session() -> CaptureSession:
    cfg = CaptureConfig(
        api_base_url="http://127.0.0.1:8888",
        remote_session_root=r"E:\_airbridge_temp\capture_sessions",
        shell_timeout_seconds=30,
    )
    m = SessionManifest.create(cfg)
    m.state = SessionState.READY.value
    return CaptureSession(m, cfg)


class _FakeQueue:
    def __init__(self, outcome):
        self.outcome = outcome
        self.scripts = []

    def execute(self, script, *, user_authorized=False, timeout_seconds=60.0):
        self.scripts.append(script)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class _FakeAdapter:
    def __init__(self, responses):
        self.responses = list(responses)
        self.commands = []

    def shell_execute(
        self,
        command,
        *,
        shell="powershell",
        task_timeout_seconds=30,
        async_mode=False,
        request_id=None,
    ):
        self.commands.append(
            {
                "command": command,
                "shell": shell,
                "task_timeout_seconds": task_timeout_seconds,
                "async_mode": async_mode,
                "request_id": request_id,
            }
        )
        return self.responses.pop(0)


# Mock Dbo environment modeling an Altium-imported multi-page RK3588-style board.
_MOCK_DBO_TCL = r'''
proc DboTclHelper_sMakeCString {{val ""}} {
    set id "cstr_[incr ::_cid]"
    set ::_cstr($id) $val
    return $id
}
proc DboTclHelper_sGetConstCharPtr {cs} {
    if {[info exists ::_cstr($cs)]} { return $::_cstr($cs) }
    return ""
}
proc DboTclHelper_sGetCPointX {pt} { return [lindex $pt 0] }
proc DboTclHelper_sGetCPointY {pt} { return [lindex $pt 1] }
proc DboTclHelper_sCreateSession {} { return "mock_sess" }
proc DboTclHelper_sDeleteSession {s} {}
proc DboViewToDboSchematic {v} { return $v }
proc DboPartInstToDboPlacedInst {p} { return $p }
proc DboBaseObjectToDboLibObject {o} { return $o }
proc DboLibObjectToDboPackage {o} { return $o }
proc delete_DboLibViewsIter {i} {}
proc delete_DboSchematicPagesIter {i} {}
proc delete_DboPagePartInstsIter {i} {}
proc delete_DboPartInstPinsIter {i} {}
proc delete_DboPageWiresIter {i} {}
proc delete_DboPageGlobalsIter {i} {}
proc delete_DboPageOffPageConnectorsIter {i} {}
proc delete_DboPagePortsIter {i} {}
proc delete_DboLibCachesIter {i} {}
proc delete_DboPartInstOccurrencesIter {i} {}

set ::IterDefs_SCHEMATICS 1
set ::IterDefs_ALL 0

proc DboState {} {
    set id "st_[incr ::_sid]"
    proc $id {cmd args} {
        if {$cmd eq "OK"} { return 1 }
        if {$cmd eq "-delete"} { return "" }
        return 0
    }
    return $id
}

proc _makeIter {name items} {
    set ::_iter($name) $items
    set ::_idx($name) 0
    proc $name {cmd args} [string map [list @N@ $name] {
        set lst $::_iter(@N@)
        set i $::_idx(@N@)
        if {$i >= [llength $lst]} { return "NULL" }
        set item [lindex $lst $i]
        incr ::_idx(@N@)
        return $item
    }]
    return $name
}

proc DboPageNetsIter {iterName page mode} {
    set ::_iter($iterName) $::_pageNets($page)
    set ::_idx($iterName) 0
    proc $iterName {cmd args} [string map [list @N@ $iterName] {
        set lst $::_iter(@N@)
        set i $::_idx(@N@)
        if {$i >= [llength $lst]} { return "NULL" }
        set item [lindex $lst $i]
        incr ::_idx(@N@)
        return $item
    }]
}

proc DboWireAliasesIter {iterName wire} {
    set lst [expr {[info exists ::_wireAliases($wire)] ? $::_wireAliases($wire) : [list]}]
    set ::_iter($iterName) $lst
    set ::_idx($iterName) 0
    proc $iterName {cmd args} [string map [list @N@ $iterName] {
        set lst $::_iter(@N@)
        set i $::_idx(@N@)
        if {$i >= [llength $lst]} { return "NULL" }
        set item [lindex $lst $i]
        incr ::_idx(@N@)
        return $item
    }]
}

proc mock_sess {cmd args} {
    if {$cmd eq "GetDesignAndSchematics"} {
        set cs [lindex $args 0]
        set ::_openedPath $::_cstr($cs)
        return "mock_design"
    }
    if {$cmd eq "CreateLib"} {
        set cs [lindex $args 0]
        set ::_createdLibPath $::_cstr($cs)
        return "mock_lib"
    }
    if {$cmd eq "MarkAllLibForSave"} { incr ::_markSaveCount; return "" }
    if {$cmd eq "SaveLib"} {
        set fh [open $::_createdLibPath w]
        puts -nonewline $fh "OLB:$::_copiedPkg"
        close $fh
        return ""
    }
    if {$cmd eq "RemoveLib"} { incr ::_removeLibCount; return "" }
    if {$cmd eq "RemoveDesign"} {
        incr ::_removedCount
        return ""
    }
    return "NULL"
}

proc mock_lib {cmd args} {
    if {$cmd eq "CopyPackageAll"} {
        set ::_copiedPkg $::_cstr([lindex $args 1])
        return ""
    }
    return ""
}

proc mock_design {cmd args} {
    if {$cmd eq "GetName"} { set ::_cstr([lindex $args 0]) $::_designReportedPath; return 1 }
    if {$cmd eq "IsModified"} { return 0 }
    if {$cmd eq "GetRoot"} { return "sch_main" }
    if {$cmd eq "NewCachesIter"} { return [_makeIter "it_cache" {cache_u1 cache_u1_dup cache_cn}] }
    if {$cmd eq "NewViewsIter"} { return [_makeIter "it_sch" {sch_main sch_sub}] }
    return "NULL"
}

proc _defObj {name body} {
    set ::_obj($name) $body
    proc $name {cmd args} [string map [list @N@ $name] {
        set d $::_obj(@N@)
        if {[dict exists $d "str:$cmd"]} {
            set ::_cstr([lindex $args 0]) [dict get $d "str:$cmd"]
            return 1
        }
        if {$cmd eq "GetEffectivePropStringValue"} {
            set key $::_cstr([lindex $args 0])
            set outCs [lindex $args 1]
            if {[dict exists $d "prop:$key"]} {
                set ::_cstr($outCs) [dict get $d "prop:$key"]
            } else {
                set ::_cstr($outCs) ""
            }
            return [DboState]
        }
        if {[dict exists $d "val:$cmd"]} { return [dict get $d "val:$cmd"] }
        if {[dict exists $d "iter:$cmd"]} {
            return [_makeIter "it_${cmd}_[incr ::_itid]" [dict get $d "iter:$cmd"]]
        }
        return "NULL"
    }]
}

_defObj cache_u1 [dict create "val:GetObjectType" 31 "str:GetName" "RK3588_SOC" "str:GetSourceLibName" "E:/RK3588\u667a\u80fd\u76d2\u5b50/soc.olb" "val:GetPartCount" 3 "val:IsHomogeneous" 0]
_defObj cache_u1_dup [dict create "val:GetObjectType" 31 "str:GetName" "RK3588_SOC" "str:GetSourceLibName" "E:/RK3588\u667a\u80fd\u76d2\u5b50/soc.olb" "val:GetPartCount" 3 "val:IsHomogeneous" 0]
_defObj cache_cn [dict create "val:GetObjectType" 31 "str:GetName" "CAP_0402" "str:GetSourceLibName" "C:/lib/passive.olb" "val:GetPartCount" 1 "val:IsHomogeneous" 1]

_defObj sch_main [dict create "str:GetName" "SCHEMATIC1" "iter:NewPagesIter" {pg_wifi pg_hdmi}]
_defObj sch_sub  [dict create "str:GetName" "SUB_PWR" "iter:NewPagesIter" {pg_cn}]

_defObj pg_wifi [dict create "str:GetName" "P29_WIFI/BD_GPS" "iter:NewPartInstsIter" {p_u1a p_hb} "iter:NewWiresIter" {w1} "iter:NewGlobalsIter" {g1} "iter:NewOffPageConnectorsIter" {op1} "iter:NewPortsIter" {pt1}]
_defObj pg_hdmi [dict create "str:GetName" "P35_HDMI OUT" "iter:NewPartInstsIter" {p_u1b} "iter:NewWiresIter" {w2} "iter:NewGlobalsIter" {} "iter:NewOffPageConnectorsIter" {op2} "iter:NewPortsIter" {}]
_defObj pg_cn   [dict create "str:GetName" "\u7535\u6e90\u9875:\u4e3b\u4f9b\u7535" "iter:NewPartInstsIter" {p_c1} "iter:NewWiresIter" {} "iter:NewGlobalsIter" {g2} "iter:NewOffPageConnectorsIter" {} "iter:NewPortsIter" {}]

_defObj dev_a [dict create "str:GetDesignator" "A"]
_defObj dev_b [dict create "str:GetDesignator" "B"]
_defObj p_u1a [dict create "str:GetReference" "U1A" "str:GetPartValue" "RK3588_\u4e3b\u82af" "str:GetPackageName" "RK3588_SOC" "val:GetDevice" "dev_a" "prop:PCB Footprint" "BGA1088" "prop:Source Library" "E:/RK3588\u667a\u80fd\u76d2\u5b50/soc.olb" "val:GetLocation" {105 200} "val:GetRotation" 0 "iter:NewPinsIter" {pin_vdd pin_io} "iter:NewOccurrencesIter" {occ_1}]
_defObj p_u1b [dict create "str:GetReference" "U1A" "str:GetPartValue" "RK3588" "str:GetPackageName" "RK3588_SOC" "val:GetDevice" "dev_b" "prop:PCB Footprint" "BGA1088" "val:GetLocation" {300 400} "val:GetRotation" 0 "iter:NewPinsIter" {pin_io2} "iter:NewOccurrencesIter" {}]
_defObj p_hb  [dict create "str:GetReference" "HB1" "str:GetPartValue" "PWR_BLK" "str:GetPackageName" "BLK" "val:GetContentsView" "sch_sub" "val:GetLocation" {100 100} "val:GetRotation" 0 "iter:NewPinsIter" {} "iter:NewOccurrencesIter" {}]
_defObj p_c1  [dict create "str:GetReference" "C1" "str:GetPartValue" "10uF" "str:GetPackageName" "CAP_0402" "prop:PCB Footprint" "0402" "val:GetLocation" {500 600} "val:GetRotation" 0 "iter:NewPinsIter" {} "iter:NewOccurrencesIter" {}]

_defObj occ_1 [dict create "prop:Part Reference" "U10A"]

_defObj pin_vdd [dict create "str:GetPinNumber" "A1" "str:GetPinName" "VDD_0V8" "str:GetNetName" "VDD_0V8" "val:GetPinType" 7 "val:GetIsVisible" 0 "val:GetIsNoConnect" 0 "val:GetHotSpot" {105 210}]
_defObj pin_io  [dict create "str:GetPinNumber" "B2" "str:GetPinName" "WIFI_TX" "str:GetNetName" "WIFI/TX_N" "val:GetPinType" 4 "val:GetIsVisible" 1 "val:GetIsNoConnect" 0 "val:GetHotSpot" {120 220}]
_defObj pin_io2 [dict create "str:GetPinNumber" "C3" "str:GetPinName" "HDMI_P" "str:GetNetName" "HDMI_TX0+" "val:GetPinType" 4 "val:GetIsVisible" 1 "val:GetIsNoConnect" 0 "val:GetHotSpot" {310 410}]

_defObj w1 [dict create "str:GetNetName" "WIFI/TX_N" "val:GetObjectType" "DboBus" "val:GetStartPoint" {120 220} "val:GetEndPoint" {225 220}]
_defObj w2 [dict create "str:GetNetName" "HDMI_TX0+" "val:GetObjectType" "DboWire" "val:GetStartPoint" {310 410} "val:GetEndPoint" {410 410}]
_defObj g1 [dict create "str:GetName" "VCC_3V3" "val:GetLocation" {10 20}]
_defObj g2 [dict create "str:GetName" "GND" "val:GetLocation" {30 40}]
_defObj op1 [dict create "str:GetName" "WIFI_OFFPAGE" "val:GetLocation" {50 60}]
_defObj op2 [dict create "str:GetName" "HDMI_OFFPAGE" "val:GetLocation" {70 80}]
_defObj pt1 [dict create "str:GetName" "HIER_PORT_1" "val:GetLocation" {90 100}]
_defObj al1 [dict create "str:GetName" "ALIAS_WIFI" "val:GetLocation" {120 220}]
_defObj n1 [dict create "str:GetNetName" "WIFI/TX_N"]
_defObj n2 [dict create "str:GetNetName" "电源网络"]
_defObj n3 [dict create "str:GetNetName" "HDMI_TX0+"]

set ::_pageNets(pg_wifi) {n1 n2}
set ::_pageNets(pg_hdmi) {n3}
set ::_pageNets(pg_cn) {}
set ::_wireAliases(w1) {al1}
set ::_removedCount 0
'''


class CaptureDboInspectTests(TestCase):
    def test_staging_containment_and_no_opj_copy(self):
        self.assertTrue(is_win_path_under_root(r"E:\_airbridge_temp\recon\a.dsn", r"E:\_airbridge_temp\recon"))
        self.assertFalse(is_win_path_under_root(r"E:\_airbridge_temp\recon_evil\a.dsn", r"E:\_airbridge_temp\recon"))
        self.assertFalse(is_win_path_under_root(r"E:\_airbridge_temp\recon\..\secret\a.dsn", r"E:\_airbridge_temp\recon"))
        self.assertEqual(validate_ascii_staging_root(r"E:\_airbridge_temp\recon\\"), r"E:\_airbridge_temp\recon")
        with self.assertRaises(ValueError):
            validate_ascii_staging_root("E:\\RK3588智能盒子\\staging")

        cmd, staged_dsn = build_stage_dsn_command(
            r"E:\RK3588智能盒子\RK3588_WX8116-SCH-V2T.DSN",
            r"E:\_airbridge_temp\recon",
            staged_stem="rk_copy",
        )
        self.assertEqual(staged_dsn, r"E:\_airbridge_temp\recon\rk_copy.dsn")
        self.assertNotIn(".opj", cmd.lower())
        self.assertIn("Get-FileHash", cmd)
        self.assertIn("stage_copy_hash_mismatch", cmd)

        # Auth gate
        with self.assertRaises(CaptureAuthorizationError):
            stage_dsn_copy(_FakeAdapter([]), r"E:\a\b.dsn", r"E:\_t", user_authorized=False)

        # SHA-256 verification + lck delta
        adapter = _FakeAdapter([
            {
                "success": True,
                "result": {
                    "exit_code": 0,
                    "stdout": json.dumps({
                        "ok": True,
                        "src": r"E:\RK3588智能盒子\RK3588_WX8116-SCH-V2T.DSN",
                        "dst": r"E:\_airbridge_temp\recon\rk_copy.dsn",
                        "src_size": 100,
                        "dst_size": 100,
                        "src_sha256": "a" * 64,
                        "dst_sha256": "a" * 64,
                        "orig_lcks": [],
                    }),
                },
            },
            {
                "success": True,
                "result": {
                    "exit_code": 0,
                    "stdout": json.dumps({"ok": True, "lcks": ["evil.lck"]}),
                },
            },
        ])
        staged = stage_dsn_copy(
            adapter,
            r"E:\RK3588智能盒子\RK3588_WX8116-SCH-V2T.DSN",
            r"E:\_airbridge_temp\recon",
            staged_stem="rk_copy",
            user_authorized=True,
        )
        self.assertEqual(staged.src_sha256, "a" * 64)
        lck = check_lck_delta(adapter, staged.original_dir, staged.original_lcks_before)
        self.assertFalse(lck["ok"])
        self.assertEqual(lck["new_lcks"], ["evil.lck"])

    def test_render_validation_and_coordinator_gates(self):
        tpl = DEFAULT_DBO_INSPECT_TEMPLATE_PATH.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            render_inspect_design_script(
                tpl,
                dsn_path=r"E:\RK3588\orig.dsn",
                dst_json=r"E:\_t\out.json",
                staging_root=r"E:\_t",
            )
        with self.assertRaises(ValueError):
            render_inspect_design_script(
                tpl,
                dsn_path=r"E:\_t\a.dsn",
                dst_json=r"E:\_t\out.json",
                staging_root=r"E:\_t",
                mode="bogus",
            )
        session = _ready_session()
        q = _FakeQueue(CaptureTclResult("r1", "0" * 64, True, "", ""))
        coord = CaptureDboInspectCoordinator(q, session)
        with self.assertRaises(CaptureAuthorizationError):
            coord.inspect_dsn(
                dsn_path=r"E:\_t\a.dsn", dst_json=r"E:\_t\o.json", staging_root=r"E:\_t", user_authorized=False
            )
        session.manifest.state = SessionState.ABSENT.value
        with self.assertRaises(CaptureStateTransitionError):
            coord.inspect_dsn(
                dsn_path=r"E:\_t\a.dsn", dst_json=r"E:\_t\o.json", staging_root=r"E:\_t", user_authorized=True
            )
        session.manifest.state = SessionState.READY.value
        unk = CaptureDboInspectCoordinator(_FakeQueue(CaptureTclOutcomeUnknown("t/o", "req-u")), session)
        with self.assertRaises(CaptureDboInspectOutcomeUnknown) as ctx:
            unk.inspect_dsn(
                dsn_path=r"E:\_t\a.dsn", dst_json=r"E:\_t\o.json", staging_root=r"E:\_t", user_authorized=True
            )
        self.assertEqual(ctx.exception.request_id, "req-u")

    def test_tcl_staging_escape_denied_and_schema_v2_recon_and_page_filter(self):
        tpl = DEFAULT_DBO_INSPECT_TEMPLATE_PATH.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            staging = base / "staging"
            staging.mkdir()
            dsn_file = staging / "rk.dsn"
            dsn_file.write_text("DSN", encoding="utf-8")
            out_recon = staging / "recon.json"
            out_page = staging / "page.json"

            # 1) DboDesign::GetName pointing OUTSIDE staging MUST abort without writing JSON!
            tcl = tkinter.Tcl()
            tcl.eval(_MOCK_DBO_TCL)
            tcl.setvar("_designReportedPath", str(base / "outside_original.dsn").replace("\\", "/"))
            escape_script = render_inspect_design_script(
                tpl,
                dsn_path=str(dsn_file),
                dst_json=str(staging / "should_not_exist.json"),
                staging_root=str(staging),
                mode="recon",
            )
            env_escape = tcl.eval(escape_script)
            self.assertIn("AB_CAPTURE_DBO_INSPECT_V2", env_escape)
            self.assertFalse((staging / "should_not_exist.json").exists())
            self.assertEqual(int(tcl.getvar("_removedCount")), 1)
            from capture_dbo_inspect import parse_inspect_design_result
            parsed_esc = parse_inspect_design_result(env_escape, request_id="r-esc")
            self.assertFalse(parsed_esc.ok)
            self.assertFalse(parsed_esc.staging_assert_ok)
            self.assertIn("staging_escape_denied", parsed_esc.error)

            # 2) Valid staging path -> full Schema v2 recon covering all 6 Altium dimensions!
            tcl.setvar("_designReportedPath", str(dsn_file).replace("\\", "/"))
            recon_script = render_inspect_design_script(
                tpl,
                dsn_path=str(dsn_file),
                dst_json=str(out_recon),
                staging_root=str(staging),
                mode="recon",
            )
            env_recon = tcl.eval(recon_script)
            parsed_recon = parse_inspect_design_result(env_recon, request_id="r-recon")
            self.assertTrue(parsed_recon.ok)
            self.assertTrue(parsed_recon.staging_assert_ok)
            self.assertEqual(parsed_recon.schema_version, 2)
            self.assertEqual(parsed_recon.is_modified_before, 0)
            self.assertEqual(parsed_recon.is_modified_after, 0)
            self.assertTrue(parsed_recon.is_hierarchical)
            self.assertEqual(parsed_recon.hidden_power_pin_count, 1)
            self.assertEqual(parsed_recon.off_grid_10_part_count, 1)

            data = json.loads(out_recon.read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], 2)
            self.assertEqual(data["page_count"], 3)
            # Page names containing "/", space, ":", Chinese remain intact as structured fields.
            page_names = {p["page"] for p in data["pages"]}
            self.assertEqual(page_names, {"P29_WIFI/BD_GPS", "P35_HDMI OUT", "电源页:主供电"})
            self.assertTrue(data["hierarchy"]["is_hierarchical"])
            self.assertEqual(data["hierarchy"]["hierarchical_block_count"], 1)
            self.assertEqual(data["hierarchy"]["instance_vs_occ_ref_diffs_count"], 1)
            self.assertEqual(data["multipart"]["invisible_power_pin_count"], 1)
            self.assertIn("RK3588_SOC", data["multipart"]["heterogeneous_packages"])
            self.assertEqual(data["multipart"]["same_refdes_multi_page_count"], 1)
            self.assertEqual(data["multipart"]["same_refdes_multi_page_sample"][0]["sections"], ["A", "B"])
            self.assertEqual(data["connectivity_primitives"]["offpage_count"], 2)
            self.assertEqual(data["connectivity_primitives"]["port_count"], 1)
            self.assertEqual(data["connectivity_primitives"]["global_count"], 2)
            self.assertEqual(data["connectivity_primitives"]["bus_count"], 1)
            self.assertEqual(data["connectivity_primitives"]["alias_count"], 1)
            self.assertEqual(len(data["connectivity_primitives"]["mixed_primitive_pages"]), 1)
            self.assertEqual(data["design_cache"]["cache_total"], 3)
            self.assertEqual(data["design_cache"]["duplicate_package_names"], ["RK3588_SOC"])
            self.assertEqual(len(data["design_cache"]["non_ascii_source_libs"]), 1)
            self.assertEqual(data["anomalies"]["off_grid_10_part_count"], 1)
            self.assertEqual(data["anomalies"]["off_grid_10_pin_count"], 1)
            self.assertEqual(data["anomalies"]["off_grid_10_wire_count"], 1)
            self.assertGreaterEqual(data["anomalies"]["non_ascii_total_count"], 3)

            # 3) Exact single-page filter on page containing "/" — zero separator collision!
            page_script = render_inspect_design_script(
                tpl,
                dsn_path=str(dsn_file),
                dst_json=str(out_page),
                staging_root=str(staging),
                mode="page",
                filter_schematic="SCHEMATIC1",
                filter_page="P29_WIFI/BD_GPS",
            )
            env_page = tcl.eval(page_script)
            parsed_page = parse_inspect_design_result(env_page, request_id="r-page")
            self.assertTrue(parsed_page.ok)
            pdata = json.loads(out_page.read_text(encoding="utf-8"))
            self.assertEqual(pdata["page_count"], 1)
            self.assertEqual(pdata["pages"][0]["schematic"], "SCHEMATIC1")
            self.assertEqual(pdata["pages"][0]["page"], "P29_WIFI/BD_GPS")
            self.assertEqual({n["name"] for n in pdata["nets"]}, {"WIFI/TX_N", "电源网络"})
            self.assertTrue(any(p["is_power_hidden"] for p in pdata["pins"]))
            self.assertEqual(len(pdata["offpages"]), 1)
            self.assertEqual(len(pdata["ports"]), 1)
            self.assertEqual(len(pdata["aliases"]), 1)

            # 4) Pure-Dbo single-Package .olb export (official capExportDesignCache.tcl flow)
            from capture_dbo_inspect import (
                DEFAULT_EXPORT_PKG_TEMPLATE_PATH,
                parse_export_package_result,
                render_export_package_script,
            )
            exp_tpl = DEFAULT_EXPORT_PKG_TEMPLATE_PATH.read_text(encoding="utf-8")
            dst_olb = staging / "rk3588_soc.olb"
            exp_script = render_export_package_script(
                exp_tpl,
                dsn_path=str(dsn_file),
                package_name="RK3588_SOC",
                dst_olb=str(dst_olb),
                staging_root=str(staging),
            )
            env_exp = tcl.eval(exp_script)
            res_exp = parse_export_package_result(env_exp, request_id="r-exp")
            self.assertTrue(res_exp.ok)
            self.assertTrue(res_exp.staging_assert_ok)
            self.assertEqual(res_exp.is_modified_before, 0)
            self.assertEqual(res_exp.is_modified_after, 0)
            self.assertTrue(dst_olb.is_file())
            self.assertEqual(dst_olb.read_text(encoding="utf-8"), "OLB:RK3588_SOC")

            # Missing package reports clean error without writing .olb
            miss_olb = staging / "missing.olb"
            miss_script = render_export_package_script(
                exp_tpl,
                dsn_path=str(dsn_file),
                package_name="NO_SUCH_PKG",
                dst_olb=str(miss_olb),
                staging_root=str(staging),
            )
            res_miss = parse_export_package_result(tcl.eval(miss_script), request_id="r-miss")
            self.assertFalse(res_miss.ok)
            self.assertEqual(res_miss.error, "package_not_found")
            self.assertFalse(miss_olb.exists())


class CaptureDialogProbeTests(TestCase):
    def test_no_airbridge_core_imports(self):
        src = (SCRIPTS_DIR / "capture_dialog_probe.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        forbidden = {"process_supervisor", "http_api", "rfs_engine", "eda_engine", "serial_worker", "agent_security"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden)

    def test_modal_dialog_detection_and_fail_fast(self):
        self.assertTrue(is_modal_dialog_window("#32770", "OrCAD Capture"))
        self.assertTrue(is_modal_dialog_window("CustomDlg", "Missing Library Warning"))
        self.assertFalse(is_modal_dialog_window("#32770", "About OrCAD Capture"))
        self.assertFalse(is_modal_dialog_window("Afx:00400000", "OrCAD Capture CIS - [RK3588.DSN]"))

        cmd = build_dialog_probe_command(4321)
        self.assertIn("4321", cmd)
        self.assertIn("#32770", cmd)
        with self.assertRaises(ValueError):
            build_dialog_probe_command(0)

        adapter = _FakeAdapter([
            {
                "success": True,
                "result": {
                    "exit_code": 0,
                    "stdout": json.dumps({
                        "ok": True,
                        "pid": 4321,
                        "windows": [
                            {"hwnd": 1, "title": "OrCAD Capture CIS", "class_name": "AfxMain", "static_texts": [], "buttons": []},
                            {"hwnd": 2, "title": "Design Warning", "class_name": "#32770", "static_texts": ["Read-only file"], "buttons": ["OK"]},
                        ],
                    }),
                },
            }
        ])
        with self.assertRaises(CaptureModalDialogDetected) as ctx:
            raise_if_modal_dialog(adapter, 4321, context="open_dsn")
        self.assertIn("Read-only file", str(ctx.exception))
        self.assertEqual(len(ctx.exception.result.dialogs), 1)

        clean = parse_dialog_probe_response(
            {
                "success": True,
                "result": {
                    "exit_code": 0,
                    "stdout": json.dumps({
                        "ok": True,
                        "pid": 4321,
                        "windows": [
                            {"hwnd": 1, "title": "OrCAD Capture CIS", "class_name": "AfxMain", "static_texts": [], "buttons": []},
                        ],
                    }),
                },
            },
            expected_pid=4321,
        )
        self.assertFalse(clean.has_modal_dialog)

    def test_design_cli_recon_parser_and_auth_gate(self):
        parser = design_cli.build_parser()
        args = parser.parse_args([
            "recon-dsn",
            "--dsn", r"E:\RK3588智能盒子\RK3588_WX8116-SCH-V2T.DSN",
            "--mode", "page",
            "--schematic", "SCHEMATIC1",
            "--page", "P29_WIFI/BD_GPS",
            "--out-json", "out.json",
        ])
        self.assertEqual(args.command, "recon-dsn")
        self.assertEqual(args.mode, "page")
        self.assertEqual(args.page, "P29_WIFI/BD_GPS")
        rc = design_cli.main([
            "recon-dsn",
            "--dsn", r"E:\RK3588智能盒子\RK3588_WX8116-SCH-V2T.DSN",
            "--out-json", "out.json",
        ])
        self.assertEqual(rc, 1)
        rc_outside = design_cli.main([
            "recon-dsn",
            "--dsn", r"E:\RK3588智能盒子\RK3588_WX8116-SCH-V2T.DSN",
            "--workspace-root", r"E:\_airbridge_temp",
            "--staging-dir", r"D:\outside_staging",
            "--out-json", "out.json",
            "--authorize",
        ])
        self.assertEqual(rc_outside, 1)

    def test_recon_dsn_includes_lck_check_in_stdout_json(self):
        import io
        from contextlib import redirect_stdout
        from types import SimpleNamespace
        from unittest import mock
        from capture_dbo_inspect import CaptureDboInspectResult, StagedDsnCopy

        with tempfile.TemporaryDirectory() as td:
            out_json = Path(td) / "recon.json"
            staged = StagedDsnCopy(
                src_dsn=r"E:\RK3588\a.dsn",
                staged_dsn=r"E:\_airbridge_temp\recon\a.dsn",
                staging_root=r"E:\_airbridge_temp\recon",
                src_size=10,
                staged_size=10,
                src_sha256="a" * 64,
                staged_sha256="a" * 64,
                original_dir=r"E:\RK3588",
                original_lcks_before=(),
            )
            insp_res = CaptureDboInspectResult(
                request_id="r1", schema_version=2, ok=True, mode="recon",
                dst=r"E:\_airbridge_temp\recon\out.json", dst_size=20,
                staging_assert_ok=True, is_modified_before=0, is_modified_after=0,
                error="", page_count=1, part_count=2, pin_count=4, wire_count=3,
            )
            fake_session = _ready_session()
            fake_session.manifest.pid = 1234
            fake_lck = {"ok": True, "original_dir": r"E:\RK3588", "before": [], "after": [], "new_lcks": []}

            for lck_ok, exp_rc in ((True, 0), (False, 1)):
                lck_payload = dict(fake_lck, ok=lck_ok, new_lcks=[] if lck_ok else ["bad.lck"])
                buf = io.StringIO()
                with (
                    mock.patch("design_cli._open_capture_session", return_value=(object(), [("E:\\_airbridge_temp", "ws1")], object(), fake_session.config, fake_session, Path(td) / "m.json", object(), None, None)),
                    mock.patch("design_cli.stage_dsn_copy", return_value=staged),
                    mock.patch("design_cli.CaptureStartupCoordinator") as m_start,
                    mock.patch("design_cli.CaptureTclQueue"),
                    mock.patch("design_cli.inspect_capture_dialogs", return_value=SimpleNamespace(has_modal_dialog=False, to_dict=lambda: {"dialogs": []})),
                    mock.patch("design_cli.CaptureDboInspectCoordinator") as m_coord,
                    mock.patch("design_cli._pull_file_smart", return_value={"method": "workspace_read"}),
                    mock.patch("design_cli.check_lck_delta", return_value=lck_payload) as m_lck,
                    mock.patch("design_cli._cleanup_session"),
                    redirect_stdout(buf),
                ):
                    m_start.return_value.start.return_value = SimpleNamespace(pid=1234, capture_version="17.2-2016")
                    m_coord.return_value.inspect_dsn.return_value = insp_res
                    rc = design_cli.main([
                        "recon-dsn",
                        "--dsn", r"E:\RK3588\a.dsn",
                        "--staging-dir", r"E:\_airbridge_temp\recon",
                        "--out-json", str(out_json),
                        "--authorize",
                    ])
                self.assertEqual(rc, exp_rc)
                m_lck.assert_called_once()
                emitted = json.loads(buf.getvalue())
                self.assertEqual(emitted["lck_check"], lck_payload)
                self.assertEqual(emitted["ok"], lck_ok)
