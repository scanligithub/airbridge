"""Standalone stdio MCP server exposing a small, guarded AirBridge toolset."""

from __future__ import annotations

import logging
from typing import Annotated, Any, Literal
from uuid import UUID

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__
from .config import GatewayConfig
from .service import AirBridgeGateway


logger = logging.getLogger("airbridge_mcp_gateway")


def create_server(gateway: AirBridgeGateway | None = None) -> MCPServer:
    service = gateway or AirBridgeGateway(GatewayConfig.from_env())
    server = MCPServer(
        "AirBridge Gateway",
        version=__version__,
        instructions=(
            "Provides domain-neutral access to the local AirBridge HTTP API. "
            "It does not interpret EDA scripts or provide Capture/Allegro business APIs. "
            "Never resubmit an execution whose result is unconfirmed; query its request_id. "
            "RFS tools are read-only and require root_id plus relative_path; never supply "
            "an absolute host path. Workspace tools open an Agent-owned Host-B directory, "
            "then address it only by workspace_id and relative paths. Never provide "
            "owner_agent_id or allowed_ops. If a Workspace result is UNKNOWN, retry only "
            "with the same request_id and identical operation arguments."
        ),
    )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_get_capabilities() -> dict[str, Any]:
        """Read the latest Host-A/Host-B Runtime Session capability negotiation state."""
        return service.get_capabilities()

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_get_eda_versions() -> dict[str, Any]:
        """Read EDA software versions discovered on Host B through AirBridge."""
        return service.get_eda_versions()

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        )
    )
    def airbridge_shell_execute(
        request_id: UUID,
        command: Annotated[str, Field(min_length=1, pattern=r"\S")],
        shell: Annotated[str, Field(pattern=r"^(powershell|cmd)$")] = "powershell",
        cwd: str = "",
        timeout: Annotated[int, Field(strict=True, ge=1, le=300)] = 60,
        wait_timeout_ms: Annotated[int, Field(strict=True, ge=0, le=300_000)] = 0,
    ) -> dict[str, Any]:
        """Submit one generic remote Shell command with a caller-supplied UUID.

        Requires the Agent's shell.execute Scope. Query the same request_id
        with airbridge_request_status if the result is ACCEPTED or UNKNOWN.
        This tool does not interpret EDA scripts or alter EDA lifecycle.
        """
        return service.execute_shell(
            request_id=str(request_id),
            command=command,
            shell=shell,
            cwd=cwd,
            timeout=timeout,
            wait_timeout_ms=wait_timeout_ms,
        )

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        )
    )
    def airbridge_eda_execute(
        script: Annotated[str, Field(min_length=1, pattern=r"\S")],
        hint: Annotated[str, Field(min_length=1, pattern=r"\S")] = "agent_request.tcl",
        version: Annotated[str, Field(min_length=1, pattern=r"\S")] = "auto",
        target_file: str = "",
        timeout: Annotated[int, Field(strict=True, ge=1, le=300)] = 60,
        keep_open: Annotated[bool, Field(strict=True)] = True,
        wait_timeout_ms: Annotated[int, Field(strict=True, ge=0, le=300_000)] = 60_000,
    ) -> dict[str, Any]:
        """Submit opaque script text to the currently managed remote EDA runtime.

        Execution is disabled by default and requires AIRBRIDGE_ENABLE_EDA_EXECUTE=1.
        The gateway creates and returns a request_id for status polling.
        """
        return service.execute_eda(
            script=script,
            hint=hint,
            version=version,
            target_file=target_file,
            timeout=timeout,
            keep_open=keep_open,
            wait_timeout_ms=wait_timeout_ms,
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_request_status(request_id: UUID) -> dict[str, Any]:
        """Read the state/result for a previously returned AirBridge request_id."""
        return service.get_request_status(str(request_id))

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_rfs_roots(request_id: UUID) -> dict[str, Any]:
        """List non-sensitive Host-B RFS roots; requires fs.roots.read.

        The request_id is a caller-generated UUID. On UNKNOWN, retry only with
        this same UUID and identical operation payload.
        """
        return service.rfs_roots(str(request_id))

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_rfs_stat(
        request_id: UUID,
        root_id: Annotated[str, Field(min_length=1, max_length=128)],
        relative_path: Annotated[str, Field(max_length=2048)] = "",
    ) -> dict[str, Any]:
        """Read metadata for one Host-B path; requires fs.read.

        Paths are root-relative. Absolute paths, drive letters and UNC paths
        are not part of this tool contract.
        """
        return service.rfs_stat(
            str(request_id), root_id=root_id, relative_path=relative_path
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_rfs_list(
        request_id: UUID,
        root_id: Annotated[str, Field(min_length=1, max_length=128)],
        relative_path: Annotated[str, Field(max_length=2048)] = "",
        cursor: Annotated[str | None, Field(max_length=4096)] = None,
        limit: Annotated[int, Field(strict=True, ge=1, le=1000)] = 100,
    ) -> dict[str, Any]:
        """List one bounded page in a Host-B root; requires fs.read."""
        return service.rfs_list(
            str(request_id),
            root_id=root_id,
            relative_path=relative_path,
            cursor=cursor,
            limit=limit,
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_rfs_read(
        request_id: UUID,
        root_id: Annotated[str, Field(min_length=1, max_length=128)],
        relative_path: Annotated[str, Field(min_length=1, max_length=2048)],
        offset: Annotated[int, Field(strict=True, ge=0)] = 0,
        length: Annotated[int | None, Field(strict=True, ge=0)] = None,
    ) -> dict[str, Any]:
        """Read a bounded byte range from a Host-B file; requires fs.read.

        Large files must use Artifact-RFS in a later phase; do not pass full
        file content through MCP JSON.
        """
        return service.rfs_read(
            str(request_id),
            root_id=root_id,
            relative_path=relative_path,
            offset=offset,
            length=length,
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_artifact_upload_roots() -> dict[str, Any]:
        """List validated Host-A staging roots permitted as upload sources.

        Requires artifact.upload. Returns local_root_id and safe metadata only;
        this tool does not read, transfer, or upload any file.
        """
        return service.artifact_upload_roots()

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_artifact_download_roots() -> dict[str, Any]:
        """List validated Host-A staging roots permitted as download targets.

        Requires artifact.download. Returns local_root_id and safe metadata only;
        this tool does not create, write, or download any file.
        """
        return service.artifact_download_roots()

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        )
    )
    def airbridge_artifact_download(
        workspace_id: UUID,
        relative_path: Annotated[str, Field(min_length=1, max_length=2048)],
        local_root_id: Annotated[str, Field(min_length=1, max_length=64)],
        local_relative_path: Annotated[str, Field(min_length=1, max_length=2048)],
        expected_sha256: Annotated[str | None, Field(pattern=r"^[0-9a-fA-F]{64}$")] = None,
        overwrite: bool = False,
        request_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Start an asynchronous high-speed binary download from a Host-B Workspace into a validated Host-A staging root.

        Requires artifact.download. Returns request_id immediately; poll
        airbridge_request_status(request_id) until completed or failed.
        """
        return service.artifact_download(
            workspace_id=str(workspace_id),
            relative_path=relative_path,
            local_root_id=local_root_id,
            local_relative_path=local_relative_path,
            expected_sha256=expected_sha256,
            overwrite=overwrite,
            request_id=str(request_id) if request_id else None,
        )

    @server.tool(
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=True,
            idempotent_hint=False,
            open_world_hint=False,
        )
    )
    def airbridge_artifact_upload(
        local_root_id: Annotated[str, Field(min_length=1, max_length=64)],
        local_relative_path: Annotated[str, Field(min_length=1, max_length=2048)],
        workspace_id: UUID,
        relative_path: Annotated[str, Field(min_length=1, max_length=2048)],
        overwrite: bool = False,
        compression: Literal["auto", "zlib", "none"] = "auto",
        chunk_size: Annotated[int, Field(strict=True, ge=1024, le=16384)] = 4096,
        request_id: UUID | None = None,
    ) -> dict[str, Any]:
        """Start an asynchronous high-speed binary upload from a validated Host-A staging root into a Host-B Workspace.

        Requires artifact.upload (or fs.write). Returns request_id immediately;
        poll airbridge_request_status(request_id) until completed or failed.
        """
        return service.artifact_upload(
            local_root_id=local_root_id,
            local_relative_path=local_relative_path,
            workspace_id=str(workspace_id),
            relative_path=relative_path,
            overwrite=overwrite,
            compression=compression,
            chunk_size=chunk_size,
            request_id=str(request_id) if request_id else None,
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False))
    def airbridge_workspace_open(path: Annotated[str, Field(min_length=1, max_length=32767)], mode: Literal["ro", "rw"] | None = None, request_id: UUID | None = None) -> dict[str, Any]:
        """Open a Host-B directory as an Agent-owned Workspace; omitted mode is derived from Host-A scopes."""
        return service.workspace_open(path=path, mode=mode, request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False))
    def airbridge_workspace_close(workspace_id: UUID, request_id: UUID | None = None) -> dict[str, Any]:
        """Close an Agent-owned Workspace."""
        return service.workspace_close(workspace_id=str(workspace_id), request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_workspace_list_open(request_id: UUID | None = None) -> dict[str, Any]:
        """List non-sensitive metadata for this Agent's active Host-B Workspaces; requires fs.workspace.open."""
        return service.workspace_list_open(request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False))
    def airbridge_workspace_release(workspace_id: UUID | None = None, idle_only: bool = True, request_id: UUID | None = None) -> dict[str, Any]:
        """Release one Agent-owned Workspace or reclaim all idle owned Workspaces; requires fs.workspace.open."""
        return service.workspace_release(
            workspace_id=str(workspace_id) if workspace_id else None,
            idle_only=idle_only,
            request_id=str(request_id) if request_id else None,
        )

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_workspace_stat(workspace_id: UUID, relative_path: Annotated[str, Field(max_length=2048)] = "", request_id: UUID | None = None) -> dict[str, Any]:
        """Read Workspace path metadata; requires fs.read."""
        return service.workspace_stat(workspace_id=str(workspace_id), relative_path=relative_path, request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_workspace_list(workspace_id: UUID, relative_path: Annotated[str, Field(max_length=2048)] = "", cursor: Annotated[str | None, Field(max_length=4096)] = None, limit: Annotated[int, Field(strict=True, ge=1, le=1000)] = 100, request_id: UUID | None = None) -> dict[str, Any]:
        """List one bounded Workspace directory page; requires fs.read."""
        return service.workspace_list(workspace_id=str(workspace_id), relative_path=relative_path, cursor=cursor, limit=limit, request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def airbridge_workspace_read(workspace_id: UUID, relative_path: Annotated[str, Field(min_length=1, max_length=2048)], offset: Annotated[int, Field(strict=True, ge=0)] = 0, length: Annotated[int, Field(strict=True, ge=0, le=40960)] = 40960, request_id: UUID | None = None) -> dict[str, Any]:
        """Read at most 40 KiB from a Workspace file; requires fs.read."""
        return service.workspace_read(workspace_id=str(workspace_id), relative_path=relative_path, offset=offset, length=length, request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False))
    def airbridge_workspace_write(workspace_id: UUID, relative_path: Annotated[str, Field(min_length=1, max_length=2048)], content_base64: Annotated[str, Field(max_length=54616)], mode: Literal["create", "overwrite", "append"] = "create", expected_version: Annotated[str | None, Field(pattern=r"^[0-9a-fA-F]{64}$")] = None, request_id: UUID | None = None) -> dict[str, Any]:
        """Write at most 40 KiB of base64 content; requires fs.write. expected_version is an optional SHA-256 compare-and-swap guard."""
        return service.workspace_write(workspace_id=str(workspace_id), relative_path=relative_path, content_base64=content_base64, mode=mode, expected_version=expected_version, request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False))
    def airbridge_workspace_mkdir(workspace_id: UUID, relative_path: Annotated[str, Field(min_length=1, max_length=2048)], parents: bool = False, request_id: UUID | None = None) -> dict[str, Any]:
        """Create a Workspace-relative directory; requires fs.write."""
        return service.workspace_mkdir(workspace_id=str(workspace_id), relative_path=relative_path, parents=parents, request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False))
    def airbridge_workspace_move(workspace_id: UUID, source_relative_path: Annotated[str, Field(min_length=1, max_length=2048)], destination_relative_path: Annotated[str, Field(min_length=1, max_length=2048)], expected_version: Annotated[str | None, Field(pattern=r"^[0-9a-fA-F]{64}$")] = None, request_id: UUID | None = None) -> dict[str, Any]:
        """Move a Workspace-relative path; requires fs.move."""
        return service.workspace_move(workspace_id=str(workspace_id), source_relative_path=source_relative_path, destination_relative_path=destination_relative_path, expected_version=expected_version, request_id=str(request_id) if request_id else None)

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False))
    def airbridge_workspace_delete(workspace_id: UUID, relative_path: Annotated[str, Field(min_length=1, max_length=2048)], request_id: UUID | None = None) -> dict[str, Any]:
        """Delete one non-recursive Workspace-relative path; requires fs.delete."""
        return service.workspace_delete(workspace_id=str(workspace_id), relative_path=relative_path, request_id=str(request_id) if request_id else None)

    return server


def main() -> None:
    try:
        gateway = AirBridgeGateway(GatewayConfig.from_env())
    except Exception:
        logger.exception("Invalid AirBridge MCP Gateway configuration")
        raise
    logger.info("Starting AirBridge MCP Gateway against %s", gateway.config.base_url)
    create_server(gateway).run(transport="stdio")


if __name__ == "__main__":
    main()
