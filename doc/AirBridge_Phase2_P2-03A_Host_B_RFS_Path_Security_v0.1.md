# P2-03A：Host B Root Registry 与 Windows 安全路径 v0.1

**状态：等待 Windows Hosted CI 与 PR 审阅；不是 P2-03 整体准出。**

## 1. 当前实现边界

本子阶段先实现 Host B 本机 Root Registry、Windows 原生路径验证、有限 RFS 文件原语，以及复用 ABFP FS_REQUEST / FS_RESPONSE 帧的 UUID 请求关联。

旧 FSEngine.dispatch() 和旧 GUI /api/v1/fs/* 绝对路径接口保持不变；新 RFS 不包装旧路径，不新增 ABFP 帧类型。Capture / Allegro 生命周期不进入 Core。

本 PR 不增加 HTTP 路由、MCP RFS Tool、Agent Scope、请求所有权或远程 Root Registry 写接口。这些属于 P2-03B。

P2-01 的整体 P2-03 范围还要求 Host A Artifact staging root 和 %LOCALAPPDATA%\AirBridge\ 控制/安全目录硬拒绝。本 PR 只覆盖 Host B RFS 子段，不宣称 Host A staging 安全已经完成；P2-03 整体准出前必须补齐。

## 2. Host B Root Registry

Host B 从本机 HKLM 注册表只读加载：

- Key：HKLM\SOFTWARE\AirBridge\RFS
- Value：RootsJson
- 类型：REG_SZ
- JSON 文档 version：1

配置示例：

~~~json
{
  "version": 1,
  "roots": [
    {
      "root_id": "workspace",
      "path": "D:\\AirBridgeWorkspace",
      "enabled": true,
      "allowed_ops": ["stat", "list", "read", "write", "mkdir", "move", "delete"],
      "max_read_bytes": 40960,
      "max_write_bytes": 40960
    }
  ]
}
~~~

由 Host B 本机管理员通过受信任的本机方式维护，不能由远程 Agent 修改。示例 PowerShell（以管理员身份运行）：

~~~powershell
$regPath = 'HKLM:\SOFTWARE\AirBridge\RFS'
New-Item -Path $regPath -Force | Out-Null

$document = @{
    version = 1
    roots = @(
        @{
            root_id = 'workspace'
            path = 'D:\AirBridgeWorkspace'
            enabled = $true
            allowed_ops = @('stat', 'list', 'read', 'write', 'mkdir', 'move', 'delete')
            max_read_bytes = 40960
            max_write_bytes = 40960
        }
    )
}
$json = $document | ConvertTo-Json -Depth 6 -Compress
New-ItemProperty -Path $regPath -Name 'RootsJson' -Value $json -PropertyType String -Force | Out-Null
~~~

Root 字段为 root_id、path、enabled、allowed_ops、max_read_bytes、max_write_bytes。缺失/损坏/未知版本、重复 ID 或非法字段均 fail closed；没有默认 root。远端 roots_list 只返回 root_id、启用状态、操作 allowlist 和大小限制，不返回物理路径。

只允许绝对本地固定盘上的目录作为 root；拒绝盘符卷根、UNC/设备路径、dot/parent 段、保留设备名、尾随点/空格。打开 Root 时逐级校验从盘符根到登记目录的每个目录组件。

## 3. RFS 原语与 UUID 语义

实现的 Host B 原语为 roots_list、stat、list、read、write、mkdir、move、delete。文件操作只接收 root_id + relative_path。write 使用 P2-02 约定的 mode=create|overwrite|append 和可选 expected_version；mkdir 支持 parents；move 支持源文件 expected_version；list 使用字符串 cursor/next_cursor；read 支持 offset/length。move 的源和目标必须属于同一个 root_id；delete 仅非递归删除文件或空目录，Root 本身永远不可删除。

请求封装示例：

~~~json
{
  "action": "rfs",
  "rfs_action": "write",
  "request_id": "a2b91293-30c9-4f4b-9c1d-e5d7453d7bcb",
  "req_id": 123456,
  "root_id": "workspace",
  "relative_path": "designs/board.txt",
  "content_base64": "...",
  "mode": "create",
  "expected_version": null
}
~~~

传输 JSON 用 content_base64 表示 Provider 契约中的 bytes 内容；Provider 层仍按 bytes/str 的 content 语义映射，不把 Base64 作为 Provider 的业务内容类型。

request_id 是跨重试保持不变的逻辑 UUID；req_id 是每次 FS 帧独立生成的整数 waiter 编号。Broker digest 仅包含白名单内的逻辑操作参数，排除 action/rfs_action/request_id/req_id/timeout 等关联和传输字段。同 UUID + 同 kind + 同逻辑 payload 返回原记录；payload 或 kind 不同则返回 REQUEST_ID_CONFLICT。省略的可选默认参数会在 Broker digest 前补成规范默认值，避免相同逻辑操作因显式/省略默认值而冲突。write 的 create 不覆盖已存在文件，overwrite/append 仅作用于已存在文件；提供 expected_version 时按 SHA-256 比对，不一致返回 VERSION_CONFLICT。

Host A RequestTracker 的 UNKNOWN 只能由显式调用以原 UUID 重新置为 pending，不自动更换 UUID 或自动重试。Host B RequestBroker 负责去重。Broker/持久化异常按 UNKNOWN 处理；低层执行异常可能已发生部分副作用，因此同样按 UNKNOWN 返回。

## 4. 大小与 Windows 安全实现

- 单次 read 选取范围和 write 输入上限均为 40 KiB。大文件通过 read(offset, length) 分段读取；length=null 表示读取剩余全部内容，超出单次上限时返回 SIZE_LIMIT。40 KiB 经 Base64 编码约 54.7 KiB，加 JSON 封装后仍低于 RequestBroker 64,000-byte 结果上限。
- list 每次最多请求 1000 项；序列化页结果限制为 58 KiB，超限动态缩页并用字符串 next_cursor 继续分页。文件列表项包含 sha256；目录项的 sha256 为 null。
- 所有目录组件用 CreateFileW + FILE_FLAG_OPEN_REPARSE_POINT + FILE_FLAG_BACKUP_SEMANTICS 逐级打开；任一 reparse point（含 Junction / mount point）均拒绝。
- 目录句柄不授予 FILE_SHARE_DELETE，以固定检查过的父目录层级。通过 GetFinalPathNameByHandleW 检查最终路径，通过 GetFileInformationByHandle 检查卷序列号和文件信息。 多硬链接文件拒绝 read/write/stat 并从 list 结果中过滤，避免通过 root 内的硬链接别名访问 root 外文件。
- 文件读写通过已验证 HANDLE 的副本进行，不在校验后重新按路径打开数据文件。内部自动添加 Win32 长路径前缀；外部仍仅接受 root_id + 相对路径。
- write 使用同目录随机临时文件、句柄写入、FlushFileBuffers，再通过 SetFileInformationByHandle(FileRenameInfo) 提交。重命名目标路径由已验证且保持打开的目标父目录句柄解析得到，采用 RootDirectory=NULL 的绝对路径形式；父目录句柄在提交完成前持续固定。append 从已验证原文件句柄流式复制旧内容后再提交。覆盖现有目标前要求目标文件可写并可读取其 DACL，且将目标 DACL 复制到临时文件，避免原子替换因继承父目录 ACL 而意外扩大访问权限。
- move 使用已验证源文件句柄及具备 FILE_ADD_FILE / FILE_ADD_SUBDIRECTORY 权限的目标父目录句柄；不覆盖已存在 move 目标。
- delete 使用 FileDispositionInfo 非递归删除；Windows/System32、Program Files、ProgramData、系统卷元数据和受保护系统文件拒绝删除。
- 错误响应使用稳定 code 和去敏消息，不返回主机绝对路径。

非 Windows 环境的文件访问 fail closed。不能仅凭本机单元测试或 Mock 宣称 Windows 原生路径安全已经验收。

## 5. CI 与剩余工作

新增 .github/workflows/rfs-path-security-ci.yml，在 windows-2025 上运行 Python 3.10 / 3.11 / 3.12：
- 编译 RFS、SerialWorker 和请求关联模块。
- RFS 路径、Root Registry、大小限制、UNKNOWN 错误语义测试。
- 使用 cmd.exe /c mklink /J 创建真实目录 Junction，并测试跨 Root 逃逸拒绝。
- Windows 句柄 read/write/append 原子提交/move/delete/list 字节上限测试。
- RequestTracker 显式 UNKNOWN retry 和 RequestBroker UUID 去重/冲突回归。

Hosted Windows CI 不等于 Host A ↔ Host B 实体串口通信或 Host B 实际目录 ACL 验收。

仍未完成：
- P2-03B：HTTP RFS 路由、细粒度 Agent Scope、请求所有权、审计和 MCP RFS Tool。
- Host A Artifact staging roots 与 %LOCALAPPDATA%\AirBridge\ 硬拒绝。
- 远程 Root Registry 写接口（不提供）和递归删除（本阶段不实现）。
- Host A/B 实体串口和实际目录权限测试。

Windows 路径负向测试、P2-03B 权限/所有权/审计均未通过前，不得把 MCP 写入/删除工具开放给 Agent。
