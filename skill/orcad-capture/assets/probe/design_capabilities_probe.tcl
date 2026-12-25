# AirBridge OrCAD Capture Skill - Phase 0 Capability Probe (Tcl 8.6)
# Runs inside an already-READY Capture session via CaptureTclQueue.
# Strictly read-only on the active design/OPJ; when MODE is "full", writes
# XMATIC XML round-trip outputs ONLY inside OUT_DIR.
# Zero GUI message boxes; zero forced termination.

namespace eval ::abProbe {}

proc ::abProbe::safeCmd {cmd} {
    return [expr {[llength [info commands $cmd]] > 0 ? 1 : 0}]
}

proc ::abProbe::jsonEscape {s} {
    set out ""
    set len [string length $s]
    for {set i 0} {$i < $len} {incr i} {
        set ch [string index $s $i]
        scan $ch %c code
        if {$ch eq "\\"} {
            append out "\\\\"
        } elseif {$ch eq "\""} {
            append out "\\\""
        } elseif {$code == 8} {
            append out "\\b"
        } elseif {$code == 12} {
            append out "\\f"
        } elseif {$code == 10} {
            append out "\\n"
        } elseif {$code == 13} {
            append out "\\r"
        } elseif {$code == 9} {
            append out "\\t"
        } elseif {$code < 32 || $code > 126} {
            append out [format "\\u%04x" $code]
        } else {
            append out $ch
        }
    }
    return $out
}

proc ::abProbe::jStr {s} {
    return "\"[::abProbe::jsonEscape $s]\""
}

proc ::abProbe::jBool {v} {
    return [expr {$v ? "true" : "false"}]
}

proc ::abProbe::jNull {} {
    return "null"
}

proc ::abProbe::jListStr {items} {
    set parts [list]
    foreach item $items {
        lappend parts [::abProbe::jStr $item]
    }
    return "\[[join $parts ,]\]"
}

proc ::abProbe::jDictStrInt {dictList} {
    set parts [list]
    foreach {k v} $dictList {
        lappend parts "[::abProbe::jStr $k]:$v"
    }
    return "{[join $parts ,]}"
}

proc ::abProbe::jObj {pairs} {
    set parts [list]
    foreach {k rawVal} $pairs {
        lappend parts "[::abProbe::jStr $k]:$rawVal"
    }
    return "{[join $parts ,]}"
}

proc ::abProbe::b64Encode {data} {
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
        } else {
            set b1 0
            set has1 0
        }
        if {$i + 2 < $len} {
            binary scan [string range $bytes [expr {$i + 2}] [expr {$i + 2}]] cu b2
            set has2 1
        } else {
            set b2 0
            set has2 0
        }
        set n [expr {($b0 << 16) | ($b1 << 8) | $b2}]
        append out [string index $table [expr {($n >> 18) & 63}]]
        append out [string index $table [expr {($n >> 12) & 63}]]
        if {$has1} {
            append out [string index $table [expr {($n >> 6) & 63}]]
        } else {
            append out "="
        }
        if {$has2} {
            append out [string index $table [expr {$n & 63}]]
        } else {
            append out "="
        }
        incr i 3
    }
    return $out
}

proc ::abProbe::readCStr {obj method} {
    set cstr [DboTclHelper_sMakeCString]
    set rc [catch {$obj $method $cstr} res]
    if {$rc != 0} {
        return ""
    }
    return [DboTclHelper_sGetConstCharPtr $cstr]
}

proc ::abProbe::readTail {path maxBytes} {
    if {![file exists $path] || ![file isfile $path]} {
        return ""
    }
    set rc [catch {
        set fh [open $path r]
        fconfigure $fh -translation binary
        set sz [file size $path]
        if {$sz > $maxBytes} {
            seek $fh [expr {$sz - $maxBytes}] start
        }
        set raw [read $fh]
        close $fh
        set raw
    } data]
    if {$rc != 0} {
        return ""
    }
    return [encoding convertfrom utf-8 $data]
}

proc ::abProbe::readHead {path maxBytes} {
    if {![file exists $path] || ![file isfile $path]} {
        return ""
    }
    set rc [catch {
        set fh [open $path r]
        fconfigure $fh -translation binary
        set raw [read $fh $maxBytes]
        close $fh
        set raw
    } data]
    if {$rc != 0} {
        return ""
    }
    return [encoding convertfrom utf-8 $data]
}

proc ::abProbe::run {mode outDir olbPath} {
    set nullObj "NULL"
    set tclPid [pid]
    set tclPatch [info patchlevel]
    set errors [list]

    # 1. Registered command matrix (REGISTERED evidence)
    set cmdNames [list \
        XMATIC_DSN2XML XMATIC_XML2DSN XMATIC_OLB2XML XMATIC_XML2OLB XMATIC_ExportDesignInXML \
        PlacePart PlacePartEx PlaceNew ReplacePart PlaceWire PlaceBus PlaceBusEntry \
        PlaceJunction PlaceNetAlias PlacePower PlaceGround PlacePort PlaceOffPage \
        PlaceNoConnect PlaceTitleBlock PlaceText EndPlace \
        SelectObject UnSelectAll Rotate Move Drag Delete ZoomAll \
        SetProperty SetOccProperty GetProperty AddProperty ModifyProperty DisplayProperty \
        IsSchematicViewActive OPage NDesign NSchematic NPage SelectPMItem CloseProject \
        capBatchAnnotate capSaveCompleteProject \
        DboSession_SaveDesign DboSession_SaveDesignAs DboSession_MarkAllLibForSave \
        DboLib_ConvertRequired COrPathUtil_sGetCDSRootDir DboPathMgr_sNormalizePath \
    ]
    set cmdRegPairs [list]
    foreach c $cmdNames {
        lappend cmdRegPairs $c [::abProbe::safeCmd $c]
    }

    # 2. Discover CDSROOT / official tclscripts resources (XSD + DRC presence)
    set cdsRoot ""
    if {[::abProbe::safeCmd COrPathUtil_sGetCDSRootDir]} {
        catch {set cdsRoot [string trim [COrPathUtil_sGetCDSRootDir]]}
    }
    set dsnXsdPath ""
    set olbXsdPath ""
    set dsnXsdExists 0
    set olbXsdExists 0
    set capDrcExists 0
    set shortNetExists 0
    set genBomExists 0
    if {$cdsRoot ne ""} {
        set dsnXsdPath [file normalize [file join $cdsRoot tools capture tclscripts capDB dsn.xsd]]
        set olbXsdPath [file normalize [file join $cdsRoot tools capture tclscripts capDB olb.xsd]]
        set dsnXsdExists [file isfile $dsnXsdPath]
        set olbXsdExists [file isfile $olbXsdPath]
        set capDrcExists [file isdirectory [file join $cdsRoot tools capture tclscripts capDRC]]
        set shortNetExists [file isfile [file join $cdsRoot tools capture tclscripts capDB capShortNet.tcl]]
        set genBomExists [file isfile [file join $cdsRoot tools capture tclscripts capCustomSamples capGenerateBOM.tcl]]
    }
    set resourcesJson [::abProbe::jObj [list \
        cds_root [::abProbe::jStr $cdsRoot] \
        dsn_xsd_path [::abProbe::jStr $dsnXsdPath] \
        dsn_xsd_exists [::abProbe::jBool $dsnXsdExists] \
        olb_xsd_path [::abProbe::jStr $olbXsdPath] \
        olb_xsd_exists [::abProbe::jBool $olbXsdExists] \
        cap_drc_exists [::abProbe::jBool $capDrcExists] \
        short_net_exists [::abProbe::jBool $shortNetExists] \
        generate_bom_exists [::abProbe::jBool $genBomExists] \
    ]]

    # 3. DBO-V02 / V03 / V04 read-only session, design, page, inst, wire, flatnet probe
    set sessionPresent [expr {[info exists ::DboSession_s_pDboSession] && $::DboSession_s_pDboSession ne "" && $::DboSession_s_pDboSession ne $nullObj}]
    set sessionWrapperRc -1
    set designNames [list]
    set libNames [list]
    set designIterReleaseRc -1
    set libIterReleaseRc -1
    set stateReleaseRc -1
    set activeDesignName ""
    set activeDesignRootName ""
    set activeDesignPresent 0
    set schematicCount 0
    set pageCount 0
    set flatNetCount 0
    set flatNetSamples [list]
    set pageSampleJson [::abProbe::jNull]
    set instSamplesJson [list]
    set wireSamplesJson [list]

    if {$sessionPresent} {
        set lSession $::DboSession_s_pDboSession
        set sessionWrapperRc [catch {DboSession -this $lSession} swErr]
        if {$sessionWrapperRc == 0} {
            set lStatus [DboState]

            # DBO-V02: Open Designs iterator
            set dIterRc [catch {set dIter [$lSession NewDesignsIter $lStatus]} dIterErr]
            if {$dIterRc == 0 && $dIter ne $nullObj} {
                set dObj [$dIter NextDesign $lStatus]
                while {$dObj ne $nullObj && [llength $designNames] < 50} {
                    lappend designNames [::abProbe::readCStr $dObj GetName]
                    set dObj [$dIter NextDesign $lStatus]
                }
                set designIterReleaseRc [catch {delete_DboSessionDesignsIter $dIter}]
            } else {
                lappend errors "design_iter_failed:$dIterErr"
            }

            # DBO-V02: Open Libraries iterator
            set lIterRc [catch {set lIter [$lSession NewLibsIter $lStatus]} lIterErr]
            if {$lIterRc == 0 && $lIter ne $nullObj} {
                set lObj [$lIter NextLib $lStatus]
                while {$lObj ne $nullObj && [llength $libNames] < 50} {
                    lappend libNames [::abProbe::readCStr $lObj GetName]
                    set lObj [$lIter NextLib $lStatus]
                }
                set libIterReleaseRc [catch {delete_DboSessionLibsIter $lIter}]
            } else {
                lappend errors "lib_iter_failed:$lIterErr"
            }

            # Active Design summary
            set adRc [catch {set lDesign [$lSession GetActiveDesign]} adErr]
            if {$adRc == 0 && $lDesign ne $nullObj} {
                set activeDesignPresent 1
                set activeDesignName [::abProbe::readCStr $lDesign GetName]
                set activeDesignRootName [::abProbe::readCStr $lDesign GetRootName]

                # FlatNet sample (up to 10)
                set fnRc [catch {set fnIter [$lDesign NewFlatNetsIter $lStatus]} fnErr]
                if {$fnRc == 0 && $fnIter ne $nullObj} {
                    set fnObj [$fnIter NextFlatNet $lStatus]
                    while {$fnObj ne $nullObj} {
                        incr flatNetCount
                        if {[llength $flatNetSamples] < 10} {
                            lappend flatNetSamples [::abProbe::readCStr $fnObj GetName]
                        }
                        if {$flatNetCount >= 2000} {
                            break
                        }
                        set fnObj [$fnIter NextFlatNet $lStatus]
                    }
                    catch {delete_DboDesignFlatNetsIter $fnIter}
                } else {
                    lappend errors "flatnet_iter_failed:$fnErr"
                }

                # Schematics and Pages
                set sIterRc [catch {set sIter [$lDesign NewViewsIter $lStatus $::IterDefs_SCHEMATICS]} sErr]
                if {$sIterRc == 0 && $sIter ne $nullObj} {
                    set firstPage $nullObj
                    set firstSchName ""
                    set vObj [$sIter NextView $lStatus]
                    while {$vObj ne $nullObj} {
                        incr schematicCount
                        set lSch [DboViewToDboSchematic $vObj]
                        set schName [::abProbe::readCStr $lSch GetName]
                        set pIterRc [catch {set pIter [$lSch NewPagesIter $lStatus]} pErr]
                        if {$pIterRc == 0 && $pIter ne $nullObj} {
                            set pObj [$pIter NextPage $lStatus]
                            while {$pObj ne $nullObj} {
                                incr pageCount
                                if {$firstPage eq $nullObj} {
                                    set firstPage $pObj
                                    set firstSchName $schName
                                }
                                set pObj [$pIter NextPage $lStatus]
                            }
                            catch {delete_DboSchematicPagesIter $pIter}
                        } else {
                            lappend errors "pages_iter_failed:$pErr"
                        }
                        set vObj [$sIter NextView $lStatus]
                    }
                    catch {delete_DboLibViewsIter $sIter}

                    # Sample first page geometry, part instances (DBO-V04), and wires
                    if {$firstPage ne $nullObj} {
                        set pName [::abProbe::readCStr $firstPage GetName]
                        set pSize [::abProbe::readCStr $firstPage GetSizeName]
                        set pMetric -1
                        set pGran -1
                        set pPinScale -1
                        catch {set pMetric [$firstPage GetIsMetric]}
                        catch {set pGran [$firstPage GetPhysicalGranularity]}
                        catch {set pPinScale [$firstPage GetPinToPinScaleFactor]}

                        set partCount 0
                        set wireCount 0
                        set piIterRc [catch {set piIter [$firstPage NewPartInstsIter $lStatus]} piErr]
                        if {$piIterRc == 0 && $piIter ne $nullObj} {
                            set piObj [$piIter NextPartInst $lStatus]
                            while {$piObj ne $nullObj} {
                                incr partCount
                                if {[llength $instSamplesJson] < 3} {
                                    set placed $nullObj
                                    catch {set placed [DboPartInstToDboPlacedInst $piObj]}
                                    if {$placed ne $nullObj} {
                                        set ref [::abProbe::readCStr $placed GetReference]
                                        set val [::abProbe::readCStr $placed GetPartValue]
                                        set srcLib [::abProbe::readCStr $placed GetSourceLibName]
                                        set rot -1
                                        catch {set rot [$placed GetRotation $lStatus]}
                                        set locX 0
                                        set locY 0
                                        catch {
                                            set locPt [$placed GetLocation $lStatus]
                                            set locX [DboTclHelper_sGetCPointX $locPt]
                                            set locY [DboTclHelper_sGetCPointY $locPt]
                                        }
                                        set bbList [list]
                                        catch {
                                            set bbox [$placed GetOffsetBoundingBox $lStatus]
                                            set tl [DboTclHelper_sGetCRectTopLeft $bbox]
                                            set br [DboTclHelper_sGetCRectBottomRight $bbox]
                                            set bbList [list [DboTclHelper_sGetCPointX $tl] [DboTclHelper_sGetCPointY $tl] [DboTclHelper_sGetCPointX $br] [DboTclHelper_sGetCPointY $br]]
                                        }
                                        set pinCount 0
                                        set pinSamples [list]
                                        catch {
                                            set pinIter [$placed NewPinsIter $lStatus]
                                            set pinObj [$pinIter NextPin $lStatus]
                                            while {$pinObj ne $nullObj} {
                                                incr pinCount
                                                if {[llength $pinSamples] < 3} {
                                                    set pn [::abProbe::readCStr $pinObj GetName]
                                                    set pnum ""
                                                    catch {set pnum [::abProbe::readCStr $pinObj GetPinNumber]}
                                                    set pxy ""
                                                    catch {
                                                        set ppt [$pinObj GetStartPoint $lStatus]
                                                        set pxy "[DboTclHelper_sGetCPointX $ppt],[DboTclHelper_sGetCPointY $ppt]"
                                                    }
                                                    lappend pinSamples [::abProbe::jObj [list \
                                                        name [::abProbe::jStr $pn] \
                                                        number [::abProbe::jStr $pnum] \
                                                        start [::abProbe::jStr $pxy] \
                                                    ]]
                                                }
                                                set pinObj [$pinIter NextPin $lStatus]
                                            }
                                            catch {delete_DboPartInstPinsIter $pinIter}
                                        }
                                        # DBO-V04: EffectiveProps read-only sample (max 8)
                                        set propSamples [list]
                                        set propIterRelRc -1
                                        catch {
                                            set prIter [$placed NewEffectivePropsIter $lStatus]
                                            set prName [DboTclHelper_sMakeCString]
                                            set prVal [DboTclHelper_sMakeCString]
                                            set prType [DboTclHelper_sMakeDboValueType]
                                            set prEdit [DboTclHelper_sMakeInt]
                                            set prSt [$prIter NextEffectiveProp $prName $prVal $prType $prEdit]
                                            while {[$prSt OK] == 1 && [llength $propSamples] < 8} {
                                                set k [DboTclHelper_sGetConstCharPtr $prName]
                                                set v [DboTclHelper_sGetConstCharPtr $prVal]
                                                lappend propSamples [::abProbe::jObj [list \
                                                    name [::abProbe::jStr $k] \
                                                    value [::abProbe::jStr $v] \
                                                ]]
                                                set prSt [$prIter NextEffectiveProp $prName $prVal $prType $prEdit]
                                            }
                                            set propIterRelRc [catch {delete_DboEffectivePropsIter $prIter}]
                                        }
                                        set bboxJson "null"
                                        if {[llength $bbList] == 4} {
                                            set bboxJson "\[[join $bbList ,]\]"
                                        }
                                        lappend instSamplesJson [::abProbe::jObj [list \
                                            reference [::abProbe::jStr $ref] \
                                            value [::abProbe::jStr $val] \
                                            source_lib [::abProbe::jStr $srcLib] \
                                            rotation $rot \
                                            location "\[$locX,$locY\]" \
                                            bbox $bboxJson \
                                            pin_count $pinCount \
                                            pins "\[[join $pinSamples ,]\]" \
                                            effective_props "\[[join $propSamples ,]\]" \
                                            prop_iter_release_rc $propIterRelRc \
                                        ]]
                                    }
                                }
                                set piObj [$piIter NextPartInst $lStatus]
                            }
                            catch {delete_DboPagePartInstsIter $piIter}
                        } else {
                            lappend errors "partinst_iter_failed:$piErr"
                        }

                        set wIterRc [catch {set wIter [$firstPage NewWiresIter $lStatus]} wErr]
                        if {$wIterRc == 0 && $wIter ne $nullObj} {
                            set wObj [$wIter NextWire $lStatus]
                            while {$wObj ne $nullObj} {
                                incr wireCount
                                if {[llength $wireSamplesJson] < 3} {
                                    set sx 0; set sy 0; set ex 0; set ey 0
                                    set wn [::abProbe::readCStr $wObj GetNetName]
                                    catch {
                                        set sp [$wObj GetStartPoint $lStatus]
                                        set sx [DboTclHelper_sGetCPointX $sp]
                                        set sy [DboTclHelper_sGetCPointY $sp]
                                        set ep [$wObj GetEndPoint $lStatus]
                                        set ex [DboTclHelper_sGetCPointX $ep]
                                        set ey [DboTclHelper_sGetCPointY $ep]
                                    }
                                    lappend wireSamplesJson [::abProbe::jObj [list \
                                        net_name [::abProbe::jStr $wn] \
                                        start "\[$sx,$sy\]" \
                                        end "\[$ex,$ey\]" \
                                    ]]
                                }
                                set wObj [$wIter NextWire $lStatus]
                            }
                            catch {delete_DboPageWiresIter $wIter}
                        } else {
                            lappend errors "wire_iter_failed:$wErr"
                        }

                        set pageSampleJson [::abProbe::jObj [list \
                            schematic [::abProbe::jStr $firstSchName] \
                            page [::abProbe::jStr $pName] \
                            size_name [::abProbe::jStr $pSize] \
                            is_metric $pMetric \
                            physical_granularity $pGran \
                            pin_to_pin_scale $pPinScale \
                            part_count $partCount \
                            wire_count $wireCount \
                        ]]
                    }
                } else {
                    lappend errors "views_iter_failed:$sErr"
                }
            } elseif {$adRc != 0} {
                lappend errors "active_design_failed:$adErr"
            }

            set stateReleaseRc [catch {$lStatus -delete}]
        } else {
            lappend errors "session_wrapper_failed:$swErr"
        }
    }

    set dboJson [::abProbe::jObj [list \
        session_present [::abProbe::jBool $sessionPresent] \
        session_wrapper_rc $sessionWrapperRc \
        open_designs [::abProbe::jListStr $designNames] \
        open_libs [::abProbe::jListStr $libNames] \
        design_iter_release_rc $designIterReleaseRc \
        lib_iter_release_rc $libIterReleaseRc \
        dbo_state_release_rc $stateReleaseRc \
        active_design_present [::abProbe::jBool $activeDesignPresent] \
        active_design_name [::abProbe::jStr $activeDesignName] \
        active_design_root_name [::abProbe::jStr $activeDesignRootName] \
        schematic_count $schematicCount \
        page_count $pageCount \
        flat_net_count $flatNetCount \
        flat_net_samples [::abProbe::jListStr $flatNetSamples] \
        first_page $pageSampleJson \
        inst_samples "\[[join $instSamplesJson ,]\]" \
        wire_samples "\[[join $wireSamplesJson ,]\]" \
    ]]

    # 4. Full-mode copy-on-write XMATIC XML round-trip probe (ONLY inside outDir)
    set xmaticJson [::abProbe::jNull]
    if {$mode eq "full" && $outDir ne ""} {
        file mkdir $outDir
        set dsn2xmlPath [file join $outDir "roundtrip.xml"]
        set dsn2xmlLog [file join $outDir "dsn2xml.log"]
        set xml2dsnPath [file join $outDir "reimported.dsn"]
        set xml2dsnLog [file join $outDir "xml2dsn.log"]
        set xml2dsnTcl [file join $outDir "xml2dsn_script.tcl"]

        set dsn2xmlAttempted 0
        set dsn2xmlRc -1
        set dsn2xmlErr ""
        set dsn2xmlSize 0
        set dsn2xmlHead ""
        set dsn2xmlLogTail ""

        set xml2dsnAttempted 0
        set xml2dsnRc -1
        set xml2dsnErr ""
        set xml2dsnSize 0
        set xml2dsnLogTail ""

        set olb2xmlAttempted 0
        set olb2xmlRc -1
        set olb2xmlErr ""
        set olb2xmlSize 0
        set olb2xmlLogTail ""

        set exportInXmlAttempted 0
        set exportInXmlRc -1
        set exportInXmlErr ""
        set exportInXmlSize 0

        set srcDsn [file normalize $activeDesignName]
        if {$srcDsn ne "" && [file isfile $srcDsn]} {
            if {[::abProbe::safeCmd XMATIC_DSN2XML]} {
                set dsn2xmlAttempted 1
                set xsdArg [expr {$dsnXsdExists ? $dsnXsdPath : ""}]
                set dsn2xmlRc [catch {
                    XMATIC_DSN2XML $srcDsn $dsn2xmlPath $xsdArg $dsn2xmlLog 0
                } dsn2xmlErr]
                if {[file isfile $dsn2xmlPath]} {
                    set dsn2xmlSize [file size $dsn2xmlPath]
                    set dsn2xmlHead [::abProbe::readHead $dsn2xmlPath 300]
                }
                set dsn2xmlLogTail [::abProbe::readTail $dsn2xmlLog 600]
            }

            if {$dsn2xmlSize == 0 && [::abProbe::safeCmd XMATIC_ExportDesignInXML]} {
                set exportInXmlAttempted 1
                set altXml [file join $outDir "alt_export.xml"]
                set exportInXmlRc [catch {
                    XMATIC_ExportDesignInXML $srcDsn $altXml
                } exportInXmlErr]
                if {[file isfile $altXml]} {
                    set exportInXmlSize [file size $altXml]
                    if {$dsn2xmlSize == 0} {
                        set dsn2xmlPath $altXml
                        set dsn2xmlSize $exportInXmlSize
                        set dsn2xmlHead [::abProbe::readHead $altXml 300]
                    }
                }
            }

            if {$dsn2xmlSize > 0 && [::abProbe::safeCmd XMATIC_XML2DSN]} {
                set xml2dsnAttempted 1
                set xml2dsnRc [catch {
                    XMATIC_XML2DSN $dsn2xmlPath $xml2dsnPath 0 0 $xml2dsnLog $xml2dsnTcl
                } xml2dsnErr]
                if {[file isfile $xml2dsnPath]} {
                    set xml2dsnSize [file size $xml2dsnPath]
                }
                set xml2dsnLogTail [::abProbe::readTail $xml2dsnLog 600]
            }
        } else {
            lappend errors "active_dsn_file_missing:$srcDsn"
        }

        if {$olbPath ne "" && [file isfile $olbPath] && [::abProbe::safeCmd XMATIC_OLB2XML]} {
            set olb2xmlAttempted 1
            set olbXmlPath [file join $outDir "library_sample.xml"]
            set olbXmlLog [file join $outDir "olb2xml.log"]
            set olbXsdArg [expr {$olbXsdExists ? $olbXsdPath : ""}]
            set olb2xmlRc [catch {
                XMATIC_OLB2XML [file normalize $olbPath] $olbXmlPath $olbXsdArg $olbXmlLog
            } olb2xmlErr]
            if {[file isfile $olbXmlPath]} {
                set olb2xmlSize [file size $olbXmlPath]
            }
            set olb2xmlLogTail [::abProbe::readTail $olbXmlLog 600]
        }

        set xmaticJson [::abProbe::jObj [list \
            source_dsn [::abProbe::jStr $srcDsn] \
            out_dir [::abProbe::jStr $outDir] \
            dsn2xml_attempted [::abProbe::jBool $dsn2xmlAttempted] \
            dsn2xml_rc $dsn2xmlRc \
            dsn2xml_error [::abProbe::jStr $dsn2xmlErr] \
            dsn2xml_size $dsn2xmlSize \
            dsn2xml_head [::abProbe::jStr $dsn2xmlHead] \
            dsn2xml_log_tail [::abProbe::jStr $dsn2xmlLogTail] \
            export_in_xml_attempted [::abProbe::jBool $exportInXmlAttempted] \
            export_in_xml_rc $exportInXmlRc \
            export_in_xml_error [::abProbe::jStr $exportInXmlErr] \
            export_in_xml_size $exportInXmlSize \
            xml2dsn_attempted [::abProbe::jBool $xml2dsnAttempted] \
            xml2dsn_rc $xml2dsnRc \
            xml2dsn_error [::abProbe::jStr $xml2dsnErr] \
            xml2dsn_size $xml2dsnSize \
            xml2dsn_log_tail [::abProbe::jStr $xml2dsnLogTail] \
            olb2xml_attempted [::abProbe::jBool $olb2xmlAttempted] \
            olb2xml_rc $olb2xmlRc \
            olb2xml_error [::abProbe::jStr $olb2xmlErr] \
            olb2xml_size $olb2xmlSize \
            olb2xml_log_tail [::abProbe::jStr $olb2xmlLogTail] \
        ]]
    }

    set payloadJson [::abProbe::jObj [list \
        mode [::abProbe::jStr $mode] \
        tcl_pid $tclPid \
        tcl_version [::abProbe::jStr $tclPatch] \
        registered_commands [::abProbe::jDictStrInt $cmdRegPairs] \
        resources $resourcesJson \
        dbo $dboJson \
        xmatic $xmaticJson \
        errors [::abProbe::jListStr $errors] \
    ]]

    set b64 [::abProbe::b64Encode $payloadJson]
    return "AB_CAPTURE_PROBE_V1\nPAYLOAD_B64=$b64"
}

::abProbe::run @MODE@ @OUT_DIR@ @OLB_PATH@
