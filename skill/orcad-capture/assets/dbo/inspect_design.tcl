# AirBridge OrCAD Capture Skill — Standalone Pure-Dbo Read-Only Design Inspector (Schema v2)
#
# Decoupled from xmatic_ops.tcl (XMATIC XML round-trip). Runs inside an already-READY
# Skill-owned Capture session via CaptureTclQueue.
#
# Strictly read-only:
#   - Enforces staging root containment on $dsn GetName before reading anything.
#   - Never saves, modifies, deletes, or writes back to any .dsn/.opj/.olb file.
#   - Never pops GUI message boxes.
#   - Outputs structured Schema v2 JSON (no "sch/page:net" or "page|ref|val" strings).

namespace eval ::abDboInspect {}

proc ::abDboInspect::jsonEscape {s} {
    # Fast C-level escaping for standard JSON control/quote/backslash chars.
    set out [string map [list \
        "\\" "\\\\" \
        "\"" "\\\"" \
        "\b" "\\b" \
        "\f" "\\f" \
        "\n" "\\n" \
        "\r" "\\r" \
        "\t" "\\t" \
    ] $s]
    # Escape remaining C0 control chars and non-ASCII chars as \uXXXX only when present.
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

proc ::abDboInspect::jStr {s} {
    return "\"[::abDboInspect::jsonEscape $s]\""
}

proc ::abDboInspect::jBool {v} {
    return [expr {$v ? "true" : "false"}]
}

proc ::abDboInspect::jListStr {items} {
    set parts [list]
    foreach x $items {
        lappend parts [::abDboInspect::jStr $x]
    }
    return "\[[join $parts ,]\]"
}

proc ::abDboInspect::jObj {kvList} {
    set parts [list]
    foreach {k v} $kvList {
        lappend parts "\"[::abDboInspect::jsonEscape $k]\":$v"
    }
    return "\{[join $parts ,]\}"
}

proc ::abDboInspect::hasNonAscii {s} {
    return [regexp {[^\x00-\x7f]} $s]
}

proc ::abDboInspect::isOffGrid10 {x y} {
    set xi 0; set yi 0
    if {[catch {set xi [expr {int($x)}]}] || [catch {set yi [expr {int($y)}]}]} {
        return 0
    }
    return [expr {(abs($xi) % 10) != 0 || (abs($yi) % 10) != 0}]
}

proc ::abDboInspect::b64Encode {data} {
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

proc ::abDboInspect::readCStr {obj method} {
    set cs [DboTclHelper_sMakeCString]
    if {[catch {$obj $method $cs}]} { return "" }
    return [DboTclHelper_sGetConstCharPtr $cs]
}

proc ::abDboInspect::readProp {obj propName} {
    set nmCs [DboTclHelper_sMakeCString $propName]
    set valCs [DboTclHelper_sMakeCString]
    set st ""
    if {[catch {set st [$obj GetEffectivePropStringValue $nmCs $valCs]}]} {
        return ""
    }
    set ok 1
    if {$st ne "" && $st ne "NULL" && [llength [info commands $st]] > 0} {
        catch {set ok [expr {[$st OK] ? 1 : 0}]}
        catch {$st -delete}
    }
    if {!$ok} { return "" }
    return [DboTclHelper_sGetConstCharPtr $valCs]
}

proc ::abDboInspect::normalizeWinPath {path} {
    set p [string map [list "\\" "/"] [string trim $path]]
    while {[regexp {//} $p]} {
        set p [regsub -all {//} $p "/"]
    }
    # Collapse simple /./ and /../ segments without touching disk.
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
    set res [string tolower [join $out "/"]]
    set res [string trimright $res "/"]
    return $res
}

proc ::abDboInspect::isPathUnderRoot {candidate root} {
    set normC [::abDboInspect::normalizeWinPath $candidate]
    set normR [::abDboInspect::normalizeWinPath $root]
    if {$normC eq "" || $normR eq ""} {
        return 0
    }
    # Reject raw traversal tokens as defense in depth.
    if {[regexp {(^|[\\/])\.\.([\\/]|$)} $candidate]} {
        return 0
    }
    if {$normC eq $normR} {
        return 1
    }
    set prefix "${normR}/"
    return [expr {[string first $prefix $normC] == 0}]
}

proc ::abDboInspect::ensureParentDir {path} {
    set parent [file dirname $path]
    if {$parent ne "" && $parent ne "."} {
        file mkdir $parent
    }
}

proc ::abDboInspect::appendSample {listVar item limit} {
    upvar 1 $listVar lst
    if {[llength $lst] < $limit} {
        lappend lst $item
    }
}

proc ::abDboInspect::ratio {part total} {
    if {$total <= 0} { return "0.0" }
    return [format "%.4f" [expr {double($part) / double($total)}]]
}

proc ::abDboInspect::writeEnvelope {ok dstPath dstSize errMsg stagingOk isModBefore isModAfter mode extraPairs} {
    set kvs [list \
        "schema_version" 2 \
        "ok" [::abDboInspect::jBool $ok] \
        "mode" [::abDboInspect::jStr $mode] \
        "dst" [::abDboInspect::jStr $dstPath] \
        "dst_size" $dstSize \
        "staging_assert_ok" [::abDboInspect::jBool $stagingOk] \
        "is_modified_before" $isModBefore \
        "is_modified_after" $isModAfter \
        "error" [::abDboInspect::jStr $errMsg] \
    ]
    foreach {k v} $extraPairs {
        lappend kvs $k $v
    }
    set payload [::abDboInspect::jObj $kvs]
    set b64 [::abDboInspect::b64Encode $payload]
    return "AB_CAPTURE_DBO_INSPECT_V2\nPAYLOAD_B64=$b64"
}

proc ::abDboInspect::run {dsnPath dstJson stagingRoot mode filterSch filterPage useActive} {
    set nullObj "NULL"
    set sampleLimit 20
    set openedHere 0
    set lSession ""
    set lDesign $nullObj
    set lStatus ""
    set orjsonAvailable [expr {[llength [info commands orjson_new]] > 0 ? 1 : 0}]

    if {$stagingRoot eq ""} {
        return [::abDboInspect::writeEnvelope 0 $dstJson 0 "staging_root_required" 0 -1 -1 $mode {}]
    }
    if {$dsnPath ne "" && ![::abDboInspect::isPathUnderRoot $dsnPath $stagingRoot]} {
        return [::abDboInspect::writeEnvelope 0 $dstJson 0 "staging_escape_denied:input_dsn:$dsnPath" 0 -1 -1 $mode {}]
    }

    ::abDboInspect::ensureParentDir $dstJson
    set lStatus [DboState]

    if {$useActive} {
        if {[catch {
            set lSession $::DboSession_s_pDboSession
            DboSession -this $lSession
            set lDesign [$lSession GetActiveDesign]
        } err]} {
            catch {$lStatus -delete}
            return [::abDboInspect::writeEnvelope 0 $dstJson 0 "active_design_failed:$err" 0 -1 -1 $mode {}]
        }
        if {$lDesign eq $nullObj || $lDesign eq ""} {
            catch {$lStatus -delete}
            return [::abDboInspect::writeEnvelope 0 $dstJson 0 "no_active_design" 0 -1 -1 $mode {}]
        }
    } else {
        if {![file isfile $dsnPath]} {
            catch {$lStatus -delete}
            return [::abDboInspect::writeEnvelope 0 $dstJson 0 "source_dsn_missing:$dsnPath" 0 -1 -1 $mode {}]
        }
        set rc [catch {
            set lSession [DboTclHelper_sCreateSession]
            set csPath [DboTclHelper_sMakeCString $dsnPath]
            set lDesign [$lSession GetDesignAndSchematics $csPath $lStatus]
        } err]
        if {$rc != 0 || $lDesign eq $nullObj || $lDesign eq ""} {
            catch {$lStatus -delete}
            catch {DboTclHelper_sDeleteSession $lSession}
            return [::abDboInspect::writeEnvelope 0 $dstJson 0 "open_failed:$err" 0 -1 -1 $mode {}]
        }
        set openedHere 1
    }

    # HARD STAGING CONTAINMENT ASSERTION on the actual DboDesign path returned by Capture.
    set actualPath [::abDboInspect::readCStr $lDesign GetName]
    if {$actualPath eq "" || ![::abDboInspect::isPathUnderRoot $actualPath $stagingRoot]} {
        if {$openedHere} {
            catch {$lSession RemoveDesign $lDesign}
            catch {DboTclHelper_sDeleteSession $lSession}
        }
        catch {$lStatus -delete}
        return [::abDboInspect::writeEnvelope 0 $dstJson 0 "staging_escape_denied:dbo_name:$actualPath" 0 -1 -1 $mode {}]
    }

    set isModBefore -1
    catch {set isModBefore [$lDesign IsModified $lStatus]}

    set rootSchName ""
    catch {
        set rootSch [$lDesign GetRoot]
        if {$rootSch ne $nullObj && $rootSch ne ""} {
            set rootSchName [::abDboInspect::readCStr $rootSch GetName]
        }
    }

    # --- Design Cache Audit (runs in recon mode) ---
    set cacheTotal 0
    set cachePkgCounts [dict create]
    set sourceLibCounts [dict create]
    set nonAsciiSourceLibs [list]
    set dupPkgNames [list]
    set multiSectionPkgs [list]
    set heteroPkgs [list]
    set pkgSectionCount [dict create]
    set pkgIsHomo [dict create]

    if {$mode eq "recon"} {
        catch {
            set cIter [$lDesign NewCachesIter $lStatus]
            # Official SPB 17.2 capExportDesignCache.tcl API: NextCachedObject + type 31 (PACKAGE).
            set cObj [$cIter NextCachedObject $lStatus]
            while {$cObj ne $nullObj && $cObj ne ""} {
                set objType -1
                catch {set objType [$cObj GetObjectType]}
                if {$objType == 31} {
                    incr cacheTotal
                    set libObj $cObj
                    set pkgObj $cObj
                    catch {set libObj [DboBaseObjectToDboLibObject $cObj]}
                    catch {set pkgObj [DboLibObjectToDboPackage $libObj]}
                    set pkgName [::abDboInspect::readCStr $pkgObj GetName]
                    if {$pkgName eq ""} { set pkgName [::abDboInspect::readCStr $cObj GetName] }
                    set srcLib [::abDboInspect::readCStr $pkgObj GetSourceLibName]
                    if {$srcLib eq ""} { set srcLib [::abDboInspect::readCStr $libObj GetSourceLibName] }
                    if {$srcLib eq ""} { set srcLib [::abDboInspect::readProp $pkgObj "Source Library"] }
                    if {$pkgName ne ""} {
                        set prev [expr {[dict exists $cachePkgCounts $pkgName] ? [dict get $cachePkgCounts $pkgName] : 0}]
                        dict set cachePkgCounts $pkgName [expr {$prev + 1}]
                    }
                    if {$srcLib ne ""} {
                        set prevLib [expr {[dict exists $sourceLibCounts $srcLib] ? [dict get $sourceLibCounts $srcLib] : 0}]
                        dict set sourceLibCounts $srcLib [expr {$prevLib + 1}]
                    }
                    set partCount 1
                    if {[catch {set partCount [$pkgObj GetPartCount $lStatus]}] || $partCount < 1} {
                        if {[catch {set partCount [$pkgObj GetPartCount]}] || $partCount < 1} {
                            catch {
                                set pi [$pkgObj NewPartsIter $lStatus]
                                set cnt 0
                                set pp [$pi NextPart $lStatus]
                                while {$pp ne $nullObj && $pp ne ""} {
                                    incr cnt
                                    set pp [$pi NextPart $lStatus]
                                }
                                catch {delete_DboPackagePartsIter $pi}
                                if {$cnt > 0} { set partCount $cnt }
                            }
                        }
                    }
                    set isHomo 1
                    if {[catch {set isHomo [$pkgObj IsHomogeneous $lStatus]}]} {
                        if {[catch {set isHomo [$pkgObj IsHomogeneous]}]} {
                            catch {set isHomo [$pkgObj GetIsHomogeneous $lStatus]}
                        }
                    }
                    if {$pkgName ne ""} {
                        dict set pkgSectionCount $pkgName $partCount
                        dict set pkgIsHomo $pkgName $isHomo
                        if {$partCount > 1} {
                            lappend multiSectionPkgs [::abDboInspect::jObj [list \
                                "package" [::abDboInspect::jStr $pkgName] \
                                "parts_per_pkg" $partCount \
                                "is_homogeneous" [::abDboInspect::jBool $isHomo] \
                            ]]
                            if {!$isHomo} {
                                lappend heteroPkgs $pkgName
                            }
                        }
                    }
                }
                set cObj [$cIter NextCachedObject $lStatus]
            }
            catch {delete_DboLibCachesIter $cIter}
        }
        dict for {pk cnt} $cachePkgCounts {
            if {$cnt > 1} { lappend dupPkgNames $pk }
        }
        dict for {libPath cnt} $sourceLibCounts {
            if {[::abDboInspect::hasNonAscii $libPath]} {
                lappend nonAsciiSourceLibs $libPath
            }
        }
    }

    # --- Traverse Schematics & Pages ---
    set schNames [list]
    set pageObjsJson [list]
    set detailPartsJson [list]
    set detailPinsJson [list]
    set detailWiresJson [list]
    set detailGlobalsJson [list]
    set detailOffpagesJson [list]
    set detailPortsJson [list]
    set detailAliasesJson [list]
    set detailNetsJson [list]
    set seenNetKeys [dict create]

    set totalPages 0
    set totalParts 0
    set totalPins 0
    set totalWires 0
    set totalGlobals 0
    set totalOffpages 0
    set totalPorts 0
    set totalBuses 0
    set totalAliases 0
    set totalHBlocks 0
    set totalOccCount 0
    set occRefDiffCount 0
    set occRefDiffSample [list]
    set hiddenPowerPinCount 0
    set hiddenPowerPinSample [list]
    set refPages [dict create]
    set refSections [dict create]
    set offGridParts 0
    set offGridPins 0
    set offGridWires 0
    set offpageSample [list]
    set portSample [list]
    set globalSample [list]
    set aliasSample [list]
    set mixedPrimitivePages [list]
    set nonAsciiPages [list]
    set nonAsciiValueSample [list]
    set nonAsciiNetSample [list]
    set nonAsciiTotal 0

    set sIter [$lDesign NewViewsIter $lStatus $::IterDefs_SCHEMATICS]
    set vObj [$sIter NextView $lStatus]
    while {$vObj ne $nullObj && $vObj ne ""} {
        set lSch [DboViewToDboSchematic $vObj]
        set schName [::abDboInspect::readCStr $lSch GetName]
        lappend schNames $schName

        set pIter [$lSch NewPagesIter $lStatus]
        set pObj [$pIter NextPage $lStatus]
        while {$pObj ne $nullObj && $pObj ne ""} {
            set pName [::abDboInspect::readCStr $pObj GetName]

            if {$mode eq "page"} {
                if {$filterSch ne "" && $schName ne $filterSch} {
                    set pObj [$pIter NextPage $lStatus]
                    continue
                }
                if {$filterPage ne "" && $pName ne $filterPage} {
                    set pObj [$pIter NextPage $lStatus]
                    continue
                }
            }

            incr totalPages
            if {[::abDboInspect::hasNonAscii $pName]} {
                incr nonAsciiTotal
                lappend nonAsciiPages [::abDboInspect::jObj [list \
                    "schematic" [::abDboInspect::jStr $schName] \
                    "page" [::abDboInspect::jStr $pName] \
                ]]
            }

            set pParts 0
            set pPins 0
            set pWires 0
            set pGlobals 0
            set pOffpages 0
            set pPorts 0
            set pBuses 0
            set pAliases 0
            set pHBlocks 0
            set pOffGridParts 0
            set pOffGridPins 0
            set pOffGridWires 0

            # Nets (for page detail & non-ASCII net sampling)
            catch {
                DboPageNetsIter lPageNetsIter $pObj $::IterDefs_ALL
                set nObj [lPageNetsIter NextNet $lStatus]
                while {$nObj ne $nullObj && $nObj ne ""} {
                    set nn [::abDboInspect::readCStr $nObj GetNetName]
                    if {$nn eq ""} { set nn [::abDboInspect::readCStr $nObj GetName] }
                    if {$nn ne ""} {
                        if {[::abDboInspect::hasNonAscii $nn]} {
                            incr nonAsciiTotal
                            ::abDboInspect::appendSample nonAsciiNetSample $nn $sampleLimit
                        }
                        if {$mode eq "page"} {
                            set nk [list $schName $pName $nn]
                            if {![dict exists $seenNetKeys $nk]} {
                                dict set seenNetKeys $nk 1
                                lappend detailNetsJson [::abDboInspect::jObj [list \
                                    "schematic" [::abDboInspect::jStr $schName] \
                                    "page" [::abDboInspect::jStr $pName] \
                                    "name" [::abDboInspect::jStr $nn] \
                                ]]
                            }
                        }
                    }
                    set nObj [lPageNetsIter NextNet $lStatus]
                }
            }

            # PartInsts (PlacedInst + Hierarchical blocks)
            if {$mode ne "summary"} {
                set piIter [$pObj NewPartInstsIter $lStatus]
                set piObj [$piIter NextPartInst $lStatus]
                while {$piObj ne $nullObj && $piObj ne ""} {
                    # Detect hierarchical block (child schematic)
                    set isHBlock 0
                    catch {
                        set subSch [$piObj GetContentsView $lStatus]
                        if {$subSch ne $nullObj && $subSch ne ""} {
                            set isHBlock 1
                        }
                    }
                    if {$isHBlock} {
                        incr pHBlocks
                        incr totalHBlocks
                    }

                    set placed $nullObj
                    catch {set placed [DboPartInstToDboPlacedInst $piObj]}
                    if {$placed ne $nullObj && $placed ne ""} {
                        incr pParts
                        incr totalParts
                        set ref [::abDboInspect::readCStr $placed GetReference]
                        set val [::abDboInspect::readCStr $placed GetPartValue]
                        set fp [::abDboInspect::readProp $placed "PCB Footprint"]
                        set pkgName [::abDboInspect::readCStr $placed GetPackageName]
                        if {$pkgName eq ""} { set pkgName [::abDboInspect::readProp $placed "Source Package"] }
                        set srcLib [::abDboInspect::readProp $placed "Source Library"]
                        set lx 0; set ly 0; set rot 0
                        catch {
                            set pt [$placed GetLocation $lStatus]
                            set lx [DboTclHelper_sGetCPointX $pt]
                            set ly [DboTclHelper_sGetCPointY $pt]
                            set rot [$placed GetRotation $lStatus]
                        }
                        set pOffGrid [::abDboInspect::isOffGrid10 $lx $ly]
                        if {$pOffGrid} {
                            incr pOffGridParts
                            incr offGridParts
                        }
                        if {[::abDboInspect::hasNonAscii $val]} {
                            incr nonAsciiTotal
                            ::abDboInspect::appendSample nonAsciiValueSample $val $sampleLimit
                        }
                        # Official SPB 17.2 section designator: DboPlacedInst::GetDevice -> DboDevice::GetDesignator.
                        set secIdx ""
                        catch {
                            set devObj [$placed GetDevice $lStatus]
                            if {$devObj ne $nullObj && $devObj ne ""} {
                                set secIdx [::abDboInspect::readCStr $devObj GetDesignator]
                            }
                        }
                        if {$secIdx eq ""} {
                            catch {set secIdx [::abDboInspect::readCStr $placed GetPartIndex]}
                        }
                        if {$secIdx eq "" && $ref ne ""} {
                            set dispRef [::abDboInspect::readProp $placed "Part Reference"]
                            if {[string length $dispRef] > [string length $ref] && [string first $ref $dispRef] == 0} {
                                set secIdx [string range $dispRef [string length $ref] end]
                            }
                        }
                        if {$ref ne ""} {
                            dict lappend refPages $ref [::abDboInspect::jObj [list \
                                "schematic" [::abDboInspect::jStr $schName] \
                                "page" [::abDboInspect::jStr $pName] \
                            ]]
                            if {$secIdx ne ""} {
                                dict lappend refSections $ref $secIdx
                            }
                        }

                        # Instance vs Occurrence check
                        catch {
                            set occIter [$placed NewOccurrencesIter $lStatus]
                            set occObj [$occIter NextOccurrence $lStatus]
                            while {$occObj ne $nullObj && $occObj ne ""} {
                                incr totalOccCount
                                set occRef [::abDboInspect::readProp $occObj "Part Reference"]
                                if {$occRef ne "" && $ref ne "" && $occRef ne $ref} {
                                    incr occRefDiffCount
                                    ::abDboInspect::appendSample occRefDiffSample [::abDboInspect::jObj [list \
                                        "schematic" [::abDboInspect::jStr $schName] \
                                        "page" [::abDboInspect::jStr $pName] \
                                        "instance_ref" [::abDboInspect::jStr $ref] \
                                        "occurrence_ref" [::abDboInspect::jStr $occRef] \
                                    ]] $sampleLimit
                                }
                                set occObj [$occIter NextOccurrence $lStatus]
                            }
                            catch {delete_DboPartInstOccurrencesIter $occIter}
                        }

                        if {$mode eq "page"} {
                            set partPkgCount 1
                            if {$pkgName ne "" && [dict exists $pkgSectionCount $pkgName]} {
                                set partPkgCount [dict get $pkgSectionCount $pkgName]
                            }
                            lappend detailPartsJson [::abDboInspect::jObj [list \
                                "schematic" [::abDboInspect::jStr $schName] \
                                "page" [::abDboInspect::jStr $pName] \
                                "ref" [::abDboInspect::jStr $ref] \
                                "value" [::abDboInspect::jStr $val] \
                                "footprint" [::abDboInspect::jStr $fp] \
                                "package" [::abDboInspect::jStr $pkgName] \
                                "source_lib" [::abDboInspect::jStr $srcLib] \
                                "section_index" [::abDboInspect::jStr $secIdx] \
                                "parts_per_pkg" $partPkgCount \
                                "x" $lx \
                                "y" $ly \
                                "rotation" $rot \
                                "is_off_grid_10" [::abDboInspect::jBool $pOffGrid] \
                            ]]
                        }

                        # Pins
                        set pni [$placed NewPinsIter $lStatus]
                        set pnObj [$pni NextPin $lStatus]
                        while {$pnObj ne $nullObj && $pnObj ne ""} {
                            incr pPins
                            incr totalPins
                            set pnum [::abDboInspect::readCStr $pnObj GetPinNumber]
                            set pname [::abDboInspect::readCStr $pnObj GetPinName]
                            set ptype -1
                            catch {set ptype [$pnObj GetPinType $lStatus]}
                            set isVis 1
                            catch {set isVis [expr {[$pnObj GetIsVisible $lStatus] ? 1 : 0}]}
                            set isNc 0
                            catch {set isNc [expr {[$pnObj GetIsNoConnect $lStatus] ? 1 : 0}]}
                            set nname [::abDboInspect::readCStr $pnObj GetNetName]
                            if {$nname eq ""} {
                                catch {
                                    set netObj [$pnObj GetNet $lStatus]
                                    if {$netObj ne $nullObj && $netObj ne ""} {
                                        set nname [::abDboInspect::readCStr $netObj GetNetName]
                                        if {$nname eq ""} {
                                            set nname [::abDboInspect::readCStr $netObj GetName]
                                        }
                                    }
                                }
                            }
                            set hx 0; set hy 0
                            catch {
                                set hp [$pnObj GetHotSpot $lStatus]
                                set hx [DboTclHelper_sGetCPointX $hp]
                                set hy [DboTclHelper_sGetCPointY $hp]
                            }
                            set pinOffGrid [::abDboInspect::isOffGrid10 $hx $hy]
                            if {$pinOffGrid} {
                                incr pOffGridPins
                                incr offGridPins
                            }
                            # Capture Power Pin type is 7; invisible power pins bind by pin name without wires.
                            set isHiddenPwr [expr {($ptype == 7 && !$isVis) ? 1 : 0}]
                            if {$isHiddenPwr} {
                                incr hiddenPowerPinCount
                                ::abDboInspect::appendSample hiddenPowerPinSample [::abDboInspect::jObj [list \
                                    "schematic" [::abDboInspect::jStr $schName] \
                                    "page" [::abDboInspect::jStr $pName] \
                                    "ref" [::abDboInspect::jStr $ref] \
                                    "pin_number" [::abDboInspect::jStr $pnum] \
                                    "pin_name" [::abDboInspect::jStr $pname] \
                                    "net" [::abDboInspect::jStr $nname] \
                                ]] $sampleLimit
                            }
                            if {$mode eq "page"} {
                                lappend detailPinsJson [::abDboInspect::jObj [list \
                                    "schematic" [::abDboInspect::jStr $schName] \
                                    "page" [::abDboInspect::jStr $pName] \
                                    "ref" [::abDboInspect::jStr $ref] \
                                    "pin_number" [::abDboInspect::jStr $pnum] \
                                    "pin_name" [::abDboInspect::jStr $pname] \
                                    "net" [::abDboInspect::jStr $nname] \
                                    "pin_type" $ptype \
                                    "is_visible" [::abDboInspect::jBool $isVis] \
                                    "is_nc" [::abDboInspect::jBool $isNc] \
                                    "is_power_hidden" [::abDboInspect::jBool $isHiddenPwr] \
                                    "hotpt_x" $hx \
                                    "hotpt_y" $hy \
                                    "is_off_grid_10" [::abDboInspect::jBool $pinOffGrid] \
                                ]]
                            }
                            set pnObj [$pni NextPin $lStatus]
                        }
                        catch {delete_DboPartInstPinsIter $pni}
                    }
                    set piObj [$piIter NextPartInst $lStatus]
                }
                catch {delete_DboPagePartInstsIter $piIter}
            }

            # Wires & Aliases & Buses
            set wIter [$pObj NewWiresIter $lStatus]
            set wObj [$wIter NextWire $lStatus]
            while {$wObj ne $nullObj && $wObj ne ""} {
                set isBus 0
                catch {
                    set wType [$wObj GetObjectType]
                    if {[string match "*Bus*" $wType]} { set isBus 1 }
                }
                if {$isBus} {
                    incr pBuses
                    incr totalBuses
                }
                incr pWires
                incr totalWires
                set sx 0; set sy 0; set ex 0; set ey 0
                set wn [::abDboInspect::readCStr $wObj GetNetName]
                catch {
                    set sp [$wObj GetStartPoint $lStatus]
                    set sx [DboTclHelper_sGetCPointX $sp]
                    set sy [DboTclHelper_sGetCPointY $sp]
                    set ep [$wObj GetEndPoint $lStatus]
                    set ex [DboTclHelper_sGetCPointX $ep]
                    set ey [DboTclHelper_sGetCPointY $ep]
                }
                set wOffGrid [expr {[::abDboInspect::isOffGrid10 $sx $sy] || [::abDboInspect::isOffGrid10 $ex $ey]}]
                if {$wOffGrid} {
                    incr pOffGridWires
                    incr offGridWires
                }
                if {$mode eq "page"} {
                    lappend detailWiresJson [::abDboInspect::jObj [list \
                        "schematic" [::abDboInspect::jStr $schName] \
                        "page" [::abDboInspect::jStr $pName] \
                        "x1" $sx \
                        "y1" $sy \
                        "x2" $ex \
                        "y2" $ey \
                        "net" [::abDboInspect::jStr $wn] \
                        "is_bus" [::abDboInspect::jBool $isBus] \
                        "is_off_grid_10" [::abDboInspect::jBool $wOffGrid] \
                    ]]
                }
                catch {
                    DboWireAliasesIter alIter $wObj
                    set alObj [alIter NextAlias $lStatus]
                    while {$alObj ne $nullObj && $alObj ne ""} {
                        incr pAliases
                        incr totalAliases
                        set alName [::abDboInspect::readCStr $alObj GetName]
                        if {$alName ne ""} {
                            ::abDboInspect::appendSample aliasSample $alName $sampleLimit
                            if {$mode eq "page"} {
                                set ax 0; set ay 0
                                catch {
                                    set ap [$alObj GetLocation $lStatus]
                                    set ax [DboTclHelper_sGetCPointX $ap]
                                    set ay [DboTclHelper_sGetCPointY $ap]
                                }
                                lappend detailAliasesJson [::abDboInspect::jObj [list \
                                    "schematic" [::abDboInspect::jStr $schName] \
                                    "page" [::abDboInspect::jStr $pName] \
                                    "name" [::abDboInspect::jStr $alName] \
                                    "x" $ax \
                                    "y" $ay \
                                ]]
                            }
                        }
                        set alObj [alIter NextAlias $lStatus]
                    }
                }
                set wObj [$wIter NextWire $lStatus]
            }
            catch {delete_DboPageWiresIter $wIter}

            # Globals
            catch {
                set gIter [$pObj NewGlobalsIter $lStatus]
                set gObj [$gIter NextGlobal $lStatus]
                while {$gObj ne $nullObj && $gObj ne ""} {
                    incr pGlobals
                    incr totalGlobals
                    set gName [::abDboInspect::readCStr $gObj GetName]
                    if {$gName ne ""} { ::abDboInspect::appendSample globalSample $gName $sampleLimit }
                    if {$mode eq "page"} {
                        set gx 0; set gy 0
                        catch {
                            set gp [$gObj GetLocation $lStatus]
                            set gx [DboTclHelper_sGetCPointX $gp]
                            set gy [DboTclHelper_sGetCPointY $gp]
                        }
                        lappend detailGlobalsJson [::abDboInspect::jObj [list \
                            "schematic" [::abDboInspect::jStr $schName] \
                            "page" [::abDboInspect::jStr $pName] \
                            "name" [::abDboInspect::jStr $gName] \
                            "x" $gx \
                            "y" $gy \
                        ]]
                    }
                    set gObj [$gIter NextGlobal $lStatus]
                }
                catch {delete_DboPageGlobalsIter $gIter}
            }

            # Off-Page Connectors
            catch {
                set opIter [$pObj NewOffPageConnectorsIter $lStatus]
                set opObj [$opIter NextOffPageConnector $lStatus]
                while {$opObj ne $nullObj && $opObj ne ""} {
                    incr pOffpages
                    incr totalOffpages
                    set opName [::abDboInspect::readCStr $opObj GetName]
                    if {$opName ne ""} { ::abDboInspect::appendSample offpageSample $opName $sampleLimit }
                    if {$mode eq "page"} {
                        set ox 0; set oy 0
                        catch {
                            set opt [$opObj GetLocation $lStatus]
                            set ox [DboTclHelper_sGetCPointX $opt]
                            set oy [DboTclHelper_sGetCPointY $opt]
                        }
                        lappend detailOffpagesJson [::abDboInspect::jObj [list \
                            "schematic" [::abDboInspect::jStr $schName] \
                            "page" [::abDboInspect::jStr $pName] \
                            "name" [::abDboInspect::jStr $opName] \
                            "x" $ox \
                            "y" $oy \
                        ]]
                    }
                    set opObj [$opIter NextOffPageConnector $lStatus]
                }
                catch {delete_DboPageOffPageConnectorsIter $opIter}
            }

            # Hierarchical Ports
            catch {
                set ptIter [$pObj NewPortsIter $lStatus]
                set ptObj [$ptIter NextPort $lStatus]
                while {$ptObj ne $nullObj && $ptObj ne ""} {
                    incr pPorts
                    incr totalPorts
                    set ptName [::abDboInspect::readCStr $ptObj GetName]
                    if {$ptName ne ""} { ::abDboInspect::appendSample portSample $ptName $sampleLimit }
                    if {$mode eq "page"} {
                        set ptx 0; set pty 0
                        catch {
                            set ppt [$ptObj GetLocation $lStatus]
                            set ptx [DboTclHelper_sGetCPointX $ppt]
                            set pty [DboTclHelper_sGetCPointY $ppt]
                        }
                        lappend detailPortsJson [::abDboInspect::jObj [list \
                            "schematic" [::abDboInspect::jStr $schName] \
                            "page" [::abDboInspect::jStr $pName] \
                            "name" [::abDboInspect::jStr $ptName] \
                            "x" $ptx \
                            "y" $pty \
                        ]]
                    }
                    set ptObj [$ptIter NextPort $lStatus]
                }
                catch {delete_DboPagePortsIter $ptIter}
            }

            # Detect pages mixing Off-Page + Port + Global + Alias
            set primKinds 0
            if {$pOffpages > 0} { incr primKinds }
            if {$pPorts > 0} { incr primKinds }
            if {$pGlobals > 0} { incr primKinds }
            if {$pAliases > 0} { incr primKinds }
            if {$primKinds >= 3} {
                lappend mixedPrimitivePages [::abDboInspect::jObj [list \
                    "schematic" [::abDboInspect::jStr $schName] \
                    "page" [::abDboInspect::jStr $pName] \
                    "offpages" $pOffpages \
                    "ports" $pPorts \
                    "globals" $pGlobals \
                    "aliases" $pAliases \
                ]]
            }

            lappend pageObjsJson [::abDboInspect::jObj [list \
                "schematic" [::abDboInspect::jStr $schName] \
                "page" [::abDboInspect::jStr $pName] \
                "parts" $pParts \
                "pins" $pPins \
                "wires" $pWires \
                "globals" $pGlobals \
                "offpages" $pOffpages \
                "ports" $pPorts \
                "buses" $pBuses \
                "aliases" $pAliases \
                "hierarchical_blocks" $pHBlocks \
                "off_grid_10_parts" $pOffGridParts \
                "off_grid_10_pins" $pOffGridPins \
                "off_grid_10_wires" $pOffGridWires \
            ]]

            set pObj [$pIter NextPage $lStatus]
        }
        catch {delete_DboSchematicPagesIter $pIter}
        set vObj [$sIter NextView $lStatus]
    }
    catch {delete_DboLibViewsIter $sIter}

    set isModAfter -1
    catch {set isModAfter [$lDesign IsModified $lStatus]}

    if {$openedHere} {
        catch {$lSession RemoveDesign $lDesign}
        catch {DboTclHelper_sDeleteSession $lSession}
    }
    catch {$lStatus -delete}

    # Multi-page same-refdes rollup
    set sameRefMultiPageCount 0
    set sameRefMultiPageSample [list]
    dict for {ref pagesLst} $refPages {
        if {[llength $pagesLst] > 1} {
            incr sameRefMultiPageCount
            set secs [expr {[dict exists $refSections $ref] ? [lsort -dictionary [dict get $refSections $ref]] : [list]}]
            ::abDboInspect::appendSample sameRefMultiPageSample [::abDboInspect::jObj [list \
                "ref" [::abDboInspect::jStr $ref] \
                "placement_count" [llength $pagesLst] \
                "sections" [::abDboInspect::jListStr $secs] \
                "pages" "\[[join $pagesLst ,]\]" \
            ]] $sampleLimit
        }
    }

    # Unique source libs JSON
    set sourceLibsJson [list]
    dict for {libPath cnt} $sourceLibCounts {
        set existsFlag 0
        catch {set existsFlag [file exists $libPath]}
        lappend sourceLibsJson [::abDboInspect::jObj [list \
            "path" [::abDboInspect::jStr $libPath] \
            "count" $cnt \
            "is_non_ascii" [::abDboInspect::jBool [::abDboInspect::hasNonAscii $libPath]] \
            "file_exists" [::abDboInspect::jBool $existsFlag] \
        ]]
    }

    if {$rootSchName eq "" && [llength $schNames] == 1} {
        set rootSchName [lindex $schNames 0]
    }
    set isHierarchical [expr {([llength $schNames] > 1 || $totalHBlocks > 0 || $totalPorts > 0) ? 1 : 0}]
    set hierarchyJson [::abDboInspect::jObj [list \
        "is_hierarchical" [::abDboInspect::jBool $isHierarchical] \
        "schematic_count" [llength $schNames] \
        "root_schematic" [::abDboInspect::jStr $rootSchName] \
        "hierarchical_block_count" $totalHBlocks \
        "occurrence_count" $totalOccCount \
        "instance_vs_occ_ref_diffs_count" $occRefDiffCount \
        "instance_vs_occ_ref_diffs_sample" "\[[join $occRefDiffSample ,]\]" \
    ]]

    set multipartJson [::abDboInspect::jObj [list \
        "multi_section_package_count" [llength $multiSectionPkgs] \
        "heterogeneous_packages" [::abDboInspect::jListStr $heteroPkgs] \
        "invisible_power_pin_count" $hiddenPowerPinCount \
        "invisible_power_pin_sample" "\[[join $hiddenPowerPinSample ,]\]" \
        "same_refdes_multi_page_count" $sameRefMultiPageCount \
        "same_refdes_multi_page_sample" "\[[join $sameRefMultiPageSample ,]\]" \
        "packages_summary" "\[[join $multiSectionPkgs ,]\]" \
    ]]

    set primitivesJson [::abDboInspect::jObj [list \
        "offpage_count" $totalOffpages \
        "port_count" $totalPorts \
        "global_count" $totalGlobals \
        "bus_count" $totalBuses \
        "alias_count" $totalAliases \
        "offpage_sample" [::abDboInspect::jListStr $offpageSample] \
        "port_sample" [::abDboInspect::jListStr $portSample] \
        "global_sample" [::abDboInspect::jListStr $globalSample] \
        "alias_sample" [::abDboInspect::jListStr $aliasSample] \
        "mixed_primitive_pages" "\[[join $mixedPrimitivePages ,]\]" \
    ]]

    set cacheJson [::abDboInspect::jObj [list \
        "cache_total" $cacheTotal \
        "non_ascii_source_libs" [::abDboInspect::jListStr $nonAsciiSourceLibs] \
        "duplicate_package_names" [::abDboInspect::jListStr $dupPkgNames] \
        "unique_source_libs" "\[[join $sourceLibsJson ,]\]" \
    ]]

    set anomaliesJson [::abDboInspect::jObj [list \
        "off_grid_10_part_count" $offGridParts \
        "total_part_count" $totalParts \
        "off_grid_10_part_ratio" [::abDboInspect::ratio $offGridParts $totalParts] \
        "off_grid_10_pin_count" $offGridPins \
        "total_pin_count" $totalPins \
        "off_grid_10_pin_ratio" [::abDboInspect::ratio $offGridPins $totalPins] \
        "off_grid_10_wire_count" $offGridWires \
        "total_wire_count" $totalWires \
        "off_grid_10_wire_ratio" [::abDboInspect::ratio $offGridWires $totalWires] \
        "non_ascii_page_names" "\[[join $nonAsciiPages ,]\]" \
        "non_ascii_value_sample" [::abDboInspect::jListStr $nonAsciiValueSample] \
        "non_ascii_net_sample" [::abDboInspect::jListStr $nonAsciiNetSample] \
        "non_ascii_total_count" $nonAsciiTotal \
    ]]

    set docPairs [list \
        "schema_version" 2 \
        "ok" "true" \
        "mode" [::abDboInspect::jStr $mode] \
        "path" [::abDboInspect::jStr $actualPath] \
        "staging_root" [::abDboInspect::jStr $stagingRoot] \
        "staging_assert_ok" "true" \
        "orjson_available" [::abDboInspect::jBool $orjsonAvailable] \
        "is_modified_before" $isModBefore \
        "is_modified_after" $isModAfter \
        "schematics" [::abDboInspect::jListStr $schNames] \
        "page_count" $totalPages \
        "pages" "\[[join $pageObjsJson ,]\]" \
        "hierarchy" $hierarchyJson \
        "multipart" $multipartJson \
        "connectivity_primitives" $primitivesJson \
        "design_cache" $cacheJson \
        "anomalies" $anomaliesJson \
    ]
    if {$mode eq "page"} {
        lappend docPairs \
            "filter_schematic" [::abDboInspect::jStr $filterSch] \
            "filter_page" [::abDboInspect::jStr $filterPage] \
            "parts" "\[[join $detailPartsJson ,]\]" \
            "pins" "\[[join $detailPinsJson ,]\]" \
            "wires" "\[[join $detailWiresJson ,]\]" \
            "nets" "\[[join $detailNetsJson ,]\]" \
            "globals" "\[[join $detailGlobalsJson ,]\]" \
            "offpages" "\[[join $detailOffpagesJson ,]\]" \
            "ports" "\[[join $detailPortsJson ,]\]" \
            "aliases" "\[[join $detailAliasesJson ,]\]"
    }

    set fh [open $dstJson w]
    fconfigure $fh -encoding utf-8 -translation lf
    puts $fh [::abDboInspect::jObj $docPairs]
    close $fh

    set sz [file size $dstJson]
    return [::abDboInspect::writeEnvelope 1 $dstJson $sz "" 1 $isModBefore $isModAfter $mode [list \
        "page_count" $totalPages \
        "part_count" $totalParts \
        "pin_count" $totalPins \
        "wire_count" $totalWires \
        "orjson_available" [::abDboInspect::jBool $orjsonAvailable] \
        "is_hierarchical" [::abDboInspect::jBool $isHierarchical] \
        "hidden_power_pin_count" $hiddenPowerPinCount \
        "off_grid_10_part_count" $offGridParts \
    ]]
}

::abDboInspect::run @DSN@ @DST@ @STAGING_ROOT@ @MODE@ @FILTER_SCHEMATIC@ @FILTER_PAGE@ @USE_ACTIVE@
