# AirBridge OrCAD Capture Skill — Controlled Native Dbo In-Place Property Edit
#
# Runs inside an already-READY Skill-owned Capture session via CaptureTclQueue.
# Strictly enforces staging-root containment on $lDesign GetName before ANY
# mutation or SaveDesign call. Preserves DbId across edits (validated live on
# RK3588 SPB 17.2) so paired Allegro .brd back-annotation remains intact.
#
# Sidecar format (UTF-8, one patch per line, 5 tab-separated Base64 fields):
#   b64(schematic)\tb64(page)\tb64(ref)\tb64(prop_name)\tb64(prop_value)
# Matching priority on `ref`:
#   1. Exact `Part Reference` (e.g. "U7E" targets only section E of U7).
#   2. Base `GetReference` (e.g. "U7" or "H4").

namespace eval ::abDboEdit {}

proc ::abDboEdit::jsonEscape {s} {
    set out [string map [list \
        "\\" "\\\\" \
        "\"" "\\\"" \
        "\b" "\\b" \
        "\f" "\\f" \
        "\n" "\\n" \
        "\r" "\\r" \
        "\t" "\\t" \
    ] $s]
    if {[regexp {[^\x20-\x7e]} $out]} {
        set buf ""
        set len [string length $out]
        for {set i 0} {$i < $len} {incr i} {
            set ch [string index $out $i]
            scan $ch %c code
            if {$code < 32 || $code > 126} {
                append buf [format "\\u%04x" $code]
            } else {
                append buf $ch
            }
        }
        return $buf
    }
    return $out
}

proc ::abDboEdit::jStr {s} {
    return "\"[::abDboEdit::jsonEscape $s]\""
}

proc ::abDboEdit::jBool {v} {
    return [expr {$v ? "true" : "false"}]
}

proc ::abDboEdit::jObj {kvList} {
    set parts [list]
    foreach {k v} $kvList {
        lappend parts "\"[::abDboEdit::jsonEscape $k]\":$v"
    }
    return "\{[join $parts ,]\}"
}

proc ::abDboEdit::b64Encode {data} {
    set bytes [encoding convertto utf-8 $data]
    set table "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    set out ""
    set len [string length $bytes]
    set i 0
    while {$i < $len} {
        binary scan [string range $bytes $i $i] cu b0
        if {$i + 1 < $len} {
            binary scan [string range $bytes [expr {$i + 1}] [expr {$i + 1}]] cu b1
            set has1 1
        } else { set b1 0; set has1 0 }
        if {$i + 2 < $len} {
            binary scan [string range $bytes [expr {$i + 2}] [expr {$i + 2}]] cu b2
            set has2 1
        } else { set b2 0; set has2 0 }
        set n [expr {($b0 << 16) | ($b1 << 8) | $b2}]
        append out [string index $table [expr {($n >> 18) & 63}]]
        append out [string index $table [expr {($n >> 12) & 63}]]
        append out [expr {$has1 ? [string index $table [expr {($n >> 6) & 63}]] : "="}]
        append out [expr {$has2 ? [string index $table [expr {$n & 63}]] : "="}]
        incr i 3
    }
    return $out
}

proc ::abDboEdit::b64Decode {b64} {
    set clean [string map [list "\r" "" "\n" "" " " "" "\t" ""] $b64]
    if {$clean eq ""} { return "" }
    set table "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    set out ""
    set len [string length $clean]
    for {set i 0} {$i < $len} {incr i 4} {
        set c0 [string index $clean $i]
        set c1 [string index $clean [expr {$i + 1}]]
        set c2 [string index $clean [expr {$i + 2}]]
        set c3 [string index $clean [expr {$i + 3}]]
        set v0 [string first $c0 $table]
        set v1 [string first $c1 $table]
        set v2 [expr {$c2 eq "=" || $c2 eq "" ? -1 : [string first $c2 $table]}]
        set v3 [expr {$c3 eq "=" || $c3 eq "" ? -1 : [string first $c3 $table]}]
        if {$v0 < 0 || $v1 < 0} { continue }
        set b0 [expr {(($v0 << 2) | ($v1 >> 4)) & 255}]
        append out [binary format c $b0]
        if {$v2 >= 0} {
            set b1 [expr {((($v1 & 15) << 4) | ($v2 >> 2)) & 255}]
            append out [binary format c $b1]
            if {$v3 >= 0} {
                set b2 [expr {((($v2 & 3) << 6) | $v3) & 255}]
                append out [binary format c $b2]
            }
        }
    }
    return [encoding convertfrom utf-8 $out]
}

proc ::abDboEdit::normalizeWinPath {path} {
    set p [string map [list "\\" "/"] [string trim $path]]
    while {[regexp {//} $p]} {
        set p [regsub -all {//} $p "/"]
    }
    set segs [split $p "/"]
    set out [list]
    foreach seg $segs {
        if {$seg eq "" && [llength $out] > 0} {
            continue
        } elseif {$seg eq "."} {
            continue
        } elseif {$seg eq ".."} {
            if {[llength $out] > 1} {
                set out [lrange $out 0 end-1]
            }
        } else {
            lappend out $seg
        }
    }
    return [string trimright [string tolower [join $out "/"]] "/"]
}

proc ::abDboEdit::isPathUnderRoot {candidate root} {
    set normC [::abDboEdit::normalizeWinPath $candidate]
    set normR [::abDboEdit::normalizeWinPath $root]
    if {$normC eq "" || $normR eq ""} { return 0 }
    if {[regexp {(^|[\\/])\.\.([\\/]|$)} $candidate]} { return 0 }
    if {$normC eq $normR} { return 1 }
    return [expr {[string first "${normR}/" $normC] == 0}]
}

proc ::abDboEdit::readCStr {obj method} {
    set cs [DboTclHelper_sMakeCString]
    if {[catch {$obj $method $cs}]} { return "" }
    return [DboTclHelper_sGetConstCharPtr $cs]
}

proc ::abDboEdit::readProp {obj propName} {
    set k [DboTclHelper_sMakeCString $propName]
    set v [DboTclHelper_sMakeCString]
    set st ""
    if {[catch {set st [$obj GetEffectivePropStringValue $k $v]}]} { return "" }
    set ok 1
    if {$st ne "" && $st ne "NULL" && [llength [info commands $st]] > 0} {
        catch {set ok [expr {[$st OK] ? 1 : 0}]}
        catch {$st -delete}
    }
    if {!$ok} { return "" }
    return [DboTclHelper_sGetConstCharPtr $v]
}

proc ::abDboEdit::writeProp {obj propName propValue} {
    set k [DboTclHelper_sMakeCString $propName]
    set v [DboTclHelper_sMakeCString $propValue]
    set st ""
    if {[catch {set st [$obj SetEffectivePropStringValue $k $v]} err]} {
        return [list 0 $err]
    }
    set ok 1
    if {$st ne "" && $st ne "NULL" && [llength [info commands $st]] > 0} {
        catch {set ok [expr {[$st OK] ? 1 : 0}]}
        catch {$st -delete}
    }
    return [list $ok ""]
}

proc ::abDboEdit::getDbId {obj st} {
    set idVal -1
    catch {set idVal [$obj GetId $st]}
    if {$idVal eq "-1" || $idVal eq ""} {
        catch {set idVal [$obj GetId]}
    }
    return "$idVal"
}

proc ::abDboEdit::loadPatches {patchFile} {
    set patches [list]
    set fp [open $patchFile r]
    fconfigure $fp -encoding utf-8 -translation auto
    while {[gets $fp line] >= 0} {
        set trimmed [string trim $line]
        if {$trimmed eq ""} { continue }
        set fields [split $line "\t"]
        if {[llength $fields] != 5} {
            close $fp
            error "invalid_patch_line_field_count:[llength $fields]"
        }
        lappend patches [list \
            [::abDboEdit::b64Decode [lindex $fields 0]] \
            [::abDboEdit::b64Decode [lindex $fields 1]] \
            [::abDboEdit::b64Decode [lindex $fields 2]] \
            [::abDboEdit::b64Decode [lindex $fields 3]] \
            [::abDboEdit::b64Decode [lindex $fields 4]] \
        ]
    }
    close $fp
    return $patches
}

proc ::abDboEdit::collectParts {design st sampleLimit} {
    set nullObj "NULL"
    set allParts [list]
    set dbIdMap [dict create]
    set sIter [$design NewViewsIter $st $::IterDefs_SCHEMATICS]
    set vObj [$sIter NextView $st]
    while {$vObj ne $nullObj && $vObj ne ""} {
        set sch [DboViewToDboSchematic $vObj]
        set schName [::abDboEdit::readCStr $sch GetName]
        set pIter [$sch NewPagesIter $st]
        set pObj [$pIter NextPage $st]
        while {$pObj ne $nullObj && $pObj ne ""} {
            set pName [::abDboEdit::readCStr $pObj GetName]
            set piIter [$pObj NewPartInstsIter $st]
            set piObj [$piIter NextPartInst $st]
            while {$piObj ne $nullObj && $piObj ne ""} {
                set placed $nullObj
                catch {set placed [DboPartInstToDboPlacedInst $piObj]}
                if {$placed ne $nullObj && $placed ne ""} {
                    set baseRef [::abDboEdit::readCStr $placed GetReference]
                    set dispRef [::abDboEdit::readProp $placed "Part Reference"]
                    if {$dispRef eq ""} { set dispRef $baseRef }
                    set idVal [::abDboEdit::getDbId $placed $st]
                    lappend allParts [list $schName $pName $baseRef $dispRef $idVal $placed]
                    if {[dict size $dbIdMap] < $sampleLimit} {
                        set key "${schName}\x1f${pName}\x1f${dispRef}\x1f${idVal}"
                        dict set dbIdMap $key 1
                    }
                }
                set piObj [$piIter NextPartInst $st]
            }
            catch {delete_DboPagePartInstsIter $piIter}
            set pObj [$pIter NextPage $st]
        }
        catch {delete_DboSchematicPagesIter $pIter}
        set vObj [$sIter NextView $st]
    }
    catch {delete_DboLibViewsIter $sIter}
    return [list $allParts $dbIdMap]
}

proc ::abDboEdit::matchParts {allParts wantSch wantPage wantRef} {
    set exactDisp [list]
    set baseMatch [list]
    foreach entry $allParts {
        lassign $entry schName pName baseRef dispRef idVal placed
        if {$wantSch ne "" && $schName ne $wantSch} { continue }
        if {$wantPage ne "" && $pName ne $wantPage} { continue }
        if {$dispRef eq $wantRef} {
            lappend exactDisp $entry
        } elseif {$baseRef eq $wantRef} {
            lappend baseMatch $entry
        }
    }
    if {[llength $exactDisp] > 0} { return $exactDisp }
    return $baseMatch
}

proc ::abDboEdit::writeEnvelope {ok stagingOk dryRun appliedCount verifiedCount dbidChecked dbidPreserved modBefore modAfterEdit modAfterSave errMsg changesJson} {
    set payload [::abDboEdit::jObj [list \
        "schema_version" 1 \
        "ok" [::abDboEdit::jBool $ok] \
        "staging_assert_ok" [::abDboEdit::jBool $stagingOk] \
        "dry_run" [::abDboEdit::jBool $dryRun] \
        "applied_count" $appliedCount \
        "verified_count" $verifiedCount \
        "dbid_checked_count" $dbidChecked \
        "dbid_preserved" [::abDboEdit::jBool $dbidPreserved] \
        "is_modified_before" $modBefore \
        "is_modified_after_edit" $modAfterEdit \
        "is_modified_after_save" $modAfterSave \
        "error" [::abDboEdit::jStr $errMsg] \
        "changes" $changesJson \
    ]]
    return "AB_CAPTURE_DBO_EDIT_V1\nPAYLOAD_B64=[::abDboEdit::b64Encode $payload]"
}

proc ::abDboEdit::run {dsnPath patchFile stagingRoot dryRun allowMulti} {
    set nullObj "NULL"
    set sampleLimit 50
    set dryFlag [expr {$dryRun ? 1 : 0}]
    set multiFlag [expr {$allowMulti ? 1 : 0}]

    if {$stagingRoot eq ""} {
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "staging_root_required" "\[\]"]
    }
    if {![::abDboEdit::isPathUnderRoot $dsnPath $stagingRoot]} {
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "staging_escape_denied:input_dsn:$dsnPath" "\[\]"]
    }
    if {![::abDboEdit::isPathUnderRoot $patchFile $stagingRoot]} {
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "staging_escape_denied:patch_file:$patchFile" "\[\]"]
    }
    if {![file isfile $dsnPath]} {
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "staged_dsn_missing:$dsnPath" "\[\]"]
    }
    if {![file isfile $patchFile]} {
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "patch_file_missing:$patchFile" "\[\]"]
    }

    if {[catch {set patches [::abDboEdit::loadPatches $patchFile]} err]} {
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "patch_load_failed:$err" "\[\]"]
    }
    if {[llength $patches] == 0} {
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "no_patches" "\[\]"]
    }

    set st [DboState]
    set sess [DboTclHelper_sCreateSession]
    set csPath [DboTclHelper_sMakeCString $dsnPath]
    set rc [catch {set design [$sess GetDesignAndSchematics $csPath $st]} openErr]
    if {$rc != 0 || $design eq $nullObj || $design eq ""} {
        catch {$st -delete}
        catch {DboTclHelper_sDeleteSession $sess}
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "open_failed:$openErr" "\[\]"]
    }

    # HARD STAGING CONTAINMENT ASSERTION on the actual DboDesign path returned by Capture.
    set actualPath [::abDboEdit::readCStr $design GetName]
    if {$actualPath eq "" || ![::abDboEdit::isPathUnderRoot $actualPath $stagingRoot]} {
        catch {$sess RemoveDesign $design}
        catch {DboTclHelper_sDeleteSession $sess}
        catch {$st -delete}
        return [::abDboEdit::writeEnvelope 0 0 $dryFlag 0 0 0 0 -1 -1 -1 "staging_escape_denied:dbo_name:$actualPath" "\[\]"]
    }

    set modBefore -1
    catch {set modBefore [$design IsModified $st]}

    lassign [::abDboEdit::collectParts $design $st $sampleLimit] allParts sampleIdsBefore

    # Phase 1: resolve every patch strictly before mutating anything.
    set resolved [list]
    set trackedIdsBefore [dict create]
    foreach patch $patches {
        lassign $patch wantSch wantPage wantRef propName propVal
        set hits [::abDboEdit::matchParts $allParts $wantSch $wantPage $wantRef]
        if {[llength $hits] == 0} {
            catch {$sess RemoveDesign $design}
            catch {DboTclHelper_sDeleteSession $sess}
            catch {$st -delete}
            return [::abDboEdit::writeEnvelope 0 1 $dryFlag 0 0 0 0 $modBefore -1 -1 "target_not_found:$wantSch|$wantPage|$wantRef" "\[\]"]
        }
        if {[llength $hits] > 1 && !$multiFlag} {
            catch {$sess RemoveDesign $design}
            catch {DboTclHelper_sDeleteSession $sess}
            catch {$st -delete}
            return [::abDboEdit::writeEnvelope 0 1 $dryFlag 0 0 0 0 $modBefore -1 -1 "ambiguous_target:$wantRef:count=[llength $hits]" "\[\]"]
        }
        foreach entry $hits {
            lassign $entry schName pName baseRef dispRef idVal placed
            set beforeVal [::abDboEdit::readProp $placed $propName]
            dict set trackedIdsBefore "${schName}\x1f${pName}\x1f${dispRef}\x1f${idVal}" 1
            lappend resolved [list $schName $pName $baseRef $dispRef $idVal $propName $beforeVal $propVal $placed]
        }
    }
    dict for {k v} $sampleIdsBefore {
        dict set trackedIdsBefore $k $v
    }

    if {$dryFlag} {
        set changesJson [list]
        foreach item $resolved {
            lassign $item schName pName baseRef dispRef idVal propName beforeVal propVal placed
            lappend changesJson [::abDboEdit::jObj [list \
                "schematic" [::abDboEdit::jStr $schName] \
                "page" [::abDboEdit::jStr $pName] \
                "ref" [::abDboEdit::jStr $dispRef] \
                "db_id" [::abDboEdit::jStr $idVal] \
                "prop_name" [::abDboEdit::jStr $propName] \
                "before" [::abDboEdit::jStr $beforeVal] \
                "after" [::abDboEdit::jStr $propVal] \
                "applied" "false" \
                "verified" "false" \
            ]]
        }
        catch {$sess RemoveDesign $design}
        catch {DboTclHelper_sDeleteSession $sess}
        catch {$st -delete}
        return [::abDboEdit::writeEnvelope 1 1 1 0 0 [dict size $trackedIdsBefore] 1 $modBefore $modBefore $modBefore "" "\[[join $changesJson ,]\]"]
    }

    # Phase 2: apply in-place Dbo edits on staged copy only.
    set appliedCount 0
    foreach item $resolved {
        lassign $item schName pName baseRef dispRef idVal propName beforeVal propVal placed
        lassign [::abDboEdit::writeProp $placed $propName $propVal] okW wErr
        if {!$okW} {
            catch {$sess RemoveDesign $design}
            catch {DboTclHelper_sDeleteSession $sess}
            catch {$st -delete}
            return [::abDboEdit::writeEnvelope 0 1 0 $appliedCount 0 [dict size $trackedIdsBefore] 0 $modBefore -1 -1 "set_prop_failed:$dispRef:$propName:$wErr" "\[\]"]
        }
        incr appliedCount
    }

    set modAfterEdit -1
    catch {set modAfterEdit [$design IsModified $st]}

    if {[catch {
        $sess MarkAllLibForSave $design
        $sess SaveDesign $design
    } saveErr]} {
        catch {$sess RemoveDesign $design}
        catch {DboTclHelper_sDeleteSession $sess}
        catch {$st -delete}
        return [::abDboEdit::writeEnvelope 0 1 0 $appliedCount 0 [dict size $trackedIdsBefore] 0 $modBefore $modAfterEdit -1 "save_failed:$saveErr" "\[\]"]
    }

    set modAfterSave -1
    catch {set modAfterSave [$design IsModified $st]}

    # Phase 3: RemoveDesign + reopen from disk to verify persistence & DbId preservation.
    catch {$sess RemoveDesign $design}
    set design2 [$sess GetDesignAndSchematics $csPath $st]
    if {$design2 eq $nullObj || $design2 eq ""} {
        catch {DboTclHelper_sDeleteSession $sess}
        catch {$st -delete}
        return [::abDboEdit::writeEnvelope 0 1 0 $appliedCount 0 [dict size $trackedIdsBefore] 0 $modBefore $modAfterEdit $modAfterSave "reopen_failed" "\[\]"]
    }

    lassign [::abDboEdit::collectParts $design2 $st 1000000] allParts2 _unused
    set allKeys2 [dict create]
    foreach entry $allParts2 {
        lassign $entry schName pName baseRef dispRef idVal placed
        dict set allKeys2 "${schName}\x1f${pName}\x1f${dispRef}\x1f${idVal}" 1
    }

    set dbidChecked [dict size $trackedIdsBefore]
    set dbidPreserved 1
    dict for {k _v} $trackedIdsBefore {
        if {![dict exists $allKeys2 $k]} {
            set dbidPreserved 0
        }
    }

    set verifiedCount 0
    set changesJson [list]
    set verifyOk 1
    foreach item $resolved {
        lassign $item schName pName baseRef dispRef idVal propName beforeVal propVal placed
        set hits2 [::abDboEdit::matchParts $allParts2 $schName $pName $dispRef]
        set afterVal ""
        set matchedOk 0
        if {[llength $hits2] == 1} {
            lassign [lindex $hits2 0] s2 p2 br2 dr2 id2 pl2
            set afterVal [::abDboEdit::readProp $pl2 $propName]
            if {$afterVal eq $propVal && $id2 eq $idVal} {
                set matchedOk 1
                incr verifiedCount
            }
        }
        if {!$matchedOk} { set verifyOk 0 }
        lappend changesJson [::abDboEdit::jObj [list \
            "schematic" [::abDboEdit::jStr $schName] \
            "page" [::abDboEdit::jStr $pName] \
            "ref" [::abDboEdit::jStr $dispRef] \
            "db_id" [::abDboEdit::jStr $idVal] \
            "prop_name" [::abDboEdit::jStr $propName] \
            "before" [::abDboEdit::jStr $beforeVal] \
            "after" [::abDboEdit::jStr $afterVal] \
            "applied" "true" \
            "verified" [::abDboEdit::jBool $matchedOk] \
        ]]
    }

    catch {$sess RemoveDesign $design2}
    catch {DboTclHelper_sDeleteSession $sess}
    catch {$st -delete}

    set overallOk [expr {$verifyOk && $dbidPreserved && ($modAfterSave == 0 || $modAfterSave == -1)}]
    set errMsg ""
    if {!$dbidPreserved} {
        set errMsg "dbid_mismatch_after_save"
    } elseif {!$verifyOk} {
        set errMsg "verify_prop_mismatch_after_reopen"
    } elseif {$modAfterSave != 0 && $modAfterSave != -1} {
        set errMsg "design_still_modified_after_save:$modAfterSave"
    }

    return [::abDboEdit::writeEnvelope $overallOk 1 0 $appliedCount $verifiedCount $dbidChecked $dbidPreserved $modBefore $modAfterEdit $modAfterSave $errMsg "\[[join $changesJson ,]\]"]
}

::abDboEdit::run @DSN@ @PATCH_FILE@ @STAGING_ROOT@ @DRY_RUN@ @ALLOW_MULTI@
