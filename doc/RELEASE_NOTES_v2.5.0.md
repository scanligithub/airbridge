# AirBridge v2.5.0 Release Notes

发布日期：2026-12-25  
对比基线：[`v2.4.0`](https://github.com/scanligithub/airbridge/releases/tag/v2.4.0)（`a71f1f31a5`）→ `v2.5.0`

> 注：Runtime Session 协议握手与 `BUILD_VERSION` 标识保持向后兼容（`airbridge-v2.4`），不影响已有双机握手与测试契约。

---

## 核心更新

### 1. MCP Gateway 一键接入与 2 栏精简界面（`28072da`）
- **移除独立 `02 · Scope 权限管理` 面板**，垂直布局精简为 2 栏：`01 · Agent 接入与凭据`、`02 · MCP 客户端接入`。
- **一键 `Provision（Shell + EDA 执行）`**：签发 90 天 **11 项 Scope** 凭据（不含 `api.admin`、`*`、`fs.delete_recursive`），写入 Windows Credential Manager 并双端回读校验；成功后自动开启本机 MCP Gateway 与该 Agent、原子写入 `gateway.json` 并同步已安装的内置 Adapter。
- **存量低权限 Token 平滑升级**：仅在检测到旧版低权限 Token 时，于 `01` 动态显示 `升级为 Shell + EDA 执行` 按钮，原地更新不轮换 Secret、无需重启 MCP STDIO。
- **`eda.execute` 双开关保护不变**：仍受 `AIRBRIDGE_ALLOW_EDA_EXECUTE` / `AIRBRIDGE_ENABLE_EDA_EXECUTE`（默认关闭）约束；Shell 与 Workspace 可直接生效。
- 保留 `tools/airbridge_agent_admin.py` 的 `update-scopes` CLI 能力。

### 2. Artifact-RFS 零配置透明快传与无损 zlib 压缩（`107aa5c`、`a4f93ba`、`fac10b8`、`f317637`）
- 新增 `artifact_download.py`、`POST /api/v1/artifacts/download`（HTTP `202` + `GET /api/v1/requests/{id}` 轮询）及 MCP 工具 `airbridge_artifact_download`。
- **零配置透明分流**：
  - `< 100 KiB` 自动走分块 `workspace_read`（含 HTTP `429 AGENT_RATE_LIMITED` 自动退避与 SHA-256 校验）；
  - `≥ 100 KiB` 自动走 `airbridge_artifact_download`（默认目录 `~/Downloads/AirBridgeDownloads`，接受 `fs.read` 或 `artifact.download`，无需手工修改 HKLM 注册表或额外授权 Scope）。
- **向后兼容可选 zlib 压缩**：`FILE_PULL_REQ` 携带 `accept_compression: "zlib"`；Host B 仅对 `≥ 16 KiB` 且压缩收益 `> 5%` 的文件启用 `zlib`（实测矢量原理图 PDF `4,118,694 B` → `707,484 B`，**17.2%**），接收端具备流式解压、解压炸弹防护、流式 SHA-256 校验与异常临时文件清理。
- 修复 `validate_relative_path(..., allow_root=False)` 返回元组、`RequestTracker.complete(request_id, result)` 签名及 `AIRBRIDGE_UNAVAILABLE` 自动回退。

### 3. OrCAD Capture Skill 端到端闭环与原生 `--pages`（`03b0935`–`05ed477`）
- 迁入开源 Ghostscript PDF 导出（`Ghostscript PDF` + `gswin64c.exe`，不使用 `MS Publisher Color Printer`），移除废弃 `skill/orcad-pdf-export/`（#77）。
- 新增一键 CLI `skill/orcad-capture/scripts/export_pdf_cli.py`：
  - 自动从当前用户 MCP 配置解析 `AirBridge.exe` 路径（`471cf68`）；
  - 启动前本地/远端重名快速失败防护（`a67b247`）；
  - 可选 `--close-existing` 优雅 `WM_CLOSE` 关闭残留 Capture（绝不强杀，`0530473`）；
  - 新增原生 **`--pages "<N|N-M>"`** Ghostscript 切页参数（`f0dfc27`）；
  - 修复大写 `OperationStatus` 枚举比对、按文件体积缩放快传超时（`e75bfd8`）与 `PulledFileResult` 属性读取（`05ed477`）。
- 完善 `skill/transport/` `RFSProvider` 与 `skill/orcad-capture/scripts/transport_client.py` 零接触适配器（#73、#74）。

### 4. OpenCode MCP 协议兼容（`93ff43e`）
- `OpenCodeAdapter` 在安装、更新与旧配置迁移时自动写入 `"protocol": "2026-07-28"`。

---

## 实机验收性能基线（Host A / Host B）

测试环境：Cadence SPB 17.2（`17.2-2016` / Tcl `8.6.0`）、Ghostscript `gswin64c.exe` 9.50、`COM3 @ 115200`、测试工程 `yt9218m_official_sch.opj`（9 页）。

| 场景 | 客户端 | 文件体积 | 自动选路通道 | 传输耗时 | 总耗时 |
| --- | --- | --- | --- | --- | --- |
| 第 4 页（`--pages 4`） | Antigravity | `96,450 B`（`< 100 KiB`） | `workspace_read`（3 分片） | 数秒 | **`1分28秒`** |
| 第 3 页（`--pages 3`） | OpenCode | `81,707 B`（`< 100 KiB`） | `workspace_read`（2 分片） | 数秒 | **`1分50秒`** |
| 全量 9 页 | Antigravity | `4,118,694 B`（`≥ 100 KiB`） | Artifact-RFS **zlib** | **`61.891s`** | **`2分23秒`** |
| 全量 9 页（连续 2 次） | OpenCode | `4,118,694 B`（`≥ 100 KiB`） | Artifact-RFS **zlib** | **`62.032s`** | **`2分42秒` / `2分57秒`** |

> 相比早期优化前基线（`18m+`），全量 9 页端到端耗时已稳定降至 **2 分半左右**，零 `429 AGENT_RATE_LIMITED`、零手工配置、零残留 Capture 进程。

---

## 升级说明

1. **Host A 与 Host B 均需替换为 `v2.5.0` 的 `AirBridge.exe`**（Host A 含一键 Provision 与 zlib 解压，Host B 含安全 `FILE_PULL_REQ` 与 zlib 压缩）。
2. 在 Host A 的 `MCP Gateway` 标签页点击一次 Adapter `安装 / 更新`，使客户端配置指向新版 `AirBridge.exe`。
3. 同步 `skill/airbridge`、`skill/orcad-capture`、`skill/transport` 至本机对应 Skills 目录（如 Antigravity / OpenCode）。
