# AirBridge P1-06：Phase 1 文档、测试与 CI 基线归档 v1.0

**归档日期：** 2026-11-30  
**代码基线：** `main@95e7efd4f6337154642a2674a221358f57846575`  
**范围：** Phase 1 / P1-01 至 P1-06  
**结论性质：** 基于 GitHub 远端源码、PR、Check-Runs 和 Actions 记录的证据归档；不代表 Host A / Host B 当前部署状态。

## 1. 执行摘要

Phase 1 的主要代码与文档交付已进入 `main`：

- P1-01 Runtime Session 握手状态诊断：PR #27。
- P1-02 Build Identity 三态判定：PR #28。
- P1-03 Gateway 本地拒绝审计及持续 STDIO 进程中的本地策略即时拦截：PR #29。
- P1-04 请求所有权与 UNKNOWN 防重放：PR #30。
- P1-05 RequestTracker / RequestBroker / ShellEngine 职责边界与重启恢复矩阵：PR #31。
- P1-06 本报告：汇总证据、CI 基线、未关闭事项和 Phase 1 准出建议。

**建议准出结论：有条件允许 Phase 1 进入收尾，并启动 Phase 1.5 的只读结构盘点 P1.5-01。** 该结论不表示所有遗留问题已修复，也不表示最新代码已部署到 Host A / Host B。条件和边界见第 7 节。

## 2. 交付与证据矩阵

| 任务 | 交付 / 基线 | 已有证据 | 结论与边界 |
|---|---|---|---|
| P1-01 | PR #27，merge `af81be5`；最终 PR HEAD `d726ca0` | Runtime Session CI、Agent Security、Windows EXE Build 均通过；最终 HEAD 的 Check-Runs 8/8 success | 握手 freshness、generation、并发协商和失败收敛已实现；不代表物理双机验收 |
| P1-02 | PR #28，merge `b87c46a`；最终 PR HEAD `109bf02` | Runtime Session CI、Agent Security、Windows EXE Build 均通过；最终 HEAD 的 Check-Runs 8/8 success | `match / mismatch / unverified` 判定及只读状态暴露已实现；不代表 Host A/B 当前 EXE 身份已实测 |
| P1-03 | PR #29，merge `f7cd7f6`；最终 PR HEAD `521c0e8` | Gateway / Credential Provider、Gateway tests、Windows EXE Build 的最终 PR 检查均通过；Frozen EXE STDIO smoke | Gateway 本地 DENY 审计和持续 STDIO 子进程中的本地策略变化已有证据；跨层远端策略联动边界见第 3 节 |
| P1-04 | PR #30，merge `851ad88`；最终 PR HEAD `5205e52` | Agent Security、Runtime Session、Windows EXE Build 的 8 个 Check-Runs 全部成功 | 永久请求所有权、Tracker 淘汰后防重用、UNKNOWN 防重放及相关审计回归已合并；没有新增 Host B Broker 查询协议 |
| P1-05 | PR #31，merge `95e7efd` | 文档 PR；合并后的 Capture Process Inventory CI 成功 | 完成职责边界、查询链路、异步 Shell 状态割裂和重启恢复矩阵分析；不包含恢复功能实现 |
| P1-06 | 本报告 | 以 GitHub 远端 `main@95e7efd4f6337154642a2674a221358f57846575`、PR Check-Runs 和 Actions Runs 为依据 | 归档交付，待评审与合并 |

### 2.1 P1-03：持续 STDIO 会话与动态策略证据范围

已直接检查 `test/test_mcp_stdio_frozen_smoke.py`：

- 测试启动真实 Windows Frozen `AirBridge.exe mcp stdio` 子进程，使用真实 OS stdin/stdout/stderr pipes。
- 同一 MCP 子进程在整个策略切换过程中保持存活。
- 在该进程存活期间将本地 Gateway 策略切换为 OFF，验证五类工具调用被 `GATEWAY_DISABLED` 拦截。
- Gateway 重新启用但指定 Agent 关闭时，验证 `AGENT_DISABLED`。
- 本地策略文件损坏时验证 `GATEWAY_POLICY_INVALID` fail-closed。
- 检查本地 Gateway DENY 审计事件，并验证敏感命令、脚本和测试凭据没有进入审计数据库。
- 恢复有效 ON 策略后，同一子进程再次成功调用。

因此，**本地 Gateway / Agent 策略即时生效、拒绝和审计**有 Frozen EXE 持续会话证据。

另检查 `test/test_request_api_http.py`：

- `test_revoked_token_is_rejected_by_existing_http_server`：同一 HTTP Server 实例中先用 Token 请求成功，再撤销 Token，随后请求得到 401。
- `test_read_only_agent_cannot_submit_eda_execution`、`test_scope_denial_precedes_body_read` 及文件系统读写 Scope 测试覆盖 HTTP API 授权边界。

这些是 **Host A HTTP 层现有 Server 实例中的 Token 撤销 / Scope 授权测试**。它们与 Frozen STDIO smoke 的本地 Gateway 策略热切换属于不同测试层。当前证据不应被扩大解释为“一个存活的 Frozen STDIO 子进程已通过完整的 Host A Token 撤销 / Scope 变更端到端联动验收”。若未来要求这一跨层组合场景，应单独增加集成测试；不把它伪装成已经通过。

## 3. 已知未关闭事项

以下事项均有明确边界，不应在本报告中标记为已修复。

### 3.1 跨 Agent 重复 POST 的 404 / 409 外部状态差异

PR #30 已阻止跨 Agent request ID 重用，且不会转发新的 ABFP 请求；但 RequestTracker 记录仍存在时，外部请求可能返回 404；Tracker 淘汰后，永久 owner 记录冲突返回 409。

后续独立安全 PR 可评估统一外部响应为 404，同时保留内部 DENY 审计及 `REQUEST_ID_ALREADY_OWNED`。若实施，需同步调整 PR #30 在 `test/test_request_api_http.py` 中两条跨 Agent 复用测试的状态码预期，并保留“零新 ABFP frame、无配额误预约、原 owner 状态不变”的断言。

### 3.2 HTTP 审计决策字段一致性

P1-05 源码盘点记录了若干拒绝分支可能未同步设置 `_audit_decision="denied"` 的问题，包括 Tracker 命中后的跨 Agent 404、重复请求 409 和 EDA in-flight limit 429。

建议单独提交安全修正，覆盖 EDA / Shell 对应分支，验证审计 decision/reason、无远端转发及配额行为。不要将该修正混入 P1-06 文档 PR。

### 3.3 请求所有权表增长与跨端清理协调

PR #30 有意保留永久 `agent_request_owners` 记录，没有单边 TTL 清理。P1-05 已说明 Host B RequestBroker 的默认保留窗口、容量淘汰和 Host A 所有权记录之间存在生命周期协调问题。

在定义跨端幂等窗口、Broker 淘汰策略、ID 重用风险、时钟偏差和归档策略之前，不应简单增加 24 小时或 30 天 owner TTL。

### 3.4 异步 Shell 与重启恢复缺口

Host B RequestBroker 可保留异步 Shell 请求的 `accepted`，但 ShellEngine 的进程任务状态和输出仍为内存态。Host B 重启后可能出现 Broker 仍为 accepted、ShellEngine task 查询为 unknown 的割裂状态。Host A RequestTracker 重启后丢失；当前没有通用 Host A → Host B Broker 状态查询帧。

该问题属于后续通用任务持久化 / 恢复设计，不在 P1-06 中实现，不新增 ABFP 帧。

### 3.5 Host A / Host B 最新 EXE 物理验收未完成

本轮 PR #25、#27–#31 的 GitHub CI、Frozen EXE smoke 和代码测试均不能证明最新 `main` 构建已部署到两台真实主机，也不能代替真实串口链路上的双机验收。

截至本报告基线，没有执行 Host A/B EXE 覆盖、配置修改、进程重启或设备命令。后续物理验收需单独授权，并记录当时实际串口参数、双方 build identity、链路状态和测试结果。波特率属于实际配置，不固定为 115200。

## 4. GitHub Actions：main 分支按工作流的最新 push 基线

仓库工作流使用不同的 `paths` / branch filters。以下按工作流分别列出 GitHub Actions API 在 `branch=main` 记录到的最新 push 运行；**不能将其描述为所有工作流都在 `95e7efd4f6337154642a2674a221358f57846575` 同一提交上执行**。

| Workflow | 最新 main push Run ID | 对应 head SHA | 结果 |
|---|---:|---|---|
| Capture Process Inventory CI | [46332506848](https://github.com/scanligithub/airbridge/actions/runs/46332506848) | `95e7efd4f6337154642a2674a221358f57846575` | success |
| Runtime Session CI (hosted Windows) | [46330415217](https://github.com/scanligithub/airbridge/actions/runs/46330415217) | `851ad88de0bd0f9ba2cc925a49d6f0d9487c7a54` | success |
| AirBridge Windows EXE Build | [46330415282](https://github.com/scanligithub/airbridge/actions/runs/46330415282) | `851ad88de0bd0f9ba2cc925a49d6f0d9487c7a54` | success |
| AirBridge MCP Gateway | [45971131026](https://github.com/scanligithub/airbridge/actions/runs/45971131026) | `f7cd7f6e3e09902d8a80d63c1b6fc9c4957019a8` | success |
| Transport Contract MVP CI | [45945635134](https://github.com/scanligithub/airbridge/actions/runs/45945635134) | `ed7140fd940f5e1c3cf391cad052f94d5924e3c4` | success |
| Capture Skill Core CI（旧 EDA Skill 兼容基线） | [44444012630](https://github.com/scanligithub/airbridge/actions/runs/44444012630) | `78193cd10b419f186034a6ee166d3e0879a100ee` | success |

### 4.1 仅由 PR / 指定分支触发的补充 CI 证据

下列工作流的触发规则并非“每次 main push 都运行”，因此单独记录其最近相关 PR Check-Runs，不伪装为当前 main push：

- **Agent Security**：PR #30 最终 HEAD `5205e5241667dc23261b9e42f88793bed4ace755`，Run [45973820101](https://github.com/scanligithub/airbridge/actions/runs/45973820101)，Python 3.10 / 3.11 / 3.12 全部 success。
- **M2.4 Agent Credential Provider**：PR #29 最终 HEAD `521c0e89ccd42dc51ea806b8ecb49058d5c13405`，Run [45970060076](https://github.com/scanligithub/airbridge/actions/runs/45970060076)，Gateway + Windows Credential Manager jobs success。
- PR #30 的 Runtime Session / Windows EXE 检查：Runs [45973820081](https://github.com/scanligithub/airbridge/actions/runs/45973820081) 与 [45973820089](https://github.com/scanligithub/airbridge/actions/runs/45973820089)，均对应 PR #30 最终 HEAD，全部 success。
- PR #29 的 Gateway tests / Windows EXE 检查：Runs [45970060090](https://github.com/scanligithub/airbridge/actions/runs/45970060090) 与 [45970060107](https://github.com/scanligithub/airbridge/actions/runs/45970060107)，均对应 PR #29 最终 HEAD，全部 success。

## 5. 分层验收边界

| 层级 | 已有证据 | 不可据此推断 |
|---|---|---|
| 源码 / 单元测试 | PR #27–#30 的相关测试与最终 Check-Runs | 不能证明目标主机部署了对应版本 |
| GitHub Hosted CI | Python 矩阵、Windows Hosted Runner、Frozen EXE 构建 / pipe smoke | 不能替代真实 A/B 串口链路、物理吞吐和长稳 |
| Frozen EXE STDIO smoke | Windows Frozen EXE 真实 stdin/stdout pipes、MCP tools、持续进程策略变化 | 不等同于 Host A ↔ Host B 的物理 ABFP 串口验收 |
| 历史 Host A/B 实测 | 仅对当时实际部署的旧构建和具体测试范围有效 | 不能自动外推到 `95e7efd4f6337154642a2674a221358f57846575` 对应的最新源码 / EXE |

## 6. Phase 1 准出核对

| 准出项 | 结论 |
|---|---|
| 握手状态可准确解释 | PASS：P1-01 已合并并有 CI |
| Build Identity 区分三态 | PASS：P1-02 已合并并有 CI |
| 服务端 / Gateway 动态策略有持续会话证据 | PASS（限定范围）：Frozen STDIO 同一进程验证本地 Gateway / Agent 策略变化；HTTP Token revoke / Scope 授权另有测试。完整跨层 STDIO + Host A Token / Scope 联动未单独证明 |
| 请求所有权与 UNKNOWN 有回归测试 | PASS：P1-04 已合并并有最终 PR Check-Runs |
| RequestTracker / RequestBroker / ShellEngine 边界归档 | PASS（文档分析）：P1-05 已合并；恢复功能本身未实现 |
| Windows EXE / Gateway / Transport CI 无回归 | PASS（按第 4 节列出的各工作流最近 main push / 补充 PR 检查） |
| Host A / Host B 最新版本物理串口验收 | NOT DONE：明确留待后续单独授权与集中回归 |

## 7. Phase 1 准出建议与 Phase 1.5 衔接

**建议：允许 Phase 1 以“自动化证据闭环完成、物理双机验收待后续”的状态准出，并启动 Phase 1.5 P1.5-01 只读结构盘点。**

准出时必须保留以下标注：

1. 跨 Agent POST 404 / 409 外部状态码统一和 HTTP 审计 decision 字段修正，登记为独立安全 PR。
2. Host A / Host B 最新 EXE 的真实物理串口验收尚未完成；不得将 CI / Frozen EXE smoke 写成实机 PASS。
3. 完整的“持存 STDIO 子进程观察 Host A Token 撤销 / Scope 变化”跨层集成场景没有单独证据；现有 Frozen 本地策略切换与 HTTP 授权测试分别通过，若产品验收要求跨层联动，应独立补测。
4. 永久请求 owner 清理、Host B Broker 查询恢复、异步 Shell 持久化属于后续阶段设计，不在 P1-06 或 Phase 1.5 中顺手实现。

### Phase 1.5 的第一个任务

进入 **P1.5-01：`airbridge_app.py` 导入关系与类依赖只读盘点**，仅记录：

- 顶层 import 和模块依赖。
- 类之间的引用与生命周期。
- SerialWorker / GUI / HTTP API 的依赖方向。
- AgentSecurityStore、SerialWorker 的创建和关闭责任。
- `airbridge_entry.py` 的 GUI / MCP STDIO 启动分流与 Frozen EXE 入口。

P1.5-01 不移动代码、不改变行为、不修改协议或配置。只有完成盘点并经审阅后，才制定 P1.5-02 模块边界方案。

## 8. 本报告操作边界

本报告只归档 GitHub 远端代码、文档和 CI 证据。它不授权：

- 修改 Host A / Host B 配置或 MCP 客户端配置。
- 读取、输出或探测 Agent Token。
- 启动、停止或重启 Host A / Host B 进程。
- 执行 Host B Shell、Tcl 或 SKILL。
- 部署、覆盖或删除 EXE。
- 删除旧 EDA 兼容路径。
- 在 P1.5-01 阶段进行代码搬迁。

涉及真实机器或行为变更的操作必须另行取得明确授权。
