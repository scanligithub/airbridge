# P2-03B：Host A Artifact Staging 与 RFS HTTP/MCP 接入技术设计 v0.1

**状态：** 实施设计草案；以 P2-01 已批准的 D-01～D-06 为约束  
**代码基线：** `main@70e6cfb79cf46c0d9c2ca24276f9c958823dbdb3`  
**分支：** `feature/p2-03b-host-a-staging-rfs-gateway`  
**范围：** Host A 本地 Artifact Staging Root Registry、敏感控制目录硬拒绝、细粒度 RFS scopes、request_id 所有权/去重/审计、HTTP 与只读 MCP RFS 接入  
**明确不做：** Artifact 分片传输协议/Worker（P2-04）、TransportProvider 映射（P2-05）、Capture/Allegro 生命周期功能。

---

## 1. 基线和不可变边界

P2-03A 已在 PR #42 实现 Host B 的 HKLM Root Registry、Windows handle-based path validation 和 root-aware RFS 原语；PR #43 为 DACL、分页哈希、越界空读及 UNKNOWN retry 做了加固。P2-03B 不重写或绕过这些实现。

必须保持：

- Host A / Host B 运行同一套 AirBridge 程序；两台主机的注册表、绝对路径和安全边界互不共享。
- 新 RFS 只接受 Host B 的 `root_id + relative_path`；Host A Artifact 本地端点只接受 `local_root_id + relative_path`。
- 旧 GUI `/api/v1/fs/*` 绝对路径接口、旧 `FSEngine` 和旧 `FILE_*` 帧保持兼容，但绝不作为新 MCP RFS 的实现后端。
- Host B Root Registry 和 Host A Artifact Staging Registry 均为本机管理员配置；远程只读发现有限元数据，不允许 MCP/HTTP 动态注册、删除或重映射。
- Agent 自报的 agent_id、skill_id、路径和所有者不能成为身份或授权事实；授权只由 Host A AgentSecurityStore 的已认证 principal 决定。
- 逻辑 `request_id` 跨显式重试保持不变；超时和断链返回 UNKNOWN，不自动生成新 UUID 或自动重试。
- 在 P2-03B Windows 负向测试和权限/所有权/审计测试准出前，不注册 MCP RFS 写入、mkdir、move、delete 工具。

## 2. Host A Artifact Staging Root Registry

### 2.1 配置权威

建议使用独立 HKLM 配置，避免与 Host B 的 `HKLM\SOFTWARE\AirBridge\RFS` 混淆：

- Key：`HKLM\SOFTWARE\AirBridge\ArtifactStaging`
- Value：`RootsJson`
- Type：`REG_SZ`
- JSON version：`1`

配置文档采用 `roots` 数组，每项至少包括：

- `local_root_id`：稳定 ID，格式与 Host B root_id 一致。
- `path`：本机管理员指定的绝对本地固定盘目录；绝不接受远程请求传入该字段。
- `enabled`：布尔值。
- `allow_upload`：是否可作为上传源。
- `allow_download`：是否可作为下载目标。
- `max_file_bytes`：可选的单文件上限；若未配置，不代表无限容量，仍受实现/磁盘/传输协议限制。

缺失、格式错误、未知版本、重复 ID、非法路径、非法开关或无法安全读取注册表时 fail closed；不提供默认 staging root。远程接口只返回 local_root_id、启用状态、方向能力和非敏感限制，不返回绝对路径。

### 2.2 控制/安全目录硬拒绝

保留目录为当前进程用户的 `%LOCALAPPDATA%\AirBridge\`，包括本目录及所有后代。以下规则独立于 Root Registry，注册 root 不得覆盖拒绝规则：

1. Registry 初始化时解析保留目录，并拒绝与保留目录相同、位于其后代或覆盖其路径的 staging root。该“禁止重叠”策略也避免把整个 LocalAppData/Profile 注册为 staging 根。
2. 每次打开本地 root、遍历相对路径和提交下载目标时，都以 Windows handle 的最终路径重新验证；不能只依赖字符串前缀、`abspath` 或 `realpath`。
3. 通过 Junction、符号链接、mount point、短文件名别名或其他 reparse point 指向保留目录时，同样拒绝。
4. 无法解析保留目录、读取句柄元数据或证明目标路径不重叠时 fail closed。
5. 保护范围包含 `agent_security.sqlite3`、Gateway 配置/审计数据库、日志、凭据和密钥材料、运行配置及更新/启动脚本。

Host A staging root 应是管理员显式选择的专用工作目录，而不是用户 Profile、磁盘根目录或 AirBridge 程序控制目录。

### 2.3 本地文件访问接口

P2-03B 只建立受控端点和可测试的本地访问服务，不实现 Artifact 分片 Worker：

- 上传源：通过 `local_root_id + relative_path` 打开普通文件；拒绝 reparse point、多硬链接、ADS、路径越界和保留目录；从已验证的文件 HANDLE 读取元数据/内容，不在验证后按原路径重新打开。
- 下载目标：只解析受控 root 内的目标父目录；使用同目录临时文件、句柄写入、摘要校验和原子提交；保留目标文件 DACL/继承保护语义。
- 本地 staging 操作与 Host B RFS CRUD 分离；不得为了复用实现而将 local_root_id 转换为 Host B root_id，也不得将 Host A 绝对路径发到 Host B。
- Worker 后续所需的大文件流式 HANDLE 生命周期、断点恢复和临时文件清理由 P2-04 落实；P2-03B 不提前实现 Artifact 帧或后台传输调度。

## 3. 细粒度 Scope 与请求所有权

### 3.1 新 Scope

在 `VALID_SCOPES` 中增加：

| Scope | 授权范围 |
|---|---|
| `fs.roots.read` | 发现获准可见的 Host B root_id 和非敏感元数据 |
| `fs.read` | Host B stat / list / read |
| `fs.write` | Host B write / mkdir |
| `fs.move` | Host B move / rename |
| `fs.delete` | 删除单个文件或空目录 |
| `fs.delete_recursive` | 为未来显式递归删除保留的独立授权；P2-03B 不实现递归删除 |
| `artifact.upload` | 为 P2-04 上传操作预留 |
| `artifact.download` | 为 P2-04 下载操作预留 |
| `artifact.cancel` | 为 P2-04 取消操作预留 |

旧 `filesystem.read` / `filesystem.write` 不自动继承任何新 `fs.*` 或 `artifact.*` scope。默认新 Agent 凭据仍只授予最小只读运行时能力，不自动追加文件系统权限。

### 3.2 操作授权映射

授权由 Host A HTTP 服务端在发送串口帧前完成，且与 Host B RootConfig.allowed_ops 做交集：

| RFS 操作 | 必需 Scope | Host B Root 策略 |
|---|---|---|
| roots_list | `fs.roots.read` | 返回非敏感元数据 |
| stat / list / read | `fs.read` | 对应操作必须在 allowed_ops 中 |
| write / mkdir | `fs.write` | 对应操作必须在 allowed_ops 中 |
| move | `fs.move` | move 必须在 allowed_ops 中且同 root |
| delete（非递归） | `fs.delete` | delete 必须在 allowed_ops 中 |
| delete recursive | `fs.delete_recursive` | P2-03B 不提供此操作 |

任何旧 `filesystem.*` scope、未分类路由、未知操作、未知字段或身份信息缺失均 fail closed。

### 3.3 request_id / ownership / UNKNOWN

- RFS HTTP 请求由调用者提供 UUID；若某只读 roots discovery 在 HTTP 层生成 UUID，必须在响应中返回该 UUID。
- 首次受理前，在 AgentSecurityStore 中原子绑定 `request_id -> authenticated agent_id`；RFS 还必须在同一 SQLite 事务中创建 `agent_rfs_request_contracts`，持久化 operation 和规范化参数的 SHA-256。请求所有权和 payload contract 不允许远程覆盖或释放。
- 后续状态查询、相同 ID 重试必须验证原 owner；对其他 Agent 统一返回 404/不可见语义，避免 UUID 探测。
- 同一 Agent 复用 UUID 时，必须先匹配已保存的 operation + payload digest；不同操作或不同参数返回 REQUEST_ID_CONFLICT，不触碰原请求的 pending/completed/failed/UNKNOWN 状态。同一语义的缺省参数与显式默认参数使用相同规范化结果。
- 对同一 payload 的 UNKNOWN 请求允许显式以原 UUID 再次提交，由 Host B RequestBroker 再次执行最终的去重/缓存判断。Host A Tracker 记录过期时，持久化 contract 仍须保留，并允许同 owner 的原 UUID 显式恢复。
- 在串口提交可能已发生后，不得释放 owner 或自动换 UUID；只有能证明尚未提交时才允许清理临时 owner/execution reservation。
- `request.read` 仍控制通用 request status 查询；是否具备 `fs.read` 不自动赋予跨 Agent 查询权。

## 4. HTTP API

在现有旧 `/api/v1/fs/*` 路由之外增加独立的 root-aware 路由族，建议使用按操作分段的固定路径，例如：

- `POST /api/v1/rfs/roots`
- `POST /api/v1/rfs/stat`
- `POST /api/v1/rfs/list`
- `POST /api/v1/rfs/read`
- 未来预留 `POST /api/v1/rfs/write|mkdir|move|delete`，但 P2-03B 初始 MCP 工具注册不包含这些修改操作。

路径段决定操作，不允许 body 中的 action 覆盖路由意图。Body 只包含契约定义的 root_id、relative_path、分页/范围参数和 request_id；拒绝额外参数和绝对路径字段。HTTP handler 只调用 `SerialWorker.send_rfs_request_sync()`，不调用旧 `send_fs_request_sync()` 或旧 `FSEngine`。

每个路由都通过同一认证/授权/审计预检。审计仅记录 Agent、token、操作路径、request_id、root_id（如策略允许）、决策、状态、耗时、payload 字节数和摘要；不记录绝对路径、Bearer Token、完整文件正文或 Credential Manager 内容。审计存储不可用时，修改操作必须 fail closed。

## 5. MCP Gateway

MCP 工具只调用固定的本机 HTTP 路由；Gateway 不直接访问磁盘或串口。第一批只注册只读工具：

- `airbridge_rfs_roots`
- `airbridge_rfs_stat`
- `airbridge_rfs_list`
- `airbridge_rfs_read`

工具 schema 强制 UUID、root_id、relative_path 和有界分页/读取范围；不包含本机绝对路径字段。所有工具描述注明所需 scope 和 UNKNOWN 行为。

P2-03B 中不注册 write、mkdir、move、delete 工具。实现/测试可准备这些 HTTP 操作的授权映射，但必须有独立发布门禁；不得通过旧 `filesystem.write` 权限、调用 MCP Gateway 内部 HTTP client 或其他别名绕过工具清单。

## 6. 测试和 CI

### 6.1 Host A Windows 路径安全

Hosted Windows CI 使用临时目录和真实 Windows API 覆盖：

- HKLM Registry schema：缺失/错误/未知版本/重复 local_root_id/非法路径 fail closed。
- 正常上传源和下载目标句柄访问；绝对路径、UNC、设备路径、ADS、保留设备名、dot/parent、尾随点/空格拒绝。
- Junction/reparse point、硬链接、多卷、替换竞态和父目录 rename/delete 竞态拒绝。
- staging root 等于/位于/覆盖 `%LOCALAPPDATA%\AirBridge\` 的配置拒绝。
- staging root 在保留目录外但通过 Junction/别名进入保留目录的访问拒绝。
- 只读/写入能力开关与文件大小上限严格生效。
- 下载临时文件在摘要校验前不可见；提交失败时清理临时文件并保留 UNKNOWN/错误语义。

### 6.2 Agent Security / HTTP / MCP

- 每个新 scope 可签发、可认证；未知 scope 拒绝。
- `filesystem.read/write` 不隐式拥有新 `fs.*` 权限。
- 每种 RFS action 精确映射对应 scope；跨 scope、未知 route/action、额外字段拒绝。
- owner 绑定不可被其他 Agent 重用；状态查询和 UNKNOWN retry 均强制 owner 检查。
- 同 UUID + 相同 payload 显式恢复缓存；同 UUID + 不同 payload 返回冲突且保持 UNKNOWN。
- 审计成功、拒绝、scope denial、owner conflict、UNKNOWN、失败均有记录；审计存储不可用时 fail closed；日志不含绝对路径、文件正文或 Token。
- MCP tools/list 仅显示已批准的只读工具；不存在写、mkdir、move、delete 别名。
- HTTP client 仅访问固定 `/api/v1/` 路由；禁止重定向和非 loopback 地址的现有约束继续生效。

### 6.3 分层验收

Hosted Windows CI 证明自动化路径与权限负向测试；它不等于 Host A 实际安装路径、用户 ACL、Host A↔Host B 实体串口的现场验收。后续实体机清单须分别核验两台机器的独立注册表、路径边界、真实用户权限和正常 RFS 只读调用。

## 7. 实施顺序

1. Host A Staging Registry、reserved path deny 和句柄安全访问原语及 Windows 负向测试。
2. 新 fs/artifact Scope、Agent owner/retry 语义与单元测试。
3. HTTP root-aware RFS 路由、operation→scope 映射和集成测试。
4. MCP Gateway 固定 HTTP client/service 方法及只读工具 schema。
5. Windows EXE 构建、全部相关 CI、PR 远端逐行审阅。
6. MCP 写入/删除继续保持未注册状态；后续只有在安全测试和项目负责人明确审阅后才单独开放。

