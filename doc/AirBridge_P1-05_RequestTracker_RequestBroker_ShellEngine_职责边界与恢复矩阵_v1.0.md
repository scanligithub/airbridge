# AirBridge P1-05：RequestTracker / RequestBroker / ShellEngine 职责边界与恢复矩阵 v1.0

**状态：** Phase 1 架构分析交付物（不改变运行行为）  
**分析代码基线：** `main@851ad88de0bd0f9ba2cc925a49d6f0d9487c7a54`  
**基线日期：** 2026-11-30  
**范围：** Host A 请求关联与 Agent 所有权、ABFP 请求转发、Host B RequestBroker / ShellEngine、Runtime Adapter 分发及重启恢复  
**非目标：** 本文不定义或实现 Phase 2/3 的统一持久化任务系统，不修改 ABFP 帧、HTTP API、现有状态语义或 Host A/B 部署。

## 1. 目标与结论摘要

P1-05 对现有请求和任务链路进行职责盘点，回答五个问题：

1. 谁拥有 Agent 请求 ID 的所有权信息？
2. 谁负责 HTTP 请求与 ABFP 响应关联？
3. 谁负责远端请求去重和执行提交结果保存？
4. 谁掌握具体 Shell 子进程及其运行态？
5. Host A 或 Host B 重启后，哪些状态仍可查询，哪些状态已经无法确认？

**核心结论：当前系统没有一个跨 Host A / Host B、覆盖请求受理、实际执行、结果和恢复的统一持久化任务权威。** 各模块保存的是不同层次的状态，不可互相替代：

- AgentSecurityStore 保存请求归属与权限安全状态。
- RequestTracker 保存 Host A 的短期请求关联、等待者和结果缓存。
- RequestBroker 保存 Host B 的请求去重及执行器返回时的请求记录。
- ShellEngine 保存 Host B 当前进程任务、输出和终止控制所需的内存对象。
- Runtime Adapter / Registry 负责执行分发，不负责持久化任务状态。

当前 P1-05 只定稿现状与缺口。统一任务状态、跨端状态回查、任务恢复和生命周期清理属于 Phase 2/3 的后续设计。

## 2. 模块职责与数据权威

| 模块 / 数据 | 所在端 | 当前保存内容 | 当前权威职责 | 重启行为 |
|---|---|---|---|---|
| AgentSecurityStore：`agent_request_owners` | Host A | request UUID、Agent ID、创建时间；Agent 索引 | `request_id → agent_id` 的请求所有权权威 | SQLite 持久化；重启保留 |
| AgentSecurityStore：`agent_active_executions` | Host A | EDA 在途执行预约及时间信息 | EDA 并发槽位预约与防重入 | SQLite 持久化；当前预约清理期限为 1800 秒 |
| RequestTracker | Host A | 请求状态、等待/关联信息、结果缓存 | HTTP 请求等待者唤醒、ABFP 响应关联、短期状态/结果查询 | 内存；默认 900 秒 / 最多 500 条，重启丢失 |
| RequestBroker | Host B | request_id、request_kind、payload SHA-256、状态、创建/更新时间、结果 JSON / error | 远端请求去重、相同请求 ID 的载荷冲突检测、执行器返回结果持久化 | SQLite；默认 24 小时 / 10,000 条；重启保留未淘汰记录，并将过期 RUNNING 标记为 UNKNOWN |
| ShellEngine | Host B | `task_id`、进程/任务状态、输出缓存及任务控制对象 | 当前 Shell 子进程任务运行态、输出和终止控制 | 内存；重启后任务对象及输出缓存丢失 |
| RuntimeAdapter / RuntimeProfile / Registry | Host B | Adapter 与 Profile 注册信息 | 通用请求到具体执行引擎的分发、操作和能力约束 | 内存注册表；进程启动时重新注册 |

### 2.1 AgentSecurityStore：身份所有权不是执行状态

`agent_request_owners` 的职责是防止已登记的 request ID 被其他 Agent 重新绑定或复用。PR #30 后，所有权记录不再按原 30 分钟期限自动清理；P1-05 继续保持永久保留策略。

该表当前仅保存 UUID、Agent ID 与时间戳，并有按 Agent 查询的索引。永久保留会带来持续增长的容量管理问题，但在 Host A / Host B 尚无协调清理协议时，不能以单边 TTL 换取存储空间，否则可能重新打开远端去重记录已淘汰、请求 ID 又可被重新使用的安全窗口。

`agent_active_executions` 是 EDA 并发槽位预约，不是通用任务状态表，也不能作为 Shell 任务或跨端任务恢复记录。

### 2.2 RequestTracker：Host A 的关联与短期查询层

RequestTracker 的职责是把 HTTP 请求与 ABFP 请求/响应关联起来，并为等待中的 HTTP 处理线程提供完成通知和短期结果查询。它不是 Host B 的执行状态权威，也不是跨重启日志。

RequestTracker 淘汰一条记录，只代表 Host A 的短期关联/缓存记录不再保留；不能据此推断远端请求已经终止、Broker 已删除记录或原 request ID 可以重新分配。PR #30 的永久所有权记录正是为了在 Tracker 淘汰后仍阻止 request ID 被重新绑定。

### 2.3 RequestBroker：远端去重和执行器返回记录

RequestBroker 在 Host B 使用 SQLite 记录 request ID、请求类型、载荷摘要和执行器返回的结果。相同 request ID、相同请求类型和相同载荷摘要会按既有记录返回 in-progress 或缓存结果；相同 ID 搭配不同请求类型/载荷摘要则返回冲突。

Broker 的 `RUNNING` 心跳用于标识尚未返回的执行器调用。超过 stale 阈值的 RUNNING 记录会被恢复为 UNKNOWN。Broker 的 TTL 和容量上限会淘汰终态/已受理记录，因此它不是永久审计档案。

**异步 Shell 的关键例外：** 当执行器返回 `status='running'` 且 `async=true` 时，Broker 将该次执行调用记录为 `accepted`。此时执行器调用已经返回，Broker 心跳线程随之结束；后续 Shell 子进程是否完成不由 Broker 心跳持续跟踪。因而，Broker 的 RUNNING stale 恢复规则不能覆盖这个已进入 ACCEPTED 的异步任务。

### 2.4 ShellEngine：实际 Shell 任务运行态

ShellEngine 管理当前进程中的 Shell 任务对象，包括 task ID、进程/任务状态、输出及终止控制。异步 Shell 的后续状态由 ShellEngine 持有，而不是由 RequestBroker 自动持续更新。

Host B 进程重启后，ShellEngine 的内存任务对象消失。即使 Broker 中仍保留最初的 ACCEPTED 记录和 task_id，也不能据此恢复子进程输出或确认最终退出码。

### 2.5 Runtime Adapter：分发边界，不是任务持久化层

RuntimeAdapter 接收通用 RuntimeExecutionRequest，通过 Profile 选择对应 Adapter，再调用具体执行引擎。当前 LegacyShellProcessAdapter 将请求交给 ShellEngine；Adapter 返回执行器结果后，不承担后续异步任务的持久化、状态轮询或重启恢复。

因此不能把 RuntimeAdapter / Registry 描述为统一任务状态权威，也不应把专业软件生命周期或产品 Skill 的任务策略塞进通用 Adapter。

## 3. 当前请求数据流

### 3.1 通用请求与关联路径

```mermaid
flowchart LR
  Agent[Agent / MCP Gateway] --> API[Host A HTTP API]
  API --> Auth[AgentSecurityStore]
  Auth --> Owner[request_id ownership]
  API --> Tracker[Host A RequestTracker]
  Tracker --> Serial[ABFP / Serial Worker]
  Serial --> Broker[Host B RequestBroker]
  Broker --> Runtime[Runtime Adapter / Profile]
  Runtime --> Engine[ShellEngine or other execution engine]
  Engine --> Runtime
  Runtime --> Broker
  Broker --> Serial
  Serial --> Tracker
  Tracker --> API
  API --> Agent
```

图中模块职责是逻辑边界，不表示每种历史 ABFP 路由都必须经过完全相同的 Adapter 路径。Host A Agent 所有权只由 Host A AgentSecurityStore 掌握；Host B Broker 当前不保存 Agent ID。Host B 负责通用远端去重，不负责替 Host A 判断 Agent 身份。

### 3.2 同步 Shell

1. Agent 向 Host A HTTP API 提交带 request ID 的 Shell 请求。
2. Host A 执行 Agent 身份、Scope、请求所有权和并发策略检查。
3. Host A 将请求关联到 RequestTracker，并经 ABFP 发往 Host B。
4. Host B RequestBroker 对 request ID、请求类型和 payload digest 执行去重/冲突检查。
5. Broker 调用 Runtime Adapter，Adapter 将请求交给 ShellEngine。
6. 执行器返回后，Broker 保存有界结果；Host A 收到响应并完成 RequestTracker 关联，HTTP 等待者得到结果。

同步调用仍受请求超时、链路中断和 UNKNOWN 语义约束。调用方超时不等于远端执行已停止。

### 3.3 异步 Shell

1. Host B ShellEngine 接受异步执行并创建 task ID。
2. Adapter 返回包含运行态/异步标识的结果。
3. RequestBroker 将执行器调用记录为 ACCEPTED，并结束该次 RUNNING 心跳。
4. 后续任务运行状态、输出及终止控制留在 ShellEngine 内存中。
5. Host A 的 Shell 专用查询路径使用原始请求记录中的 task ID，发起新的查询 request ID，通过 `SHELL_TASK_GET` 查询 Host B ShellEngine。

因此，异步 Shell 当前有两条不同的状态记录：Broker 的请求受理记录，以及 ShellEngine 的后续任务运行态。二者没有统一持久化事务或跨重启恢复协议。

## 4. 当前查询 API 与恢复边界

### 4.1 `GET /api/v1/requests/{request_id}`

当前路径先通过 AgentSecurityStore 验证请求所有权，再从 Host A RequestTracker 读取请求状态/结果。该接口不会向 Host B RequestBroker 发起远端查询。

Host A 重启后，RequestTracker 记录丢失。即使 Host B Broker 仍保存原请求结果，当前通用请求查询入口也无法回捞该结果。

### 4.2 `GET /api/v1/shell/tasks/by-request/{request_id}`

当前路径先从 Host A RequestTracker 取得原始请求结果及其中的 task ID，再创建新的查询 request ID，通过现有 `SHELL_TASK_GET` ABFP 帧查询 Host B ShellEngine。

它是 Shell 专用任务查询，不是通用 RequestBroker 查询；同时依赖 Host A 保留原始 request → task_id 关联，以及 Host B ShellEngine 保留对应任务对象。

### 4.3 已有查询能力不能等同于通用 Broker 回查

现有 `SHELL_TASK_GET` 查询的是 ShellEngine 当前内存任务，不查询 RequestBroker 的通用请求记录。当前 ABFP 没有通用的 `REQUEST_GET` / `REQUEST_STATUS_GET` 请求帧，因此 Host A 无法按任意 request ID 向 Host B Broker 查询其持久化记录。

P1-05 不新增此类帧。未来若引入通用回查，应将其设计为领域无关、只读、带所有权校验和结果大小限制的 Core 能力，并明确 Broker 记录已过期/已淘汰时的响应语义。

## 5. 重启与链路异常恢复矩阵

| 场景 | Host A RequestTracker | Host B RequestBroker | Host B ShellEngine | 当前可恢复程度 |
|---|---|---|---|---|
| A、B 均正常 | 有短期关联/缓存 | 有请求记录 | 有运行中/已完成任务对象 | 现有路径可按请求类型查询 |
| 仅 Host A 重启 | 内存记录全部丢失；Agent 所有权仍在 SQLite | 未过期记录仍在 | 未重启时任务对象仍可能存在 | 通用 request 查询无法恢复；Shell by-request 也缺少原 request → task_id 关联 |
| 仅 Host B 重启 | A 侧短期关联仍可能存在 | SQLite 记录仍在；过期 RUNNING 可转 UNKNOWN；accepted 记录可能仍在 | 所有内存任务对象丢失 | 同步结果可能从 Broker 保留，但 A 当前没有通用 Broker 回查；异步 Shell 最终结果无法确认 |
| A、B 均重启 | Tracker 丢失；所有权仍在 | 保留且未淘汰的 Broker 记录可存在 | 任务对象丢失 | 缺少通用恢复入口；异步 Shell 结果不能由 task_id 本身恢复 |
| 请求发送前链路中断 | 可能记录为未发送/失败，取决于具体失败点 | 可能没有记录 | 未必启动 | 需结合请求阶段判断，不能假定远端已受理 |
| 请求发送后响应丢失 | 可能进入 UNKNOWN | 可能有 RUNNING、终态或缓存记录 | 可能仍运行或已结束 | 不得自动重放原副作用请求；当前缺少通用只读回查链路 |
| Broker 记录已 TTL/容量淘汰 | Tracker 可能仍短期存在或已丢失 | 无原记录 | ShellEngine 可能仍在运行，也可能已结束 | Broker 无法提供该请求的去重/结果记录；A 的永久所有权仍阻止 ID 被重新绑定 |

### 5.1 异步 Shell 的典型割裂状态

Host B 在异步 Shell 已被受理后重启，可能出现：

- RequestBroker：保留 `accepted` 记录及初始 task ID。
- ShellEngine：任务对象已丢失。
- `SHELL_TASK_GET`：无法找到原内存任务，返回 UNKNOWN。
- 实际子进程结果：仅凭现有持久化记录无法可靠确认。

这说明 ACCEPTED 只证明 Broker 曾记录执行器已受理，不代表最终任务成功，也不代表重启后仍能恢复任务。

## 6. 请求所有权、去重与审计边界

### 6.1 当前所有权和去重分层

- Host A AgentSecurityStore：request ID 的 Agent 所有权权威。
- Host A RequestTracker：短期请求关联和缓存，不决定所有权记录生命周期。
- Host B RequestBroker：按 request ID、request kind 和 payload digest 防止远端重复执行及载荷冲突。
- Host B 当前 Broker schema 不保存 Agent ID；跨 Agent 隔离由 Host A 在转发前执行。
- Broker 的 TTL / 容量裁剪与 Agent 所有权表当前没有跨端协调协议。

PR #30 使所有权记录永久保留，关闭了 Tracker 淘汰后 request ID 可被重新绑定的安全窗口。永久保留同时带来所有权表持续增长，需要在未来统一任务生命周期设计中处理。

### 6.2 跨 Agent 重复 POST 的 404 / 409 差异

当前行为存在时间窗口差异：

| 条件 | 外部结果 | 当前原因 |
|---|---:|---|
| RequestTracker 仍命中，其他 Agent 使用同一 request ID 重复 POST | 404 | Tracker 命中后，所有权检查拒绝读取 |
| RequestTracker 已淘汰，其他 Agent 使用同一 request ID 重复 POST | 409 | 永久所有权绑定阻止重新登记 |
| 同一 Agent 重复使用已登记 request ID | 409 | request ID 已注册，不能作为新请求再次提交 |

404 / 409 的差异都能阻止请求转发，但对同一安全事件给出不同外部状态码。建议未来将跨 Agent 的重复 POST 统一为外部 404，以避免通过状态码探测其他 Agent 的 request ID；内部审计统一记录 `decision=denied`、`reason_code=REQUEST_ID_ALREADY_OWNED`。这是一项后续安全行为变更，不属于本次 P1-05 文档 PR 的代码修改范围。

若实施上述策略，必须同步调整 PR #30 在 `test/test_request_api_http.py` 中新增的两条跨 Agent request ID 重用测试：外部状态码断言从 409 改为 404；内部拒绝审计仍要求 `decision=denied` 与 `REQUEST_ID_ALREADY_OWNED`。

### 6.3 当前审计字段缺失

在 `airbridge_app.py` 当前 EDA 与 Shell POST 分支中，存在以下审计一致性缺口：

- RequestTracker 命中且 `not can_read_request()` 的跨 Agent 重复 POST 分支返回 404，但没有将默认的 `_audit_decision='allowed'` 改为 `denied`，也没有设置拒绝原因；审计可能出现 `decision='allowed'`、`reason_code=NULL`。
- 同一 Agent 重复提交的 409 分支设置了拒绝原因，但未同步将 `_audit_decision` 改为 `denied`。
- EDA `AGENT_EXECUTION_IN_FLIGHT_LIMIT` 的 429 分支设置了原因码，但未同步将 `_audit_decision` 改为 `denied`。

因此不能只把跨 Agent 的 404 / 409 作为响应码问题；审计决策字段也必须一起修正。该修正应作为独立安全 PR，补充 EDA 与 Shell 的 HTTP 回归断言，并验证拒绝请求没有转发 ABFP 帧、没有占用新的执行槽位。

## 7. 所有权与 Broker 生命周期清理

当前 Host A 所有权记录永久保留；Host B Broker 默认 24 小时 TTL、最多 10,000 条，并可能因容量压力提前淘汰终态/已受理记录。两端没有清理确认或统一过期协议。

当前安全底线：

1. 不在 P1-05 给 `agent_request_owners` 增加单边 TTL。
2. 不以 Broker 的 24 小时 TTL 推导 Agent 所有权也可在 24 小时后删除。
3. 不假定 Broker 的最大保留期等于实际保留期；容量裁剪可能更早发生。
4. 不在 Broker 记录淘汰后允许旧 request ID 被重新绑定。
5. 暂时接受所有权表持续增长，以避免跨端去重记录与所有权记录生命周期错位造成的安全风险。

未来清理机制必须先定义统一任务归档/过期契约，明确 Broker TTL、容量裁剪、最大时钟偏差、请求 ID 重用策略和远端副作用幂等保证。只有在证明旧 request ID 不会再次触发副作用后，才可协调清理所有权记录。

## 8. Phase 2 / Phase 3 设计前置条件

后续设计至少需要回答：

1. **统一持久化模型：** 是否建立通用请求日志/任务存储，及其与 Broker、AgentSecurityStore 的权威关系。
2. **状态模型：** 如何将当前 Broker 状态、ShellEngine 状态和 Provider 三态映射到目标七态；明确状态转换、终态和 UNKNOWN 含义。
3. **跨端查询：** 是否通过通用 Core 只读请求状态查询回查 Host B Broker；如何关联 request ID、task ID、Agent owner 和结果。
4. **异步任务持久化：** ShellEngine 的任务状态、输出摘要、退出码和取消结果如何回写持久化记录；重启后无法恢复的进程如何进入 UNKNOWN。
5. **提交与恢复竞态：** 处理请求已在 B 受理、A 未收到响应；A 重启后重复查询；B 重启后 Broker 与引擎状态不一致等情况。
6. **重放规则：** UNKNOWN 不得默认自动重新执行有副作用请求；状态查询必须只读，重复提交必须与查询分离。
7. **Agent 隔离：** Host B Broker 是否继续保持 Agent 无关；若引入 Agent 关联，如何避免信任未验证的调用方字段。
8. **生命周期协调：** 所有权、请求记录、任务结果、审计记录的保留/归档/清理顺序及容量上限。
9. **兼容迁移：** 现有 HTTP API、ABFP 路由、Shell 专用查询和旧 EDA 兼容路径如何保持兼容。

上述是设计议题，不构成本 PR 的协议或实现决定。

## 9. P1-05 结论与验收边界

P1-05 的分析结论：

- 模块职责和当前状态权威已按实际代码分层明确。
- 已区分 Host A 通用请求查询与 Shell 专用任务查询。
- 已明确异步 Shell 的 Broker ACCEPTED 与 ShellEngine 内存任务状态割裂。
- 已给出 A/B 单独及双端重启的恢复矩阵。
- 已记录跨 Agent 重复 POST 的 404 / 409 差异和审计决策字段缺失。
- 已明确永久所有权记录的增长代价及当前不做单边清理的安全理由。
- Phase 2/3 的统一持久化任务状态、跨端回查和清理协议仍需单独设计。

本任务不代表上述缺口已经通过代码修复或 Host A/B 实机验收。

### 本 PR 明确不做

- 不新增 ABFP 帧或修改协议。
- 不修改 HTTP API 路由、状态码或响应结构。
- 不修改 RequestTracker、RequestBroker、ShellEngine、RuntimeAdapter 或 AgentSecurityStore。
- 不提前实现七态任务模型或统一任务数据库。
- 不清理永久 `agent_request_owners`。
- 不执行 Host B Shell、Tcl 或 SKILL。
- 不修改 Host A/B 配置、进程或 EXE。
- 不把 CI / 静态源码分析描述为物理双机验收。

## 10. 代码依据

本报告以 `851ad88de0bd0f9ba2cc925a49d6f0d9487c7a54` 为唯一分析基线，主要依据：

- `airbridge_app.py`：RequestTracker / RequestBroker 初始化、HTTP 请求入口、请求所有权审计、`GET /api/v1/requests/{request_id}`、`GET /api/v1/shell/tasks/by-request/{request_id}`、`SHELL_TASK_GET` 分发。
- `request_tracker.py`：Host A 内存请求关联与缓存。
- `request_broker.py`：Host B SQLite 请求去重、payload digest、RUNNING heartbeat、stale recovery、TTL 和容量裁剪。
- `shell_engine.py`：Host B Shell 任务和输出的内存管理。
- `runtime_adapter.py`：Runtime Adapter / Profile / Registry 与 Legacy Shell Adapter。
- `agent_security.py`：请求所有权与 EDA 在途执行预约。
