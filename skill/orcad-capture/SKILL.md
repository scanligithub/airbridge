---
name: orcad-capture
description: Own OrCAD Capture version policy, process identity, Tcl Bridge session, OPJ/Dbo inspection, open-source Ghostscript schematic PDF export (with optional Host-A download), and authorized graceful Exit on the remote Host B through generic AirBridge Transport (MCP STDIO / Workspace). Use when a task must open, inspect, export PDF from, or operate an OrCAD Capture design on Host B.
---

# OrCAD Capture Skill

> **STOP — Read these 5 rules first (PowerShell 5.1, Windows):**
> 1. **ALWAYS run the bundled one-command CLIs** (`design_cli.py` or `export_pdf_cli.py`) **locally on Host A PowerShell**. **NEVER** upload them to Host B or invoke them via `shell_execute` (Host B does not need Python), and **NEVER** hand-write Python orchestration scripts, ad-hoc chunked upload loops, or custom Tcl scripts.
> 2. **NEVER** use bash syntax (`&&`, `||`, `ls -la`, `~/`). Use Windows PowerShell 5.1 syntax (`;`, full paths or `$env:USERPROFILE`).
> 3. **NEVER** guess symbol names or pin numbers — run `design_cli.py catalog` first.
> 4. Capture 17.2 **`.opj` files are plain-text `(ExpressProject ...)`**, NOT OLE binary documents (`scripts/schematic_opj.py` generates them automatically).
> 5. **Ghostscript (`gswin64c.exe`) and Capture live on Host B**, NOT Host A. Never run local `Test-Path` for Host-B paths.

## Quick Start 1: Design / Test Schematics (One Command — `design_cli.py`)

Use `scripts/design_cli.py` for ALL schematic creation, `.olb` round-trip, BOM CSV, PDF visual export, and DRC tasks. Pass `--agent-id opencode` (or your agent id) when running outside `antigravity`.

```powershell
# 1. Search real Design Cache symbols (exact names & pin numbers, no guessing)
python "<SKILL_DIR>\scripts\design_cli.py" catalog --cache-xml "$HOME\Downloads\AirBridgeDownloads\roundtrip.xml" --query "ET3417"

# 2. Run the built-in 2-page LDO + Buck E2E reference design (requires explicit user --authorize)
python "<SKILL_DIR>\scripts\design_cli.py" build-demo --cache-xml "$HOME\Downloads\AirBridgeDownloads\roundtrip.xml" --out-dir "E:\_airbridge_temp_out" --export-olb --export-bom --export-pdf --agent-id opencode --authorize

# 3. Validate a custom declarative JSON spec locally (fast, no Host B needed)
python "<SKILL_DIR>\scripts\design_cli.py" build --spec "design_spec.json" --cache-xml "$HOME\Downloads\AirBridgeDownloads\roundtrip.xml" --out-dir "E:\_airbridge_temp_out" --local-only

# 4. Build a custom design_spec.json end-to-end on Host B
python "<SKILL_DIR>\scripts\design_cli.py" build --spec "design_spec.json" --cache-xml "$HOME\Downloads\AirBridgeDownloads\roundtrip.xml" --out-dir "E:\_airbridge_temp_out" --export-bom --export-pdf --agent-id opencode --authorize

# 5. Standalone read-only BOM CSV or DRC on an existing Host-B .opj
python "<SKILL_DIR>\scripts\design_cli.py" export-bom --opj "E:\_airbridge_temp\demo.opj" --out-csv "E:\_airbridge_temp_out\bom.csv" --agent-id opencode --authorize
python "<SKILL_DIR>\scripts\design_cli.py" run-drc --opj "E:\_airbridge_temp\demo.opj" --out-json "E:\_airbridge_temp_out\drc.json" --agent-id opencode --authorize
```

Minimal `design_spec.json` (only what the LLM needs to author):

```json
{
  "stem": "my_power_board",
  "schematic": "Schematic",
  "pages": [
    {"kind": "ldo_minimal", "page_name": "P01_LDO_3V3", "vin_net": "VCC_5V", "vout_net": "VCC_3V3"},
    {
      "kind": "power_module",
      "page_name": "P02_BUCK_1V8",
      "vin_net": "VCC_5V",
      "vout_net": "VCC_1V8",
      "gnd_net": "GND",
      "core_ref": "U2",
      "parts": [
        {"ref": "U2", "symbol": "ET3417_SOT23-5_U2", "value": "ET3417", "footprint": "SOT-23-5",
         "pins": {"1": "BUCK_EN", "2": "GND", "3": "BUCK_SW", "4": "VCC_5V", "5": "BUCK_FB"}},
        {"ref": "L1", "symbol": "Inductor_L2", "value": "2.2uH", "footprint": "3012I",
         "pins": {"1": "BUCK_SW", "2": "VCC_1V8"}}
      ]
    }
  ]
}
```

## Quick Start 2: Export Existing Schematic to PDF (and Pull to Host A)

When a user asks to export an OrCAD Capture `.opj` schematic on Host B to PDF (optionally downloading it back to Host A), **always** use the bundled one-command CLI `scripts/export_pdf_cli.py` rather than writing ad-hoc scripts, calling `/api/v1/eda/*`, or invoking the deprecated `orcad-pdf-export` Skill.

1. **Before running**, confirm with the user that they explicitly authorize launching Capture, opening the OPJ (read-only, no save/modify), exporting the PDF, and running graceful Exit when finished. (Do **not** pass `--overwrite` or `--local-overwrite` unless the user explicitly allows replacing an existing file.)
2. **Run from the installed Skill directory** (zero tokens; uses `AirBridgeProvider` + `TransportClientAdapter` over `AirBridge.exe mcp stdio`):

```powershell
python "<SKILL_DIR>\scripts\export_pdf_cli.py" --opj "<HOST_B_OPJ_PATH>" --local-out "<HOST_A_PDF_PATH>" --authorize
```

Default behavior (all overridable via CLI flags; run `--help` to see every option):
- Uses the open-source **`Ghostscript PDF`** PostScript driver (`ghostpdf.inf`, `FILE:` port) and **`gswin64c.exe`** (no `MS Publisher Color Printer`).
- Supports **`--page-name "<exact page name>"`** (recommended for single-page review on large boards): selects the exact page via `SelectPMItem` and calls `CapPdfPrint` directly (mutually exclusive with `--pages`), avoiding full-board PS rendering (~40x smaller PS, >20x faster export step) and suppressing the default PDF viewer `Shell` popup.
- Supports optional **`--pages "<N|N-M>"`** (e.g. `--pages 3` or `--pages 1-3`) to slice a contiguous range via Ghostscript `-dFirstPage` / `-dLastPage`, and **`--fast-visual`** to temporarily disable PDF net/part bookmarks and all 10 `::capPdfUtil::mAnnotate*` traversal flags.
- Writes the remote PDF to `<workspace-root>\pdf_out_gs\<local-out basename>.pdf` when `--local-out` ends in `.pdf` (otherwise `<OPJ stem>.pdf`); pass `--pdf-name` / `--out-dir` to customize.
- Fails fast **before** launching Capture if either the local `--local-out` file or the remote Host-B PDF already exists (unless `--local-overwrite` / `--overwrite` is explicitly passed).
- Transfers files `>= 100 KiB` automatically via `airbridge_artifact_upload` / `airbridge_artifact_download` (`default-uploads` / `default-downloads`, `zlib`, SHA-256 verified, staging copy auto-cleaned); falls back cleanly to chunked `workspace_write` / `workspace_read` (`<= 40 KiB`, HTTP `429` backoff with identical `request_id`) for smaller payloads or when Artifact-RFS is unavailable.
- Runs two-phase authorized graceful `Exit` and closes temporary Workspaces cleanly (pass `--keep-open` only if the user explicitly wants Capture left open).
- If a pre-existing `capture.exe` is already running on Host B, startup fails closed by default. Only if the user explicitly authorizes closing it, pass `--close-existing` (sends graceful `WM_CLOSE` via `CloseMainWindow()`, never force-kills, and fails closed if a save dialog prevents exit).
- **Never** resubmit blindly if a step reports `UNKNOWN`; reconcile by the persisted Manifest and original `request_id`.

**Efficiency rules (do NOT waste turns):**
- **Do NOT** run local Host-A `Test-Path` or recursive `Get-ChildItem` searches for Host-B paths (`capture.exe`, `gswin64c.exe`, `capAutoLoad`, or `.opj` files).
- **Do NOT** read internal helper source files before running `export_pdf_cli.py`, and **never** fall back to `http://127.0.0.1:8888/*` or legacy `/api/v1/eda/*`.
- Run `scripts/export_pdf_cli.py` **directly once** (pass `--agent-id <your_agent_id>` when running outside `antigravity`, e.g. `--agent-id opencode`) and wait for it to finish; **do NOT** spam repeated `Get-Content` polling loops.

## Quick Start 3: Brownfield Large Boards (Pure-Dbo Recon, Contract Audit & DbId-Preserving Edit)

For existing industrial schematics (especially boards paired with an Allegro `.brd`), **never** copy the original `.opj` (which may embed GBK absolute paths pointing back at the original `.dsn`) and **never** run full-board `DSN2XML -> XML2DSN` rebuilds (which break `DbId` links). Use the pure-Dbo commands in `design_cli.py`:

```powershell
# 1. Read-only Schema v2 recon on a DSN-only ASCII staged copy (populates multi-part sections via DboDevice::GetDesignator)
python "<SKILL_DIR>\scripts\design_cli.py" recon-dsn --dsn "E:\MyBoard\BOARD.DSN" --staging-dir "E:\_airbridge_temp\recon" --mode recon --out-json "$env:TEMP\recon.json" --agent-id opencode --authorize

# 2. Local cross-page interface contract & multi-part bank completeness audit
python "<SKILL_DIR>\scripts\design_cli.py" check-contract --contract "interface_nets.json" --recon "$env:TEMP\recon.json"

# 3. Controlled native Dbo in-place property edit on a staged copy ONLY (preserves DbId, verifies reopen, supports --dry-run)
python "<SKILL_DIR>\scripts\design_cli.py" edit-props --dsn "E:\MyBoard\BOARD.DSN" --patches "patches.json" --staging-dir "E:\_airbridge_temp\edit" --dry-run --out-json "$env:TEMP\edit_dry.json" --agent-id opencode --authorize
python "<SKILL_DIR>\scripts\design_cli.py" edit-props --dsn "E:\MyBoard\BOARD.DSN" --patches "patches.json" --staging-dir "E:\_airbridge_temp\edit" --overwrite-staging --out-json "$env:TEMP\edit.json" --agent-id opencode --authorize
```

Both `recon-dsn` and `edit-props` emit `lck_check` directly in their stdout JSON confirming zero new `.lck` files in the original directory. For `edit-props`, `patches.json` is a list of `{"schematic": "...", "page": "...", "ref": "U7E", "prop_name": "...", "prop_value": "..."}` objects encoded as a UTF-8 Base64 TSV sidecar (safe for Chinese, slashes, spaces, and tabs).

## Implementation status

This package currently contains the **M3.2.1–M3.2.6 foundations**: Session Manifest, fail-closed HTTP client, read-only process inventory, authorized Capture startup, unique capAutoLoad Hook, Tcl READY handshake, the frame-safe Tcl request/result queue, controlled OPJ opening, Dbo read-only inspection, and an explicitly authorized two-phase Exit coordinator with persistent intent, duplicate-request gates and read-only cross-restart reconciliation. M3.2.5 Dbo probes use mocked Dbo commands; M3.2.6 automated tests also run the actual Tcl Bridge under a Python-hosted Tcl 8.6 interpreter to verify that the Schedule Receipt is published before the delayed Exit callback. A first two-scenario live acceptance on Host B Capture 17.2 was completed on 2026-11-18 using a local worktree based on commit 93cd2d44909cde5467999a75a27b78c1025e756b, with the Tcl patch-level fix later committed as 384f33fcc8597303cecfcc178200e40b56a3c046. That acceptance covered a blank start page and a real OPJ open, read-only Dbo / Project Manager verification, and separately authorized graceful Exit with original-PID absence confirmation. The current GitHub HEAD adds Exit locking, persisted schedule-script SHA-256 and cross-restart reconciliation beyond that tested snapshot; these newer recovery and concurrency paths have passed Windows CI on Python 3.10 / 3.11 / 3.12 but have not yet been revalidated against live Capture. Save/discard policy and save-dialog handling remain deliberately unimplemented.

## Ownership boundary

This Skill owns Capture-specific decisions and workflow:

- Capture version selection and process identity verification;
- the per-session Tcl Bridge, capAutoLoad Hook, READY handshake and request/result queue; each generic RFS operation is bounded to 16 KiB so its request and response fit within a single ABFP frame;
- Capture Tcl and Dbo helpers;
- opening and verifying one explicitly selected OPJ per Capture Session, plus read-only Dbo Session / active Design inventory;
- two-phase explicitly authorized Exit scheduling, persistent intent, read-only Schedule Receipt retrieval, and read-only cross-restart reconciliation of the original PID; no save/discard automation or force termination;
- checking the original Capture PID has exited before a session is marked closed.

AirBridge remains the generic communication channel. This Skill must not import AirBridge Core Python modules, open a serial port, implement ABFP, manage Agent tokens, or rely on AirBridge-managed EDA lifecycle behavior.

The new Skill must not call:

- `/api/v1/eda/versions` or `/api/v1/eda/execute`;
- EDA-specific ABFP frames or `target_file` / `keep_open`;
- the legacy `CaptureTclRuntimeManager`, `CaptureTclAdapter` or `EDAExecutor`;
- any API that silently launches, opens, saves or closes a Capture application.

The old implementation remains available only for existing compatibility callers until the separately planned retirement phase.

## Host model

Host A runs this Skill and calls only the Host-A AirBridge HTTP listener at `http://127.0.0.1:8888`. Host B runs the same `AirBridge.exe` as Host A and runs Cadence Capture. All Host-B process and file operations must be submitted through generic Shell and RFS endpoints.

Do not treat a Host-B path as a Host-A local path. Do not fall back to local sandbox filesystem operations when the remote link is unavailable.

## Authentication & Transport (v2.4 Preferred vs Legacy)

- **Preferred (zero-touch MCP STDIO / Workspace):** Instantiate `scripts/transport_client.py`'s `TransportClientAdapter` with a domain-neutral `TransportProvider` + `RFSProvider` (such as `skill/transport/`'s `AirBridgeProvider` over `AirBridge.exe mcp stdio`, or `FakeProvider` in offline tests) and bind Host-B Windows root paths to their opened `workspace_id`. No Bearer token is read or passed, and no legacy `/api/v1/fs/*` routes are used. Required scopes on the Host-A Gateway profile:
  - `shell.execute` for remote process inspection and launch commands;
  - `fs.workspace.open`, `fs.read`, `fs.write` (plus `fs.move` / `fs.delete` if needed) for Workspace-scoped Bridge / Hook / request files;
  - `request.read` for correlated request status inspection.
- **Legacy HTTP compatibility (`scripts/airbridge_client.py`):** Retained temporarily for existing tests and older direct-HTTP callers using `AIRBRIDGE_AGENT_TOKEN` against loopback `http://127.0.0.1:8888`. Do **not** use it for new workflows, and never request `eda.execute`.

The HTTP client rejects non-loopback API origins so that a Bearer token cannot be sent to another host. Tokens must never be copied into the Manifest, remote files, shell command arguments, requests, results, logs or exception messages.

## Current code

### Schematic Design Engine (Phases 0–4)

- `scripts/design_cli.py` — one-command CLI wrapping the entire Phase 0–4 workflow (`catalog`, `build`, `build-demo`, `export-bom`, `run-drc`) so any LLM only searches symbols, emits a compact JSON spec (or calls `build-demo`), and runs one command with structured JSON summaries & error hints.
- `scripts/schematic_opj.py` — plain-text Capture 17.2 `.opj` S-expression generator (`make_opj_text()`, `write_opj_file()`).
- `scripts/probe_capabilities_cli.py` + `scripts/capture_probe.py` + `assets/probe/design_capabilities_probe.tcl` — Phase 0 Host-B capability probe & `XMATIC_DSN2XML`/`XMATIC_XML2DSN` lossless round-trip check.
- `scripts/capture_xml.py` + `assets/xml/xmatic_ops.tcl` — zero-touch `XMATIC_DSN2XML`, `XMATIC_XML2DSN`, `XMATIC_OLB2XML`, `XMATIC_XML2OLB`, and `inspect_dsn` coordinator over `CaptureTclQueue` (no message-box popups, `DboState` inspected & deleted).
- `scripts/schematic_ir.py` — declarative schematic IR (`PageIR`, `PartSpec`, `WireSpec`, `GlobalSpec`, `AliasSpec`, `CommentSpec`, `SymbolDef`, `PinDef`), validation, built-in LDO minimal power page, and `reconcile_ir_with_inspect_json()` (`direct_pin_net` + `wire_hotspot` fallback).
- `scripts/schematic_library.py` — `CacheSymbolLibrary` loading authentic `<Package>`, `<GlobalSymbol>`, and `<DefaultValues>` verbatim from `XMATIC_DSN2XML`/`XMATIC_OLB2XML` XML exports, plus `build_library_xml()`/`write_library_xml()` generating `olb.xsd`-aligned `<Lib>` XML for `XMATIC_XML2OLB`.
- `scripts/schematic_layout.py` — JSON netlist auto-layout & Manhattan routing planner (`layout_power_module_json()`) on Capture's 10-unit grid using exact symbol bboxes and pin hotspots.
- `scripts/schematic_xml.py` — `build_design_xml()` & `build_multi_page_design_xml()` emitting Capture 17.2 `dsn.xsd`-aligned XML (deduplicated `<Cache>`, global unique `dbId` + `<MaxDbId>`, full `<PageDateTime>`, pin-name `<PortOccurrence>` so newly opened DSNs stay clean with `IS_MODIFIED=0`).
- `scripts/capture_drc.py` + `assets/drc/drc_runner.tcl` — Phase 3 runner executing all 8 official `capDRC/` checks (`createMarkers=0`) plus read-only Dbo multi-page audit (`duplicate_refdes`, `shorted_two_pin_parts`, `nc_violations`, `duplicate_aliases`). Note: official `capDRC` scripts may still mark the in-memory DSN modified on Capture 17.2.
- `scripts/capture_bom.py` + `assets/bom/export_bom.tcl` — Phase 4 read-only BOM extraction across all schematic pages (`group_bom_items()` + Excel-friendly `write_bom_csv()`).

**Standard AI schematic design workflow:**
1. Export/reuse a real Design Cache or `.olb` XML via `XMATIC_DSN2XML` / `XMATIC_OLB2XML` and load with `CacheSymbolLibrary.from_xml()`.
2. Describe the circuit semantically in JSON/IR and lay out via `layout_power_module_json()` (or explicit `PageIR`).
3. Emit single/multi-page XML via `build_design_xml()` / `build_multi_page_design_xml()` and validate against official `dsn.xsd`.
4. Upload XML/OPJ files to Host B strictly via `capture_pdf_export.push_remote_file()` (never write ad-hoc chunked upload loops; it enforces `mode="w"`→`"a"`, HTTP `429` backoff with identical `request_id`, cumulative chunk size checks, and final SHA-256 verification). Convert to `.dsn` via `CaptureXmlCoordinator.xml_to_dsn()` (copy-on-write new directory), open with `CaptureDesignCoordinator.open_project()`, verify `IS_MODIFIED=0` and `reconcile_ir_with_inspect_json()`.
5. Export PDF via `export_pdf_cli.py` (Ghostscript PDF) for visual inspection, optionally run `CaptureDrcCoordinator.run_drc()` and `CaptureBomCoordinator.export_bom()`, download artifacts via `pull_remote_file()` (or Artifact-RFS for `>= 100 KiB`), then exit gracefully and close all opened Workspaces in a `finally` block.

### Core Session, Transport & PDF Export

- `scripts/transport_client.py` — preferred zero-touch adapter bridging `shell_execute` / `filesystem` onto any `TransportProvider` + `RFSProvider` (`AirBridgeProvider` over `mcp stdio` or `FakeProvider`), enforcing bound Workspace root containment, 40 KiB chunked reads, non-recursive deletes, and strict fail-closed error mapping.
- `scripts/airbridge_client.py` — legacy standard-library HTTP client (retained for backward compatibility). It sends Bearer-authenticated JSON requests to the loopback API, validates JSON objects, preserves HTTP 202 acceptance responses, refuses redirects, and never automatically retries. A transport error after submission is an **unknown outcome**; reconcile using the original identity before deciding what to do next.
- `scripts/capture_session.py` — non-secret configuration, Session Manifest persistence, process / READY / exit evidence structures and guarded lifecycle state transitions. `ProcessExitEvidence` binds the original Capture PID and process start timestamp to an explicit process-absent result and UTC check timestamp.
- `../../test/test_orcad_capture_skill.py` — local mock-HTTP and state-model tests.
- `../../test/test_orcad_capture_process.py` — read-only process inventory, response parsing, multiple-instance and ownership-matching tests.
- `scripts/capture_requests.py` — authorized Tcl request submission in 16 KiB RFS write/append chunks, Host-B full-file length/SHA-256 verification and atomic publication, multipart result reassembly, generic read-only original-result retrieval (`read_result()`), and the existing process-owned UNKNOWN reconciliation.
- `scripts/capture_design.py` — explicit OPJ path validation, read-only Host-B file preflight, single-design open guard, Dbo / Project Manager active-design identity verification, DboSession Design / Library enumeration, and local design-context reconciliation.
- `scripts/capture_pdf_export.py` + `assets/pdf/export_pdf.tcl` — migrated zero-touch PDF export workflow running inside an already-`READY` Capture Session via `CaptureTclQueue` and `TransportClientAdapter` (read-only Shell preflight for Ghostscript and output paths, UTF-8 5-line config sidecar with explicit `overwrite` guard, Project Manager design-root selection via `SelectPMItem`, unbraced `$::capPdfUtil::*` Ghostscript command arguments, no legacy `_polyfill` / `is_dbo_null` dependency, `%PDF-` + Ghostscript `nullpage` validation, remote byte-size confirmation, and audit result marker). No `/api/v1/eda/*`, `/api/v1/fs/*`, `target_file`, `keep_open`, or `WM_CLOSE`. Live-verified **PASS** on Host B SPB 17.2 (`17.2-2016` / Tcl `8.6.0`) using open-source `Ghostscript PDF` (`ghostpdf.inf` / `FILE:` port) + `gswin64c.exe` 9.50 (no `MS Publisher Color Printer`), exporting `yt9218m_official_sch.opj` → `4,118,694`-byte 9-page valid `%PDF-`. Also provides `pull_remote_file()` (and optional `local_output_path` on `export_active_design()`) to pull the generated PDF back to Host A in `<= 40 KiB` chunks with HTTP `429 AGENT_RATE_LIMITED` backoff (reusing the same `request_id`), atomic `.part` write, non-overwrite guard, and SHA-256 verification.
- `scripts/export_pdf_cli.py` — one-command CLI wrapping `AirBridgeProvider` + `TransportClientAdapter` → `CaptureStartupCoordinator` → `CaptureDesignCoordinator.open_project` → `CapturePdfExporter.export_active_design(..., local_output_path=...)` → `CaptureExitCoordinator` (explicit `--authorize` required; default open-source `Ghostscript PDF` + `gswin64c.exe`; zero tokens).
- `../../test/test_orcad_capture_pdf_export.py` — unit, `TransportClientAdapter` + `FakeProvider`, and Tcl 8.6 tests for PDF export.
- `../../test/test_orcad_capture_startup.py` — Mock startup, authorization gate, per-child environment ticket, no-overwrite Hook creation, READY verification and UNKNOWN/no-retry tests.
- `../../test/test_orcad_capture_requests.py` — Mock queue protocol, exact identity/hash/CRC validation, authorization, no-overwrite publication, result polling, and UNKNOWN reconciliation tests.
- `../../test/test_orcad_capture_bridge_queue.py` — executes the actual Tcl 8.6 Bridge with Python's Tcl interpreter to verify READY creation, Unicode request/result round-trip, Tcl errors, serial processing and duplicate suppression.
- `../../test/test_orcad_capture_design.py` — exercises OPJ workflow guards and the Tcl Dbo probes using Tcl 8.6 with mocked Dbo wrappers; it does not emulate or validate Capture 17.2 itself.

## Session and safety rules

The state vocabulary is:

`absent → inspecting → starting → bridge_pending → ready ↔ busy → closing → closed`

Failures and indeterminate results are explicit `failed` or `unknown` states. `unknown` permits only read-only reconciliation by the original Request ID. A session may return to READY only after the matching result envelope and exact original Capture process identity are positively verified; it is never permission to resubmit.

Before a future implementation may mark a session READY, it must match the Session ID, high-entropy Startup Nonce, verified Capture PID, expected Tcl version and SHA-256 of the deployed Bridge. PID alone is not a process identity: compare the executable image path and process start time as well.

An unrecognized or manually launched Capture process is not owned by this Skill. The inventory classifies unmatched processes as unowned, multiple processes as ambiguous, and a reused or mismatched PID as an identity mismatch. Never inject a Hook into any of these processes, close them, or start a second instance merely because the existing process cannot be identified. An owned instance requires an exact PID, normalized executable path, process start timestamp and file-version match.

The capAutoLoad Hook lives in a shared installation directory, so it additionally requires the unique Session ID and Startup Nonce environment ticket inherited by the exact `Start-Process` child. A manually launched Capture that encounters the Hook without this ticket returns immediately before sourcing the Bridge. The Hook clears both ticket variables from its own process environment before Bridge startup.

The M3.2.4 queue accepts only explicitly authorized scripts. The current ABFP RFS endpoint sends one FS request/response per frame (maximum payload 65,000 bytes), so the Skill caps each raw transfer to 16 KiB. Host A writes the UUID-named `.tmp` request through RFS in one `w` chunk followed by `a` chunks. Generic Shell then verifies the complete staging-file length and SHA-256 and atomically renames it to `.req` without overwrite. Tcl 8.6 polls the session queue, claims one request by rename to `.running`, validates Session ID / Nonce / Request ID / payload length / CRC-32, evaluates the Tcl script once, and writes the ASCII result envelope to 16 KiB `.result.partNNNN` files. It publishes the small `.result` manifest only after all parts are written. Host A reads the manifest and each part using bounded RFS reads, reassembles the envelope and verifies total length and envelope CRC-32 before validating the result identity and per-field CRCs. The protocol requires no Tcl JSON or SHA package. Scripts are limited to 256 KiB; each result text field is limited to 512 KiB; the envelope is capped at 1.1 MB (at most 68 result parts).

If upload, publication, execution or result retrieval becomes indeterminate, the Skill persists the original Request ID and marks the Session UNKNOWN. It does not retry the upload, publish, or Tcl script. Ordinary Tcl reconciliation reads the original result and verifies the exact live Capture process before returning to READY. The authorized Exit coordinator uses a separate reconciliation path: it may mark the Session CLOSED from a successful inventory proving the original PID is absent, or may enter CLOSING only after validating the original successful Schedule Receipt and exact live process identity. Missing or invalid evidence keeps the Session UNKNOWN; Exit is never resent.

M3.2.5 supports one `.opj` path per Capture Session. It first confirms that the remote file exists on Host B and that no Design is already active. Opening requires explicit user authorization. The `Open` command and active-design verification are one correlated Tcl request. Success requires a non-NULL Dbo `GetActiveDesign`, a non-NULL `GetActivePMDesign`, matching object identity, and matching READY Capture PID / Tcl version. The Skill refuses to switch or adopt an existing active Design. A local Design Context is created before the Open request; an UNKNOWN or unverifiable result blocks all further Open attempts until the original Request ID is reconciled. The read-only Dbo inventory enumerates only Designs and Libraries already loaded in the current Session. It does not call `GetDesign`, `GetLib`, save, remove, or mutate any object.

Saving, overwriting, discarding changes and force termination remain unimplemented and must not be automated. A Session becomes `closed` only with structured `ProcessExitEvidence` matching the original Capture PID and process start timestamp, confirming process absence at a recorded UTC check time. M3.2.6 implements only a narrowly scoped, explicitly authorized graceful Exit: the user must separately confirm the design is saved or has no unsaved changes; the Skill schedules `after <delay> [list Exit]`, verifies the original Request receipt, persists `closing`, and confirms the original Capture PID is absent through read-only Shell inventory before marking the Session closed. It does not handle or confirm save dialogs, send WM_CLOSE, or force-terminate Capture. A persistent Exit intent blocks unrelated Tcl submissions. On Host-A restart, `reconcile_exit()` checks only the original PID inventory and original Schedule Receipt: a proven absent PID permits CLOSED; a still-running exact process plus a matching original Receipt permits CLOSING and read-only waiting; missing or mismatched evidence remains UNKNOWN. It never resubmits Exit. The Exit lock combines a process-local thread lock with a kernel-managed file lock; the OS releases the file lock when the Host-A process exits, so a leftover lock file alone does not block recovery.

## Configuration

Optional Host-A environment variables:

| Variable | Purpose |
|---|---|
| `AIRBRIDGE_API_BASE_URL` | Loopback AirBridge origin; defaults to `http://127.0.0.1:8888` |
| `AIRBRIDGE_AGENT_TOKEN` | Bearer token; read only by the HTTP client, never stored in the Manifest |
| `AIRBRIDGE_CAPTURE_EXE` | Explicit absolute Host-B `capture.exe` path |
| `AIRBRIDGE_CAPTURE_AUTOLOAD_DIR` | Explicit absolute Host-B `capAutoLoad` directory; must be selected together with `AIRBRIDGE_CAPTURE_EXE` |
| `AIRBRIDGE_CAPTURE_VERSION` | Expected Capture file version |
| `AIRBRIDGE_CAPTURE_TCL_VERSION` | Expected Tcl version; defaults to `8.6.0` |
| `AIRBRIDGE_CAPTURE_SESSION_ROOT` | Host-B session root; defaults to `%LOCALAPPDATA%\AirBridgeSkills\Capture\sessions` |
| `AIRBRIDGE_CAPTURE_SHELL_TIMEOUT` | Generic Shell task timeout in seconds |
| `AIRBRIDGE_CAPTURE_READY_TIMEOUT` | Future Bridge READY timeout in seconds |
| `AIRBRIDGE_CAPTURE_POLL_INTERVAL` | Future read-only status polling interval |

Do not infer an installation path from a version label. A later startup phase must require an explicit configured path or report the discovered candidates for user selection.

## Development checks

Run from the repository root:

```powershell
python -m unittest discover -s test -p "test_orcad_capture_skill.py" -v
python -m unittest discover -s test -p "test_orcad_capture_process.py" -v
python -m unittest discover -s test -p "test_orcad_capture_startup.py" -v
python -m unittest discover -s test -p "test_orcad_capture_requests.py" -v
python -m unittest discover -s test -p "test_orcad_capture_bridge_queue.py" -v
python -m unittest discover -s test -p "test_orcad_capture_design.py" -v
python -m py_compile skill/orcad-capture/scripts/airbridge_client.py skill/orcad-capture/scripts/capture_session.py skill/orcad-capture/scripts/capture_process.py skill/orcad-capture/scripts/capture_startup.py skill/orcad-capture/scripts/capture_requests.py skill/orcad-capture/scripts/capture_design.py
```

These tests cover mock HTTP, Session transitions, process inventory, startup / queue orchestration, Tcl 8.6 Bridge behavior and the authorized Exit coordinator. The 2026-11-19 Host-B acceptance record documents a real Capture 17.2 / Tcl 8.6 run on an earlier integrated runtime baseline; later Exit locking and restart-reconciliation paths are covered by Hosted CI but still require a dedicated live Host-B restart / failure-scenario retest.
