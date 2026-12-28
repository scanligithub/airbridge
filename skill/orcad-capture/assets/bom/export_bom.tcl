# OrCAD Capture Skill — Phase 4 Read-Only BOM Exporter
#
# Enumerates placed PartInst objects across every schematic page of the active
# design (strictly read-only; never modifies the DSN) and writes structured JSON
# to @OUT_JSON@.  Returns AB_CAPTURE_BOM_V1 + base64 summary.

namespace eval ::abBom {}

proc ::abBom::jStr {val} {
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

proc ::abBom::readCStr {obj method} {
    set cs [DboTclHelper_sMakeCString]
    if {[catch {$obj $method $cs}]} { return "" }
    return [DboTclHelper_sGetConstCharPtr $cs]
}

proc ::abBom::readProp {obj propName} {
    set valCS [DboTclHelper_sMakeCString]
    set nmCS [DboTclHelper_sMakeCString $propName]
    if {[catch {$obj GetEffectivePropStringValue $nmCS $valCS}]} { return "" }
    return [DboTclHelper_sGetConstCharPtr $valCS]
}

proc ::abBom::toB64 {text} {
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

proc ::abBom::run {} {
    set outJson @OUT_JSON@
    file mkdir [file dirname $outJson]

    set lSession $::DboSession_s_pDboSession
    DboSession -this $lSession
    set design [$lSession GetActiveDesign]
    if {$design eq "NULL" || $design eq ""} {
        set payload "\{\"ok\":false,\"error\":\"No active Capture design\"\}"
        return [concat "AB_CAPTURE_BOM_V1\nPAYLOAD_B64=[::abBom::toB64 $payload]"]
    }

    set designName [::abBom::readCStr $design GetName]
    set stMod [DboState]
    set isModBefore -1
    catch {set isModBefore [$design IsModified $stMod]}
    $stMod -delete

    set st [DboState]
    set nullObj "NULL"
    set items [list]
    set pageCount 0

    set si [$design NewViewsIter $st $::IterDefs_SCHEMATICS]
    set v [$si NextView $st]
    while {$v ne $nullObj && $v ne ""} {
        set sch [DboViewToDboSchematic $v]
        set schName [::abBom::readCStr $sch GetName]
        set pi [$sch NewPagesIter $st]
        set pg [$pi NextPage $st]
        while {$pg ne $nullObj && $pg ne ""} {
            incr pageCount
            set pgName [::abBom::readCStr $pg GetName]
            set pIter [$pg NewPartInstsIter $st]
            set inst [$pIter NextPartInst $st]
            while {$inst ne $nullObj && $inst ne ""} {
                set ref [::abBom::readProp $inst "Part Reference"]
                set val [::abBom::readProp $inst "Value"]
                set fp [::abBom::readProp $inst "PCB Footprint"]
                set pn [::abBom::readProp $inst "Part Number"]
                set pkg [::abBom::readProp $inst "Source Package"]
                set lib [::abBom::readProp $inst "Source Library"]
                if {$pkg eq ""} {
                    catch {
                        set placed [DboPartInstToDboPlacedInst $inst]
                        set pkg [::abBom::readCStr $placed GetPackageName]
                    }
                }
                set entry "\{\"schematic\":[::abBom::jStr $schName],\"page\":[::abBom::jStr $pgName],"
                append entry "\"refdes\":[::abBom::jStr $ref],\"value\":[::abBom::jStr $val],"
                append entry "\"footprint\":[::abBom::jStr $fp],\"part_number\":[::abBom::jStr $pn],"
                append entry "\"package\":[::abBom::jStr $pkg],\"source_lib\":[::abBom::jStr $lib]\}"
                lappend items $entry
                set inst [$pIter NextPartInst $st]
            }
            catch {delete_DboPagePartInstsIter $pIter}
            set pg [$pi NextPage $st]
        }
        catch {delete_DboSchematicPagesIter $pi}
        set v [$si NextView $st]
    }
    catch {delete_DboLibViewsIter $si}
    $st -delete

    set stMod2 [DboState]
    set isModAfter -1
    catch {set isModAfter [$design IsModified $stMod2]}
    $stMod2 -delete

    set report "\{\"ok\":true,\"design\":[::abBom::jStr $designName],"
    append report "\"is_modified_before\":$isModBefore,\"is_modified_after\":$isModAfter,"
    append report "\"page_count\":$pageCount,\"item_count\":[llength $items],"
    append report "\"items\":\[[join $items ,]\]\}"

    set fp [open $outJson "w"]
    fconfigure $fp -encoding utf-8 -translation lf
    puts $fp $report
    close $fp

    set compact "\{\"ok\":true,\"out_json\":[::abBom::jStr $outJson],\"size\":[file size $outJson],"
    append compact "\"page_count\":$pageCount,\"item_count\":[llength $items],"
    append compact "\"is_modified_before\":$isModBefore,\"is_modified_after\":$isModAfter\}"
    return [concat "AB_CAPTURE_BOM_V1\nPAYLOAD_B64=[::abBom::toB64 $compact]"]
}

set __ab_bom_res [::abBom::run]
concat $__ab_bom_res
