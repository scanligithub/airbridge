"""Unit tests for lightweight MCP client discovery and manual STDIO snippet generation."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "mcp_gateway"))

from airbridge_mcp_gateway.client_discovery import (  # noqa: E402
    build_manual_stdio_snippets,
    detect_installed_clients,
)


def test_detect_installed_clients_uses_paths_and_which_without_subprocess(tmp_path, monkeypatch):
    def _forbid_subprocess(*_args, **_kwargs):
        raise AssertionError("detect_installed_clients must not spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)

    home = tmp_path / "home"
    home.mkdir()
    (home / ".cursor").mkdir()
    (home / ".claude.json").write_text("{}", encoding="utf-8")
    codex_home = tmp_path / "custom_codex"
    codex_home.mkdir()

    env = {
        "USERPROFILE": str(home),
        "CODEX_HOME": str(codex_home),
        "APPDATA": str(tmp_path / "appdata"),
        "LOCALAPPDATA": str(tmp_path / "localappdata"),
        "PATH": "",
    }

    def _fake_which(name: str) -> str | None:
        return r"C:\Tools\gemini.exe" if name == "gemini" else None

    detected = detect_installed_clients(home=home, env=env, which_fn=_fake_which)

    assert detected["cursor"].installed is True
    assert detected["cursor"].evidence.startswith("path:")
    assert detected["claude-code"].installed is True
    assert detected["codex"].installed is True
    assert detected["gemini-cli"].installed is True
    assert detected["gemini-cli"].evidence == "cli:gemini"
    assert detected["opencode"].installed is False
    assert detected["workbuddy"].installed is False
    assert detected["dsh"].installed is False


def test_build_manual_stdio_snippets_with_real_executable():
    exe_path = r"D:\Tools\AirBridge\AirBridge.exe"
    snippets = build_manual_stdio_snippets("codex", exe_path, display_name="Codex")

    assert snippets.is_placeholder is False
    assert snippets.command_path == exe_path

    parsed_json = json.loads(snippets.json_snippet)
    server = parsed_json["mcpServers"]["airbridge"]
    assert server["command"] == exe_path
    assert server["args"] == ["mcp", "stdio"]
    assert server["env"] == {"AIRBRIDGE_AGENT_ID": "codex"}

    assert 'command = "D:\\\\Tools\\\\AirBridge\\\\AirBridge.exe"' in snippets.toml_snippet
    assert 'AIRBRIDGE_AGENT_ID = "codex"' in snippets.toml_snippet
    assert "Codex TOML 配置：" in snippets.display_text
    assert snippets.cli_command is not None
    assert "codex mcp add airbridge" in snippets.cli_command
    assert exe_path in snippets.ai_prompt
    assert "AIRBRIDGE_AGENT_ID = codex" in snippets.ai_prompt
    assert "Bearer" not in snippets.ai_prompt


def test_build_manual_stdio_snippets_omits_toml_for_json_only_presets():
    exe_path = r"D:\Tools\AirBridge\AirBridge.exe"
    for agent_id in ("dsh", "cursor", "claude-code", "gemini-cli", "workbuddy"):
        snippets = build_manual_stdio_snippets(agent_id, exe_path)
        assert snippets.toml_snippet is None
        assert "TOML" not in snippets.display_text
        assert "Codex" not in snippets.display_text


def test_build_manual_stdio_snippets_placeholder_when_none():
    snippets = build_manual_stdio_snippets("my-custom-agent", None)

    assert snippets.is_placeholder is True
    assert "python.exe" not in snippets.command_path.lower()
    assert snippets.toml_snippet is not None
    assert "通用 TOML 配置（如 Codex）：" in snippets.display_text
    assert snippets.cli_command is None
    assert "源码" in snippets.display_text
    assert "my-custom-agent" in snippets.ai_prompt
