"""Small standard-library HTTP client for the existing AirBridge A-side API."""

from __future__ import annotations

import json
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import GatewayConfig


class AirBridgeTransportError(RuntimeError):
    """The local HTTP endpoint could not return a trustworthy API response."""


class _NoRedirectHandler(HTTPRedirectHandler):
    """Reject redirects so an Agent Bearer token cannot leave the configured origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(req.full_url, code, msg, headers, fp)


class AirBridgeHttpClient:
    """Calls only the public HTTP endpoints implemented by AirBridge on Host A."""

    def __init__(self, config: GatewayConfig):
        self._config = config
        self._opener = build_opener(_NoRedirectHandler())

    def request_json(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, Any]:
        if not path.startswith("/api/v1/") or ".." in path:
            raise ValueError("Only fixed /api/v1 AirBridge endpoints are supported")
        body = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self._config.agent_token}",
        }
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8"
            )
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(
            self._config.base_url + path,
            data=body,
            headers=headers,
            method=method.upper(),
        )
        timeout = (
            self._config.http_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                return self._decode_response(response.status, response.read())
        except HTTPError as exc:
            if 300 <= exc.code < 400:
                exc.close()
                raise AirBridgeTransportError(
                    f"AirBridge returned redirect response (HTTP {exc.code}); redirects are disabled"
                ) from exc
            return self._decode_response(exc.code, exc.read())
        except (URLError, TimeoutError, OSError) as exc:
            raise AirBridgeTransportError(str(exc)) from exc

    @staticmethod
    def _decode_response(status: int, raw: bytes) -> dict[str, Any]:
        try:
            data = json.loads(raw.decode("utf-8")) if raw else {}
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise AirBridgeTransportError(
                f"AirBridge returned non-JSON response (HTTP {status})"
            ) from exc
        if not isinstance(data, dict):
            raise AirBridgeTransportError(
                f"AirBridge returned a non-object JSON response (HTTP {status})"
            )
        result = dict(data)
        result["http_status"] = status
        return result

    def get_capabilities(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v1/runtime/capabilities")

    def get_eda_versions(self) -> dict[str, Any]:
        return self.request_json("GET", "/api/v1/eda/versions")

    def execute_eda(
        self,
        payload: dict[str, Any],
        *,
        http_timeout_seconds: float,
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/api/v1/eda/execute",
            payload=payload,
            timeout_seconds=http_timeout_seconds,
        )

    def execute_shell(
        self,
        payload: dict[str, Any],
        *,
        http_timeout_seconds: float,
    ) -> dict[str, Any]:
        return self.request_json(
            "POST",
            "/api/v1/shell/exec",
            payload=payload,
            timeout_seconds=http_timeout_seconds,
        )

    def rfs_roots(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/rfs/roots", payload=payload)

    def rfs_stat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/rfs/stat", payload=payload)

    def rfs_list(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/rfs/list", payload=payload)

    def rfs_read(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/rfs/read", payload=payload)

    def artifact_upload_roots(self) -> dict[str, Any]:
        return self.request_json(
            "GET", "/api/v1/artifact-staging/roots/upload"
        )

    def artifact_download_roots(self) -> dict[str, Any]:
        return self.request_json(
            "GET", "/api/v1/artifact-staging/roots/download"
        )

    def artifact_download(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json(
            "POST", "/api/v1/artifacts/download", payload=payload
        )

    def artifact_upload(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json(
            "POST", "/api/v1/artifacts/upload", payload=payload
        )

    def workspace_open(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/open", payload=payload)

    def workspace_close(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/close", payload=payload)

    def workspace_list_open(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/list_open", payload=payload)

    def workspace_release(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/release", payload=payload)

    def workspace_stat(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/stat", payload=payload)

    def workspace_list(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/list", payload=payload)

    def workspace_read(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/read", payload=payload)

    def workspace_write(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/write", payload=payload)

    def workspace_mkdir(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/mkdir", payload=payload)

    def workspace_move(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/move", payload=payload)

    def workspace_delete(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.request_json("POST", "/api/v1/workspace/delete", payload=payload)

    def get_request_status(self, request_id: str) -> dict[str, Any]:
        encoded_id = quote(request_id, safe="")
        return self.request_json("GET", f"/api/v1/requests/{encoded_id}")
