# AirBridge M2-1：Graceful Shutdown 设计方案

- **文档版本**：v1.0
- **状态**：已审核定稿（M2-1 实施契约）
- **基线**：`main@488e814f26741d54fbdb5403fa767e3fe8a4cc15`
- **建议实施分支**：`feature/m2-1-graceful-shutdown`
- **范围**：AirBridge 单个进程实例的本地资源优雅停机
- **非目标**：Capture / Allegro 生命周期、远端 AirBridge 进程控制、强制结束外部进程

## 1. 背景与目标

M1 已将开发依赖、pytest 入口、Windows EXE 构建及相关 CI 验证统一到 `main`。M2-1 处理 AirBridge 自身的关闭生命周期，确保 GUI 关闭时 HTTP Server、SerialWorker、串口句柄、RequestBroker、SQLite 连接及 AirBridge 创建的后台线程按依赖关系有序退出。

目标：

1. 停止接收新工作，同时让已接受工作有机会完成或被明确中止。
2. 保证任何资源只在最后一个使用者退出后释放。
3. 超时不等于可以强杀线程或提前关闭仍被使用的资源。
4. 关闭流程可观察、可重试、幂等；不确定的远端执行结果保持 `UNKNOWN` 语义。
5. 不要求 Host B 上运行 EDA 软件，也不触碰 EDA 工程和进程。

## 2. 基线代码审计摘要

本设计以 `488e814f26741d54fbdb5403fa767e3fe8a4cc15` 为代码基线。以下为设计阶段已确认的关注点，实施前仍需在各 PR 中结合最新代码复核：

- `airbridge_ui.py`：主窗口 `AirBridgeMainWindow.closeEvent()` 当前调用 IPC stop 后接受关闭事件，没有统一等待 SerialWorker 退出的协调流程。
- `serial_worker.py`：`SerialWorker` 是 daemon `threading.Thread`，主循环由运行标志控制；需要明确公开停机协议、后台任务归属及串口句柄的唯一关闭位置。
- `request_broker.py`：`RequestBroker.close()` 当前关闭数据库连接，但执行器和 heartbeat 的生命周期必须先被 Drain，避免任务完成路径访问已关闭连接。
- `http_api.py`：`AntigravityIPCServer.stop()` 已有 Handler 计数、Condition 和超时等待；但超时路径会重置 `_shutting_down`，且 `AgentExecutionRelease-*` 后台线程不在 Handler 计数范围内。新设计需改变为单向 quiesce，并将这些线程纳入生命周期管理。

## 3. 统一状态机与单向停机原则

### 3.1 状态定义

| 状态 | 含义 | 是否接受新的业务请求 |
|---|---|---|
| `RUNNING` | 正常运行 | 是 |
| `QUIESCING` | 已开始停机，拒绝新工作 | 否 |
| `DRAINING` | 等待已接受工作完成或中止 | 否 |
| `STOPPING` | 停止主循环并释放本实例资源 | 否 |
| `STOPPED` | 所有受管资源均已确认释放 | 否 |
| `SHUTDOWN_BLOCKED` | 因超时或未退出资源而暂停关闭 | 否 |

状态迁移：

```text
RUNNING -> QUIESCING -> DRAINING -> STOPPING -> STOPPED
                         |
                         +---- timeout / outstanding resource
                                      |
                                      v
                              SHUTDOWN_BLOCKED
                                      |
                         retry Drain / cleanup
                                      |
                         DRAINING or STOPPING
```

### 3.2 单向 quiesce，不回滚接入状态

进入 `QUIESCING` 后，本次进程生命周期内不恢复业务接入。即使进入 `SHUTDOWN_BLOCKED`：

- `AntigravityIPCServer` 和 `SerialWorker` 均继续拒绝新业务请求。
- 不得把 `_shutting_down` 重置为 `False` 来恢复 HTTP 接入。
- 允许只读诊断/状态查询的前提是它们不依赖正在关闭的资源，且不会创建新工作；否则统一返回明确的 shutting-down 响应。
- 用户再次触发关闭时，只能重试尚未完成的 Drain / cleanup，不得创建第二套协调器。
- 如果 HTTP listener 已关闭而 Worker Drain 超时，保持 HTTP 关闭；不能形成 API 接收请求但 Worker 拒绝执行的半开状态。

现有 `AntigravityIPCServer.stop()` 的 Handler 超时回滚语义需要拆分/调整。建议提供幂等的 `begin_shutdown()` 与可重试的 `wait_for_shutdown()`（或等价接口）：第一阶段永久关闭接入闸门，后续等待超时只报告未完成项，不重新开放闸门。

### 3.3 超时不是强制终止

`SHUTDOWN_BLOCKED` 是可观察、可重试的停机状态，不是进程可安全退出的状态。不得使用 `Thread.terminate`、进程强杀或在调用线程中强制关闭其他线程仍在使用的串口/SQLite 资源。

若超时：
- 保留仍被使用的资源；
- 记录组件、线程名、任务 ID、等待阶段及超时原因；
- 继续拒绝新工作；
- 允许后续重试；
- 仅在所有资源释放得到确认后转入 `STOPPED`。

## 4. 组件所有权与依赖关系

| 组件 | 资源所有权 | 释放责任 |
|---|---|---|
| `AirBridgeMainWindow` | GUI 关闭状态、Coordinator | 发起关闭、展示进度/阻塞原因、最终放行窗口 |
| `ApplicationShutdownCoordinator` | 停机流程状态与阶段结果 | 按依赖顺序调用各组件，不直接关闭底层资源 |
| `AntigravityIPCServer` | HTTP listener、Handler、AgentExecutionRelease 线程、其拥有的 SecurityStore | 停止接入、Drain Handler/后台线程，最后关闭自有 SecurityStore |
| `SerialWorker` | 串口句柄、收发循环、Worker 管理的后台任务 | 停止接纳、Drain 任务、在线程自身清理路径关闭串口 |
| `RequestBroker` | SQLite 连接、execute 生命周期、heartbeat 线程 | 停止接纳、Drain execute/heartbeat，最后关闭数据库 |

每个资源只有一个明确 owner。其他组件只能调用 owner 的生命周期接口，不得绕过 owner 直接关闭其资源。

## 5. 关闭总顺序

```text
GUI close request
  1. GUI enters closing mode; reject re-entry
  2. HTTP Server: close admission gate; drain handlers and release-waiter threads
  3. SerialWorker.begin_shutdown(): close inbound/outbound business admission;
     register no new incoming business tasks; signal transfer abort
  4. SerialWorker.wait_for_idle(): keep RX/TX alive while all previously accepted
     Worker tasks finish their RequestBroker.execute() calls and send/receive
     required responses
  5. SerialWorker.stop(): stop main loop; run() finally closes serial and settles
     pending requests; Join confirms the Worker thread and all owned tasks exited
  6. RequestBroker.begin_shutdown(): close execute admission; no Worker caller
     remains that could issue another execute()
  7. RequestBroker.wait_for_idle() & close(): confirm active execute/heartbeat
     are finished, then close SQLite
  8. Confirm all owned resources are released
  9. Coordinator reports STOPPED; GUI thread sets completion flag and calls close()
```

说明：

- HTTP 先停止接入，避免停机期间新 HTTP 工作进入 Worker。
- SerialWorker 在 Drain 阶段仍须维持必要的串口收发能力；不得过早停止 TX/RX。
- 当前代码的调用方向是 Worker 后台任务调用 `RequestBroker.execute()`；Broker 不依赖 Worker 或串口。因此 SQLite close 必须晚于所有可能调用 Broker 的 Worker 任务退出。
- **关键顺序约束**：Worker 先关闭入向/出向业务任务接纳，并 Drain 所有停机前已接纳的 Worker 任务；此期间 Broker 仍允许这些已接纳任务进入并完成 `execute()`。随后停止 Worker 主循环、在 Worker 自身 finally 中关闭串口，并 Join 确认 Worker 及其受管子任务全部退出。只有此后才调用 `RequestBroker.begin_shutdown()`，再 Drain heartbeat/active execute 并 close SQLite。这样从生命周期上保证没有 Worker 线程会在 SQLite close 后再次调用 Broker。
- 不得在 Worker 尚有“已接纳但尚未进入 execute()”的任务时提前关闭 Broker admission；否则这些任务会被错误拒绝，或需要引入显式 Broker admission lease/reservation 机制。当前设计优先采用“Worker 完整退出后再关闭 Broker admission”的顺序，不额外引入 lease。
- 若实现发现实际调用依赖关系与上述顺序不符，应在 PR 中调整子阶段顺序并补充依赖图，不能仅靠延长超时掩盖竞态。

## 6. HTTP Server 与 AgentExecutionRelease 线程

### 6.1 两阶段停机接口

建议将 HTTP Server 停机拆分为：

- `begin_shutdown()`：幂等地设置永久 shutdown gate、停止接受新连接/请求，并设置共享 `shutdown_event`。
- `wait_for_shutdown(timeout)`：等待 serve 线程、活动 Handler、受管后台线程结束；超时返回结构化未完成项，不清除 shutdown gate。
- `stop(timeout)` 可保留为兼容包装，但内部必须遵循上述单向语义。

### 6.2 后台释放线程可中断等待

`AgentExecutionRelease-*` 不能继续使用一次性、不可中断的长时间 `RequestTracker.wait(request_id, None)`。对于可能持续 60–300 秒的远端请求：

1. Server 创建共享 `shutdown_event`，在线程启动时传入。
2. 线程采用短间隔轮询或可中断等待：每轮先检查请求最终状态，再调用 `shutdown_event.wait(poll_interval)`。
3. 收到 shutdown 信号后立即停止等待并退出；不得强杀线程。
4. 如果远端结果尚未确认，保持 Agent 执行预留，不得误调用 `end_execution`。保留现有 TTL/持久化保守释放策略。
5. 线程退出前不得再访问 SecurityStore；Server 只有在 Handler 和所有受管后台线程均退出后，才可关闭自己拥有的 SecurityStore。

线程必须通过受管注册表启动和回收，不能只依赖 daemon 线程。线程启动、退出均应在锁保护下更新注册表/计数，避免关闭过程漏计刚创建的线程。

## 7. SerialWorker 停机协议与串口边界

建议提供幂等接口：

- `begin_shutdown()`：切换至 QUIESCING，关闭新业务任务入口，通知文件传输按协议中止。
- `wait_for_idle(timeout)`：等待已接受的后台任务、请求处理和文件传输达到可安全停止状态。
- `stop(timeout)`：在 Drain 条件满足后请求主循环退出，并等待 Worker 线程完成。

### 7.1 begin_shutdown 阶段

- 原子地关闭 Worker 的入向业务接纳闸门。进入 QUIESCING 后，`_handle_incoming_frame()` 收到新的对端业务请求帧（至少包括 `SHELL_EXEC`、`FS_REQUEST`/RFS、`EDA_EXEC` 及其他会创建业务处理任务的帧）时，不得再拉起新的业务处理线程；应按协议返回明确的 shutting-down 拒绝响应，或在协议不支持拒绝响应时记录并丢弃，且不得认领/执行该请求。
- 同时拒绝新的本地出向 Shell、RFS、EDA、文件传输及其他业务任务；对调用方返回明确的 shutting-down 结果。
- Worker 在关闭接纳闸门前已接受、并已登记到后台任务注册表的任务属于 Drain 集合，必须允许其继续调用 `RequestBroker.execute()` 并完成或明确中止。任务登记与闸门关闭必须使用同一把锁或等价原子协议，避免“检查接纳状态”与“注册任务”之间的竞态。
- 通知正在进行的文件传输发出协议定义的 ABORT/取消控制帧，并唤醒等待传输 ACK/响应的线程。
- 继续运行 RX 循环和 `tx_high_queue` / `tx_low_queue` 的必要发送路径，让已接受任务的结果、ABORT 控制帧及必要的协议响应能够发出并接收。
- 不得在此阶段设置 `self.running = False`，也不得从 GUI/Coordinator 线程直接关闭 `self.ser`。
- 需要为等待 ACK、队列阻塞和任务等待设置可唤醒机制；收到 shutdown 通知后能退出等待，但不能丢弃仍必须发送的协议控制帧。

### 7.2 Drain 阶段

- 维护 Worker 自己创建的后台线程/任务注册表与活动计数，任务退出必须在 `finally` 中注销。
- 等待已接受任务完成；对无法完成的任务执行协议允许的取消/中止。
- 对无法确认远端是否执行完成的请求，标记为 `UNKNOWN`，不能伪造为成功或确定失败。
- 所有需要串口返回结果的任务结束或明确进入 UNKNOWN 后，才允许停止 RX/TX。

### 7.3 stop 与资源释放阶段

- Drain 满足后才设置停止主循环的标志（例如 `self.running = False`）。
- 串口关闭只能在 `SerialWorker.run()` 的 `finally` 清理路径或由 Worker 线程执行的等价机制中进行。
- 清理路径关闭串口句柄、停止 Worker 自有资源，并对仍未结束的 pending 请求执行准确的 fail/UNKNOWN 结算及等待者唤醒。
- GUI/Coordinator 线程只能请求停止并 Join/等待，不能直接操作 `self.ser.close()`。
- 如果 Worker Join 超时，报告 SHUTDOWN_BLOCKED，保持 Worker 仍拥有的资源，不强制终止线程。

## 8. RequestBroker 生命周期与 Drain

建议提供幂等接口：

- `begin_shutdown()`：在 Worker 已确认不会再产生新的 Broker 调用后，关闭新 execute admission gate。
- `wait_for_idle(timeout)`：等待活动 execute 和 heartbeat 线程结束。
- `close(timeout)`：仅在 idle 被确认后关闭 SQLite；超时返回失败且连接保持打开。

**调用顺序约束**：不能仅因为 GUI 已进入 QUIESCING 就立即调用 Broker 的 `begin_shutdown()`。Worker 在 QUIESCING 前已接收并登记、但尚未调度到 `execute()` 的任务，仍须能够进入 Broker。推荐由 Coordinator 先完成 Worker admission shutdown、Worker task Drain、Worker 主线程停止及 Join，再关闭 Broker admission。若未来改用 Broker admission lease，则必须证明 lease 覆盖任务从 Worker 接收到 Broker execute 登记的整个窗口，并增加确定性竞态测试。

实现要求：

1. 在锁保护下检查 admission 状态并登记 active execute，避免“检查仍可接收”与“开始关闭”之间的竞态。
2. 每个 execute 在 `try/finally` 中准确减少 active 计数并通知 Condition。
3. 每个 heartbeat 有明确退出信号和退出确认；不能仅因为 execute 函数返回就假定 heartbeat 已结束。
4. Broker 不得在 active execute 非零或 heartbeat 仍访问数据库时关闭连接。
5. `close()` 多次调用安全；已 CLOSED 时返回成功；正在关闭时并发调用不得重复 close。
6. Drain 超时不关闭 SQLite，不强杀执行器/heartbeat 线程，不丢弃尚未持久化的最终结果。

## 9. Qt GUI 异步协调与重入保护

### 9.1 closeEvent 约定

`AirBridgeMainWindow.closeEvent()` 必须使用明确的主窗口状态标志：

- `_shutdown_started`：是否已启动 Coordinator；
- `_shutdown_completed`：是否已完成全部停机并允许关闭窗口。

首次关闭请求：
1. 如果 `_shutdown_completed` 为 True，直接 `event.accept()`。
2. 否则 `event.ignore()`，禁用会创建新工作的 UI 操作。
3. 如果尚未启动，设置 `_shutdown_started = True`，启动唯一一个 Coordinator。
4. 关闭过程中再次触发 closeEvent，不启动第二个 Coordinator；提示或显示“正在停机中”。

Coordinator 必须在后台执行可能阻塞的 Drain/Join，不能阻塞 Qt GUI 主线程。结果通过 Qt Signal/Queued Connection 回到 GUI 主线程。

### 9.2 完成与阻塞

- 只有全部资源 owner 确认释放后，GUI 主线程才设置 `_shutdown_completed = True` 并调用 `self.close()`，第二次 closeEvent 才 accept。
- 如果 Coordinator 返回 SHUTDOWN_BLOCKED，GUI 保持窗口存活、保持交互禁用或仅开放诊断/重试操作；展示未完成组件及原因。
- 用户重试时复用同一 Coordinator/状态对象，或确保旧 Coordinator 已完全退出后再启动新的执行轮次；任何时刻最多一个停机执行轮次。
- `RemoteFileDialog.closeEvent()` 属于独立窗口事件，不应复用主窗口标志或错误拦截主窗口关闭流程。

## 10. 超时与诊断数据

每个阶段应有独立可配置的 timeout，默认值需在实现 PR 中根据现有操作时长确定，不在设计文档中硬编码未经压测验证的长超时。

停机结果至少包含：

- 总体状态：`STOPPED` / `SHUTDOWN_BLOCKED`；
- 当前阶段；
- 各组件状态与耗时；
- 未退出线程名称/标识；
- 未完成任务 ID / request ID（不记录敏感 token）；
- 资源状态（串口、HTTP listener、SQLite）；
- 超时原因及是否允许安全重试。

停机日志不得泄露 Agent token、认证凭据或 EDA 工程敏感数据。

## 11. 测试与验收标准

测试应以 Fake Serial、Fake Broker、临时 SQLite、随机本地端口及可控阻塞任务为主，不连接 Host B，不启动/关闭 Capture 或 Allegro。

| 类别 | 必须验证的行为 |
|---|---|
| HTTP admission | begin_shutdown 后新业务请求被拒绝；超时后 gate 不回滚 |
| HTTP Handler Drain | 活动 Handler 完成后资源关闭；超时保留关闭状态，可重试 |
| AgentExecutionRelease | shutdown_event 可打断长等待；线程退出后才关闭 SecurityStore |
| 未确认执行预留 | waiter 因 shutdown 退出时，不错误释放 Agent 执行预留 |
| SerialWorker admission | quiesce 后拒绝新的本地任务及对端入向业务帧；停机前已登记任务仍可完成 |
| SerialWorker TX/RX | Drain 阶段仍可收发完成响应及 ABORT 控制帧 |
| 串口所有权 | 只在 Worker 线程清理路径关闭 Fake Serial |
| Worker pending | 停机时等待者被唤醒；结果确定性不足时标记 UNKNOWN |
| RequestBroker admission | begin_shutdown 与 execute 并发时无新任务穿透 |
| Broker execute | Worker 已 Drain 且不会再产生新 execute 调用后关闭 Broker admission；active execute 结束后才允许关闭 SQLite |
| Broker heartbeat | heartbeat 全部退出后才关闭数据库 |
| 超时保护 | 超时不强杀线程、不关闭仍被使用的资源 |
| 幂等性 | 重复 begin_shutdown / stop / close 不重复释放、不崩溃 |
| Qt 重入 | 多次 closeEvent 只启动一个 Coordinator |
| Qt 完成放行 | 仅 `_shutdown_completed=True` 后 accept |
| 压力测试 | 多轮启动/连接/关闭后无残留受管线程、端口或串口句柄占用 |

推荐额外加入确定性竞态测试：使用 Event/Barrier 控制“任务刚登记”“heartbeat 刚启动”“HTTP waiter 刚注册”“串口发送队列刚入队”等时间点，再触发 shutdown，验证 admission gate 和资源释放无竞态。

## 12. 实施拆分与 PR 边界

建议以独立 PR 顺序推进，每个 PR 均从当时最新 `main` 建立分支：

### PR 1：RequestBroker 生命周期与 Drain
- admission gate、active execute 计数、Condition；
- heartbeat 停止/Join；
- close 仅在 idle 后关闭 SQLite；
- 单元测试及竞态测试。

### PR 2：SerialWorker 停机协议与资源释放
- begin_shutdown / wait_for_idle / stop；
- 后台任务注册表；
- 文件传输 ABORT 和 TX/RX Drain；
- run-finally 串口关闭、pending 结算；
- Fake Serial 集成测试。

### PR 3：HTTP Server 后台线程与 SecurityStore 回收
- 单向 admission gate；
- Handler 与 AgentExecutionRelease 线程统一注册/Drain；
- shutdown_event 可中断等待；
- 未确认请求预留策略测试；
- 最后关闭自有 SecurityStore。

### PR 4：GUI ApplicationShutdownCoordinator 与集成压测
- 异步关闭协调、重入保护、完成放行标志；
- 跨组件停机顺序；
- SHUTDOWN_BLOCKED 展示与重试；
- 多轮启动/关闭压力测试、文档更新。

PR 之间允许根据实际依赖调整接口，但不得破坏上述资源所有权、单向 quiesce 和“资源使用者退出后才能释放”的约束。每个 PR 单独 CI、单独验收，不将多个组件的大规模重构一次性合入。

## 13. CI 与实体机验收边界

- 所有单元/集成测试首先在 GitHub Windows Runner 上执行。
- Fake Serial / 临时数据库 / 随机端口测试不需要真实 EDA 软件。
- Host A 实体验收仅在 CI 通过后验证 AirBridge 自身串口释放、端口释放和反复启停。
- 不将 Host B Capture 现场作为 M2-1 测试依赖；不得为了测试停机而重启 Host B AirBridge 或 Capture。
- M2-1 不包含既有 10 套 Workflow 的并发治理；该工作单独建立轻量维护 PR，避免扩大生命周期改造范围。

## 14. 明确非目标与架构边界

- 不把 Capture/Allegro 启动、关闭、工程操作加入 AirBridge Core。
- 不新增远程关闭 Host A/Host B AirBridge 的协议命令。
- 不通过进程强杀、线程强杀规避资源回收问题。
- 不因停机将远端执行结果不确定的请求伪装成 FAILED 或 SUCCEEDED。
- 不改变 Host A 与 Host B 运行同一套 AirBridge 程序的原则。
- 不要求在 Host B 安装 Skills；EDA 生命周期仍属于 Host A Agent 环境中的独立 Skills。

## 15. 待审核事项

本设计提交审核前，重点请确认：

1. 单向 quiesce 与 SHUTDOWN_BLOCKED 的重试策略；
2. AgentExecutionRelease 使用 shutdown_event 中断等待且不释放未确认执行预留；
3. Qt closeEvent 的唯一 Coordinator、重入保护与 `_shutdown_completed` 放行；
4. SerialWorker 在 Drain 期间继续 TX/RX，且只在自身线程清理路径关闭串口；
5. RequestBroker 的关闭顺序与 Worker 后台任务依赖关系，包括已接纳但尚未进入 execute() 的任务；
6. 四个独立 PR 的拆分是否符合预期。

**本文件只定义设计和验收约束，不代表任何 M2-1 代码已经实施。**
