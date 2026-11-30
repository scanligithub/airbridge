# AirBridge Phase 1.5 收口归档 v1.0

**状态：** Phase 1.5 准出；待本归档 PR 审阅与合并  
**归档日期：** 2026-11-30  
**归档代码基线：** `main@e4be51c05acb466cdb5c3c07976bc3282e19f161`  
**范围：** P1.5-04A / 04B / 04C / 04D；仅记录结构拆分结果，不修改 Transport Core 或运行时行为。

## 1. 结论

Phase 1.5 的四个结构拆分步骤已全部合并至 `main`：

- `SerialWorker` → `serial_worker.py`
- `AntigravityIPCServer` → `http_api.py`
- Qt UI → `airbridge_ui.py`
- Qt 应用启动器 → `airbridge_gui.py`

`airbridge_app.py` 保留为向后兼容 facade；`airbridge_entry.py` 未修改。PR #35–#38 的三套相关 Workflow 均在各自 PR 最终 HEAD 上成功。PR #38 的 Windows EXE 构建还实际检查了五个模块均存在于冻结归档。

**准出判断：Phase 1.5 结构拆分准出。** 本结论不表示所有既有生命周期问题已解决，也不表示 Host A / Host B 本轮完成了实体机验收。下一阶段按主路线进入 Phase 2（通用 Transport v1.1）；本 PR 不提前修改 Transport Core。

## 2. 拆分后的模块依赖与入口边界

### 2.1 运行时依赖图

```mermaid
flowchart TD
    ENTRY[airbridge_entry.py]
    ENTRY -->|mcp stdio 分支| STDIO[stdio_io.py + airbridge_mcp_gateway]
    ENTRY -->|GUI 默认分支，延迟导入| APP[airbridge_app.py 兼容 facade]
    APP --> GUI[airbridge_gui.py]
    APP --> UI[airbridge_ui.py：兼容导出]
    APP --> HTTP[http_api.py：兼容导出]
    APP --> WORKER[serial_worker.py：兼容导出]
    GUI --> UI
    UI --> WORKER
    UI --> HTTP
    WORKER -.->|TYPE_CHECKING，仅类型注解| UI
```

说明：

- `airbridge_entry.py` 先判断 `mcp stdio`，该分支只加载 STDIO 所需模块；不导入 `airbridge_app`、`airbridge_ui`、`airbridge_gui` 或 Qt。
- GUI 默认分支才延迟导入 `airbridge_app.run_gui()`。
- `airbridge_gui.py` 只负责创建 `QApplication`、创建并显示 `AirBridgeMainWindow`、运行事件循环。
- `airbridge_ui.py` 使用 `serial_worker.SerialWorker` 和 `http_api.AntigravityIPCServer`；不通过 facade 回绕。
- `serial_worker.py` 对 `airbridge_ui.SerialWorkerSignals` 的引用仅位于 `TYPE_CHECKING`，不是运行时反向依赖。
- `http_api.py` 使用 Worker 注入；不导入 Qt UI。
- `airbridge_app.py` 有意作为兼容聚合层导出既有公共名称，不应被误认为底层 Worker / HTTP / UI 模块的依赖方向。

### 2.2 导入隔离验收

- `test/test_serial_worker_import.py`：验证导入 Worker 不加载 `PySide6*`、`airbridge_app`、`airbridge_ui` 或 `airbridge_gui`。
- `test/test_http_api_import.py`：验证导入 HTTP API 不加载 `PySide6*`、`airbridge_app`、`airbridge_ui` 或 `airbridge_gui`。
- `test/test_airbridge_entry.py`：保持 STDIO 入口不加载 GUI 的断言。
- `test/test_m2_5_gateway_gui_smoke.py`：验证旧 facade 导出身份及 `airbridge_app.run_gui()` 委托行为。

这些是自动化导入边界测试；不是对每一种打包环境或每个 Host 的完整 GUI 人工验收。

## 3. P1.5-04A/B/C/D 交付与 PR 证据

所有下列 PR 均已 Squash Merge。表中“合并 SHA”是进入 main 的提交；“PR HEAD”是三套 PR Workflow 实际验证的代码提交。两者不可混为同一 SHA。

| 阶段 | PR | PR 最终 HEAD | main 合并提交 |
|---|---:|---|---|
| P1.5-04A SerialWorker | [#35](https://github.com/scanligithub/airbridge/pull/35) | `c3f5576e6c07572657f7471419e54395a5849921` | `7f0bc783c6b47544724527b594a0ad5b708eaf83` |
| P1.5-04B HTTP API | [#36](https://github.com/scanligithub/airbridge/pull/36) | `29bf22cea0dcd50fd2c32d53d2f54d039d1a1872` | `7d73c10c158ff207ea465ff2b8250b31c7d384c2` |
| P1.5-04C Qt UI | [#37](https://github.com/scanligithub/airbridge/pull/37) | `5bd67fa30520774631287973dc7b9313a35899e4` | `4d849e07c0792f1f0f081ccfc2e8dd0006423036` |
| P1.5-04D GUI launcher | [#38](https://github.com/scanligithub/airbridge/pull/38) | `c29ff0af4622a724fccb60bb5df55478fda69a32` | `e4be51c05acb466cdb5c3c07976bc3282e19f161` |

### 3.1 各 PR 的三套 Workflow

下列每个 PR 最终 HEAD 上，Runtime Session CI、Agent Security、Windows EXE Build 的 Check-Runs 均为 completed / success：

| PR | Runtime Session CI | Agent Security | Windows EXE Build |
|---|---:|---:|---:|
| #35 | [46340397800](https://github.com/scanligithub/airbridge/actions/runs/46340397800) | [46340397802](https://github.com/scanligithub/airbridge/actions/runs/46340397802) | [46340397841](https://github.com/scanligithub/airbridge/actions/runs/46340397841) |
| #36 | [46343801225](https://github.com/scanligithub/airbridge/actions/runs/46343801225) | [46343801221](https://github.com/scanligithub/airbridge/actions/runs/46343801221) | [46343801210](https://github.com/scanligithub/airbridge/actions/runs/46343801210) |
| #37 | [46345718687](https://github.com/scanligithub/airbridge/actions/runs/46345718687) | [46345718794](https://github.com/scanligithub/airbridge/actions/runs/46345718794) | [46345718713](https://github.com/scanligithub/airbridge/actions/runs/46345718713) |
| #38 | [46348882348](https://github.com/scanligithub/airbridge/actions/runs/46348882348) | [46348882325](https://github.com/scanligithub/airbridge/actions/runs/46348882325) | [46348882306](https://github.com/scanligithub/airbridge/actions/runs/46348882306) |

Runtime Session CI 包含 Python 3.10 / 3.11 / 3.12 的协议与 A/B duplex simulation 检查；Agent Security 包含 Python 3.10 / 3.11 / 3.12；Windows Build 包含编译、入口与 GUI smoke、测试、PyInstaller 构建和 Frozen STDIO pipe smoke。

### 3.2 合并后 main push 记录

GitHub Actions API 对合并提交 `e4be51c05acb466cdb5c3c07976bc3282e19f161` 的 main push 记录为：

| Workflow | Run ID | Head SHA | 结果 |
|---|---:|---|---|
| Runtime Session CI (hosted Windows) | [46355919367](https://github.com/scanligithub/airbridge/actions/runs/46355919367) | `e4be51c05acb466cdb5c3c07976bc3282e19f161` | success |
| AirBridge Windows EXE Build | [46355919339](https://github.com/scanligithub/airbridge/actions/runs/46355919339) | `e4be51c05acb466cdb5c3c07976bc3282e19f161` | success |

该 main push 没有 Agent Security Workflow 运行记录；不能把 PR HEAD 上的 Agent Security 成功记录改写成 main push 检查。Agent Security 在本次 P1.5 归档中以 PR #35–#38 的对应成功记录为证据。

## 4. Frozen Windows EXE 与五模块归档检查

PR #38 的 Windows EXE Build Run [46348882306](https://github.com/scanligithub/airbridge/actions/runs/46348882306) 在 Windows Runner 上构建 `dist/AirBridge.exe` 后运行：

```powershell
python scripts/verify_frozen_modules.py --exe dist/AirBridge.exe
```

检查器通过 PyInstaller CArchive / PYZ TOC 递归读取归档，不启动 GUI，也不执行冻结程序。日志对五个必需模块均输出 FOUND：

| 冻结模块 | 结果 |
|---|---|
| `serial_worker` | FOUND |
| `http_api` | FOUND |
| `airbridge_ui` | FOUND |
| `airbridge_gui` | FOUND |
| `airbridge_app` | FOUND |

结论：五个指定模块均已包含在本次 CI 生成的 EXE 冻结归档中。该检查不替代安装后启动、GUI 交互或 Host A/B 实机验收。

本次 PR #38 构建产物记录：

- Artifact：`AirBridge-Windows-x64-3b10ef2ed0e2b7458928de248ac94b139c80b2b0`
- Artifact ID：`15345751179`
- Artifact ZIP SHA256：`f25bf941b20380d7432a65b58905bd910c54b1db6d0868af9f59c51658620893`
- ZIP size：61,580,565 bytes
- `dist/AirBridge.exe` SHA256：`8a32519d284a2f6da1fb75871218a3d58ba097dedb86e933d787dcf1f366e1d2`

Artifact ZIP digest 与 EXE 文件 SHA256 是不同对象，不能互相替代。Artifact 下载与保留期限以 GitHub Actions 页面显示为准。

## 5. 旧 EDA 兼容路径保留清单

Phase 1.5 只做结构搬迁，没有以通用 Transport 替代旧 EDA 实现，也没有删除以下兼容路径。当前 main 源码树仍可定位这些实现：

| 旧路径 / 符号 | 当前所在位置 / 证据 | Phase 1.5 处理 |
|---|---|---|
| `eda_engine.py` / `EDAExecutor` | `eda_engine.py`，`EDAExecutor` 类仍存在 | 保留 |
| `capture_tcl_bridge.py` / `CaptureTclAdapter` | `capture_tcl_bridge.py`，`CaptureTclAdapter` 类仍存在 | 保留 |
| `/api/v1/eda/execute` | `http_api.py` 路由仍存在，兼容别名 `/api/eda/exec` 亦保留 | 保留 |
| `skill/orcad-capture/` | Skill 目录、SKILL.md、bridge 及 scripts 仍存在 | 保留 |
| `skill/orcad-pdf-export/` | Skill 目录、SKILL.md、references 及 scripts 仍存在 | 保留 |

这些路径按既定架构实行特性冻结：不在 Phase 1.5 新增 EDA 业务特性，也不提前删除。必要的安全修复、兼容性修复和 CI 维护仍可另行进行。未来退役必须等通用 Transport 和独立 Skill 替代路径完成覆盖及验收后，按独立阶段执行。

## 6. 明确留存的生命周期缺口

Phase 1.5 没有修复或改变 GUI / Worker / Broker 的关闭生命周期。

在当前 `airbridge_ui.py` 的 `AirBridgeMainWindow.closeEvent()` 中，关闭路径调用 `self.ipc.stop()` 并处理失败情况；没有停止或 join `self.worker`。当前 `serial_worker.py` 初始化 `self.request_broker = RequestBroker()`，但本次关闭路径没有调用 RequestBroker 的关闭方法。

因此，下列既有问题仍登记为后续独立生命周期 PR 的工作项：

1. 设计并实现 SerialWorker 的明确停止协议，覆盖正在运行、串口读写、异步文件传输和 pending 请求等状态。
2. 关闭窗口时有序停止 Worker，并等待线程退出；定义超时及无法安全退出时的 fail-closed 行为。
3. 明确 RequestBroker 的关闭 / drain 语义，并在正确的所有权层执行。
4. 为正常关闭、关闭超时、Worker 异常和 Broker 未完成任务补充测试。

**本轮未修改上述行为。** 因而 Phase 1.5 的结论是“已完成计划范围内的结构拆分和兼容性验证”，不是“整个应用生命周期已无缺口”。后续应以单独 PR 处理，不能把生命周期修复混入本次文档归档。

## 7. Host A / Host B 验收边界

本轮 Phase 1.5 收口使用 GitHub 远端源码审阅、GitHub Actions Hosted Windows CI、Frozen EXE 构建和 STDIO pipe smoke 作为证据。

**本轮没有执行 Host A / Host B 实体机部署或物理链路验收。** 不据此宣称：
- 新 EXE 已部署到 Host A 或 Host B；
- GUI 在目标主机已完成手工启动 / 关闭验收；
- Host A ↔ Host B 真实串口链路已完成 P1.5 回归；
- 真实 Capture / Allegro 生命周期或旧 EDA 路径已完成回归。

CI 的 A/B duplex simulation 是托管环境内的生产 Worker 双端模拟，不等同于物理串口双机验收。

## 8. Phase 1.5 准出与下一阶段

Phase 1.5 的计划内结构搬迁、兼容 facade、入口隔离、导入隔离和冻结模块归档检查均已交付；PR #35–#38 已合并，PR HEAD 三套 Workflow 全绿，合并后的 main Runtime Session CI 与 Windows EXE Build 也成功。

**Phase 1.5 准出。下一阶段进入 Phase 2：通用 Transport v1.1。**

Phase 2 应以主计划为准，独立设计和实现 TransportProvider v1.1、RFS 原语、三态 / 七态兼容契约、异步后台 Artifact-RFS、控制面 / 数据面分离与 FakeProvider 故障注入。本归档 PR 不实施上述功能，不修改 Transport Core。

## 9. 关联文档

- [文档索引](README.md)
- [通用架构建设方案与实施计划 v1.0](AirBridge_通用架构建设方案与实施计划_v1.0.md)
- [Phase 1 / Phase 1.5 实施任务拆分 v1.0](AirBridge_Phase1_Phase1_5_实施任务拆分_v1.0.md)
- [P1.5-03 拆包前行为等价测试基线 v1.0](AirBridge_P1.5-03_拆包前行为等价测试基线_v1.0.md)
