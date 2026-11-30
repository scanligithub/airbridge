# artifact_staging.py
# -*- coding: utf-8 -*-
"""Host-local Artifact staging roots with an independent reserved-path boundary.

This module does not implement Artifact transfer framing or background workers.
It provides the local staging registry and handle-validated path entry points
that P2-04 workers can consume.
"""
from __future__ import annotations

import json
import ntpath
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, Mapping, Optional

import rfs_engine
from rfs_engine import (
    RFSException,
    RootConfig,
    _WindowsPathAccess,
    validate_relative_path,
)


ARTIFACT_STAGING_REGISTRY_KEY = r"SOFTWARE\AirBridge\ArtifactStaging"
ARTIFACT_STAGING_REGISTRY_VALUE = "RootsJson"
ARTIFACT_STAGING_REGISTRY_VERSION = 1
LOCAL_ROOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class ArtifactStagingError(ValueError):
    """A staging root or local staging operation is invalid or unsafe."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def as_error(self) -> Dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True)
class ArtifactStagingRoot:
    local_root_id: str
    path: str
    enabled: bool
    allow_upload: bool
    allow_download: bool
    max_file_bytes: Optional[int] = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "ArtifactStagingRoot":
        if not isinstance(value, Mapping):
            raise ArtifactStagingError(
                "STAGING_REGISTRY_INVALID", "each staging root must be an object"
            )
        local_root_id = value.get("local_root_id")
        if (
            not isinstance(local_root_id, str)
            or not LOCAL_ROOT_ID_RE.fullmatch(local_root_id)
        ):
            raise ArtifactStagingError(
                "STAGING_REGISTRY_INVALID", "local_root_id has an invalid format"
            )

        path = value.get("path")
        if not isinstance(path, str) or not path.strip():
            raise ArtifactStagingError(
                "STAGING_REGISTRY_INVALID", "staging root path is required"
            )
        try:
            # Reuse the Host B root path grammar. The operation allowlist here
            # is deliberately inert; Artifact directions are checked separately.
            normalized = RootConfig.from_mapping({
                "root_id": local_root_id,
                "path": path,
                "enabled": True,
                "allowed_ops": ["stat"],
            }).path
        except RFSException as exc:
            raise ArtifactStagingError("STAGING_ROOT_PATH_INVALID", exc.message) from exc

        enabled = value.get("enabled", True)
        allow_upload = value.get("allow_upload", False)
        allow_download = value.get("allow_download", False)
        for name, flag in (
            ("enabled", enabled),
            ("allow_upload", allow_upload),
            ("allow_download", allow_download),
        ):
            if not isinstance(flag, bool):
                raise ArtifactStagingError(
                    "STAGING_REGISTRY_INVALID", f"{name} must be a boolean"
                )
        if not (allow_upload or allow_download):
            raise ArtifactStagingError(
                "STAGING_REGISTRY_INVALID",
                "a staging root must explicitly allow upload, download, or both",
            )

        max_file_bytes = value.get("max_file_bytes")
        if max_file_bytes is not None and (
            isinstance(max_file_bytes, bool)
            or not isinstance(max_file_bytes, int)
            or not 1 <= max_file_bytes <= (2**63 - 1)
        ):
            raise ArtifactStagingError(
                "STAGING_REGISTRY_INVALID",
                "max_file_bytes must be a positive 64-bit integer or null",
            )
        return cls(
            local_root_id=local_root_id,
            path=normalized,
            enabled=enabled,
            allow_upload=allow_upload,
            allow_download=allow_download,
            max_file_bytes=max_file_bytes,
        )

    def to_root_config(self) -> RootConfig:
        # _WindowsPathAccess uses RootConfig for its path boundary only.
        return RootConfig.from_mapping({
            "root_id": self.local_root_id,
            "path": self.path,
            "enabled": self.enabled,
            "allowed_ops": ["stat", "list", "read", "write", "mkdir", "move", "delete"],
        })


class ArtifactStagingRegistry:
    """Read-only view of the local administrator's HKLM staging configuration."""

    def __init__(self, roots: Iterable[Mapping[str, Any]] = ()):
        parsed: Dict[str, ArtifactStagingRoot] = {}
        for raw in roots:
            root = ArtifactStagingRoot.from_mapping(raw)
            if root.local_root_id in parsed:
                raise ArtifactStagingError(
                    "STAGING_REGISTRY_INVALID",
                    f"duplicate local_root_id: {root.local_root_id}",
                )
            parsed[root.local_root_id] = root
        self._roots = parsed

    @classmethod
    def from_machine_registry(cls) -> "ArtifactStagingRegistry":
        if os.name != "nt":
            raise ArtifactStagingError(
                "PLATFORM_UNSUPPORTED",
                "the Artifact Staging Registry is available only on Windows",
            )
        try:
            import winreg

            access = winreg.KEY_READ | getattr(winreg, "KEY_WOW64_64KEY", 0)
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                ARTIFACT_STAGING_REGISTRY_KEY,
                0,
                access,
            ) as key:
                raw, value_type = winreg.QueryValueEx(
                    key, ARTIFACT_STAGING_REGISTRY_VALUE
                )
            if value_type != winreg.REG_SZ or not isinstance(raw, str):
                raise ArtifactStagingError(
                    "STAGING_REGISTRY_INVALID",
                    "RootsJson must be an HKLM REG_SZ value",
                )
            document = json.loads(raw)
            if (
                not isinstance(document, dict)
                or isinstance(document.get("version"), bool)
                or document.get("version") != ARTIFACT_STAGING_REGISTRY_VERSION
            ):
                raise ArtifactStagingError(
                    "STAGING_REGISTRY_INVALID",
                    "Artifact Staging Registry JSON version must be 1",
                )
            roots = document.get("roots")
            if not isinstance(roots, list):
                raise ArtifactStagingError(
                    "STAGING_REGISTRY_INVALID",
                    "Artifact Staging Registry JSON must contain a roots array",
                )
            return cls(roots)
        except ArtifactStagingError:
            raise
        except Exception as exc:
            # Do not include the configured absolute path or raw registry data.
            raise ArtifactStagingError(
                "STAGING_REGISTRY_UNAVAILABLE",
                "cannot read the local Artifact Staging Registry",
            ) from exc

    def list_roots(self) -> list[dict[str, Any]]:
        """Return non-sensitive root metadata; never return a Host A path."""
        return [
            {
                "local_root_id": root.local_root_id,
                "enabled": root.enabled,
                "allow_upload": root.allow_upload,
                "allow_download": root.allow_download,
                "max_file_bytes": root.max_file_bytes,
            }
            for root in sorted(
                self._roots.values(), key=lambda item: item.local_root_id
            )
            if root.enabled
        ]

    def get(self, local_root_id: Any, direction: str) -> ArtifactStagingRoot:
        if not isinstance(local_root_id, str) or not local_root_id:
            raise ArtifactStagingError(
                "LOCAL_ROOT_ID_REQUIRED", "local_root_id is required"
            )
        root = self._roots.get(local_root_id)
        if root is None or not root.enabled:
            raise ArtifactStagingError(
                "LOCAL_ROOT_NOT_FOUND", "local_root_id is unknown or disabled"
            )
        if direction not in ("upload", "download"):
            raise ArtifactStagingError(
                "INVALID_DIRECTION", "direction must be upload or download"
            )
        allowed = root.allow_upload if direction == "upload" else root.allow_download
        if not allowed:
            raise ArtifactStagingError(
                "STAGING_DIRECTION_DENIED",
                f"local_root_id is not enabled for {direction}",
            )
        return root


class ArtifactStagingService:
    """Host A local staging access; no remote Agent path is ever accepted."""

    def __init__(
        self,
        registry: Optional[ArtifactStagingRegistry] = None,
        *,
        local_appdata: Optional[str] = None,
    ):
        self.registry = (
            registry
            if registry is not None
            else ArtifactStagingRegistry.from_machine_registry()
        )
        # Injection is for deterministic tests and local administration only.
        self._local_appdata_override = local_appdata

    def list_roots(self, direction: str) -> Dict[str, Any]:
        """Discover only roots validated for one explicit transfer direction.

        Invalid or unsafe individual roots are omitted. Failure to establish
        the reserved control-directory boundary aborts the whole discovery.
        No absolute host path is returned.
        """
        if direction not in ("upload", "download"):
            raise ArtifactStagingError(
                "INVALID_DIRECTION", "direction must be upload or download"
            )
        roots: list[dict[str, Any]] = []
        omitted = 0
        for metadata in self.registry.list_roots():
            local_root_id = metadata["local_root_id"]
            try:
                root = self.registry.get(local_root_id, direction)
            except ArtifactStagingError as exc:
                if exc.code == "STAGING_DIRECTION_DENIED":
                    continue
                raise
            try:
                self.validate_root(local_root_id, direction)
            except ArtifactStagingError as exc:
                if exc.code in (
                    "RESERVED_PATH_UNAVAILABLE",
                    "PLATFORM_UNSUPPORTED",
                ):
                    raise
                omitted += 1
                continue
            roots.append({
                "local_root_id": root.local_root_id,
                "enabled": root.enabled,
                "direction": direction,
                "max_file_bytes": root.max_file_bytes,
            })
        return {
            "success": True,
            "direction": direction,
            "roots": roots,
            "omitted_unsafe_root_count": omitted,
        }

    @staticmethod
    def _is_reserved_overlap(first: str, second: str) -> bool:
        first = ntpath.normcase(ntpath.normpath(first))
        second = ntpath.normcase(ntpath.normpath(second))
        try:
            common = ntpath.commonpath((first, second))
        except ValueError:
            return False
        return common == first or common == second

    def _reserved_directory_final_path(self) -> str:
        if os.name != "nt":
            raise ArtifactStagingError(
                "PLATFORM_UNSUPPORTED",
                "secure Artifact staging access requires Windows",
            )
        local_appdata = self._local_appdata_override
        if local_appdata is None:
            local_appdata = os.environ.get("LOCALAPPDATA")
        if not isinstance(local_appdata, str) or not local_appdata.strip():
            raise ArtifactStagingError(
                "RESERVED_PATH_UNAVAILABLE",
                "the current user's LocalAppData path could not be determined",
            )
        try:
            local_config = RootConfig.from_mapping({
                "root_id": "localappdata",
                "path": local_appdata,
                "enabled": True,
                "allowed_ops": ["stat"],
            })
            local_access = _WindowsPathAccess(local_config)
            with local_access._root_chain() as (
                _handles, _path, _handle, local_appdata_final, _volume
            ):
                candidate = ntpath.join(local_appdata_final, "AirBridge")
                try:
                    handle, _info, final_path = local_access._open_directory(
                        candidate, root_final=local_appdata_final
                    )
                except RFSException as exc:
                    if exc.code == "NOT_FOUND":
                        # The reserved directory need not exist yet. Its
                        # canonical parent is handle-resolved above.
                        return ntpath.normcase(ntpath.normpath(candidate))
                    raise
                try:
                    return ntpath.normcase(ntpath.normpath(final_path))
                finally:
                    local_access._close(handle)
        except ArtifactStagingError:
            raise
        except Exception as exc:
            raise ArtifactStagingError(
                "RESERVED_PATH_UNAVAILABLE",
                "the AirBridge control-directory boundary could not be verified",
            ) from exc

    def _access(self, local_root_id: str, direction: str) -> tuple[ArtifactStagingRoot, _WindowsPathAccess]:
        root = self.registry.get(local_root_id, direction)
        reserved_final = self._reserved_directory_final_path()
        try:
            access = _WindowsPathAccess(
                root.to_root_config(),
                forbidden_final_roots=(reserved_final,),
            )
        except Exception as exc:
            raise ArtifactStagingError(
                "STAGING_ROOT_UNAVAILABLE",
                "the configured local staging root could not be opened safely",
            ) from exc
        return root, access

    def validate_root(self, local_root_id: str, direction: str) -> dict[str, Any]:
        root, access = self._access(local_root_id, direction)
        try:
            with access._root_chain() as (
                _handles, _path, _handle, _root_final, _volume
            ):
                pass
        except RFSException as exc:
            raise ArtifactStagingError(exc.code, exc.message) from exc
        return {
            "success": True,
            "local_root_id": root.local_root_id,
            "direction": direction,
        }

    @contextmanager
    def open_upload_source(
        self, local_root_id: str, relative_path: str
    ) -> Iterator[dict[str, Any]]:
        """Yield a binary stream duplicated from the validated source HANDLE.

        The caller must consume the stream inside the context. No absolute path
        is returned, and the validated root/parent handles remain alive until
        the stream is closed.
        """
        root, access = self._access(local_root_id, "upload")
        try:
            parts = validate_relative_path(relative_path, allow_root=False)
            with access._target(
                parts, rfs_engine.GENERIC_READ | rfs_engine.FILE_READ_ATTRIBUTES
            ) as (handle, info, _path, _root_final, _volume):
                if info.dwFileAttributes & rfs_engine.FILE_ATTRIBUTE_DIRECTORY:
                    raise ArtifactStagingError(
                        "IS_DIRECTORY", "upload source must be a regular file"
                    )
                if int(info.nNumberOfLinks) > 1:
                    raise ArtifactStagingError(
                        "HARD_LINK_DENIED",
                        "upload sources with multiple hard links are denied",
                    )
                size = (
                    (int(info.nFileSizeHigh) << 32)
                    | int(info.nFileSizeLow)
                )
                if root.max_file_bytes is not None and size > root.max_file_bytes:
                    raise ArtifactStagingError(
                        "SIZE_LIMIT", "upload source exceeds the configured file-size limit"
                    )
                digest = access._hash_handle(handle)
                with access._file_object(handle, "rb") as stream:
                    # _hash_handle and DuplicateHandle share the Windows
                    # file pointer. Rewind the duplicated stream before the
                    # caller begins the upload.
                    stream.seek(0)
                    yield {
                        "local_root_id": root.local_root_id,
                        "relative_path": "/".join(parts),
                        "size": size,
                        "sha256": digest,
                        "stream": stream,
                    }
        except ArtifactStagingError:
            raise
        except RFSException as exc:
            raise ArtifactStagingError(exc.code, exc.message) from exc
        except Exception as exc:
            raise ArtifactStagingError(
                "STAGING_READ_FAILED",
                "the upload source could not be read safely",
            ) from exc

    def validate_download_target(
        self,
        local_root_id: str,
        relative_path: str,
        expected_size: Optional[int] = None,
    ) -> dict[str, Any]:
        """Preflight a download destination without returning a host path.

        P2-04 must repeat this validation while opening its same-directory
        temporary file and keep the validated parent HANDLE alive through
        atomic commit; this method is not a reservation against later changes.
        """
        root, access = self._access(local_root_id, "download")
        if expected_size is not None and (
            isinstance(expected_size, bool)
            or not isinstance(expected_size, int)
            or not 0 <= expected_size <= (2**63 - 1)
        ):
            raise ArtifactStagingError(
                "INVALID_ARGUMENT", "expected_size must be a non-negative 64-bit integer"
            )
        if (
            expected_size is not None
            and root.max_file_bytes is not None
            and expected_size > root.max_file_bytes
        ):
            raise ArtifactStagingError(
                "SIZE_LIMIT", "download exceeds the configured file-size limit"
            )
        try:
            parts = validate_relative_path(relative_path, allow_root=False)
            with access._parent_chain(parts[:-1]) as (
                _handles, parent_path, _parent_handle, root_final, root_volume
            ):
                target_path = ntpath.join(parent_path, parts[-1])
                exists = False
                try:
                    handle = access._open_handle(
                        target_path, rfs_engine.FILE_READ_ATTRIBUTES, 0
                    )
                except RFSException as exc:
                    if exc.code != "NOT_FOUND":
                        raise
                else:
                    exists = True
                    try:
                        info = access._info(handle)
                        if info.dwFileAttributes & rfs_engine.FILE_ATTRIBUTE_REPARSE_POINT:
                            raise RFSException(
                                "REPARSE_POINT_DENIED",
                                "download destination is a reparse point",
                            )
                        if info.dwFileAttributes & rfs_engine.FILE_ATTRIBUTE_DIRECTORY:
                            raise RFSException(
                                "IS_DIRECTORY", "download destination is a directory"
                            )
                        if int(info.nNumberOfLinks) > 1:
                            raise RFSException(
                                "HARD_LINK_DENIED",
                                "download destination has multiple hard links",
                            )
                        if (
                            int(info.dwVolumeSerialNumber) != root_volume
                            or not access._contained(root_final, access._final_path(handle))
                        ):
                            raise RFSException(
                                "PATH_ESCAPE_DENIED",
                                "download destination is outside the staging root",
                            )
                    finally:
                        access._close(handle)
            return {
                "success": True,
                "local_root_id": root.local_root_id,
                "relative_path": "/".join(parts),
                "target_exists": exists,
            }
        except ArtifactStagingError:
            raise
        except RFSException as exc:
            raise ArtifactStagingError(exc.code, exc.message) from exc
        except Exception as exc:
            raise ArtifactStagingError(
                "STAGING_TARGET_INVALID",
                "the download destination could not be validated safely",
            ) from exc
