"""Lightweight read-only client installation discovery and STDIO snippet builders."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
from typing import Callable, Mapping


@dataclass(frozen=True)
class ClientDetection:
    """Result of a lightweight local client installation probe."""

    agent_id: str
    installed: bool
    evidence: str = ""


@dataclass(frozen=True)
class ManualStdioSnippets:
    """Generated configuration snippets and AI self-setup prompt for manual STDIO."""

    command_path: str
    is_placeholder: bool
    json_snippet: str
    toml_snippet: str | None
    cli_command: str | None
    ai_prompt: str
    display_text: str


_PLACEHOLDER_EXECUTABLE = r"C:\Program Files\AirBridge\AirBridge.exe"
_JSON_ONLY_PRESET_AGENTS = frozenset({"claude-code", "cursor", "gemini-cli", "workbuddy", "dsh"})


def _candidate_paths(
    home_dir: Path,
    env_map: Mapping[str, str],
) -> dict[str, tuple[tuple[Path, ...], tuple[str, ...]]]:
    appdata = Path(env_map["APPDATA"]).expanduser() if env_map.get("APPDATA") else None
    localappdata = (
        Path(env_map["LOCALAPPDATA"]).expanduser() if env_map.get("LOCALAPPDATA") else None
    )

    opencode_paths: list[Path] = []
    if env_map.get("OPENCODE_CONFIG_DIR", "").strip():
        opencode_paths.append(Path(env_map["OPENCODE_CONFIG_DIR"].strip()).expanduser())
    if env_map.get("XDG_CONFIG_HOME", "").strip():
        opencode_paths.append(Path(env_map["XDG_CONFIG_HOME"].strip()).expanduser() / "opencode")
    opencode_paths.append(home_dir / ".config" / "opencode")

    codex_paths: list[Path] = []
    if env_map.get("CODEX_HOME", "").strip():
        codex_paths.append(Path(env_map["CODEX_HOME"].strip()).expanduser())
    codex_paths.append(home_dir / ".codex")

    cursor_paths: list[Path] = [home_dir / ".cursor"]
    if appdata is not None:
        cursor_paths.append(appdata / "Cursor")
    if localappdata is not None:
        cursor_paths.append(localappdata / "Programs" / "cursor")

    antigravity_paths: list[Path] = [home_dir / ".gemini"]
    if localappdata is not None:
        antigravity_paths.append(localappdata / "Programs" / "Antigravity")

    workbuddy_paths: list[Path] = [home_dir / ".workbuddy"]
    if appdata is not None:
        workbuddy_paths.append(appdata / "WorkBuddy")

    return {
        "antigravity": (tuple(antigravity_paths), ("antigravity",)),
        "opencode": (tuple(opencode_paths), ("opencode",)),
        "claude-code": ((home_dir / ".claude", home_dir / ".claude.json"), ("claude",)),
        "codex": (tuple(codex_paths), ("codex",)),
        "cursor": (tuple(cursor_paths), ("cursor",)),
        "gemini-cli": ((home_dir / ".gemini",), ("gemini",)),
        "workbuddy": (tuple(workbuddy_paths), ("workbuddy",)),
        "dsh": ((home_dir / ".dsh",), ("dsh",)),
    }


def detect_installed_clients(
    *,
    home: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> dict[str, ClientDetection]:
    """Probe known user config directories and PATH binaries without launching subprocesses."""
    env_map = env if env is not None else os.environ
    home_dir = Path(home).expanduser() if home is not None else Path(env_map.get("USERPROFILE") or env_map.get("HOME") or Path.home()).expanduser()
    resolver = which_fn if which_fn is not None else shutil.which
    path_env = env_map.get("PATH")

    results: dict[str, ClientDetection] = {}
    for agent_id, (paths, binaries) in _candidate_paths(home_dir, env_map).items():
        detected_evidence = ""
        for candidate in paths:
            try:
                if candidate.exists():
                    detected_evidence = f"path:{candidate}"
                    break
            except OSError:
                continue
        if not detected_evidence:
            for binary in binaries:
                try:
                    resolved = resolver(binary, path=path_env) if resolver is shutil.which else resolver(binary)
                except TypeError:
                    resolved = resolver(binary)
                except OSError:
                    resolved = None
                if resolved:
                    detected_evidence = f"cli:{binary}"
                    break
        results[agent_id] = ClientDetection(
            agent_id=agent_id,
            installed=bool(detected_evidence),
            evidence=detected_evidence,
        )
    return results


def _cli_command_for_agent(agent_id: str, command_path: str) -> str | None:
    quoted_exe = f'"{command_path}"'
    if agent_id == "claude-code":
        return f"claude mcp add airbridge -s user -e AIRBRIDGE_AGENT_ID={agent_id} -- {quoted_exe} mcp stdio"
    if agent_id == "codex":
        return f"codex mcp add airbridge --env AIRBRIDGE_AGENT_ID={agent_id} -- {quoted_exe} mcp stdio"
    if agent_id == "gemini-cli":
        return f"gemini mcp add airbridge -s user -e AIRBRIDGE_AGENT_ID={agent_id} {quoted_exe} mcp stdio"
    return None


def _toml_snippet_for_agent(agent_id: str, command_path: str) -> tuple[str | None, str | None]:
    if agent_id in _JSON_ONLY_PRESET_AGENTS:
        return None, None
    toml_cmd = json.dumps(command_path, ensure_ascii=False)
    toml_agent = json.dumps(agent_id, ensure_ascii=False)
    snippet = (
        "[mcp_servers.airbridge]\n"
        f"command = {toml_cmd}\n"
        'args = ["mcp", "stdio"]\n'
        f"env = {{ AIRBRIDGE_AGENT_ID = {toml_agent} }}"
    )
    heading = "Codex TOML 配置：" if agent_id == "codex" else "通用 TOML 配置（如 Codex）："
    return heading, snippet


def build_manual_stdio_snippets(
    agent_id: str,
    executable_path: str | os.PathLike[str] | None,
    display_name: str | None = None,
) -> ManualStdioSnippets:
    """Build JSON, optional TOML, optional CLI command, and AI self-setup prompt for manual STDIO."""
    raw_exe = str(executable_path).strip() if executable_path is not None else ""
    is_placeholder = not bool(raw_exe)
    command_path = raw_exe or _PLACEHOLDER_EXECUTABLE

    json_payload = {
        "mcpServers": {
            "airbridge": {
                "command": command_path,
                "args": ["mcp", "stdio"],
                "env": {"AIRBRIDGE_AGENT_ID": agent_id},
            }
        }
    }
    json_snippet = json.dumps(json_payload, indent=2, ensure_ascii=False)

    toml_heading, toml_snippet = _toml_snippet_for_agent(agent_id, command_path)

    cli_command = _cli_command_for_agent(agent_id, command_path)
    target_label = display_name or agent_id
    placeholder_note = (
        "\n注意：当前为源码调试模式，请先将 command 替换为本机正式 AirBridge.exe 的完整路径。\n"
        if is_placeholder
        else ""
    )

    ai_prompt = (
        f"请帮我把 AirBridge MCP 服务接入到你当前（{target_label}）的全局 MCP 配置中：\n"
        "1. 先定位并备份你当前的全局 MCP 配置文件，保留其他已有的 MCP Server 与注释。\n"
        '2. 新增或更新名为 "airbridge" 的本地 STDIO MCP Server：\n'
        f"   - command: {command_path}\n"
        '   - args: ["mcp", "stdio"]\n'
        f"   - env: AIRBRIDGE_AGENT_ID = {agent_id}\n"
        "3. 安全要求：不要读取、写入或索要任何 Token / Secret（运行时会由 AirBridge.exe 自动从本机 Windows Credential Manager 读取）。\n"
        "4. 修改完成后，告诉我实际修改的配置文件路径，并提醒我重启或重载 MCP 客户端使其生效。"
    )

    toml_block = f"\n\n{toml_heading}\n{toml_snippet}" if (toml_heading and toml_snippet) else ""
    cli_block = f"\n\nCLI 一键添加命令参考：\n{cli_command}" if cli_command else ""
    path_hint = (
        "当前为源码运行模式，示例路径为占位符；请替换为正式安装的 AirBridge.exe 路径。"
        if is_placeholder
        else f"已自动填入本机 AirBridge.exe 真实路径：{command_path}"
    )

    display_text = (
        "启动命令：AirBridge.exe mcp stdio\n"
        f"环境变量：AIRBRIDGE_AGENT_ID={agent_id}\n"
        f"{path_hint}\n\n"
        "通用 JSON MCP 配置：\n"
        f"{json_snippet}"
        f"{toml_block}"
        f"{cli_block}"
        f"{placeholder_note}"
    )

    return ManualStdioSnippets(
        command_path=command_path,
        is_placeholder=is_placeholder,
        json_snippet=json_snippet,
        toml_snippet=toml_snippet,
        cli_command=cli_command,
        ai_prompt=ai_prompt,
        display_text=display_text,
    )
