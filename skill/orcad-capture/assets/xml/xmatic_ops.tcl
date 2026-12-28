# AirBridge OrCAD Capture Skill - XMATIC XML & Dbo Read-Back Operations (Tcl 8.6)
# Runs inside an already-READY Capture session via CaptureTclQueue.
# Zero GUI message boxes; checks DboState OK/Failed and deletes returned handles.

namespace eval ::abXml {}

proc ::abXml::jsonEscape {s} {
    set out ""
    set len [string length $s]
    for {set i 0} {$i < $len} {incr i} {
        set ch [string index $s $i]
        scan $ch %c code
        if {$ch eq "\\"} { append out "\\\\" } \
        elseif {$ch eq "\""} { append out "\\\"" } \
        elseif {$code == 8} { append out "\\b" } \
        elseif {$code == 12} { append out "\\f" } \
        elseif {$code == 10} { append out "\\n" } \
        elseif {$code == 13} { append out "\\r" } \
        elseif {$code == 9} { append out "\\t" } \
        elseif {$code < 32 || $code > 126} { append out [format "\\u%04x" $code] } \
        else { append out $ch }
    }
    return $out
}

proc ::abXml::jStr {s} { return "\"[::abXml::jsonEscape $s]\"" }

proc ::abXml::jListStr {items} {
    set parts [list]
    foreach x $items { lappend parts [::abXml::jStr $x] }
    return "\[[join $parts ,]\]"
}

proc ::abXml::b64Encode {data} {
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

proc ::abXml::readCStr {obj method} {
    set cs [DboTclHelper_sMakeCString]
    if {[catch {$obj $method $cs}]} { return "" }
    return [DboTclHelper_sGetConstCharPtr $cs]
}

proc ::abXml::readTail {path maxBytes} {
    if {$path eq "" || ![file isfile $path]} { return "" }
    if {[catch {
        set fh [open $path r]
        fconfigure $fh -translation binary
        set sz [file size $path]
        if {$sz > $maxBytes} { seek $fh [expr {$sz - $maxBytes}] start }
        set raw [read $fh]
        close $fh
        set raw
    } data]} {
        return ""
    }
    return [encoding convertfrom utf-8 $data]
}

proc ::abXml::inspectDboState {st} {
    # Returns {ok code msg} and deletes the DboState handle safely if supported.
    set ok 1
    set code 0
    set msg ""
    if {$st eq "" || $st eq "NULL"} {
        return [list 0 -1 "null_dbo_state"]
    }
    if {[llength [info commands $st]] > 0} {
        catch {set ok [expr {[$st OK] ? 1 : 0}]}
        catch {set code [$st Code]}
        catch {
            set cs [DboTclHelper_sMakeCString]
            $st Message $cs
            set msg [DboTclHelper_sGetConstCharPtr $cs]
        }
        catch {$st -delete}
    }
    return [list $ok $code $msg]
}

proc ::abXml::ensureParentDir {path} {
    set parent [file dirname $path]
    if {$parent ne "" && $parent ne "."} {
        file mkdir $parent
    }
}

proc ::abXml::inspectDsnToFile {dsnPath outFile} {
    set nullObj "NULL"
    ::abXml::ensureParentDir $outFile
    set lSession [DboTclHelper_sCreateSession]
    set lStatus [DboState]
    set csPath [DboTclHelper_sMakeCString $dsnPath]
    set rc [catch {set lDesign [$lSession GetDesignAndSchematics $csPath $lStatus]} err]
    if {$rc != 0 || $lDesign eq $nullObj} {
        catch {$lStatus -delete}
        catch {DboTclHelper_sDeleteSession $lSession}
        return [list 0 0 0 0 0 "open_failed:$err"]
    }

    set pageNetNames [list]
    set partTuples [list]
    set pinTuples [list]
    set wireTuples [list]
    set pagesJson [list]
    set schNames [list]

    set sIter [$lDesign NewViewsIter $lStatus $::IterDefs_SCHEMATICS]
    set vObj [$sIter NextView $lStatus]
    while {$vObj ne $nullObj} {
        set lSch [DboViewToDboSchematic $vObj]
        set schName [::abXml::readCStr $lSch GetName]
        lappend schNames $schName
        set pIter [$lSch NewPagesIter $lStatus]
        set pObj [$pIter NextPage $lStatus]
        while {$pObj ne $nullObj} {
            set pName [::abXml::readCStr $pObj GetName]
            set pParts 0
            set pWires 0

            # Official Capture pattern: DboPageNetsIter (DboPage has no NewNetsIter)
            catch {
                DboPageNetsIter lPageNetsIter $pObj $::IterDefs_ALL
                set nObj [lPageNetsIter NextNet $lStatus]
                while {$nObj ne $nullObj} {
                    set nn [::abXml::readCStr $nObj GetNetName]
                    if {$nn eq ""} { set nn [::abXml::readCStr $nObj GetName] }
                    lappend pageNetNames "$schName/$pName:$nn"
                    set nObj [lPageNetsIter NextNet $lStatus]
                }
            }

            set piIter [$pObj NewPartInstsIter $lStatus]
            set piObj [$piIter NextPartInst $lStatus]
            while {$piObj ne $nullObj} {
                set placed $nullObj
                catch {set placed [DboPartInstToDboPlacedInst $piObj]}
                if {$placed ne $nullObj} {
                    incr pParts
                    set ref [::abXml::readCStr $placed GetReference]
                    set val [::abXml::readCStr $placed GetPartValue]
                    set lx 0; set ly 0; set rot 0
                    catch {
                        set pt [$placed GetLocation $lStatus]
                        set lx [DboTclHelper_sGetCPointX $pt]
                        set ly [DboTclHelper_sGetCPointY $pt]
                        set rot [$placed GetRotation $lStatus]
                    }
                    set fp ""
                    set fpCs [DboTclHelper_sMakeCString "PCB Footprint"]
                    set valCs [DboTclHelper_sMakeCString]
                    catch {
                        set stFp [$placed GetEffectivePropStringValue $fpCs $valCs]
                        if {[$stFp OK] == 1} { set fp [DboTclHelper_sGetConstCharPtr $valCs] }
                    }
                    lappend partTuples "$pName|$ref|$val|$fp|$lx,$ly|$rot"

                    set pni [$placed NewPinsIter $lStatus]
                    set pnObj [$pni NextPin $lStatus]
                    while {$pnObj ne $nullObj} {
                        set pnum [::abXml::readCStr $pnObj GetPinNumber]
                        set nname [::abXml::readCStr $pnObj GetNetName]
                        if {$nname eq ""} {
                            catch {
                                set netObj [$pnObj GetNet $lStatus]
                                if {$netObj ne $nullObj} {
                                    set nname [::abXml::readCStr $netObj GetNetName]
                                    if {$nname eq ""} {
                                        set nname [::abXml::readCStr $netObj GetName]
                                    }
                                }
                            }
                        }
                        lappend pinTuples "$pName|$ref.$pnum=$nname"
                        set pnObj [$pni NextPin $lStatus]
                    }
                    catch {delete_DboPartInstPinsIter $pni}
                }
                set piObj [$piIter NextPartInst $lStatus]
            }
            catch {delete_DboPagePartInstsIter $piIter}

            set wIter [$pObj NewWiresIter $lStatus]
            set wObj [$wIter NextWire $lStatus]
            while {$wObj ne $nullObj} {
                incr pWires
                set sx 0; set sy 0; set ex 0; set ey 0
                set wn [::abXml::readCStr $wObj GetNetName]
                catch {
                    set sp [$wObj GetStartPoint $lStatus]
                    set sx [DboTclHelper_sGetCPointX $sp]
                    set sy [DboTclHelper_sGetCPointY $sp]
                    set ep [$wObj GetEndPoint $lStatus]
                    set ex [DboTclHelper_sGetCPointX $ep]
                    set ey [DboTclHelper_sGetCPointY $ep]
                }
                lappend wireTuples "$pName|$sx,$sy->$ex,$ey|$wn"
                set wObj [$wIter NextWire $lStatus]
            }
            catch {delete_DboPageWiresIter $wIter}

            lappend pagesJson "{\"sch\":[::abXml::jStr $schName],\"page\":[::abXml::jStr $pName],\"parts\":$pParts,\"wires\":$pWires}"
            set pObj [$pIter NextPage $lStatus]
        }
        catch {delete_DboSchematicPagesIter $pIter}
        set vObj [$sIter NextView $lStatus]
    }
    catch {delete_DboLibViewsIter $sIter}
    catch {$lSession RemoveDesign $lDesign}
    catch {$lStatus -delete}
    catch {DboTclHelper_sDeleteSession $lSession}

    set pageNetNames [lsort $pageNetNames]
    set partTuples [lsort $partTuples]
    set pinTuples [lsort $pinTuples]
    set wireTuples [lsort $wireTuples]

    set fh [open $outFile w]
    fconfigure $fh -encoding utf-8
    puts $fh "{\"ok\":true,\"path\":[::abXml::jStr $dsnPath],\"schematics\":[::abXml::jListStr $schNames],\"pages\":\[[join $pagesJson ,]\],\"page_nets\":[::abXml::jListStr $pageNetNames],\"parts\":[::abXml::jListStr $partTuples],\"pins\":[::abXml::jListStr $pinTuples],\"wires\":[::abXml::jListStr $wireTuples]}"
    close $fh

    set sz [file size $outFile]
    return [list 1 $sz [llength $partTuples] [llength $pinTuples] [llength $wireTuples] ""]
}

proc ::abXml::run {action src dst xsd log tclOut owMode preserveDbId} {
    set ok 0
    set stateOk 0
    set stateCode -1
    set stateMsg ""
    set errMsg ""
    set dstSize 0
    set logTail ""
    set extraJson "null"

    if {$action eq "dsn2xml"} {
        if {![file isfile $src]} {
            set errMsg "source_dsn_missing:$src"
        } else {
            ::abXml::ensureParentDir $dst
            if {$log ne ""} { ::abXml::ensureParentDir $log }
            set xsdUse $xsd
            if {$xsdUse eq "" && [llength [info commands COrPathUtil_sGetCDSRootDir]] > 0} {
                set cr [string trim [COrPathUtil_sGetCDSRootDir]]
                if {$cr ne ""} {
                    set cand [file normalize [file join $cr tools capture tclscripts capDB dsn.xsd]]
                    if {[file isfile $cand]} { set xsdUse $cand }
                }
            }
            set rc [catch {set st [XMATIC_DSN2XML $src $dst $xsdUse $log $owMode]} callErr]
            if {$rc != 0} {
                set errMsg $callErr
            } else {
                lassign [::abXml::inspectDboState $st] stateOk stateCode stateMsg
                if {[file isfile $dst]} { set dstSize [file size $dst] }
                set ok [expr {$stateOk && $dstSize > 0}]
            }
            set logTail [::abXml::readTail $log 800]
        }
    } elseif {$action eq "xml2dsn"} {
        if {![file isfile $src]} {
            set errMsg "source_xml_missing:$src"
        } else {
            ::abXml::ensureParentDir $dst
            if {$log ne ""} { ::abXml::ensureParentDir $log }
            if {$tclOut ne ""} { ::abXml::ensureParentDir $tclOut }
            set rc [catch {set st [XMATIC_XML2DSN $src $dst $owMode $preserveDbId $log $tclOut]} callErr]
            if {$rc != 0} {
                set errMsg $callErr
            } else {
                lassign [::abXml::inspectDboState $st] stateOk stateCode stateMsg
                if {[file isfile $dst]} { set dstSize [file size $dst] }
                set ok [expr {$stateOk && $dstSize > 0}]
            }
            set logTail [::abXml::readTail $log 800]
        }
    } elseif {$action eq "olb2xml"} {
        if {![file isfile $src]} {
            set errMsg "source_olb_missing:$src"
        } else {
            ::abXml::ensureParentDir $dst
            if {$log ne ""} { ::abXml::ensureParentDir $log }
            set xsdUse $xsd
            if {$xsdUse eq "" && [llength [info commands COrPathUtil_sGetCDSRootDir]] > 0} {
                set cr [string trim [COrPathUtil_sGetCDSRootDir]]
                if {$cr ne ""} {
                    set cand [file normalize [file join $cr tools capture tclscripts capDB olb.xsd]]
                    if {[file isfile $cand]} { set xsdUse $cand }
                }
            }
            set rc [catch {set st [XMATIC_OLB2XML $src $dst $xsdUse $log]} callErr]
            if {$rc != 0} {
                set errMsg $callErr
            } else {
                lassign [::abXml::inspectDboState $st] stateOk stateCode stateMsg
                if {[file isfile $dst]} { set dstSize [file size $dst] }
                set ok [expr {$stateOk && $dstSize > 0}]
            }
            set logTail [::abXml::readTail $log 800]
        }
    } elseif {$action eq "xml2olb"} {
        if {![file isfile $src]} {
            set errMsg "source_xml_missing:$src"
        } else {
            ::abXml::ensureParentDir $dst
            if {$log ne ""} { ::abXml::ensureParentDir $log }
            if {$tclOut ne ""} { ::abXml::ensureParentDir $tclOut }
            set rc [catch {set st [XMATIC_XML2OLB $src $dst $owMode $log $tclOut]} callErr]
            if {$rc != 0} {
                set errMsg $callErr
            } else {
                lassign [::abXml::inspectDboState $st] stateOk stateCode stateMsg
                if {[file isfile $dst]} { set dstSize [file size $dst] }
                set ok [expr {$stateOk && $dstSize > 0}]
            }
            set logTail [::abXml::readTail $log 800]
        }
    } elseif {$action eq "inspect_dsn"} {
        if {![file isfile $src]} {
            set errMsg "source_dsn_missing:$src"
        } else {
            lassign [::abXml::inspectDsnToFile $src $dst] ok dstSize nParts nPins nWires errMsg
            set stateOk $ok
            set stateCode [expr {$ok ? 0 : -1}]
            set extraJson "{\"part_count\":$nParts,\"pin_count\":$nPins,\"wire_count\":$nWires}"
        }
    } else {
        set errMsg "unsupported_action:$action"
    }

    set okJson [expr {$ok ? "true" : "false"}]
    set stOkJson [expr {$stateOk ? "true" : "false"}]
    set json "{\"action\":[::abXml::jStr $action],\"ok\":$okJson,\"state_ok\":$stOkJson,\"state_code\":$stateCode,\"state_msg\":[::abXml::jStr $stateMsg],\"dst\":[::abXml::jStr $dst],\"dst_size\":$dstSize,\"error\":[::abXml::jStr $errMsg],\"log_tail\":[::abXml::jStr $logTail],\"extra\":$extraJson}"
    set b64 [::abXml::b64Encode $json]
    concat "AB_CAPTURE_XML_V1\nPAYLOAD_B64=$b64"
}

::abXml::run @ACTION@ @SRC@ @DST@ @XSD@ @LOG@ @TCL_OUT@ @OVERWRITE_MODE@ @PRESERVE_DBID@
