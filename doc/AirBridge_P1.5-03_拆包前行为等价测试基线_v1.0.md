# AirBridge P1.5-03：拆包前行为等价测试基线 v1.0

**基线代码：** `main@3f36d7007d215b29cc80fd2d0c7d151f93e180ce`  
**基线分支：** `feature/p1.5-03-behavior-baseline`  
**范围：** Phase 1.5 / P1.5-03  
**性质：** 基于 GitHub 远端源码与现有测试定义建立的拆包前基线；CI 结果按具体 workflow run 与被测 commit 分别归档，不将后续纯文档提交归因于此前代码测试。

## 1. 目标与边界

P1.5-03 的目标是在拆分 `airbridge_app.py` 前，固定可观察行为、导入兼容性和测试入口，供 P1.5-04A/B/C/D 每个迁移 PR 做前后对照。

本阶段只建立测试基线和记录。不得：
- 移动或重写生产代码；
- 改变 ABFP、HTTP API、MCP、Shell、RFS 或 Runtime 行为；
- 修复 Worker / RequestBroker 关闭生命周期缺口；
- 修改 Host A/B 配置、EXE 或运行进程；
- 执行 Host B Shell、Tcl 或 SKILL。

## 2. 固定的结构与兼容性约束

1. `airbridge_entry.py` 的默认 GUI 启动与显式 `mcp stdio` 分流保持不变。
2. MCP STDIO 分支必须先于 GUI 导入；STDIO 子进程不得因入口分流而初始化 Qt / 桌面 UI。
3. `airbridge_app.py` 在 Phase 1.5 全程保留兼容门面，至少继续导出：
   - `SerialWorker`
   - `SerialWorkerSignals`
   - `RemoteFileDialog`
   - `AntigravityIPCServer`
   - `AirBridgeMainWindow`
   - `BUILTIN_TEST_ORCAD_TCL`
   - `BUILTIN_TEST_ALLEGRO_SKILL`
   - `run_gui`
4. HTTP API 仍通过 Worker 注入，不反向依赖 Qt UI。
5. Worker 的信号对象继续通过 `.emit(...)` 使用；Worker 模块运行时不得导入 PySide6。
6. P1.5-04A 中 Worker 的类型注解使用 `from __future__ import annotations` 与 `TYPE_CHECKING`，不引入运行时 UI 依赖。
7. Monkeypatch 必须跟随符号实际定义模块迁移，不能仅依赖 facade re-export 改变补丁目标。
8. `AirBridge.spec` 继续以 `airbridge_entry.py` 为入口；新模块必须被 PyInstaller 收集，且冻结 STDIO smoke 继续通过。
9. 下述三个现有 workflow 的 paths 与 py_compile 清单必须在相应模块拆出时同步更新：
   - `.github/workflows/agent-security.yml`
   - `.github/workflows/build-airbridge-exe.yml`
   - `.github/workflows/runtime-session-ci.yml`

## 3. 现有测试基线矩阵

| 行为面 | 当前测试 / 文件 | 已有覆盖 | 拆分后必须保持 |
|---|---|---|---|
| 入口分流 | `test/test_airbridge_entry.py` | STDIO dispatch、GUI 默认启动、非法 MCP mode 拒绝、额外参数拒绝 | 相同参数、返回码、调用次数和错误输出 |
| GUI 构造 / Gateway 面板 | `test/test_m2_5_gateway_gui_smoke.py` | offscreen QApplication、MainWindow 构造、Gateway 策略状态、Antigravity / OpenCode adapter 面板、凭据按钮 fail-closed、旧 adapter 迁移提示 | 构造结果、控件状态、配置路径和 patch 行为不变 |
| Runtime 双端 Worker | `test/test_runtime_session_ab_simulation.py` | 生产 SerialWorker 双实例、内存双工 ABFP、握手与 generation、pending waiter、请求关联、EDA/Shell 结果和去重等 | Worker 方法语义、状态字段、帧类型 / payload 与请求状态不变 |
| HTTP API | `test/test_request_api_http.py` | 使用 FakeWorker 的真实本机 HTTP Server；鉴权、Scope、Runtime、EDA、Shell、RFS、请求轮询、UNKNOWN 等 | 路由、HTTP 状态码、JSON 字段、授权顺序、帧转发和请求关联不变 |
| Frozen MCP STDIO | `test/test_mcp_stdio_frozen_smoke.py` | 启动冻结 EXE 子进程、真实 OS stdin/stdout/stderr pipes、tools/list schema、工具调用及持续会话策略验证 | EXE 入口、工具 schema、stdio framing 与行为不变 |
| PyInstaller 构建 | `AirBridge.spec` + `build-airbridge-exe.yml` | 单文件 EXE 构建；现有 smoke 使用构建产物 | 新拆出模块进入 EXE，不能出现运行时缺失导入 |
| Worker / Runtime 协议 | `test/test_runtime_session_protocol.py`、`test/test_runtime_session_build_identity.py`、`test/test_request_tracker.py`、`test/test_request_broker.py` | 协议编码、Build Identity、Tracker / Broker 契约 | 不因模块拆分改变公共协议与状态存储语义 |

### 3.1 当前测试的边界

- 双工模拟使用生产 `SerialWorker` 代码，但不是物理串口验收。
- HTTP API 测试使用 FakeWorker，不证明真实 ABFP 对端行为。
- Frozen STDIO smoke 验证冻结进程和真实 OS pipes，不等同于 Host A ↔ Host B 实机验收。
- GUI smoke 以 offscreen QApplication 构造 GUI；不等同于人工桌面交互验收。
- `test/test_mcp_stdio_frozen_smoke.py` 验证冻结 STDIO 路径；当前未据此声称 GUI 冻结启动路径已通过独立端到端验收。

## 4. Monkeypatch 迁移清单

以下补丁目标在搬迁后必须指向符号定义模块，不能只保留旧 facade 的导出：

| 当前测试位置 | 当前 patch 目标 | 迁移后目标 |
|---|---|---|
| `test_runtime_session_ab_simulation.py` | `patch("airbridge_app.get_build_identity", ...)` | `patch("serial_worker.get_build_identity", ...)` |
| `test_m2_5_gateway_gui_smoke.py` | `patch.object(airbridge_app, "RequestBroker", ...)` | `patch.object(serial_worker, "RequestBroker", ...)` |
| `test_m2_5_gateway_gui_smoke.py` | `patch.object(airbridge_app, "AntigravityIPCServer", ...)` | `patch.object(airbridge_ui, "AntigravityIPCServer", ...)` |
| `test_m2_5_gateway_gui_smoke.py` | `patch.object(airbridge_app.SerialWorker, "start", ...)` | 可改为 `patch.object(serial_worker.SerialWorker, "start", ...)`，或保留 facade 类对象补丁；建议统一使用定义模块 |

此外，`tools/airbridge_agent_hosta_ownership_probe.py` 当前从 `airbridge_app` 导入 `AntigravityIPCServer`。P1.5 阶段继续由 facade 兼容；不得在迁移中造成该工具导入断裂。

## 5. CI / EXE 触发基线

当前 workflow 的 paths 与编译命令显式引用 `airbridge_app.py`，新增模块不会自动触发这些 workflow。迁移对应 PR 时必须同步加入：

- `serial_worker.py`
- `http_api.py`
- `airbridge_ui.py`
- `airbridge_gui.py`

具体修改应遵循职责范围：
- Agent Security workflow：覆盖 `http_api.py` 及其鉴权 / HTTP 测试依赖。
- Runtime Session workflow：覆盖 `serial_worker.py` 及 Runtime / ABFP 测试依赖。
- Windows EXE workflow：覆盖全部 GUI / Worker / HTTP 拆分模块、`AirBridge.spec` 与冻结 smoke。

EXE 构建后除现有 `python test/test_mcp_stdio_frozen_smoke.py --exe dist/AirBridge.exe` 外，还应增加对四个拆分模块进入冻结产物的验证。验证方式须可在 CI 稳定执行；不得仅凭 PyInstaller 构建成功推断模块已被正确收集。

## 6. 当前测试执行命令

以下是现有 workflow 使用的核心命令，可作为每次拆分 PR 的回归入口：

```powershell
$env:QT_QPA_PLATFORM = "offscreen"

python -m unittest discover -s test -p "test_airbridge_entry.py" -v
python -m unittest discover -s test -p "test_m2_5_gateway_gui_smoke.py" -v
python -m unittest discover -s test -p "test_runtime_session_ab_simulation.py" -v
python -m unittest discover -s test -p "test_request_api_http.py" -v
python -m unittest discover -s test -p "test_runtime_session_protocol.py" -v
python -m unittest discover -s test -p "test_runtime_session_build_identity.py" -v
python -m unittest discover -s test -p "test_request_tracker.py" -v
python -m unittest discover -s test -p "test_request_broker.py" -v
python -m unittest discover -s test -p "test_agent_security.py" -v
python -m unittest discover -s mcp_gateway/tests -v
```

Windows Frozen EXE 回归：

```powershell
python test/test_mcp_stdio_frozen_smoke.py --exe dist/AirBridge.exe
```

Python 版本矩阵按现有 workflow 保持：Runtime 双工模拟与 Agent Security 使用 Python 3.10 / 3.11 / 3.12；Windows EXE 构建使用 Python 3.11；Runtime protocol 基础 job 使用 Python 3.12。

## 7. 已知基线缺口 / 后续补强项

以下是当前源码与测试定义的边界，不应误写为已有覆盖：

1. 没有独立测试直接断言导入 `serial_worker` 不会加载 PySide6；P1.5-04A 应增加该导入隔离回归。
2. 已在 PR #34 增加 `test_stdio_default_runner_does_not_import_qt_or_gui_modules`：通过干净子进程调用默认 `mcp stdio` runner，并 stub STDIO 恢复函数与 Gateway 主函数，断言没有导入 `PySide6`、`airbridge_app`、`airbridge_ui` 或 `airbridge_gui`。该测试验证入口分流与惰性导入边界，不验证 Gateway SDK 自身的完整导入依赖图；测试执行结果以 PR CI 为准。
3. GUI smoke 目前从 `airbridge_app` 导入并 patch 旧 facade。迁移时必须更新 patch 位置，同时保留外部兼容导入测试。
4. 当前没有单独的 HTTP API 模块导入隔离测试；P1.5-04B 应验证导入 `http_api` 不需要 PySide6。
5. 当前 EXE workflow 的构建成功与 STDIO smoke 尚未直接检查四个新模块各自的冻结收集状态；P1.5-04D 应增加显式验证。
6. Worker 停止 / join、Serial 关闭、RequestBroker.close() 的生命周期缺口属于既有问题；本阶段不修复、不把它混入行为等价基线。

## 8. P1.5-04 分阶段验收门槛

- **04A / `serial_worker.py`**：Runtime 双工模拟、相关 Worker 测试、三版本矩阵；独立导入无 PySide6；facade 导出与 monkeypatch 目标正确。
- **04B / `http_api.py`**：HTTP API 测试、Agent Security 测试；模块可在无 PySide6 环境导入；路由 / 授权 / 审计 / 状态码等价。
- **04C / `airbridge_ui.py`**：GUI smoke、所有内建测试常量导出、构造与信号连接等价；Worker / HTTP API 不反向导入 UI。
- **04D / `airbridge_gui.py` + facade**：入口测试、GUI smoke、PyInstaller build、冻结 STDIO smoke；兼容 facade 保留；确认 GUI 与 STDIO 的导入边界。

每个迁移 PR 必须明确列出：
1. 变更文件及代码搬迁映射；
2. 原测试在新模块位置的执行结果；
3. facade 兼容导出检查；
4. 相关 workflow paths / py_compile 更新；
5. EXE / import 边界是否受影响；
6. 明确声明没有混入生命周期、协议或业务行为修改。

## 9. 证据状态

本报告核对的是 GitHub 远端 `main@3f36d7007d215b29cc80fd2d0c7d151f93e180ce` 的源码、测试文件、`AirBridge.spec` 与三个 workflow 定义。

**PR #34 CI 执行证据：**

1. **Windows EXE Build**：GitHub Actions Run [`46337240451`](https://github.com/scanligithub/airbridge/actions/runs/46337240451)，状态 `completed / success`。该 Run 的 `head_sha` 为 **`6889a0bd3a6880111a0745d702f9851b39966578`**，不是后续文档记录提交。Job `Build AirBridge.exe (Windows x64)` 的以下步骤全部成功：
   - Compile AirBridge modules；
   - Run unified entrypoint and existing MCP Gateway unit tests（包含新增的 `test_stdio_default_runner_does_not_import_qt_or_gui_modules`）；
   - Build single-file AirBridge.exe；
   - Verify frozen AirBridge.exe MCP STDIO over real pipes；
   - Upload AirBridge.exe artifact。
2. **构建产物**：Artifact `AirBridge-Windows-x64-827f8fba22e803ad5614e54af18c98246f41d49e`，Artifact ID `15340751789`，大小 61,575,834 bytes；GitHub 返回的 Artifact ZIP digest 为 `sha256:5507f61992d7235ebe7a11ab43eb80e7c0ffb215f7c07dc2c99db8fab3f21f60`。此 digest 是 Artifact ZIP 的摘要，不是从 ZIP 中独立计算的 `AirBridge.exe` 文件 SHA256。
3. **Capture Process Inventory**：GitHub Actions Run [`46337240524`](https://github.com/scanligithub/airbridge/actions/runs/46337240524)，三个 job（Python 3.10 / 3.11 / 3.12）均为 `completed / success`。这是同一 PR 分支触发的独立 workflow，不属于 Windows EXE Build 的测试范围。
4. **SHA 归因边界**：以上 Windows EXE Build 与冻结 STDIO smoke 的 PASS 只归属于代码/测试提交 `6889a0bd3a6880111a0745d702f9851b39966578`。本次追加的文档记录提交不会因此被描述为重新执行过 EXE 构建；纯 `doc/` 改动没有触发该 Windows EXE workflow。
5. **未触发的工作流**：本次新增 `test/test_airbridge_entry.py` 的路径没有触发 Runtime Session CI 或 Agent Security workflow。两者继续沿用 P1-06 已归档的既有基线；不得把 Run `46337240451` 或 `46337240524` 解释为这两个 workflow 的重新验收。
6. **环境边界**：本次没有在当前会话本地执行测试，也没有操作 Host A/B、修改设备配置或运行进程；CI 通过不等同于物理串口或双机实机验收。

因此，PR #34 新增的入口导入隔离测试已由 Windows EXE Build 中的统一入口测试步骤实际执行并通过；冻结 EXE 构建、真实 OS pipes 上的冻结 STDIO smoke 和 Artifact 上传也均通过。Capture Process Inventory 的 Python 3.10 / 3.11 / 3.12 三个 job 均通过。上述结论严格限定于各自 Run 和被测提交，不扩展为 Host A/B 实机验收或 Runtime Session / Agent Security workflow 的新一轮 PASS。
