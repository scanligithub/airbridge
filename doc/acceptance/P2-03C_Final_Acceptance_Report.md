# AirBridge P2-03C Final Acceptance Report

> **Acceptance status: PASS — formally completed**  
> **Acceptance window:** 2026-12-08 to 2026-12-10  
> **Repository:** [scanligithub/airbridge](https://github.com/scanligithub/airbridge)  
> **Supersedes staged status of:** `P2-03C_Staged_Acceptance_Report.md`（archived at tag [`v2.4.0`](https://github.com/scanligithub/airbridge/blob/v2.4.0/doc/acceptance/P2-03C_Staged_Acceptance_Report.md)）  
> **Acceptance plan reference:** `doc/P2-03C_实体双机最终验收测试方案.md`（archived at tag [`v2.4.0`](https://github.com/scanligithub/airbridge/blob/v2.4.0/doc/P2-03C_%E5%AE%9E%E4%BD%93%E5%8F%8C%E6%9C%BA%E6%9C%80%E7%BB%88%E9%AA%8C%E6%94%B6%E6%B5%8B%E8%AF%95%E6%96%B9%E6%A1%88.md)）

---

## 1. Executive Summary

Full physical dual-host (**Host A ↔ Host B**) acceptance for **P2-03C (Agent-Selected Remote Workspace & RFS Write API)** is **PASS — formally completed**.

All remaining stages that were `NOT RUN` in the earlier staged archive (`F1–F3`, `G1–G3` including Host A HTTP `http_api.py` 40 KiB limits, `H1-4` retained-file verification, Host B restart lifecycle boundary, temporary-credential revocation, test artifact cleanup, and `H3` graceful shutdown) have now been executed and independently verified against Host A audit records, raw JSONL logs, Host A/B GUI observations, and post-shutdown OS process/port checks.

---

## 2. Environment and Binary Baseline

| Item | Accepted Value |
|---|---|
| Repository | `scanligithub/airbridge` |
| Docs/Source Baseline at Completion | `main@f8b0db1304bf8815b134edf542e52104a2290f51` (all Python source files identical to Build Run `47777085308` at `3a8648c65fc83efa764fb22ecdddf815afa5dc2c`) |
| GitHub Actions Windows EXE Build Run | [47777085308](https://github.com/scanligithub/airbridge/actions/runs/47777085308) |
| Artifact | `AirBridge-Windows-x64-3a8648c65fc83efa764fb22ecdddf815afa5dc2c` (`airbridge-v2.4`) |
| Approved EXE SHA-256 | `30e55ae767ccb0a0b57358808ad687387d40180029e593fdb4bf29a00a211128` |
| Host A / Host B Binary Policy | Same `AirBridge.exe` package deployed on both hosts (`A2` Host B re-hash skipped by explicit user approval) |

---

## 3. Full Acceptance Matrix

| Stage / Area | Scope Covered | Result | Key Verification Basis |
|---|---|---:|---|
| **A1 / A3** | Host A EXE identity, dual-host serial & MCP servers | **PASS** | Verified in `P2-03C_Staged_Acceptance_Report.md` |
| **A2** | Repeated Host B EXE SHA-256 check | **SKIPPED (user-approved)** | Same binary package on Host A & Host B |
| **B / E1** | Agent identity, Gateway policy, cross-Agent `404` isolation | **PASS** | Host A audit `1071` (`admitted`) → `1072` (`denied`, `404`, `WORKSPACE_NOT_OWNED_OR_INACTIVE`, `1 ms`) before serial forwarding |
| **C1–C4** | Protected path `C:\Windows`, UNC path, default `ro`, Host A `403`, Host B `ro` denial | **PASS** | `WORKSPACE_PATH_PROTECTED` (`req_id=1400820883`), `WORKSPACE_PATH_INVALID` (`req_id=1401382895`), Host B `ROOT_OPERATION_DENIED` |
| **D1–D4, D7** | In-place scope upgrade, `rw` ops, CAS conflict, Move | **PASS** | Archived in `P2-03C_Staged_Acceptance_Report.md` |
| **D5-1 / D6 (MCP)** | MCP tool Pydantic `le=40960` & Gateway `service.py` local checks | **PASS** | Archived in `P2-03C_Staged_Acceptance_Report.md` |
| **F1** | Non-recursive `workspace_delete` (`recursive=False`) | **PASS** | Non-empty dir denied (`502`, `audit_id=1262`); files then empty dir deleted (`audit_id=1273–1290`) |
| **F2 / F3** | `workspace_close`, same-`request_id` cached replay without reactivation, post-close `404` | **PASS** | Cached `open` `200` in `1 ms` (`audit_id=1296`); new-UUID `stat` returned `404` (`audit_id=1298`) |
| **G1 / G2** | Unauth `401`, missing-scope `403`, legacy RFS bypass `400`, owner RW/403/Close | **PASS** | `g-probe-20261209T021032Z.jsonl` (`4/4`), `g2-probe-20261209T021818Z.jsonl` (`6/6`), `g2-close-20261209T045043Z.jsonl` |
| **G3 (HTTP 40 KiB)** | Direct Host A `http_api.py` `40960` R/W, `40961` rejections & `404` untracked IDs | **PASS (9/9)** | `g-probe-20261209T061801Z.jsonl`, Host A audit `1414–1429` |
| **H1-4** | Integrity of retained G2 & G3 files pulled via `AirBridge.exe` GUI | **PASS** | Pulled to Host A `received_files/`, SHA-256 matched `4cd519f2...` and `23f7ad47...` |
| **Host B Restart** | In-memory `WorkspaceRegistry` reset on Host B reboot & recovery | **PASS** | Pre-restart `ACTIVE / 1` → reboot → `IDLE / 0`, stale ID `502 WORKSPACE_NOT_FOUND`, new open/stat/close `200` |
| **H1–H3** | Temp credential revocation, cleanup, daily scope check & graceful shutdown | **PASS** | `e2e-http-check` revoked (`audit_id=1476`), test dirs/files deleted, Host A GUI exited & `127.0.0.1:8888` released |

---

## 4. Detailed Evidence for Stages 1–4 (2026-12-08 to 2026-12-10)

### 4.1 Stage 1 — `F1` Non-Recursive Delete (2026-12-08)

Executed by Agent `opencode` against active Workspace `8c0d2578-ff98-4128-9fbd-604ebf009ba0`:

1. **Non-empty directory delete rejection**: `POST /api/v1/workspace/delete` on the non-empty test directory (`request_id=54f5625e-c348-4f3f-af4e-8e1c93bb15b0`, `audit_id=1261–1262`) returned HTTP `502` (`191 ms`), confirming Host B `recursive=False` enforcement.
2. **Ordered file and empty-directory deletion**: Individual test files and subsequently the empty directory were deleted (`audit_id=1273–1288`, HTTP `200`; `workspace_delete` request IDs `1a9e25e4-fddc-4673-aa7d-226ecc2a6fb4`, `7207b947-6867-43ef-bd37-0bcd13286c88`, `9ebb235c-4789-4f01-bbce-ad86c6c404d3`, `2ee5d719-213d-402b-8d8c-9a1f96f43b26`), verified with `stat`/`list` and closed (`request_id=dff6606a-598f-44db-b71d-6ea517348bd7`, `audit_id=1289–1290`, HTTP `200`).

### 4.2 Stage 2 — `F2 / F3` Close, Replay Cache, and Post-Close Isolation (2026-12-08)

Executed by Agent `opencode` on dedicated Workspace `c28a9a27-b04a-411d-9b49-e89c63f2d3b4`:

| Step | Action | `request_id` | Audit ID | HTTP / Result |
|---|---|---|---|---|
| Initial Open | `POST /api/v1/workspace/open` | `7ddee5a6-8fba-4335-86ff-83adf9e21fff` | `1291–1292` | `200` (`193 ms`), `status='active'` |
| Close | `POST /api/v1/workspace/close` | `e5d58999-e459-42b5-82d3-a2e0a9b8e7a5` | `1293–1294` | `200` (`182 ms`), `status='closed'` |
| Same-ID Open Replay (`F2`) | `POST /api/v1/workspace/open` | `7ddee5a6-8fba-4335-86ff-83adf9e21fff` | `1295–1296` | `200` (`1 ms`, `RequestTracker` cache hit; DB `status` remained `'closed'`) |
| Post-Close Stat (`F2 / F3`) | `POST /api/v1/workspace/stat` | `1cb32706-cb9b-4f19-93fc-26a47853d549` | `1297–1298` | `404` (`1 ms`, `WORKSPACE_NOT_OWNED_OR_INACTIVE`) |

### 4.3 Stage 3 — `G1 / G2 / G3` Direct Host A HTTP & 40 KiB Limits (2026-12-09)

Executed directly against `http://127.0.0.1:8888` using temporary test Agent `e2e-http-check` without exposing secrets in logs or reports.

- **G1 Auth & Legacy RFS Bypass** (`g-probe-20261209T021032Z.jsonl`, SHA-256 `6F86AE9B3BAD7508ABC0B7C27BBBE5DBAFE5FD2085794048EB8C6487B880885C`, `4/4 PASS`):
  - `POST /api/v1/fs/exec` with missing or unknown Bearer token → `401 INVALID_AGENT_TOKEN` (`G1.1`, `G1.2`).
  - `POST /api/v1/fs/ls` unauthenticated → `401 INVALID_AGENT_TOKEN` (`G1.3a`).
  - `POST /api/v1/fs/ls` with `{"action":"rfs","rfs_action":"workspace_open"}` → `400 LEGACY_RFS_ROUTE_DISABLED`, `request_state="not_submitted"` (`G1.3b`).
- **G2 Scope Denial & RW Lifecycle** (`g2-probe-20261209T021818Z.jsonl`, SHA-256 `77039FBBE6D10949D50ACA429575183F9097FA146B45E3BD089FDDED0517D2FE`, `6/6 PASS` + Phase B):
  - Missing-scope denials (`403 AGENT_SCOPE_DENIED`) verified for `fs.move`, `fs.delete`, `filesystem.write`, `shell.execute`, `eda.execute`, and `api.admin`.
  - RW Workspace `f0253d5f-477f-4fb8-bf68-a9df1885cbbc`: 35-byte probe write/read verified (`SHA-256 = 4cd519f28c7b8326f413219d4372cbdaaf241012e1038cd525efbf6ff838141b`), `move`/`delete` denied (`403`), and single owner Close (`request_id=11fe1b1d-9475-415b-a868-3aa09b59590c`, `req_id=1495513848`, `audit_id=1402–1403`, JSONL SHA-256 `ACBEAF4C6806A376C0F6B719750C4FDD17EEFB08E9168F573EF359E6E3FFDB9F`) transitioned `agent_workspaces.status='closed'`.
- **G3 Direct `http_api.py` 40 KiB Limits** (`g-probe-20261209T061801Z.jsonl`, SHA-256 `AD062B3A2BE2E6897276B2E17D264E06981DFDB6CB9EE8EE90A0AB4556CA0EC3`, `9/9 PASS`, `audit_id=1414–1429`, `workspace_id=07f20266-945d-4a75-817f-4eb2bf58562d`):
  - `G3.1 / G3.2`: Write & Read exact `40960` bytes → HTTP `200`, `size=40960`, `bytes_read=40960`, SHA-256 `23f7ad475a99c4f80d1d987d20bc1ed1d0457b7c2a5c17e512cb3562bf71af9a`.
  - `G3.3`: Write `40961` decoded bytes (`request_id=ae7c6527-fbf0-4f29-b1e3-77656f57785c`) → HTTP `400`, `request_state="not_submitted"`, `error.code="WORKSPACE_WRITE_LIMIT"`.
  - `G3.4`: Read `length=40961` (`request_id=c624c4f1-9076-4f2b-9abc-cefe8477ea35`) → HTTP `400`, `request_state="not_submitted"`, `error.code="WORKSPACE_READ_LIMIT"`.
  - `G3.5`: `stat` on rejected write filename → HTTP `200`, `exists=false` (`req_id=1500752770`).
  - `G3.6`: `GET /api/v1/requests/{id}` for both rejected IDs → HTTP `404`, `state="not_found"` (`audit_id=1426–1427`).
  - `G3.9`: `close` (`request_id=c5d3d570-83e3-40cd-8d61-12b741625f36`) → HTTP `200`, `closed=true`.

### 4.4 Stage 4 — `H1-4`, Host B Restart Boundary, and `H1–H3` Shutdown (2026-12-09 to 2026-12-10)

1. **`H1-4` Retained File Integrity Verification (2026-12-09)**:
   - Retained G2 (`35` bytes) and G3 (`40960` bytes) probe files were pulled strictly through `AirBridge.exe` GUI (`pull_file_async`) to Host A `received_files/` and independently hashed:
     - `__airbridge_p2_03c_g2_write_probe.txt`: `35 bytes`, SHA-256 `4cd519f28c7b8326f413219d4372cbdaaf241012e1038cd525efbf6ff838141b` (exact match).
     - `p2-03c-g3-20261209T-g3exec-write-40960.bin`: `40960 bytes`, SHA-256 `23f7ad475a99c4f80d1d987d20bc1ed1d0457b7c2a5c17e512cb3562bf71af9a` (exact match).
2. **Host B Restart Lifecycle Boundary (2026-12-10, Agent `workspace-ro-test`)**:
   - *TTL policy note*: Default `WORKSPACE_IDLE_TTL_SECONDS = 8 * 60 * 60` (`rfs_engine.py`) is covered by automated unit tests rather than idling physical machines for 8 hours.
   - Pre-restart: `workspace_open` (`8b4d2e1a-5c7f-4a3b-9e1d-2f6a8c4e0b11`, `req_id=1584996961`, `audit_id=1462–1463`) → `200`, `workspace_id=76f607b4-304f-4044-95ce-bb18d30ac1a0`; `stat` (`a1c3e5f7-9b2d-4d4f-8a6c-1e3f5b7d9a02`, `req_id=1585003528`) → `200`; Host B Tab 5 refreshed to `ACTIVE / 1`.
   - Restarted **Host B only** (Host A remained running). After reconnect, Host B Tab 5 refreshed to `IDLE / 0`.
   - Post-restart stale-ID checks: `workspace_stat` (`c3d4e5f6-1a2b-4c3d-8e9f-0a1b2c3d4e5f`, `req_id=1585211439`, `audit_id=1466–1467`) and `workspace_close` (`d4e5f6a7-2b3c-4d4e-9f0a-1b2c3d4e5f60`, `req_id=1585217063`, `audit_id=1468–1469`) both returned HTTP `502` / `WORKSPACE_NOT_FOUND` (confirming Host B's in-memory registry does not restore old handles; Host A retains the stale ownership row harmlessly while Host B rejects access).
   - Post-restart recovery: fresh `workspace_open` (`e5f6a7b8-3c4d-4e5f-8a0b-1c2d3e4f5a61`, `req_id=1585224427`) → `200`, `workspace_id=acbc0225-bc8b-4cdc-a492-fe39904b7724`; `stat` (`f6a7b8c9-4d5e-4f6a-9b1c-2d3e4f5a6b72`, `req_id=1585231906`) → `200`; `close` (`07b8c9d0-5e6f-4a7b-8c2d-3e4f5a6b7c83`, `req_id=1585237448`) → `200`, `closed=true`; Host B Tab 5 returned to `IDLE / 0`.
3. **Stage H Cleanup, Credential Revocation, Daily Scopes & Graceful Shutdown (2026-12-10)**:
   - Temporary Agent `e2e-http-check` revoked via Host A Tab 5 GUI (`audit_id=1476`, `AGENT_CREDENTIALS_REVOKED`, `enabled=0`, `gateway.json` `"e2e-http-check": {"enabled": false}`, Windows Credential Manager entry removed).
   - Daily Agents verified intact and user-confirmed: `antigravity` and `opencode` retain the 11-scope `Shell + EDA 执行` profile; `workspace-ro-test` retains `fs.workspace.open`, `fs.read`, `fs.write`.
   - Host B temporary test files/directories and Host A `received_files/` downloaded copies deleted and confirmed absent.
   - Graceful shutdown verified: Host B and Host A `AirBridge.exe` desktop GUI processes exited cleanly (Host A `PID 2792` / `20652` gone from `tasklist`; TCP `127.0.0.1:8888` released with empty `Get-NetTCPConnection` / `netstat` and `CLOSED` socket probe).

---

## 5. Final Sign-Off

**AirBridge P2-03C physical dual-host final acceptance: PASS — formally completed on 2026-12-10.**

All functional, security-isolation, payload-boundary, lifecycle-replay, restart-boundary, cleanup, and graceful-shutdown requirements in the acceptance test plan are complete, with temporary test artifacts and credentials cleaned up and Host A/B binaries exited cleanly.
