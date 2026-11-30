# AirBridge Phase 1 / Phase 1.5 实施任务拆分 v1.0

**代码基线：** `main@e4be51c05acb466cdb5c3c07976bc3282e19f161`  
**日期：** 2026-11-30  
**实施原则：** 先诊断，再结构重构；不提前进入 Phase 2。

## 1. Phase 1：Core 稳定性与安全闭环

### P1-01：Runtime Session 握手状态诊断

**状态：已完成（PR #27，merge commit `af81be5aa805c149632d2d8b28f97fa3e845d05c`）。** 握手新鲜度、link generation、并发协商、失败收敛和状态诊断字段已实现；对应 Runtime Session、Agent Security、Windows EXE Build CI 均通过。未据此宣称物理双机验收。

检查：

- 自动握手启动条件和重试行为。
- HELLO 与 CAPABILITIES 关联。
- 双端并发启动。
- 对端重启和 generation 变化。
- 过期响应。
- 握手失败和恢复。

评估是否补充：

- `last_successful_handshake_at`
- `link_generation`
- `peer_build_identity`
- `state_updated_at`
- `handshake_error`

这些字段首先用于诊断和状态解释，不意味着必须立即修改 ABFP 协议。

验收：

- 双端同时启动能够正确完成握手。
- 旧 generation 的响应不会覆盖新连接状态。
- 对端重启时旧 Build Identity 不会继续冒充当前状态。
- 未确认的能力不会被当成已协商能力。

### P1-02：Build Identity 可信度表达

**状态：已完成（PR #28，merge commit `b87c46a7a2e839e5e4768d035892b8d3d90ec65c`）。** 已实现 `match / mismatch / unverified` 纯判定和状态只读暴露；对应 Runtime Session、Agent Security、Windows EXE Build CI 均通过。

当前已有 build_commit、build_version、build_timestamp、build_platform 等信息。

定义：

| 状态 | 含义 |
|---|---|
| match | 对端构建身份符合预期 |
| mismatch | 对端构建身份明确不符合预期 |
| unverified | 无法取得或验证足够身份信息 |

不能把 unknown 直接判为 mismatch。

验收覆盖：正确构建、错误构建、开发构建、旧版本、缺少身份信息、重连后身份刷新。

### P1-03：Gateway 本地拒绝审计与持续会话策略验收

**已交付部分：PR #29（merge commit `f7cd7f6e3e09902d8a80d63c1b6fc9c4957019a8`）完成 Gateway 本地策略拒绝审计闭环。** 五类工具的本地拒绝均写入 DENY 审计；审计写入失败不改变拒绝结果；Frozen Windows EXE STDIO pipe smoke 和 Gateway / Credential Provider / Windows EXE Build CI 成功。

**仍需单独确认：** 原计划中的“保持同一 STDIO 会话存活、服务端策略由允许切换为拒绝、同一会话再次调用被拒绝”的即时策略变更验收，不应仅凭 PR #29 的拒绝审计测试视为已完成。若没有独立测试证据，应在 P1-06 基线归档前补充或明确保留为未验收项。

在隔离自动化测试中：

1. 创建 MCP STDIO Gateway 会话。
2. 完成 initialize 和 tools/list。
3. 保持 STDIO 进程存活。
4. 将测试策略从允许切换为拒绝。
5. 通过同一 STDIO 会话再次调用工具。
6. 检查服务端拒绝结果和审计事件。

要求：

- 不通过客户端卸载工具代替服务端拒绝测试。
- 不修改真实 Host A 配置。
- 不读取、打印或探测 Token。
- 使用隔离测试凭据和测试数据库。

验收：已有会话不能绕过最新服务端策略。

### P1-04：请求所有权与 UNKNOWN 闭环

**状态：已完成（PR #30，merge commit `851ad88de0bd0f9ba2cc925a49d6f0d9487c7a54`）。** 所有权永久保留、Tracker 淘汰后防止跨 Agent request ID 重用、UNKNOWN 请求防重放、EDA 配额预约前所有权校验及审计回归已合并；8 个 Check-Runs 全部成功。

检查：

- Agent A 创建请求。
- Agent B 查询 Agent A 请求。
- 不存在的 request_id。
- 已存在但不属于当前 Agent 的 request_id。
- 请求响应丢失。
- 请求执行超时。
- UNKNOWN 后再次查询。
- 相同 request_id 重复提交。

验收：

- 请求所有权隔离有效。
- 不确定结果不会自动重新提交。
- 状态查询不会产生新的远端副作用。
- 审计与请求 ID 能够对应。

### P1-05：RequestBroker / RequestTracker 职责边界

**状态：已完成（PR #31，merge commit `95e7efd4f6337154642a2674a221358f57846575`）；不包含代码或协议实现。** 交付物：[《AirBridge P1-05：RequestTracker / RequestBroker / ShellEngine 职责边界与恢复矩阵 v1.0》](AirBridge_P1-05_RequestTracker_RequestBroker_ShellEngine_职责边界与恢复矩阵_v1.0.md)。


梳理：

- Host A RequestTracker。
- Host B RequestBroker。
- ShellEngine。
- Runtime Adapter。
- Agent Security request ownership。

形成数据流图，明确：

- 哪个模块是执行状态权威。
- 哪个模块负责请求关联。
- 哪个模块负责去重。
- 哪个模块持久化。
- 重启后各层如何恢复。

本任务先明确现有状态语义和转换，不在 Phase 1 中提前实现新的七态任务模型。P1-05 已明确 Host A Tracker、Host B Broker、ShellEngine 和 Runtime Adapter 的职责边界、查询路径、重启矩阵、404/409 差异及永久所有权保留理由。

### P1-06：Phase 1 文档、测试与 CI 基线归档

**状态：归档报告已在本分支提交，待 PR 审阅与合并。** 交付物：[《AirBridge P1-06：Phase 1 文档、测试与 CI 基线归档 v1.0》](AirBridge_P1-06_Phase1_文档测试与CI基线归档_v1.0.md)。

归档内容：

1. 汇总 P1-01 至 P1-05 的代码 / 文档交付、合并提交和 CI 证据。
2. 明确 P1-03 Frozen STDIO 持续进程中的本地 Gateway / Agent 策略切换证据，与 Host A HTTP Token 撤销 / Scope 授权测试的覆盖边界；不夸大为完整跨层联动验收。
3. 按工作流记录最新 main push 的 Run ID、head SHA 和结果；对仅由 PR / 指定分支触发的 Agent Security / M2.4 Credential 工作流单独列示。
4. 登记 404/409 外部状态码差异、审计 decision 字段遗漏、永久 owner 生命周期、异步 Shell 重启恢复和物理双机验收待办。
5. 明确 Phase 1 准出建议与 Phase 1.5 P1.5-01 的只读盘点边界。

**Phase 1 准出建议：** 自动化证据闭环完成后，可带已明确登记的非阻塞安全一致性修正和物理双机验收待办进入 Phase 1.5；不得将未完成的物理验收或跨层集成场景写成 PASS。最终准出以 P1-06 PR 审阅结果为准。

验收：

- 交付矩阵中的每项结论均能追溯到 PR / Check-Runs / Actions Run 或明确标记为未完成。
- main CI 按工作流分别记录，不把不同 head SHA 混写成同一提交全绿。
- 物理 Host A/B 验收与 Hosted CI、Frozen EXE smoke 分层表达。
- P1.5-01 仅做导入关系和类依赖只读盘点，不提前移动代码或改变行为。

## 2. Phase 1.5：airbridge_app.py 纯结构拆分

**当前状态：已准出（2026-11-30）。** P1.5-04A/B/C/D 分别由 PR #35/#36/#37/#38 合并，main 合并提交依次为 `7f0bc783` / `7d73c10c` / `4d849e07` / `e4be51c0`。最终代码基线为 `main@e4be51c05acb466cdb5c3c07976bc3282e19f161`。归档证据、依赖图、CI Run ID、Frozen EXE 五模块检查、旧 EDA 保留清单和生命周期遗留项见[《AirBridge Phase 1.5 收口归档 v1.0》](AirBridge_Phase1.5_收口归档_v1.0.md)。

| 子步骤 | 交付结果 | 状态 |
|---|---|---|
| P1.5-04A | `SerialWorker` → `serial_worker.py`，旧 facade re-export | 已完成，PR #35 |
| P1.5-04B | `AntigravityIPCServer` → `http_api.py`，旧 facade re-export | 已完成，PR #36 |
| P1.5-04C | Qt UI → `airbridge_ui.py`，旧 facade re-export | 已完成，PR #37 |
| P1.5-04D | GUI launcher → `airbridge_gui.py`，`airbridge_app.py` 委托 facade | 已完成，PR #38 |

说明：Phase 1.5 完成的是计划范围内的纯结构搬迁和边界验证；Worker / RequestBroker 关闭生命周期缺口未在本阶段修改，留待独立生命周期 PR。Host A/B 实体机验收本轮未执行。

### P1.5-01：结构和依赖盘点

先记录：

- 顶层 import。
- 类之间的引用。
- Worker 与 GUI 依赖。
- HTTP API 与 Worker 依赖。
- AgentSecurityStore 生命周期。
- SerialWorker 生命周期。
- GUI 启停顺序。
- EXE 启动入口。

特别确认 `airbridge_entry.py` 已将 MCP STDIO 与 GUI 分开，拆包不能破坏该边界。

### P1.5-02：确定模块边界

候选职责：

| 当前代码 | 候选模块职责 |
|---|---|
| SerialWorkerSignals / SerialWorker | Core 串口 Worker |
| AntigravityIPCServer | HTTP API / Agent API |
| RemoteFileDialog | UI 远程文件浏览 |
| AirBridgeMainWindow | UI 主窗口 |
| run_gui | 应用组合与启动 |

最终目录和文件名根据真实导入关系确定，不预先强制规定。

现有 `protocol.py`、`fs_engine.py`、`shell_engine.py`、`agent_security.py` 等独立模块继续复用。

### P1.5-03：建立行为等价测试基线

拆分前记录：

- GUI 启动和关闭。
- 串口连接和断开。
- Runtime Session 握手。
- HTTP API 路由。
- Agent 认证与授权。
- Shell 请求。
- RFS 请求。
- MCP STDIO 入口。
- Frozen EXE 启动。

尽可能复用已有测试，不为结构重构改写协议行为。

### P1.5-04：分步搬迁

建议顺序：

1. 迁移 SerialWorkerSignals / SerialWorker。
2. 迁移 HTTP API 服务类。
3. 迁移 RemoteFileDialog。
4. 迁移 AirBridgeMainWindow。
5. 整理应用组合入口和兼容导入。
6. 检查模块循环依赖。
7. 检查 Frozen EXE 打包路径。

每一步独立测试、独立提交。不要一次性重写整个 4,266 行文件。

### P1.5-05：严格禁止的改动

本阶段不得：

- 改变 ABFP 帧格式。
- 改变串口收发行为或固定波特率假设。
- 改变 Runtime Session 握手行为。
- 改变 HTTP API 路由和响应格式。
- 改变 Agent Scope。
- 改变请求关联或 UNKNOWN 语义。
- 改变 Shell 或 RFS 行为。
- 增加 EDA 生命周期功能。
- 删除旧 EDA 兼容代码。
- 改变 EXE GUI / STDIO 启动方式。

只允许为结构迁移所必需的导入、依赖和测试调整。

### P1.5-06：验收

**状态：已完成（PR #35–#38 的 PR HEAD 三套 Workflow 全绿；合并后 main Runtime Session CI 与 Windows EXE Build 成功）。** Frozen EXE 五模块归档检查由 PR #38 Windows Build 实际执行并通过。详细 Run ID、PR HEAD 与 main merge SHA 的区分见 Phase 1.5 收口归档。

必须通过适用的：

- Python 单元测试。
- Runtime Session CI。
- Agent Security CI。
- MCP Gateway CI。
- Transport Contract CI。
- Windows Frozen EXE Build。
- MCP STDIO Frozen Smoke。
- GUI / API 启动相关回归测试。

验收要求：拆包前后的外部行为保持一致。

## 3. Phase 1.5 交付物

**交付状态：已完成并归档**，详见[Phase 1.5 收口归档](AirBridge_Phase1.5_收口归档_v1.0.md)。

1. `airbridge_app.py` 原始依赖图。
2. 拆包后的模块依赖图。
3. 模块职责说明。
4. 行为等价测试报告。
5. Frozen EXE 构建报告。
6. 旧 EDA 兼容路径保留清单。

## 4. 实施节奏建议

| PR | 内容 |
|---|---|
| PR-A | Phase 1 握手与状态诊断 |
| PR-B | Build Identity 和状态判定 |
| PR-C | Gateway 本地拒绝审计（已由 PR #29 部分交付）；同一 STDIO 会话动态策略变更验收仍需独立证据 |
| PR-D | 请求所有权与 UNKNOWN 回归 |
| PR-E | Phase 1 文档和基线归档（P1-05 文档已提交；P1-06 汇总待完成） |
| PR-F | Phase 1.5 第一批纯结构搬迁 |
| PR-G | Phase 1.5 后续模块搬迁 |
| PR-H | 行为等价和 Frozen EXE 验收 |

具体 PR 可按真实依赖调整，不要求机械拆成八个 PR。

## 5. 完成后的下一步

Phase 1 和 Phase 1.5 完成后，进入 Phase 2。当前 Phase 1.5 已准出，代码基线为 `main@e4be51c0`。下一阶段为：

- TransportProvider v1.1。
- 七态任务映射。
- RFS Provider。
- 异步 Artifact-RFS。
- STDIO 控制面与后台数据面隔离。
- FakeProvider 虚拟文件系统。

Phase 2 不应与 Phase 1.5 纯结构重构混在同一个 PR。

## 6. 安全与操作边界

本文档不授权以下操作：

- 修改 Host A/B 配置。
- 读取或探测 Agent Token。
- 启动或停止 Host A/B 进程。
- 执行 Host B Shell。
- 执行 Tcl / SKILL。
- 部署或覆盖 EXE。
- 删除旧 EDA 路径。

涉及真实机器的操作必须另行取得明确授权。
