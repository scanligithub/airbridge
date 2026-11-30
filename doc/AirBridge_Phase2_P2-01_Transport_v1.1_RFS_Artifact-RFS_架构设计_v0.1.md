# AirBridge Phase 2 P2-01：Transport v1.1、RFS 与 Artifact-RFS 架构设计

**状态：** 已审阅定稿（Phase 2 实施基线）  
**文档版本：** v0.1  
**代码基线：** `main@9cf00aead3b08b96993774ce61208013e77c38d8`  
**基线日期：** 2026-11-30  
**范围：** TransportProvider v1.1、RFS 安全原语、七态/三态兼容、异步 Artifact-RFS、控制面/数据面分离、FakeProvider、重连与分层验收  
**变更性质：** 纯架构设计；本 PR 不修改运行时代码、测试、CI Workflow、EXE、Host A/B 配置或部署

---

## 0. 文档效力与决策状态

本文基于指定代码提交进行只读盘点，并定义 Phase 2 的目标架构和建议实施边界。本文中“当前”描述的是代码基线事实；“目标”“建议”“必须”描述拟议架构约束，不代表功能已经实现。

P2-01 本身不授权 P2-02 及后续代码变更。P2-02 至 P2-05 必须在本设计经项目负责人审阅定稿后分别启动，每个阶段独立 PR、独立 CI 和验收证据；合并前均需单独明确授权。

### 0.1 已确认的架构前置决策

1. AirBridge Core 继续保持领域无关；专业软件 API、对象模型和生命周期归独立 Skill。
2. Host A / Host B 使用同一套 AirBridge 程序；不引入专用 CaptureAgent / AllegroAgent。
3. TransportProvider v1.1、RFS、Artifact-RFS 和 FakeProvider 先建立清晰契约，再逐步接入真实运行时。
4. MCP STDIO 是短交互控制面；大文件数据面由 AirBridge 内部后台 Worker 执行。
5. RFS 新接口必须使用受控根目录标识和相对路径；旧绝对路径 GUI API 仅过渡兼容。
6. 超时、断线和重连不得自动重提非幂等操作；结果不明时保留原 request_id 查询，不能确认则返回 UNKNOWN。
7. CI / FakeProvider / Windows Frozen EXE 证据与 Host A/B 真实物理链路证据分层，不得互相替代。
8. 串口波特率、分片、窗口、重试和超时不得写死为 115200 或其他固定值；按实际链路能力配置或协商。

### 0.2 关键决策及审阅结论

| 编号 | 设计决策 | 审阅结论 |
|---|---|---|
| D-01 | v1.1 Python / JSON 两层契约 | **已审阅同意**：保留 v1.0 Python 字段和三态语义，JSON 线格式独立定义并显式映射 |
| D-02 | 新旧 RFS 通道边界 | **已审阅同意**：新 Provider/MCP RFS 强制 root_id + relative_path；旧 GUI API 暂留；Root Registry 仅本机管理员可改 |
| D-03 | 跨重启、跨串口重连的恢复范围 | **已审阅同意**：Phase 2 增加 Artifact 专用只读 TRANSFER_STATUS；通用 REQUEST_STATUS 留 Phase 3；候选 FrameType 号段仍须 P2-04 核查后分配 |
| D-04 | 控制面串行锁与取消帧 | **已审阅同意**：控制 RPC 短交互；取消控制帧进入高优先级队列，但不能中断已开始的 serial.write() |
| D-05 | Host A 本地 Artifact Staging Root | **已审阅同意**：Host A 上传源/下载目标同样受 local_root_id + relative_path 约束；控制与安全目录硬拒绝 |
| D-06 | RFS 修改操作关联与 move 边界 | **已审阅同意**：修改原语显式携带 request_id；move 仅限同一个 root_id |


---

## 1. 设计目标与非目标

### 1.1 目标

Phase 2 将当前分散的 Provider 契约、Core RFS、ABFP 文件传输和 Shell 异步执行能力整理成一致、可发现、可查询、可取消、可恢复的通用 Transport。

- 为 Skill 提供稳定的领域无关 TransportProvider v1.1。
- 以统一 request_id 关联请求、结果、权限所有权和审计。
- 在内部使用七态任务模型，同时兼容 v1.0 三态调用方。
- 将现有 RFS 原语安全地开放到 MCP / Provider。
- 建立独立版本化的 Artifact-RFS 协议族，支持大文件上传、下载、完整性验证、进度查询、定向取消和断点恢复。
- 通过 FakeProvider 的虚拟文件系统和故障注入先固定行为契约。
- 将 STDIO 控制交互与后台数据传输解耦。
- 明确 Host A 存活重连与 Host A 重启/串口重连的不同恢复能力。

### 1.2 非目标

- 不将 Capture、Allegro 或其他 EDA 生命周期放入 Core。
- 不在本阶段删除旧 GUI `/api/v1/fs/*` 路径。
- 不允许 MCP Agent 使用任意 Host B 绝对路径访问文件系统。
- 不通过远程 MCP / HTTP 接口创建、修改或删除 Host B 的 RFS Root Registry。
- 不把 Artifact-RFS 变成通用文件同步、版本控制或网络文件共享产品。
- 不承诺取消能打断已经开始的操作系统串口写调用。
- 不在 Phase 2 建设覆盖所有 Shell / EDA / 文件任务的跨 Host 通用持久化任务中心；该能力作为 Phase 3 的架构目标。
- 不以 FakeProvider 或托管 CI 通过宣称真实物理双机验收通过。

---

## 2. 当前 main@9cf00ae 基线与代码事实

### 2.1 基线说明

本设计的代码基线固定为 `9cf00aead3b08b96993774ce61208013e77c38d8`。该提交是 Phase 1.5 收口文档提交，运行时代码承接 Phase 1.5 合并后的代码树。仓库既有总体计划文档记录的 Phase 1.5 代码合并点为 `e4be51c05acb466cdb5c3c07976bc3282e19f161`；本次盘点使用更晚、明确指定的 `9cf00ae`，不将两者混称为同一个提交。

本次只读检查的关键文件：

- `skill/transport/contract.py`
- `skill/transport/airbridge_provider.py`
- `fs_engine.py`
- `http_api.py`
- `serial_worker.py`
- `protocol.py`
- `doc/README.md`
- `doc/AirBridge_通用架构建设方案与实施计划_v1.0.md`
- `doc/AirBridge_P1-05_RequestTracker_RequestBroker_ShellEngine_职责边界与恢复矩阵_v1.0.md`

### 2.2 当前 Provider 契约

`skill/transport/contract.py` 当前声明 `CONTRACT_VERSION = "1.0"`。Python `OperationResponse` dataclass 当前包含：

- `status: OperationStatus`，枚举为 `COMPLETED / ACCEPTED / UNKNOWN`
- `request_id: str`
- `success: Optional[bool]`
- `result: Optional[Mapping[str, Any]]`
- `error: Optional[str]`
- `provider_request_id: Optional[str]`
- `reason: Optional[str]`

`TransportProvider` 当前定义 `get_info()`、`get_capabilities()`、`shell_execute()`、`get_operation()` 和 `close()`。尚无 RFS 原语、异步 Artifact-RFS 接口、七态任务字段或取消接口。

`AirBridgeProvider` 目前通过 MCP STDIO 子进程访问 AirBridge Gateway，并将 JSON 中的 `state` 映射为三态；当前 Provider 实例创建 MCP STDIO Client，不能据此假定已具备自动重连和跨 Host 恢复能力。

### 2.3 当前 JSON 线格式

HTTP / MCP JSON 响应使用 `state` 字段（例如 `pending`、`accepted`、`unknown`、`unavailable`），并存在结构化错误对象 `error: {code, message, ...}` 的现有用法。它与 Python dataclass 的 `status` / `error: Optional[str]` 不是同一层字段定义。

因此 v1.1 必须分别定义 Python API 对象模型与 MCP/HTTP JSON 线格式；不能把 JSON 的 `state` 直接改名为 Python 的 `status`，也不能把结构化 JSON error 对象直接塞入旧的 Python `error: str` 字段。

### 2.4 当前 RFS

`FSEngine` 当前实现 drives、list、read、write、mkdir、remove、move、stat 等本地文件操作。HTTP API 的旧 `/api/v1/fs/*` 路由使用绝对 `path`，并按现有 `filesystem.read` / `filesystem.write` scope 授权。

当前 `FSEngine` 以 `os.path.abspath()` 规范化路径，没有受控根目录注册表，也没有完整的 traversal、符号链接/Junction、UNC、设备路径及 TOCTOU 防护。当前目录删除可能递归调用 `shutil.rmtree()`。因此旧接口不得直接作为新 MCP RFS 的安全实现复用或开放。

### 2.5 当前 ABFP 与文件传输

`protocol.py` 当前 ABFP 使用 16-bit payload length，`MAX_PAYLOAD_LEN = 65000`。现有帧类型包括旧 `FILE_START / FILE_CHUNK / FILE_END / FILE_ABORT / FILE_PULL_REQ`，RFS 的 `FS_REQUEST / FS_RESPONSE`，以及 Shell 帧 `SHELL_EXEC / SHELL_OUTPUT / SHELL_RESULT / SHELL_KILL / SHELL_LIST / SHELL_TASK_GET`。

`serial_worker.py` 的 GUI 文件传输采用实例级状态并与 Qt UI 信号耦合；当前没有独立 transfer_id、多传输隔离、持久化偏移、端到端 SHA-256 和完整的 HTTP/MCP 状态查询/定向取消闭环。

### 2.6 当前请求与恢复权威

P1-05 已明确当前没有跨 Host A / Host B、覆盖受理、执行、结果和恢复的统一持久化任务权威：

- AgentSecurityStore：Host A 的 request_id 所有权和安全记录。
- RequestTracker：Host A 内存中的请求等待者、关联和短期结果缓存。
- RequestBroker：Host B SQLite 请求去重及执行器返回记录。
- ShellEngine：Host B 当前 Shell 子进程任务对象及运行态。
- Runtime Adapter / Registry：请求分发，不是持久化任务状态权威。

RequestBroker 的持久化记录不等于已有可从 Host A 经 ABFP 调用的通用只读查询协议。Host A 重启后，不能仅凭本地 RequestTracker 重建远端任务结果。

---

## 3. TransportProvider v1.1 接口与双层契约

### 3.1 两层模型必须分开

v1.1 明确区分：

1. **Python Provider API / dataclass 层**：供 Python Skill 与 Provider 实现直接调用，采用 Python 类型、枚举和 dataclass。
2. **MCP / HTTP JSON 线格式层**：跨进程、跨语言和网络边界的数据契约，采用 JSON Schema，字段名和错误结构独立定义。

两层通过显式 serializer / parser 映射，不共享未经定义的隐式字段约定。

### 3.2 Python OperationResponse dataclass 扩展提案

为兼容 v1.0 调用方，保留现有字段及其顺序和语义：`status`、`request_id`、`success`、`result`、`error`、`provider_request_id`、`reason`。v1.1 仅在旧字段之后追加带默认值的新字段，避免破坏常见的位置参数构造方式。

建议增加：

| 字段 | Python 类型 | 默认值 | 语义 |
|---|---|---|---|
| `task_state` | `Optional[TaskState]` | `None` | 七态任务状态；缺省表示旧 Provider 未提供 |
| `contract_version` | `str` | 当前契约版本常量 | 响应对象所遵循的契约版本 |
| `error_detail` | `Optional[Mapping[str, Any]]` | `None` | 结构化错误详情；不替代旧 `error: Optional[str]` |
| `transfer_id` | `Optional[str]` | `None` | Artifact-RFS 传输生命周期标识，仅传输操作使用 |

要求：

- `status` 仍为 `OperationStatus` 三态；v1.1 不把它静默替换为七态。
- `success` 仍为可空 bool；`ACCEPTED` / `UNKNOWN` 通常为 `None`，终态成功为 `True`，终态失败/取消为 `False`。
- `error` 继续提供兼容文本摘要；`error_detail` 提供机器可读 code/message/retryability/context。
- `task_state` 是七态事实字段；若旧 Provider 无法给出七态，必须为 `None`，不能猜测。
- `transfer_id` 不替代 `request_id`。一个请求创建一个传输时，二者仍承担不同生命周期语义。
- 构造工厂方法需继续规范化 UUID request_id，并校验状态组合；旧工厂调用保持可用。
- `contract_version` 用于明确响应对象的契约版本，不能仅依赖 ProviderInfo 的版本字符串推断。

上述字段及类型是设计提案；P2-02 应以审阅定稿后的字段名和兼容测试为准。

### 3.3 MCP / HTTP JSON Schema 提案

MCP Tool 与 HTTP API 使用一致的公共响应 envelope，但各自的输入/输出 schema 应分别登记并验证。建议公共字段如下：

| JSON 字段 | 类型 | 必需性 | 语义 |
|---|---|---|---|
| `contract_version` | string | 必需 | 例如 `"1.1"` |
| `request_id` | UUID string | 操作响应必需 | 原始请求关联 ID |
| `state` | enum string | 必需 | 兼容三态的线格式字段：`completed / accepted / unknown` |
| `task_state` | enum string | 条件必需 | 七态；旧 Provider 或不适用响应可省略/为 null |
| `success` | boolean or null | 必需 | 终态成功/失败语义；受理中/未知为 null |
| `result` | object or null | 必需 | 操作结果 |
| `error` | object or null | 必需 | 结构化错误 `{code, message, retryable, details}` |
| `transfer_id` | UUID/string or null | 传输操作必需 | 传输实例标识 |

JSON 的 `state` 与 Python 的 `status` 是显式映射关系，而不是同名字段。线格式中 `error` 是结构化对象；Python 侧通过 serializer 映射到兼容文本 `error` 和结构化 `error_detail`。

JSON Schema 还需约束：

- UUID 格式、字符串长度、对象深度、数组数量和 payload 上限。
- 不允许通过未声明的字段改变权限、root registry 或执行策略。
- 错误 code 使用稳定机器标识；message 仅供诊断，不作为程序分支依据。
- HTTP 状态码与业务 `state` 分开：HTTP 4xx/5xx 不自动代表远端任务是否执行；如已受理但响应生成失败，必须保留 request_id 并按 UNKNOWN/查询语义处理。
- MCP 工具结果不得输出任意本机绝对路径或 Root Registry 管理信息。

### 3.4 七态任务模型与三态兼容

七态：

- `ACCEPTED`：服务端已接受请求，尚未确认开始执行。
- `RUNNING`：执行已开始。
- `SUCCEEDED`：执行成功终态。
- `FAILED`：执行失败终态。
- `CANCEL_REQUESTED`：取消已请求，尚未确认停止。
- `CANCELLED`：已确认取消终态。
- `UNKNOWN`：无法确认任务是否执行或其最终结果。

建议三态映射：

| 七态 `task_state` | 三态 `status/state` | `success` | 说明 |
|---|---|---:|---|
| ACCEPTED | ACCEPTED / accepted | null | 已受理 |
| RUNNING | ACCEPTED / accepted | null | 执行中仍属非终态 |
| CANCEL_REQUESTED | ACCEPTED / accepted | null | 取消请求未确认 |
| SUCCEEDED | COMPLETED / completed | true | 成功终态 |
| FAILED | COMPLETED / completed | false | 失败终态 |
| CANCELLED | COMPLETED / completed | false | 取消终态，不代表成功 |
| UNKNOWN | UNKNOWN / unknown | null | 结果不可确认 |

**COMPLETED 只表示任务已终结，不表示成功。** 调用方必须检查 `success` 与 `task_state`。取消请求与取消确认是两个阶段；发出取消请求不得直接将状态改成 CANCELLED。

建议合法状态迁移由任务执行权威验证；终态不可回退。若进程/链路故障导致状态无法可靠恢复，使用 UNKNOWN，不伪造 FAILED 或 CANCELLED。

### 3.5 Capability 声明

Provider 通过能力发现声明可用接口，不要求每个 Provider 实现所有能力。建议能力命名按功能分组：

- `shell.execute`、`shell.status`、`shell.cancel`
- `rfs.roots.discover`、`rfs.stat`、`rfs.list`、`rfs.read`、`rfs.write`、`rfs.mkdir`、`rfs.move`、`rfs.delete`
- `artifact.upload`、`artifact.download`、`artifact.status`、`artifact.cancel`、`artifact.resume`
- `operation.status`、`operation.idempotency`

能力发现应包含版本、限制和可选参数，例如最大单次读大小、最大 Artifact 大小、支持的校验算法、并发传输数、是否支持断点恢复。缺失能力必须明确返回 UnsupportedCapability，不得静默模拟成功。

---

## 4. 请求关联、幂等、去重与结果查询

### 4.1 ID 职责

- `request_id`：调用方生成的 UUID，标识一次逻辑操作；跨重试、查询和重连保持不变。
- `provider_request_id`：Provider 内部或下游系统的关联 ID，可选；不替代 request_id。
- `task_id`：若未来统一任务模型使用，标识任务实体；不与 request_id 混用。
- `transfer_id`：Artifact-RFS 传输生命周期 ID；传输任务创建后由可信端生成并返回。

同一 request_id 重复提交时，服务端必须校验请求类型和规范化 payload digest：相同 ID + 相同 payload 返回原请求记录；相同 ID + 不同 payload 拒绝并记录冲突审计。

### 4.2 超时与响应丢失规则

1. 客户端发送请求前生成并持久保留 request_id。
2. 等待超时不等于执行失败，也不等于服务端未收到请求。
3. 客户端先使用原 request_id 调用只读状态查询。
4. 只有服务端明确声明并通过测试验证请求去重语义时，才允许使用原 request_id 重放相同 payload。
5. 不得因超时自动生成新 request_id 再提交同一非幂等操作。
6. 若查询路径不可用或权威状态无法给出结论，返回 UNKNOWN，保留 request_id 和原因。
7. 不以“没有本地缓存记录”推断“远端没有执行”。

### 4.3 请求记录与结果保留

P2-02 先在 FakeProvider 中定义去重和状态查询行为。真实 Host B RequestBroker 持久化策略、记录保留期限、容量限制、过期任务 UNKNOWN 化及跨版本迁移，应在 P2-04/P2-05 设计与实现中细化。不得在本阶段假定现有 Host B SQLite 记录已经可经 ABFP 远端读取。

---

## 5. 七态状态、取消和结果语义

### 5.1 任务状态权威

每个任务必须有明确的状态权威。Host A 的 RequestTracker 是本机等待者/关联状态，不是 Host B 执行事实权威。Host B 的执行器/任务存储是 Host B 任务状态的权威来源。客户端缓存只用于展示和恢复线索，不得覆盖服务端权威状态。

### 5.2 取消协议

取消请求必须是独立控制操作，使用原 task/request/transfer 标识并返回取消受理状态。执行器确认已停止后才转为 CANCELLED。若取消请求与完成竞态，最终状态按权威执行结果确定：可能已 SUCCEEDED/FAILED，也可能 CANCELLED；不得因收到 cancel 请求就假定任务已停止。

### 5.3 查询与执行分离

状态查询是只读操作，不得隐式重新执行、恢复或重新排队任务。恢复传输是有明确 transfer_id 和已验证偏移的传输控制操作，不得等价为重新创建一个全新 Artifact 上传任务。

---

## 6. RFS 安全模型：Root Registry 与路径解析

### 6.1 新旧 RFS 通道严格分离

Phase 2 定义两条不同接口：

**新 v1.1 RFS 通道（MCP Gateway / TransportProvider）**

- 所有文件操作必须使用 `root_id + relative_path`。
- 不接受调用方传入任意绝对路径、盘符、UNC、设备路径或工作目录外路径。
- 通过细粒度权限控制每种操作。
- Root Registry 只允许 Host B 本机管理员在本地配置；远程只能只读发现获准暴露的 root_id 与有限元数据。
- 不提供远程新增、删除、重映射或修改 root 的 API / MCP Tool。

**旧 GUI / 遗留兼容通道（`/api/v1/fs/*`）**

- 当前 `RemoteFileDialog` 等桌面 GUI 仍使用绝对 path 的现状可暂时保留。
- 冻结中的旧 `orcad-capture` 等遗留调用继续走原兼容路径，直至替代方案覆盖并完成独立验收。
- 旧路径不得被新 TransportProvider v1.1 或 MCP Gateway 作为新 RFS 原语转发/包装。
- 旧路径的兼容保留不代表其满足 v1.1 Root Registry 安全模型；继续受旧 scope、审计和现有策略约束。
- 旧路径退役必须单独盘点调用方、迁移和回归，不纳入 P2-01/P2-02。

### 6.2 Root Registry 配置权威

Root Registry 是 Host B 本机安全配置，不是 Agent 可管理资源。

- 由 Host B 本机管理员通过受信任的本机管理方式显式配置。
- 每个 root 分配稳定、不可由远端重绑定的 `root_id`。
- 配置至少包含 root_id、规范化绝对根路径、启用状态、允许操作策略、可选容量限制和配置版本。
- MCP / HTTP 仅能只读发现被授权可见的 root 元数据；不返回敏感绝对路径，除非另有明确本机管理权限且确有必要。
- 远程请求不得携带 root 的绝对路径来覆盖服务端映射。
- 配置变更需本机审计；删除/禁用 root 不得静默改变正在执行的传输目标，应拒绝新任务并使在途任务进入可解释状态。
- Root Registry 缺失、损坏或配置不明确时 fail closed，不回退到任意文件系统访问。

### 6.3 细粒度权限

建议新 RFS scope：

| Scope | 权限 |
|---|---|
| `fs.roots.read` | 发现授权可见的 root_id 和非敏感元数据 |
| `fs.read` | stat / list / read |
| `fs.write` | write / mkdir |
| `fs.move` | move / rename |
| `fs.delete` | 删除单个文件或空目录 |
| `fs.delete_recursive` | 显式授权递归删除；默认不授予 |
| `artifact.upload` | 创建并向受控 root 写入 Artifact |
| `artifact.download` | 从受控 root 读取 Artifact |
| `artifact.cancel` | 取消所属或被策略授权的传输 |

Scope 检查必须在服务端执行，并同时检查 Agent 身份、请求所有权、root 策略和操作类型。旧 `filesystem.read/write` 不自动映射为所有新 scope；迁移时应 fail closed，并为旧客户端设置明确兼容边界。

### 6.4 路径规范化与边界检查

输入相对路径统一使用明确的分隔符和编码规则。解析时至少拒绝：

- 空路径（仅在操作语义明确允许 root 本身时例外）。
- `.` / `..` 穿越段、编码后穿越、重复分隔符混淆。
- 绝对路径、盘符前缀、UNC、Win32 设备命名空间（如 `\\?\`、`\\.\`）。
- Alternate Data Streams（ADS）等未明确支持的 NTFS 路径语法。
- 保留设备名、尾随点/空格等 Win32 规范化歧义。
- 通过符号链接、Junction、挂载点或重解析点跳出 root 的路径。
- 未经策略允许的硬链接或其他可绕过根目录语义的对象。

不能只通过字符串前缀判断路径是否位于 root 内。路径解析必须结合规范化后的文件系统对象和实际打开句柄进行边界验证。

### 6.5 Windows reparse point 与 TOCTOU

Windows 下路径检查与后续打开/删除之间存在 TOCTOU 竞态。仅先调用 `realpath` / `abspath` 再按路径操作，不构成完整安全保证。

P2-03 应评估并采用适当的 Win32 原生句柄路径：

- 通过句柄查询最终路径和文件身份，而不是仅信任输入字符串。
- 打开时使用适当的 reparse-point 控制标志，逐级验证目录组件。
- 验证最终对象仍位于已注册 root 的文件系统边界内。
- 对写入采用受控临时文件 + 原子替换策略，并处理目标文件被替换的竞态。
- 删除/移动操作在验证对象句柄、类型、父目录和权限后执行；不能跟随不可信 reparse point。
- 对无法安全验证的文件系统类型、权限或竞态场景拒绝操作并返回稳定错误码。

具体 Windows API、句柄共享模式、卷边界策略和支持的文件系统范围需在 P2-03 技术设计与测试中确定；P2-01 不宣称上述机制已经实现。

### 6.6 删除语义

- `fs.delete` 默认只删除文件或空目录，不递归。
- 递归删除必须同时具有 `fs.delete_recursive` scope、明确请求参数和服务端策略允许。
- 对 root 本身、root 的父目录、卷根目录和系统目录永远拒绝。
- 删除前检查对象类型、链接/reparse 属性、root 边界和审计上下文。
- 大规模递归删除需设置项目级对象数/深度/时间上限，并支持可审计的拒绝结果；不提供隐式“强制删除”。

### 6.7 Host A 本地 Artifact Staging Root

Artifact-RFS 是双端文件访问能力，安全模型不能只约束 Host B。Host A 上发起 MCP/Agent 请求的本地源文件（上传）和本地目标文件（下载）也必须经过受控根目录。

- Host A 配置独立的本地 Artifact Staging Root Registry；每个条目使用稳定 `local_root_id` 和相对路径。Registry 只能由 Host A 本机管理员通过本机受信任管理方式配置，远程 API/MCP 只允许读取经授权的非敏感元数据，严禁远程动态注册、删除或重映射。
- MCP/Agent 不得向 `TRANSFER_CREATE` 传入 Host A 任意绝对路径、盘符、UNC 或设备路径。上传源路径必须是 `local_root_id + relative_path`；下载目标路径也必须是 `local_root_id + relative_path`。
- 上传方向：Host A 从本地受控 staging root 读取源文件，Host B 向 Host B 的 `root_id + relative_path` 写入。下载方向：Host B 从其受控 `root_id + relative_path` 读取，Host A 仅向本地受控 staging root 写入。
- Staging root 应由管理员显式选择并限制用途；不得默认将用户配置目录、整个用户 Profile 或磁盘根目录暴露给 Agent。建议使用独立的专用工作目录，而不是复用 AirBridge 程序控制目录。
- 明确拒绝访问 `%LOCALAPPDATA%\\AirBridge\\` 控制与安全目录及其所有后代，包括 `gateway.json`、`agent_security.sqlite3`、`gateway_audit.sqlite3`、凭据/密钥材料、运行配置、日志和更新/启动脚本。即使本地配置误把这些位置登记为 staging root，也必须由独立 deny rule 拦截；不得因 root 注册而覆盖该拒绝规则。
- Host A 本地 root 的读/写策略按传输方向分离：上传只需被授权的源文件读取能力，下载只需被授权的目标目录写入能力；不得把一次上传授权扩大为任意本地读取，或把下载授权扩大为控制目录写入。
- Host A 路径解析应采用与 Host B 同等级别的 traversal、符号链接/Junction/reparse point、UNC、设备路径、ADS、路径规范化及 TOCTOU 防护。上传应从经验证的文件句柄读取并校验源文件身份/大小；下载应在受控目录内写临时文件，校验 SHA-256 后原子提交。
- Host A 和 Host B 的 Root Registry 分别由各自本机管理员管理；同一 AirBridge.exe 不意味着两台主机共享根目录配置或信任边界。Host A 的绝对路径和敏感控制目录结构不得泄漏到 Host B 或 MCP 响应。

P2-03 的路径安全工作必须同时覆盖 Host A staging roots 与 Host B RFS roots；P2-04 的 Artifact Worker 必须按传输方向分别解析并验证本地源端和目标端。

---

## 7. RFS 通用原语与 MCP 工具

### 7.1 原语集合

建议 v1.1 RFS Provider 接口：

- `roots_list()`：只读发现当前调用方可见的 root。
- `stat(root_id, relative_path)`
- `list(root_id, relative_path, cursor?, limit?)`
- `read(root_id, relative_path, offset?, length?, encoding?)`
- `write(root_id, relative_path, content, request_id, mode="create", expected_version=None)`
- `mkdir(root_id, relative_path, request_id, parents=false)`
- `move(root_id, source_relative_path, destination_relative_path, request_id, expected_version=None)`
- `delete(root_id, relative_path, request_id, recursive=false)`

上述修改原语必须显式携带调用方生成并规范化的 UUID `request_id`；相同 request_id 与相同规范化 payload 返回原操作记录，相同 request_id 与不同 payload 必须拒绝并审计。参数名和可选参数默认值是接口提案，最终以 P2-02 契约测试定稿。

`move` 只允许在同一个 `root_id` 内移动/重命名；不支持跨 `root_id` 移动。跨 root 的文件搬运必须作为独立 Artifact-RFS 传输执行，并分别检查源 root 读取与目标 root 写入权限、内容完整性和目标冲突策略，不得通过单一 move 操作绕过两个 root 的权限边界。

每个修改操作应支持 request_id、幂等校验和审计。对于大文件 read/write，RFS 原语只负责元数据或受限小内容；大文件必须走 Artifact-RFS，不能把完整文件 Base64 塞进一次 MCP JSON 请求。

### 7.2 MCP 工具边界

建议 MCP Gateway 公开与原语一一对应的工具，名称以 P2-03 定稿为准。所有工具：

- 只接受 root_id 和相对路径。
- 根据具体操作校验对应细粒度 scope。
- 对 read/list 设置分页和大小限制。
- 不提供任意绝对路径参数。
- 不提供 Root Registry 写入工具。
- 对写入、移动和删除保留 request_id、审计和结果查询能力。
- 未通过路径安全实现及负向测试前，不得向 MCP Agent 暴露写入/删除能力。

### 7.3 版本与错误

RFS 请求需声明 contract_version 或通过协商版本确定。错误 code 至少区分：ROOT_NOT_FOUND、ROOT_DISABLED、PATH_INVALID、PATH_OUTSIDE_ROOT、REPARSE_POINT_DENIED、PERMISSION_DENIED、NOT_FOUND、ALREADY_EXISTS、NOT_DIRECTORY、IS_DIRECTORY、SIZE_LIMIT、CONFLICT、IO_ERROR、UNSUPPORTED_OPERATION。

错误 message 不得泄漏未授权绝对路径、Token、内部凭据或不相关文件内容。

---

## 8. Artifact-RFS 独立协议族

### 8.1 协议隔离原则

Artifact-RFS 使用独立、带版本号的消息类型与传输任务模型。旧 GUI 文件帧 `FILE_START / FILE_CHUNK / FILE_END / FILE_ABORT / FILE_PULL_REQ` 保持兼容，不默认复用或改变其语义。

Artifact-RFS 的命名、版本协商和消息 envelope 应显式标识协议族版本。所有帧必须受 ABFP `MAX_PAYLOAD_LEN` 上限约束。

### 8.2 标识与生命周期

- 创建上传/下载操作时，客户端提供唯一 request_id。
- 受理后由服务端生成 transfer_id，并返回 `ACCEPTED + transfer_id`。
- request_id 负责逻辑操作关联、去重和结果回查。
- transfer_id 负责分片、窗口、进度、取消、恢复和清理。
- 一个 transfer_id 绑定唯一的方向、Host B 端 `root_id + relative_path`、Host A 端 `local_root_id + relative_path`（仅在相应方向适用）、预期大小、SHA-256、所有者、创建请求和策略快照。
- Host A 本地端点只由 Host A Worker 使用；不向远端或 MCP 响应泄漏 Host A 绝对路径。Host B 只接收其执行所必需的远端 root/path 信息。
- transfer_id 不允许跨 Agent 或跨 root 复用；所有状态查询/取消必须做请求所有权与 scope 检查。

### 8.3 传输创建与控制

建议逻辑操作：

1. `TRANSFER_CREATE`：校验 scope、root/path、配额和元数据；建立任务后立即返回 `ACCEPTED + transfer_id`。
2. `TRANSFER_STATUS`：只读查询状态、偏移、速率/进度、最近错误和完整性验证结果。
3. `TRANSFER_CANCEL`：定向请求取消指定 transfer_id。
4. `TRANSFER_RESUME`：在校验传输所有权、文件身份、偏移和摘要后恢复既有 transfer_id。
5. `TRANSFER_FINALIZE`：完成数据接收、验证长度和 SHA-256，再以原子提交方式使目标文件可见。
6. `TRANSFER_CLEANUP`：清理已过期的临时数据和终态元数据，保留必要审计摘要。

这些是逻辑消息/操作名，不要求一一对应为单独 ABFP 帧；实际帧分组、应答关联和窗口控制由 P2-04 协议细化。

### 8.4 分片、窗口与流控

- 每片大小不得超过当前协商出的 ABFP 有效载荷上限；当前源码常量为 65000 bytes，但未来需按协议头、元数据封装和实际链路预算计算可用净载荷。
- chunk 序号与字节偏移都应校验；重复 chunk 必须具备幂等处理语义。
- ACK/NACK 应明确确认范围、缺片、窗口和错误原因。
- 窗口大小、并发传输数、分片大小、超时和重试间隔根据链路能力、吞吐、往返时延、内存预算和失败率配置/协商。
- 不将 115200 baud 或固定窗口/分片大小写入协议假设。
- 重试必须绑定 transfer_id、chunk offset/sequence 和内容摘要；不能将一次传输恢复误当成新传输。
- 多传输必须互相隔离，不能依赖 SerialWorker 实例级单任务全局状态。

### 8.5 完整性与原子提交

- 每个 Artifact 必须有预期字节长度和 SHA-256。
- 每个 chunk 可附加局部校验；最终必须验证整个文件 SHA-256。
- 接收端先写入 root 内受控临时文件；验证完成后再原子替换/提交最终目标。
- 失败、取消或断线的临时文件不得被当作最终文件展示。
- 对已有目标文件的覆盖必须有明确冲突/版本策略，不能静默覆盖。
- MD5 仅作为旧 stat 兼容信息，不作为 Artifact-RFS 完整性证明。

### 8.6 断点续传与清理

恢复必须检查：

- transfer_id 仍存在且属于当前 Agent/授权主体。
- 原 root_id 和相对路径仍有效且配置版本未发生不兼容变化。
- 目标/源文件身份、大小、修改时间或内容摘要符合恢复策略。
- 已确认偏移/块集合来自服务端持久化状态，不采信客户端自行报告的“已完成”偏移。
- 传输未进入不可恢复终态，临时文件仍可验证。

Host B 重启后若无法验证临时文件与状态元数据的一致性，应返回 UNKNOWN 或不可恢复错误，不能假装续传成功。清理策略应有期限、容量上限、审计与管理员本机维护入口。

### 8.7 Worker 生命周期

Artifact Worker 属于 AirBridge 后台数据面，不依赖 Qt UI 对象、窗口信号或 GUI 生命周期。其创建、关闭、异常、重启恢复、并发限制和资源释放必须有明确所有权及测试。

P2-04 必须独立处理 Worker 的 drain/stop 语义；不得假定 Phase 1.5 已解决 SerialWorker / RequestBroker 的关闭生命周期缺口。

---

## 9. 控制面与数据面分离、调度与取消边界

### 9.1 MCP STDIO 控制面

MCP STDIO 只承担短交互：

- 能力与 Root 元数据只读发现。
- RFS 元数据和受限小内容操作。
- 创建上传/下载任务并取得 `ACCEPTED + transfer_id`。
- 传输进度/状态查询。
- 取消和恢复请求。
- Shell 任务创建、状态查询和取消请求。

MCP 不逐片转发大文件，不持有一个长时间阻塞的 JSON-RPC 调用等待整文件完成。

### 9.2 McpStdioClient 复用与请求锁

当前 `McpStdioClient` 通过实例内 `_request_lock` 串行化 JSON-RPC 请求/响应交换。目标架构复用长生命周期 McpStdioClient / Provider 实例，避免每个 chunk 启动一个 EXE 或创建一条 STDIO 子进程。

Artifact-RFS 的创建操作只提交任务元数据并快速返回；进度查询和取消也应是短控制交互。分片数据在 AirBridge 后台 Worker 与 ABFP 数据面之间传输，不经同一个 STDIO JSON-RPC 锁逐片往返。因此这些控制调用不会因等待完整文件传输而长时间占用 `_request_lock`。具体超时、并发调用队列和重连行为仍需 P2-05 在 Frozen EXE 中验证。

### 9.3 ABFP 高优先级控制调度

Artifact-RFS 的取消、状态查询所需控制消息，以及 Shell 取消控制消息，应纳入 ABFP 高优先级控制队列（当前实现可参考 `tx_high_queue`），与低优先级数据 chunk 分离。队列调度应避免数据面长期占满控制面带宽，并定义公平性/饥饿保护。

**诚实的取消边界：** 高优先级队列只能优先安排下一条待写帧；它不能中断已经开始执行的底层 `serial.write()`，也不能保证正在进行的 OS/USB 驱动调用被抢占。取消请求在写操作完成后才能获得发送机会。协议应区分“取消已排队”“取消已发送”“远端已确认取消”和“任务已终结”。

### 9.4 背压与资源限制

Worker 必须对每条链路实施有界队列、并发传输限制、内存/磁盘配额、速率控制和可观测指标。控制帧优先不代表数据面无限制；在链路拥塞时应暂停/缩小窗口，而不是无限积压 chunk。

---

## 10. FakeProvider、虚拟文件系统与故障注入

### 10.1 目标

FakeProvider 是 P2-02 的第一实现目标，用于先固定 Provider v1.1 API、状态机、RFS 和 Artifact-RFS 的外部可观察语义，不触碰 AirBridge 运行时。

### 10.2 虚拟文件系统

FakeProvider 提供内存或临时目录驱动的虚拟 Root Registry：

- root_id 与相对路径解析。
- 文件/目录 stat、list、read、write、mkdir、move、delete。
- 文件大小、权限、只读 root、冲突和容量限制。
- 与真实 Provider 相同的错误 code、响应 envelope 和 request_id 语义。
- 测试结束可确定性清理，不读取宿主机任意路径。

FakeProvider 不得通过直接暴露宿主机任意绝对路径来模拟 RFS。

### 10.3 故障注入模型

至少覆盖：

- 请求发送前失败、服务端受理后响应丢失。
- 重复 request_id + 相同 payload、重复 request_id + 不同 payload。
- ACCEPTED/RUNNING/终态之间的延迟和乱序通知。
- 查询暂时不可用、状态 UNKNOWN、记录过期。
- 分片丢失、重复、乱序、损坏、ACK 丢失。
- 上传/下载中途断开、Worker 崩溃、FakeProvider 重启。
- cancel 与成功/失败完成竞态。
- SHA-256 不匹配、磁盘空间不足、目标冲突。
- 多 Agent 权限隔离、跨 root 访问拒绝、递归删除 scope 缺失。
- 并发传输、公平性、背压和控制帧优先级。

故障注入必须确定性、可复现，并允许测试指定故障发生阶段/次数。

---

## 11. AirBridgeProvider 生命周期、STDIO 重连与两级恢复

### 11.1 Provider 生命周期

AirBridgeProvider 是长生命周期 Provider。正常操作复用一个 MCP STDIO Client 和 AirBridge.exe 子进程；不按每个 RFS 操作或每个分片启动子进程。

Provider close 应停止接受新请求，按定义的超时和 drain 策略处理在途控制调用，再关闭 STDIO 子进程。Worker 的生命周期由 AirBridge 运行时拥有，不因 Skill 侧 Provider 对象被关闭就被错误地假定为远端任务已取消。

### 11.2 Level 1：Host A 存活，仅 STDIO 子进程断开/重连

这是 Phase 2 Provider 可首先覆盖的恢复范围：

- Host A AirBridge 进程和本机持久化状态仍存活。
- 仅 MCP STDIO 子进程退出、崩溃或需要重新建立。
- Provider 重建连接并重新读取 ProviderInfo / capabilities。
- 对每个在途操作使用原 request_id 查询状态。
- 若查询确认已受理/运行/终结，恢复对应状态；若无法确认则 UNKNOWN。
- 不自动创建新 request_id，不因 STDIO 重连自动重放执行请求。

这一层依赖 Host A 仍持有的关联信息和 Host B 当前可查询的状态能力；必须区分“Provider 能重新连上”与“任务结果可恢复”。

### 11.3 Level 2：Host A 进程重启或串口断线后跨机恢复

Host A 重启会丢失当前 RequestTracker 内存；串口断线可能使 Host A 暂时无法查询 Host B。P1-05 已指出当前没有通用跨 Host RequestBroker 状态回查帧。

**本设计建议采用分阶段方案：**

- **Phase 2（P2-04）：** 为 Artifact-RFS 增加只读远端 `TRANSFER_STATUS` 查询能力，使 Host A 在 Host B 仍运行且串口恢复后，能凭持久化的 transfer_id 回捞传输状态和已确认偏移。它是 Artifact-RFS 专用恢复入口，不扩展为通用 Shell/所有任务查询。
- **Phase 2 帧分配审查：** 可评估为 Artifact-RFS 分配独立 ABFP FrameType 号段，例如候选 `0x40–0x4F`；该号段仅是提案，必须在 P2-04 核对完整协议注册表、旧版本兼容和能力协商后才能分配。不得在 P2-01 假定该范围已被正式保留。
- **Phase 3：** 将通用 `REQUEST_STATUS` / RequestBroker 跨 Host 查询、持久化任务关联和 Shell 等通用任务重启恢复纳入统一任务存储设计。Phase 2 不通过一个临时通用帧把所有任务持久化问题混入 Artifact-RFS。
- 若 Host B 自身重启，Artifact Worker 必须依据持久化 transfer 元数据和临时文件验证恢复；不能安全恢复则 UNKNOWN/不可恢复，不得虚报偏移或结果。
- 若 Host B 当前不可达，客户端保留原 request_id/transfer_id，显示 UNKNOWN 或暂时不可查询；链路恢复后再执行只读查询，不重提创建请求。

### 11.4 恢复信息持久化

Artifact-RFS 至少需要持久化 transfer_id、原 request_id、所有者、root_id、相对路径、方向、预期长度、SHA-256、确认偏移/块状态、临时文件身份、状态、错误摘要、创建/更新时间和协议版本。敏感内容、Token 和文件正文不写入普通审计日志。

---

## 12. MCP Gateway 工具与 HTTP API 边界

### 12.1 MCP 工具分组

建议按控制面语义分组（最终工具名由 P2-03/P2-04 确定）：

- Discovery：Provider capabilities、RFS roots（只读）。
- RFS：stat/list/read/write/mkdir/move/delete。
- Artifact：upload/download create、status、cancel、resume。
- Shell：execute、status、cancel。
- Common：原 request_id 的 operation status（仅当 Provider/服务端声明支持）。

工具描述必须明确同步/异步、scope、最大输入/输出、幂等、超时与 UNKNOWN 行为。

### 12.2 JSON 与 Python 对象映射

MCP Gateway 和 HTTP API 对外始终遵循第 3.3 节 JSON Schema；Python Provider 内部遵循第 3.2 节 dataclass。映射层负责：

- Python `OperationStatus` ↔ JSON `state`。
- Python `TaskState` ↔ JSON `task_state`。
- Python `error` 文本 + `error_detail` ↔ JSON 结构化 `error`。
- Python `transfer_id` ↔ JSON `transfer_id`。
- 兼容旧工具调用方缺失 v1.1 字段的情况。

不得在 HTTP/MCP handler 中临时拼装与 Provider dataclass 不一致的另一套语义。

### 12.3 授权与请求所有权

每个工具在服务端校验 Agent Token、细粒度 scope、request_id 所有权、root_id 访问策略、速率/配额和审计。客户端声明的 skill_id、root 路径或 transfer 所有者不能覆盖服务端身份事实。状态查询、取消和恢复也必须进行所有权检查，避免通过猜测 UUID 读取/控制其他 Agent 的任务。

### 12.4 旧 API 兼容

旧 `/api/v1/fs/*` 不因新 MCP 工具出现而自动改造或删除。新 MCP/Provider 不得代理旧绝对路径 API 以绕开 root_id 约束。未来迁移时，GUI 和遗留 Skill 应逐个迁移到新接口并完成兼容验收，再另开旧 API 退役 PR。

---

## 13. 兼容性与迁移策略

### 13.1 Transport v1.0 → v1.1

- v1.1 保留 v1.0 三态字段及其语义，不静默重定义 COMPLETED。
- Python dataclass 新字段追加在旧字段之后并提供默认值；兼容构造方式需测试。
- MCP/HTTP JSON 保留既有 `state` 字段，新增 `contract_version`、`task_state` 等显式字段。
- 旧 Provider 未声明 v1.1 能力时，不要求其伪造 RFS/Artifact/七态能力。
- 协商失败或能力缺失时，返回清晰 UnsupportedCapability / version mismatch。
- v1.1 发布前要有 v1.0 Provider contract regression suite，证明旧调用方行为不变。

### 13.2 新 RFS 与旧 GUI/遗留 API 兼容

- 新 Provider 和 MCP RFS 必须使用 `root_id + relative_path` 和细粒度 scope。
- 旧 `/api/v1/fs/*` 继续服务桌面 GUI 与已冻结遗留路径，保留绝对 path 语义直至迁移完成。
- 旧路径不得被包装成新 RFS Tool，不得借旧 `filesystem.write` / `filesystem.read` scope 自动获得新接口权限。
- Root Registry 的创建、修改、禁用、删除仅由 Host B 本机管理员执行；远程 API/MCP 仅提供受授权的只读发现，禁止动态注册/篡改映射。
- 迁移过程保持新旧通道审计可区分；退役需另行 PR 和验收。

### 13.3 Artifact-RFS 与旧 GUI 文件帧

旧 `FILE_*` 帧的现有行为保持不变。Artifact-RFS 使用独立协议版本/消息类型/transfer_id。新旧传输可以在同一串口调度层共存，但队列、状态和资源必须隔离。只有完成兼容性矩阵、旧 GUI 文件传输回归和新 Artifact-RFS 测试后，才考虑统一底层分片实现；不得直接改变旧帧语义。

---

## 14. 安全威胁模型与缓解

| 威胁 | 风险 | 设计缓解 |
|---|---|---|
| 路径穿越/绝对路径注入 | 越权读写 Host B 文件 | root_id + relative_path；服务端规范化和句柄边界验证 |
| Host A 本地任意路径注入 | Agent 读取 Host A 敏感文件或覆盖 Gateway/安全数据库/启动脚本 | local_root_id + relative_path；禁止 MCP 提供绝对路径；本机管理员配置 staging roots；控制/安全目录独立硬拒绝 |
| Host A / Host B staging root 逃逸 | 上传源或下载目标通过链接/重解析点越界 | 两端分别执行 reparse point 检查、句柄最终路径验证、TOCTOU 防护和 fail closed |
| 符号链接/Junction/挂载点逃逸 | 跳出受控 root | reparse point 检查、句柄最终路径验证、fail closed |
| TOCTOU | 检查后路径被替换 | 句柄级验证、受控打开/替换、竞态测试 |
| Root Registry 远程篡改 | 将受控 root 映射到敏感目录 | Registry 仅本机管理员配置；远程 API/MCP 只读 |
| 递归删除滥用 | 大范围数据丢失 | delete 与 delete_recursive 独立 scope；默认非递归 |
| Agent 间 ID 猜测 | 查询/取消他人任务 | request/transfer 所有权检查、审计、统一 404/拒绝语义 |
| request_id 重用冲突 | 不同 payload 误复用旧结果 | payload digest 比对、冲突拒绝 |
| 超时后重复执行 | 重复写入/删除/命令执行 | 原 ID 查询；去重未验证时不重放；UNKNOWN |
| 分片篡改/错序 | 文件损坏 | chunk 序号/偏移校验、SHA-256、原子提交 |
| 恶意恢复偏移 | 跳过未验证数据 | 服务端持久化确认偏移，不采信客户端偏移 |
| 资源耗尽 | 磁盘/内存/串口队列被占满 | 大小、配额、并发、窗口和有界队列 |
| 取消伪确认 | 用户误以为任务已停止 | CANCEL_REQUESTED 与 CANCELLED 分离 |
| 控制帧饥饿 | 取消/状态查询被数据淹没 | 高优先级队列、公平性和背压；承认无法中断正在执行的 serial.write() |
| STDIO 重连误执行 | 重新创建任务导致重复副作用 | 长生命周期 Provider、原 request_id 查询、不自动重提 |
| Root 信息泄漏 | 暴露 Host B 目录布局 | 远端只读发现最小元数据，不返回绝对路径 |
| 结构化错误泄漏 | 返回本地路径、内部异常或凭据 | 稳定 error code、脱敏 message/details、审计过滤 |

### 14.1 配置权威与权限边界

Host A Local Artifact Staging Root Registry 与 Host B RFS Root Registry 均为各自本机管理员配置，不得由 Agent Token scope 或 MCP Tool 授予远程变更能力。远端身份只能决定“能否使用已配置的 root”，不能决定“root 指向哪里”。两端注册表分别维护、分别授权，不共享绝对路径。

Host A 的 `%LOCALAPPDATA%\\AirBridge\\` 是保留的控制/安全目录，必须由路径策略硬拒绝；不得将其任何子目录登记为 Artifact staging root。即使 staging root 配置出错，也不能覆盖该 deny rule。

### 14.2 日志与审计

审计记录应关联 agent_id、request_id、transfer_id、root_id、操作类型、决策、结果状态、耗时和必要的内容摘要。不得记录 Bearer Token、Credential Manager 内容或完整文件正文。路径信息按权限脱敏。

---

## 15. P2-02 至 P2-05 实施边界与验收标准

### P2-01：本设计文档（当前 PR）

**状态：已审阅定稿（2026-11-30）；本 PR 合并后作为 Phase 2 设计实施基线。**

交付：

- 本文完整定义目标架构、双层契约、安全模型、Artifact-RFS、双端 staging、恢复分级、兼容策略和阶段验收。
- 已在 `doc/README.md` 登记。
- 仅修改文档，不修改运行时代码、测试、Workflow、配置或 EXE。

准出：

- 项目负责人已逐段审阅全文，并明确同意 D-01 至 D-06 的架构约定和 P2-02 至 P2-05 阶段边界。
- v1.1 精确 Python 方法签名由 P2-02 契约实现与测试固定；Windows 原生句柄/reparse-point 细节由 P2-03 实施设计和 Windows 测试固定；Artifact FrameType 具体号码由 P2-04 核对协议注册表、旧版兼容和协商能力后分配。这些实现级细节不改变本文已审定的架构边界。
- PR #40 的 Capture Process Inventory CI Run `46360056434` 在 Python 3.10 / 3.11 / 3.12 全部成功。该 Run 对应前一文档 HEAD `2b84d2c`；之后只追加了文档内容，未修改被测运行时代码或测试，最新文档提交没有触发新的 Workflow Run。
- 本文不提供运行时功能验收，也不宣称 Host A/B 已部署或完成物理链路验收。

### P2-02：TransportProvider v1.1 + FakeProvider VFS + 故障注入

范围：

- 定稿 Python dataclass、枚举、Provider Protocol 和 JSON Schema。
- 保留 v1.0 兼容字段及旧调用测试。
- FakeProvider 实现能力声明、七态状态机、request_id 去重、状态查询、取消语义。
- FakeProvider 虚拟 Root Registry / RFS 原语。
- 故障注入与契约测试；不接真实 AirBridge Runtime。

准出：

- Python 3.10 / 3.11 / 3.12（若项目支持矩阵仍为该范围）CI 通过。
- v1.0 兼容回归、v1.1 schema、状态转换、重复 ID 冲突、UNKNOWN、防重放和 Fake VFS 安全测试通过。
- FakeProvider 不访问任意宿主机路径。
- 本阶段不宣称真实 Host A/B 通信能力。

### P2-03：RFS 路径安全 + UUID 关联 RFS 原语 + MCP 工具

范围：

- Host B 本机 RFS Root Registry 与 Host A 本机 Artifact Staging Root Registry 的独立配置及只读发现。
- 两端分别实施 `root_id/local_root_id + relative_path` 解析、Windows 路径/设备名/reparse point/UNC/traversal 防护。
- Host A `%LOCALAPPDATA%\\AirBridge\\` 控制与安全目录及其后代硬拒绝。
- 句柄级边界验证与 TOCTOU 缓解。
- RFS CRUD 原语、UUID request_id、去重、状态/结果语义。
- 细粒度 scopes、所有权、审计和 MCP 工具。
- 旧 GUI `/api/v1/fs/*` 兼容路径保持不变。

准出：

- Host A / Host B 两端的路径穿越、符号链接/Junction、UNC、设备路径、ADS、大小写/尾随点空格、竞态和删除边界负向测试通过。
- Host A `%LOCALAPPDATA%\\AirBridge\\` 及其后代在 staging root 配置正确或错误时均无法被 Artifact 读取或覆盖。
- 新 MCP RFS / Artifact-RFS 无法接受任意 Host A 或 Host B 绝对路径。
- 未授权 root / 操作 scope 一律拒绝并审计。
- `fs.delete` 默认非递归；递归删除需独立 scope。
- 真实 Windows CI 覆盖必要原生路径行为；无法由 Hosted CI 证明的部分列入 Host B 实机验收清单。
- 在安全准出前不开放新 RFS 写入/删除工具。

### P2-04：异步 Artifact-RFS + 控制面优先调度 + Shell 异步闭环

范围：

- 独立 Artifact-RFS 帧/协议版本、transfer_id、创建/状态/取消/恢复/完成。
- Worker 与 Qt UI 生命周期解耦。
- 分片、窗口、ACK/NACK、SHA-256、原子提交、断点恢复和清理。
- 只读远端 TRANSFER_STATUS 能力，用于串口恢复后凭 transfer_id 回捞 Artifact 状态。
- 控制帧高优先级调度、取消帧、数据面背压与公平性。
- Shell 七态、状态查询和取消语义与相同 request_id 安全规则对齐。
- 通用 REQUEST_STATUS / RequestBroker 跨 Host 任务回查不在本阶段扩展，留 Phase 3 统一任务存储。

准出：

- Fake 与 Runtime 层验证并发传输、分片丢失/重复/乱序、响应丢失、断线、恢复、取消竞态、Worker 重启、SHA-256 错误和目标冲突。
- 控制请求不被长时间 STDIO 数据交互占用；取消控制帧在队列层优先。
- 明确验证无法中断正在执行的 serial.write()。
- transfer_id 与 request_id 映射、所有权、审计和状态终态一致。
- 不把 Artifact-RFS 恢复描述成通用任务系统已经具备跨 Host 重启恢复。

### P2-05：AirBridgeProvider 完整映射 + Frozen EXE STDIO 集成回归

范围：

- AirBridgeProvider 映射 v1.1 capabilities、RFS、Artifact、Shell、七态/三态、错误和取消。
- 长生命周期 MCP STDIO Client 复用与断开重连。
- Frozen Windows EXE 的 STDIO 工具发现、请求/响应 schema 和持续运行回归。
- 并发控制调用、后台 Artifact Worker、断线恢复、UNKNOWN 和权限隔离集成测试。

准出：

- Python 单测、Gateway 集成、Windows Frozen EXE 构建和 STDIO 集成回归通过。
- Host A 存活时仅 STDIO 子进程重连场景可用原 request_id 回查。
- Host A 重启/串口断线后 Artifact 只读 TRANSFER_STATUS 恢复路径有明确证据；通用 RequestBroker 恢复仍按 Phase 3 边界说明。
- 所有测试证据标明运行环境和覆盖边界。

### 15.1 分层验收证据

| 层级 | 证据 | 能证明 | 不能证明 |
|---|---|---|---|
| L1 | FakeProvider / 契约 / 故障注入 | API、状态机、去重、VFS 和协议逻辑 | 真实串口与 Windows 文件系统安全 |
| L2 | Python CI / Gateway 集成 | Python 版本兼容、服务端路由和授权 | Frozen EXE 与物理链路 |
| L3 | Windows Frozen EXE / STDIO | 打包、真实子进程、MCP 控制交互 | Host A/B 物理串口可靠性 |
| L4 | Host A/B 真实设备 | 实际链路、吞吐、并发、断线恢复、目标 Windows 文件系统行为 | 未测试的其他设备/环境 |

L4 记录必须包含当时串口端口、波特率、流控、线缆/适配器、实际吞吐、分片/窗口配置、持续时间和故障注入条件。记录值仅描述本次实测，不构成协议常量。

---

## 附录 A：建议数据流

### A.1 RFS 小操作

`Skill → TransportProvider → MCP/HTTP control → Agent auth/scope/ownership → Root Registry → Safe path resolver → FSEngine → OperationResponse/JSON`

### A.2 Artifact-RFS 大文件

`Skill → Provider(create, request_id) → MCP control → Host A/B admission → ACCEPTED + transfer_id → Background Worker ↔ ABFP Artifact frames/chunks/ACK → SHA-256 → atomic finalize → TRANSFER_STATUS/result query`

MCP STDIO 只传递任务创建和控制元数据，不逐片承载 Artifact 内容。

### A.3 恢复原则

`timeout/disconnect → retain original request_id/transfer_id → reconnect → read-only status query → resume only from server-confirmed transfer state → otherwise UNKNOWN`

任何路径都不得将“未找到本地等待者”推断为“远端未执行”。

---

## 附录 B：P2-01 设计审阅清单

- [x] 第 3 章：Python dataclass 与 MCP/HTTP JSON Schema 分层及 v1.0 字段兼容。
- [x] 第 4–5 章：request_id / task_id / transfer_id 责任及七态/三态映射。
- [x] 第 6 章：Host A 本地 Artifact Staging Root 与 Host B RFS Root Registry 的双端路径安全、控制/安全目录硬拒绝、Windows 路径安全和 TOCTOU 要求。
- [x] 第 6 / 13 章：新 root_id RFS 与旧绝对路径 GUI API 的兼容边界。
- [x] 第 7 章：RFS 修改原语的 request_id 显式参数及 move 禁止跨 root 约定。
- [x] 第 8 章：Artifact-RFS 独立协议族、双端 staging root、SHA-256、恢复和 Worker 生命周期。
- [x] 第 9 章：McpStdioClient 锁、后台数据面、高优先级取消和 serial.write() 边界。
- [x] 第 11 章：Phase 2 Artifact 专用 TRANSFER_STATUS 与 Phase 3 通用 REQUEST_STATUS 边界。
- [x] 第 12 / 14 章：MCP 工具、Scope、Root Registry 和威胁模型。
- [x] 第 15 章：P2-02 至 P2-05 阶段边界和准出证据。

**在审阅清单和关键决策未定稿前，不启动 P2-02。**
