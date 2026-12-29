# AirBridge MCP Gateway Tool Reference (v2.4)

Derived directly from `mcp_gateway/airbridge_mcp_gateway/server.py`. All 24 registered tools run over local STDIO with zero-touch Windows Credential Manager authentication.

## 1. Runtime & Request Status

| Tool | Key Arguments | Scope / Guard | Notes |
| --- | --- | --- | --- |
| `airbridge_get_capabilities` | *(none)* | `runtime.read` | Latest Host-A / Host-B Runtime Session capability state |
| `airbridge_get_eda_versions` | *(none)* | `eda.versions.read` | Discovered EDA versions on Host B |
| `airbridge_request_status` | `request_id` (UUID) | `request.read` | Read state/result for a previous request; never resubmits |

## 2. Remote Shell

| Tool | Key Arguments | Scope / Guard | Notes |
| --- | --- | --- | --- |
| `airbridge_shell_execute` | `request_id` (UUID), `command`, `shell` (`powershell`\|`cmd`), `cwd`, `timeout` (`1..300`), `wait_timeout_ms` (`0..300000`) | `shell.execute` | Dangerous command blacklist enforced on Host B; poll `airbridge_request_status` on `accepted`/`unknown` |

## 3. Dynamic Workspace (Preferred for On-Demand Directories)

Agent-owned Host-B directory handles. Host A enforces ownership (`404 WORKSPACE_NOT_OWNED_OR_INACTIVE` before serial forwarding). Never pass `owner_agent_id` or `allowed_ops`.

| Tool | Key Arguments | Scope / Guard | Notes |
| --- | --- | --- | --- |
| `airbridge_workspace_open` | `path`, `mode` (`ro`\|`rw`\|omitted), `request_id`? | `fs.workspace.open` | Omitted `mode` derives from write scope; rejects protected/UNC/reparse paths |
| `airbridge_workspace_close` | `workspace_id` (UUID), `request_id`? | `fs.workspace.open` | Closes handle; replay with same `request_id` never reactivates |
| `airbridge_workspace_list_open` | `request_id`? | `fs.workspace.open` | Lists non-sensitive metadata for this Agent's active Host-B Workspaces (no raw absolute paths) |
| `airbridge_workspace_release` | `workspace_id`? (UUID), `idle_only` = `true`, `request_id`? | `fs.workspace.open` | Releases one owned Workspace or reclaims all idle owned Workspaces |
| `airbridge_workspace_stat` | `workspace_id`, `relative_path` = `""`, `request_id`? | `fs.read` | File/directory metadata and SHA-256 version |
| `airbridge_workspace_list` | `workspace_id`, `relative_path` = `""`, `cursor`?, `limit` (`1..1000`) = `100`, `request_id`? | `fs.read` | Bounded directory page |
| `airbridge_workspace_read` | `workspace_id`, `relative_path`, `offset` >= `0`, `length` (`0..40960`) = `40960`, `request_id`? | `fs.read` | Max 40 KiB per call |
| `airbridge_workspace_write` | `workspace_id`, `relative_path`, `content_base64` (<= `54616`), `mode` (`create`\|`overwrite`\|`append`), `expected_version`? (64-hex), `request_id`? | `fs.write` | Max 40 KiB decoded bytes; optional CAS guard |
| `airbridge_workspace_mkdir` | `workspace_id`, `relative_path`, `parents` = `false`, `request_id`? | `fs.write` | Creates directory inside Workspace |
| `airbridge_workspace_move` | `workspace_id`, `source_relative_path`, `destination_relative_path`, `expected_version`?, `request_id`? | `fs.move` | Optional CAS guard |
| `airbridge_workspace_delete` | `workspace_id`, `relative_path`, `request_id`? | `fs.delete` | Strictly non-recursive |

## 4. Static Read-Only RFS Roots

Requires administrator-configured roots on Host B (`HKLM\SOFTWARE\AirBridge\RFS\RootsJson`). If absent, Host B returns `ROOT_REGISTRY_UNAVAILABLE`; use Dynamic Workspace instead.

| Tool | Key Arguments | Scope / Guard | Notes |
| --- | --- | --- | --- |
| `airbridge_rfs_roots` | `request_id` (UUID) | `fs.roots.read` | Lists configured read-only roots |
| `airbridge_rfs_stat` | `request_id`, `root_id`, `relative_path` = `""` | `fs.read` | Root-relative metadata |
| `airbridge_rfs_list` | `request_id`, `root_id`, `relative_path` = `""`, `cursor`?, `limit` (`1..1000`) | `fs.read` | Root-relative directory page |
| `airbridge_rfs_read` | `request_id`, `root_id`, `relative_path`, `offset` >= `0`, `length`? | `fs.read` | Bounded byte range |

## 5. Artifact Transfer (High-Speed Binary) & Legacy Compatibility Tools

| Tool | Key Arguments | Scope / Guard | Notes |
| --- | --- | --- | --- |
| `airbridge_artifact_upload_roots` | *(none)* | `artifact.upload` | Metadata-only Host-A staging roots |
| `airbridge_artifact_download_roots` | *(none)* | `artifact.download` | Metadata-only Host-A staging roots |
| `airbridge_artifact_upload` | `local_root_id`, `local_relative_path`, `workspace_id` (UUID), `relative_path`, `overwrite` = `false`, `compression` (`auto`\|`zlib`\|`none`) = `"auto"`, `chunk_size` (`1024..16384`) = `4096`, `request_id`? | `artifact.upload` (or `fs.write` fallback) | Async zlib upload from Host-A staging (built-in `default-uploads` → `~/Downloads/AirBridgeUploads`) into a `rw` Workspace; poll `airbridge_request_status(request_id)` |
| `airbridge_artifact_download` | `workspace_id` (UUID), `relative_path`, `local_root_id`, `local_relative_path`, `expected_sha256`?, `overwrite` = `false`, `request_id`? | `artifact.download` (or `fs.read` fallback) | Async zlib download from Host-B Workspace into Host-A staging (built-in `default-downloads` → `~/Downloads/AirBridgeDownloads`); poll `airbridge_request_status(request_id)` |
| `airbridge_eda_execute` | `script`, `hint`, `version`, `target_file`, `timeout`, `keep_open`, `wait_timeout_ms` | `eda.execute` + `AIRBRIDGE_ENABLE_EDA_EXECUTE=1` | **Legacy only** — disabled by default; new Skills must not use |

## Common Error Codes

| Code | Meaning | Action |
| --- | --- | --- |
| `AGENT_SCOPE_DENIED` | Agent token lacks required Scope | Click `升级为 Shell + EDA 执行` in Host A GUI (`01 · Agent 接入与凭据`) |
| `AGENT_DISABLED` | Agent switch is OFF in `gateway.json` | Enable Agent and save in Host A GUI |
| `WORKSPACE_PATH_PROTECTED` | Target overlaps system/security directory | Choose a regular project directory |
| `WORKSPACE_PATH_INVALID` | Non-canonical / UNC / invalid local path | Use canonical local fixed-drive directory path |
| `ROOT_OPERATION_DENIED` | Write attempted on `ro` Workspace | Re-open with `mode="rw"` (requires `fs.write`) |
| `VERSION_CONFLICT` | `expected_version` CAS mismatch | Re-read file/stat and confirm before retrying |
| `WORKSPACE_NOT_FOUND` | Unknown, expired (8 h TTL), or cleared by Host B restart | Call `airbridge_workspace_open` again |
| `WORKSPACE_NOT_OWNED_OR_INACTIVE` | Closed or owned by another Agent (`404`) | Verify ownership; do not retry blindly |
| `FILE_EXISTS` | Artifact upload/download target already exists with `overwrite=false` | Choose a unique target name or explicitly pass `overwrite=true` |
| `MCP_RESPONSE_UNCONFIRMED` / `AIRBRIDGE_RESPONSE_UNCONFIRMED` | Outcome unknown | Shell: query `airbridge_request_status`; Workspace/RFS: replay same `request_id` + args |
