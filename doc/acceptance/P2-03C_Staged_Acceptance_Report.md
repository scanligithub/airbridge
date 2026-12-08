# AirBridge P2-03C Staged Acceptance Report

> **Acceptance status: STAGED — all executed items passed; full final acceptance is not complete**  
> **Acceptance date:** 2026-12-08  
> **Repository:** [scanligithub/airbridge](https://github.com/scanligithub/airbridge)  
> **Document status:** Consolidated acceptance record based on the test results and raw tool outputs supplied during the acceptance session.

## 1. Executive summary

The P2-03C physical Host A / Host B acceptance has completed the executed stages recorded in this report. Every executed test item listed below passed.

This is a **staged acceptance record**, not a full final-acceptance sign-off. The executed coverage includes A1, A3, RO/RW Workspace behavior, Agent and Workspace ownership isolation, C1-P/C1-U, C2–C4, D1–D4, D5-1, D6, and D7. The remaining required test-plan items F1–F3, G, and H were not executed and remain outstanding. Accordingly, the full P2-03C final acceptance is **not complete**.

A2 (separate Host B EXE SHA256 measurement) was skipped as explicitly confirmed by the user: Host A and Host B use the same `AirBridge.exe` deployment package, so repeating the hash measurement on Host B is not required for this acceptance. This is a documented user-approved exclusion, not a blocking gap.

This report records the tested state. It does **not** authorize or imply deployment replacement, process restart, workspace closure, test-file cleanup, or further permission changes. The existing deployment and test scene were left intact.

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
| A2 — Host B executable identity | **SKIPPED — user-approved** | Host A and Host B use the same `AirBridge.exe` deployment package; no duplicate Host B SHA256 measurement was requested or performed; not a blocking gap |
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
| D5-1 — Read over 40 KiB | **PASS (MCP client schema layer only)** | Pydantic MCP tool schema (`le=40960`) rejected 40,961; request did not reach the MCP server, Host A, or Host B |
| D6 — Write over 40 KiB | **PASS (MCP Gateway local validation layer only)** | `mcp_gateway/airbridge_mcp_gateway/service.py` rejected the decoded 40,961-byte payload before issuing an HTTP request to Host A |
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

The final set does **not** include `fs.delete`. The existing token was retained, its secret was not rotated, and no process restart was reported.

For security, this public repository report intentionally omits the Agent token identifier and credential-digest fingerprints. The acceptance-session record contains the detailed administrative verification.

### 4.2 D4 — CAS evidence

Test file: `__airbridge_p2_03c_d3_test/cas_probe.txt`

| Stage | Size | SHA256 / Version |
|---|---:|---|
| Seed | 28 bytes | `5d8b4426ee9ef8aaef8544f0523238d43c8377539928031a7b854bd98323bdb2` |
| Correct-version overwrite | 34 bytes | `e9a639256881bbe0fb8dae22e5d3574d94c60666efcef162f5ed47ab5c8b0d01` |
| Stale-version overwrite | — | Rejected with `VERSION_CONFLICT` |

The stale-version attempt returned HTTP 502, `request_state=failed`, `success=false`, request ID `1b5e7fdf-4b12-4fea-9e1c-72a48db64cd0`. A subsequent Stat confirmed the updated 34-byte content and its SHA256/Version were unchanged. Stat request ID: `b98d76db-8a7b-40aa-b8bd-7350cb33741a`.

### 4.3 D5-1 — Read payload boundary

The OpenCode MCP client call requested a read length of 40,961 bytes. The Pydantic tool schema constraint (`le=40960`) rejected it locally with:

```text
Expected a value less than or equal to 40960
```

No service-side request record or HTTP status was produced; the call did not reach the MCP server, Host A, or Host B. This proves the **MCP client schema limit only**, not a Gateway or Host A read limit.

### 4.4 D6 — Write payload boundary

A create-mode write targeted:

```text
__airbridge_p2_03c_d3_test/write_limit_probe.txt
```

The Base64 payload decoded to 40,961 bytes (40,960 `A` bytes followed by `B`). The encoded value passed the MCP schema maximum length, then the MCP Gateway's local validation in `mcp_gateway/airbridge_mcp_gateway/service.py` rejected the decoded byte count before sending an HTTP request to Host A:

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

Client-supplied request_id argument: `6fce148b-3376-4e34-9c90-ff3f3ff8c67b`. This value was supplied as an input argument; the local rejection response did not include an HTTP status or establish a Host A/Host B service-side request record. It must not be interpreted as evidence that either host processed the request.

The result establishes the MCP Gateway `service.py` local decoded-content limit of 40,960 bytes and that the request was rejected before reaching Host A. It does **not** demonstrate Host A `http_api.py`'s `WORKSPACE_WRITE_LIMIT` behavior.

### 4.5 D7 — Move end-to-end evidence

The tested Workspace ID and paths are retained in the private acceptance-session record. This public report records the operation and its evidence without publishing the workspace identifier.

The source contained the UTF-8 text `AirBridge P2-03C D7 Move source probe` (37 bytes).

Before Move:
- Source Stat: exists, 37 bytes, SHA256/Version `f9158c2a773f897e808e5cdf2581b35163a4eb0ad3e94f43c9c269a83dfbc334`.
- Destination Stat: `exists=false`.

The Move returned HTTP 200, `request_state=completed`, `success=true`. It reported the expected source and destination paths and the same workspace.

After Move:
- Source Stat: `exists=false`.
- Destination Stat: `exists=true`, `is_dir=false`, 37 bytes.
- Destination SHA256/Version remained `f9158c2a773f897e808e5cdf2581b35163a4eb0ad3e94f43c9c269a83dfbc334`.
- Destination mtime matched the pre-Move source mtime.

The source disappearance, destination appearance, and matching size/hash/version establish the Move result. The matching mtime is additional metadata-preservation evidence; by itself it is not treated as proof of the underlying filesystem implementation.

The Move was invoked once, without retry. No Delete, Write, Read, List, or additional Stat operation was used as part of the Move itself.

### 4.6 Scope of payload-boundary coverage

Both D5-1 and D6 were rejected in local MCP client/Gateway validation layers: D5-1 by the MCP tool's Pydantic schema (`le=40960`), and D6 by the Gateway's local decoded-byte validation in `service.py`. This staged acceptance did **not** directly exercise Host A `http_api.py`'s `WORKSPACE_READ_LIMIT` or `WORKSPACE_WRITE_LIMIT` paths. No claim is made that those Host A HTTP-layer limits passed an end-to-end or direct HTTP test.

## 5. Test workspace and retained state

The D3/D4/D7 test directory and remaining artifact paths are retained in the private acceptance-session record. The D7 source was moved to its destination path. The acceptance session did not authorize or perform workspace closure or cleanup. The workspace and remaining test artifacts were intentionally left in place.

## 6. Remaining unexecuted final-acceptance stages

The following items from the repository's full P2-03C physical dual-host final-acceptance plan were not executed in this staged acceptance and remain outstanding:

- **F1–F3:** Delete behavior and Workspace close/replay lifecycle checks, including non-recursive Delete, replaying `open` with the same `request_id` after `close` without reactivation, and access with a new `request_id` after close returning `404`.
- **G:** Legacy HTTP `/api/v1/fs/exec` route bypass checks for the expected `401` / `403` / `400 LEGACY_RFS_ROUTE_DISABLED` outcomes.
- **H:** Final test-directory/artifact cleanup, Workspace closure, Host B Tab 5 manual refresh confirming `IDLE / 0`, and graceful shutdown.

These items are **NOT RUN**, not failed and not passed. The workspace and test artifacts were intentionally retained. No cleanup, Workspace close, Host B Tab 5 refresh, or graceful shutdown was performed. Any future execution requires separate authorization and must respect the retained-scene boundary.

## 7. Operational boundaries and non-actions

The following were not part of this acceptance sign-off and were not performed as part of the final acceptance:

- No replacement or redeployment of Host A / Host B binaries.
- No Host A / Host B process restart.
- No workspace close operation.
- No test directory or artifact cleanup.
- No additional token rotation or permission changes beyond the explicitly authorized D7 scope correction.
- No repeated Host B EXE SHA256 check; both hosts were using the same executable package.

## 8. Staged sign-off

**AirBridge P2-03C staged physical dual-host acceptance: PASS for all executed items; full final acceptance NOT COMPLETE.**

This report records the accepted results for the executed stages and the user-approved executable identity baseline. A2 was skipped by explicit user decision because both hosts use the same `AirBridge.exe` package. D5-1 and D6 are explicitly limited to their respective local MCP client/Gateway validation layers; Host A HTTP read/write limit paths were not directly tested. F1–F3, G, and H remain unexecuted. The existing host deployment and test workspace state remain unchanged.

---

*End of report.*
