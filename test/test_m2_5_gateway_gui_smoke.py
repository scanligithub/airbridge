from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

# Set this before importing Qt so the test is safe on a hosted Windows runner.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_PACKAGE = REPO_ROOT / "mcp_gateway"
if str(GATEWAY_PACKAGE) not in sys.path:
    sys.path.insert(0, str(GATEWAY_PACKAGE))

from PySide6.QtWidgets import QApplication

import airbridge_app
import airbridge_ui
import serial_worker

from airbridge_mcp_gateway.gateway_policy import GatewayPolicyStore


def _isolated_user_environment(root: str) -> dict[str, str]:
    """Keep GUI adapter discovery away from the real user's client configs."""
    base = Path(root)
    home = base / "user-home"
    return {
        "USERPROFILE": str(home),
        "HOME": str(home),
        "APPDATA": str(base / "appdata"),
        "LOCALAPPDATA": str(base / "local-app-data"),
        "XDG_CONFIG_HOME": str(base / "xdg-config"),
    }

class _CredentialStoreProbe:
    def __init__(self):
        self.present_agents: set[str] = set()

    def exists(self, agent_id: str) -> bool:
        return agent_id in self.present_agents

    def load(self, _agent_id: str) -> str:
        raise AssertionError("GUI status inspection must not load credential secrets")


class _AgentRegistryProbe:
    def __init__(self, active_agents: set[str] | None = None):
        self.active_agents = set(active_agents or set())

    def list_tokens(self, agent_id: str | None = None):
        agents = [agent_id] if agent_id else sorted(self.active_agents)
        result = []
        for current in agents:
            if current not in self.active_agents:
                continue
            token_char = "a" if current == "antigravity" else "b"
            result.append({
                "agent_id": current,
                "token_id": token_char * 32,
                "scopes": [
                    "runtime.read", "eda.versions.read", "request.read",
                    "fs.roots.read", "fs.workspace.open", "fs.read",
                ],
                "enabled": True,
                "created_at": "2026-12-07T00:00:00Z",
                "expires_at": None,
                "label": "Agent registry probe",
            })
        return result


class _ScopeRegistryProbe:
    def __init__(self, agent_id: str, token_id: str, scopes: list[str]):
        self.tokens = [{
            "agent_id": agent_id,
            "token_id": token_id,
            "scopes": list(scopes),
            "enabled": True,
            "created_at": "2026-12-04T00:00:00Z",
            "expires_at": None,
            "label": "GUI scope profile test",
        }]
        self.update_calls = []
        self.audit_events = []
        self.secret_material = "GUI_TEST_SECRET_MUST_NEVER_BE_DISPLAYED"

    def list_tokens(self, agent_id: str | None = None):
        return [
            dict(token) for token in self.tokens
            if agent_id is None or token["agent_id"] == agent_id
        ]

    def update_token_scopes(self, token_id: str, scopes: list[str]):
        token = next(item for item in self.tokens if item["token_id"] == token_id and item["enabled"])
        normalized = sorted(set(scopes))
        token["scopes"] = normalized
        self.update_calls.append((token_id, normalized))
        self.audit_events.append({
            "agent_id": token["agent_id"],
            "token_id": token_id,
            "reason_code": "AGENT_TOKEN_SCOPES_UPDATED",
            "decision": "updated",
        })
        return {"token_id": token_id, "agent_id": token["agent_id"], "scopes": normalized}


class _WorkspaceRegistryProbe:
    def __init__(self, count: int):
        self.count = count
        self.read_calls = 0

    def active_count(self):
        self.read_calls += 1
        return self.count


class _NoopRequestBroker:
    """No durable Runtime broker is needed because the worker is not started."""

    def __init__(self, *_args, **_kwargs):
        pass


class _NoopAntigravityIPCServer:
    """Avoid creating API/Runtime SQLite stores in a GUI-only offscreen test."""

    def __init__(self, worker, port: int = 8888):
        self.worker = worker
        self.port = port

    def start(self) -> None:
        return None

    def begin_shutdown(self) -> None:
        return None

    def wait_for_shutdown(self, timeout=None) -> dict:
        return {"stopped": True}

    def stop(self, timeout=None) -> None:
        return None


class GatewayGuiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt_app = QApplication.instance() or QApplication(["AirBridge-Gateway-GUI-Smoke"])

    def test_legacy_airbridge_app_exports_are_compatible(self):
        self.assertIs(airbridge_app.AirBridgeMainWindow, airbridge_ui.AirBridgeMainWindow)
        self.assertIs(airbridge_app.SerialWorkerSignals, airbridge_ui.SerialWorkerSignals)
        self.assertIs(airbridge_app.RemoteFileDialog, airbridge_ui.RemoteFileDialog)
        self.assertIs(airbridge_app.DARK_STYLE, airbridge_ui.DARK_STYLE)
        self.assertIs(
            airbridge_app.BUILTIN_TEST_ORCAD_TCL,
            airbridge_ui.BUILTIN_TEST_ORCAD_TCL,
        )
        self.assertIs(
            airbridge_app.BUILTIN_TEST_ALLEGRO_SKILL,
            airbridge_ui.BUILTIN_TEST_ALLEGRO_SKILL,
        )
        self.assertIs(airbridge_app.SerialWorker, serial_worker.SerialWorker)
        self.assertIs(
            airbridge_app.AntigravityIPCServer,
            airbridge_ui.AntigravityIPCServer,
        )
        self.assertTrue(callable(airbridge_app.run_gui))
        with patch.object(airbridge_app, "_run_gui", return_value=23) as launcher:
            self.assertEqual(airbridge_app.run_gui(), 23)
            launcher.assert_called_once_with()

    @unittest.skipUnless(os.name == "nt", "Credential Manager GUI controls require Windows")
    def test_agent_credential_buttons_require_registry_and_vault(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-agent-controls-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(
                    airbridge_ui,
                    "AntigravityIPCServer",
                    _NoopAntigravityIPCServer,
                ),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    # No M2.4 Registry on the IPC host: fail closed.
                    self.assertFalse(window.btn_gateway_antigravity_provision.isEnabled())
                    self.assertFalse(window.btn_gateway_antigravity_revoke.isEnabled())

                    window.gateway_security_store = _AgentRegistryProbe({"antigravity"})
                    window.gateway_credential_store.present_agents = {"antigravity"}
                    window.refresh_gateway_settings()

                    # An active server credential blocks duplicate provisioning,
                    # but explicit revoke remains available.
                    self.assertFalse(window.btn_gateway_antigravity_provision.isEnabled())
                    self.assertTrue(window.btn_gateway_antigravity_revoke.isEnabled())

                    # No active credential: Provision is available, while Revoke
                    # is disabled when the corresponding vault item is absent.
                    window.gateway_security_store = _AgentRegistryProbe()
                    window.gateway_credential_store.present_agents = set()
                    window.refresh_gateway_settings()
                    self.assertTrue(window.btn_gateway_antigravity_provision.isEnabled())
                    self.assertFalse(window.btn_gateway_antigravity_revoke.isEnabled())
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_main_window_loads_policy_and_both_client_adapter_panels(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-gui-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(
                    airbridge_ui,
                    "AntigravityIPCServer",
                    _NoopAntigravityIPCServer,
                ),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    self.assertFalse(window.chk_gateway_enabled.isChecked())
                    self.assertFalse(window.chk_gateway_antigravity.isChecked())
                    self.assertFalse(window.chk_gateway_opencode.isChecked())
                    self.assertEqual(
                        window.gateway_antigravity_config_path,
                        window.gateway_antigravity_adapter.cli_global_config(),
                    )
                    self.assertEqual(
                        window.gateway_opencode_config_path,
                        window.gateway_opencode_adapter.global_config(),
                    )
                    self.assertIn(
                        "未安装",
                        window.lbl_gateway_antigravity_adapter_status.text(),
                    )
                    self.assertIn(
                        "未安装",
                        window.lbl_gateway_opencode_adapter_status.text(),
                    )
                    # Source-run tests must never write python.exe as a server command.
                    self.assertFalse(window.gateway_adapter_actions_enabled)
                    self.assertFalse(window.btn_gateway_antigravity_install.isEnabled())
                    self.assertFalse(window.btn_gateway_opencode_install.isEnabled())
                    # The smoke IPC stub exposes no M2.4 registry, so credential
                    # Provision/Revoke buttons must fail closed as well.
                    self.assertFalse(window.btn_gateway_antigravity_provision.isEnabled())
                    self.assertFalse(window.btn_gateway_antigravity_revoke.isEnabled())
                    self.assertFalse(window.btn_gateway_opencode_provision.isEnabled())
                    self.assertFalse(window.btn_gateway_opencode_revoke.isEnabled())

                    # Unsaved GUI checkboxes must not enable a client entry.
                    window.chk_gateway_enabled.setChecked(True)
                    window.chk_gateway_antigravity.setChecked(True)
                    self.assertFalse(
                        window._gateway_adapter_enabled_target("antigravity")
                    )

                    # The durable policy plus a present credential is the
                    # sole source of truth for the client disabled flag.
                    window.gateway_policy_store.write(
                        enabled=True,
                        agents={"antigravity": True, "opencode": False},
                    )
                    window.gateway_credential_store.present_agents = {"antigravity"}
                    window.chk_gateway_enabled.setChecked(False)
                    window.chk_gateway_antigravity.setChecked(False)
                    self.assertTrue(
                        window._gateway_adapter_enabled_target("antigravity")
                    )
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_multi_agent_scope_profile_updates_existing_token_in_place(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-scope-profile-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(
                    airbridge_ui,
                    "AntigravityIPCServer",
                    _NoopAntigravityIPCServer,
                ),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                registry = _ScopeRegistryProbe(
                    "codex",
                    "a" * 32,
                    ["runtime.read", "eda.versions.read", "request.read"],
                )
                try:
                    window.gateway_security_store = registry
                    preset_ids = [
                        window.cmb_gateway_agent.itemData(index)
                        for index in range(window.cmb_gateway_agent.count() - 1)
                    ]
                    self.assertEqual(
                        preset_ids,
                        [
                            "antigravity", "opencode", "claude-code", "codex",
                            "cursor", "gemini-cli", "workbuddy", "dsh",
                        ],
                    )
                    window.cmb_gateway_agent.setCurrentIndex(
                        window.cmb_gateway_agent.findData("codex")
                    )
                    token_id = registry.tokens[0]["token_id"]
                    self.assertFalse(window.btn_gateway_upgrade_scopes.isHidden())
                    self.assertTrue(window.btn_gateway_upgrade_scopes.isEnabled())
                    self.assertIn(token_id[:12], window.lbl_gateway_token_summary.text())
                    with patch.object(
                        airbridge_ui.QMessageBox,
                        "question",
                        return_value=airbridge_ui.QMessageBox.StandardButton.Yes,
                    ):
                        window.upgrade_gateway_agent_scopes("codex")

                    self.assertEqual(len(registry.update_calls), 1)
                    self.assertEqual(registry.update_calls[0][0], token_id)
                    expected_scopes = sorted(airbridge_ui._GATEWAY_FULL_SCOPES)
                    self.assertEqual(registry.update_calls[0][1], expected_scopes)
                    self.assertEqual(registry.tokens[0]["token_id"], token_id)
                    self.assertEqual(registry.audit_events[0]["reason_code"], "AGENT_TOKEN_SCOPES_UPDATED")
                    self.assertNotIn("*", expected_scopes)
                    self.assertNotIn("api.admin", expected_scopes)
                    self.assertNotIn("fs.delete_recursive", expected_scopes)
                    self.assertTrue(window.btn_gateway_upgrade_scopes.isHidden())
                    self.assertIn("Shell + EDA 执行（11 项）", window.lbl_gateway_token_summary.text())
                    self.assertIn("无需重启", window.lbl_gateway_authorization_status.text())
                    visible_text = " ".join(
                        widget.text() for widget in window.findChildren(airbridge_ui.QLabel)
                    )
                    self.assertNotIn(registry.secret_material, visible_text)
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_custom_agent_id_and_local_workspace_status_are_read_only(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-custom-agent-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(
                    airbridge_ui,
                    "AntigravityIPCServer",
                    _NoopAntigravityIPCServer,
                ),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                registry = _ScopeRegistryProbe(
                    "my-custom-agent",
                    "b" * 32,
                    ["runtime.read", "eda.versions.read", "request.read"],
                )
                workspace_registry = _WorkspaceRegistryProbe(2)
                try:
                    window.gateway_security_store = registry
                    custom_index = window.cmb_gateway_agent.findData("__custom__")
                    window.cmb_gateway_agent.setCurrentIndex(custom_index)
                    self.assertFalse(window.ipt_gateway_custom_agent_id.isHidden())
                    window.ipt_gateway_custom_agent_id.setText(" My-Custom-Agent ")
                    window.refresh_gateway_authorization_controls()
                    self.assertEqual(window._selected_gateway_agent_id(), "my-custom-agent")
                    self.assertIn("b" * 12, window.lbl_gateway_token_summary.text())
                    self.assertFalse(window.btn_gateway_upgrade_scopes.isHidden())
                    self.assertTrue(window.btn_gateway_upgrade_scopes.isEnabled())

                    window.ipt_gateway_custom_agent_id.setText("invalid agent id")
                    window.refresh_gateway_authorization_controls()
                    self.assertEqual(window._selected_gateway_agent_id(), "")
                    self.assertTrue(window.btn_gateway_upgrade_scopes.isHidden())
                    self.assertFalse(window.btn_gateway_upgrade_scopes.isEnabled())
                    self.assertIn("Agent ID 无效", window.lbl_gateway_authorization_status.text())

                    self.assertTrue(window._gateway_workspace_status_timer.isActive())
                    self.assertEqual(window._gateway_workspace_status_timer.interval(), 2000)
                    window._gateway_workspace_status_timer.stop()
                    window.worker.workspace_registry = workspace_registry
                    window.refresh_local_workspace_status()
                    self.assertIn("ACTIVE", window.lbl_gateway_workspace_status.text())
                    self.assertIn("2", window.lbl_gateway_workspace_status.text())
                    self.assertIn("只读", window.lbl_gateway_workspace_status.text())
                    self.assertEqual(workspace_registry.read_calls, 1)
                    self.assertEqual(
                        window.gateway_workspace_status_group.findChildren(airbridge_ui.QPushButton),
                        [],
                    )
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_legacy_opencode_adapter_is_offered_for_explicit_migration(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-legacy-opencode-") as temp:
            root = Path(temp)
            config_dir = root / "opencode"
            config_dir.mkdir()
            old_exe = root / "previous-install" / "AirBridge.exe"
            old_exe.parent.mkdir()
            old_exe.write_bytes(b"previous AirBridge build")
            config_path = config_dir / "opencode.json"
            config_path.write_text(
                __import__("json").dumps({
                    "mcp": {
                        "servers": {
                            "airbridge-opencode": {
                                "type": "local",
                                "command": [str(old_exe.resolve()), "mcp", "stdio"],
                                "environment": {"AIRBRIDGE_AGENT_ID": "opencode"},
                                "disabled": True,
                            }
                        }
                    }
                }),
                encoding="utf-8",
            )
            env = _isolated_user_environment(str(root))
            env["OPENCODE_CONFIG_DIR"] = str(config_dir)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(
                    airbridge_ui,
                    "AntigravityIPCServer",
                    _NoopAntigravityIPCServer,
                ),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    # The source-mode guard is normally false; enable only the
                    # UI branch under test, without performing a config write.
                    window.gateway_adapter_actions_enabled = True
                    window.refresh_gateway_adapter_statuses()
                    self.assertIn(
                        "检测到旧版 AirBridge STDIO Adapter",
                        window.lbl_gateway_opencode_adapter_status.text(),
                    )
                    self.assertTrue(window.btn_gateway_opencode_install.isEnabled())
                    self.assertFalse(window.btn_gateway_opencode_remove.isEnabled())
                    self.assertEqual(
                        window.gateway_opencode_config_path,
                        config_path,
                    )
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)


    def test_provision_uses_full_automation_scopes_and_enables_agent(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-provision-full-") as temp:
            env = _isolated_user_environment(temp)
            credential_store = _CredentialStoreProbe()
            calls = []
            registry = _ScopeRegistryProbe("codex", "c" * 32, [])
            registry.tokens.clear()

            def provision(store, args):
                calls.append((args.agent_id, list(args.scope), args.expires_days))
                store.tokens.append({
                    "agent_id": args.agent_id,
                    "token_id": "c" * 32,
                    "scopes": list(args.scope),
                    "enabled": True,
                    "created_at": "2026-12-07T00:00:00Z",
                    "expires_at": None,
                    "label": args.label,
                })
                credential_store.present_agents.add(args.agent_id)
                return {"agent_id": args.agent_id, "token_id": "c" * 32, "scopes": list(args.scope)}

            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=credential_store,
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    window.gateway_security_store = registry
                    from types import SimpleNamespace
                    window.gateway_agent_admin = SimpleNamespace(_provision_agent=provision)
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))
                    self.assertFalse(window.chk_gateway_enabled.isChecked())
                    self.assertFalse(window.chk_gateway_agent_enabled.isChecked())
                    self.assertFalse(window._gateway_policy_is_dirty())
                    with (
                        patch.object(airbridge_ui.QMessageBox, "question", return_value=airbridge_ui.QMessageBox.StandardButton.Yes),
                        patch.object(airbridge_ui.QMessageBox, "information"),
                    ):
                        window.provision_gateway_agent("codex")

                    expected = list(airbridge_ui._GATEWAY_FULL_SCOPES)
                    self.assertEqual(len(expected), 11)
                    self.assertEqual(calls, [("codex", expected, 90)])
                    self.assertEqual(set(registry.tokens[0]["scopes"]), set(expected))
                    self.assertTrue(window.chk_gateway_enabled.isChecked())
                    self.assertTrue(window.chk_gateway_agent_enabled.isChecked())
                    self.assertFalse(window._gateway_policy_is_dirty())
                    enabled, agents = window.gateway_policy_store.read_snapshot()
                    self.assertTrue(enabled)
                    self.assertTrue(agents["codex"])
                    self.assertTrue(window.btn_gateway_upgrade_scopes.isHidden())
                    self.assertIn("Shell + EDA 执行（11 项）", window.lbl_gateway_token_summary.text())
                    codex_idx = window.cmb_gateway_agent.findData("codex")
                    self.assertGreaterEqual(codex_idx, 0)
                    self.assertIn("[已启用]", window.cmb_gateway_agent.itemText(codex_idx))
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_custom_agent_policy_draft_persists_and_reloads(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-custom-policy-") as temp:
            env = _isolated_user_environment(temp)
            credential_store = _CredentialStoreProbe()
            credential_store.present_agents.add("my-custom-agent")
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=credential_store,
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                first = airbridge_ui.AirBridgeMainWindow()
                try:
                    first.cmb_gateway_agent.setCurrentIndex(first.cmb_gateway_agent.findData("__custom__"))
                    first.ipt_gateway_custom_agent_id.setText(" My-Custom-Agent ")
                    first.chk_gateway_agent_enabled.setChecked(True)
                    first.chk_gateway_enabled.setChecked(True)
                    self.assertIn("未保存", first.lbl_gateway_unsaved_status.text())
                    first.save_gateway_settings()
                    enabled, agents = first.gateway_policy_store.read_snapshot()
                    self.assertTrue(enabled)
                    self.assertTrue(agents["my-custom-agent"])
                    self.assertFalse(first._gateway_policy_is_dirty())
                finally:
                    first.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not first._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(first._shutdown_completed)

                second = airbridge_ui.AirBridgeMainWindow()
                try:
                    second.cmb_gateway_agent.setCurrentIndex(second.cmb_gateway_agent.findData("__custom__"))
                    second.ipt_gateway_custom_agent_id.setText("my-custom-agent")
                    self.assertTrue(second.chk_gateway_agent_enabled.isChecked())
                    self.assertTrue(second._gateway_persisted_enabled)
                    self.assertTrue(second._gateway_persisted_agents["my-custom-agent"])
                    self.assertFalse(second._gateway_policy_is_dirty())
                finally:
                    second.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not second._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(second._shutdown_completed)

    def test_revoke_persists_agent_off_before_revoking_token(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-revoke-order-") as temp:
            env = _isolated_user_environment(temp)
            credential_store = _CredentialStoreProbe()
            credential_store.present_agents.add("codex")
            events = []
            registry = _ScopeRegistryProbe("codex", "d" * 32, list(airbridge_ui._GATEWAY_READ_SCOPES))
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=credential_store,
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    window.gateway_policy_store.write(enabled=True, agents={"codex": True})
                    real_store = window.gateway_policy_store

                    class PolicyOrderProbe:
                        def read_snapshot(self):
                            return real_store.read_snapshot()

                        def write(self, *, enabled, agents):
                            events.append(("policy_write", bool(agents.get("codex", False))))
                            return real_store.write(enabled=enabled, agents=agents)

                    def revoke(_store, agent_id):
                        events.append(("revoke", agent_id))
                        registry.tokens.clear()
                        credential_store.present_agents.discard(agent_id)
                        return ({"revoked": True, "credential_cleanup": "deleted"}, 0)

                    window.gateway_policy_store = PolicyOrderProbe()
                    window.gateway_security_store = registry
                    from types import SimpleNamespace
                    window.gateway_agent_admin = SimpleNamespace(_revoke_agent=revoke)
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))
                    with (
                        patch.object(airbridge_ui.QMessageBox, "question", return_value=airbridge_ui.QMessageBox.StandardButton.Yes),
                        patch.object(airbridge_ui.QMessageBox, "information"),
                        patch.object(airbridge_ui.QMessageBox, "warning"),
                        patch.object(airbridge_ui.QMessageBox, "critical"),
                    ):
                        window.revoke_gateway_agent("codex")
                    self.assertEqual(events[0], ("policy_write", False))
                    self.assertEqual(events[1], ("revoke", "codex"))
                    enabled, agents = real_store.read_snapshot()
                    self.assertFalse(agents["codex"])
                    self.assertFalse(credential_store.exists("codex"))
                    codex_idx = window.cmb_gateway_agent.findData("codex")
                    self.assertGreaterEqual(codex_idx, 0)
                    self.assertNotIn("[已启用]", window.cmb_gateway_agent.itemText(codex_idx))
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_unsaved_global_or_selected_agent_state_blocks_adapter_install(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-adapter-dirty-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    window.gateway_adapter_actions_enabled = True
                    window.chk_gateway_enabled.setChecked(True)
                    self.assertTrue(window._gateway_policy_is_dirty())
                    with patch.object(airbridge_ui.QMessageBox, "warning") as warning:
                        window.install_gateway_adapter("antigravity")
                    warning.assert_called_once()
                    self.assertIn("未保存", warning.call_args.args[1])
                    self.assertFalse(window.gateway_policy_store.read_snapshot()[0])

                    # A draft edit for this Agent is also a hard stop, even when
                    # the global switch itself has returned to its persisted value.
                    window.chk_gateway_enabled.setChecked(False)
                    window.chk_gateway_agent_enabled.setChecked(True)
                    self.assertTrue(window._gateway_target_has_unsaved_policy("antigravity"))
                    with patch.object(airbridge_ui.QMessageBox, "warning") as warning_agent:
                        window.install_gateway_adapter("antigravity")
                    warning_agent.assert_called_once()
                    self.assertIn("未保存", warning_agent.call_args.args[1])
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_generic_agents_show_manual_stdio_and_builtin_clients_show_adapter(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-client-stack-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("__custom__"))
                    window.ipt_gateway_custom_agent_id.setText("temporary-agent")
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("__custom__"))
                    self.assertEqual(window.ipt_gateway_custom_agent_id.text(), "temporary-agent")
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))
                    self.assertEqual(window.gateway_client_stack.currentIndex(), 1)
                    manual = window.gateway_client_stack.widget(1)
                    guide = window.lbl_gateway_manual_client_instructions.text()
                    self.assertIn("AirBridge.exe mcp stdio", guide)
                    self.assertIn("AIRBRIDGE_AGENT_ID=codex", guide)
                    self.assertIn("mcp_servers.airbridge", guide)
                    button_texts = [btn.text() for btn in manual.findChildren(airbridge_ui.QPushButton)]
                    self.assertEqual(
                        button_texts,
                        ["复制 JSON 配置", "复制 TOML 配置", "复制 CLI 命令", "AI 自配置提示词…"],
                    )

                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("claude-code"))
                    self.assertEqual(window.gateway_client_stack.currentIndex(), 1)
                    self.assertIn("AIRBRIDGE_AGENT_ID=claude-code", window.lbl_gateway_manual_client_instructions.text())

                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("antigravity"))
                    self.assertEqual(window.gateway_client_stack.currentIndex(), 0)
                    self.assertEqual(window.gateway_builtin_adapter_stack.currentIndex(), 0)
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("opencode"))
                    self.assertEqual(window.gateway_builtin_adapter_stack.currentIndex(), 1)
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_scope_difference_reports_missing_and_extra_scopes(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-scope-diff-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                registry = _ScopeRegistryProbe(
                    "codex", "e" * 32,
                    ["runtime.read", "eda.versions.read", "request.read", "artifact.download"],
                )
                try:
                    window.gateway_security_store = registry
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))
                    self.assertFalse(window.btn_gateway_upgrade_scopes.isHidden())
                    self.assertIn("自定义权限（4 项）", window.lbl_gateway_token_summary.text())
                    captured = []

                    def fake_question(_parent, _title, text, *_args):
                        captured.append(text)
                        return airbridge_ui.QMessageBox.StandardButton.Yes

                    with patch.object(airbridge_ui.QMessageBox, "question", side_effect=fake_question):
                        window.upgrade_gateway_agent_scopes("codex")
                    self.assertEqual(len(captured), 1)
                    self.assertIn("fs.workspace.open", captured[0])
                    self.assertIn("eda.execute", captured[0])
                    self.assertIn("将移除：artifact.download", captured[0])
                    self.assertEqual(registry.tokens[0]["token_id"], "e" * 32)
                    self.assertEqual(set(registry.tokens[0]["scopes"]), set(airbridge_ui._GATEWAY_FULL_SCOPES))
                    self.assertEqual(registry.audit_events[0]["reason_code"], "AGENT_TOKEN_SCOPES_UPDATED")
                    self.assertTrue(window.btn_gateway_upgrade_scopes.isHidden())
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_fixed_gateway_controls_and_workspace_observation_are_not_scrolled(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-fixed-bar-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    window.resize(1160, 820)
                    self.assertNotIn(
                        window.chk_gateway_enabled,
                        window.gateway_sections_splitter.findChildren(airbridge_ui.QCheckBox),
                    )
                    self.assertNotIn(
                        window.btn_gateway_save,
                        window.gateway_sections_splitter.findChildren(airbridge_ui.QPushButton),
                    )
                    self.assertEqual(
                        window.gateway_workspace_status_group.findChildren(airbridge_ui.QPushButton),
                        [],
                    )
                    self.assertEqual(window._gateway_workspace_status_timer.interval(), 2000)
                    window.gateway_workspace_status_group.setToolTip(
                        "Read-only active count; no paths or Agent identity."
                    )
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)


    def test_disabling_persisted_agent_keeps_false_and_policy_reports_agent_disabled(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-agent-disabled-") as temp:
            env = _isolated_user_environment(temp)
            credential_store = _CredentialStoreProbe()
            credential_store.present_agents.add("codex")
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=credential_store,
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    window.gateway_policy_store.write(
                        enabled=True,
                        agents={"codex": True},
                    )
                    window.refresh_gateway_settings()
                    window.cmb_gateway_agent.setCurrentIndex(
                        window.cmb_gateway_agent.findData("codex")
                    )
                    self.assertTrue(window._gateway_persisted_agents["codex"])
                    self.assertTrue(window.chk_gateway_agent_enabled.isChecked())

                    window.chk_gateway_agent_enabled.setChecked(False)
                    self.assertIn("codex", window._gateway_draft_agents)
                    self.assertIs(window._gateway_draft_agents["codex"], False)
                    self.assertTrue(window._gateway_policy_is_dirty())

                    with patch.object(airbridge_ui.QMessageBox, "information"):
                        window.save_gateway_settings()

                    policy_path = window.gateway_policy_store.path
                    payload = json.loads(policy_path.read_text(encoding="utf-8"))
                    self.assertIn("codex", payload["agents"])
                    self.assertIs(payload["agents"]["codex"]["enabled"], False)
                    self.assertEqual(
                        window.gateway_policy_store.check("codex").code,
                        "AGENT_DISABLED",
                    )
                    self.assertFalse(window._gateway_policy_is_dirty())
                    codex_idx = window.cmb_gateway_agent.findData("codex")
                    self.assertGreaterEqual(codex_idx, 0)
                    self.assertIn("[已配置·未启用]", window.cmb_gateway_agent.itemText(codex_idx))
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_unpersisted_agent_toggle_on_then_off_leaves_no_false_policy_entry(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-agent-draft-off-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    window.cmb_gateway_agent.setCurrentIndex(
                        window.cmb_gateway_agent.findData("codex")
                    )
                    self.assertNotIn("codex", window._gateway_persisted_agents)

                    window.chk_gateway_agent_enabled.setChecked(True)
                    self.assertTrue(window._gateway_policy_is_dirty())
                    window.chk_gateway_agent_enabled.setChecked(False)

                    self.assertNotIn("codex", window._gateway_draft_agents)
                    self.assertFalse(window._gateway_policy_is_dirty())
                    self.assertFalse(window.btn_gateway_save.isEnabled())
                    self.assertEqual(
                        window.gateway_policy_store.read_snapshot(),
                        (False, {}),
                    )
                    self.assertFalse(window.gateway_policy_store.path.exists())
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_agent_discovery_grouping_and_ready_filter_keep_configured_custom_agent(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-discovery-") as temp:
            env = _isolated_user_environment(temp)
            home = Path(env["USERPROFILE"])
            home.mkdir(parents=True, exist_ok=True)
            (home / ".cursor").mkdir(parents=True, exist_ok=True)
            policy_store = GatewayPolicyStore(Path(env["LOCALAPPDATA"]) / "AirBridge" / "gateway.json")
            policy_store.write(enabled=True, agents={"custom-lab": False})

            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    cursor_idx = window.cmb_gateway_agent.findData("cursor")
                    custom_idx = window.cmb_gateway_agent.findData("custom-lab")
                    dsh_idx = window.cmb_gateway_agent.findData("dsh")
                    self.assertGreaterEqual(cursor_idx, 0)
                    self.assertGreaterEqual(custom_idx, 0)
                    self.assertGreater(dsh_idx, cursor_idx)
                    self.assertIn("[已安装]", window.cmb_gateway_agent.itemText(cursor_idx))
                    self.assertIn("[已配置·未启用]", window.cmb_gateway_agent.itemText(custom_idx))
                    # Saving an enabled agent with active token+vault refreshes badge immediately.
                    credential_store = window.gateway_credential_store
                    credential_store.present_agents.add("cursor")
                    window.gateway_security_store = _AgentRegistryProbe({"cursor"})
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("cursor"))
                    window.chk_gateway_enabled.setChecked(True)
                    window.chk_gateway_agent_enabled.setChecked(True)
                    with patch.object(airbridge_ui.QMessageBox, "information"):
                        window.save_gateway_settings()
                    self.assertIn(
                        "[已启用]",
                        window.cmb_gateway_agent.itemText(window.cmb_gateway_agent.findData("cursor")),
                    )
                    window.chk_gateway_agent_enabled.setChecked(False)
                    with patch.object(airbridge_ui.QMessageBox, "information"):
                        window.save_gateway_settings()
                    self.assertIn(
                        "[已配置·未启用]",
                        window.cmb_gateway_agent.itemText(window.cmb_gateway_agent.findData("cursor")),
                    )

                    window.chk_gateway_only_ready.setChecked(True)
                    self.assertGreaterEqual(window.cmb_gateway_agent.findData("cursor"), 0)
                    self.assertGreaterEqual(window.cmb_gateway_agent.findData("custom-lab"), 0)
                    self.assertEqual(window.cmb_gateway_agent.findData("dsh"), -1)
                    self.assertGreaterEqual(window.cmb_gateway_agent.findData("__custom__"), 0)
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_manual_stdio_uses_real_exe_path_and_copies_snippets_without_secret(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-copy-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    real_exe = Path(r"D:\Apps\AirBridge\AirBridge.exe")
                    window.gateway_adapter_executable = real_exe
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))

                    guide = window.lbl_gateway_manual_client_instructions.text()
                    self.assertIn(str(real_exe), guide)
                    self.assertNotIn("C:\\\\Program Files", guide)

                    window.btn_gateway_copy_json.click()
                    copied_json = json.loads(QApplication.clipboard().text())
                    self.assertEqual(copied_json["mcpServers"]["airbridge"]["command"], str(real_exe))
                    self.assertEqual(copied_json["mcpServers"]["airbridge"]["env"], {"AIRBRIDGE_AGENT_ID": "codex"})

                    window.btn_gateway_copy_toml.click()
                    copied_toml = QApplication.clipboard().text()
                    self.assertIn('AIRBRIDGE_AGENT_ID = "codex"', copied_toml)
                    self.assertNotIn("Bearer", copied_toml)

                    window.btn_gateway_copy_cli.click()
                    copied_cli = QApplication.clipboard().text()
                    self.assertIn("codex mcp add airbridge", copied_cli)
                    self.assertIn(str(real_exe), copied_cli)
                    self.assertTrue(window.btn_gateway_copy_toml.isEnabled())

                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("dsh"))
                    dsh_guide = window.lbl_gateway_manual_client_instructions.text()
                    self.assertIn("AIRBRIDGE_AGENT_ID=dsh", dsh_guide)
                    self.assertNotIn("Codex", dsh_guide)
                    self.assertNotIn("TOML", dsh_guide)
                    self.assertFalse(window.btn_gateway_copy_toml.isEnabled())
                    self.assertFalse(window.btn_gateway_copy_cli.isEnabled())

                    # Long real EXE paths / CLI commands must not inflate section min width.
                    long_exe = Path(
                        r"E:\download\AirBridge-Windows-x64-1ae61dc8a77dbc1e86ddf1bf2b3357f7cfbd6fb9\AirBridge.exe"
                    )
                    window.gateway_adapter_executable = long_exe
                    for agent_id in ("claude-code", "cursor", "codex"):
                        window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData(agent_id))
                        self.qt_app.processEvents()
                        self.assertLess(window.gateway_client_group.minimumSizeHint().width(), 400)
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)

    def test_builtin_adapter_panel_tracks_active_page_height_and_splitter_resizes(self):
        with tempfile.TemporaryDirectory(prefix="airbridge-gateway-layout-") as temp:
            env = _isolated_user_environment(temp)
            with (
                patch.dict(os.environ, env, clear=False),
                patch(
                    "airbridge_mcp_gateway.credential_store.default_credential_store",
                    return_value=_CredentialStoreProbe(),
                ),
                patch.object(serial_worker.SerialWorker, "start", lambda _self: None),
                patch.object(serial_worker, "RequestBroker", _NoopRequestBroker),
                patch.object(airbridge_ui, "AntigravityIPCServer", _NoopAntigravityIPCServer),
            ):
                window = airbridge_ui.AirBridgeMainWindow()
                try:
                    self.assertEqual(window.main_splitter.orientation(), airbridge_ui.Qt.Orientation.Vertical)
                    self.assertEqual(window.main_splitter.count(), 2)
                    self.assertFalse(window.main_splitter.childrenCollapsible())

                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))
                    self.qt_app.processEvents()
                    manual_hint_height = window.gateway_client_stack.sizeHint().height()

                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("opencode"))
                    self.qt_app.processEvents()
                    opencode_hint_height = window.gateway_client_stack.sizeHint().height()
                    self.assertLess(opencode_hint_height, manual_hint_height)

                    window.main_splitter.setSizes([620, 100])
                    self.qt_app.processEvents()
                    sizes = window.main_splitter.sizes()
                    self.assertGreater(sizes[0], sizes[1])

                    window.show()
                    window.tabs.setCurrentIndex(window.tabs.count() - 1)
                    self.qt_app.processEvents()
                    self.assertEqual(
                        window.gateway_sections_splitter.orientation(),
                        airbridge_ui.Qt.Orientation.Vertical,
                    )
                    self.assertEqual(window.gateway_sections_splitter.count(), 2)
                    self.assertFalse(window.gateway_sections_splitter.childrenCollapsible())
                    # Section group box headers must stay fixed outside their inner scroll areas.
                    self.assertIs(window.gateway_sections_splitter.widget(0), window.gateway_credential_group)
                    self.assertIs(window.gateway_sections_splitter.widget(1), window.gateway_client_group)
                    self.assertTrue(window.gateway_credential_group.isAncestorOf(window.gateway_scroll))
                    self.assertTrue(window.gateway_client_group.isAncestorOf(window.gateway_client_scroll))

                    # Switching Agents resets the 02 client panel scroll position to the top.
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("codex"))
                    window.gateway_sections_splitter.setSizes([120, 100])
                    self.qt_app.processEvents()
                    window.gateway_client_scroll.verticalScrollBar().setValue(50)
                    window.cmb_gateway_agent.setCurrentIndex(window.cmb_gateway_agent.findData("claude-code"))
                    self.qt_app.processEvents()
                    self.assertEqual(window.gateway_client_scroll.verticalScrollBar().value(), 0)

                    window.gateway_sections_splitter.setSizes([120, 320])
                    self.qt_app.processEvents()
                    section_sizes = window.gateway_sections_splitter.sizes()
                    self.assertGreater(section_sizes[1], section_sizes[0])

                    # Line spacing inside 01 must remain fixed when dragged taller.
                    window.gateway_sections_splitter.setSizes([280, 120])
                    self.qt_app.processEvents()
                    cred_gap_tall = (
                        window.lbl_gateway_token_summary.y()
                        - window.chk_gateway_agent_enabled.geometry().bottom()
                    )
                    window.gateway_sections_splitter.setSizes([120, 280])
                    self.qt_app.processEvents()
                    cred_gap_short = (
                        window.lbl_gateway_token_summary.y()
                        - window.chk_gateway_agent_enabled.geometry().bottom()
                    )
                    self.assertEqual(cred_gap_tall, cred_gap_short)
                finally:
                    window.close()
                    deadline = __import__("time").monotonic() + 2.0
                    while not window._shutdown_completed and __import__("time").monotonic() < deadline:
                        self.qt_app.processEvents()
                        __import__("time").sleep(0.01)
                    self.assertTrue(window._shutdown_completed)



if __name__ == "__main__":
    unittest.main()
