# -*- coding: utf-8 -*-
"""TransportProvider adapter for the OrCAD Capture Skill.

Bridges Capture Skill's existing ``shell_execute`` / ``filesystem`` client
interface onto a domain-neutral ``TransportProvider`` + ``RFSProvider`` pair
(for example ``AirBridgeProvider`` over credential-managed ``mcp stdio``, or
``FakeProvider`` in offline CI tests) without touching Bearer tokens,
Credential Manager, or legacy ``/api/v1/fs/*`` HTTP routes.
"""
from __future__ import annotations

import base64
import ntpath
import uuid
from typing import Any, Mapping, Optional, Sequence

from airbridge_client import (
    AirBridgeConfigurationError,
    AirBridgeHTTPError,
    AirBridgeTransportError,
)


MAX_READ_CHUNK_BYTES = 40960
MAX_WRITE_CHUNK_BYTES = 40960
SUPPORTED_ACTIONS = frozenset({"mkdir", "write", "read", "stat", "ls", "mv", "rm"})


def _norm_win_path(path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        raise AirBridgeConfigurationError("remote path must be non-empty")
    normalized = ntpath.normpath(raw.replace("/", "\\"))
    return normalized


DEFAULT_RATE_LIMIT_RETRY_AFTER_SECONDS = 10.0


def _raise_if_rate_limited_exception(exc: Exception, request_id: str) -> None:
    """Map provider-raised AGENT_RATE_LIMITED errors to HTTP 429 AirBridgeHTTPError."""
    text = str(exc)
    if "AGENT_RATE_LIMITED" not in text.upper():
        return
    raise AirBridgeHTTPError(
        429,
        {
            "success": False,
            "request_id": request_id,
            "error": {
                "code": "AGENT_RATE_LIMITED",
                "message": text,
                "retry_after_seconds": DEFAULT_RATE_LIMIT_RETRY_AFTER_SECONDS,
            },
        },
    ) from exc


def _extract_error_code(response: Any) -> str:
    detail = getattr(response, "error_detail", None)
    if isinstance(detail, Mapping) and detail.get("code"):
        return str(detail["code"])
    text = str(getattr(response, "error", "") or "")
    if ":" in text:
        return text.split(":", 1)[0].strip()
    return text.strip()


class TransportClientAdapter:
    """Drop-in client adapter backed by an injected TransportProvider.

    Each bound root maps a canonical Host-B Windows directory path to a
    ``root_id`` (which is a ``workspace_id`` when backed by
    ``AirBridgeProvider``). Any path outside the bound roots fails closed.
    """

    def __init__(
        self,
        provider: Any,
        roots: Mapping[str, str] | Sequence[tuple[str, str]],
        *,
        default_timeout_seconds: float = 75.0,
    ) -> None:
        if provider is None:
            raise AirBridgeConfigurationError("provider is required")
        items = list(roots.items() if isinstance(roots, Mapping) else roots)
        if not items:
            raise AirBridgeConfigurationError("at least one bound workspace root is required")
        normalized_roots: list[tuple[str, str]] = []
        for host_path, root_id in items:
            norm_path = _norm_win_path(host_path)
            rid = str(root_id or "").strip()
            if not rid:
                raise AirBridgeConfigurationError("bound root_id must be non-empty")
            normalized_roots.append((norm_path, rid))
        # Match longest prefix first when nested roots are bound.
        normalized_roots.sort(key=lambda pair: len(pair[0]), reverse=True)
        self.provider = provider
        self._roots = tuple(normalized_roots)
        self.default_timeout_seconds = float(default_timeout_seconds)

    def _resolve_root(self, host_path: str) -> tuple[str, str]:
        target = _norm_win_path(host_path)
        target_cf = ntpath.normcase(target)
        for root_path, root_id in self._roots:
            root_cf = ntpath.normcase(root_path)
            if target_cf == root_cf:
                return root_id, ""
            prefix = root_cf if root_cf.endswith("\\") else root_cf + "\\"
            if target_cf.startswith(prefix):
                rel = target[len(root_path):].lstrip("\\/").replace("\\", "/")
                parts = [p for p in rel.split("/") if p]
                if any(p == ".." for p in parts):
                    raise AirBridgeConfigurationError("path traversal outside bound root is denied")
                return root_id, "/".join(parts)
        raise AirBridgeConfigurationError(
            "remote path is outside all bound Workspace roots: {}".format(host_path)
        )

    @staticmethod
    def _new_id(value: Optional[str]) -> str:
        if value is None:
            return str(uuid.uuid4())
        return str(uuid.UUID(str(value)))

    @staticmethod
    def _status_name(response: Any) -> str:
        status = getattr(response, "status", None)
        return str(getattr(status, "value", status) or "").upper()

    @staticmethod
    def _raise_for_failure(response: Any, request_id: str) -> None:
        status_name = TransportClientAdapter._status_name(response)
        if status_name == "UNKNOWN":
            reason = getattr(response, "reason", None) or getattr(response, "error", None) or "unknown outcome"
            raise AirBridgeTransportError(str(reason), request_id=request_id)
        if status_name == "COMPLETED" and getattr(response, "success", None) is False:
            code = _extract_error_code(response)
            detail = getattr(response, "error_detail", None)
            payload = {
                "success": False,
                "request_id": request_id,
                "error": dict(detail) if isinstance(detail, Mapping) else (getattr(response, "error", None) or code),
            }
            http_code = (
                403
                if code == "AGENT_SCOPE_DENIED"
                else 429
                if code == "AGENT_RATE_LIMITED"
                else 404
                if code in ("NOT_FOUND", "WORKSPACE_NOT_FOUND", "WORKSPACE_NOT_OWNED_OR_INACTIVE")
                else 500
            )
            raise AirBridgeHTTPError(http_code, payload)

    def shell_execute(
        self,
        command: str,
        *,
        shell: str = "powershell",
        cwd: Optional[str] = None,
        task_timeout_seconds: int = 60,
        async_mode: bool = False,
        http_timeout_seconds: Optional[float] = None,
        request_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if async_mode:
            raise AirBridgeConfigurationError(
                "async_mode=True is not supported over the synchronous MCP STDIO tool contract"
            )
        rid = self._new_id(request_id)
        wait_timeout_ms = min(max(int(task_timeout_seconds), 1) * 1000, 300_000)
        options: dict[str, Any] = {
            "shell": shell,
            "timeout": task_timeout_seconds,
            "wait_timeout_ms": wait_timeout_ms,
        }
        if cwd:
            options["cwd"] = str(cwd)
        if http_timeout_seconds is not None:
            options["http_timeout_seconds"] = float(http_timeout_seconds)
        else:
            options["http_timeout_seconds"] = max(
                self.default_timeout_seconds, float(task_timeout_seconds) + 15.0
            )
        try:
            response = self.provider.shell_execute(command, options, rid)
        except AirBridgeHTTPError:
            raise
        except Exception as exc:
            _raise_if_rate_limited_exception(exc, rid)
            raise
        status_name = self._status_name(response)
        if status_name == "ACCEPTED":
            return {"request_id": response.request_id, "state": "accepted", "success": True}
        self._raise_for_failure(response, rid)
        return {
            "request_id": response.request_id,
            "state": "completed",
            "success": True,
            "result": dict(response.result or {}),
        }

    def filesystem(
        self,
        action: str,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        timeout_seconds: Optional[float] = None,
    ) -> dict[str, Any]:
        del timeout_seconds  # Provider governs call timeout.
        selected = str(action or "").strip().lower()
        if selected not in SUPPORTED_ACTIONS:
            raise ValueError(
                "unsupported filesystem action for TransportClientAdapter: {}".format(selected)
            )
        args = dict(payload or {})
        rid = args.get("request_id")

        if selected == "mkdir":
            path = str(args.get("path") or "")
            root_id, rel = self._resolve_root(path)
            if not rel:
                return {"success": True, "path": _norm_win_path(path)}
            call_id = self._new_id(rid)
            resp = self.provider.mkdir(
                root_id, rel, call_id, parents=bool(args.get("parents", True))
            )
            self._raise_for_failure(resp, call_id)
            return {"success": True, "path": _norm_win_path(path), "request_id": resp.request_id}

        if selected == "stat":
            path = str(args.get("path") or "")
            root_id, rel = self._resolve_root(path)
            call_id = self._new_id(rid)
            resp = self.provider.stat(root_id, rel, call_id)
            self._raise_for_failure(resp, call_id)
            out = dict(resp.result or {})
            out["success"] = True
            out.setdefault("path", _norm_win_path(path))
            out["request_id"] = resp.request_id
            return out

        if selected == "ls":
            path = str(args.get("path") or "")
            root_id, rel = self._resolve_root(path)
            call_id = self._new_id(rid)
            resp = self.provider.list(
                root_id,
                rel,
                call_id,
                cursor=args.get("cursor"),
                limit=int(args.get("limit", 100)),
            )
            self._raise_for_failure(resp, call_id)
            out = dict(resp.result or {})
            out["success"] = True
            out.setdefault("path", _norm_win_path(path))
            out["request_id"] = resp.request_id
            return out

        if selected == "write":
            path = str(args.get("path") or "")
            root_id, rel = self._resolve_root(path)
            if not rel:
                raise AirBridgeConfigurationError("cannot write directly to a Workspace root directory")
            raw_content = args.get("content", "")
            if args.get("is_base64"):
                data = base64.b64decode(str(raw_content).encode("ascii"))
            elif isinstance(raw_content, bytes):
                data = raw_content
            else:
                data = str(raw_content).encode("utf-8")
            if len(data) > MAX_WRITE_CHUNK_BYTES:
                raise ValueError(
                    "write chunk exceeds {} bytes limit".format(MAX_WRITE_CHUNK_BYTES)
                )
            raw_mode = str(args.get("mode", "w")).lower()
            expected_version = args.get("expected_version")
            call_id = self._new_id(rid)
            if raw_mode == "a":
                target_mode = "append"
            elif raw_mode == "create":
                target_mode = "create"
            else:
                target_mode = "overwrite"

            resp = self.provider.write(
                root_id, rel, data, call_id, mode=target_mode, expected_version=expected_version
            )
            if (
                raw_mode in ("w", "overwrite")
                and expected_version is None
                and self._status_name(resp) == "COMPLETED"
                and getattr(resp, "success", None) is False
                and _extract_error_code(resp) == "NOT_FOUND"
            ):
                # FakeProvider requires 'create' when the file does not exist yet.
                create_id = str(uuid.uuid4())
                resp = self.provider.write(root_id, rel, data, create_id, mode="create")
                call_id = create_id
            self._raise_for_failure(resp, call_id)
            out = dict(resp.result or {})
            out["success"] = True
            out["path"] = _norm_win_path(path)
            out["request_id"] = resp.request_id
            return out

        if selected == "read":
            path = str(args.get("path") or "")
            root_id, rel = self._resolve_root(path)
            if not rel:
                raise AirBridgeConfigurationError("cannot read a Workspace root directory")
            as_base64 = bool(args.get("as_base64", False))
            max_bytes = int(args.get("max_preview_bytes", MAX_READ_CHUNK_BYTES))
            if max_bytes < 0:
                raise ValueError("max_preview_bytes must be non-negative")
            offset = int(args.get("offset", 0))
            chunks: list[bytes] = []
            remaining = max_bytes
            total_size: Optional[int] = None
            last_request_id = self._new_id(rid)
            while True:
                chunk_len = min(remaining, MAX_READ_CHUNK_BYTES) if remaining > 0 else 0
                req_id = last_request_id if not chunks else str(uuid.uuid4())
                resp = self.provider.read(
                    root_id, rel, req_id, offset=offset, length=chunk_len
                )
                self._raise_for_failure(resp, req_id)
                last_request_id = resp.request_id
                result = resp.result or {}
                b64 = result.get("content_base64")
                if b64 is None:
                    b64 = result.get("content", "")
                piece = base64.b64decode(str(b64).encode("ascii")) if b64 else b""
                chunks.append(piece)
                offset += len(piece)
                remaining -= len(piece)
                raw_total = result.get("total_size")
                if isinstance(raw_total, int):
                    total_size = raw_total
                eof = result.get("eof")
                if (
                    eof is True
                    or not piece
                    or remaining <= 0
                    or (total_size is not None and offset >= total_size)
                ):
                    break
            data = b"".join(chunks)
            is_truncated = bool(total_size is not None and offset < total_size)
            content = (
                base64.b64encode(data).decode("ascii")
                if as_base64
                else data.decode("utf-8", errors="replace")
            )
            return {
                "success": True,
                "path": _norm_win_path(path),
                "encoding": "base64" if as_base64 else "utf-8",
                "content": content,
                "is_truncated": is_truncated,
                "size": total_size if total_size is not None else len(data),
                "request_id": last_request_id,
            }

        if selected == "mv":
            src = str(args.get("src") or args.get("source_path") or "")
            dst = str(args.get("dst") or args.get("destination_path") or "")
            src_root, src_rel = self._resolve_root(src)
            dst_root, dst_rel = self._resolve_root(dst)
            if src_root != dst_root:
                raise AirBridgeConfigurationError("cross-Workspace move is not supported")
            call_id = self._new_id(rid)
            resp = self.provider.move(
                src_root,
                src_rel,
                dst_rel,
                call_id,
                expected_version=args.get("expected_version"),
            )
            self._raise_for_failure(resp, call_id)
            out = dict(resp.result or {})
            out["success"] = True
            out["request_id"] = resp.request_id
            return out

        # selected == "rm"
        path = str(args.get("path") or "")
        root_id, rel = self._resolve_root(path)
        if not rel:
            raise AirBridgeConfigurationError("cannot delete a Workspace root directory")
        call_id = self._new_id(rid)
        resp = self.provider.delete(root_id, rel, call_id, recursive=False)
        self._raise_for_failure(resp, call_id)
        return {"success": True, "path": _norm_win_path(path), "request_id": resp.request_id}
