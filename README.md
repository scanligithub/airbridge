# AirBridge

物理网闸通用中继器 & EDA 自动化中枢 + 远程 Shell（v2.5）

## 能力概览

- 串口可靠大文件双向传输（滑动窗口）
- 远程文件系统（RFS）与受控动态 Workspace（P2-03C）
- **本机 STDIO MCP Gateway**：多 Agent 独立凭据（Windows Credential Manager）、细粒度 Scope、内置 Adapter（Antigravity / OpenCode）及通用手动接入
- Cadence OrCAD Tcl / Allegro SKILL 远程执行
- **远程 PowerShell / CMD**（同步 + 异步，实时输出，可强杀，危险命令黑名单）
- 主机 A 本地 HTTP API（`127.0.0.1:8888`）供大模型 / Agent 调用

## 远程 Shell API（主机 A）

前提：A/B 两端均运行 AirBridge，串口已连通。

### 执行命令

```http
POST http://127.0.0.1:8888/api/v1/shell/exec
Content-Type: application/json

{
  "command": "Get-Process | Select-Object -First 5 | Format-Table -AutoSize | Out-String",
  "shell": "powershell",
  "cwd": "E:\\_airbridge_temp",
  "timeout": 60,
  "async": false
}
```

- `async: false`：同步执行，结果经串口 `SHELL_RESULT` 回传并打印到控制台
- `async: true`：后台任务，实时输出经 `SHELL_OUTPUT` 流式回传

### 强杀任务

```http
POST http://127.0.0.1:8888/api/v1/shell/kill
{"task_id": "shell-..."}
```

### 列出任务

```http
POST http://127.0.0.1:8888/api/v1/shell/tasks
{}
```

## 安全

`shell_engine.py` 内置危险命令黑名单（format / shutdown / diskpart / 递归删系统盘等），命中即拒绝执行。

## 打包

```bat
build.bat
```

生成 `dist\\AirBridge.exe`（已包含 shell_engine）。

## 版本与下载

- **最新正式版本**：[`v2.5.0`](https://github.com/scanligithub/airbridge/releases/tag/v2.5.0)（[发布说明](doc/RELEASE_NOTES_v2.5.0.md)，含官方 Windows x64 构建包与 `BUILD_INFO.txt` 校验）
- v2.5：MCP Gateway 一键 `Shell + EDA` Provision、零配置透明 Artifact-RFS zlib 快传、OrCAD Capture Ghostscript PDF 导出与原生 `--pages`
- v2.4：远程 Shell、P2-03C Dynamic Workspace 与统一多 Agent MCP Gateway
- v2.3：多版本 Cadence + 大文件吞吐

## 设计文档

- [文档索引（总导航）](doc/README.md)
- [P2-03C 功能与验收总结](doc/acceptance/P2-03C_功能与验收总结.md)
- [MCP Gateway 客户端发现与接入体验](doc/MCP_Gateway_Client_Discovery_And_Setup.md)
- [ADR-013：STDIO 本机 MCP 接入规范](doc/ADR-013_M2.5_Stdio本机MCP接入与客户端托管生命周期.md)
- [通用 Runtime Session 架构设计](doc/AirBridge_Runtime_Session_架构设计_v1.0.md)
- [Runtime Session Protocol v1](doc/AirBridge_Session_Protocol_v1.0.md)
- [Capture Tcl Bridge 实测基线](doc/Capture_Tcl_Bridge_实测基线_v1.0.md)

