# AirBridge P2-03C Final Acceptance Report

> **Acceptance status: PASS — formally completed**  
> **Acceptance date:** 2026-12-08  
> **Repository:** [scanligithub/airbridge](https://github.com/scanligithub/airbridge)  
> **Document status:** Consolidated acceptance record based on the test results and raw tool outputs supplied during the acceptance session.

## 1. Executive summary

The P2-03C Host B Dynamic Workspace Engine acceptance on the physical Host A / Host B environment is complete.

All listed acceptance areas passed: executable identity baseline, dual-host/MCP connectivity, RO/RW workspace behavior, Agent and Workspace ownership isolation, protected-path and UNC rejection, default read-only behavior, Host A scope enforcement, explicit RO write rejection, scope upgrade effectiveness, RW operations, CAS, payload-size limits, and Move semantics.

This sign-off records the tested state. It does **not** authorize or imply deployment replacement, process restart, workspace closure, test-file cleanup, or further permission changes. The existing deployment and test scene were left intact.

## 2. Acceptance environment and baseline

| Item | Accepted value |
|---|---|
| Repository | `scanligithub/airbridge` |
| Source commit associated with accepted build | `3a8648c65fc83efa764fb22ecdddf815afa5dc2c` |
| GitHub Actions Windows EXE Build Run | [47777085308](https://github.com/scanligithub/airbridge/actions/runs/47777085308) |
| Build version | `airbridge-v2.4` |
| Artifact | `AirBridge-Windows-x64-3a8648c65fc83efa764fb22ecdddf815afa5dc2c` |
| Approved EXE SHA256 | `30e55ae767ccb0a0b57358808ad687387d40180029e593fdb4bf29a00a211128` |
| Host A / Host B binary policy | Both hosts use the same `AirBridge.exe` package |

### 2.1 Executable identity sign-off (A1)

The previously specified hash `f5929e035589793fd7acc78108a8a3262213ec7429613a301e68df4ea7e44f7f` did not match the executable measured on Host A. The user explicitly approved the official GitHub Actions artifact hash above as the effective baseline for this acceptance.

The Host A measured SHA256 matched the approved artifact SHA256. The artifact's `BUILD_INFO.txt` SHA256 also matched an independent hash calculation of the executable.

**A1 result: PASS.** This means the executable identity was verified against the user-approved official build baseline. It does not mean the superseded hash matched. The historical value is retained here for traceability and is not silently rewritten.

## 3. Acceptance matrix

| Test area | Result | Sign-off notes |
|---|---:|---|
| A1 — Host A executable identity | **PASS** | Matched user-approved official GitHub build SHA256 |
| A3 — Dual-host connection and MCP servers | **PASS** | User confirmed Host A / Host B connectivity and Antigravity / OpenCode MCP Server status |
| RO/RW Workspace basic behavior | **PASS** | Basic workspace operations verified |
| Agent / Workspace ownership isolation | **PASS** | Ownership enforcement verified |
| C1-P — Protected system paths | **PASS** | Rejection verified |
| C1-U — UNC paths | **PASS** | Rejection verified |
| C2 — OpenCode default read-only Workspace | **PASS** | Default read-only behavior verified |
| C3 — Host A Scope denial | **PASS** | Missing required scope was denied |
| C4 — Explicit RO Workspace write denial | **PASS** | Write to RO workspace rejected |
| D1 — In-place Scope upgrade | **PASS** | Updated scope took effect without replacing the token |
| D2 — RW Workspace | **PASS** | RW workspace behavior verified |
| D3 — Basic read/write and directory operations | **PASS** | Basic operations verified |
| D4 — Compare-and-swap (CAS) | **PASS** | Correct version update succeeded; stale version conflicted; state remained unchanged after conflict |
| D5-1 — Read over 40 KiB | **PASS (client layer only)** | MCP client schema rejected 40,961; request did not reach server |
| D6 — Write over 40 KiB | **PASS** | Host A rejected 40,961 decoded bytes before submission to Host B |
| D7 — Workspace Move | **PASS** | Source disappeared, destination appeared, content hash/version/size preserved |

## 4. Detailed evidence

### 4.1 Scope authorization for D7

The OpenCode Agent token was updated in place to add `fs.move`. During review, an unintended `fs.delete` scope was detected and was removed only after the user explicitly authorized its removal.

Final verified scope set:

- `runtime.read`
- `eda.versions.read`
- `request.read`
- `fs.roots.read`
- `fs.workspace.open`
- `fs.read`
- `fs.write`
- `fs.move`

The final set does **not** include `fs.delete`. The token ID remained `2a2cdf1d4e764d42a52d6da80c155821`; the token secret was not rotated, and no process restart was reported.

The stored database digest was `60fe6e07fe03c117a8b97bc8b59756af417d00adfa7e792e100f00b27e660f94`. Re-hashing that stored digest string produced `fb558bcc00163a17d760aa32534a049469bef124188f66a4e95a554d4675f325`, consistent with the previously observed secondary fingerprint. This verifies stability of the stored digest record; it is not a verification against plaintext token secret.

### 4.2 D4 — CAS evidence

Test file: `__airbridge_p2_03c_d3_test/cas_probe.txt`

| Stage | Size | SHA256 / Version |
|---|---:|---|
| Seed | 28 bytes | `5d8b4426ee9ef8aaef8544f0523238d43c8377539928031a7b854bd98323bdb2` |
| Correct-version overwrite | 34 bytes | `e9a639256881bbe0fb8dae22e5d3574d94c60666efcef162f5ed47ab5c8b0d01` |
| Stale-version overwrite | — | Rejected with `VERSION_CONFLICT` |

The stale-version attempt returned HTTP 502, `request_state=failed`, `success=false`, request ID `1b5e7fdf-4b12-4fea-9e1c-72a48db64cd0`. A subsequent Stat confirmed the updated 34-byte content and its SHA256/Version were unchanged. Stat request ID: `b98d76db-8a7b-40aa-b8bd-7350cb33741a`.

### 4.3 D5-1 — Read payload boundary

The OpenCode MCP client call requested a read length of 40,961 bytes. The client-side schema rejected it with:

```text
Expected a value less than or equal to 40960
```

No request ID or HTTP status was produced; the call did not reach the MCP server, Host A, or Host B. Therefore this result proves the **client schema limit only**, not a server-side read limit.

### 4.4 D6 — Write payload boundary

A create-mode write targeted:

```text
__airbridge_p2_03c_d3_test/write_limit_probe.txt
```

The Base64 payload decoded to 40,961 bytes (40,960 `A` bytes followed by `B`). The encoded value passed the MCP schema maximum length, then Host A rejected the decoded byte count:

```json
{
  "success": false,
  "state": "not_submitted",
  "error": {
    "code": "INVALID_ARGUMENT",
    "message": "decoded content_base64 exceeds 40960 bytes"
  }
}
```

Request ID: `6fce148b-3376-4e34-9c90-ff3f3ff8c67b`.

The result establishes Host A's 40,960-byte decoded-content limit and that this request was not submitted to Host B.

### 4.5 D7 — Move end-to-end evidence

Workspace ID:

```text
8c0d2578-ff98-4128-9fbd-604ebf009ba0
```

Source and destination:

```text
__airbridge_p2_03c_d3_test/move_source.txt
__airbridge_p2_03c_d3_test/move_target.txt
```

The source contained the UTF-8 text `AirBridge P2-03C D7 Move source probe` (37 bytes).

Before Move:
- Source Stat: exists, 37 bytes, SHA256/Version `f9158c2a773f897e808e5cdf2581b35163a4eb0ad3e94f43c9c269a83dfbc334`.
- Destination Stat: `exists=false`.

Move request ID: `ab4f7db5-b0fc-4361-934d-e5ef31da3a12`.

The Move returned HTTP 200, `request_state=completed`, `success=true`. It reported the expected source and destination paths and the same workspace ID.

After Move:
- Source Stat request `48199860-3f53-4c2d-bd3f-c1fa8425933e`: `exists=false`.
- Destination Stat request `85d0bd5b-60cf-4e4f-aa7b-555da97c6f4a`: `exists=true`, `is_dir=false`, 37 bytes.
- Destination SHA256/Version remained `f9158c2a773f897e808e5cdf2581b35163a4eb0ad3e94f43c9c269a83dfbc334`.
- Destination mtime matched the pre-Move source mtime (`1796708777.7783432`).

The source disappearance, destination appearance, and matching size/hash/version establish the Move result. The matching mtime is additional metadata-preservation evidence; by itself it is not treated as proof of the underlying filesystem implementation.

The Move was invoked once, without retry. No Delete, Write, Read, List, or additional Stat operation was used as part of the Move itself.

## 5. Test workspace and retained state

The D3/D4/D7 test directory used during acceptance was:

```text
__airbridge_p2_03c_d3_test/
```

The D7 source was moved to the destination path listed above. The acceptance session did not authorize or perform workspace closure or cleanup. The workspace and remaining test artifacts were intentionally left in place.

## 6. Operational boundaries and non-actions

The following were not part of this acceptance sign-off and were not performed as part of the final acceptance:

- No replacement or redeployment of Host A / Host B binaries.
- No Host A / Host B process restart.
- No workspace close operation.
- No test directory or artifact cleanup.
- No additional token rotation or permission changes beyond the explicitly authorized D7 scope correction.
- No repeated Host B EXE SHA256 check; both hosts were using the same executable package.

## 7. Final sign-off

**AirBridge P2-03C physical dual-host acceptance: PASS — formally completed on 2026-12-08.**

This report records the accepted test results and the approved executable identity baseline. The historical hash discrepancy is preserved transparently, D5-1 is explicitly limited to client-side schema validation, and the existing host deployment and test workspace state remain unchanged.

---

*End of report.*
