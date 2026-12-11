# MCP Gateway 客户端轻量发现与手动接入体验增强

## 一、背景与目标

在新增 Host A 或接入新 MCP 客户端时，原 `MCP Gateway` 界面存在两个主要痛点：
1. **状态不够直观**：`当前 Agent` 下拉框仅静态列出预设，用户无法直接分辨哪些 Agent 已配置凭据/策略、哪些客户端已安装在本机。
2. **手动配置繁琐**：非内置 Adapter 的客户端仅展示写死的示例路径（`C:\Program Files\AirBridge\AirBridge.exe`），用户需手动查找路径、转义格式并逐段复制。

本次一期增强在不修改服务端鉴权（`http_api.py` / `agent_security.py`）、串口协议或 Host B 执行引擎的前提下，对 Host A GUI 及只读辅助模块做了三项改进。

---

## 二、核心实现

### 1. 本机客户端轻量发现与状态汇聚（`mcp_gateway/airbridge_mcp_gateway/client_discovery.py`）
- **零子进程轻量探测**：`detect_installed_clients()` 仅检查已知用户配置目录（如 `~/.gemini`、`~/.config/opencode`、`~/.claude` / `~/.claude.json`、`~/.codex`、`~/.cursor` 等）和 `PATH` 中的 CLI 命令，**不执行全盘扫描，也不启动外部子进程**。
- **状态标签与分组置顶**：`airbridge_ui.py` 结合 `gateway.json` 持久化策略、`agent_credentials` 活动 Token 元数据、Windows Credential Manager 凭据存在性及本机探测结果，为下拉框条目附加状态标签（`[已启用]`、`[已配置·未启用]`、`[已安装]`），并将已配置/已安装 Agent 置顶显示。
- **防误隐藏过滤**：新增「仅显示已安装/已配置」可选开关；任何已在 `gateway.json` 或服务端存在记录的 Agent（包括自定义 Agent ID）**始终保留显示**，确保管理员随时可查看状态或执行 `Revoke`。

### 2. 手动 STDIO 动态真实路径
- 在正式打包的 `AirBridge.exe` 中运行时，`_refresh_gateway_client_panel()` 自动将当前 `AirBridge.exe` 的真实绝对路径填入 JSON、TOML 与 CLI 示例。
- 源码调试模式下保留安全的占位符路径并提示用户替换为正式 `AirBridge.exe` 路径，绝不将 `python.exe` 写入配置模板。

### 3. 一键复制与「AI 自配置提示词」弹窗
在 `03 · MCP 客户端接入` 的手动 STDIO 面板新增 4 个辅助按钮：
- **复制 JSON 配置**：一键复制合法转义的 `mcpServers` JSON 片段；
- **复制 TOML 配置**：一键复制 Codex TOML 片段；
- **复制 CLI 命令**：对 `claude-code`、`codex`、`gemini-cli` 生成一行可直接执行的官方 CLI 添加命令；
- **AI 自配置提示词…**：弹出只读对话框，生成包含本机真实 `AirBridge.exe` 路径与 `AIRBRIDGE_AGENT_ID` 的标准 Prompt，指导目标 AI 客户端自动备份并写入自身全局配置。

---

## 三、安全边界约束
- 所有生成的 JSON / TOML / CLI 命令与 AI 自配置提示词中**严禁包含 Token Secret**；运行时仍由 `AirBridge.exe mcp stdio` 按 `AIRBRIDGE_AGENT_ID` 从本机 Windows Credential Manager 读取凭据。
- 继续坚持 STDIO 本地子进程模式，不新增 MCP 网络监听端口。
