# AirBridge PR-B2: Symmetric Artifact-Upload (zlib + 4 KiB chunks) Design v0.1

> **Status:** Draft RFC for architectural review  
> **Baseline:** `origin/main` @ `a4cfa18` (Core `PR-B1` merged @ `2dac041`; `PROTOCOL_VERSION = "airbridge-v2.4"`, `APP_VERSION = "2.5.0"`)  
> **Constraint:** Zero breaking changes to `runtime-session.v1` or existing `airbridge_artifact_download` contract.

---

## 1. Problem Statement

Measured live on Host A / Host B (`COM3 @ 115200 bps`, 8N1 ≈ `11.52 KB/s` theoretical max):

1. **Downlink (`artifact_download.py`)** already runs at **`~11.4 KB/s`** (99% physical ceiling) using `FILE_START` / `FILE_CHUNK` (`4096` B) / `FILE_END` + `zlib` compression + streaming SHA-256 + atomic `.part` commit, consuming **1 HTTP `POST`** regardless of file size.
2. **Uplink (`push_remote_file` over `workspace_write`)** is capped at **`DEFAULT_PUSH_CHUNK_BYTES = 24576` B** (Base64 inflates 33% → ~32.8 KiB + JSON wrapper under the 40 KiB RFS cap). Uploading a 2 MB XML/DSN requires **86 sequential `workspace_write` calls**, colliding directly with `AIRBRIDGE_AGENT_READ_RPM = 60` (`http_api.py:105-115`) and triggering repeated HTTP `429 AGENT_RATE_LIMITED` backoff loops.
3. **Head-of-line blocking:** ABFP `MAX_PAYLOAD_LEN = 65000` B takes **~5.7 s** per full frame at 115200 bps; a single serial bit error forces a ~6 s retransmit and stalls heartbeats/status queries.

---

## 2. Design Goals & Non-Goals

- **Goals:**
  - Mirror `artifact_download.py` symmetrically for Host A → Host B uploads (`airbridge_artifact_upload`).
  - Exempt chunk streaming from the 60 RPM per-request API bucket (1 HTTP `POST` submits the job; status polling uses the 120 RPM `request.read` bucket).
  - Support optional `zlib` compression (`compression="zlib"` default for compressible extensions `.xml`, `.json`, `.opj`, `.txt`, `.csv`; `""` for already-compressed/binary).
  - Default upload chunk size **`4096` B** (~0.36 s per frame at 115200 bps) to eliminate head-of-line blocking and minimize retry cost.
  - Enforce Workspace ownership, `overwrite=False` default, Host-B staging containment, streaming SHA-256 verification before atomic commit, and single-active-transfer exclusion (no concurrent upload + download collision).
- **Non-Goals:**
  - Does **not** raise `DEFAULT_PUSH_CHUNK_BYTES` above 24 KiB on `workspace_write`.
  - Does **not** change `runtime-session.v1` handshake or `build_identity` wire fields.
  - Does **not** require elevating Agent scopes beyond existing `artifact.upload` + `fs.write`.

---

## 3. Proposed Contract

### 3.1 MCP Tool (`mcp_gateway/airbridge_mcp_gateway/server.py`)

```python
airbridge_artifact_upload(
    local_root_id: str,           # validated Host-A upload staging root (artifact_staging.py)
    local_relative_path: str,     # source file inside local_root_id
    workspace_id: UUID,           # Agent-owned Host-B rw Workspace
    relative_path: str,           # target path inside workspace_id
    overwrite: bool = False,      # fail closed if target exists unless True
    compression: Literal["auto", "zlib", "none"] = "auto",
    chunk_size: int = 4096,       # bounded 1024..16384 (default 4096)
    request_id: UUID | None = None,
) -> dict[str, Any]               # HTTP 202 {request_id, state: "accepted"}
```

### 3.2 Host-A HTTP Route (`http_api.py`)

- `POST /api/v1/artifacts/upload` (required scopes: `artifact.upload` + `fs.write`).
- Validates Workspace ownership (`security_ref.get_workspace_owner`) and `rw` mode.
- Opens source via `ArtifactStagingService.open_upload_source(local_root_id, local_relative_path)` (keeps validated HANDLE alive, computes raw `size` and `sha256`).
- Checks single-active-transfer mutex (returns `409 ARTIFACT_TRANSFER_BUSY` if another transfer is running).
- Compresses to a temporary staging file if `compression="zlib"` (or `"auto"` reduces size by ≥ 5%); sends raw bytes otherwise.
- Immediately returns `202` with `request_id`; background worker streams ABFP frames (`FILE_START` → `FILE_CHUNK` (4 KiB) → `FILE_END` / `FILE_ABORT`).

### 3.3 Host-B Receiver (`artifact_upload.py` / `serial_worker.py`)

- Mirrors `ArtifactDownloadManager`:
  1. Validates `owner_agent_id`, `workspace_id`, `relative_path`, `overwrite`, and `max_file_bytes` inside `WorkspaceRegistry.lease(...)`.
  2. Writes incoming chunks to `<target>.abpart.<request_id>` (rejects out-of-range indices, enforces `received_set` deduplication, sends NAK on missing chunks).
  3. On `FILE_END`: verifies compressed wire size + SHA-256, decompresses (if `compression=="zlib"`) with a strict decompression size cap (zip-bomb guard!), verifies **raw SHA-256**, and atomically renames into `relative_path` (`os.replace` only when `overwrite=True`, fail-closed `FILE_EXISTS` otherwise).
  4. On error / `FILE_ABORT` / timeout: unlinks temp files, releases Workspace lease, marks `request_id` failed/unknown with structured error code.

---

## 4. Baud Rate & Frame-Size Recommendation

- **If hardware remains `COM3 @ 115200 bps`:** Keep ABFP upload/download chunk size at **`4096` B** (~0.36 s/frame) and enable `zlib` for XML/JSON/OPJ/DSN text assets (expected 4–8× compression on Capture XML).
- **Optional hardware probe (separate verification):** Check whether Host A / Host B USB-UART bridge supports `460800` or `921600` bps with zero CRC errors (4×–8× physical speedup on binary `.dsn`/`.pdf`/`.olb`).

---

## 5. Rollout & Test Plan

1. **PR-B2a (current branch):** Split `PROTOCOL_VERSION` / `APP_VERSION` in `build_identity.py` + publish this RFC.
2. **PR-B2b:** Implement Host-B `ArtifactUploadManager` + unit tests (happy path, zlib roundtrip, SHA mismatch, zip-bomb cap, overwrite refusal, NAK/abort cleanup, cross-Agent denial).
3. **PR-B2c:** Wire `POST /api/v1/artifacts/upload`, `airbridge_artifact_upload` MCP tool, and `design_cli.py` / `capture_pdf_export.py` auto-select (`>= 100 KiB` uses `artifact_upload` with fallback to `push_remote_file` on older peers).
4. **Live Acceptance:** Rebuild/redeploy `AirBridge.exe` on Host A + Host B (includes `PR-B1` + `PR-B2`), test `airbridge_workspace_list_open` / `release` + 2 MB XML/DSN upload verifying zero 429s and exact SHA-256 match.
