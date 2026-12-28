# AirBridge OrCAD Capture Skill — Pure-Dbo Single-Package Export to .OLB
#
# Follows official SPB 17.2 capDB/capExportDesignCache.tcl:
#   NewCachesIter -> NextCachedObject -> GetObjectType == 31 (PACKAGE)
#   -> DboBaseObjectToDboLibObject -> DboLibObjectToDboPackage
#   -> CopyPackageAll -> MarkAllLibForSave -> SaveLib -> RemoveLib
#
# Strictly read-only on source .dsn; enforces staging root containment on both
# source .dsn and destination .olb.

namespace eval ::abDboExportPkg {}

proc ::abDboExportPkg::jsonEscape {s} {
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

proc ::abDboExportPkg::jStr {s} { return "\"[::abDboExportPkg::jsonEscape $s]\"" }

proc ::abDboExportPkg::b64Encode {data} {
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

proc ::abDboExportPkg::normalizeWinPath {path} {
    set p [string map [list "\\" "/"] [string trim $path]]
    while {[regexp {//} $p]} { set p [regsub -all {//} $p "/"] }
    set out [list]
    foreach seg [split $p "/"] {
        if {$seg eq "" && [llength $out] > 0} { continue }
        if {$seg eq "."} { continue }
        if {$seg eq ".."} {
            if {[llength $out] > 1} { set out [lrange $out 0 end-1] }
        } else { lappend out $seg }
    }
    return [string trimright [string tolower [join $out "/"]] "/"]
}

proc ::abDboExportPkg::isPathUnderRoot {candidate root} {
    if {[regexp {(^|[\\/])\.\.([\\/]|$)} $candidate]} { return 0 }
    set normC [::abDboExportPkg::normalizeWinPath $candidate]
    set normR [::abDboExportPkg::normalizeWinPath $root]
    if {$normC eq "" || $normR eq ""} { return 0 }
    if {$normC eq $normR} { return 1 }
    return [expr {[string first "${normR}/" $normC] == 0}]
}

proc ::abDboExportPkg::envelope {ok pkgName dstOlb dstSize stagingOk isModBefore isModAfter errMsg} {
    set okJ [expr {$ok ? "true" : "false"}]
    set stJ [expr {$stagingOk ? "true" : "false"}]
    set json "{\"ok\":$okJ,\"package\":[::abDboExportPkg::jStr $pkgName],\"dst_olb\":[::abDboExportPkg::jStr $dstOlb],\"dst_size\":$dstSize,\"staging_assert_ok\":$stJ,\"is_modified_before\":$isModBefore,\"is_modified_after\":$isModAfter,\"error\":[::abDboExportPkg::jStr $errMsg]}"
    return "AB_CAPTURE_EXPORT_PKG_V1\nPAYLOAD_B64=[::abDboExportPkg::b64Encode $json]"
}

proc ::abDboExportPkg::run {dsnPath pkgName dstOlb stagingRoot overwriteFlag} {
    set nullObj "NULL"
    if {$stagingRoot eq ""} {
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 0 -1 -1 "staging_root_required"]
    }
    if {![::abDboExportPkg::isPathUnderRoot $dsnPath $stagingRoot]} {
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 0 -1 -1 "staging_escape_denied:input_dsn"]
    }
    if {![::abDboExportPkg::isPathUnderRoot $dstOlb $stagingRoot]} {
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 0 -1 -1 "staging_escape_denied:dst_olb"]
    }
    if {![file isfile $dsnPath]} {
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 0 -1 -1 "source_dsn_missing"]
    }
    if {[file exists $dstOlb] && !$overwriteFlag} {
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 1 -1 -1 "dst_olb_exists"]
    }

    set parent [file dirname $dstOlb]
    if {$parent ne "" && $parent ne "."} { file mkdir $parent }

    set lStatus [DboState]
    set lSession [DboTclHelper_sCreateSession]
    set csDsn [DboTclHelper_sMakeCString $dsnPath]
    set rc [catch {set lDesign [$lSession GetDesignAndSchematics $csDsn $lStatus]} err]
    if {$rc != 0 || $lDesign eq $nullObj || $lDesign eq ""} {
        catch {$lStatus -delete}
        catch {DboTclHelper_sDeleteSession $lSession}
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 0 -1 -1 "open_failed:$err"]
    }

    set csActual [DboTclHelper_sMakeCString]
    $lDesign GetName $csActual
    set actualPath [DboTclHelper_sGetConstCharPtr $csActual]
    if {$actualPath eq "" || ![::abDboExportPkg::isPathUnderRoot $actualPath $stagingRoot]} {
        catch {$lSession RemoveDesign $lDesign}
        catch {DboTclHelper_sDeleteSession $lSession}
        catch {$lStatus -delete}
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 0 -1 -1 "staging_escape_denied:dbo_name"]
    }

    set isModBefore -1
    catch {set isModBefore [$lDesign IsModified $lStatus]}

    set foundObj $nullObj
    set dch [$lDesign NewCachesIter $lStatus]
    set cObj [$dch NextCachedObject $lStatus]
    while {$cObj ne $nullObj && $cObj ne ""} {
        set objType -1
        catch {set objType [$cObj GetObjectType]}
        if {$objType == 31} {
            set csNm [DboTclHelper_sMakeCString ""]
            $cObj GetName $csNm
            set nm [DboTclHelper_sGetConstCharPtr $csNm]
            if {$nm eq $pkgName} {
                set foundObj $cObj
                break
            }
        }
        set cObj [$dch NextCachedObject $lStatus]
    }
    catch {delete_DboLibCachesIter $dch}

    if {$foundObj eq $nullObj} {
        set isModAfter -1
        catch {set isModAfter [$lDesign IsModified $lStatus]}
        catch {$lSession RemoveDesign $lDesign}
        catch {DboTclHelper_sDeleteSession $lSession}
        catch {$lStatus -delete}
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 1 $isModBefore $isModAfter "package_not_found"]
    }

    if {[file exists $dstOlb] && $overwriteFlag} {
        catch {file delete -force -- $dstOlb}
    }

    set csLib [DboTclHelper_sMakeCString $dstOlb]
    set pLib [$lSession CreateLib $csLib $lStatus]
    set failed 0
    catch {set failed [$lStatus Failed]}
    if {$failed == 1 || $pLib eq $nullObj || $pLib eq ""} {
        set isModAfter -1
        catch {set isModAfter [$lDesign IsModified $lStatus]}
        catch {$lSession RemoveDesign $lDesign}
        catch {DboTclHelper_sDeleteSession $lSession}
        catch {$lStatus -delete}
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 1 $isModBefore $isModAfter "create_lib_failed"]
    }

    set libObj [DboBaseObjectToDboLibObject $foundObj]
    set pkgObj [DboLibObjectToDboPackage $libObj]
    set csPkg [DboTclHelper_sMakeCString $pkgName]
    $pLib CopyPackageAll $pkgObj $csPkg $lStatus
    $lSession MarkAllLibForSave $pLib
    $lSession SaveLib $pLib
    $lSession RemoveLib $pLib

    set isModAfter -1
    catch {set isModAfter [$lDesign IsModified $lStatus]}
    catch {$lSession RemoveDesign $lDesign}
    catch {DboTclHelper_sDeleteSession $lSession}
    catch {$lStatus -delete}

    if {![file isfile $dstOlb]} {
        return [::abDboExportPkg::envelope 0 $pkgName $dstOlb 0 1 $isModBefore $isModAfter "olb_not_written"]
    }
    set sz [file size $dstOlb]
    return [::abDboExportPkg::envelope 1 $pkgName $dstOlb $sz 1 $isModBefore $isModAfter ""]
}

::abDboExportPkg::run @DSN@ @PACKAGE_NAME@ @DST_OLB@ @STAGING_ROOT@ @OVERWRITE@
