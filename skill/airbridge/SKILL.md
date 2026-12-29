---
name: airbridge
description: Operate an air-gapped remote Host B from Host A through the AirBridge v2.4 MCP STDIO Gateway (airbridge_workspace_*, airbridge_artifact_*, airbridge_rfs_*, airbridge_shell_execute, airbridge_request_status). Use when you need generic remote directory access, bounded file read/write, high-speed binary artifact upload/download, remote PowerShell/CMD commands, or capability/status checks across the AirBridge link without handling Bearer tokens.
---

# AirBridge (MCP Gateway v2.4)

Operate the isolated remote machine (**Host B**) from the control machine (**Host A**) strictly through the **AirBridge MCP STDIO Gateway**.

> **Zero-touch credentials:** The local `AirBridge.exe mcp stdio` child process loads the Agent's credential internally from Windows Credential Manager. Never ask the user for a Bearer token, never read or print secrets, and never bypass MCP with direct `http://127.0.0.1:8888` calls or local shell tricks.

## Architecture & Boundary

| Role | Responsibility |
| --- | --- |
| **Host A (Agent Host)** | Runs the AI client and the `AirBridge.exe mcp stdio` subprocess for this Agent |
| **Host B (Remote PC)** | Runs the same `AirBridge.exe` version and executes generic Shell / Workspace / RFS operations over serial |

- AirBridge is a **domain-neutral communication layer**. Professional software lifecycle (OrCAD Capture, OrCAD PCB Editor, Allegro, Altium, etc.) belongs to each independent product Skill (per `ADR-006` / `ADR-014`).
- For complex deterministic multi-step workflows (bridge deployment, chunked SHA-256 verification, handshake loops), build them inside a domain Skill's Python scripts on top of `skill/transport/` (`TransportProvider` → `AirBridgeProvider` / `FakeProvider`) rather than orchestrating raw tool calls in prose.

## Tool Selection Rules

Choose the narrowest safe tool family (full parameter & Scope matrix: [references/mcp-tools.md](references/mcp-tools.md)). In OpenCode Code Mode, call tools with their full `airbridge_` prefix under the `airbridge-opencode` namespace (e.g., `tools["airbridge-opencode"].airbridge_get_capabilities`, `tools["airbridge-opencode"].airbridge_workspace_open`).

1. **On-demand Host-B directory work → `airbridge_workspace_*` (preferred)**
   - Call `airbridge_workspace_open(path=..., mode=...)` first; omit `mode` to let Host A derive `ro` or `rw` from the Agent's scopes.
   - Address files strictly by `workspace_id` + `relative_path` (never send `owner_agent_id` or `allowed_ops`).
   - Call `airbridge_workspace_close(workspace_id=...)` when finished so Host B returns to `IDLE / 0`.
   - Use `airbridge_workspace_list_open()` to inspect active owned handles (non-sensitive metadata only) and `airbridge_workspace_release(idle_only=True)` to reclaim idle leaked handles before hitting the 16-handle limit.
2. **Large binary transfers → `airbridge_artifact_upload` / `airbridge_artifact_download`**
   - Asynchronous zlib-compressed transfers over serial (avoiding per-chunk HTTP 429). Return `request_id` immediately; poll `airbridge_request_status(request_id)` until `completed` or `failed`.
   - Built-in staging fallbacks when HKLM staging roots are absent: `local_root_id="default-uploads"` (`$env:USERPROFILE\Downloads\AirBridgeUploads`) and `local_root_id="default-downloads"` (`$env:USERPROFILE\Downloads\AirBridgeDownloads`).
   - Upload requires `artifact.upload` (or `fs.write` fallback); download requires `artifact.download` (or `fs.read` fallback). With `overwrite=False` (default), remote collisions fail fast with `FILE_EXISTS`.
3. **Admin-configured read-only roots → `airbridge_rfs_*`**
   - Use `airbridge_rfs_roots` → `stat` / `list` / `read` when Host B exposes pre-approved read-only roots (`root_id` + `relative_path`).
   - Never pass absolute paths, drive letters, or UNC paths to `airbridge_rfs_*`.
4. **Generic Windows commands → `airbridge_shell_execute`**
   - Requires `shell.execute` scope. Always supply a caller-generated **valid UUID** `request_id` (e.g., UUIDv4 string — plain labels will be rejected).
   - Use short, non-interactive `powershell` (default) or `cmd` commands.
5. **Link / status inspection → `airbridge_get_capabilities` / `airbridge_request_status`**
   - Check Runtime Session negotiation before troubleshooting remote failures.
   - If a Shell command returns `accepted` or `unknown`, poll `airbridge_request_status(request_id)` with the **same UUID**.

## Mandatory Safety & Recovery Rules

1. **Never fabricate fallback access:** If MCP reports unavailable or disconnected, stop and report the link / AirBridge issue; do not fall back to the local sandbox filesystem.
2. **Never resubmit blindly on `UNKNOWN`:**
   - For **`airbridge_shell_execute`**: query `airbridge_request_status` with the original `request_id`.
   - For **`airbridge_workspace_*` / `airbridge_rfs_*`**: retry **only** with the **same `request_id` and identical arguments**; never mint a new UUID for an unconfirmed mutation.
3. **Respect Workspace hard limits:**
   - Maximum **40 KiB** (`40960` bytes) decoded payload per `airbridge_workspace_read` / `airbridge_workspace_write` call.
   - Pass `expected_version` (64-char SHA-256) for compare-and-swap protection on overwrites/moves when concurrent edits are possible.
   - `airbridge_workspace_delete` is **strictly non-recursive**; delete files before deleting an empty directory.
   - Host B `WorkspaceRegistry` is in-memory (8 h idle TTL); after a Host B restart old IDs return `WORKSPACE_NOT_FOUND`—open a fresh Workspace instead.
4. **Do not call legacy/disabled routes:**
   - Do **not** call `airbridge_eda_execute` for new Skills (disabled by default unless server admin explicitly enables `AIRBRIDGE_ENABLE_EDA_EXECUTE=1`).
   - Do **not** attempt legacy `/api/v1/fs/exec` RFS bypasses (blocked with `400 LEGACY_RFS_ROUTE_DISABLED`).

## Standard Permission Profiles (Host A GUI)

| Profile | Scopes | Intended Use |
| --- | --- | --- |
| **Shell + EDA 执行 (11)** | `runtime.read`, `eda.versions.read`, `request.read`, `fs.roots.read`, `fs.workspace.open`, `fs.read`, `fs.write`, `fs.move`, `fs.delete`, `shell.execute`, `eda.execute` | **Default for `Provision`**; auto-enables Gateway & Agent (legacy `eda.execute` still gated by server/Gateway env flags) |
| **Workspace 读写 (9)** | Above without `shell.execute` / `eda.execute` | Legacy profile (CLI `update-scopes` only) |
| **基础只读 (6)** | `runtime.read`, `eda.versions.read`, `request.read`, `fs.roots.read`, `fs.workspace.open`, `fs.read` | Legacy profile; upgradeable in place from `01 · Agent 接入与凭据` |

In-place Scope upgrades take effect immediately on the next request—no MCP STDIO restart is required.

## Legacy Reference

Historical direct HTTP API documentation (for old compatibility callers only) remains at [references/api-reference.md](references/api-reference.md). New Agents and Skills should use the MCP tool contract above.
