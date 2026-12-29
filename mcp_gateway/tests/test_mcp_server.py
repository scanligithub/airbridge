from __future__ import annotations

import asyncio
import unittest

from mcp import Client

from airbridge_mcp_gateway.server import create_server
from airbridge_mcp_gateway.service import AirBridgeGateway


class _FakeGateway:
    config = type("Config", (), {"base_url": "http://127.0.0.1:8888"})()

    def __init__(self):
        self.execute_calls = 0
        self.rfs_calls = []
        self.workspace_calls = []

    def get_capabilities(self):
        return {"state": "negotiated"}

    def get_eda_versions(self):
        return {"success": True}

    def execute_eda(self, **_kwargs):
        self.execute_calls += 1
        return {"state": "disabled"}

    def execute_shell(self, **kwargs):
        self.shell_calls = getattr(self, "shell_calls", [])
        self.shell_calls.append(kwargs)
        return {"request_id": kwargs["request_id"], "state": "completed"}

    def get_request_status(self, request_id):
        return {"request_id": request_id}

    def artifact_upload_roots(self):
        self.rfs_calls.append(("artifact_upload_roots", {}))
        return {
            "success": True,
            "direction": "upload",
            "roots": [{"local_root_id": "local-upload"}],
        }

    def artifact_download_roots(self):
        self.rfs_calls.append(("artifact_download_roots", {}))
        return {
            "success": True,
            "direction": "download",
            "roots": [{"local_root_id": "local-download"}],
        }

    def artifact_download(self, **kwargs):
        self.rfs_calls.append(("artifact_download", kwargs))
        return {
            "success": True,
            "request_id": kwargs["request_id"],
            "state": "accepted",
            "kind": "artifact.download",
        }

    def rfs_roots(self, request_id):
        self.rfs_calls.append(("roots", {"request_id": request_id}))
        return {"request_id": request_id, "request_state": "completed", "roots": []}

    def rfs_stat(self, request_id, root_id, relative_path=""):
        payload = {"request_id": request_id, "root_id": root_id, "relative_path": relative_path}
        self.rfs_calls.append(("stat", payload))
        return {"request_id": request_id, "request_state": "completed", "exists": True}

    def rfs_list(self, request_id, root_id, relative_path="", cursor=None, limit=100):
        payload = {
            "request_id": request_id, "root_id": root_id,
            "relative_path": relative_path, "cursor": cursor, "limit": limit,
        }
        self.rfs_calls.append(("list", payload))
        return {"request_id": request_id, "request_state": "completed", "entries": []}

    def workspace_open(self, **kwargs):
        self.workspace_calls.append(("open", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed", "result": {"workspace_id": "11111111-1111-4111-8111-111111111111"}}

    def artifact_upload(self, **kwargs):
        self.workspace_calls.append(("artifact_upload", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "state": "accepted", "kind": "artifact.upload"}

    def workspace_close(self, **kwargs):
        self.workspace_calls.append(("close", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def workspace_list_open(self, **kwargs):
        self.workspace_calls.append(("list_open", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed", "result": {"active_count": 0, "workspaces": []}}

    def workspace_release(self, **kwargs):
        self.workspace_calls.append(("release", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed", "result": {"released_workspace_ids": [], "skipped_busy_workspace_ids": [], "remaining_active_count": 0}}

    def workspace_stat(self, **kwargs):
        self.workspace_calls.append(("stat", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def workspace_list(self, **kwargs):
        self.workspace_calls.append(("list", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def workspace_read(self, **kwargs):
        self.workspace_calls.append(("read", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def workspace_write(self, **kwargs):
        self.workspace_calls.append(("write", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def workspace_mkdir(self, **kwargs):
        self.workspace_calls.append(("mkdir", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def workspace_move(self, **kwargs):
        self.workspace_calls.append(("move", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def workspace_delete(self, **kwargs):
        self.workspace_calls.append(("delete", kwargs))
        return {"success": True, "request_id": kwargs["request_id"], "request_state": "completed"}

    def rfs_read(self, request_id, root_id, relative_path, offset=0, length=None):
        payload = {
            "request_id": request_id, "root_id": root_id,
            "relative_path": relative_path, "offset": offset, "length": length,
        }
        self.rfs_calls.append(("read", payload))
        return {"request_id": request_id, "request_state": "completed", "content_base64": ""}


class McpServerRegistrationTests(unittest.TestCase):
    def test_server_registers_all_expected_tools(self):
        server = create_server(_FakeGateway())
        tools = asyncio.run(server.list_tools())
        names = {tool.name for tool in tools}
        self.assertEqual(
            names,
            {
                "airbridge_get_capabilities",
                "airbridge_get_eda_versions",
                "airbridge_shell_execute",
                "airbridge_eda_execute",
                "airbridge_request_status",
                "airbridge_rfs_roots",
                "airbridge_rfs_stat",
                "airbridge_rfs_list",
                "airbridge_rfs_read",
                "airbridge_artifact_upload_roots",
                "airbridge_artifact_download_roots",
                "airbridge_artifact_download",
                "airbridge_artifact_upload",
                "airbridge_workspace_open",
                "airbridge_workspace_close",
                "airbridge_workspace_list_open",
                "airbridge_workspace_release",
                "airbridge_workspace_stat",
                "airbridge_workspace_list",
                "airbridge_workspace_read",
                "airbridge_workspace_write",
                "airbridge_workspace_mkdir",
                "airbridge_workspace_move",
                "airbridge_workspace_delete",
            },
        )

    def test_generated_input_schemas_include_gateway_constraints(self):
        server = create_server(_FakeGateway())
        tools = asyncio.run(server.list_tools())
        by_name = {tool.name: tool for tool in tools}

        self.assertEqual(
            set(by_name),
            {
                "airbridge_get_capabilities",
                "airbridge_get_eda_versions",
                "airbridge_shell_execute",
                "airbridge_eda_execute",
                "airbridge_request_status",
                "airbridge_rfs_roots",
                "airbridge_rfs_stat",
                "airbridge_rfs_list",
                "airbridge_rfs_read",
                "airbridge_artifact_upload_roots",
                "airbridge_artifact_download_roots",
                "airbridge_artifact_download",
                "airbridge_artifact_upload",
                "airbridge_workspace_open",
                "airbridge_workspace_close",
                "airbridge_workspace_list_open",
                "airbridge_workspace_release",
                "airbridge_workspace_stat",
                "airbridge_workspace_list",
                "airbridge_workspace_read",
                "airbridge_workspace_write",
                "airbridge_workspace_mkdir",
                "airbridge_workspace_move",
                "airbridge_workspace_delete",
            },
        )

        for name in (
            "airbridge_get_capabilities",
            "airbridge_get_eda_versions",
            "airbridge_artifact_upload_roots",
            "airbridge_artifact_download_roots",
        ):
            schema = by_name[name].input_schema
            self.assertEqual(schema["type"], "object")
            self.assertEqual(schema["properties"], {})
            self.assertNotIn("required", schema)

        shell_schema = by_name["airbridge_shell_execute"].input_schema
        self.assertEqual(shell_schema["required"], ["request_id", "command"])
        shell_properties = shell_schema["properties"]
        self.assertEqual(shell_properties["request_id"]["type"], "string")
        self.assertEqual(shell_properties["request_id"]["format"], "uuid")
        self.assertEqual(shell_properties["command"]["type"], "string")
        self.assertEqual(shell_properties["command"]["minLength"], 1)
        self.assertEqual(shell_properties["shell"]["default"], "powershell")
        self.assertEqual(shell_properties["cwd"]["default"], "")
        self.assertEqual(shell_properties["timeout"]["default"], 60)
        self.assertEqual(shell_properties["timeout"]["minimum"], 1)
        self.assertEqual(shell_properties["timeout"]["maximum"], 300)
        self.assertEqual(shell_properties["wait_timeout_ms"]["default"], 0)
        self.assertEqual(shell_properties["wait_timeout_ms"]["minimum"], 0)
        self.assertEqual(shell_properties["wait_timeout_ms"]["maximum"], 300_000)

        request_schema = by_name["airbridge_request_status"].input_schema
        self.assertEqual(request_schema["required"], ["request_id"])
        request_id = request_schema["properties"]["request_id"]
        self.assertEqual(request_id["type"], "string")
        self.assertEqual(request_id["format"], "uuid")

        roots_schema = by_name["airbridge_rfs_roots"].input_schema
        self.assertEqual(roots_schema["required"], ["request_id"])
        self.assertEqual(roots_schema["properties"]["request_id"]["format"], "uuid")

        stat_schema = by_name["airbridge_rfs_stat"].input_schema
        self.assertEqual(stat_schema["required"], ["request_id", "root_id"])
        self.assertEqual(stat_schema["properties"]["root_id"]["maxLength"], 128)
        self.assertEqual(stat_schema["properties"]["relative_path"]["maxLength"], 2048)

        list_schema = by_name["airbridge_rfs_list"].input_schema
        self.assertEqual(list_schema["required"], ["request_id", "root_id"])
        self.assertEqual(list_schema["properties"]["limit"]["minimum"], 1)
        self.assertEqual(list_schema["properties"]["limit"]["maximum"], 1000)
        self.assertEqual(list_schema["properties"]["limit"]["default"], 100)
        cursor_schema = list_schema["properties"]["cursor"]
        # Nullable Pydantic fields can emit a oneOf/anyOf schema wrapper.
        cursor_variants = cursor_schema.get(
            "anyOf", cursor_schema.get("oneOf", [cursor_schema])
        )
        self.assertTrue(
            any(
                item.get("type") == "string" and item.get("maxLength") == 4096
                for item in cursor_variants
            ),
            cursor_schema,
        )

        read_schema = by_name["airbridge_rfs_read"].input_schema
        self.assertEqual(read_schema["required"], ["request_id", "root_id", "relative_path"])
        self.assertEqual(read_schema["properties"]["offset"]["minimum"], 0)
        self.assertNotIn("path", read_schema["properties"])

        workspace_required = {
            "airbridge_workspace_open": ["path"],
            "airbridge_workspace_close": ["workspace_id"],
            "airbridge_workspace_list_open": [],
            "airbridge_workspace_release": [],
            "airbridge_workspace_stat": ["workspace_id"],
            "airbridge_workspace_list": ["workspace_id"],
            "airbridge_workspace_read": ["workspace_id", "relative_path"],
            "airbridge_workspace_write": ["workspace_id", "relative_path", "content_base64"],
            "airbridge_workspace_mkdir": ["workspace_id", "relative_path"],
            "airbridge_workspace_move": ["workspace_id", "source_relative_path", "destination_relative_path"],
            "airbridge_workspace_delete": ["workspace_id", "relative_path"],
        }
        for name, required in workspace_required.items():
            schema = by_name[name].input_schema
            self.assertEqual(schema.get("required", []), required)
            props = schema["properties"]
            self.assertNotIn("owner_agent_id", props)
            self.assertNotIn("allowed_ops", props)
            rid = props["request_id"]
            variants = rid.get("anyOf", rid.get("oneOf", [rid]))
            self.assertTrue(any(item.get("format") == "uuid" for item in variants))
        self.assertEqual(by_name["airbridge_workspace_read"].input_schema["properties"]["length"]["maximum"], 40960)
        self.assertEqual(by_name["airbridge_workspace_write"].input_schema["properties"]["content_base64"]["maxLength"], 54616)

        execute_schema = by_name["airbridge_eda_execute"].input_schema
        self.assertEqual(execute_schema["required"], ["script"])
        properties = execute_schema["properties"]

        for name in ("script", "hint", "version"):
            self.assertEqual(properties[name]["type"], "string")
            self.assertEqual(properties[name]["minLength"], 1)
            self.assertEqual(properties[name]["pattern"], r"\S")

        self.assertEqual(properties["script"]["title"], "Script")
        self.assertEqual(properties["hint"]["default"], "agent_request.tcl")
        self.assertEqual(properties["version"]["default"], "auto")

        self.assertEqual(properties["target_file"]["type"], "string")
        self.assertEqual(properties["target_file"]["default"], "")
        self.assertEqual(properties["timeout"]["type"], "integer")
        self.assertEqual(properties["timeout"]["default"], 60)
        self.assertEqual(properties["timeout"]["minimum"], 1)
        self.assertEqual(properties["timeout"]["maximum"], 300)
        self.assertEqual(properties["keep_open"]["type"], "boolean")
        self.assertEqual(properties["keep_open"]["default"], True)
        self.assertEqual(properties["wait_timeout_ms"]["type"], "integer")
        self.assertEqual(properties["wait_timeout_ms"]["default"], 60_000)
        self.assertEqual(properties["wait_timeout_ms"]["minimum"], 0)
        self.assertEqual(properties["wait_timeout_ms"]["maximum"], 300_000)

    def test_execution_tool_is_annotated_as_destructive(self):
        server = create_server(_FakeGateway())
        tools = asyncio.run(server.list_tools())
        shell_tool = next(t for t in tools if t.name == "airbridge_shell_execute")
        self.assertFalse(shell_tool.annotations.read_only_hint)
        self.assertTrue(shell_tool.annotations.destructive_hint)
        self.assertFalse(shell_tool.annotations.idempotent_hint)
        execute_tool = next(t for t in tools if t.name == "airbridge_eda_execute")
        self.assertFalse(execute_tool.annotations.read_only_hint)
        self.assertTrue(execute_tool.annotations.destructive_hint)
        self.assertFalse(execute_tool.annotations.idempotent_hint)

    def test_rfs_tools_remain_read_only_and_workspace_mutations_are_explicit(self):
        server = create_server(_FakeGateway())
        tools = asyncio.run(server.list_tools())
        by_name = {tool.name: tool for tool in tools}
        for name in (
            "airbridge_rfs_roots",
            "airbridge_rfs_stat",
            "airbridge_rfs_list",
            "airbridge_rfs_read",
            "airbridge_artifact_upload_roots",
            "airbridge_artifact_download_roots",
        ):
            annotations = by_name[name].annotations
            self.assertTrue(annotations.read_only_hint)
            self.assertFalse(annotations.destructive_hint)
        for name in ("airbridge_workspace_stat", "airbridge_workspace_list", "airbridge_workspace_read"):
            self.assertTrue(by_name[name].annotations.read_only_hint)
        for name in ("airbridge_workspace_close", "airbridge_workspace_write", "airbridge_workspace_mkdir", "airbridge_workspace_move", "airbridge_workspace_delete"):
            self.assertFalse(by_name[name].annotations.read_only_hint)
            self.assertTrue(by_name[name].annotations.destructive_hint)
        for tool in tools:
            self.assertNotIn("owner_agent_id", tool.input_schema.get("properties", {}))
            self.assertNotIn("allowed_ops", tool.input_schema.get("properties", {}))

    def test_workspace_mcp_tools_generate_uuid_and_preserve_replay_identity(self):
        gateway = _FakeGateway()
        server = create_server(gateway)
        async def exercise():
            async with Client(server) as client:
                open_id = "33333333-3333-4333-8333-333333333333"
                await client.call_tool("airbridge_workspace_open", {"path": r"D:\\workspace", "mode": "ro", "request_id": open_id})
                opened = gateway.workspace_calls[-1][1]
                self.assertEqual(opened["request_id"], open_id)
                self.assertNotIn("owner_agent_id", opened)
                self.assertNotIn("allowed_ops", opened)
                replay_id = "22222222-2222-4222-8222-222222222222"
                await client.call_tool("airbridge_workspace_move", {
                    "workspace_id": "11111111-1111-4111-8111-111111111111",
                    "source_relative_path": "old.brd", "destination_relative_path": "new.brd",
                    "expected_version": "a" * 64, "request_id": replay_id,
                })
                moved = gateway.workspace_calls[-1][1]
                self.assertEqual(moved["request_id"], replay_id)
                self.assertEqual(moved["expected_version"], "a" * 64)
        asyncio.run(exercise())

    def test_in_process_mcp_client_can_list_and_call_tools(self):
        gateway = _FakeGateway()
        server = create_server(gateway)

        async def exercise_client():
            async with Client(server) as client:
                listed = await client.list_tools()
                capabilities = await client.call_tool(
                    "airbridge_get_capabilities", {}
                )
                shell = await client.call_tool(
                    "airbridge_shell_execute",
                    {
                        "request_id": "f9d9d4f2-8b73-4b13-b3d6-9a09a10dcb3a",
                        "command": "Get-Location",
                    },
                )
                execution = await client.call_tool(
                    "airbridge_eda_execute", {"script": "puts [pid]"}
                )
                rfs_request_id = "2b44a798-d8a8-42e3-a72a-4b8de9844ebd"
                rfs_roots = await client.call_tool(
                    "airbridge_rfs_roots", {"request_id": rfs_request_id}
                )
                artifact_upload = await client.call_tool(
                    "airbridge_artifact_upload_roots", {}
                )
                artifact_download = await client.call_tool(
                    "airbridge_artifact_download_roots", {}
                )
                return (
                    listed, capabilities, shell, execution, rfs_roots, rfs_request_id,
                    artifact_upload, artifact_download,
                )

        (
            listed, capabilities, shell, execution, rfs_roots, rfs_request_id,
            artifact_upload, artifact_download,
        ) = asyncio.run(exercise_client())
        self.assertIn(
            "airbridge_get_capabilities",
            {tool.name for tool in listed.tools},
        )
        self.assertFalse(capabilities.is_error)
        self.assertEqual(capabilities.structured_content["state"], "negotiated")
        self.assertFalse(shell.is_error)
        self.assertEqual(
            shell.structured_content["request_id"],
            "f9d9d4f2-8b73-4b13-b3d6-9a09a10dcb3a",
        )
        self.assertEqual(
            gateway.shell_calls[0]["request_id"],
            "f9d9d4f2-8b73-4b13-b3d6-9a09a10dcb3a",
        )
        self.assertFalse(execution.is_error)
        self.assertEqual(execution.structured_content["state"], "disabled")
        self.assertEqual(gateway.execute_calls, 1)
        self.assertFalse(rfs_roots.is_error)
        self.assertEqual(
            rfs_roots.structured_content["request_id"], rfs_request_id
        )
        self.assertEqual(
            gateway.rfs_calls,
            [
                ("roots", {"request_id": rfs_request_id}),
                ("artifact_upload_roots", {}),
                ("artifact_download_roots", {}),
            ],
        )
        self.assertFalse(artifact_upload.is_error)
        self.assertEqual(
            artifact_upload.structured_content["direction"], "upload"
        )
        self.assertFalse(artifact_download.is_error)
        self.assertEqual(
            artifact_download.structured_content["direction"], "download"
        )

    def test_mcp_rejects_boolean_and_non_integer_numeric_arguments(self):
        gateway = _FakeGateway()
        server = create_server(gateway)
        invalid_arguments = [
            {"script": "x", "timeout": True},
            {"script": "x", "timeout": False},
            {"script": "x", "timeout": 1.5},
            {"script": "x", "wait_timeout_ms": True},
            {"script": "x", "wait_timeout_ms": 1.5},
            {"script": "x", "keep_open": 1},
            {"script": "x", "keep_open": "true"},
        ]

        async def exercise_client():
            async with Client(server) as client:
                results = []
                for arguments in invalid_arguments:
                    results.append(
                        await client.call_tool("airbridge_eda_execute", arguments)
                    )
                return results

        results = asyncio.run(exercise_client())
        self.assertEqual(len(results), len(invalid_arguments))
        for arguments, result in zip(invalid_arguments, results):
            with self.subTest(arguments=arguments):
                self.assertTrue(result.is_error)
        self.assertEqual(gateway.execute_calls, 0)

    def test_gateway_validation_rejects_boolean_integer_confusion(self):
        valid = ("puts 1", "agent_request.tcl", "auto", "", 60, True, 60_000)
        self.assertIsNone(AirBridgeGateway._validate_eda_arguments(*valid))

        invalid_cases = [
            ("timeout boolean true", ("puts 1", "agent_request.tcl", "auto", "", True, True, 60_000)),
            ("timeout boolean false", ("puts 1", "agent_request.tcl", "auto", "", False, True, 60_000)),
            ("timeout float", ("puts 1", "agent_request.tcl", "auto", "", 1.5, True, 60_000)),
            ("timeout below minimum", ("puts 1", "agent_request.tcl", "auto", "", 0, True, 60_000)),
            ("timeout above maximum", ("puts 1", "agent_request.tcl", "auto", "", 301, True, 60_000)),
            ("wait timeout boolean", ("puts 1", "agent_request.tcl", "auto", "", 60, True, True)),
            ("wait timeout float", ("puts 1", "agent_request.tcl", "auto", "", 60, True, 1.5)),
            ("wait timeout below minimum", ("puts 1", "agent_request.tcl", "auto", "", 60, True, -1)),
            ("wait timeout above maximum", ("puts 1", "agent_request.tcl", "auto", "", 60, True, 300_001)),
            ("keep_open integer", ("puts 1", "agent_request.tcl", "auto", "", 60, 1, 60_000)),
            ("keep_open string", ("puts 1", "agent_request.tcl", "auto", "", 60, "true", 60_000)),
        ]
        for name, arguments in invalid_cases:
            with self.subTest(name=name):
                result = AirBridgeGateway._validate_eda_arguments(*arguments)
                self.assertIsNotNone(result)
                self.assertEqual(result["state"], "not_submitted")
                self.assertEqual(result["error"]["code"], "INVALID_ARGUMENT")


if __name__ == "__main__":
    unittest.main()
