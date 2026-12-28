# OrCAD Capture Skill — Phase 3 Read-Only DRC Runner (official capDRC + Dbo audit)
#
# Runs inside an already-READY Skill-owned Capture session.
# Strictly non-destructive: createMarkers=0 so the active DSN stays clean (IS_MODIFIED=0).
# Outputs structured JSON to @OUT_JSON@ and returns AB_CAPTURE_DRC_V1 + base64 summary.

namespace eval ::abDrc {}

proc ::abDrc::jStr {val} {
    set s [string map [list \
        "\\" "\\\\" \
        "\"" "\\\"" \
        "\b" "\\b" \
        "\f" "\\f" \
        "\n" "\\n" \
        "\r" "\\r" \
        "\t" "\\t" \
    ] $val]
    return "\"$s\""
}

proc ::abDrc::jBool {val} {
    return [expr {$val ? "true" : "false"}]
}

proc ::abDrc::jListStr {items} {
    set parts [list]
    foreach x $items {
        lappend parts [::abDrc::jStr $x]
    }
    return "\[[join $parts ,]\]"
}

proc ::abDrc::readFileSafe {path maxBytes} {
    if {![file exists $path]} { return "" }
    if {[catch {open $path "r"} fp]} { return "" }
    fconfigure $fp -encoding utf-8 -translation auto
    set data [read $fp $maxBytes]
    close $fp
    return $data
}

proc ::abDrc::countLogFindings {text} {
    set errs 0
    set warns 0
    foreach line [split $text "\n"] {
        set t [string trim $line]
        if {[regexp -nocase {^ERROR(?:\(|:|\s|$)} $t]} { incr errs }
        if {[regexp -nocase {^WARNING(?:\(|:|\s|$)} $t]} { incr warns }
    }
    return [list $errs $warns]
}

proc ::abDrc::getCStr {obj method} {
    set cs [DboTclHelper_sMakeCString]
    if {[catch {$obj $method $cs}]} { return "" }
    return [DboTclHelper_sGetConstCharPtr $cs]
}

proc ::abDrc::getProp {obj propName} {
    set valCS [DboTclHelper_sMakeCString]
    set nmCS [DboTclHelper_sMakeCString $propName]
    if {[catch {$obj GetEffectivePropStringValue $nmCS $valCS}]} { return "" }
    return [DboTclHelper_sGetConstCharPtr $valCS]
}

proc ::abDrc::toB64 {text} {
    if {[catch {package require base64}]} {
        set alphabet "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
        binary scan $text cu* bytes
        set out ""
        set n [llength $bytes]
        for {set i 0} {$i < $n} {incr i 3} {
            set b0 [lindex $bytes $i]
            set has1 [expr {$i + 1 < $n}]
            set has2 [expr {$i + 2 < $n}]
            set b1 [expr {$has1 ? [lindex $bytes [expr {$i + 1}]] : 0}]
            set b2 [expr {$has2 ? [lindex $bytes [expr {$i + 2}]] : 0}]
            set v [expr {($b0 << 16) | ($b1 << 8) | $b2}]
            append out [string index $alphabet [expr {($v >> 18) & 63}]]
            append out [string index $alphabet [expr {($v >> 12) & 63}]]
            append out [expr {$has1 ? [string index $alphabet [expr {($v >> 6) & 63}]] : "="}]
            append out [expr {$has2 ? [string index $alphabet [expr {$v & 63}]] : "="}]
        }
        return $out
    }
    return [string map [list "\n" "" "\r" ""] [::base64::encode $text]]
}

proc ::abDrc::auditActiveDesign {design} {
    set st [DboState]
    set nullObj "NULL"

    set pageSummaries [list]
    set duplicateRefdes [list]
    set shortedParts [list]
    set ncViolations [list]
    set duplicateAliases [list]
    set seenRefdes [dict create]
    set totalParts 0
    set totalWires 0
    set totalPages 0

    set si [$design NewViewsIter $st $::IterDefs_SCHEMATICS]
    set v [$si NextView $st]
    while {$v ne $nullObj && $v ne ""} {
        set sch [DboViewToDboSchematic $v]
        set schName [::abDrc::getCStr $sch GetName]
        set pi [$sch NewPagesIter $st]
        set pg [$pi NextPage $st]
        while {$pg ne $nullObj && $pg ne ""} {
            incr totalPages
            set pgName [::abDrc::getCStr $pg GetName]
            set pgParts 0
            set pgWires 0
            set pgGlobals 0
            set pgAliases [dict create]

            # 1. Inspect placed parts: refdes uniqueness, 2-pin short, NC pin short
            set pIter [$pg NewPartInstsIter $st]
            set inst [$pIter NextPartInst $st]
            while {$inst ne $nullObj && $inst ne ""} {
                incr pgParts
                incr totalParts
                set ref [::abDrc::getProp $inst "Part Reference"]
                if {$ref ne ""} {
                    if {[dict exists $seenRefdes $ref]} {
                        lappend duplicateRefdes "$ref ($pgName & [dict get $seenRefdes $ref])"
                    } else {
                        dict set seenRefdes $ref $pgName
                    }
                }
                set pinNets [list]
                set pinIter [$inst NewPinsIter $st]
                set pin [$pinIter NextPin $st]
                while {$pin ne $nullObj && $pin ne ""} {
                    set pNum [::abDrc::getCStr $pin GetPinNumber]
                    set pName [::abDrc::getCStr $pin GetPinName]
                    set netName ""
                    if {![catch {set netObj [$pin GetNet $st]}] && $netObj ne $nullObj && $netObj ne ""} {
                        set netName [::abDrc::getCStr $netObj GetName]
                    }
                    set isNc 0
                    catch {set isNc [$pin GetIsNoConnect $st]}
                    if {$isNc && $netName ne ""} {
                        lappend ncViolations "$pgName|$ref.$pNum($pName)=$netName"
                    }
                    if {!$isNc && $netName ne ""} {
                        lappend pinNets $netName
                    }
                    set pin [$pinIter NextPin $st]
                }
                catch {delete_DboPartInstPinsIter $pinIter}
                if {[llength $pinNets] == 2 && [lindex $pinNets 0] eq [lindex $pinNets 1]} {
                    lappend shortedParts "$pgName|$ref shorted on [lindex $pinNets 0]"
                }
                set inst [$pIter NextPartInst $st]
            }
            catch {delete_DboPagePartInstsIter $pIter}

            # 2. Inspect page nets / wires / aliases (mirroring capShortNet.tcl safely)
            DboPageNetsIter pageNetsIter $pg $::IterDefs_ALL
            set net [pageNetsIter NextNet $st]
            while {$net ne $nullObj && $net ne ""} {
                DboNetWiresIter wireIter $net $::IterDefs_ALL
                set wire [wireIter NextWire $st]
                while {$wire ne $nullObj && $wire ne ""} {
                    incr pgWires
                    incr totalWires
                    catch {
                        DboWireAliasesIter alIter $wire
                        set al [alIter NextAlias $st]
                        while {$al ne $nullObj && $al ne ""} {
                            set alName [::abDrc::getCStr $al GetName]
                            if {$alName ne ""} {
                                set prev [expr {[dict exists $pgAliases $alName] ? [dict get $pgAliases $alName] : 0}]
                                dict set pgAliases $alName [expr {$prev + 1}]
                            }
                            set al [alIter NextAlias $st]
                        }
                    }
                    set wire [wireIter NextWire $st]
                }
                set net [pageNetsIter NextNet $st]
            }

            # 3. Inspect Globals count
            if {![catch {set gIter [$pg NewGlobalsIter $st]}]} {
                set gObj [$gIter NextGlobal $st]
                while {$gObj ne $nullObj && $gObj ne ""} {
                    incr pgGlobals
                    set gObj [$gIter NextGlobal $st]
                }
                catch {delete_DboPageGlobalsIter $gIter}
            }

            lappend pageSummaries "\{\"schematic\":[::abDrc::jStr $schName],\"page\":[::abDrc::jStr $pgName],\"parts\":$pgParts,\"wires\":$pgWires,\"globals\":$pgGlobals\}"
            set pg [$pi NextPage $st]
        }
        catch {delete_DboSchematicPagesIter $pi}
        set v [$si NextView $st]
    }
    catch {delete_DboLibViewsIter $si}
    $st -delete

    set auditJson "\{\"page_count\":$totalPages,\"part_count\":$totalParts,\"wire_count\":$totalWires,"
    append auditJson "\"duplicate_refdes\":[::abDrc::jListStr $duplicateRefdes],"
    append auditJson "\"shorted_two_pin_parts\":[::abDrc::jListStr $shortedParts],"
    append auditJson "\"nc_violations\":[::abDrc::jListStr $ncViolations],"
    append auditJson "\"duplicate_aliases\":[::abDrc::jListStr $duplicateAliases],"
    append auditJson "\"pages\":\[[join $pageSummaries ,]\]\}"
    return $auditJson
}

proc ::abDrc::run {} {
    set outDir @OUT_DIR@
    set outJson @OUT_JSON@
    set checks [list @CHECKS@]

    if {[catch {file mkdir $outDir} mkErr]} {
        set payload "\{\"ok\":false,\"error\":[::abDrc::jStr "mkdir failed: $mkErr"]\}"
        concat "AB_CAPTURE_DRC_V1\nPAYLOAD_B64=[::abDrc::toB64 $payload]"
        return
    }

    set lSession $::DboSession_s_pDboSession
    DboSession -this $lSession
    set design [$lSession GetActiveDesign]
    if {$design eq "NULL" || $design eq ""} {
        set payload "\{\"ok\":false,\"error\":\"No active Capture design\"\}"
        concat "AB_CAPTURE_DRC_V1\nPAYLOAD_B64=[::abDrc::toB64 $payload]"
        return
    }

    set designName [::abDrc::getCStr $design GetName]
    set stMod [DboState]
    set isModBefore -1
    catch {set isModBefore [$design IsModified $stMod]}
    $stMod -delete

    # Run official capDRC checks with createMarkers=0 (strictly non-destructive)
    set checkEntries [list]
    set totalErr 0
    set totalWarn 0
    foreach pkg $checks {
        set logPath [file join $outDir "${pkg}.log"]
        set status "skipped"
        set errMsg ""
        set cErr 0
        set cWarn 0
        if {[catch {package require $pkg} pkgErr]} {
            set status "unavailable"
            set errMsg $pkgErr
        } else {
            set procName "::${pkg}::capRunDrc"
            if {[info commands $procName] eq ""} {
                set status "no_entrypoint"
            } else {
                # scope=0 (entire design), mode=0 (occurrences), createMarkers=0
                if {[catch {$procName 0 0 0 $logPath} runErr]} {
                    set status "error"
                    set errMsg $runErr
                } else {
                    set status "ok"
                    set logText [::abDrc::readFileSafe $logPath 65536]
                    lassign [::abDrc::countLogFindings $logText] cErr cWarn
                    incr totalErr $cErr
                    incr totalWarn $cWarn
                }
            }
        }
        lappend checkEntries "\{\"name\":[::abDrc::jStr $pkg],\"status\":[::abDrc::jStr $status],\"errors\":$cErr,\"warnings\":$cWarn,\"error_msg\":[::abDrc::jStr $errMsg],\"log_path\":[::abDrc::jStr $logPath]\}"
    }

    # Run direct read-only Dbo audit
    set auditErr ""
    if {[catch {set auditJson [::abDrc::auditActiveDesign $design]} aErr]} {
        set auditErr $aErr
        set auditJson "\{\"error\":[::abDrc::jStr $aErr]\}"
    }

    set stMod2 [DboState]
    set isModAfter -1
    catch {set isModAfter [$design IsModified $stMod2]}
    $stMod2 -delete

    set report "\{\"ok\":true,\"design\":[::abDrc::jStr $designName],"
    append report "\"is_modified_before\":$isModBefore,\"is_modified_after\":$isModAfter,"
    append report "\"official_error_count\":$totalErr,\"official_warning_count\":$totalWarn,"
    append report "\"official_checks\":\[[join $checkEntries ,]\],"
    append report "\"dbo_audit\":$auditJson\}"

    set fp [open $outJson "w"]
    fconfigure $fp -encoding utf-8 -translation lf
    puts $fp $report
    close $fp

    set compact "\{\"ok\":true,\"out_json\":[::abDrc::jStr $outJson],\"size\":[file size $outJson],"
    append compact "\"is_modified_before\":$isModBefore,\"is_modified_after\":$isModAfter,"
    append compact "\"official_error_count\":$totalErr,\"official_warning_count\":$totalWarn,"
    append compact "\"audit_error\":[::abDrc::jStr $auditErr]\}"
    return [concat "AB_CAPTURE_DRC_V1\nPAYLOAD_B64=[::abDrc::toB64 $compact]"]
}

set __ab_drc_res [::abDrc::run]
concat $__ab_drc_res
