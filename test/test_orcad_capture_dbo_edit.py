# -*- coding: utf-8 -*-
"""Tests for controlled native Dbo in-place property editing (DbId-preserving)."""
from __future__ import annotations

import base64
import sys
import tempfile
import tkinter
from pathlib import Path
from unittest import TestCase

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skill" / "orcad-capture" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from capture_dbo_edit import (  # noqa: E402
    DEFAULT_DBO_EDIT_TEMPLATE_PATH,
    CaptureDboEditCoordinator,
    CaptureDboEditOutcomeUnknown,
    PropertyPatch,
    encode_patch_sidecar,
    parse_edit_design_result,
    patches_from_json,
    render_edit_design_script,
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


_MOCK_EDIT_TCL = r'''
proc DboTclHelper_sMakeCString {{val ""}} {
    set id "cstr_[incr ::_cid]"
    set ::_cstr($id) $val
    return $id
}
proc DboTclHelper_sGetConstCharPtr {cs} {
    if {[info exists ::_cstr($cs)]} { return $::_cstr($cs) }
    return ""
}
proc DboTclHelper_sCreateSession {} { return "mock_sess" }
proc DboTclHelper_sDeleteSession {s} {}
proc DboViewToDboSchematic {v} { return $v }
proc DboPartInstToDboPlacedInst {p} { return $p }
proc delete_DboLibViewsIter {i} {}
proc delete_DboSchematicPagesIter {i} {}
proc delete_DboPagePartInstsIter {i} {}
set ::IterDefs_SCHEMATICS 1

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

set ::_isMod 0
set ::_setCalls 0
set ::_saveCalls 0
set ::_removedCalls 0
set ::_swapOnReopen 0
set ::_mutateIdOnReopen 0
set ::_reopenCount 0

proc mock_sess {cmd args} {
    if {$cmd eq "GetDesignAndSchematics"} {
        incr ::_reopenCount
        return "mock_design"
    }
    if {$cmd eq "MarkAllLibForSave"} { return "" }
    if {$cmd eq "SaveDesign"} {
        incr ::_saveCalls
        set ::_isMod 0
        return ""
    }
    if {$cmd eq "RemoveDesign"} {
        incr ::_removedCalls
        return ""
    }
    return "NULL"
}

proc mock_design {cmd args} {
    if {$cmd eq "GetName"} { set ::_cstr([lindex $args 0]) $::_designReportedPath; return 1 }
    if {$cmd eq "IsModified"} { return $::_isMod }
    if {$cmd eq "NewViewsIter"} { return [_makeIter "it_s_[incr ::_iid]" {sch_1}] }
    return "NULL"
}

proc sch_1 {cmd args} {
    if {$cmd eq "GetName"} { set ::_cstr([lindex $args 0]) "SCHEMATIC1"; return 1 }
    if {$cmd eq "NewPagesIter"} { return [_makeIter "it_p_[incr ::_iid]" {pg_1}] }
    return "NULL"
}

proc pg_1 {cmd args} {
    if {$cmd eq "GetName"} { set ::_cstr([lindex $args 0]) "P05-WX8128_PWR"; return 1 }
    if {$cmd eq "NewPartInstsIter"} {
        set items {part_e part_g}
        if {$::_swapOnReopen && $::_reopenCount >= 2} {
            set items {part_g part_e}
        }
        return [_makeIter "it_pi_[incr ::_iid]" $items]
    }
    return "NULL"
}

proc _defPart {name baseRef dispRef initId} {
    set ::_pinfo($name) [list $baseRef $dispRef $initId]
    proc $name {cmd args} [string map [list @N@ $name] {
        lassign $::_pinfo(@N@) baseRef dispRef idVal
        if {$cmd eq "GetReference"} { set ::_cstr([lindex $args 0]) $baseRef; return 1 }
        if {$cmd eq "GetId"} {
            if {$::_mutateIdOnReopen && $::_reopenCount >= 2 && "@N@" eq "part_g"} {
                return [expr {$idVal + 999}]
            }
            return $idVal
        }
        if {$cmd eq "GetEffectivePropStringValue"} {
            set k $::_cstr([lindex $args 0])
            set outCs [lindex $args 1]
            if {$k eq "Part Reference"} {
                set ::_cstr($outCs) $dispRef
            } elseif {[info exists ::_props(@N@,$k)]} {
                set ::_cstr($outCs) $::_props(@N@,$k)
            } else {
                set ::_cstr($outCs) ""
            }
            return [DboState]
        }
        if {$cmd eq "SetEffectivePropStringValue"} {
            incr ::_setCalls
            set k $::_cstr([lindex $args 0])
            set v $::_cstr([lindex $args 1])
            set ::_props(@N@,$k) $v
            set ::_isMod 1
            return [DboState]
        }
        return "NULL"
    }]
}

_defPart part_e "U7" "U7E" 115213230
_defPart part_g "U7" "U7G" 115211940
'''


class CaptureDboEditTests(TestCase):
    def test_patch_validation_and_sidecar_roundtrip(self):
        patches = patches_from_json([
            {"schematic": "SCHEMATIC1", "page": "P29_WIFI/BD_GPS", "ref": "U7E", "prop_name": "备注", "prop_value": "电源\t测试"},
        ])
        raw = encode_patch_sidecar(patches)
        fields = raw.decode("utf-8").strip().split("\t")
        self.assertEqual(len(fields), 5)
        self.assertEqual(base64.b64decode(fields[3]).decode("utf-8"), "备注")
        self.assertEqual(base64.b64decode(fields[4]).decode("utf-8"), "电源\t测试")
        with self.assertRaises(ValueError):
            patches_from_json([{"ref": "", "prop_name": "X", "prop_value": "Y"}])
        with self.assertRaises(ValueError):
            patches_from_json([{"ref": "U1", "prop_name": "X\nY", "prop_value": "Z"}])

    def test_staging_escape_and_coordinator_gates(self):
        tpl = DEFAULT_DBO_EDIT_TEMPLATE_PATH.read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            render_edit_design_script(
                tpl,
                dsn_path=r"E:\RK3588\orig.dsn",
                patch_file=r"E:\_t\p.tsv",
                staging_root=r"E:\_t",
            )
        session = _ready_session()
        coord = CaptureDboEditCoordinator(object(), object(), session)
        with self.assertRaises(CaptureAuthorizationError):
            coord.apply_property_patches(
                dsn_path=r"E:\_t\a.dsn",
                staging_root=r"E:\_t",
                patches=[PropertyPatch(ref="H4", prop_name="TAG", prop_value="OK")],
                user_authorized=False,
            )
        session.manifest.state = SessionState.ABSENT.value
        with self.assertRaises(CaptureStateTransitionError):
            coord.apply_property_patches(
                dsn_path=r"E:\_t\a.dsn",
                staging_root=r"E:\_t",
                patches=[PropertyPatch(ref="H4", prop_name="TAG", prop_value="OK")],
                user_authorized=True,
            )

        # UNKNOWN outcome must raise CaptureDboEditOutcomeUnknown with original request_id
        session.manifest.state = SessionState.READY.value

        class _UnkQueue:
            def execute(self, _s, *, user_authorized=False, timeout_seconds=60.0):
                raise CaptureTclOutcomeUnknown("timeout", "req-edit-u")

        from unittest import mock
        with mock.patch("capture_dbo_edit.push_remote_file"):
            c_unk = CaptureDboEditCoordinator(object(), _UnkQueue(), session)
            with self.assertRaises(CaptureDboEditOutcomeUnknown) as ctx:
                c_unk.apply_property_patches(
                    dsn_path=r"E:\_t\a.dsn",
                    staging_root=r"E:\_t",
                    patches=[PropertyPatch(ref="H4", prop_name="TAG", prop_value="OK")],
                    user_authorized=True,
                )
        self.assertEqual(ctx.exception.request_id, "req-edit-u")

    def test_tcl_dry_run_edit_reopen_dbid_order_swap_and_escape(self):
        tpl = DEFAULT_DBO_EDIT_TEMPLATE_PATH.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            staging = base / "staging"
            staging.mkdir()
            dsn_file = staging / "rk.dsn"
            dsn_file.write_text("DSN", encoding="utf-8")
            patch_file = staging / "patches.tsv"
            patch_file.write_bytes(
                encode_patch_sidecar([
                    PropertyPatch(
                        schematic="SCHEMATIC1",
                        page="P05-WX8128_PWR",
                        ref="U7E",
                        prop_name="AB_TEST_TAG",
                        prop_value="值_OK",
                    )
                ])
            )

            # 1) DboDesign::GetName outside staging -> hard abort before any mutation
            tcl = tkinter.Tcl()
            tcl.eval(_MOCK_EDIT_TCL)
            tcl.setvar("_designReportedPath", str(base / "orig.dsn").replace("\\", "/"))
            res_esc = parse_edit_design_result(
                tcl.eval(
                    render_edit_design_script(
                        tpl, dsn_path=str(dsn_file), patch_file=str(patch_file), staging_root=str(staging)
                    )
                ),
                request_id="r-esc",
            )
            self.assertFalse(res_esc.ok)
            self.assertFalse(res_esc.staging_assert_ok)
            self.assertEqual(int(tcl.getvar("_setCalls")), 0)
            self.assertEqual(int(tcl.getvar("_saveCalls")), 0)

            # 2) Dry run -> reports target without modifying or saving
            tcl.setvar("_designReportedPath", str(dsn_file).replace("\\", "/"))
            res_dry = parse_edit_design_result(
                tcl.eval(
                    render_edit_design_script(
                        tpl,
                        dsn_path=str(dsn_file),
                        patch_file=str(patch_file),
                        staging_root=str(staging),
                        dry_run=True,
                    )
                ),
                request_id="r-dry",
            )
            self.assertTrue(res_dry.ok)
            self.assertTrue(res_dry.dry_run)
            self.assertEqual(res_dry.applied_count, 0)
            self.assertEqual(int(tcl.getvar("_setCalls")), 0)
            self.assertEqual(int(tcl.getvar("_saveCalls")), 0)
            self.assertEqual(res_dry.changes[0]["ref"], "U7E")

            # 3) Real edit with swapped iteration order on reopen -> STILL passes & DbId preserved!
            tcl.setvar("_swapOnReopen", "1")
            res_ok = parse_edit_design_result(
                tcl.eval(
                    render_edit_design_script(
                        tpl, dsn_path=str(dsn_file), patch_file=str(patch_file), staging_root=str(staging)
                    )
                ),
                request_id="r-ok",
            )
            self.assertTrue(res_ok.ok)
            self.assertTrue(res_ok.dbid_preserved)
            self.assertEqual(res_ok.applied_count, 1)
            self.assertEqual(res_ok.verified_count, 1)
            self.assertEqual(res_ok.is_modified_after_save, 0)
            self.assertEqual(res_ok.changes[0]["after"], "值_OK")
            self.assertEqual(int(tcl.getvar("_setCalls")), 1)
            self.assertEqual(int(tcl.getvar("_saveCalls")), 1)

            # 4) DbId mutation on reopen -> fails closed (ok=False, dbid_preserved=False)
            tcl2 = tkinter.Tcl()
            tcl2.eval(_MOCK_EDIT_TCL)
            tcl2.setvar("_designReportedPath", str(dsn_file).replace("\\", "/"))
            tcl2.setvar("_mutateIdOnReopen", "1")
            res_bad = parse_edit_design_result(
                tcl2.eval(
                    render_edit_design_script(
                        tpl, dsn_path=str(dsn_file), patch_file=str(patch_file), staging_root=str(staging)
                    )
                ),
                request_id="r-bad",
            )
            self.assertFalse(res_bad.ok)
            self.assertFalse(res_bad.dbid_preserved)
            self.assertIn("dbid_mismatch", res_bad.error)

    def test_design_cli_edit_props_auth_gate(self):
        with tempfile.TemporaryDirectory() as td:
            pf = Path(td) / "patches.json"
            pf.write_text('[{"ref":"H4","prop_name":"TAG","prop_value":"OK"}]', encoding="utf-8")
            rc = design_cli.main([
                "edit-props",
                "--dsn", r"E:\RK3588智能盒子\RK3588_WX8116-SCH-V2T.DSN",
                "--patches", str(pf),
                "--out-json", str(Path(td) / "out.json"),
            ])
            self.assertEqual(rc, 1)
