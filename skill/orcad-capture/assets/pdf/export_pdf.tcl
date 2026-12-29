# OrCAD Capture Skill — PDF Export Tcl workflow (v2.4, ADR-006 / ADR-014).
#
# Runs inside the Skill-owned Capture GUI session via capture_bridge.tcl.
# Does NOT depend on AirBridge's legacy _polyfill (e.g. is_dbo_null), does NOT
# open/close Capture, and does NOT call exit or WM_CLOSE.
#
# The UTF-8 config sidecar contains five lines (or six/seven with optional pages & fast_visual):
#   1. output directory
#   2. PDF file name
#   3. Ghostscript executable (gswin64c.exe)
#   4. OrCAD PostScript printer name
#   5. overwrite flag ("1" to allow replacing an existing PDF, "0" otherwise)
#   6. optional page range "first-last" (1-based positive integers, e.g. "3-3" or "1-3"; may be empty)
#   7. optional fast_visual flag ("1" to disable PDF bookmarks & ::capPdfUtil::mAnnotate* flags)

namespace eval ::AirBridgePdfExport {}

set ::AirBridgePdfExport::config_file @CONFIG_FILE@
set ::AirBridgePdfExport::result_file @RESULT_FILE@

proc ::AirBridgePdfExport::single_line {value} {
    return [string map [list "\r" " " "\n" " "] $value]
}

proc ::AirBridgePdfExport::is_null_dbo {handle} {
    if {$handle eq "" || $handle eq "NULL" || $handle eq "0x0"} {
        return 1
    }
    return 0
}

proc ::AirBridgePdfExport::format_result {status pdf_path pdf_size message} {
    set clean_msg [::AirBridgePdfExport::single_line $message]
    return [join [list \
        "STATUS=$status" \
        "PDF_PATH=$pdf_path" \
        "PDF_SIZE=$pdf_size" \
        "MESSAGE=$clean_msg" \
    ] "\n"]
}

proc ::AirBridgePdfExport::write_result {status pdf_path pdf_size message} {
    variable result_file
    set text [::AirBridgePdfExport::format_result $status $pdf_path $pdf_size $message]
    set fp [open $result_file "w"]
    try {
        fconfigure $fp -encoding utf-8 -translation lf
        puts $fp $text
    } finally {
        close $fp
    }
    return $text
}

proc ::AirBridgePdfExport::finish {status pdf_path pdf_size message} {
    set text [::AirBridgePdfExport::format_result $status $pdf_path $pdf_size $message]
    catch {::AirBridgePdfExport::write_result $status $pdf_path $pdf_size $message}
    return $text
}

proc ::AirBridgePdfExport::json_quote {value} {
    set escaped [string map [list \
        "\\" "\\\\" \
        "\"" "\\\"" \
        "\b" "\\b" \
        "\f" "\\f" \
        "\n" "\\n" \
        "\r" "\\r" \
        "\t" "\\t" \
    ] $value]
    return "\"$escaped\""
}

proc ::AirBridgePdfExport::run {} {
    variable config_file

    set out_dir ""
    set pdf_name ""
    set gs_exe ""
    set ps_driver ""
    set overwrite_flag "0"
    set pages_spec ""
    set fast_visual_flag "0"
    set pdf_path ""
    set pdf_size 0

    if {[catch {open $config_file "r"} config_fp]} {
        return [::AirBridgePdfExport::finish "ERROR" "" 0 "Cannot open PDF configuration sidecar: $config_fp"]
    }
    try {
        fconfigure $config_fp -encoding utf-8 -translation auto
        set config_values {}
        while {[gets $config_fp config_line] >= 0} {
            lappend config_values $config_line
        }
    } finally {
        close $config_fp
    }

    set config_len [llength $config_values]
    if {$config_len != 5 && $config_len != 6 && $config_len != 7} {
        return [::AirBridgePdfExport::finish "ERROR" "" 0 "PDF configuration sidecar must contain five lines (or six/seven with optional pages/fast_visual)."]
    }

    set out_dir [lindex $config_values 0]
    set pdf_name [lindex $config_values 1]
    set gs_exe [lindex $config_values 2]
    set ps_driver [lindex $config_values 3]
    set overwrite_flag [lindex $config_values 4]
    if {$config_len >= 6} {
        set pages_spec [string trim [lindex $config_values 5]]
    }
    if {$config_len == 7} {
        set fast_visual_flag [string trim [lindex $config_values 6]]
    }

    if {$out_dir eq "" || $pdf_name eq "" || $gs_exe eq "" || $ps_driver eq ""} {
        return [::AirBridgePdfExport::finish "ERROR" "" 0 "PDF configuration contains an empty required value."]
    }
    if {$overwrite_flag ne "0" && $overwrite_flag ne "1"} {
        return [::AirBridgePdfExport::finish "ERROR" "" 0 "PDF overwrite flag must be 0 or 1."]
    }
    if {$fast_visual_flag ne "0" && $fast_visual_flag ne "1"} {
        return [::AirBridgePdfExport::finish "ERROR" "" 0 "PDF fast_visual flag must be 0 or 1."]
    }
    set gs_page_args ""
    if {$pages_spec ne ""} {
        if {![regexp {^([1-9][0-9]*)-([1-9][0-9]*)$} $pages_spec _ first_page last_page]} {
            return [::AirBridgePdfExport::finish "ERROR" "" 0 "PDF pages range must be first-last positive integers."]
        }
        if {$first_page > $last_page} {
            return [::AirBridgePdfExport::finish "ERROR" "" 0 "PDF pages range start must not exceed end."]
        }
        set gs_page_args [format " -dFirstPage=%d -dLastPage=%d" $first_page $last_page]
    }

    if {[catch {file mkdir $out_dir} err]} {
        return [::AirBridgePdfExport::finish "ERROR" "" 0 "Cannot create PDF output directory: $err"]
    }

    set pdf_path [file join $out_dir $pdf_name]
    if {[file exists $pdf_path]} {
        if {[file isdirectory $pdf_path]} {
            return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "PDF output path is a directory."]
        }
        if {$overwrite_flag ne "1"} {
            return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "Output PDF already exists and overwrite=0."]
        }
        if {[catch {file delete -force -- $pdf_path} err]} {
            return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "Cannot replace existing PDF file: $err"]
        }
    }

    if {[catch {
        set lSession $::DboSession_s_pDboSession
        DboSession -this $lSession
        set design [$lSession GetActiveDesign]
    } err]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "Cannot retrieve Capture active design: $err"]
    }

    if {[::AirBridgePdfExport::is_null_dbo $design]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "Capture has no active DboDesign."]
    }
    if {[catch {DboDesign -this $design} err]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "Cannot bind active DboDesign object: $err"]
    }

    # Select the active design's root schematic in Project Manager before
    # CapPdfPrint runs. Capture 17.2 expects PM tree labels ("Design Resources",
    # "./<dsn>", "<root_schematic>") rather than a full filesystem path; without
    # a valid selection, CapPdfPrint may emit a 0-byte CapOutput.ps on newly
    # generated OPJ files that lack a persisted (Select ...) entry.
    catch {
        catch {SelectPMItem "Design Resources"}
        set lDesignNameObj [DboTclHelper_sMakeCString]
        $design GetName $lDesignNameObj
        set lDesignPath [DboTclHelper_sGetConstCharPtr $lDesignNameObj]
        if {$lDesignPath ne ""} {
            set lDsnTail [file tail $lDesignPath]
            if {[catch {SelectPMItem "./[string tolower $lDsnTail]"}]} {
                catch {SelectPMItem "./$lDsnTail"}
            }
        }
        set lRootSchName ""
        catch {
            set lRootSch [$design GetRoot]
            if {![::AirBridgePdfExport::is_null_dbo $lRootSch]} {
                set lSchNameObj [DboTclHelper_sMakeCString]
                $lRootSch GetName $lSchNameObj
                set lRootSchName [DboTclHelper_sGetConstCharPtr $lSchNameObj]
            }
        }
        if {$lRootSchName ne ""} {
            if {[catch {SelectPMItem $lRootSchName}]} {
                catch {SelectPMItem "Schematic"}
            }
        } else {
            catch {SelectPMItem "Schematic"}
        }
    }

    if {[catch {package require OrHandlerPDFExport} err]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "package require OrHandlerPDFExport failed: $err"]
    }

    if {![file exists $gs_exe]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "Ghostscript executable does not exist: $gs_exe"]
    }

    # capPdfUtil::printPdfFromPS runs `eval exec $::capPdfUtil::mPSToPDFConverterCommand`.
    # Quote only the Ghostscript executable path (in case it contains spaces);
    # do NOT wrap the $::capPdfUtil::* variable arguments in braces (which [list]
    # would do), otherwise Tcl will not expand them at printPdfFromPS runtime.
    set gs_cmd [format "{%s} -sDEVICE=pdfwrite%s -sOutputFile=\$::capPdfUtil::mPdfFilePath -dBATCH -dNOPAUSE -dSAFER \$::capPdfUtil::mPSFilePath" $gs_exe $gs_page_args]

    set bookmarks_flag [expr {$fast_visual_flag eq "1" ? "0" : "1"}]
    set cfg_items [list \
        [format "\"outputDirectory\":%s" [::AirBridgePdfExport::json_quote $out_dir]] \
        [format "\"outputPdfFile\":%s" [::AirBridgePdfExport::json_quote $pdf_name]] \
        [format "\"postscriptFilePath\":%s" [::AirBridgePdfExport::json_quote $ps_driver]] \
        [format "\"PStoPdfConverter\":%s" [::AirBridgePdfExport::json_quote "Ghostscript 64 bit / equivalent"]] \
        [format "\"PStoPdfCommand\":%s" [::AirBridgePdfExport::json_quote $gs_cmd]] \
        "\"commandIndex\":2" \
        "\"printingMode\":\"0\"" \
        "\"orientation\":\"1\"" \
        "\"createPdfPropertiesFile\":\"0\"" \
        [format "\"createNetAndPartBookmarks\":\"%s\"" $bookmarks_flag] \
        "\"PaperSizeIndex\":0" \
    ]
    set cfg [join $cfg_items ","]
    set cfg_wrapped "{{$cfg}}"

    # In fast_visual mode, temporarily zero out all 10 SPB 17.2 capPdfUtil
    # annotation flags (verified in capPDFExport/tcl/capPdfUtil.tcl) and
    # restore them afterwards so subsequent exports in this session stay intact.
    set annotate_vars [list \
        ::capPdfUtil::mAnnotateGraphics \
        ::capPdfUtil::mAnnotateTexts \
        ::capPdfUtil::mAnnotateTitleBlocks \
        ::capPdfUtil::mAnnotatePartInsts \
        ::capPdfUtil::mAnnotateWires \
        ::capPdfUtil::mAnnotateOffpages \
        ::capPdfUtil::mAnnotateGlobals \
        ::capPdfUtil::mAnnotatePorts \
        ::capPdfUtil::mAnnotateBusentries \
        ::capPdfUtil::mAnnotateERCs \
    ]
    set saved_annotate [list]
    if {$fast_visual_flag eq "1"} {
        catch {package require capPdfUtil}
        foreach v $annotate_vars {
            if {[info exists $v]} {
                lappend saved_annotate $v [set $v]
            }
            catch {set $v 0}
        }
    }

    set print_rc [catch {eval "::OrHandlerPDFExport::printPDF $cfg_wrapped"} err]

    if {$fast_visual_flag eq "1"} {
        foreach {v old_val} $saved_annotate {
            catch {set $v $old_val}
        }
    }

    if {$print_rc != 0} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "OrHandlerPDFExport::printPDF failed: $err"]
    }

    if {![file exists $pdf_path]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "PDF export returned, but the output file was not created: $pdf_path"]
    }

    set pdf_size [file size $pdf_path]
    if {$pdf_size <= 0} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path 0 "PDF output file is empty: $pdf_path"]
    }

    if {[catch {
        set pdf_fp [open $pdf_path "rb"]
        try {
            fconfigure $pdf_fp -translation binary -encoding binary
            set pdf_header [read $pdf_fp 5]
        } finally {
            close $pdf_fp
        }
    } err]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path $pdf_size "Cannot read PDF header: $err"]
    }

    if {$pdf_header ne "%PDF-"} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path $pdf_size "Output file does not begin with the PDF signature: $pdf_path"]
    }

    if {[catch {
        exec -- $gs_exe -sDEVICE=nullpage -dBATCH -dNOPAUSE -dSAFER $pdf_path 2>@1
    } gs_validation]} {
        return [::AirBridgePdfExport::finish "ERROR" $pdf_path $pdf_size "Ghostscript PDF validation failed: $gs_validation"]
    }

    return [::AirBridgePdfExport::finish "OK" $pdf_path $pdf_size "PDF export and Ghostscript validation completed."]
}

::AirBridgePdfExport::run
