from __future__ import annotations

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
        return [
            {"agent_id": current, "enabled": current in self.active_agents}
            for current in agents
        ]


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


if __name__ == "__main__":
    unittest.main()
