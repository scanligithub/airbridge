# AirBridge 文档索引

当前发布基线：[`v2.5.0`](https://github.com/scanligithub/airbridge/releases/tag/v2.5.0)（[发布说明](RELEASE_NOTES_v2.5.0.md)）。

> 本目录只保留**当前有效规范、核心架构决策（ADR）、里程碑验收报告与必要参考资料**。早期 `v0.1/v0.2` 草稿、已取消的 HTTPS/OAuth（G-01）方案、已被取代的旧过程文档及一次性 Runbook 已在 `v2.4.0` 之后清理（仍可在 [`v2.4.0` Tag](https://github.com/scanligithub/airbridge/tree/v2.4.0/doc) 历史快照中完整查阅）。

---

## 一、核心架构与协议基线

| 文档 | 说明 |
| --- | --- |
| [AirBridge 通用架构建设方案与实施计划 v1.0](AirBridge_通用架构建设方案与实施计划_v1.0.md) | 六阶段总体路线图、Core / Transport / Agent Host 边界与分层验收 |
| [AirBridge 通用 Runtime Session 架构设计](AirBridge_Runtime_Session_架构设计_v1.0.md) | Runtime Session 通信模型与状态同步 |
| [AirBridge Runtime Session Protocol v1](AirBridge_Session_Protocol_v1.0.md) | 握手、请求关联与能力协商协议 |
| [AirBridge 职责边界与 Skill 集成规范 v1.0](AirBridge_职责边界与Skill集成规范_v1.0.md) | Core 与 Agent Skill 的职责边界 |
| [AirBridge 代码边界审计与渐进迁移计划 v1.0](AirBridge_代码边界审计与渐进迁移计划_v1.0.md) | 模块边界审计与拆包路线 |
| [Runtime Adapter / Profile 接口设计 v1.0](Runtime_Adapter_Profile_v1.0.md) | 通用 Runtime Adapter 与 Profile 契约 |
| [AirBridge Process Supervisor 设计与验收 v1.0](Process_Supervisor_v1.0.md) | 受控进程监控与生命周期管理 |
| [AirBridge M2-1：Graceful Shutdown 设计方案](AirBridge_M2-1_Graceful_Shutdown_Design_v1.0.md) | 非阻塞优雅停机协调器设计 |
| [AirBridge P1-05：职责边界与恢复矩阵 v1.0](AirBridge_P1-05_RequestTracker_RequestBroker_ShellEngine_职责边界与恢复矩阵_v1.0.md) | RequestTracker / RequestBroker / ShellEngine 恢复语义 |
| [AirBridge Phase 2 P2-01：Transport v1.1、RFS 与 Artifact-RFS 架构设计 v0.1](AirBridge_Phase2_P2-01_Transport_v1.1_RFS_Artifact-RFS_架构设计_v0.1.md) | Phase 2 通用传输与 RFS 架构基线 |
| [P2-03A：Host B Root Registry 与 Windows 安全路径 v0.1](AirBridge_Phase2_P2-03A_Host_B_RFS_Path_Security_v0.1.md) | Host B RFS 路径校验与 DACL 防护 |
| [P2-03B：Host A Artifact Staging 与 RFS Gateway v0.1](AirBridge_Phase2_P2-03B_Host_A_Staging_and_RFS_Gateway_v0.1.md) | Host A Staging 与 RFS HTTP/MCP 接入设计 |
| [AirBridge 当前架构现状报告（2026-11-27）](AirBridge_当前架构现状报告_20261127.md) | 历史架构快照（阶段性参考） |
| [AirBridge 通用架构差距与风险清单（2026-11-27）](AirBridge_通用架构差距与风险清单_20261127.md) | 后续待核销 GAP 与风险跟踪清单 |

---

## 二、架构决策记录（ADR）

> 已废除的 HTTPS / OAuth 方案（`ADR-007`、`ADR-010`）已归档至 [`v2.4.0` Tag](https://github.com/scanligithub/airbridge/tree/v2.4.0/doc)，本机 MCP 权威规范以 **`ADR-013`**（STDIO-only）为准。

| ADR | 标题 |
| --- | --- |
| [ADR-006](ADR-006_Skill自主掌握专业软件生命周期.md) | 专业软件生命周期由 Agent Skill 自主掌握 |
| [ADR-008](ADR-008_M2.5_统一EXE_Gateway_Worker进程模型.md) | 统一 `AirBridge.exe` 的 Gateway Worker 进程模型 |
| [ADR-009](ADR-009_M2.5_Antigravity与OpenCode配置适配规范.md) | Antigravity / OpenCode MCP 配置适配规范 |
| [ADR-011](ADR-011_RuntimeSession_Gateway_State_Extension.md) | Runtime Session Gateway 状态扩展与旧版兼容 |
| [ADR-012](ADR-012_M2.5_Agent扩展与MCP_Client_Adapter注册机制.md) | Agent 扩展与 MCP Client Adapter 注册机制 |
| [ADR-013](ADR-013_M2.5_Stdio本机MCP接入与客户端托管生命周期.md) | **M2.5 STDIO 本机 MCP 接入与客户端托管生命周期（现行权威规范）** |
| [ADR-014](ADR-014_独立EDA_Skills与通用传输解耦架构.md) | 独立 EDA Skills 与通用传输解耦架构 |

---

## 三、MCP Gateway 与客户端接入

| 文档 | 说明 |
| --- | --- |
| [MCP Gateway 客户端轻量发现与手动接入体验增强](MCP_Gateway_Client_Discovery_And_Setup.md) | 客户端探测分组、真实 EXE 路径填充、一键复制与 AI 自配置提示词（PR #66） |
| [M2.4：Zero-Touch Agent Authentication 设计](AirBridge_M2.4_Zero_Touch_Agent_Authentication_Design_v1.0.md) | Windows Credential Manager 零接触凭据生命周期 |
| [M2.3：Agent 身份认证、权限控制与审计设计](AirBridge_MCP_Gateway_M2.3_Agent_Identity_Authorization_Design_v1.0.md) | Bearer Token、Scope 最小权限与审计 |
| [MCP Gateway M2.1 / M2.2 实施设计](AirBridge_MCP_Gateway_M2_实施设计_v1.0.md) | Gateway 早期实施设计参考 |

---

## 四、验收报告与里程碑归档

| 文档 | 状态 / 范围 |
| --- | --- |
| [P2-03C 功能与验收总结](acceptance/P2-03C_功能与验收总结.md) | **PASS** — P2-03C 四层 Workspace 体系与实体双机终验中文总结 |
| [P2-03C Final Acceptance Report](acceptance/P2-03C_Final_Acceptance_Report.md) | **PASS** — P2-03C 实体双机终验完整英文证据报告 |
| [M2.5 Host A 双客户端新版 STDIO 实机验收（2026-11-25）](AirBridge_M2.5_HostA_Real_Client_STDIO_Acceptance_20261125.md) | Antigravity / OpenCode 真实客户端 STDIO 验收记录 |
| [M2.5 Host A 双 Agent 独立配置与启停验收（2026-11-24）](AirBridge_M2.5_HostA_Dual_Agent_Acceptance_20261124.md) | 双 Agent 隔离、拒绝审计与独立启停验收记录 |
| [M2.3 Host-A 双 Agent 只读验收记录（2026-11-17）](AirBridge_M2.3_HostA_Acceptance_Record_20261117.md) | M2.3 只读安全验收记录 |
| [MCP Gateway M2.1 / M2.2 双 Host 验收记录](AirBridge_MCP_Gateway_M2.1_M2.2_双Host验收记录_v1.0.md) | M2.1 / M2.2 双机验收记录 |
| [Phase 1 / Phase 1.5 实施任务拆分 v1.0](AirBridge_Phase1_Phase1_5_实施任务拆分_v1.0.md) | 阶段任务分解归档 |
| [P1-06：Phase 1 文档、测试与 CI 基线归档 v1.0](AirBridge_P1-06_Phase1_文档测试与CI基线归档_v1.0.md) | Phase 1 收口归档 |
| [P1.5-03：拆包前行为等价测试基线 v1.0](AirBridge_P1.5-03_拆包前行为等价测试基线_v1.0.md) | 拆包等价测试基线 |
| [Phase 1.5 收口归档 v1.0](AirBridge_Phase1.5_收口归档_v1.0.md) | Phase 1.5 收口归档 |
| [GitHub Actions Runtime Session 云端 A/B 验收配置](GitHub_Actions_Runtime_Session_AB验收配置.md) | 云端 CI 仿真双端验收说明 |
| [AirBridge v2.5.0 Release Notes](RELEASE_NOTES_v2.5.0.md) | v2.5.0 正式发布说明与实机性能基线 |

---

## 五、专业 Skill 与历史实现参考（非 AirBridge Core 契约）

| 文档 | 说明 |
| --- | --- |
| [Capture Tcl Bridge 实测基线 v1.0](Capture_Tcl_Bridge_实测基线_v1.0.md) | OrCAD Capture Tcl Bridge 实测规范 |
| [M3.2：Capture Skill 自主生命周期实施设计](M3.2_Capture_Skill_自主生命周期实施设计_v1.0.md) | Capture Skill 生命周期设计 |
| [M3.2.5：Capture OPJ 打开与 Dbo 只读查询实施记录](M3.2.5_Capture_OPJ_打开与Dbo只读查询_实施记录.md) | Capture 只读查询记录 |
| [M3.2.6：Capture 明确授权退出与进程确认](M3.2.6_Capture_授权退出与进程确认_实施记录.md) | Capture 受控退出实施记录 |
| [Capture Session Host-A E2E 验收工具 v1.0](Capture_Session_E2E_验收工具_v1.0.md) | Capture E2E 工具说明 |
| [Capture Skill：Dbo API Tcl 示例索引 v1.0](Capture_Dbo_API_Tcl_示例索引_v1.0.md) | Dbo Tcl 研究资料（待迁入 Skill） |
| [Allegro SKILL Runtime Adapter v1.0](Allegro_SKILL_Runtime_Adapter_v1.0.md) | Allegro SKILL Adapter 说明 |
| [Allegro PCB 启动、打开设计与关闭流程](Allegro_PCB_启动与关闭流程.md) | 现有 Allegro 启动/关闭流程说明 |

---

## 文档维护约定

- “实测 PASS”仅代表对应环境与测试范围已通过，不自动外推至所有环境或 SPB 版本。
- “设计基线 / 待实现”不得描述为已实现功能。
- 代码、协议或架构决策变更时，同步更新对应文档与本索引；旧草案不再在 `main` 堆叠多份 `v0.1 / v0.2` 副本，统一依赖 Git Tag / 历史追溯。
