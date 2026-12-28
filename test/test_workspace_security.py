"""Tests for dynamic Agent-owned RFS Workspaces."""
from __future__ import annotations

import base64
import contextlib
import ntpath
import os
import subprocess
import tempfile
import unittest
import uuid
from unittest.mock import patch

from request_broker import RequestBroker
from rfs_engine import (
    RFSException,
    WorkspaceRegistry,
    WorkspaceService,
    _WindowsPathAccess,
    dispatch_brokered_workspace_request,
)


class FakePathAccess:
    """Deterministic fake of the Windows handle-chain boundary for unit tests."""

    def __init__(self, root, forbidden_final_roots=()):
        self.root = root
        self.forbidden_final_roots = tuple(forbidden_final_roots)

    @contextlib.contextmanager
    def _root_chain(self):
        final_path = ntpath.normcase(ntpath.normpath(self.root.path))
        for protected in self.forbidden_final_roots:
            if _WindowsPathAccess._overlaps(final_path, protected):
                raise RFSException("RESERVED_PATH_DENIED", "protected overlap")
        yield [], self.root.path, object(), final_path, 1


class WorkspaceRegistryTests(unittest.TestCase):
    def make_registry(self, **kwargs):
        return WorkspaceRegistry(
            protected_roots_provider=kwargs.pop("protected_roots_provider", lambda: ()),
            path_access_factory=kwargs.pop("path_access_factory", FakePathAccess),
            **kwargs,
        )

    def test_open_returns_uuid_and_read_only_mode_is_enforced_in_registry(self):
        registry = self.make_registry()
        result = registry.open(
            owner_agent_id="antigravity",
            path=r"E:\engineering\board",
            mode="ro",
        )
        self.assertTrue(result["success"])
        self.assertEqual(str(uuid.UUID(result["workspace_id"])), result["workspace_id"])
        self.assertEqual(result["mode"], "ro")
        self.assertEqual(result["allowed_ops"], ["list", "read", "stat"])
        with registry.lease(result["workspace_id"], "antigravity") as record:
            self.assertEqual(record.root.path, r"e:\engineering\board")
            self.assertEqual(record.root.allowed_ops, ("list", "read", "stat"))

    def test_rw_mode_exposes_only_the_rfs_operation_set(self):
        registry = self.make_registry()
        result = registry.open(
            owner_agent_id="antigravity",
            path=r"E:\engineering\board",
            mode="rw",
        )
        self.assertTrue(result["success"])
        self.assertEqual(
            set(result["allowed_ops"]),
            {"stat", "list", "read", "write", "mkdir", "move", "delete"},
        )

    def test_invalid_owner_and_mode_fail_closed(self):
        registry = self.make_registry()
        with self.assertRaises(RFSException) as owner_error:
            registry.open(owner_agent_id="Antigravity With Spaces", path=r"E:\workspace")
        self.assertEqual(owner_error.exception.code, "INVALID_OWNER")
        with self.assertRaises(RFSException) as mode_error:
            registry.open(owner_agent_id="antigravity", path=r"E:\workspace", mode="admin")
        self.assertEqual(mode_error.exception.code, "INVALID_MODE")

    def test_ambiguous_outer_whitespace_path_is_rejected(self):
        registry = self.make_registry()
        with self.assertRaises(RFSException) as error:
            registry.open(
                owner_agent_id="antigravity",
                path=r" E:\\workspace",
            )
        self.assertEqual(error.exception.code, "WORKSPACE_PATH_INVALID")

    def test_close_rejects_non_finite_timeout(self):
        registry = self.make_registry()
        opened = registry.open(owner_agent_id="antigravity", path=r"E:\\workspace")
        with self.assertRaises(RFSException) as error:
            registry.close(
                workspace_id=opened["workspace_id"],
                owner_agent_id="antigravity",
                timeout=float("nan"),
            )
        self.assertEqual(error.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(registry.active_count("antigravity"), 1)

    def test_protected_directory_and_its_parent_are_both_rejected(self):
        registry = self.make_registry(
            protected_roots_provider=lambda: (
                r"C:\Users\alice\AppData",
                r"C:\Users\alice\.ssh",
            )
        )
        for path in (r"C:\Users\alice", r"C:\Users\alice\AppData\Local\AirBridge"):
            with self.subTest(path=path):
                with self.assertRaises(RFSException) as error:
                    registry.open(owner_agent_id="antigravity", path=path)
                self.assertEqual(error.exception.code, "WORKSPACE_PATH_PROTECTED")

    def test_workspace_ownership_is_enforced_on_lease_and_service_calls(self):
        registry = self.make_registry()
        opened = registry.open(
            owner_agent_id="antigravity",
            path=r"E:\engineering\board",
            mode="rw",
        )
        workspace_id = opened["workspace_id"]
        with self.assertRaises(RFSException) as error:
            with registry.lease(workspace_id, "opencode"):
                self.fail("foreign Agent must never acquire a Workspace lease")
        self.assertEqual(error.exception.code, "WORKSPACE_OWNERSHIP_DENIED")

        service = WorkspaceService(registry)
        result = service.execute("workspace_stat", {
            "owner_agent_id": "opencode",
            "workspace_id": workspace_id,
            "relative_path": "",
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["error"]["code"], "WORKSPACE_OWNERSHIP_DENIED")

    def test_close_waits_for_active_operations_and_is_idempotent_for_owner(self):
        registry = self.make_registry()
        opened = registry.open(
            owner_agent_id="antigravity",
            path=r"E:\engineering\board",
        )
        workspace_id = opened["workspace_id"]
        with registry.lease(workspace_id, "antigravity"):
            with self.assertRaises(RFSException) as busy:
                registry.close(
                    workspace_id=workspace_id,
                    owner_agent_id="antigravity",
                    timeout=0,
                )
            self.assertEqual(busy.exception.code, "WORKSPACE_BUSY")
            with self.assertRaises(RFSException) as closing:
                with registry.lease(workspace_id, "antigravity"):
                    self.fail("closing Workspace must reject new leases")
            self.assertEqual(closing.exception.code, "WORKSPACE_CLOSED")

        closed = registry.close(
            workspace_id=workspace_id,
            owner_agent_id="antigravity",
        )
        self.assertTrue(closed["closed"])
        repeated = registry.close(
            workspace_id=workspace_id,
            owner_agent_id="antigravity",
        )
        self.assertTrue(repeated["already_closed"])
        with self.assertRaises(RFSException) as foreign:
            registry.close(
                workspace_id=workspace_id,
                owner_agent_id="opencode",
            )
        self.assertEqual(foreign.exception.code, "WORKSPACE_OWNERSHIP_DENIED")

    def test_per_agent_workspace_limit_is_enforced(self):
        registry = self.make_registry(max_workspaces_per_agent=1)
        registry.open(owner_agent_id="antigravity", path=r"E:\project-one")
        with self.assertRaises(RFSException) as error:
            registry.open(owner_agent_id="antigravity", path=r"E:\project-two")
        self.assertEqual(error.exception.code, "WORKSPACE_LIMIT_REACHED")
        # A different Agent has an independent quota.
        registry.open(owner_agent_id="opencode", path=r"E:\project-two")

    def test_idle_ttl_reclaims_only_idle_workspaces(self):
        now = [1000.0]
        registry = self.make_registry(
            clock=lambda: now[0],
            idle_ttl_seconds=10,
        )
        opened = registry.open(owner_agent_id="antigravity", path=r"E:\project")
        workspace_id = opened["workspace_id"]
        with registry.lease(workspace_id, "antigravity"):
            now[0] += 20
            self.assertEqual(registry.active_count("antigravity"), 1)
        # Lease release refreshes last_accessed_at.
        self.assertEqual(registry.active_count("antigravity"), 1)
        now[0] += 11
        self.assertEqual(registry.active_count("antigravity"), 0)
        with self.assertRaises(RFSException) as missing:
            with registry.lease(workspace_id, "antigravity"):
                pass
        self.assertEqual(missing.exception.code, "WORKSPACE_NOT_FOUND")

    def test_clear_after_drain_refuses_to_clear_active_workspace_operations(self):
        registry = self.make_registry()
        opened = registry.open(owner_agent_id="antigravity", path=r"E:\project")
        with registry.lease(opened["workspace_id"], "antigravity"):
            self.assertFalse(registry.clear_after_drain())
        self.assertTrue(registry.clear_after_drain())
        self.assertEqual(registry.active_count(), 0)

    def test_broker_replay_returns_same_workspace_result_and_rejects_changed_payload(self):
        class StubWorkspaceService:
            def __init__(self):
                self.calls = 0

            def execute(self, operation, arguments):
                self.calls += 1
                return {
                    "success": True,
                    "workspace_id": "11111111-1111-4111-8111-111111111111",
                    "mode": arguments["mode"],
                }

        with tempfile.TemporaryDirectory() as temp:
            broker = RequestBroker(os.path.join(temp, "workspace-broker.sqlite3"))
            service = StubWorkspaceService()
            request_id = str(uuid.uuid4())
            try:
                request = {
                    "action": "rfs",
                    "rfs_action": "workspace_open",
                    "request_id": request_id,
                    "req_id": 1,
                    "owner_agent_id": "antigravity",
                    "path": r"E:\project-one",
                    "mode": "rw",
                }
                first = dispatch_brokered_workspace_request(request, service, broker)
                replay = dispatch_brokered_workspace_request(
                    {**request, "req_id": 2, "timeout": 99},
                    service,
                    broker,
                )
                self.assertEqual(first["request_state"], "completed")
                self.assertEqual(replay["request_state"], "completed")
                self.assertEqual(
                    replay["result"]["workspace_id"],
                    first["result"]["workspace_id"],
                )
                self.assertEqual(service.calls, 1)

                conflict = dispatch_brokered_workspace_request(
                    {**request, "req_id": 3, "path": r"E:\project-two"},
                    service,
                    broker,
                )
                self.assertEqual(conflict["request_state"], "failed")
                self.assertEqual(conflict["error"]["code"], "REQUEST_ID_CONFLICT")
                self.assertEqual(service.calls, 1)
            finally:
                broker.close(timeout=3)

    def test_workspace_delete_rejects_recursive_argument(self):
        class NeverCalledService:
            def execute(self, operation, arguments):
                raise AssertionError("recursive deletion flag reached the dispatcher service")

        with tempfile.TemporaryDirectory() as temp:
            broker = RequestBroker(os.path.join(temp, "workspace-delete-broker.sqlite3"))
            try:
                result = dispatch_brokered_workspace_request({
                    "action": "rfs",
                    "rfs_action": "workspace_delete",
                    "request_id": str(uuid.uuid4()),
                    "req_id": 1,
                    "owner_agent_id": "antigravity",
                    "workspace_id": str(uuid.uuid4()),
                    "relative_path": "folder",
                    "recursive": True,
                }, NeverCalledService(), broker)
                self.assertEqual(result["request_state"], "failed")
                self.assertEqual(result["error"]["code"], "UNEXPECTED_ARGUMENT")
            finally:
                broker.close(timeout=3)

    def test_workspace_service_forces_delete_to_be_non_recursive(self):
        registry = self.make_registry()
        opened = registry.open(
            owner_agent_id="antigravity",
            path=r"E:\engineering\board",
            mode="rw",
        )
        captured = {}

        class CapturingRFSService:
            def __init__(self, registry, forbidden_final_roots=()):
                self.registry = registry
                self.forbidden_final_roots = forbidden_final_roots

            def execute(self, operation, arguments):
                captured["operation"] = operation
                captured["arguments"] = dict(arguments)
                return {"success": True, "deleted": True}

        service = WorkspaceService(registry)
        with patch("rfs_engine.RFSService", CapturingRFSService):
            result = service.execute("workspace_delete", {
                "owner_agent_id": "antigravity",
                "workspace_id": opened["workspace_id"],
                "relative_path": "empty-folder",
                "recursive": True,
            })
        self.assertTrue(result["success"])
        self.assertEqual(captured["operation"], "delete")
        self.assertIs(captured["arguments"]["recursive"], False)

    def test_dispatch_rejects_unexpected_absolute_path_fields(self):
        class NeverCalledService:
            def execute(self, operation, arguments):
                raise AssertionError("invalid request reached the service")

        with tempfile.TemporaryDirectory() as temp:
            broker = RequestBroker(os.path.join(temp, "workspace-broker.sqlite3"))
            try:
                result = dispatch_brokered_workspace_request({
                    "action": "rfs",
                    "rfs_action": "workspace_stat",
                    "request_id": str(uuid.uuid4()),
                    "req_id": 1,
                    "owner_agent_id": "antigravity",
                    "workspace_id": str(uuid.uuid4()),
                    "relative_path": "file.txt",
                    "absolute_path": r"C:\Windows\win.ini",
                }, NeverCalledService(), broker)
                self.assertEqual(result["request_state"], "failed")
                self.assertEqual(result["error"]["code"], "UNEXPECTED_ARGUMENT")
            finally:
                broker.close(timeout=3)


@unittest.skipUnless(os.name == "nt", "real Windows handle and Junction tests require Windows")
class WindowsWorkspaceSecurityTests(unittest.TestCase):
    def setUp(self):
        base = os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
        try:
            self.temp = tempfile.TemporaryDirectory(prefix="airbridge-workspace-", dir=base)
        except OSError as exc:
            self.skipTest(f"no writable non-profile test directory is available: {exc}")
        try:
            self.outside = tempfile.TemporaryDirectory(prefix="airbridge-workspace-outside-", dir=base)
        except OSError as exc:
            self.temp.cleanup()
            self.skipTest(f"no writable outside test directory is available: {exc}")
        self.registry = WorkspaceRegistry()

    def tearDown(self):
        self.temp.cleanup()
        self.outside.cleanup()

    def test_real_workspace_read_write_roundtrip_and_ro_mode_denial(self):
        opened = self.registry.open(
            owner_agent_id="antigravity",
            path=self.temp.name,
            mode="rw",
        )
        workspace_id = opened["workspace_id"]
        service = WorkspaceService(self.registry)
        written = service.execute("workspace_write", {
            "owner_agent_id": "antigravity",
            "workspace_id": workspace_id,
            "relative_path": "note.txt",
            "content_base64": base64.b64encode(b"workspace-ok").decode("ascii"),
            "mode": "create",
        })
        self.assertTrue(written["success"], written)
        read = service.execute("workspace_read", {
            "owner_agent_id": "antigravity",
            "workspace_id": workspace_id,
            "relative_path": "note.txt",
        })
        self.assertTrue(read["success"], read)
        self.assertEqual(base64.b64decode(read["content"]), b"workspace-ok")

        ro = self.registry.open(
            owner_agent_id="opencode",
            path=self.temp.name,
            mode="ro",
        )
        denied = service.execute("workspace_write", {
            "owner_agent_id": "opencode",
            "workspace_id": ro["workspace_id"],
            "relative_path": "blocked.txt",
            "content_base64": base64.b64encode(b"no").decode("ascii"),
        })
        self.assertFalse(denied["success"])
        self.assertEqual(denied["error"]["code"], "ROOT_OPERATION_DENIED")

    def test_system_directory_and_user_profile_parent_are_protected(self):
        windows_dir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
        if windows_dir:
            with self.assertRaises(RFSException) as system_error:
                self.registry.open(owner_agent_id="antigravity", path=windows_dir)
            self.assertEqual(system_error.exception.code, "WORKSPACE_PATH_PROTECTED")

        user_profile = os.environ.get("USERPROFILE")
        if user_profile:
            with self.assertRaises(RFSException) as profile_error:
                self.registry.open(owner_agent_id="antigravity", path=user_profile)
            self.assertEqual(profile_error.exception.code, "WORKSPACE_PATH_PROTECTED")

    def test_real_junction_workspace_root_is_denied(self):
        junction = os.path.join(self.temp.name, "junction")
        created = subprocess.run(
            ["cmd.exe", "/c", "mklink", "/J", junction, self.outside.name],
            capture_output=True,
            text=True,
            check=False,
        )
        if created.returncode != 0:
            self.skipTest("Junction creation is unavailable: " + created.stdout + created.stderr)
        try:
            with self.assertRaises(RFSException) as error:
                self.registry.open(owner_agent_id="antigravity", path=junction)
            self.assertEqual(error.exception.code, "REPARSE_POINT_DENIED")
        finally:
            os.rmdir(junction)


class SerialWorkerWorkspaceIntegrationTests(unittest.TestCase):
    def test_serial_worker_routes_workspace_operations_to_workspace_service(self):
        from serial_worker import SerialWorker
        from protocol import FrameType
        from fs_engine import FSEngine

        class StubWorkspaceService:
            def __init__(self):
                self.calls = []

            def execute(self, operation, arguments):
                self.calls.append((operation, dict(arguments)))
                return {
                    "success": True,
                    "workspace_id": "22222222-2222-4222-8222-222222222222",
                    "mode": arguments["mode"],
                    "allowed_ops": ["list", "read", "stat"],
                }

        with tempfile.TemporaryDirectory() as temp:
            broker = RequestBroker(os.path.join(temp, "worker-workspace.sqlite3"))
            service = StubWorkspaceService()
            worker = SerialWorker.__new__(SerialWorker)
            worker.request_broker = broker
            worker.workspace_service = service
            worker.workspace_registry = object()
            frames = []
            worker.send_frame = lambda frame_type, payload: frames.append((frame_type, payload))
            request = {
                "action": "rfs",
                "rfs_action": "workspace_open",
                "request_id": str(uuid.uuid4()),
                "req_id": 17,
                "owner_agent_id": "antigravity",
                "path": r"E:\project",
                "mode": "ro",
            }
            try:
                worker._handle_fs_request_worker(request)
                self.assertEqual(len(frames), 1)
                self.assertEqual(frames[0][0], FrameType.FS_RESPONSE)
                response = FSEngine.unpack_payload(frames[0][1])
                self.assertTrue(response["success"], response)
                self.assertEqual(response["request_state"], "completed")
                self.assertEqual(len(service.calls), 1)
                self.assertEqual(service.calls[0][0], "workspace_open")
                self.assertEqual(service.calls[0][1]["owner_agent_id"], "antigravity")
            finally:
                broker.close(timeout=3)

    def test_workspace_registry_is_cleared_only_after_broker_idle(self):
        from serial_worker import SerialWorker

        events = []

        class Broker:
            def __init__(self, result):
                self.result = result

            def wait_for_idle(self, timeout=None):
                events.append(("broker.wait", timeout))
                return self.result

        class Registry:
            def clear_after_drain(self):
                events.append(("registry.clear", None))
                return True

        worker = type("WorkerHarness", (), {})()
        worker.request_broker = Broker(False)
        worker.workspace_registry = Registry()
        self.assertFalse(SerialWorker._clear_workspace_registry_after_broker_drain(worker, 0.5))
        self.assertEqual(events, [("broker.wait", 0.5)])

        events.clear()
        worker.request_broker = Broker(True)
        self.assertTrue(SerialWorker._clear_workspace_registry_after_broker_drain(worker, 0.5))
        self.assertEqual(
            events,
            [("broker.wait", 0.5), ("registry.clear", None)],
        )



class SerialWorkerWorkspaceShutdownCompatibilityTests(unittest.TestCase):
    """Exercise the real stop() path with optional and draining Broker interfaces."""

    def make_worker(self, broker, registry):
        from serial_worker import SerialWorker

        worker = SerialWorker.__new__(SerialWorker)
        worker.request_broker = broker
        worker.workspace_registry = registry
        # Keep this test focused on stop()'s broker/registry finalization path.
        worker.begin_shutdown = lambda: True
        worker.wait_for_idle = lambda timeout=None: True
        worker._finalize_worker_resources = lambda: None
        return worker

    def make_open_registry(self):
        registry = WorkspaceRegistry(
            protected_roots_provider=lambda: (),
            path_access_factory=FakePathAccess,
        )
        opened = registry.open(
            owner_agent_id="antigravity",
            path=r"E:\workspace",
            mode="rw",
        )
        return registry, opened["workspace_id"]

    def test_stop_allows_none_or_lightweight_broker_without_wait_for_idle(self):
        for broker in (None, object()):
            with self.subTest(broker_type=type(broker).__name__):
                registry, _ = self.make_open_registry()
                worker = self.make_worker(broker, registry)
                self.assertTrue(worker.stop(timeout=0.5))
                self.assertEqual(registry.active_count(), 0)

    def test_stop_fails_closed_when_real_broker_does_not_drain_or_raises(self):
        class Broker:
            def __init__(self, raises=False):
                self.raises = raises

            def wait_for_idle(self, timeout=None):
                if self.raises:
                    raise RuntimeError("broker drain failed")
                return False

        for broker in (Broker(), Broker(raises=True)):
            with self.subTest(raises=broker.raises):
                registry, _ = self.make_open_registry()
                worker = self.make_worker(broker, registry)
                with patch.object(
                    registry, "clear_after_drain", wraps=registry.clear_after_drain
                ) as clear:
                    self.assertFalse(worker.stop(timeout=0.5))
                    clear.assert_not_called()
                self.assertEqual(registry.active_count(), 1)

    def test_stop_clears_workspace_after_real_broker_drains(self):
        class Broker:
            def wait_for_idle(self, timeout=None):
                return True

        registry, _ = self.make_open_registry()
        worker = self.make_worker(Broker(), registry)
        with patch.object(
            registry, "clear_after_drain", wraps=registry.clear_after_drain
        ) as clear:
            self.assertTrue(worker.stop(timeout=0.5))
            clear.assert_called_once_with()
        self.assertEqual(registry.active_count(), 0)

    def test_stop_preserves_workspace_when_operation_is_still_active(self):
        class Broker:
            def wait_for_idle(self, timeout=None):
                return True

        registry, workspace_id = self.make_open_registry()
        worker = self.make_worker(Broker(), registry)
        with registry.lease(workspace_id, "antigravity"):
            self.assertFalse(worker.stop(timeout=0.5))
            self.assertEqual(registry.active_count(), 1)
        self.assertTrue(worker.stop(timeout=0.5))
        self.assertEqual(registry.active_count(), 0)


class WorkspaceSelfHealingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.temp.name)
        self.other = os.path.join(self.root, "other")
        os.makedirs(self.other, exist_ok=True)
        self.clock_val = 1000.0
        self.registry = WorkspaceRegistry(
            protected_roots_provider=lambda: (),
            max_workspaces_per_agent=16,
            idle_ttl_seconds=3600.0,
            clock=lambda: self.clock_val,
        )
        self.service = WorkspaceService(self.registry)

    def tearDown(self):
        self.temp.cleanup()

    def test_saturate_16_handles_list_and_reclaim_idle_only(self):
        opened_a = []
        for _ in range(16):
            res = self.registry.open(owner_agent_id="antigravity", path=self.root, mode="ro")
            opened_a.append(res["workspace_id"])
            self.clock_val += 1.0
        # 17th open is rejected until leaked handles are released.
        with self.assertRaises(RFSException) as err:
            self.registry.open(owner_agent_id="antigravity", path=self.root, mode="ro")
        self.assertEqual(err.exception.code, "WORKSPACE_LIMIT_REACHED")

        # Separate Agent has isolated quota and visibility.
        other_id = self.registry.open(owner_agent_id="opencode", path=self.other, mode="ro")["workspace_id"]
        listed_a = self.registry.list_active(owner_agent_id="antigravity")
        self.assertEqual(listed_a["active_count"], 16)
        self.assertEqual(listed_a["max_workspaces_per_agent"], 16)
        self.assertNotIn(other_id, [w["workspace_id"] for w in listed_a["workspaces"]])
        # Metadata must not leak raw Host-B absolute paths.
        for item in listed_a["workspaces"]:
            self.assertNotIn("path", item)

        # Cross-Agent targeted release is denied.
        with self.assertRaises(RFSException) as deny:
            self.registry.release(owner_agent_id="antigravity", workspace_id=other_id)
        self.assertEqual(deny.exception.code, "WORKSPACE_OWNERSHIP_DENIED")

        # Busy handle is skipped when idle_only=True; the other 15 are reclaimed.
        busy_id = opened_a[0]
        with self.registry.lease(busy_id, "antigravity"):
            rel = self.registry.release(owner_agent_id="antigravity", idle_only=True)
            self.assertTrue(rel["success"])
            self.assertEqual(len(rel["released_workspace_ids"]), 15)
            self.assertEqual(rel["skipped_busy_workspace_ids"], [busy_id])
            self.assertEqual(rel["remaining_active_count"], 1)

        # Open works again immediately after reclamation.
        reopened = self.registry.open(owner_agent_id="antigravity", path=self.root, mode="ro")["workspace_id"]
        self.assertEqual(self.registry.active_count("antigravity"), 2)
        self.assertEqual(self.registry.active_count("opencode"), 1)

        # Targeted release returns already_closed on idempotent replay.
        r1 = self.service.execute("workspace_release", {"owner_agent_id": "antigravity", "workspace_id": reopened})
        self.assertTrue(r1["success"])
        self.assertEqual(r1["released_workspace_ids"], [reopened])
        r2 = self.service.execute("workspace_release", {"owner_agent_id": "antigravity", "workspace_id": reopened})
        self.assertTrue(r2["success"])
        self.assertTrue(r2.get("already_closed"))


if __name__ == "__main__":
    unittest.main()
