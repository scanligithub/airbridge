# AirBridge Skills & Generic Transport

本目录按 **`ADR-006`**、**`ADR-013`**（本机 STDIO-only + 零接触凭据）与 **`ADR-014`**（独立 EDA Skills 与通用传输解耦）组织。

## 目录总览

| 模块 | 路径 | 定位 | 状态 |
| --- | --- | --- | --- |
| **airbridge** | `skill/airbridge/` | 极薄的 **MCP Gateway v2.4** 通用操作手册 Skill（无 Token / 无 EDA 业务） | **现行推荐** |
| **transport** | `skill/transport/` | 领域无关的 `TransportProvider` 契约、`FakeProvider` 与 `AirBridgeProvider`（含标准 `RFSProvider` → `airbridge_workspace_*` 映射） | **现行底座** |
| **orcad-capture** | `skill/orcad-capture/` | OrCAD Capture 自主生命周期、Tcl Bridge、Dbo 查询、受控退出（M3.2.1–M3.2.6）与零接触 PDF 导出 | **现行推荐**（兼容 `TransportClientAdapter`） |
| **orcad-pdf-export** | `skill/orcad-pdf-export/` | 旧版 OrCAD 原理图导出 Skill（仍调用 `/api/v1/eda/execute`） | 已迁入 `orcad-capture`（保留仅作历史参考） |

## 推荐四层解耦架构（`ADR-014`）

1. **简单交互**：LLM 依据 `skill/airbridge/SKILL.md` 直接调用 MCP 工具（`airbridge_workspace_*` / `airbridge_rfs_*` / `airbridge_shell_execute` / `airbridge_request_status`）。
2. **复杂确定性工作流**：写在独立领域 Skill 的 `scripts/` 中，仅依赖 `skill/transport/` 的 `TransportProvider` / `RFSProvider` 契约：
   - 实机运行注入 `AirBridgeProvider`（内部经 `AirBridge.exe mcp stdio` 读取 Windows Credential Manager，**零接触 Secret**）。
   - 离线 CI / 单测注入 `FakeProvider`。
3. **硬约束**：
   - Skill **不得** `import` AirBridge 内部模块或读取内部数据库 / Credential Manager。
   - Skill **不得** 依赖 `/api/v1/eda/*` 或 Legacy `/api/v1/fs/*`。
   - 不同专业产品 Skill 之间**不得**产生运行时安装强依赖。

## 安装

将所需的 Skill 文件夹（如 `skill/airbridge/`）复制到对应 Agent Host 的 Skills 目录，并确保已在 Host A `AirBridge.exe` GUI（Tab 5 `MCP Gateway`）完成该 Agent 的 Provision、启用与 Adapter/STDIO 接入。
